# L2 loop guard and kill switch

Keeps the cutover loop-free when the legacy MLS is trunked to the border leaves and other VTEPs with plain STP.

## Why there is a loop to guard against

Before the change, the VLAN is one legacy L2 domain (MLS plus plain trunks to the leaves) that STP keeps loop-free. When the change control maps the VLAN to a VNI, the overlay becomes a second L2 domain for the same VLAN. Every leaf pair that has the VNI **and** still carries the VLAN on its trunk to the MLS bridges the two, and so does a non-VTEP switch linked both to such a leaf and to the MLS.

- One bridge: fine. It is the interconnect that keeps the MLS gateway in reach during the migration.
- Two or more: a loop through the overlay from the moment the change control executes. STP does not see it: BPDUs do not cross VXLAN.

## Which rule applies

The record decides:

| VLAN | Rule |
|---|---|
| L3 with an anycast gateway (`service_type: l3`, `gateway_mode` `distributed_anycast` or `centralized_anycast`): the gateway moves into the fabric | **No bridge.** Every leaf that gets the VNI loses the VLAN from its MLS trunk in the change control. An anycast gateway leaf cannot stay on the legacy L2: the MLS gateway and the anycast gateway would answer for the same address in one L2 domain. The MLS is pruned from its own side in `3_cutover.yml` (trunks, gateway shut), before the push by default. See [Gateway moves into the fabric](#gateway-moves-into-the-fabric) |
| L2 (gateway outside the fabric) | **One bridge**, the designated interconnect (`legacy_interconnect`), below |

## Gateway moves into the fabric

```text
L2 loop guard for VLAN 3040: ok
EVPN-legacy bridges found: vtep 66.180.1.3 po3 (fntc-aggacc-sw05 Port-Channel3, fntc-aggacc-sw06 Port-Channel3); vtep 66.180.1.7 po45 (...)
Interconnect kept: none: the gateway moves into the fabric, every leaf leaves the legacy L2
Cut in the change (VLAN off the MLS trunk, same configlet as the VNI): fntc-aggacc-sw05 Port-Channel3; fntc-aggacc-sw06 Port-Channel3; fntc-aggacc-sw13 Port-Channel45; fntc-aggacc-sw14 Port-Channel45
```

It stops before CloudVision when:

| Blocker | Fix |
|---|---|
| `legacy_interconnect` is set | Remove it: no leaf stays on the legacy L2 |
| A non-VTEP switch attached to a leaf that gets the VNI and to the MLS: it would keep the two L2 domains joined, with two gateways answering for the same address | Take the VLAN off its MLS link before the change, or re-home it; or accept the risk for the run with `-e loop_risk_accepted=true` |

With `mls_cutover_stage: before_push` (the default) `3_cutover.yml` shuts the MLS gateway and prunes the MLS trunks before the push, so the change control never meets a live MLS gateway; the VLAN has no gateway until the change control completes. With `after_change_control`, from the change control until `3_cutover.yml` shuts the MLS gateway, the legacy side of the VLAN is cut off from the fabric and the MLS still has its SVI (and still advertises the subnet): run `3_cutover.yml -e cutover=apply` as soon as the change control completes, then `6_verify.yml`, then `7_finalize.yml`. Switches with endpoints that reach only the MLS are listed as a warning: they lose the gateway in the cutover.

The kill switch (safeguard 3) has nothing to cut in this mode: no leaf keeps an MLS trunk.

## The designated interconnect (L2 VLANs)

## Safeguard 1: the loop gate (before CloudVision)

`workflow_deploy.yml` (and so `migrate_vlan.yml`) counts the bridges from this run's discovery: leaf-to-MLS trunks carrying the VLAN on switches that get the VNI (one per MLS-side port-channel, so an MLAG pair's bundle counts once), plus non-VTEP switches attached to both domains. The run prints:

```text
L2 loop guard for VLAN 3040: ok
EVPN-legacy bridges found: mls po101 (oma01-blf01 Port-Channel10, oma01-blf02 Port-Channel10); mls po105 (fntc-aggacc-sw01 Port-Channel20, ...)
Interconnect kept: oma01-blf01 Port-Channel10; oma01-blf02 Port-Channel10
Cut in the change (VLAN off the MLS trunk, same configlet as the VNI): fntc-aggacc-sw01 Port-Channel20; fntc-aggacc-sw02 Port-Channel20
```

It stops before anything reaches CloudVision when:

| Blocker | Fix |
|---|---|
| Two or more bridges and no `legacy_interconnect` in the record | Name the one pair that keeps its MLS trunk (below) |
| `legacy_interconnect` names switches that do not get the VNI, or that have no trunk to the MLS carrying the VLAN | Name a pair that is in `target_switches` and linked to the MLS |
| A non-VTEP switch attached to a leaf that gets the VNI and to the MLS, on top of the interconnect | Cut its MLS link at the cutover by hand, or re-home it; or accept the risk for the run with `-e loop_risk_accepted=true` |

## Safeguard 2: one designated interconnect

In the VLAN record:

```yaml
legacy_interconnect: [oma01-blf01, oma01-blf02]
```

Every other leaf that gets the VNI has the VLAN taken off its MLS-facing trunk **in the same configlet** as the VNI mapping:

```text
interface Port-Channel20
   switchport trunk allowed vlan remove 3040
!
interface Vxlan1
   vxlan vlan 3040 vni 11040
```

So each leaf leaves the legacy domain in the same commit that joins it to the overlay. Its endpoints reach the legacy side through the designated interconnect. The CVP rollback configlet puts the VLAN back on those trunks (`switchport trunk allowed vlan add`) in the same configlet that removes the VNI.

With exactly one bridge discovered, it is used as the interconnect without naming it (the run warns, so you can make it explicit).

After the change control has run, the deploy prints the cuts. Add them to the record and commit it, next to `deployed: true`:

```yaml
legacy_trunk_cuts:
  fntc-aggacc-sw01: [Port-Channel20]
  fntc-aggacc-sw02: [Port-Channel20]
```

A Studios redeploy (`cvp_deploy_method: studios`) rebuilds each leaf's configlet from the deployed VLANs and reads them from there, and so does a deploy without discovery (`deploy_discovery=false`). Without them, a later Studios run would put the VLAN back on those MLS trunks.

## Safeguard 3: the kill switch

If a loop shows after the change control executes (MAC flapping, a broadcast storm, STP topology changes on the MLS), cut the interconnect on the leaf side:

```bash
ansible-playbook -i inventory/hosts.yml playbooks/core/loop_break.yml \
  -e vlan_id=3040 -e dc=omaha -e loop_break=confirm
```

Without `-e loop_break=confirm` it is a dry run that prints the CLI. With it, each interconnect leaf runs `configure session loopbreak_v<id>_<run>`, `switchport trunk allowed vlan remove <id>` on its MLS-facing trunk, and `commit`, immediately (a commit timer would bring the loop back). The overlay and the legacy L2 are then separate for this VLAN: endpoints on each side only reach their own side.

The ports come from the deploy's workflow state (`reports/workflow_state/vlan_<id>.yml`, `legacy_interconnect_ports`), or from `-e '{"loop_break_ports": {"oma01-blf01": ["Port-Channel10"]}}'` when the deploy ran on another machine. Each cut is recorded in `reports/<dc>/_loop_break/` with its undo line.

CloudVision still has the VLAN on that trunk in the designed config. Roll back the change control, or put the VLAN back by hand, before the next CloudVision change on those switches.

Keep the kill switch command ready in the window, with the ports filled in, before you execute the change control.

## Related variables

| Variable | Default | Description |
|---|---|---|
| `legacy_interconnect` (record) | — | The leaf pair that keeps its MLS trunk |
| `legacy_trunk_cuts` (record) | — | `{switch: [interface]}` cut by the deploy; for Studios redeploys and deploys without discovery |
| `loop_guard` | `true` | `false` skips the gate and the cuts (not recommended) |
| `loop_risk_accepted` | `false` | Deploy despite a loop-guard blocker, for this run |
| `loop_break` | empty | `confirm` makes `loop_break.yml` cut |
| `loop_break_ports` | from the workflow state | `{switch: [interface]}` for `loop_break.yml` |
