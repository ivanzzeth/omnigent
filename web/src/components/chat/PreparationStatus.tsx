import { useState } from "react";

/** The original initializer's observation, never a second readiness check. */
export function PreparationStatus({
  binding,
  result,
}: {
  binding?: Record<string, unknown> | null;
  result?: Record<string, unknown> | null;
}) {
  const [open, setOpen] = useState(false);
  if (!binding && !result) return null;
  const observed = result ?? null;
  const status =
    observed === null ? "pending" : observed.schema_version === 1 ? observed.status : "unsupported";
  const historical = !binding && observed !== null;
  const display =
    status === "passed" && observed?.validation_status === "passed"
      ? "Validation ready (last initialization)"
      : status === "failed"
        ? "Preparation failed"
        : status === "unknown"
          ? "Preparation cleanup unproven"
          : status === "unsupported" || status === "passed"
            ? "Preparation unsupported"
            : "Waiting for preparation";
  const text = (value: unknown) =>
    typeof value === "string" || typeof value === "number" ? String(value) : "unknown";
  const native = observed?.native_permissions as Record<string, unknown> | undefined;
  const task = (observed?.binding ?? binding) as Record<string, unknown> | null;
  return (
    <section className="min-h-0 min-w-0 shrink-0 border-b text-sm" aria-label="Project preparation">
      <button
        type="button"
        aria-expanded={open}
        onClick={() => setOpen(!open)}
        className="w-full cursor-pointer p-2 text-left [overflow-wrap:anywhere] focus-visible:outline focus-visible:outline-2"
      >
        <span role="status">
          {historical
            ? `Historical preparation observation — not current READY · ${display}`
            : display}
        </span>
        <span className="ml-2" aria-hidden="true">
          {open ? "▾" : "▸"}
        </span>
      </button>
      {open && (
        <div className="max-h-[30vh] min-w-0 overflow-y-auto overscroll-contain px-3 pb-3 [overflow-wrap:anywhere]">
          <p>
            Source availability, validation readiness and native permission effects are separate
            observations.
          </p>
          {historical && <p>The execution binding has been revoked.</p>}
          <dl className="grid grid-cols-[auto_minmax(0,1fr)] gap-x-3 gap-y-1">
            {Object.entries({
              Status: text(status),
              Phase: text(observed?.phase),
              Reason: text(observed?.reason),
              "Next step": text(
                observed?.next_step ??
                  "Start or retry the original task to obtain a current observation.",
              ),
              Source: text(observed?.source_status),
              Validation: text(observed?.validation_status),
              "Native observed": text(native?.observed),
              Run: text(task?.run_id ?? observed?.run_id),
              Head: text(observed?.head),
              Cwd: text(observed?.workspace),
            }).map(([label, value]) => (
              <div key={label} className="contents">
                <dt>{label}</dt>
                <dd className="min-w-0">{value}</dd>
              </div>
            ))}
          </dl>
          {Array.isArray(observed?.components) &&
            observed.components.map((component) => {
              const item = component as Record<string, unknown>;
              return (
                <div key={text(item.name)} className="mt-2">
                  <p>{text(item.name)}</p>
                  {Array.isArray(item.commands) &&
                    item.commands.map((command) => {
                      const entry = command as Record<string, unknown>;
                      return (
                        <p
                          key={`${text(entry.started_at)}:${text(entry.invocation ?? entry.executable)}`}
                        >
                          Command: {text(entry.invocation ?? entry.executable)} · exit{" "}
                          {text(entry.exit_code)}
                        </p>
                      );
                    })}
                </div>
              );
            })}
          {observed && (
            <details className="mt-2">
              <summary className="cursor-pointer">Full observation JSON</summary>
              <pre className="max-h-[20vh] overflow-auto whitespace-pre-wrap text-xs [overflow-wrap:anywhere]">
                {JSON.stringify(observed, null, 2)}
              </pre>
            </details>
          )}
        </div>
      )}
    </section>
  );
}
