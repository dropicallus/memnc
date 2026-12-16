# Live-2: Worker Liveness Probe Checklist

- [ ] Confirm every registered worker exposes a liveness probe endpoint or channel.
- [ ] Verify the liveness probe is distinct from the heartbeat mechanism (probe = alive, heartbeat = active).
- [ ] Check that probe responses include the worker ID, role, and last heartbeat age.
- [ ] Validate that a worker failing its liveness probe is removed from the schedulable pool.
- [ ] Confirm probe failures are retried with backoff before declaring the worker down.
- [ ] Test that a worker which is alive but idle still passes liveness checks.
- [ ] Verify probe timeouts are shorter than the heartbeat timeout to catch hangs early.
- [ ] Check that probe results are stored per worker with the probe timestamp.
- [ ] Confirm the orchestrator does not double-count a worker that fails both probe and heartbeat.
- [ ] Validate behavior when the probe endpoint returns HTTP 5xx versus connection refused.
- [ ] Test liveness recovery: worker restarts and probe passes within one probe cycle.
- [ ] Verify probe state changes appear in the worker registry within one polling interval.
- [ ] Check that zombie processes (probe passes, no heartbeats) are flagged for review.
- [ ] Verify probe configuration (interval, threshold) is versioned with the mesh config.
- [ ] Record the probe results summary for this run in the deployment log.
