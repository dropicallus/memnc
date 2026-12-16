# Live-3: Stale-Worker Restart Policy Checklist

- [ ] Confirm the restart policy defines which failure modes trigger an automatic restart.
- [ ] Verify stale-worker detection threshold (missed beats count) is explicitly configured.
- [ ] Check that restart attempts are capped (max retries) to prevent restart storms.
- [ ] Validate that a restart is blocked while the worker holds an exclusive lease.
- [ ] Confirm in-flight tasks owned by a stale worker are re-queued, not lost.
- [ ] Test that restarting a worker preserves its task queue position where possible.
- [ ] Verify restart cooldown prevents immediate re-restart after a failed recovery.
- [ ] Check that each restart attempt is logged with the triggering missed-beat count.
- [ ] Confirm the policy escalates to a human alert after max retries are exhausted.
- [ ] Validate that restart does not corrupt the worker's checkpoint state.
- [ ] Test the policy against a simulated stale worker (kill -9 mid-task).
- [ ] Verify restarted workers re-register and resume heartbeats within one interval.
- [ ] Check that duplicate worker IDs are rejected during re-registration.
- [ ] Confirm the restart policy can be toggled off for maintenance windows.
- [ ] Document the final restart count and outcomes for this run.
