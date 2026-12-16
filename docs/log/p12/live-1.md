# Live-1: Heartbeat Interval & Timeout Detection Checklist

- [ ] Confirm the configured heartbeat interval (e.g. 5s) is documented and matches the mesh config.
- [ ] Verify each worker emits its first heartbeat within one interval of process start.
- [ ] Check that the timeout threshold is at least 3x the heartbeat interval to avoid flapping.
- [ ] Validate that missed-beat detection uses a monotonic clock, not wall-clock time.
- [ ] Confirm timeout detection fires exactly once per missed window (no duplicate events).
- [ ] Test that a worker paused for longer than the timeout is flagged as timed out.
- [ ] Verify the timeout detector resumes normal tracking after the worker returns.
- [ ] Check heartbeat sequence numbers increase by exactly 1 between consecutive beats.
- [ ] Confirm out-of-order or replayed heartbeats are rejected and logged.
- [ ] Validate that clock skew between nodes does not cause false timeouts.
- [ ] Test detection behavior when the heartbeat payload is truncated or malformed.
- [ ] Confirm the detector distinguishes "slow worker" from "dead worker" states.
- [ ] Verify timeout state transitions are recorded with timestamps for postmortems.
- [ ] Check that a full mesh restart clears all stale timeout states cleanly.
- [ ] Document the exact interval/timeout values used in this deployment run.
