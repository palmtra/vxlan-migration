# Operating Guide - vxlan-migration

> **This guide has been superseded by:**
>
> - **[WORKFLOWS.md](WORKFLOWS.md)** — Core vs Advanced architecture and mermaid diagrams
> - **[USAGE_GUIDE.md](USAGE_GUIDE.md)** — Detailed flags, options, and CLI examples
> - **[ROADMAP.md](ROADMAP.md)** — Planned work

## Quick pointers

| Task | Playbook |
|---|---|
| Discover a VLAN | `playbooks/core/discover_vlan.yml` |
| Migrate (config → CVP) | the stages, `playbooks/0_preflight.yml` ... `7_finalize.yml` ([examples/stages.md](examples/stages.md)) |
| Verify after CVP approval | `playbooks/6_verify.yml` |
| ServiceNow / CloudVision events | `eda/rulebooks/vlan_to_vxlan_migration.yml` ([eda/README.md](../eda/README.md)) |
| Export VLAN to NetBox | `playbooks/export_vlan_to_netbox.yml` |

Primary SSOT: `vars/vlans/<data_center>/*.yml` (one file per VLAN; see `vars/vlans/README.md`).

Discovery is read-only. Trunk / SVI / VLAN cleanup is reported for a human; apply is parked.

For install, credentials, and safety controls, see [USAGE_GUIDE.md](USAGE_GUIDE.md).
