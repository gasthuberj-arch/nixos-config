# Triage Labels

The skills speak in terms of five canonical triage roles. This file maps those roles to the actual label strings used in this repo's issue tracker.

| Label in mattpocock/skills | Label in our tracker | Meaning                                                                 |
| -------------------------- | -------------------- | ----------------------------------------------------------------------- |
| `needs-triage`             | `needs-triage`       | Maintainer needs to evaluate this issue                                 |
| `needs-info`               | `needs-info`         | Waiting on reporter for more information                                |
| `ready-for-agent`          | `ready-for-agent`    | Fully specified, ready for an AFK agent (triggers homelab orb dispatch) |
| `ready-for-human`          | `ready-for-human`    | Requires human implementation                                           |
| `wontfix`                  | `wontfix`            | Will not be actioned                                                    |

When a skill mentions a role (e.g. "apply the AFK-ready triage label"), use the corresponding label string from this table.

## Runtime labels (managed by `agent-dispatcher`)

Do not apply these manually during triage; the homelab orb dispatcher manages them:

| Label                       | Meaning                                                                                |
| --------------------------- | -------------------------------------------------------------------------------------- |
| `agent-in-progress`         | Batch orb is currently running for this issue                                          |
| `agent-completed`           | Batch orb opened a PR referencing the issue                                            |
| `agent-needs-clarification` | Orb exited cleanly with blocking questions posted as a comment (reply and re-label `ready-for-agent`) |
| `agent-failed`              | Orb exited non-zero, produced no changes, or timed out                                 |
| `agent-killed-policy`       | Host security policy terminated the orb; check `journalctl -u orb-<id>` on `homelab`   |
