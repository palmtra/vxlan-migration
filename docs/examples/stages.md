# Migrate a VLAN in stages

Numbered stage playbooks, run in execution order. Each takes the same two inputs and nothing else:

```bash
ansible-playbook -i inventory/hosts.yml playbooks/0_preflight.yml -e vlan_id=3040 -e dc=omaha
```

`dc` picks the data center's switches (the inventory group `dc_<dc>`), so there is no `--limit`. Each stage ends by printing the next command.

| Stage | Playbook | What it does | Changes |
|---|---|---|---|
| 0 | `0_preflight.yml` | Every switch answers and runs the expected OS; CloudVision manages the target leaves and reports them compliant; NetBox answers (`-e migrate_netbox=true`) | Nothing |
| 1 | `1_discover.yml` | Reads every switch in the data center. Writes the report, the endpoint baseline and a starter VLAN record. Previews the L2 loop guard. Begins the run record | Nothing |
| 2 | `2_plan.yml` | Discovery again, readiness check, L2 loop guard, the configlets under `reports/cvp_configlets/<dc>/vlan<id>/` for review | Nothing |
| 3 | `3_cutover.yml -e cutover=apply` | On the MLS only: the VLAN off its trunks, the gateway SVI shut. Keeps the endpoint baseline taken just before the shutdown | The legacy MLS. **The VLAN has no gateway from here until stage 5's change control completes** |
| 4 | `4_push.yml` | Preflight again, readiness, loop guard, configlets pushed to CloudVision with one change control, left **pending** | CloudVision only. No switch |
| 5 | `5_execute.yml` | Refuses until stage 3 ran. Prints the kill switch and what to watch, then waits while you approve and execute the change control in CloudVision | The leaves, through CloudVision |
| 6 | `6_verify.yml` | Checks the leaves (VNI, EVPN, MAC/ARP, a ping to every endpoint of the baseline), discovers again, compares every endpoint before and after, summary and outcome | Nothing |
| 7 | `7_finalize.yml` | After a passed verify: keeps the MLS cutover (saved to startup-config), closes the run, prints the lines for the VLAN record | The legacy MLS (save) |
| 9 | `9_rollback.yml` | Rolls back, fabric first: once the change control has run, a rollback change control in CloudVision (run it again after executing it there), then the MLS gateway |

```text
0_preflight -> 1_discover -> 2_plan  ->  [change window: 3_cutover -e cutover=apply -> 4_push -> 5_execute]  ->  6_verify -> 7_finalize
                                          (no gateway from 3 until 5's change control completes)                  (9_rollback on failure)
later: 3_cutover -e advanced=true -e cutover=apply -> 7_finalize   (SVI and VLAN removed, after 6 passed)
```

The MLS cutover runs **before the push** (`mls_cutover_stage: before_push`, the default since Dec 23 2026). The legacy L2 is isolated and its gateway shut before any leaf maps the VLAN, so the change control never meets a live MLS gateway. The cost is an outage: the VLAN has no gateway between stage 3's apply and the end of stage 5's change control. Run 3, 4 and 5 in one change window. Stages 0 to 2 change nothing and can run days before.

The earlier order is still there: `-e mls_cutover_stage=after_change_control` (or in `inventory/group_vars/all/main.yml`). Then it is `4_push, 5_execute, 3_cutover -e cutover=apply, 6_verify, 7_finalize`, and the MLS gateway stays up until the change control completed.

## The run record

Every stage reads and writes one run record per VLAN: `reports/workflow_state/vlan_<id>_migration.json` ([schema](../../schemas/migration_run.schema.json), `roles/migration_run`). It holds the plan (gate, record, loop guard), the cutover, the change control, the verify outcome and the last result of each stage. A stage checks the record before it acts and refuses with what to run first, so running one out of order changes nothing. `-e verified_by_hand=true` skips the checks a stage allows to be skipped, with a warning.

`1_discover` begins a run. A run that has already changed something (cutover applied, change control created) is kept, because discovery is often run again in the middle of a migration; `-e migration_run_new=true` archives it under `workflow_state/archive/` and starts over (after a rollback).

With `-e run_store_backend=git -e run_store_repo=<url>` (or in AAP) every stage pulls the runs repository first and pushes its reports and run record when it ends, one commit per stage (`VLAN 3040 omaha: 4 push to CloudVision`), so the stages can run on different machines or AAP jobs.

## Stage 0: preflight

Read-only. Fails on a switch that does not answer or runs another OS, a target leaf CloudVision does not manage or reports out of compliance (reconcile first), and NetBox not answering when it is on. A VLAN not in the VLAN DB yet is a warning: stage 1 writes its starter record.

## Stage 1: discover

Read-only. The last lines say what the VLAN record needs:

- **No record yet:** the path of the starter record. Copy it to `vars/vlans/<dc>/` and check the file name (slug), `evpn.l2.vni` (NetBox is off, so the record is the only source), the participating leaves and the gateway mode. Commit it.
- **L2 loop guard:** the leaf-to-MLS trunks found. For an L3 VLAN with an anycast gateway (the default), every leaf that gets the VNI loses the VLAN from its MLS trunk in the change control: nothing to add. For an L2 VLAN with more than one leaf pair on the MLS, add `legacy_interconnect: [<leaf>, <leaf>]` to the record (see [loop-guard.md](loop-guard.md)).

Run stage 1 again after editing the record to see the guard with your record.

## Stage 2: plan

Stops on a blocker, a VLAN not in the VLAN DB, or a cutover that would loop. Writes the configlets under `reports/cvp_configlets/<dc>/vlan<id>/` and records the plan in the run. Nothing is pushed. The record is your answer to discovery's open decisions: they are listed, they do not stop the run. Review the configlets before the window.

## Stage 3: the MLS cutover

In the change window, right before stage 4:

```bash
ansible-playbook -i inventory/hosts.yml playbooks/3_cutover.yml -e vlan_id=3040 -e dc=omaha                   # dry run first
ansible-playbook -i inventory/hosts.yml playbooks/3_cutover.yml -e vlan_id=3040 -e dc=omaha -e cutover=apply
```

It discovers the VLAN again, keeps that endpoint baseline in the run (and `reports/workflow_state/vlan_<id>_baseline.csv`: once the SVI is shut the MLS ARP table empties, so stages 4 and 6 use this one), takes the VLAN off the MLS trunks and shuts the gateway SVI. From here the VLAN has **no gateway** until the change control completes.

- NX-OS: a checkpoint first, nothing saved.
- EOS: committed at once, **no commit timer**. The change must stay through the push and the change control, whose approval can take any time; a timer that expired after the anycast gateway went live would bring the MLS gateway back next to it (two gateways, and the VLAN back on the MLS trunks). The exact inverse (`switchport trunk allowed vlan add <id>`, `no shutdown`) is recorded, and stage 9 applies it in its own session. Not saved to startup-config until stage 7.

The fabric check after the apply is skipped (the fabric has nothing yet); stage 6 checks it.

Only the legacy MLS switches are changed (the leaves leave the legacy L2 in the change control). On each MLS that still carries the VLAN:

| | Default | `-e advanced=true` |
|---|---|---|
| 1 | The VLAN off every trunk to other switches (`switchport trunk allowed vlan remove <id>`). The vPC / MLAG peer-link is kept | Same |
| 2 | Shut the gateway: `interface Vlan<id>` / `shutdown` | `no interface Vlan<id>` |
| 3 | | `no vlan <id>` |

An MLS waits (its CLI is shown, nothing is sent) while it still has endpoints on the VLAN on its own ports (re-home them first), and, after the change control only, while no leaf maps the VLAN to a VNI. Other legacy switches are not touched.

`advanced=true` follows later, after stage 6 passed (run the dry run with it first): the trunks are already gone, so it removes the SVI and the VLAN, under a commit timer (60 minutes by default, 20 with `advanced`; `-e commit_timer=HH:MM:SS`); keep it with stage 7.

## Stage 4: push to CloudVision

Preflight again, then the plan again with the push. Stops before CloudVision on a blocker, a target switch CloudVision does not manage or reports out of compliance, or a cutover that would loop. The configlets come from the VLAN record (gateway mode, gateway leaves, subnet), so the shut MLS SVI does not change them (checked against the Omaha mock with the MLS SVIs shut: identical configlets). For an anycast gateway VLAN, each leaf's configlet takes the VLAN off its MLS trunk just before the VNI mapping, so the leaves leave the legacy L2 in the change control itself. Ends with the change control **pending**: no switch has changed.

## Stage 5: execute the change control

Start it, then approve and execute the change control in CloudVision. It refuses while stage 3 has not run (`mls_cutover_stage: before_push`): do not execute the change control before the MLS cutover. Before it waits it prints:

- the interconnect it keeps and the trunks the change cuts;
- what to watch (STP topology changes, MAC moves, the interconnect's rates);
- the kill switch: `playbooks/core/loop_break.yml -e vlan_id=3040 -e dc=omaha -e loop_break=confirm`.

It waits up to 4 hours (`cvp_change_control_wait_minutes`). Still not executed by then: it fails; run it again once it has been. Failed in CloudVision: it fails with CloudVision's error, and the VLAN still has no gateway: restore the MLS with stage 9 (the fabric has no gateway, so this is safe).

## Stage 6: verify

Read-only. The outcome you want is `deployed_and_verified` with no endpoint problems. Check the endpoint comparison CSV it names (`reports/<dc>/_runs/migrate_vlan<id>_endpoints_<ts>.csv`): `missing`, `ping_failed` and `mac_changed` are problems. The outcome goes into the run record; stage 7 needs it.

If it goes wrong after the change control, stage 9 rolls back (below). The fabric side has to go first: the other way round, the MLS gateway comes back while the anycast gateway still answers.

## Stage 7: finalize

Needs the cutover applied, the change control completed and a passed verify (`-e verified_by_hand=true` after checking by hand). Saves the MLS change (NX-OS and EOS committed at once: `copy running-config startup-config`; EOS under a timer: session commit), closes the run and prints the lines to commit to the VLAN record (`deployed: true`, `legacy_trunk_cuts`).

## Stage 9: rollback

Rolls back in the only safe order and keeps its place in the run record, so you run the same command until it is done:

1. **Fabric**, only once the change control has run (the anycast gateway is live). Renders the rollback configlets (`roles/cvp_rollback`: the same configlet names with `no ...` lines that remove the VNI and the SVI, and put the VLAN back on any trunks the loop guard cut), pushes them and creates a rollback change control. No switch changes until you approve and execute it in CloudVision. The run stops there.
2. **Run it again.** It waits for the rollback change control (up to `cvp_change_control_wait_minutes`). Still not executed: it says so and changes nothing. Failed: it says why; the next run creates a new one.
3. **MLS**, in the same run once the fabric side is gone: NX-OS rollback to the checkpoint; EOS the recorded inverse, or session abort while a timer runs. Clears the cutover from the run.

Before the change control ran (failed push, failed or rejected change control) it goes straight to step 3. `-e rollback_dry_run=true` renders the rollback configlets to `reports/cvp_configlets/<dc>/vlan<id>/rollback/` for review and stops. `-e fabric_rolled_back=true` skips steps 1 and 2 when you removed the fabric side by hand.

It refuses after stage 7 kept the cutover, and it does not roll the fabric back itself when the change control created no task (`no_change`: that config was on the switches before this run). To try again afterwards: stage 1 with `-e migration_run_new=true`.

## Change ticket notes

With `itsm_provider: servicenow` (in AAP, attaching the ServiceNow credential sets it), every stage ends with a work note on the change ticket: the stage, its status, and what matters for it (the change control and its state, the verify outcome, the rollback change control). Give the ticket once, to any stage: `-e change_ticket=<change_request sys_id>`; the run record keeps it (`itsm.ticket`). `itsm_servicenow_states` can move the ticket's state on `cutover_done`, `finalized` or `rolled_back` (instance-specific numbers). A failed update never fails the stage unless `itsm_required: true`. A stage that fails before its end posts nothing: AAP shows the failure in the workflow.

## Options

| Variable | Stage | Default | Effect |
|---|---|---|---|
| `migrate_netbox` | 0, 2, 4 | `false` | `true` reads the VNI and route targets from NetBox too |
| `loop_risk_accepted` | 2, 4 | `false` | Plan or push despite an L2 loop guard blocker |
| `migration_run_new` | 1 | `false` | Archive a run in flight and start over |
| `cutover` | 3 | `plan` | `apply` |
| `advanced` | 3 | `false` | `true` removes the SVI and the VLAN on the MLS instead of shutting the SVI |
| `commit_timer` | 3 | `01:00:00` (`00:20:00` with `advanced`) | EOS commit timer after the change control (not used before the push) |
| `cvp_change_control_wait_minutes` | 5 | `240` | How long stage 5 waits |
| `mls_cutover_stage` | 3, 4, 5 | `before_push` | `after_change_control`: the earlier order (4, 5, then 3 under a commit timer) |
| `verified_by_hand` | 3, 5, 6, 7 | `false` | Skips the run-record checks that allow it, after checking by hand |
| `change_ticket` | any | | Change ticket for the work notes (ServiceNow sys_id); kept in the run record |
| `rollback_dry_run` | 9 | `false` | Render the rollback configlets for review, touch nothing |
| `fabric_rolled_back` | 9 | `false` | The fabric side was removed by hand in CloudVision: skip the rollback change control |

The same work as one command, without stopping between stages: [migrate-vlan.md](migrate-vlan.md).

Back to [examples](README.md).
