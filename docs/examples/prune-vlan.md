# Prune eligible switches

Remove a VLAN from switches that carry it and have no local endpoints in use. A switch whose endpoint-facing ports (servers, load balancers, firewalls, UCS fabric interconnects, switches outside the inventory) carry **no MACs** on the VLAN is pruned too: the dry run prints `Warning: No MACs on VLAN <id>, pruned anyway: <ports>` and removes the VLAN from those idle trunks as well. Set `-e discovery_keep_idle_endpoint_ports=true` to keep such switches. If a switch's MAC-table query fails, its idle ports cannot be proven idle and it is kept. Source gateways are included and come first: they are the root of the legacy L2. Participating leaves and engineer-named gateway leaves are not touched. A source gateway that still has local endpoints stays with the participating leaves.

The playbook discovers first, then prunes from that classification. It does not read an old report file.

## Link prunes (non-VTEP switches)

A switch that is not a VTEP (an access switch, or an EOS switch without Vxlan1) keeps the VLAN as plain L2 and must reach it through a VTEP only. If it is linked to a VTEP **and** to the MLS, it bridges the EVPN and legacy L2 domains for that VLAN. That is a loop. Discovery turns each of those MLS links into a **link prune**: `switchport trunk allowed vlan remove <id>` on the non-VTEP switch's port and on the MLS port (the MLS side is skipped when the whole MLS is prune-eligible). The switch itself keeps the VLAN.

A link prune is applied only when it is ready:

| Status | Meaning |
|---|---|
| `ready` | The VLAN is VNI-mapped on every VTEP the switch uplinks to, and the gateway is reachable from the fabric |
| `blocked_until_vni_live` | Deploy the VNI on those VTEPs first, then re-run. Pruning now would cut the endpoints off |
| `blocked_until_gateway_in_fabric` | The gateway (MLS SVI or firewall) is still only on the legacy side and no fabric-legacy interconnect carries the VLAN |

Blocked link prunes are listed in the prune report with their CLI under "do not paste" and are never sent. A non-VTEP switch with endpoints and **no** VTEP uplink is an action item; its MLS links are kept and the MLS is `legacy_retained`.

Every plan carries a **phase**. Per VLAN:

| Phase | What | When it is ready |
|---|---|---|
| 1 | MLS side of each link to a non-VTEP switch. Pruning on the MLS isolates the legacy L2 and removes the loop; the interconnect keeps the MLS gateway in reach | VLAN VNI-mapped on the non-VTEP switch's VTEPs, gateway reachable from the fabric |
| 2 | Non-VTEP side of the same links (secondary cleanup; AVD for CVaaS-managed EOS, CLI optional) | Same as phase 1 |
| 3 | Teardown: trunks, SVI, and VLAN on prune-eligible switches | Not a source gateway: after the deploy. A source gateway (owns the VLAN's SVI): after the new gateway is validated |

Cutover order: the MLS cutover, `playbooks/3_cutover.yml` (VLAN off the MLS trunks, legacy SVI shut; see [stages.md](stages.md)) → deploy the VNI and the fabric gateway (stages 4 and 5) → phase 1 on any MLS the cutover did not change → re-run discovery → phase 2 → validate the new gateway and the endpoints → withdraw the legacy BGP `network` → phase 3 on the other switches → phase 3 on the source gateways. A source gateway's teardown CLI is kept, never sent, while it is:

| Status | Release |
|---|---|
| `blocked_until_gateway_moved` | The SVI is still up: shut it (the manual cutover step) and re-run |
| `blocked_until_gateway_validated` | The SVI is shut, but the new gateway is not validated yet. Released when the newest `reports/<dc>/_runs/migrate_vlan<id>_<ts>.json` has outcome `deployed_and_verified` with no endpoint problems, or with `-e new_gateway_validated=true` after validating by hand |

Discovery of several VLANs in one run (`-e target_vlan_ids=3039,3040`) keeps one `switchport trunk allowed vlan remove <vlan>` line per VLAN: two VLANs on the same trunk are never merged into one line, and each VLAN's plan carries only its own lines.

## Dry-run (default)

```bash
ansible-playbook -i inventory/hosts.yml playbooks/core/prune_vlan.yml \
  -e manual_data_center=lisle \
  -e manual_vlan_id=100 \
  --limit dc_lisle
```

This writes `reports/<dc>/_prune/prune_dry_run_<timestamp>.md` and prints the CLI. No switch is changed.

`--check` also stays a dry-run, even if the approval vars are set.

## Apply

Both extra vars are required. `prune_apply=true` alone is refused.

```bash
ansible-playbook -i inventory/hosts.yml playbooks/core/prune_vlan.yml \
  -e manual_data_center=lisle \
  -e manual_vlan_id=100 \
  -e prune_apply=true \
  -e prune_approval=approve \
  --limit dc_lisle
```

| Platform | What apply does | What it does not do |
|---|---|---|
| EOS | `configure session prune_v<id>_<run>`, then `commit timer 00:20:00` | Commit. Keep it with `prune_finalize.yml` (below) before the timer expires, or wait and the timer rolls back |
| NXOS | Checkpoint `prune_v<id>_<run>`, then the trunk/VLAN removal | `copy running-config startup-config`. **Nothing undoes it by itself**: keep or roll back with `prune_finalize.yml` |
| IOS | Nothing | IOS prune stays manual |

Each apply run gets its own ID (`<run>`, `yymmddHHMMSS` UTC), added to the EOS session and NX-OS checkpoint names, so retesting a VLAN never collides with a session or checkpoint an earlier run left on the switch. The dry run shows the names without it. Every change is recorded, before its first command is sent, in `reports/<dc>/_prune/applied/vlan<id>_<run>/<switch>_<name>.json` (commands, session or checkpoint, status `applied` / `failed` / `aborted`, and later `committed` / `rolled_back`).

### Post-prune check and automatic rollback

After an applied prune the same run checks the fabric: the VLAN's target leaves run the post-change verification (EVPN, VNI mapping, MAC/ARP learning, a ping to every endpoint of the baseline). On EOS this has to finish inside the commit timer.

| Check | What happens |
|---|---|
| Passed (or `-e prune_verify=false`) | Nothing is committed. The run prints the `prune_finalize.yml` commands to keep or undo it |
| Failed | The run rolls back what it changed (EOS `configure session <name> abort`, NX-OS `rollback running-config checkpoint <name>`), lists any switch it could not roll back, and fails. `-e prune_auto_rollback=false` only reports |

### Keep or undo: `prune_finalize.yml`

```bash
ansible-playbook -i inventory/hosts.yml playbooks/core/prune_finalize.yml \
  -e manual_data_center=omaha \
  -e manual_vlan_id=3000 \
  -e prune_action=commit \
  -e prune_approval=approve \
  --limit dc_omaha
```

| `prune_action` | EOS | NX-OS |
|---|---|---|
| `commit` | `configure session <name> commit` | `copy running-config startup-config` |
| `rollback` | `configure session <name> abort` | `rollback running-config checkpoint <name>` |

It acts on the newest recorded run of the VLAN (`-e prune_run=<run>` picks another). It skips records already committed or rolled back, an EOS session that is no longer waiting on its commit timer (EOS rolled it back when the timer expired, or someone committed it on the switch: `show configuration sessions detail`), and a commit of a failed apply (only a rollback is allowed then). NX-OS checkpoints are kept after a commit.

## Related variables

| Variable | Default | Description |
|---|---|---|
| `prune_apply` | `false` | `true` sends the CLI |
| `prune_approval` | empty | Must be the exact word `approve` when `prune_apply` is true |
| `new_gateway_validated` | `false` | `true` (or a list such as `3039,3040`) releases source-gateway teardowns once the new gateway has been validated by hand. Without it, a `migrate_vlan.yml` summary with verification passed and no endpoint problems releases them |
| `prune_commit_timer` | `00:20:00` | EOS rollback timer written into the session |
| `prune_verify` | `true` | Run the post-prune check on the fabric leaves |
| `prune_verify_delay_seconds` | `30` | Wait before the check |
| `prune_auto_rollback` | `true` | Roll back automatically when the check fails |
| `prune_action` | — | `prune_finalize.yml`: `commit` or `rollback` |
| `prune_run` | newest | `prune_finalize.yml`: the run ID to act on |

Discovery and the prune report stay read-only. `prune_vlan.yml` is the only apply path; `prune_finalize.yml` only commits or rolls back what it recorded.
