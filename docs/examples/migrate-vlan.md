# Migrate a VLAN in one command

`playbooks/core/migrate_vlan.yml` runs the stages back to back for one VLAN. It is the stage playbooks themselves ([stages.md](stages.md)), so it writes the same run record and stops at the same gates; whatever it stops on, you carry on with that stage's own command.

```bash
# 0 preflight, 1 discover, 2 plan: configlets for review, nothing changes
ansible-playbook -i inventory/hosts.yml playbooks/core/migrate_vlan.yml -e vlan_id=3000 -e dc=omaha

# In the change window: the same, then 3 cutover, 4 push, 5 execute, 6 verify
ansible-playbook -i inventory/hosts.yml playbooks/core/migrate_vlan.yml -e vlan_id=3000 -e dc=omaha \
  -e migrate_through=verify
```

Then keep the cutover with `playbooks/7_finalize.yml`, or undo it with `playbooks/9_rollback.yml` (same two inputs).

> **Changed Dec 2026.** It used to take `-e manual_vlan_id -e manual_data_center --limit dc_<dc>`, pushed by default, skipped the MLS cutover and kept no run record. Those inputs now stop with the new command line.

## What the run does

| Stage | What happens | Stops the run when |
|---|---|---|
| 0 preflight | Every switch in scope answers with the right OS; CloudVision knows the target switches; NetBox answers (with `migrate_netbox=true`) | Any check fails |
| 1 discover | Reports, endpoint baseline, MOP input, VLAN record draft. Starts the run record | — |
| 2 plan | Readiness gate, then the configlets under `reports/cvp_configlets/<dc>/vlan<id>/`. Nothing pushed | A blocker, an open decision, a VLAN not in the VLAN DB, an L2 loop guard blocker |
| 3 cutover | (`migrate_through=verify`) VLAN off the MLS trunks, SVI shut: **the VLAN has no gateway until the change control runs** | The MLS refuses the change |
| 4 push | Configlets to CloudVision, one pending change control | CloudVision refuses (compliance gate, unknown switch) |
| 5 execute | Waits for you to approve and execute the change control in CloudVision (up to `cvp_change_control_wait_minutes`) | It fails, or is still pending at the timeout: run `5_execute.yml` again once executed |
| 6 verify | Fabric checks and the before/after endpoint comparison; the outcome goes in the run | Verification fails (then: fix forward, or `9_rollback.yml`) |

With `mls_cutover_stage: after_change_control` the cutover runs after stage 5 instead, as in the stages.

## Open decisions

Discovery records what a person has to decide as `decision` findings in the MOP input (`<vlan>_mop_input_<ts>.json`): the VNI when NetBox has none, the gateway mode, naming. The run stops on them:

```text
NOT READY: VLAN 3000
1 decision(s) are open. Answer them in the VLAN record, then run again with -e migrate_decisions_reviewed=true.
VLAN 3000 [D-01] ...
```

Settle each one in the VLAN record (or in NetBox for the VNI), then run again with `-e migrate_decisions_reviewed=true`. A VNI that NetBox supplies is not a decision. **Blockers** always stop the run, even with that flag. High risks are listed and do not stop it. Put them in the MOP.

## Endpoints before and after

Every endpoint in the baseline (taken before the MLS cutover) is looked up again by stage 6's discovery, with the verification pings. One row per endpoint in `migrate_vlan<id>_endpoints_<ts>.csv`:

| Status | Meaning |
|---|---|
| `same_port` | Learned on the same switch port |
| `moved` | Learned on another edge port (expected for hosts re-cabled to fabric leaves) |
| `not_located` | Still in ARP or the MAC tables, but only on trunks or in no MAC table (`after_location`) |
| `mac_only` | No ARP entry any more; the MAC is still learned |
| `reachable_not_learned` | In no table, but answered the ping |
| `mac_changed` | **Check:** the IP now answers from another MAC |
| `ping_failed` | **Check:** in the tables, but did not answer the ping |
| `missing` | **Check:** in no table and no ping answer (`note` says when it was already intermittent before) |

The last three are counted as problems in the summary and on screen (`Endpoints: 40 same_port, 1 missing; check 1 in ...csv`). Quiet hosts age out of the tables, so look at the CSV before you prune. Endpoints seen only after the change are counted as `new`.

## Options

| Variable | Default | Effect |
|---|---|---|
| `migrate_through` | `plan` | `verify` goes on through the cutover, push, change control and verify |
| `migrate_decisions_reviewed` | `false` | `true` once every open decision is settled in the record |
| `migrate_netbox` | `false` | `true` reads the VNI and route targets from NetBox too |
| `loop_risk_accepted` | `false` | Plan or push despite an L2 loop guard blocker |
| `advanced` | `false` | The cutover removes the SVI and the VLAN on the MLS instead of shutting the SVI |
| `cvp_change_control_wait_minutes` | `240` | How long stage 5 waits |

Every stage option in [stages.md](stages.md#options) passes through.

## L2 loop guard

For an L3 VLAN with an anycast gateway, every leaf that gets the VNI loses the VLAN from its MLS trunk in the change control, and the MLS is pruned from its side afterwards. For an L2 VLAN trunked to more than one leaf pair, the deploy keeps exactly one EVPN-legacy bridge: name it in the record (`legacy_interconnect`), and every other leaf that gets the VNI loses the VLAN from its MLS trunk in the same configlet. The run stops before CloudVision otherwise. Keep the `loop_break.yml` kill switch ready in the window. See [loop-guard.md](loop-guard.md).

## Before the first run

| What | Where |
|---|---|
| Switch credentials | `inventory/group_vars/all/vault.yml` (from `vault.yml.example`) or AAP credentials |
| CloudVision token | `vault_cvp_token`. The `CVAAS` host and its connection settings are in `inventory/group_vars/CVAAS/cvaas_auth.yml` (CVaaS by default; the on-prem settings are noted there) |
| NetBox | `netbox_url` and `netbox_token` (vault). Only read access is needed |
| NetBox L2VPN | A VXLAN-EVPN L2VPN whose **identifier is the VNI**, with one import and one export target, and a termination on the VLAN. Without it, the VNI must be in the VLAN record |
| VLAN record | `vars/vlans/<dc>/<vid>_<slug>.yml` with `target_switches` and the gateway settings. See [vars/vlans/README.md](../../vars/vlans/README.md) |

No VLAN record yet? Run the command anyway. Discovery writes a starter record (`<vid>_<slug>.yml`) next to its report, and the readiness check stops with `VLAN <id> is not in the VLAN DB`. Review the starter record, decide what it leaves open (gateway mode and leaves), copy it to `vars/vlans/<dc>/`, and run again.

VLAN IDs repeat across NetBox VLAN groups. `inventory/group_vars/all/main.yml` scopes the lookup to each data center's group:

```yaml
netbox_vlan_query_by_dc:
  omaha: {group: omaha-datacenter}
  lisle: {group: lisle-datacenter}
```

## Run it once against a real VLAN, read-only

Before the first real push, collect the data this was built against mocks for
(switch outputs, NetBox L2VPN answers, CloudVision device list): see
[collect-validation-data.md](collect-validation-data.md).

Back to [examples](README.md).
