#!/usr/bin/env bash
# The stage playbooks end to end (playbooks/0_preflight.yml ... 9_rollback.yml)
# against the Omaha VLAN 3000 mock: canned switch CLI (tests/mock_cli/omaha/)
# and a mock arista.cvp. No switch, CloudVision or NetBox is touched.
#
#   A. 0 preflight, 1 discover, 2 plan, 3 cutover (dry run, then apply),
#      4 push, 5 execute, 6 verify, 7 finalize, with the run record checked
#      after each stage and stages refusing to run out of order.
#   B. A stage run with --limit refuses (the run-record gates run on localhost).
#   C. A second run rolled back with 9_rollback: rollback change control first
#      (the run stops), then, run again, the MLS.
#   D. sot_provider netbox against a mock NetBox: the overlay holds only the
#      design, stage 2 freezes NetBox's facts, a NetBox edit or outage stops
#      stage 3, an outage inside the window does not stop stage 4.
#
#   tests/run_stages_mock.sh                       # temp output, removed after
#   MOCK_OUT=/tmp/stages tests/run_stages_mock.sh  # keep the output
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
OUT="${MOCK_OUT:-$(mktemp -d)}"
[ -n "${MOCK_OUT:-}" ] || trap 'rm -rf "$OUT"' EXIT
mkdir -p "$OUT"
export ANSIBLE_COLLECTIONS_PATH="$ROOT/tests/mock_cli:$ROOT/collections"
export ANSIBLE_COLLECTIONS_SCAN_SYS_PATH=false
MOCK_INV=tests/mock_cli/omaha/inventory/hosts.yml
fail=0

# The VLAN record an engineer writes for Omaha VLAN 3000 (as in
# run_omaha_vlan3000_mock.sh steps 1-2: the discovery snippet plus the
# engineer's decisions): anycast gateway on the VTEP pair.
mkdir -p "$OUT/vlans/omaha"
cat > "$OUT/vlans/omaha/3000_acme_app.yml" <<'EOF'
evpn:
  l2:
    rt: ''
    vni: 11002
    vni_proposed: external pool 11000-11999
    vni_source: proposed
  l3:
    rt_export: ''
    rt_import: ''
    vni: 822
gateway:
  location: legacy
  mode: distributed_anycast
  mtu: 9216
  redundancy: hsrp
  source_devices:
  - fnts-fntc03-aggpe-mls01
  - fnts-fntc03-aggpe-mls02
  subnets:
  - gateway_ip: 10.230.0.1
    prefix: 10.230.0.0/24
    secondary: false
  svi_mtu: 9214
  virtual_ip: 10.230.0.1
migration:
  protected_vlan: false
  type: l3
ownership:
  owner: ''
  tenant: ''
placement:
  gateway_leafs:
  - fntc-aggacc-sw01
  - fntc-aggacc-sw02
  l2_attached_switches:
  - hostname: fntc-aggacc-sw03
    vtep_uplinks:
    - fntc-aggacc-sw01 Port-Channel3
    - fntc-aggacc-sw02 Port-Channel3
  participating_leafs:
  - asn: '4200000102'
    hostname: fntc-aggacc-sw01
    rd: 66.180.0.10:3000
    router_id: 66.180.0.10
    vtep: 66.180.1.1
  - asn: '4200000102'
    hostname: fntc-aggacc-sw02
    rd: 66.180.0.11:3000
    router_id: 66.180.0.11
    vtep: 66.180.1.1
  prune_eligible_leafs:
  - hostname: fnts-fntc03-aggpe-mls01
  - hostname: fnts-fntc03-aggpe-mls02
  - hostname: fntc-aggacc-sw05
  - hostname: fntc-aggacc-sw06
  source_gateway_devices:
  - hostname: fnts-fntc03-aggpe-mls01
  - hostname: fnts-fntc03-aggpe-mls02
routing:
  advertised:
  - asn: '30452'
    prefix: 10.230.0.0/24
    via: redistribute connected route-map RM_CONN_ACME
    vrf: v0000822a
  gateway_ip: 10.230.0.1
  prefixes:
  - 10.230.0.0/24
  vrf: v0000822a
site:
  data_center: omaha
  vlan:
    description: ACME_APP_GW
    id: 3000
    name: ACME_APP
EOF

# stage <name> <playbook> [expected rc] [extra args...]: run one stage into
# $ART, log to $OUT/<name>.log, fail the test on an unexpected rc.
stage() {
  local name="$1" playbook="$2" want="$3"
  shift 3
  local rc=0
  ansible-playbook -i "$MOCK_INV" "playbooks/$playbook.yml" \
    -e vlan_id=3000 -e dc=omaha -e vlan_db_dir="$OUT/vlans" -e artifacts_dir="$ART" \
    -e cvp_change_control_poll_seconds=1 "$@" > "$OUT/$name.log" 2>&1 || rc=$?
  if [ "$rc" -ne "$want" ]; then
    tail -60 "$OUT/$name.log"
    echo "FAIL: $name ($playbook) exited $rc, expected $want" >&2
    fail=1
  fi
}
expect() {
  if ! grep -qF -- "$2" "$1"; then
    echo "FAIL: $(basename "$1") is missing: $2" >&2
    fail=1
  fi
}
reject() {
  if grep -qF -- "$2" "$1"; then
    echo "FAIL: $(basename "$1") should not contain: $2" >&2
    fail=1
  fi
}
# run_check <python expression over r (the run record)> <text>
run_check() {
  python3 - "$ART/reports/workflow_state/vlan_3000_migration.json" "$1" "$2" <<'PY' || fail=1
import json, sys
path, expr, text = sys.argv[1:4]
try:
    r = json.load(open(path))
except (OSError, ValueError) as err:
    print("FAIL: run record: %s (%s)" % (text, err), file=sys.stderr)
    sys.exit(1)
if not eval(expr, {}, {"r": r}):
    print("FAIL: run record: %s" % text, file=sys.stderr)
    print(json.dumps(r, indent=1, sort_keys=True)[:3000], file=sys.stderr)
    sys.exit(1)
PY
}

# --- A. Stages 0 to 7 -------------------------------------------------------
ART="$OUT/a"
export MOCK_CVP_LOG="$OUT/a_cvp.jsonl" MOCK_CLI_STATE_FILE="$OUT/a_cli_state"
rm -f "$MOCK_CVP_LOG" "$MOCK_CLI_STATE_FILE"

stage a0_preflight 0_preflight 0
expect "$OUT/a0_preflight.log" "Preflight passed. Next:"

stage a1_discover 1_discover 0
run_check "r['stages']['discover']['status'] == 'ok'" "1_discover recorded"
MOP="$(ls "$ART"/reports/omaha/ACME_APP/ACME_APP_mop_input_*.json 2>/dev/null | head -1)"
python3 - "$MOP" "$ROOT/schemas/mop_input.schema.json" <<'PY' || fail=1
import json, sys
import jsonschema
mop, schema = (json.load(open(path)) for path in sys.argv[1:3])
jsonschema.validate(mop, schema)
problems = []
phases = [s["phase"] for s in mop["steps"]]
cut = [s for s in mop["steps"] if s["phase"] == "1-mls-cutover"]
if [s["switch"] for s in cut] != ["fnts-fntc03-aggpe-mls01", "fnts-fntc03-aggpe-mls02"]:
    problems.append("MLS cutover steps: %s" % [s["switch"] for s in cut])
if "1-gateway-shutdown" in phases:
    problems.append("a manual gateway shutdown step is left")
if any(s.get("manual") for s in cut) or any(s.get("stage") != "playbooks/3_cutover.yml -e cutover=apply" for s in cut):
    problems.append("the cutover steps are not stage 3's")
if phases.index("2-deploy") < phases.index("1-mls-cutover"):
    problems.append("deploy before the cutover")
if mop["procedure"]["change_window"] != ["3_cutover", "4_push", "5_execute"]:
    problems.append("change window: %s" % mop["procedure"]["change_window"])
if problems:
    print("FAIL: MOP input: " + "; ".join(problems), file=sys.stderr)
    sys.exit(1)
PY

# Out of order: nothing to execute before a push, nothing to verify before a change.
stage a5_early 5_execute 2
expect "$OUT/a5_early.log" "No change control (not pushed)"
stage a7_early 7_finalize 2
expect "$OUT/a7_early.log" "is not ready for this stage"

stage a2_plan 2_plan 0
expect "$OUT/a2_plan.log" "VLAN 3000: configlets generated, not pushed"
run_check "r['stages']['plan']['status'] == 'ok'" "2_plan recorded"
[ -n "$(ls "$ART"/reports/cvp_configlets/omaha/vlan3000/configs/ 2>/dev/null)" ] \
  || { echo "FAIL: 2_plan wrote no configlets" >&2; fail=1; }
if [ -s "$MOCK_CVP_LOG" ] && grep -q '"cv_configlet_v3"\|"cv_change_control_v3"' "$MOCK_CVP_LOG"; then
  echo "FAIL: CloudVision was changed before 4_push" >&2; fail=1
fi

stage a3_plan 3_cutover 0
expect "$OUT/a3_plan.log" "Dry run only."
run_check "not (r.get('cutover') or {}).get('applied_at')" "a dry run recorded a cutover"

stage a3_apply 3_cutover 0 -e cutover=apply
expect "$OUT/a3_apply.log" "VLAN 3000 has NO gateway"
run_check "r['cutover']['stage'] == 'before_push' and r['cutover']['mode'] == 'shutdown' and r['cutover']['applied_at']" \
  "3_cutover apply recorded (before_push, shutdown)"
run_check "r['cutover'].get('baseline_csv', '').endswith('vlan_3000_baseline.csv')" "baseline kept from before the shutdown"

stage a4_push 4_push 0
run_check "r['cloudvision']['change_control_id'] == 'mock-cc-vlan' and r['stages']['push']['status'] == 'ok'" \
  "4_push recorded the change control"
expect "$MOCK_CVP_LOG" '"module": "cv_configlet_v3"'
expect "$MOCK_CVP_LOG" '"state": "set"'
reject "$MOCK_CVP_LOG" '"state": "execute"'

stage a5_execute 5_execute 0
run_check "r['stages']['execute']['status'] == 'ok'" "5_execute recorded"

stage a6_verify 6_verify 0
run_check "(r.get('verify') or {}).get('outcome') == 'deployed_and_verified'" "6_verify passed"

stage a7_finalize 7_finalize 0
run_check "r['stages']['finalize']['status'] == 'ok'" "7_finalize recorded"
# Kept: nothing left to roll back.
stage a9_after_finalize 9_rollback 2
expect "$OUT/a9_after_finalize.log" "The MLS cutover for VLAN 3000 was kept"

# --- B. --limit skips the localhost gates: refused ---------------------------
rc=0
ansible-playbook -i "$MOCK_INV" playbooks/5_execute.yml -e vlan_id=3000 -e dc=omaha \
  -e vlan_db_dir="$OUT/vlans" -e artifacts_dir="$OUT/b" --limit dc_omaha > "$OUT/b_limit.log" 2>&1 || rc=$?
[ "$rc" -ne 0 ] || { echo "FAIL: a stage with --limit ran" >&2; fail=1; }
expect "$OUT/b_limit.log" "take no --limit"

# --- C. Roll back after the change control ----------------------------------
ART="$OUT/c"
export MOCK_CVP_LOG="$OUT/c_cvp.jsonl" MOCK_CLI_STATE_FILE="$OUT/c_cli_state"
rm -f "$MOCK_CVP_LOG" "$MOCK_CLI_STATE_FILE"
stage c1_discover 1_discover 0
stage c2_plan 2_plan 0
stage c9_nothing 9_rollback 2
expect "$OUT/c9_nothing.log" "nothing to roll back"
# Pushed before the cutover (allowed: the change control stays pending), but
# 5_execute refuses to let it run while the MLS gateway is still up.
stage c4_push 4_push 0
stage c5_early 5_execute 2
expect "$OUT/c5_early.log" "3_cutover"
stage c3_apply 3_cutover 0 -e cutover=apply
stage c5_execute 5_execute 0
# First run: the rollback change control is created, the run stops before the MLS.
stage c9_fabric 9_rollback 0
expect "$OUT/c9_fabric.log" "Rollback change control mock-cc-vlan is PENDING in CloudVision"
run_check "(r.get('fabric_rollback') or {}).get('change_control_name', '').startswith('ROLLBACK - ')" \
  "9_rollback recorded its rollback change control"
run_check "'cutover_rolled_back' not in r and r['cutover']['applied_at']" "the MLS rolled back before the fabric"
[ "$(grep -c '"state": "set"' "$MOCK_CVP_LOG")" -ge 2 ] \
  || { echo "FAIL: no rollback change control in CloudVision" >&2; fail=1; }
# Second run: the rollback change control completed, so the MLS follows.
stage c9_mls 9_rollback 0
run_check "r['fabric_rollback']['status'] == 'completed' and r['stages']['rollback_fabric']['status'] == 'ok'" \
  "the fabric rollback completed first"
run_check "r['cutover_rolled_back']['rolled_back_at'] and 'cutover' not in r and r['stages']['rollback']['status'] == 'ok'" \
  "then the MLS cutover was rolled back"

# --- D. sot_provider netbox: NetBox owns the facts, the git file is the overlay --
# The overlay keeps only the migration design (no VNI, VRF, prefix or gateway).
# Stage 2 freezes what NetBox said; a NetBox edit before stage 3 stops it; a
# NetBox outage inside the window (stage 4) changes nothing.
ART="$OUT/d"
export MOCK_CVP_LOG="$OUT/d_cvp.jsonl" MOCK_CLI_STATE_FILE="$OUT/d_cli_state"
rm -f "$MOCK_CVP_LOG" "$MOCK_CLI_STATE_FILE"
mkdir -p "$OUT/overlay/omaha"
python3 - "$OUT/vlans/omaha/3000_acme_app.yml" "$OUT/overlay/omaha/3000_acme_app.yml" <<'PY'
import sys, yaml
doc = yaml.safe_load(open(sys.argv[1], encoding="utf-8"))
del doc["evpn"]["l2"]
for key in ("subnets", "virtual_ip"):
    doc["gateway"].pop(key)
for key in ("gateway_ip", "prefixes", "vrf"):
    doc["routing"].pop(key)
yaml.safe_dump(doc, open(sys.argv[2], "w", encoding="utf-8"), sort_keys=False)
PY
NB_PORT="${MOCK_NETBOX_PORT:-18082}"
NB_PID=""
start_netbox() {
  python3 tests/mock_netbox/server.py "$NB_PORT" tests/mock_netbox/omaha_sot.json "$OUT/d_netbox.writes" &
  NB_PID=$!
  for _ in $(seq 50); do
    python3 -c "import socket; socket.create_connection(('127.0.0.1', $NB_PORT), 0.2)" 2>/dev/null && return 0
    sleep 0.1
  done
  echo "FAIL: mock NetBox did not start" >&2; fail=1
}
stop_netbox() { [ -n "$NB_PID" ] && kill "$NB_PID" 2>/dev/null; wait "$NB_PID" 2>/dev/null || true; NB_PID=""; }
trap 'stop_netbox; [ -n "${MOCK_OUT:-}" ] || rm -rf "$OUT"' EXIT
NB=(-e sot_provider=netbox -e netbox_url="http://127.0.0.1:$NB_PORT" -e netbox_token=test -e vlan_db_dir="$OUT/overlay")
start_netbox
stage d1_discover 1_discover 0 "${NB[@]}"
expect "$OUT/d1_discover.log" "Source of truth: netbox (read), NetBox objects:"
stage d2_plan 2_plan 0 "${NB[@]}"
run_check "r['sot']['provider'] == 'netbox' and r['sot']['record']['vni'] == 11002 and r['sot']['record']['vrf'] == 'v0000822a'" \
  "2_plan froze NetBox's VNI and VRF"
run_check "r['sot']['provenance']['vni'] == {'source': 'netbox', 'object': 'ipam.route_target', 'id': 640}" \
  "provenance of the VNI"
run_check "r['sot']['provenance']['gateway_leafs'] == {'source': 'git overlay'}" "design fields from the overlay"
expect "$ART/reports/cvp_configlets/omaha/vlan3000/configs/vxlan_vlan3000_fntc-aggacc-sw01.cfg" "vni 11002"
[ ! -s "$OUT/d_netbox.writes" ] || { echo "FAIL: NetBox was written to" >&2; cat "$OUT/d_netbox.writes" >&2; fail=1; }
# Someone moves the gateway IP in NetBox after the plan: stage 3 refuses.
python3 - "$NB_PORT" <<'PY'
import json, sys, urllib.request
req = urllib.request.Request("http://127.0.0.1:%s/api/ipam/ip-addresses/88/" % sys.argv[1], method="PATCH",
                             data=json.dumps({"address": "10.230.0.254/24", "last_updated": "2026-12-29T09:00:00Z"}).encode(),
                             headers={"Authorization": "Token test", "Content-Type": "application/json"})
urllib.request.urlopen(req).read()
PY
stage d3_drift 3_cutover 2 "${NB[@]}"
expect "$OUT/d3_drift.log" "changed since playbooks/2_plan.yml"
expect "$OUT/d3_drift.log" "gateway: \"10.230.0.1\" at the plan, \"10.230.0.254\" now"
run_check "not (r.get('cutover') or {}).get('applied_at')" "nothing applied after the drift stop"
# Put it back; NetBox down before stage 3: it stops too (nothing has changed yet).
stop_netbox
stage d3_down 3_cutover 2 "${NB[@]}"
expect "$OUT/d3_down.log" "There is no fallback to the git record"
start_netbox
stage d2_replan 2_plan 0 "${NB[@]}"
stage d3_apply 3_cutover 0 "${NB[@]}" -e cutover=apply
# Inside the window NetBox goes down: the push uses the frozen record.
stop_netbox
stage d4_push 4_push 0 "${NB[@]}"
run_check "r['stages']['push']['status'] == 'ok' and r['cloudvision']['change_control_id']" "4_push with NetBox down"
stage d9_rollback 9_rollback 0 "${NB[@]}"
# A production inventory pinned to NetBox refuses a git run without a reason.
stage d_git_refused 0_preflight 2 -e sot_provider_required=netbox -e sot_provider=git
expect "$OUT/d_git_refused.log" "break-glass"

if [ "$fail" -ne 0 ]; then
  echo "FAIL: stage pipeline mock (logs in $OUT; MOCK_OUT=<dir> keeps them)" >&2
  exit 1
fi
echo "OK: stages 0-7 and 9 ran in order against the mock (git and netbox sources), out-of-order runs, --limit and NetBox drift refused"
