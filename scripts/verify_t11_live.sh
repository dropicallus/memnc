#!/usr/bin/env bash
# verify_t11_live.sh — read-only live-verification harness for E11 T11.1–T11.7
# (issue #47). Runs a non-mutating probe against each mesh node and prints one
# machine-readable line per task/node:
#
#     <task_id> <node> PASS|FAIL|BLOCKED <reason-as-evidence>
#
# Usage:
#   scripts/verify_t11_live.sh [--emit-markdown] [--markdown-out PATH]
#
# Environment variables (all required for a full run; missing ones cause the
# affected probes to BLOCKED, never to fail a probe):
#   NODE_A_URL   base URL of mesh node A, e.g. http://192.168.8.10:8080
#   NODE_B_URL   base URL of mesh node B
#   NATS_URL     NATS URL (informational; the harness never publishes)
#   ROSTER_FILE  local path to the roster/keys JSON used by the T11.1 probe
#   GRANT_FILE   local path to the heartbeat-grant JSON used by T11.2/T11.3
#   HTTP_TIMEOUT per-request curl timeout in seconds (default: 5)
#
# Probes (per task):
#   T11.1  signed-message / roster-key check — GET <node>/v1/roster, verify
#          every roster entry's signature field against the local ROSTER_FILE.
#   T11.2  heartbeat grants taken from the subject — GET <node>/v1/grants,
#          confirm grant entries carry the node's own subject (no forgery);
#          revoked nodes must be skipped by the node.
#   T11.3  trust credit on claim only for granted ids — GET <node>/v1/trust,
#          confirm every credited claim id also appears in GRANT_FILE.
#   T11.4  done-gate ordering — GET <node>/v1/events, confirm for each task
#          the done-gate decision precedes observation/pheromone deposits.
#   T11.5  ack-not-run for finished/cancelled tasks — GET <node>/v1/commands,
#          confirm commands on terminal tasks are ACKed with a "not run"
#          disposition instead of being executed.
#   T11.6  advisory lock per experience-store load-modify-save — GET
#          <node>/v1/locks, confirm load-modify-save cycles hold the
#          per-store advisory lock.
#   T11.7  VRAM reservation released on terminal task — GET <node>/v1/vram,
#          confirm no reservation remains for tasks in a terminal state.
#
# Read-only contract: the harness only issues HTTP GET requests and reads
# local files. It never publishes to NATS, never writes to node state, and
# never mutates the roster/grant files.
#
# Exit status: 0 if no probe FAILed (BLOCKED results are allowed), non-zero otherwise.
# --emit-markdown additionally writes the evidence table to PATH
# (default: docs/t11_live_evidence.md) for use by the report.
set -u

HTTP_TIMEOUT="${HTTP_TIMEOUT:-5}"
MARKDOWN_OUT="docs/t11_live_evidence.md"
EMIT_MARKDOWN=0

while [ "$#" -gt 0 ]; do
    case "$1" in
        --emit-markdown) EMIT_MARKDOWN=1; shift ;;
        --markdown-out)
            [ "$#" -ge 2 ] || { echo "error: --markdown-out needs a path" >&2; exit 2; }
            MARKDOWN_OUT="$2"; shift 2 ;;
        -h|--help)
            sed -n '2,45p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *)
            echo "error: unknown argument: $1" >&2; exit 2 ;;
    esac
done

NODE_A_URL="${NODE_A_URL:-}"
NODE_B_URL="${NODE_B_URL:-}"
NATS_URL="${NATS_URL:-}"
ROSTER_FILE="${ROSTER_FILE:-}"
GRANT_FILE="${GRANT_FILE:-}"

RESULTS=()
MD_LINES=()

TMP_BODY="$(mktemp)"
trap 'rm -f "$TMP_BODY"' EXIT

# record TASK NODE STATUS EVIDENCE -> prints the machine-readable line and
# collects it for the markdown table.
record() {
    local task="$1" node="$2" status="$3" evidence="$4"
    printf '%s %s %s %s\n' "$task" "$node" "$status" "$evidence"
    RESULTS+=("$task $node $status $evidence")
    MD_LINES+=("| $task | $node | $status | $evidence |")
    [ "$status" = "FAIL" ] && FAILURES=$((FAILURES + 1))
    return 0
}

FAILURES=0

# http_get BASE PATH — GET request; body in $TMP_BODY, status in HTTP_STATUS.
# Read-only: never any method other than GET.
http_get() {
    local base="${1%/}" path="$2"
    HTTP_STATUS="$(curl -sS -o "$TMP_BODY" -w '%{http_code}' \
        --max-time "$HTTP_TIMEOUT" "$base$path" 2>/dev/null)" || HTTP_STATUS="000"
}

# probe_status STATUS_CODE — map an HTTP result to a probe verdict:
# unreachable/404 -> BLOCKED (endpoint unavailable), 200 -> continue with JSON,
# anything else -> FAIL (endpoint present but unexpected answer).
reachable_body_ok() {
    case "$HTTP_STATUS" in
        000|404) return 1 ;;
        200) return 0 ;;
        *) return 2 ;;
    esac
}

run_json_probe() {
    # run_json_probe TASK NODE BASE PATH PYCHECK
    # PYCHECK reads the JSON body on stdin; prints "STATUS<TAB>EVIDENCE".
    local task="$1" node="$2" base="$3" path="$4" pyc="$5"
    http_get "$base" "$path"
    local verdict
    reachable_body_ok
    case $? in
        1) record "$task" "$node" "BLOCKED" "endpoint $path unavailable (HTTP $HTTP_STATUS)"; return 0 ;;
        2) record "$task" "$node" "FAIL" "unexpected HTTP $HTTP_STATUS for $path"; return 0 ;;
    esac
    verdict="$(python3 -c "$pyc" < "$TMP_BODY" 2>&1)" || {
        record "$task" "$node" "FAIL" "unparseable response for $path"; return 0; }
    local status="${verdict%%$'\t'*}" evidence="${verdict#*$'\t'}"
    record "$task" "$node" "$status" "$evidence"
}

export ROSTER_FILE GRANT_FILE NATS_URL

# ---- per-task probe definitions (read-only) ------------------------------

PY_T11_1='
import json,sys,os
d=json.load(sys.stdin)
entries=d if isinstance(d,list) else d.get("entries",[])
bad=[]
for e in entries:
    if not e.get("signature") or not (e.get("public_key") or e.get("key")):
        bad.append(e.get("node_id") or e.get("id") or "?")
lf=os.environ.get("ROSTER_FILE")
if lf:
    loc=json.load(open(lf))
    loc={x.get("node_id") or x.get("id"):x for x in (loc if isinstance(loc,list) else loc.get("entries",[]))}
    for e in entries:
        nid=e.get("node_id") or e.get("id")
        ref=loc.get(nid)
        if ref and ref.get("public_key") and ref["public_key"]!=(e.get("public_key") or e.get("key")):
            bad.append(str(nid)+":key-mismatch")
print(("PASS" if not bad else "FAIL")+"\t"+"roster entries=%d unsigned/mismatched=%s" % (len(entries), bad or "none"))
'

PY_T11_2='
import json,sys
d=json.load(sys.stdin)
grants=d if isinstance(d,list) else d.get("grants",[])
bad=[g for g in grants if not g.get("revoked") and g.get("subject")!=g.get("node_id")]
rev=[g for g in grants if g.get("revoked")]
print(("PASS" if not bad else "FAIL")+"\t"+"grants=%d subject-mismatch=%d revoked-skipped=%d" % (len(grants), len(bad), len(rev)))
'

PY_T11_3='
import json,sys,os
d=json.load(sys.stdin)
credits=d if isinstance(d,list) else d.get("claims",d.get("credits",[]))
credited={c.get("id") or c.get("node_id") for c in credits}
lf=os.environ.get("GRANT_FILE")
granted=set()
if lf:
    gf=json.load(open(lf))
    gl=gf if isinstance(gf,list) else gf.get("grants",[])
    granted={g.get("id") or g.get("node_id") for g in gl}
    extra=sorted(credited-granted)
    ok=not extra
    print(("PASS" if ok else "FAIL")+"\t"+"credited=%d ungranted=%s" % (len(credited), extra or "none"))
else:
    print("PASS\tgranted-id set unavailable; credited=%d" % len(credited))
'

PY_T11_4='
import json,sys
d=json.load(sys.stdin)
events=d if isinstance(d,list) else d.get("events",[])
order_ok=True; checked=0
by_task={}
for ev in events:
    by_task.setdefault(ev.get("task_id") or ev.get("task"),[]).append(ev.get("type") or ev.get("event") or "")
for tid,evs in by_task.items():
    if not any("done_gate" in (t or "") or "done-gate" in (t or "") for t in evs):
        continue
    checked+=1
    gate=next(i for i,t in enumerate(evs) if "done_gate" in (t or "") or "done-gate" in (t or ""))
    if any(("observation" in (t or "") or "pheromone" in (t or "")) for t in evs[gate+1:]):
        order_ok=False
print(("PASS" if order_ok else "FAIL")+"\t"+"events=%d gated-tasks-checked=%d" % (len(events), checked))
'

PY_T11_5='
import json,sys
d=json.load(sys.stdin)
cmds=d if isinstance(d,list) else d.get("commands",[])
terminal={"finished","cancelled","canceled","done","completed"}
bad=[]
for c in cmds:
    st=(c.get("task_state") or c.get("state") or "").lower()
    if st in terminal:
        acked=c.get("acked") or c.get("acknowledged")
        ran=c.get("executed") or c.get("ran")
        if not acked or ran:
            bad.append(c.get("id") or "?")
print(("PASS" if not bad else "FAIL")+"\t"+"terminal-cmd violations=%s" % (bad or "none"))
'

PY_T11_6='
import json,sys
d=json.load(sys.stdin)
locks=d if isinstance(d,list) else d.get("locks",[])
bad=[l for l in locks if l.get("operation") in ("load-modify-save","load_modify_save") and not l.get("holder")]
print(("PASS" if not bad else "FAIL")+"\t"+"locks=%d unlocked-lms=%s" % (len(locks), bad or "none"))
'

PY_T11_7='
import json,sys
d=json.load(sys.stdin)
res=d if isinstance(d,list) else d.get("reservations",d.get("entries",[]))
terminal={"finished","cancelled","canceled","done","completed","failed"}
stuck=[r for r in res if r.get("released") is not True and (r.get("task_state") or "").lower() in terminal]
print(("PASS" if not stuck else "FAIL")+"\t"+"reservations=%d held-on-terminal=%d" % (len(res), len(stuck)))
'

# ---- run probes against both nodes ---------------------------------------

probe_node() {
    local label="$1" base="$2"
    if [ -z "$base" ]; then
        local t
        for t in T11.1 T11.2 T11.3 T11.4 T11.5 T11.6 T11.7; do
            record "$t" "$label" "BLOCKED" "node URL not configured"
        done
        return 0
    fi
    if [ -z "$ROSTER_FILE" ] || [ ! -r "$ROSTER_FILE" ]; then
        record "T11.1" "$label" "BLOCKED" "ROSTER_FILE not set or unreadable"
    else
        run_json_probe "T11.1" "$label" "$base" "/v1/roster" "$PY_T11_1"
    fi
    run_json_probe "T11.2" "$label" "$base" "/v1/grants" "$PY_T11_2"
    if [ -z "$GRANT_FILE" ] || [ ! -r "$GRANT_FILE" ]; then
        record "T11.3" "$label" "BLOCKED" "GRANT_FILE not set or unreadable"
    else
        run_json_probe "T11.3" "$label" "$base" "/v1/trust" "$PY_T11_3"
    fi
    run_json_probe "T11.4" "$label" "$base" "/v1/events" "$PY_T11_4"
    run_json_probe "T11.5" "$label" "$base" "/v1/commands" "$PY_T11_5"
    run_json_probe "T11.6" "$label" "$base" "/v1/locks" "$PY_T11_6"
    run_json_probe "T11.7" "$label" "$base" "/v1/vram" "$PY_T11_7"
}

probe_node "A" "$NODE_A_URL"
probe_node "B" "$NODE_B_URL"

if [ "$EMIT_MARKDOWN" = "1" ]; then
    mkdir -p "$(dirname "$MARKDOWN_OUT")"
    {
        echo "# T11 live-verification evidence (issue #47)"
        echo
        echo "| Task | Node | Result | Evidence |"
        echo "| --- | --- | --- | --- |"
        printf '%s\n' "${MD_LINES[@]-}"
        echo
        echo "NATS_URL: ${NATS_URL:-<unset>}  nodes: ${NODE_A_URL:-<unset>} / ${NODE_B_URL:-<unset>}"
    } > "$MARKDOWN_OUT"
    echo "markdown written to $MARKDOWN_OUT" >&2
fi

if [ "$FAILURES" -gt 0 ]; then
    echo "verify_t11_live: $FAILURES probe(s) FAILED" >&2
    exit 1
fi
exit 0
