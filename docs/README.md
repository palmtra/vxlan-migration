# vxlan-migration documentation

Documentation hub for the Classic VLAN → VXLAN EVPN migration automation.

Start here for architecture and operator guides. Use **Examples** for short, task-focused commands.

---

## Architecture

| Document | Description |
|---|---|
| [WORKFLOWS.md](WORKFLOWS.md) | **Primary reference** - Core vs Advanced tiers, mermaid diagrams, discovery scope, SSOT model |
| [OS_SUPPORT.md](OS_SUPPORT.md) | **NXOS + EOS on main**; IOS parked + archive tag/branch |
| [VXLAN_SERVICE_TYPES.md](VXLAN_SERVICE_TYPES.md) | **L2 vs L3** - choosing `service_type` for migration |
| [WORKFLOW_V2.md](WORKFLOW_V2.md) | Historical target-state design (ServiceNow + EDA); some details superseded by Core/Advanced split |
| [DISCOVERY.md](DISCOVERY.md) | **Code map** - how discovery runs, from the switches to the report files, module by module |
| [ROADMAP.md](ROADMAP.md) | Completed work and planned features |

---

## Usage and administration

| Document | Description |
|---|---|
| [USAGE_GUIDE.md](USAGE_GUIDE.md) | **Operator reference** — all playbooks, extra vars, flags, AAP job templates, troubleshooting |
| [OPERATING_GUIDE.md](OPERATING_GUIDE.md) | Redirect stub — points to WORKFLOWS and USAGE_GUIDE |
| [../aap/README.md](../aap/README.md) | AAP configuration as code: job templates with dropdown surveys, credentials, the migration workflow |
| [MOP_INPUT.md](MOP_INPUT.md) | MOP input per VLAN and run index from discovery; MOP template and LLM contract |
| [SOURCE_OF_TRUTH.md](SOURCE_OF_TRUTH.md) | NetBox as primary source of truth: which fields NetBox owns, the git overlay, re-check at stage 3, frozen record, break-glass |
| [COLLECTION.md](COLLECTION.md) | The roles and plugins as the collection `palmtra.vxlan_migration`: full names, the checkout link, build and install |

---

## Examples

Short, runnable task guides in [examples/](examples/):

| Example | Description |
|---|---|
| [examples/stages.md](examples/stages.md) | **Migrate a VLAN in stages** (0_preflight to 7_finalize, 9_rollback), `-e vlan_id -e dc` only |
| [examples/migrate-vlan.md](examples/migrate-vlan.md) | Migrate a VLAN end to end with one command |
| [examples/collect-validation-data.md](examples/collect-validation-data.md) | Collect real switch / NetBox / CloudVision data, read-only, to validate against |
| [examples/discover-vlan.md](examples/discover-vlan.md) | Read-only VLAN discovery and prune report |
| [examples/prune-vlan.md](examples/prune-vlan.md) | Prune eligible switches (dry-run default, explicit approval to apply) |
| [examples/generate-config-without-cvp-push.md](examples/generate-config-without-cvp-push.md) | Generate CVP configlets locally without push |
| [examples/export-vlan-to-netbox.md](examples/export-vlan-to-netbox.md) | Export local VLAN DB to NetBox |
| [examples/cvp-studios-onboarding.md](examples/cvp-studios-onboarding.md) | Onboard switches to Static Configuration Studio for the Studios deploy |
| [examples/cvp-container-onboarding.md](examples/cvp-container-onboarding.md) | Put switches in a CloudVision container before the first deploy |
| [examples/netbox-drift.md](examples/netbox-drift.md) | Compare the VLAN records with NetBox (read-only) |
| [examples/allocate-vni.md](examples/allocate-vni.md) | Get a VLAN's VNI and route target from NetBox (next free number per DC and tenant) |

Full examples index: [examples/README.md](examples/README.md)

---

## Repository entry points

| Path | Purpose |
|---|---|
| [../README.md](../README.md) | Project overview and quick start |
| [../playbooks/core/](../playbooks/core/) | Core workflow playbooks (no ServiceNow) |
| [../playbooks/advanced/](../playbooks/advanced/) | Advanced workflow (Core + ServiceNow) |
| [../vars/vlans/](../vars/vlans/) | Per-DC local VLAN database (primary SSOT) |
| [../vars/services/](../vars/services/) | Optional multi-VLAN service bundles + prune.retain |

---

## For AI agents

See [AGENTS.md](AGENTS.md) for rules on maintaining this documentation tree.
