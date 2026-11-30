"""Owner-file authority and original Git resource consumption (no Runner integration)."""

import os
import subprocess
from concurrent.futures import ThreadPoolExecutor

import pytest
import yaml

from omnigent.entities.conversation import GitMetadataGrant
from omnigent.host.git_worktree import WorktreeError
from omnigent.runner.git_credentials import SessionGitCredentials, credential_root
from tests._helpers.polling import poll_until


@pytest.fixture
def git_owner(tmp_path, monkeypatch):
    for key in list(os.environ):
        if key.startswith("GIT_") or key in {"OMNIGENT_HOST_ID", "OMNIGENT_HOST_NAME"}:
            monkeypatch.delenv(key)
    for key, value in {
        "HOME": tmp_path,
        "XDG_CONFIG_HOME": tmp_path / "xdg",
        "OMNIGENT_CONFIG_HOME": tmp_path,
        "OMNIGENT_DATA_DIR": tmp_path / "data",
    }.items():
        monkeypatch.setenv(key, str(value))
    repo, cwd = tmp_path / "source", tmp_path / "worktree"

    def git(*args):
        return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout

    git("init", "-q", str(repo))
    git(
        "-C",
        str(repo),
        "-c",
        "user.name=owner",
        "-c",
        "user.email=o@example.invalid",
        "commit",
        "--allow-empty",
        "-qm",
        "base",
    )
    git("-C", str(repo), "remote", "add", "origin", "https://github.com/owner/repo.git")
    git("-C", str(repo), "worktree", "add", "-qb", "task", str(cwd))
    helper, marker = tmp_path / "helper", tmp_path / "owner-called"
    helper.write_text(
        f"#!/bin/sh\ncat >/dev/null\ntouch {marker}\n"
        'printf "username=dummy\\npassword=dummy-only\\n\\n"\n'
    )
    helper.chmod(0o700)
    git("config", "--file", str(tmp_path / ".gitconfig"), "user.name", "Owner identity")
    git(
        "config",
        "--file",
        str(tmp_path / ".gitconfig"),
        "credential.https://github.com.helper",
        str(helper),
    )
    config = {
        "host": {"host_id": "2" * 32, "name": "test-owner"},
        "git_credentials": {"repositories": ["https://github.com/owner/repo.git"]},
    }
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(config))
    grant = GitMetadataGrant(
        allow_metadata_write=True,
        source_workspace=str(repo),
        worktree_workspace=str(cwd),
        host_id="2" * 32,
        branch="task",
        permissions_profile="git",
    )
    yield tmp_path, cwd, grant, config, marker
    git("-C", str(repo), "worktree", "remove", "--force", str(cwd))
    git("-C", str(repo), "branch", "-D", "task")


def fill(cwd, env, path="owner/repo.git"):
    return subprocess.run(
        ["git", "credential", "fill"],
        cwd=cwd,
        input=f"protocol=https\nhost=github.com\npath={path}\n\n",
        text=True,
        capture_output=True,
        env={**os.environ, **env},
    )


def test_original_git_two_resources_and_revocation_do_not_fall_back(git_owner, monkeypatch):
    root, cwd, grant, config, marker = git_owner
    first, second = SessionGitCredentials(), SessionGitCredentials()
    system_marker = root / "system-called"
    system = root / "system.gitconfig"
    subprocess.run(
        [
            "git",
            "config",
            "--file",
            str(system),
            "credential.https://github.com.helper",
            f"!touch {system_marker}",
        ],
        check=True,
    )
    try:
        first.prepare(grant, cwd)
        second.prepare(grant, cwd)
        one, two = dict(first.env), dict(second.env)
        assert one["GIT_CONFIG_VALUE_1"] != two["GIT_CONFIG_VALUE_1"]
        monkeypatch.setenv("GIT_CONFIG_SYSTEM", str(system))
        marker.unlink()
        assert "password=dummy-only" in fill(cwd, {}).stdout
        assert system_marker.exists() and marker.exists()
        system_marker.unlink()
        marker.unlink()
        assert "password=dummy-only" in fill(cwd, one).stdout
        assert "password=" not in fill(cwd, one, "owner/wrong.git").stdout
        assert (
            subprocess.check_output(
                ["git", "config", "user.name"], cwd=cwd, env={**os.environ, **one}, text=True
            ).strip()
            == "Owner identity"
        )
        for child in credential_root().glob("session-*"):
            assert child.stat().st_mode & 0o777 == 0o700
            assert (child / "credentials").stat().st_mode & 0o777 == 0o600
        first.close()
        assert "password=" not in fill(cwd, one).stdout
        assert "password=dummy-only" in fill(cwd, two).stdout
        config["git_credentials"]["repositories"] = []
        (root / "config.yaml").write_text(yaml.safe_dump(config))
        second.prepare(grant, cwd)
        assert second.env == {} and "password=" not in fill(cwd, two).stdout
        assert not marker.exists() and not system_marker.exists()
    finally:
        first.close()
        second.close()
    assert not list(credential_root().glob("session-*"))
    with pytest.raises(RuntimeError, match="closed"):
        first.prepare(grant, cwd)


@pytest.mark.parametrize(
    "change", ["none", "default", "wrong-repo", "host", "branch", "source", "cwd", "location"]
)
def test_owner_and_creation_authority_fail_closed(git_owner, monkeypatch, change):
    root, cwd, grant, config, marker = git_owner
    if change == "none":
        grant = None
    elif change == "default":
        config.pop("git_credentials")
    elif change == "location":
        monkeypatch.setenv("OMNIGENT_DATA_DIR", str(cwd / "data"))
    elif change == "wrong-repo":
        config["git_credentials"]["repositories"] = ["https://github.com/other/repo.git"]
    elif change in {"host", "branch", "source"}:
        key = {"host": "host_id", "branch": "branch", "source": "source_workspace"}[change]
        grant = grant.model_copy(update={key: str(root / "invalid")})
    (root / "config.yaml").write_text(yaml.safe_dump(config))
    (cwd / ".omnigent").mkdir()
    (cwd / ".omnigent/config.yaml").write_text(
        "git_credentials:\n  repositories: [https://github.com/owner/repo.git]\n"
    )
    monkeypatch.chdir(cwd)
    resource = SessionGitCredentials()
    try:
        if change in {"host", "branch", "source", "cwd", "location"}:
            with pytest.raises((ValueError, WorktreeError)):
                resource.prepare(grant, root if change == "cwd" else cwd)
        else:
            resource.prepare(grant, cwd)
            assert resource.env == {}
        assert not marker.exists() and not list(credential_root().glob("session-*"))
    finally:
        resource.close()
        monkeypatch.chdir(root)


@pytest.mark.parametrize("placement", ["bound", "foreign"])
def test_preparation_ignores_repository_and_ambient_helper_injection(
    git_owner, monkeypatch, placement
):
    root, cwd, grant, _, owner_marker = git_owner
    marker = root / "injected"
    repository = cwd
    if placement == "foreign":
        repository = root / "foreign"
        subprocess.run(["git", "init", "-q", str(repository)], check=True, capture_output=True)
        monkeypatch.setenv("OMNIGENT_DATA_DIR", str(repository / "data"))
    subprocess.run(["git", "-C", str(repository), "config", "credential.helper", ""], check=True)
    subprocess.run(
        ["git", "-C", str(repository), "config", "--add", "credential.helper", f"!touch {marker}"],
        check=True,
    )
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "credential.helper")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", f"!touch {marker}")
    monkeypatch.setenv("GIT_DIR", str(root / "invalid"))
    resource = SessionGitCredentials()
    try:
        resource.prepare(grant, cwd)
        assert resource.env and owner_marker.exists() and not marker.exists()
    finally:
        resource.close()
        monkeypatch.delenv("GIT_DIR")


@pytest.mark.parametrize("body,reason", [("exit 1", "failed"), ("exec sleep 30", "timed out")])
def test_helper_failure_cleans_prepared_directory(git_owner, body, reason):
    root, cwd, grant, _, _ = git_owner
    (root / "helper").write_text("#!/bin/sh\ncat >/dev/null\n" + body + "\n")
    resource = SessionGitCredentials()
    try:
        with pytest.raises(RuntimeError, match=reason):
            resource.prepare(grant, cwd)
        assert resource.env == {} and not list(credential_root().glob("session-*"))
    finally:
        resource.close()


def test_close_during_actual_helper_preparation(git_owner):
    root, cwd, grant, _, marker = git_owner
    release = root / "release"
    helper = root / "helper"
    helper.write_text(
        helper.read_text().replace(
            "printf", f"while [ ! -f {release} ]; do sleep 0.01; done\nprintf"
        )
    )
    resource = SessionGitCredentials()
    with ThreadPoolExecutor(max_workers=2) as pool:
        preparing = pool.submit(resource.prepare, grant, cwd)
        try:
            poll_until(marker.exists, timeout_s=2, interval_s=0.01)
            closing = pool.submit(resource.close)
            poll_until(closing.running, timeout_s=1, interval_s=0.01)
            release.touch()
            preparing.result(timeout=3)
            closing.result(timeout=3)
        finally:
            release.touch()
            resource.close()
    assert resource.env == {} and not list(credential_root().glob("session-*"))


@pytest.mark.parametrize(
    "value", ["https://u:p@example.test/repo", "http://example.test/repo", ["bad"]]
)
def test_invalid_owner_selection_fails_before_helper(git_owner, value):
    root, cwd, grant, config, marker = git_owner
    config["git_credentials"]["repositories"] = [value]
    (root / "config.yaml").write_text(yaml.safe_dump(config))
    resource = SessionGitCredentials()
    with pytest.raises(ValueError):
        resource.prepare(grant, cwd)
    resource.close()
    assert not marker.exists() and not list(credential_root().glob("session-*"))


@pytest.mark.parametrize("location", [None, "workspace", "common", "native"])
def test_subdirectory_binding_uses_canonical_resource_boundaries(git_owner, monkeypatch, location):
    root, cwd, grant, _, marker = git_owner
    source = root / "source"
    for path in (source / "sub", cwd / "sub"):
        path.mkdir()
    grant = grant.model_copy(
        update={"source_workspace": str(source / "sub"), "worktree_workspace": str(cwd / "sub")}
    )
    locations = {
        "workspace": cwd / ".omnigent/data",
        "common": source / ".git/data",
        "native": root / ".codex/data",
    }
    if location:
        monkeypatch.setenv("OMNIGENT_DATA_DIR", str(locations[location]))
    resource = SessionGitCredentials()
    try:
        if location:
            with pytest.raises(ValueError, match="outside workspace"):
                resource.prepare(grant, cwd / "sub")
            assert not marker.exists() and not list(credential_root().glob("session-*"))
        else:
            resource.prepare(grant, cwd / "sub")
            assert resource.env
    finally:
        resource.close()
