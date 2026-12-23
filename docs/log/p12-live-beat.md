1. Confirm the heartbeat emitter process is alive and reporting within the last 60 seconds.
2. Verify each mesh step writes a beat record with a monotonically increasing sequence number.
3. Check that step start and step end beats are paired and no pair is left open for more than one timeout window.
4. Validate that every beat carries the task id, step id, worker name, and UTC timestamp fields.
5. Confirm the heartbeat interval matches the configured cadence within a 10 percent tolerance.
6. Verify a stalled step (no beat for two intervals) raises the stale-step alert in the log.
7. Check that beats survive a worker restart without duplicate or missing sequence numbers.
8. Confirm the beat log is flushed to disk and readable by the monitor consumer without corruption.
9. Validate that long-running steps emit keepalive beats while the primary work is in progress.
10. Verify the final beat for each step records the terminal status (done, failed, or cancelled) exactly once.