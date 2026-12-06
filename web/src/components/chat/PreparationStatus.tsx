/** The original initializer's observation, never a second readiness check. */
export function PreparationStatus({ labels }: { labels?: Record<string, string> }) {
  if (!labels?.lingxiao_preparation) return null;
  let observed: Record<string, unknown> | null = null;
  try {
    const value: unknown = JSON.parse(labels.lingxiao_preparation_result ?? "null");
    if (value !== null && typeof value === "object" && !Array.isArray(value)) {
      observed = value as Record<string, unknown>;
    }
  } catch {
    // An old or malformed observation cannot claim readiness.
  }
  const status =
    observed === null ? "pending" : observed.schema_version === 1 ? observed.status : "unsupported";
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
        <span role="status">{display}</span>
      </summary>
      <p>
        Source availability, validation readiness and native permission effects are separate
        observations.
      </p>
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
