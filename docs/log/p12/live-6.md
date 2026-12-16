# Live-6: Heartbeat Metrics & Dashboards Checklist

- [ ] Confirm a metric for heartbeats received per worker per minute is exported.
- [ ] Verify a gauge for "seconds since last heartbeat" exists per worker.
- [ ] Check that a counter for missed heartbeats and timeouts is exported separately.
- [ ] Validate metric labels include worker ID, role, and mesh cluster name.
- [ ] Confirm the dashboard shows heartbeat latency distribution (p50/p95/p99).
- [ ] Test that metrics survive an orchestrator restart without counter resets confusing graphs.
- [ ] Verify dashboard panels refresh at or faster than the heartbeat interval.
- [ ] Check that a mesh-wide heartbeat health score panel aggregates all workers.
- [ ] Validate that stale metrics (worker gone) are marked, not silently dropped.
- [ ] Confirm metric export does not add measurable overhead to the heartbeat path.
- [ ] Test alert thresholds against dashboard values for consistency.
- [ ] Verify historical heartbeat data is retained long enough for trend analysis.
- [ ] Check that the dashboard is accessible to on-call staff without extra setup.
- [ ] Confirm metric definitions are documented alongside the dashboard.
- [ ] Capture a screenshot or export of the dashboard state at run completion.
