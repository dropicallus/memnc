# Live-5: Alerting on Missed Heartbeats Checklist

- [ ] Confirm an alert rule exists for each worker missing N consecutive heartbeats.
- [ ] Verify alert severity levels are defined (warning at 1 miss, critical at timeout).
- [ ] Check that alerts include worker ID, last-seen timestamp, and missed-beat count.
- [ ] Validate that duplicate alerts are suppressed during an ongoing incident window.
- [ ] Confirm alerts are delivered to the on-call channel within the alert SLA.
- [ ] Test the alert path end-to-end by simulating a worker heartbeat blackout.
- [ ] Verify alert resolution fires automatically when heartbeats resume.
- [ ] Check that mesh-wide heartbeat loss (network partition) raises a single aggregate alert.
- [ ] Confirm alert history is retained and queryable after incident closure.
- [ ] Validate that alert rules do not fire during planned maintenance windows.
- [ ] Test that flapping workers (alternating alive/dead) trigger a flap-specific alert.
- [ ] Verify alert delivery failures are themselves retried and logged.
- [ ] Check that alert templates render correctly with missing optional fields.
- [ ] Confirm the on-call runbook link is embedded in every missed-beat alert.
- [ ] Record the alert test results and timestamps in this run's log.
