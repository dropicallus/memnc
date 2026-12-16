# Live-4: Heartbeat Log & Audit Trail Checklist

- [ ] Confirm every heartbeat event (send, receive, timeout) is written to the audit log.
- [ ] Verify log entries include worker ID, timestamp, sequence number, and outcome.
- [ ] Check that log timestamps are UTC and include sub-second precision.
- [ ] Validate that the audit log is append-only and cannot be truncated by workers.
- [ ] Confirm log rotation is configured so heartbeat volume cannot fill the disk.
- [ ] Test that a heartbeat timeout produces exactly one audit entry with reason codes.
- [ ] Verify audit entries survive a mesh orchestrator restart without loss.
- [ ] Check that log entries are correlated by a run ID for postmortem queries.
- [ ] Confirm sensitive payloads are never logged inside heartbeat records.
- [ ] Validate that the audit log can be replayed to reconstruct worker state at any time.
- [ ] Test log integrity: tampered entries are detectable via checksum or hash chain.
- [ ] Verify retention policy (e.g. 30 days) is enforced and documented.
- [ ] Check that log writes do not block the heartbeat send path (async or buffered).
- [ ] Confirm the audit log location and format are documented for operators.
- [ ] Spot-check ten random heartbeat entries against raw worker output for accuracy.
