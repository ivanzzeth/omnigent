# Managed Host worktrees (v1)

The SDK Host owns filesystem execution. A trusted server caller supplies UUID
organization, project, repository and worktree identities plus the selected
Host ID and `version: 1` in the existing create frame's `managed` object.
The Host must advertise `managed_worktree_v1`. Server proxies refuse to send
managed operations to older Hosts. This is not a UI or Core cleanup policy.

Creation uses the prepared project repository under the owner's local root.
Only successful creates write Host-owned `.managed-worktrees` records; names
and existing directories never establish ownership. Existing trees without
records remain unknown. Legacy remove frames without identity are refused, including
personal override paths; Core must use the versioned managed contract for cleanup. The first managed
create binds the project's repository identity; mismatches are preserved.
Canonical paths, project boundaries and Git common-directory registration are
checked. The local owner remains trusted to control their storage root.

A per-worktree original FileLock covers create/restore, inspect/remove and the
entire shared runner launch-to-confirmed-exit interval, independent of Harness.
Repository preparation/creation also reuse the original project FileLock.
The persistent occupancy marker deliberately survives an unconfirmed launch,
Host crash or failed stop. Restart does not infer safety from an absent PID:
unknown markers require owner investigation after confirming no process is using
the tree. There is no automatic TTL or process-list-only unlock.

`inspect_or_remove_managed_worktree_on_host` uses the original remove frame,
request/future queue and result frame, with a UUID `operation_id` and `inspect`
flag (default true in the proxy). The caller authorizes identity before calling.
No offline deletion, force fallback, branch deletion or recursive removal is
available through this managed operation. Status includes tracked/untracked and
ignored files; gitlinks conservatively retain all submodules. No cache is
currently declared disposable: ignored caches are preserved as unknown content.
The original removal primitive now uses non-force Git for all callers.

Before deletion, `refs/lingxiao/recovery/<worktree UUID>/<operation UUID>` pins
HEAD, including detached HEAD, and intent is durably recorded. After Git removal,
both disk absence and Git deregistration must be observed before a durable receipt
is returned. Repeated operation IDs return that receipt only if effects still
match. Interrupted intent or failed queries preserve unknown state. Restore
requires the original retained branch and the same worktree identity. Replayed
old deletion after restore is refused rather than deleting the replacement.

## Verification

Run from the SDK root:

```sh
python -m pytest tests/host/test_managed_worktree.py tests/host/test_git_worktree.py tests/server/routes/test_host_worktree.py -q -o addopts=''
python -m pytest tests/host/test_connect.py tests/host/test_frames.py -q -o addopts='' -k 'handle_launch or handle_stop or alive_runner_ids or cleanup_runners or launch_cancelled_midspawn or watch_runner or worktree'
```

Tests use exclusively temporary repositories, original Git/FileLock, synthetic
Host frames and lightweight owned child processes; external providers are not
called. Real deployed Host verification belongs to the post-merge criterion.
SDK Host maintainers own this local identity/receipt seam. Git and FileLock
continue to own checkout/ref and cross-process locking mechanics respectively.
