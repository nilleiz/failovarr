# Operations and Planned Handoff

## Routine checks

Use **Refresh replication status** to confirm node role, replication service,
last export/import and sequence state. On Follower, confirm both the local
import time and the Main-bundle export time. Main should export after relevant
configuration changes. Follower status should show a verified or current Main
bundle, never an unexplained storage error.

`Already up to date` is a healthy result: the latest signed Main bundle was
already applied for this Follower scope. It is not an import failure.

## Cold Standby switch

1. Export a fresh bundle from Main.
2. Confirm that the old container is stopped and no longer owns the shared
   production IP.
3. Start the Follower with automatic replication enabled.
4. Verify its one-time startup import, service status, selected user accounts and a
   real M3U/EPG/stream request.
5. Only then expose the reused client IP to users.

Returning nodes always begin as Followers of the newer authority. Never restore
an old Main backup over newer Follower changes.

For 0.8.6, update the Follower first. Failovarr 0.8.5 and older reject bundles
that contain Channel Group order or radio classification and leave their data
unchanged.

For 0.8.5, update the Follower first so it can read format-3 bundles. Then
update Main and export a fresh bundle. Preview selected user accounts and
relationships before the normal import. Formats 1 and 2 continue to import
their data without changing users.

## Planned online handoff

Planned handoff requires Direct or Hybrid transport, both services running,
correct peer addresses and deliberate operator control. The sequence is:

1. Main exports a preparation bundle.
2. Follower pulls, verifies, previews/applies and confirms the exact hash.
3. The old node is fenced from the client endpoint.
4. Authority is granted to the peer.

If confirmation fails before fencing, the old node remains authoritative. If a
failure occurs after fencing, both nodes may be passive until an operator
intervenes. Do not add automatic promotion without reliable fencing or a third
witness.
