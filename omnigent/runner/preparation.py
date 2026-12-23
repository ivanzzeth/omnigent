"""Task-local preparation; no result is reused without rereading its inputs."""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import json
import os
import tempfile
import time
from pathlib import Path

from omnigent.errors import OmnigentError
from omnigent.host.identity_env import HOST_ID_ENV_VAR
from omnigent.inner._proc import remember_process_group, spawn_kwargs
from omnigent.inner._subprocess_lifecycle import (
    await_cleanup_task,
    close_subprocess_transport,
    terminate_subprocess,
)
from omnigent.runner.preparation_protocol import (
    PreparationBinding,
    PreparationCommand,
    preparation_digest,
)
from omnigent.runner.project_prepare import run_prepare_command
from omnigent.runner.workspace import approved_workspace


def local_path(root: Path, relative: str) -> Path:
    path = Path(relative)
    if path.is_absolute() or ".." in path.parts:
        raise ValueError("preparation paths must be workspace-relative")
    actual = (root / path).resolve()
    if not actual.is_relative_to(root):
        raise ValueError("preparation path escapes workspace")
    return actual


def fingerprints(root: Path, paths: list[str]) -> dict[str, str]:
    result = {}
    for name in paths:
        path = local_path(root, name)
        if not path.is_file() or path.stat().st_size > 8 * 1024 * 1024:
            raise ValueError("preparation fingerprint requires a file of at most 8 MiB")
        result[name] = hashlib.sha256(path.read_bytes()).hexdigest()
    return result


async def read_probe(argv: list[str], root: Path, env: dict[str, str]) -> str:
    """Bounded credential-free probe output, never general setup diagnostics."""
    proc = await asyncio.create_subprocess_exec(
        *argv,
        cwd=root,
        env=env,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        **spawn_kwargs(),
    )
    remember_process_group(proc)
    try:
        data = bytearray()
        assert proc.stdout is not None
        async with asyncio.timeout(5):
            while len(data) <= 16384:
                chunk = await proc.stdout.read(16385 - len(data))
                if not chunk:
                    break
                data.extend(chunk)
            if len(data) > 16384:
                raise ValueError("preparation probe exceeded output limit")
            code = await proc.wait()
        if code != 0:
            raise ValueError("preparation probe failed")
        return data.decode().strip()
    finally:

        async def cleanup() -> None:
            try:
                if not await terminate_subprocess(
                    proc,
                    terminate_timeout=0.5,
                    kill_timeout=0.5,
                    label="preparation probe",
                ):
                    raise RuntimeError("preparation probe cleanup unproven")
            finally:
                close_subprocess_transport(proc)

        current = asyncio.current_task()
        cancellations = current.cancelling() if current is not None else 0
        await await_cleanup_task(asyncio.create_task(cleanup()))
        if current is not None and current.cancelling() > cancellations:
            raise asyncio.CancelledError


async def prepare_session(
    binding: PreparationBinding,
    *,
    workspace: Path,
    session_id: str,
    host_id: str | None,
    harness: str | None,
    terminal_launch_args: list[str] | None,
) -> dict[str, object]:
    """Observe the actual final workspace before any harness or recovery turn."""
    started = time.time()
    result: dict[str, object] = {
        "schema_version": 1,
        "binding": binding.model_dump(exclude={"definition"}),
        "session_id": session_id,
        "workspace": str(workspace),
        "definition_hash": preparation_digest(binding.definition.model_dump()),
        "mode_hash": preparation_digest([harness, terminal_launch_args]),
        "started_at": started,
        "status": "failed",
        "source_status": "unknown",
        "validation_status": "unknown",
        "components": [],
        "native_permissions": {
            "observed": "unknown",
            "source": "runner",
            "reason": "native_command_and_network_effects_not_observed",
        },
    }
    observations: list[dict[str, object]] = []
    result["components"] = observations
    phase = "binding"
    try:
        if host_id != binding.host_id:
            raise ValueError("preparation Host binding mismatch")
        actual_host = os.environ.get(HOST_ID_ENV_VAR)
        if actual_host is None:
            result.update(status="unsupported", reason="runner_host_identity_unavailable")
            return result
        if actual_host != binding.host_id:
            raise ValueError("actual Runner Host differs from task binding")
        result["host_identity"] = {
            "observed": actual_host,
            "source": HOST_ID_ENV_VAR,
            "reason": "original_Host_launch_identity",
        }
        # Use the existing harness permission decoder, never a second mode map.
        # An unrestricted Host process cannot implement a restricted CLI sandbox.
        if harness not in {"codex", "codex-native"}:
            result.update(
                status="unsupported", reason="preparation_permission_boundary_unsupported"
            )
            return result
        from omnigent.harnesses.codex_native.app_server import _codex_resume_permission_params

        mode = _codex_resume_permission_params(terminal_launch_args)
        result["expected_permissions"] = {
            key: mode.get(key) for key in ("sandbox", "approvalPolicy")
        }
        if mode.get("sandbox") != "danger-full-access":
            result.update(
                status="unsupported", reason="restricted_native_boundary_requires_adapter"
            )
            return result
        phase = "workspace"
        root = approved_workspace(workspace).resolve(strict=True)
        result["workspace"] = str(root)
        # The task owns these cache/home directories. Do not borrow a shared
        # writable environment or a user's global package configuration.
        phase = "task_cache_home"
        home = local_path(
            root,
            ".omnigent-preparation/"
            + preparation_digest(
                [
                    binding.run_id,
                    binding.generation,
                ]
            )[:24],
        )
        home.mkdir(parents=True, exist_ok=True)
        (home / ".gitignore").write_text("*\n")
        env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": str(home),
            "LANG": "C.UTF-8",
            "UV_CACHE_DIR": str(home / "uv-cache"),
            "npm_config_cache": str(home / "npm-cache"),
            "PIP_CACHE_DIR": str(home / "pip-cache"),
        }
        async with asyncio.timeout(binding.definition.timeout):
            phase = "source"
            head = await read_probe(["git", "rev-parse", "HEAD"], root, env)
            if len(head) not in {40, 64} or any(c not in "0123456789abcdef" for c in head):
                raise ValueError("invalid repository head")
            result.update(head=head, source_status="passed")
            result["source"] = {
                "observed": "passed",
                "source": "git_rev_parse_HEAD",
                "reason": "current_final_workspace",
            }
            locks = [
                path for component in binding.definition.components for path in component.locks
            ]
            phase = "lock_fingerprints"
            before = fingerprints(root, locks)
            result["lock_hashes"] = before
            for component in binding.definition.components:
                observation: dict[str, object] = {"name": component.name, "commands": []}
                commands: list[dict[str, object]] = []
                observation["commands"] = commands
                observations.append(observation)

                async def execute(
                    command: PreparationCommand, records: list[dict[str, object]]
                ) -> bool:
                    observed = await run_prepare_command(
                        tuple(command.argv),
                        workspace=root,
                        relative_cwd=command.cwd,
                        timeout=command.timeout,
                        env=env,
                    )
                    records.append(dict(dataclasses.asdict(observed)))
                    return observed.status == "passed"

                phase = "declared_check"
                checked = await execute(component.check, commands)
                if not checked and component.prepare is not None:
                    phase = "declared_prepare"
                    if not await execute(component.prepare, commands):
                        raise ValueError("declared preparation command failed")
                    phase = "declared_recheck"
                    checked = await execute(component.check, commands)
                if not checked:
                    raise ValueError("declared validation command failed")
                phase = "required_artifact"
                artifacts = fingerprints(root, component.artifacts)
                observation["artifact_hashes"] = artifacts
                observation["artifacts"] = [
                    {
                        "path": str(local_path(root, path)),
                        "sha256": digest,
                        "observed": "present",
                        "source": "actual_file_sha256",
                        "reason": "fingerprinted",
                    }
                    for path, digest in artifacts.items()
                ]
                caches = []
                phase = "writable_cache"
                for cache in component.caches:
                    actual = local_path(root, cache)
                    actual.mkdir(parents=True, exist_ok=True)
                    with tempfile.TemporaryFile(dir=actual) as probe:
                        probe.write(b"preparation-cache-probe")
                        probe.flush()
                    caches.append(
                        {
                            "path": str(actual),
                            "observed": "writable",
                            "source": "actual_create_write_remove",
                            "reason": "probe_passed",
                        }
                    )
                observation["caches"] = caches
                if component.imports:
                    phase = "python_provenance"
                    if component.python is None:
                        raise ValueError("import checks require a workspace interpreter")
                    interpreter_path = Path(component.python)
                    if interpreter_path.is_absolute() or ".." in interpreter_path.parts:
                        raise ValueError("interpreter must belong to the task workspace")
                    interpreter = root / interpreter_path
                    if not interpreter.parent.resolve().is_relative_to(root):
                        raise ValueError("interpreter environment escapes the task workspace")
                    script = (
                        "import importlib,json,sys; "
                        "print(json.dumps({'interpreter':sys.executable,'prefix':sys.prefix,'imports':"
                        "{n:getattr(importlib.import_module(n),'__file__',None) "
                        "for n in sys.argv[1:]}}))"
                    )
                    provenance = json.loads(
                        await read_probe(
                            [str(interpreter), "-c", script, *component.imports],
                            root,
                            env,
                        )
                    )
                    observation["provenance"] = provenance
                    if not Path(provenance["prefix"]).resolve().is_relative_to(root):
                        raise ValueError("Python environment is outside current task workspace")
                    for source in provenance["imports"].values():
                        if not isinstance(source, str) or not Path(
                            source
                        ).resolve().is_relative_to(root):
                            raise ValueError("import source is outside current task workspace")
                observation["status"] = "passed"
            phase = "input_fingerprint_recheck"
            if (
                fingerprints(root, locks) != before
                or await read_probe(["git", "rev-parse", "HEAD"], root, env) != head
            ):
                raise ValueError("repository head or lock changed during preparation")
            result.update(
                status="passed", validation_status="passed", reason="current_target_checked"
            )
    except OmnigentError:
        result.update(reason="workspace_changed")
    except TimeoutError:
        result.update(reason="preparation_timeout")
    except PermissionError:
        result.update(reason="permission_denied")
    except RuntimeError:
        result.update(status="unknown", reason="cleanup_unproven")
    except (ValueError, OSError):
        # Never forward command output, environment values or arbitrary paths in errors.
        result.update(reason=f"{phase}_failed")
    finally:
        result["phase"] = phase
        if result["status"] != "passed" and observations:
            observations[-1].update(status="failed", reason=result.get("reason", "unproven"))
        result["finished_at"] = time.time()
        result["next_step"] = (
            "Inspect the declared component checks; fix the named target "
            "and retry the original task."
        )
        if result.get("reason") == "cleanup_unproven":
            result["next_step"] = (
                "External supervisor must confirm process cleanup before this Runner can resume."
            )
        elif result["status"] == "unsupported":
            result["next_step"] = (
                "Use a supported original native boundary or disable optional preparation; "
                "do not widen permissions automatically."
            )
    return result
