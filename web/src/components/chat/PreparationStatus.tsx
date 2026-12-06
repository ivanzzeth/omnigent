/** The original initializer's observation, never a second readiness check. */
export function PreparationStatus({
  binding,
  result,
}: {
  binding?: Record<string, unknown> | null;
  result?: Record<string, unknown> | null;
}) {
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
  return (
    <details className="border-b p-2 text-sm" aria-label="Project preparation">
      <summary>
        <span role="status">
          {historical ? "Historical preparation observation — not current READY" : display}
        </span>
      </summary>
      <p>
        Source availability, validation readiness and native permission effects are separate
        observations.
      </p>
      {historical && <p>{display}. The execution binding has been revoked.</p>}
      {observed ? (
        <pre className="overflow-auto whitespace-pre-wrap text-xs">
          {JSON.stringify(observed, null, 2)}
        </pre>
      ) : (
        <p>Start or retry the original task to obtain an observation for its current worktree.</p>
      )}
    </details>
  );
}
