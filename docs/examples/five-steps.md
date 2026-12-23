# Migrate a VLAN in five steps

Five playbooks. Step 5 runs first (before the push) and last (commit). Each takes the same two inputs and nothing else:

```bash
ansible-playbook -i inventory/hosts.yml playbooks/1_discover.yml -e vlan_id=3040 -e dc=omaha
```

`dc` picks the data center's switches (the inventory group `dc_<dc>`), so there is no `--limit`. Each step saves what the next one needs under `reports/workflow_state/` and ends by printing the next command. With `-e run_store_backend=git -e run_store_repo=<url>` (or in AAP) every step pulls the runs repository first and pushes its reports and run record when it ends, one commit per step (`VLAN 3040 omaha: 2 push to CloudVision`), so the steps can run on different machines or AAP jobs.

| Step | Playbook | What it does | Changes |
|---|---|---|---|
| Step | Playbook | What it does | Changes |
|---|---|---|---|
| 1 | `playbooks/1_discover.yml` | Reads every switch in the data center. Writes the report, the endpoint baseline and a starter VLAN record. Previews the L2 loop guard | Nothing |
| 5 | `playbooks/5_prune_mls.yml -e prune=apply` | The MLS cutover, before the push: on the MLS only, the VLAN off its trunks and the gateway SVI shut. Keeps the endpoint baseline taken just before the shutdown | The legacy MLS. **The VLAN has no gateway from here until step 3's change control completes** |
| 2 | `playbooks/2_push_to_cvp.yml` | Preflight (refuses a target leaf CloudVision reports out of compliance: reconcile first), discovery again, readiness check, L2 loop guard, configlets, pushed to CloudVision with one change control, left **pending** | CloudVision only. No switch |
| 3 | `playbooks/3_deploy.yml` | Refuses until step 5 ran. Prints the kill switch and what to watch, then waits while you approve and execute the change control in CloudVision | The leaves, through CloudVision |
| 4 | `playbooks/4_verify.yml` | Checks the leaves (VNI, EVPN, MAC/ARP, a ping to every endpoint of the baseline), discovers again, compares every endpoint before and after, prune dry run, summary | Nothing |
| 5 | `playbooks/5_prune_mls.yml -e prune=commit` | Keeps the MLS cutover (saved to startup-config); `-e prune=rollback` undoes it | The legacy MLS |

The MLS cutover runs **before the push** (`mls_cutover_stage: before_push`, the default since Dec 23 2026). The legacy L2 is isolated and its gateway shut before any leaf maps the VLAN, so the change control never meets a live MLS gateway. The cost is an outage: the VLAN has no gateway between step 5's apply and the end of step 3's change control. Run 5, 2 and 3 in one change window. `-e push=false` on step 2 (configlets only, no switch) can run any time before the window to review the configlets.

```text
1_discover -> 5 -e prune=apply -> 2_push_to_cvp -> 3_deploy -> 4_verify -> 5 -e prune=commit
              (trunks, gateway     (pending CC)     (execute    (anycast     (keeps it; -e prune=rollback undoes it)
               shut: no gateway                      the CC)     gateway)
               from here)
later:        5 -e advanced=true -e prune=apply  ->  5 -e prune=commit   (SVI and VLAN removed, after step 4 passed)
```

The earlier order (push, change control, then the shutdown under a commit timer) is still there: `-e mls_cutover_stage=after_change_control` (or in `inventory/group_vars/all/main.yml`). Then it is `2, 3, 5 -e prune=apply, 4, 5 -e prune=commit`, and the MLS gateway stays up until the change control completed.

## Step 1: discover

```bash
ansible-playbook -i inventory/hosts.yml playbooks/1_discover.yml -e vlan_id=3040 -e dc=omaha
```

Read-only. The last lines say what the VLAN record needs:

- **No record yet:** the path of the starter record. Copy it to `vars/vlans/<dc>/` and check the file name (slug), `evpn.l2.vni` (NetBox is off, so the record is the only source), the participating leaves and the gateway mode. Commit it.
- **L2 loop guard:** the leaf-to-MLS trunks found. For an L3 VLAN with an anycast gateway (the default), every leaf that gets the VNI loses the VLAN from its MLS trunk in the change control: nothing to add. For an L2 VLAN with more than one leaf pair on the MLS, add `legacy_interconnect: [<leaf>, <leaf>]` to the record (see [loop-guard.md](loop-guard.md)).

Run step 1 again after editing the record to see the guard with your record.

## Step 5, first part: the MLS cutover (before the push)

In the change window, right before step 2:

```bash
ansible-playbook -i inventory/hosts.yml playbooks/5_prune_mls.yml -e vlan_id=3040 -e dc=omaha              # dry run first
ansible-playbook -i inventory/hosts.yml playbooks/5_prune_mls.yml -e vlan_id=3040 -e dc=omaha -e prune=apply
```

It discovers the VLAN again, keeps that endpoint baseline (`reports/workflow_state/vlan_<id>_baseline.csv`: once the SVI is shut the MLS ARP table empties, so steps 2 and 4 use this one), takes the VLAN off the MLS trunks and shuts the gateway SVI. From here the VLAN has **no gateway** until the change control completes.

- NX-OS: a checkpoint first, nothing saved.
- EOS: committed at once, **no commit timer**. The change must stay through the push and the change control, whose approval can take any time; a timer that expired after the anycast gateway went live would bring the MLS gateway back next to it (two gateways, and the VLAN back on the MLS trunks). The exact inverse (`switchport trunk allowed vlan add <id>`, `no shutdown`) is recorded, and `-e prune=rollback` applies it in its own session. Not saved to startup-config until `-e prune=commit`.

The fabric check after the apply is skipped (the fabric has nothing yet); step 4 checks it. Details in [Step 5](#step-5-prune-the-mls).

## Step 2: push to CloudVision

```bash
ansible-playbook -i inventory/hosts.yml playbooks/2_push_to_cvp.yml -e vlan_id=3040 -e dc=omaha
```

Stops before CloudVision on a blocker, a VLAN not in the VLAN DB, a target switch CloudVision does not manage, or a cutover that would loop. The configlets come from the VLAN record (gateway mode, gateway leaves, subnet), so a shut MLS SVI does not change them; checked against the Omaha mock with the MLS SVIs shut: identical configlets. For an anycast gateway VLAN, each leaf's configlet takes the VLAN off its MLS trunk just before the VNI mapping, so the leaves leave the legacy L2 in the change control itself. The record is your answer to discovery's open decisions: they are listed, they do not stop the run. Ends with the change control **pending**: no switch has changed.

To review the configlets first: `-e push=false` (they are under `reports/cvp_configlets/<dc>/vlan<id>/`), then run it again without it.

## Step 3: deploy

```bash
ansible-playbook -i inventory/hosts.yml playbooks/3_deploy.yml -e vlan_id=3040 -e dc=omaha
```

Start it, then approve and execute the change control in CloudVision. It refuses while step 5 has not run (`mls_cutover_stage: before_push`): do not execute the change control before the MLS cutover. Before it waits it prints:

- the interconnect it keeps and the trunks the change cuts;
- what to watch on the MLS (STP topology changes, MAC moves, the interconnect's rates);
- the kill switch: `playbooks/core/loop_break.yml -e vlan_id=3040 -e dc=omaha -e loop_break=confirm`.

It waits up to 4 hours (`cvp_change_control_wait_minutes`). Still not executed by then: it fails; run it again once it has been. Failed in CloudVision: it fails with CloudVision's error, and the VLAN still has no gateway: restore the MLS with `5_prune_mls.yml ... -e prune=rollback` (the fabric has no gateway, so this is safe).

## Step 4: verify

```bash
ansible-playbook -i inventory/hosts.yml playbooks/4_verify.yml -e vlan_id=3040 -e dc=omaha
```

Read-only. The outcome you want is `deployed_and_verified`. Check the endpoint comparison CSV it names (`reports/<dc>/_runs/migrate_vlan<id>_endpoints_<ts>.csv`): `missing`, `ping_failed` and `mac_changed` are problems. On a pass it prints the lines to add to the record (`deployed: true`, `legacy_trunk_cuts`); commit them, and keep the MLS shutdown: `5_prune_mls.yml ... -e prune=commit` (the summary prints it).

If it goes wrong after the change control: first roll back the change control in CloudVision (the rollback configlet removes the VNI and the anycast gateway and puts the VLAN back on the cut trunks), then undo the MLS cutover (`5_prune_mls.yml ... -e prune=rollback`). The other way round, the MLS gateway comes back while the anycast gateway still answers.

## Step 5: prune the MLS

```bash
ansible-playbook -i inventory/hosts.yml playbooks/5_prune_mls.yml -e vlan_id=3040 -e dc=omaha
```

| Add | What happens |
|---|---|
| nothing | Dry run: what each MLS would get, or why it waits (`reports/<dc>/_prune/prune_dry_run_<ts>.md`) |
| `-e prune=apply` | Applies what is ready. NX-OS: a checkpoint first, nothing saved. EOS before the push: committed at once with its inverse recorded. EOS after the change control (and `advanced=true`): a configure session with a commit timer (60 minutes by default so step 4 fits inside it, 20 with `advanced=true`; `-e commit_timer=HH:MM:SS` to change it), then a fabric check that rolls back by itself on a failure |
| `-e prune=commit` | Keeps it (NX-OS and EOS committed at once: `copy running-config startup-config`; EOS with a timer: session commit) |
| `-e prune=rollback` | Undoes it (NX-OS rollback to the checkpoint; EOS the recorded inverse, or session abort while the timer runs). Also forgets the cutover baseline |

Before the push nothing else is required. With `mls_cutover_stage: after_change_control`, `prune=apply` needs the change control completed (step 3). Once the change control has completed, the cutover is the after-the-change-control one whatever the stage says. With `advanced=true` it needs step 4's outcome `deployed_and_verified` with no endpoint problems. After checking by hand: `-e verified_by_hand=true`.

Only the legacy MLS switches are changed (the leaves leave the legacy L2 in the change control). On each MLS that still carries the VLAN:

| | Default | `-e advanced=true` |
|---|---|---|
| 1 | The VLAN off every trunk to other switches (`switchport trunk allowed vlan remove <id>`). The vPC / MLAG peer-link is kept | Same |
| 2 | Shut the gateway: `interface Vlan<id>` / `shutdown` | `no interface Vlan<id>` |
| 3 | | `no vlan <id>` |

An MLS waits (its CLI is shown, nothing is sent) while it still has endpoints on the VLAN on its own ports (re-home them first), and, after the change control only, while no leaf maps the VLAN to a VNI. Other legacy switches are not touched.

`advanced=true` can follow later, after step 4 passed (run the dry run with it first): the trunks are already gone, so it removes the SVI and the VLAN, under a commit timer.

## Options

| Variable | Step | Default | Effect |
|---|---|---|---|
| `push` | 2 | `true` | `false` generates the configlets without pushing |
| `migrate_netbox` | 2, 4 | `false` | `true` reads the VNI and route targets from NetBox too |
| `loop_risk_accepted` | 2 | `false` | Push despite an L2 loop guard blocker |
| `cvp_change_control_wait_minutes` | 3 | `240` | How long step 3 waits |
| `prune` | 5 | `plan` | `apply`, `commit`, `rollback` |
| `advanced` | 5 | `false` | `true` removes the SVI and the VLAN on the MLS instead of shutting the SVI |
| `commit_timer` | 5 | `01:00:00` (`00:20:00` with `advanced`) | EOS commit timer for `prune=apply` after the change control (not used before the push) |
| `mls_cutover_stage` | 2, 3, 5 | `before_push` | `after_change_control`: the earlier order (2, 3, then 5 under a commit timer) |
| `verified_by_hand` | 3, 5 | `false` | Step 3: wait for the change control without the MLS cutover. Step 5: apply without the completed change control (`after_change_control`) or step 4's pass (`advanced`) |

The same work as one command, without stopping between steps: [migrate-vlan.md](migrate-vlan.md).

Back to [examples](README.md).
