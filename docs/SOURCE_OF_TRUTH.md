# Source of truth: NetBox and the git overlay

`sot_provider` (in `inventory/group_vars/all/main.yml`) sets where each VLAN's facts come from. A run uses one source and never falls back to the other.

| `sot_provider` | NetBox owns | `vars/vlans/<dc>/<vid>_<name>.yml` holds |
|---|---|---|
| `netbox` | The VLAN in the DC's VLAN group, its name, status, tenant, VRF, prefixes, gateway IP, L2 VNI and route target | The migration design only (the *overlay*): `service_type`, gateway mode and leaves, placement, `legacy_interconnect`, protected VLAN |
| `git` (default until NetBox is checked) | nothing | Everything, as before |

Code: `plugins/vlan_lib/sot.py` (the resolver), `plugins/action/netbox_vlan_source.py` (read-only NetBox fetch), `roles/vlan_db/tasks/sot.yml` (the stage wiring). Unit tests: `tests/test_sot.py`. The stage mock (`tests/run_stages_mock.sh`, scenario D) runs the stages with `sot_provider: netbox` against a mock NetBox.

## Where each fact comes from

| Field | NetBox object |
|---|---|
| VLAN, VID, name, status, tenant | The VLAN in the DC's group (`netbox_vlan_query_by_dc`). Status must be active or reserved |
| Prefix, VRF | The IPv4 prefix assigned to the VLAN that holds the gateway IP. Other prefixes are secondary: flagged, not migrated |
| Gateway IP | The IP address in that prefix with a gateway role (`sot_netbox_gateway_roles`: anycast, vip, hsrp, vrrp, glbp, carp) |
| L2 VNI, route target | The IPAM route target `<vni>:<vlan>` in the DC's VNI range (`vni_ranges`). A VXLAN-EVPN L2VPN on the VLAN, if there is one, must agree |
| L3 VNI | Not NetBox: the overlay, or the fabric (`show interfaces Vxlan1` on the gateway leaves) |

An overlay field NetBox owns must match NetBox. The same value is a warning (drop it from the overlay). A different value stops the run. `vrf: default`, which the loader fills when a file names no VRF, is not counted.

## Across the stages

| Stage | `sot_phase` | What happens |
|---|---|---|
| 0, 1, 2 | `read` | Resolve from the provider. Anything NetBox cannot settle stops the stage |
| 2 | `read` | Also freezes the record, where each field came from (`provenance`) and a fingerprint of the NetBox objects (IDs and `last_updated`) in the run record (`sot`) |
| 3 (cutover before the push) | `check` | Resolve again. If anything differs from the frozen record, or NetBox does not answer, stop with a field-by-field diff: nothing has changed on the network yet. Run 2 again |
| 4, 6, 7, 9 (and 3 after the change control) | `frozen` | The frozen record, with no NetBox request. A NetBox outage inside the change window cannot stretch the no-gateway outage or block a rollback |

Nothing in these stages writes to NetBox. A VNI is reserved before stage 2, with the approval word (`-e netbox_reserve_rt=true -e netbox_reserve_approval=approve`, or `playbooks/allocate_vni.yml`). The reservation reads NetBox back after it writes, so a parallel run that took the same VLAN is caught.

## When NetBox cannot settle a VLAN

Each of these stops the stage, names the cause and the fix:

- NetBox not configured, not answering, token refused, TLS not trusted.
- The VLAN is not in the DC's group, is in several groups or sites, or is deprecated.
- No tenant.
- L3: no prefix, no gateway IP, two gateway IPs, a gateway outside the prefixes, several prefixes and no gateway to pick the primary one, prefixes in different VRFs.
- No route target in NetBox (reserve one), a VNI only in the overlay, a route-target problem (outside the range, used by another VLAN, several for this VLAN), an L2VPN that disagrees.
- An overlay field that disagrees with NetBox, or that NetBox lacks.

## Break-glass

An inventory that sets `sot_provider_required: netbox` refuses `sot_provider: git` unless the run gives a reason: `-e sot_provider=git -e sot_override_reason="NetBox down, CHG0012345"`. The reason is written to the run record.

Design review and open decisions: [NetBox as primary source of truth](https://claude.ai/artifact/BZ4c76srfMaF64WUMHNv8C).
