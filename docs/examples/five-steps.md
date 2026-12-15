# Migrate a VLAN in five steps

Five playbooks, run in order. Each takes the same two inputs and nothing else:

```bash
ansible-playbook -i inventory/hosts.yml playbooks/1_discover.yml -e vlan_id=3040 -e dc=omaha
```

`dc` picks the data center's switches (the inventory group `dc_<dc>`), so there is no `--limit`. Each step saves what the next one needs under `reports/workflow_state/` and ends by printing the next command.

| Step | Playbook | What it does | Changes |
|---|---|---|---|
| 1 | `playbooks/1_discover.yml` | Reads every switch in the data center. Writes the report, the endpoint baseline and a starter VLAN record. Previews the L2 loop guard | Nothing |
| 2 | `playbooks/2_push_to_cvp.yml` | Preflight, discovery again (the baseline), readiness check, L2 loop guard, configlets, pushed to CloudVision with one change control, left **pending** | CloudVision only. No switch |
| 3 | `playbooks/3_deploy.yml` | Prints the kill switch and what to watch, then waits while you approve and execute the change control in CloudVision | The leaves, through CloudVision |
| 4 | `playbooks/4_verify.yml` | Checks the leaves (VNI, EVPN, MAC/ARP, a ping to every endpoint), discovers again, compares every endpoint before and after, prune dry run, summary | Nothing |
| 5 | `playbooks/5_prune_mls.yml` | Prunes the legacy side, with rollback | The legacy switches |

## Step 1: discover

```bash
ansible-playbook -i inventory/hosts.yml playbooks/1_discover.yml -e vlan_id=3040 -e dc=omaha
```

Read-only. The last lines say what the VLAN record needs:

- **No record yet:** the path of the starter record. Copy it to `vars/vlans/<dc>/` and check the file name (slug), `evpn.l2.vni` (NetBox is off, so the record is the only source), the participating leaves and the gateway mode. Commit it.
- **L2 loop guard:** the EVPN-legacy bridges found. With more than one, add `legacy_interconnect: [<leaf>, <leaf>]` to the record (see [loop-guard.md](loop-guard.md)).

Run step 1 again after editing the record to see the guard with your record.

## Step 2: push to CloudVision

```bash
ansible-playbook -i inventory/hosts.yml playbooks/2_push_to_cvp.yml -e vlan_id=3040 -e dc=omaha
```

Stops before CloudVision on a blocker, a VLAN not in the VLAN DB, a target switch CloudVision does not manage, or a cutover that would loop. The record is your answer to discovery's open decisions: they are listed, they do not stop the run. Ends with the change control **pending**: no switch has changed.

To review the configlets first: `-e push=false` (they are under `reports/cvp_configlets/<dc>/vlan<id>/`), then run it again without it.

## Step 3: deploy

```bash
ansible-playbook -i inventory/hosts.yml playbooks/3_deploy.yml -e vlan_id=3040 -e dc=omaha
```

Start it, then approve and execute the change control in CloudVision. Before it waits it prints:

- the interconnect it keeps and the trunks the change cuts;
- what to watch on the MLS (STP topology changes, MAC moves, the interconnect's rates);
- the kill switch: `playbooks/core/loop_break.yml -e vlan_id=3040 -e dc=omaha -e loop_break=confirm`.

It waits up to 4 hours (`cvp_change_control_wait_minutes`). Still not executed by then: it fails; run it again once it has been. Failed in CloudVision: it fails with CloudVision's error.

## Step 4: verify

```bash
ansible-playbook -i inventory/hosts.yml playbooks/4_verify.yml -e vlan_id=3040 -e dc=omaha
```

Read-only. The outcome you want is `deployed_and_verified`. Check the endpoint comparison CSV it names (`reports/<dc>/_runs/migrate_vlan<id>_endpoints_<ts>.csv`): `missing`, `ping_failed` and `mac_changed` are problems. On a pass it prints the lines to add to the record (`deployed: true`, `legacy_trunk_cuts`); commit them.

If it goes wrong: roll back the change control in CloudVision. The rollback configlet removes the VNI and puts the VLAN back on the cut trunks.

## Step 5: prune the MLS

```bash
ansible-playbook -i inventory/hosts.yml playbooks/5_prune_mls.yml -e vlan_id=3040 -e dc=omaha
```

| Add | What happens |
|---|---|
| nothing | Dry run: what would be pruned now, and what waits and why (`reports/<dc>/_prune/prune_dry_run_<ts>.md`) |
| `-e prune=apply` | Applies what is ready. NX-OS: a checkpoint first, nothing saved. EOS: a configure session with a 20-minute commit timer. Then checks the fabric; if that fails it rolls back by itself |
| `-e prune=commit` | Keeps it (NX-OS `copy running-config startup-config`, EOS session commit) |
| `-e prune=rollback` | Undoes it (NX-OS rollback to the checkpoint, EOS session abort) |

`prune=apply` needs step 4's outcome `deployed_and_verified` with no endpoint problems. After checking by hand instead: `-e verified_by_hand=true`.

The legacy side comes off in phases: the links to switches that are not VTEPs, then the teardown, the source gateways (the MLS SVI) last. A source gateway waits until its SVI is shut (`blocked_until_gateway_moved`: shut it by hand in the window). After each `commit`, run the dry run again: what it still lists is the next phase. Details: [prune-vlan.md](prune-vlan.md).

## Options

| Variable | Step | Default | Effect |
|---|---|---|---|
| `push` | 2 | `true` | `false` generates the configlets without pushing |
| `migrate_netbox` | 2, 4 | `false` | `true` reads the VNI and route targets from NetBox too |
| `loop_risk_accepted` | 2 | `false` | Push despite an L2 loop guard blocker |
| `cvp_change_control_wait_minutes` | 3 | `240` | How long step 3 waits |
| `prune` | 5 | `plan` | `apply`, `commit`, `rollback` |
| `verified_by_hand` | 5 | `false` | Apply without step 4's pass |

The same work as one command, without stopping between steps: [migrate-vlan.md](migrate-vlan.md).

Back to [examples](README.md).
