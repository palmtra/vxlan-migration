# Classic VLAN to VXLAN EVPN Migration

Ansible automation to **migrate legacy VLANs to VXLAN/EVPN** on Arista EOS via CloudVision (CVaaS).
The fabric is all Arista, built with AVD; BUM is head-end replication (EVPN flood lists), never multicast.

- **Core workflow:** discover → local VLAN SSOT → AVD/Jinja config → CVP (pending change control). No ServiceNow.
- **Advanced workflow:** Core + ServiceNow intake and ticket closure.
- **Platforms on `main`:** **NXOS** (legacy source discovery) + **EOS** (target deploy/verify). IOS discovery is parked — see [docs/OS_SUPPORT.md](docs/OS_SUPPORT.md).
- **Cleanup / trunk pruning** is a **separate playbook** (`playbooks/core/prune_vlan.yml`). Discovery only classifies prune-eligible switches and writes the session text. Apply is dry-run unless `-e prune_apply=true -e prune_approval=approve`. See [docs/examples/prune-vlan.md](docs/examples/prune-vlan.md).
- **NetBox export** is a standalone utility, not part of the migration run.
- **Safety:** CVP generate-only by default; deploy goes through CloudVision, not a direct device push; auto-rollback off; secrets tasks use `no_log`.
- **CI:** `.github/workflows/ci.yml` runs yamllint, unit tests, an end-to-end discovery run against canned CLI output (`make mock`), Molecule (`vlan_db`/`service_db`), syntax-check, ansible-lint (`make ci`).
- **Test code and synthetic data live on the `test` branch, never on `main`.** CI pulls them from `origin/test`; locally run `make tests-fetch` first. `tests/` and `molecule/` are gitignored here, and CI fails a PR that tracks them.

## Documentation

**Index:** [docs/README.md](docs/README.md) - architecture, usage guides, and runnable examples.

| Doc | Purpose |
|---|---|
| [docs/WORKFLOWS.md](docs/WORKFLOWS.md) | Core vs Advanced architecture (mermaid diagrams) |
| [docs/OS_SUPPORT.md](docs/OS_SUPPORT.md) | NXOS+EOS on main; IOS archive tag/branch |
| [docs/VXLAN_SERVICE_TYPES.md](docs/VXLAN_SERVICE_TYPES.md) | L2 vs L3 (`service_type`) |
| [docs/USAGE_GUIDE.md](docs/USAGE_GUIDE.md) | Flags, options, and CLI reference |
| [docs/MOP_INPUT.md](docs/MOP_INPUT.md) | MOP input and run index from discovery; MOP template and LLM contract |
| [docs/examples/](docs/examples/) | Short task-focused examples (discover, generate-only CVP, NetBox export) |
| [docs/ROADMAP.md](docs/ROADMAP.md) | Open features |
| [docs/AGENTS.md](docs/AGENTS.md) | Instructions for maintaining this documentation tree |

## Install

```bash
pip install -r requirements.txt
ansible-galaxy collection install -r collections/requirements.yml -p collections/
```

## Credentials and vault

Device SSH credentials live in `inventory/group_vars/all/vault.yml` (see `vault.yml.example`).
When that file is encrypted, append **`--ask-vault-pass`** to every playbook that touches network devices
(or use `--vault-password-file ~/.vault_pass` in automation).

```bash
cp inventory/group_vars/all/vault.yml.example inventory/group_vars/all/vault.yml
# Edit ansible_user / ansible_password, then optionally:
ansible-vault encrypt inventory/group_vars/all/vault.yml
```

A CloudVision push (`playbooks/4_push.yml`) also needs `vault_cvp_token` in vault, and the CloudVision host in `inventory/group_vars/CVAAS/` (CVaaS by default; on-prem notes in that file).
Generate-only runs (`cvp_apply_configlets=false`) do not call CVP.

Full credential options: [docs/examples/discover-vlan.md](docs/examples/discover-vlan.md) (preflight section).

## Quick start (Core)

Run playbooks from the **repository root** so `ansible.cfg` and `collections/` resolve correctly. Roles and plugins are the collection `palmtra.vxlan_migration`, called by full name; a checkout uses itself through `collections/` ([docs/COLLECTION.md](docs/COLLECTION.md)).

### Stages

```bash
ansible-playbook -i inventory/hosts.yml playbooks/1_discover.yml -e vlan_id=3040 -e dc=omaha
```

The stages run in execution order, each with the same two inputs: `0_preflight`, `1_discover`, `2_plan` (configlets for review, nothing pushed), then in one change window `3_cutover -e cutover=apply` (MLS trunks off, gateway shut: the VLAN has no gateway until the change control runs), `4_push` (a pending change control) and `5_execute` (you execute it in CloudVision), then `6_verify` and `7_finalize`. `9_rollback` rolls back in order: a rollback change control in CloudVision for the fabric side once the change control has run, then the MLS. Each stage checks the run record (`reports/workflow_state/vlan_<id>_migration.json`, `schemas/migration_run.schema.json`) and refuses with what to run first. Runbook: [docs/examples/stages.md](docs/examples/stages.md).

### One command, end to end

```bash
ansible-playbook -i inventory/hosts.yml playbooks/core/migrate_vlan.yml -e vlan_id=3040 -e dc=omaha
```

Runs the stages back to back: 0 to 2 by default (configlets for review, nothing changes), 0 to 6 with `-e migrate_through=verify` in the change window. Same run record and gates as the stages. Runbook: [docs/examples/migrate-vlan.md](docs/examples/migrate-vlan.md). The steps below run each piece on its own.

### 1. Discover a VLAN

Probe an unknown VLAN (not yet in the VLAN DB):

```bash
ansible-playbook -i inventory/hosts.yml playbooks/core/discover_vlan.yml \
  -e manual_data_center=lisle \
  -e manual_vlan_id=810 \
  -e discovery_allow_probe=true \
  --limit dc_lisle \
  --ask-vault-pass
```

Discover a VLAN already declared under `vars/vlans/lisle/`:

```bash
ansible-playbook -i inventory/hosts.yml playbooks/core/discover_vlan.yml \
  -e manual_data_center=lisle \
  -e manual_vlan_id=100 \
  --limit dc_lisle \
  --ask-vault-pass
```

Reports are written under `reports/<dc>/<vlan_name>/` (auto-created, gitignored). `target_vlan_ids` accepts ranges (`300-310,400`).
The Markdown report opens with a summary and **Action items**; `<vlan>_endpoints_<ts>.csv` is the endpoint test baseline.
Copy the generated snippet into `vars/vlans/<dc>/{vid}_{slug}.yml` and confirm `evpn.l2.vni` and `routing.vrf`. L3 `gateway.mode` defaults to `distributed_anycast` (SVI on every participating leaf); set `centralized_anycast` and two `placement.gateway_leafs` for a leaf pair.

More discovery examples: [docs/examples/discover-vlan.md](docs/examples/discover-vlan.md)

### 2. Deploy (generate config only)

After the VLAN record exists in the local SSOT, generate configlets locally (no CVP API calls):

Configs are rendered with Arista AVD (`use_avd: true`, the default):

```bash
ansible-playbook -i inventory/hosts.yml playbooks/core/workflow_deploy.yml \
  -e manual_vlan_id=810 \
  -e manual_data_center=lisle \
  -e manual_target_vrf=default \
  -e cvp_apply_configlets=false \
  --limit dc_lisle \
  --ask-vault-pass
```

The legacy Jinja templates (`roles/cvp_deploy`) are deprecated and still run with `-e use_avd=false`. They render the same config, and they will be removed.

Output: one directory per data center and VLAN, `reports/cvp_configlets/<dc>/vlan<id>/`: `avd/structured_configs/` and `avd/configs/` (AVD, configlets method), `avd_studio/` (AVD, Studios method), or `configs/` (Jinja). Each run replaces that VLAN's files and leaves other VLANs alone.

More generate-only options: [docs/examples/generate-config-without-cvp-push.md](docs/examples/generate-config-without-cvp-push.md)

**Production path:** VLANs are migrated with this repo's deploy
(`playbooks/core/workflow_deploy.yml`, steps 2 and 3), rendered with AVD. Two
ways of reaching CloudVision are kept until one is retired (`cvp_deploy_method`):

| Method | CloudVision | Configlets | Needs |
|---|---|---|---|
| `configlets` (default) | Network Provisioning, `arista.cvp` | One per VLAN per leaf, `vxlan_vlan<id>_<leaf>` | Switches in a container: [cvp-container-onboarding.md](docs/examples/cvp-container-onboarding.md) |
| `studios` | Static Configuration Studio, `arista.avd.cv_deploy` | One per leaf, `VXLAN-MIGRATION_<leaf>`, with every deployed VLAN | Switches onboarded and `cvp_studios_onboarded: true`: [cvp-studios-onboarding.md](docs/examples/cvp-studios-onboarding.md) |

The VLAN record under `vars/vlans/<dc>/` is the record of what was migrated:
commit one for every migration, with `deployed: true` once its change control has
run. The Studios method rebuilds each leaf's configlet from those records.

**AVD services repo (parked):**
[palmtra/avd-vxlan-repo](https://github.com/palmtra/avd-vxlan-repo) holds the
migration's services as AVD tenants, rendered into one configlet per leaf. It is
parked until the migration is mature and is not used for production changes.
`playbooks/core/export_avd_services.yml` still writes VLAN records into a clone of
that repo, so it can be filled from `vars/vlans/` when it is picked up again.
Moving to it means replacing each leaf's per-VLAN configlets with its single
`VXLAN-MIGRATION_<leaf>` configlet in the same change control.

### 3. Deploy (push to CVP)

After reviewing the generated files, push through the stages, which check the run record, the plan and the MLS cutover first (creates a **pending** change control):

```bash
ansible-playbook -i inventory/hosts.yml playbooks/4_push.yml -e vlan_id=810 -e dc=lisle --ask-vault-pass
```

`workflow_deploy.yml`, `deploy_to_cvp.yml` and `deploy_to_cvp_avd.yml` refuse `cvp_apply_configlets=true`: they generate only. The whole order, cutover included: [docs/examples/stages.md](docs/examples/stages.md).

Approve and execute the change control in CloudVision manually. Once it has run,
set `deployed: true` in the VLAN's record and commit it.

### 4. Verify (optional, post-CVP)

Run after the change control has been executed on devices:

```bash
ansible-playbook -i inventory/hosts.yml playbooks/core/workflow_verify.yml \
  -e resume_vlan_id=810 \
  --limit dc_lisle \
  --ask-vault-pass
```

Verify writes one report per VLAN beside its discovery reports,
`reports/<dc>/<vlan_name>/<vlan_name>_verification_<ts>.md` and `.json`: the outcome
(passed, failed, rolled back or escalated), action items, and every check per switch.

Per-DC VLAN databases: `vars/vlans/<data_center>/*.yml` - one file per VLAN (see `vars/vlans/README.md`).

## Standalone utilities

```bash
# Export VLANs (tenant, VLAN group, prefixes in their VRF) and route targets to NetBox (dry-run by default)
ansible-playbook -i inventory/hosts.yml playbooks/export_vlan_to_netbox.yml \
  -e manual_data_center=lisle \
  -e manual_vlan_id=100 \
  --ask-vault-pass
```

NetBox export details: [docs/examples/export-vlan-to-netbox.md](docs/examples/export-vlan-to-netbox.md)

```bash
# Compare the VLAN records with NetBox (read-only): VLAN, tenant, VNI, route targets, prefixes / VRF
ansible-playbook -i inventory/hosts.yml playbooks/netbox_drift.yml \
  -e manual_data_center=omaha \
  --ask-vault-pass
```

Drift report details: [docs/examples/netbox-drift.md](docs/examples/netbox-drift.md)

```bash
# A VLAN's VNI and route target from NetBox: reuse, or the next free number (report only by default)
ansible-playbook -i inventory/hosts.yml playbooks/allocate_vni.yml \
  -e manual_data_center=lisle \
  -e manual_vlan_id=3052 \
  --ask-vault-pass
```

VNI allocation details: [docs/examples/allocate-vni.md](docs/examples/allocate-vni.md)

## Repository layout

```
playbooks/[0-9]_*.yml   # The stages: preflight, discover, plan, MLS cutover, push, execute, verify, finalize, rollback
playbooks/core/          # Discovery, deploy, verify (no ServiceNow)
playbooks/advanced/      # Core wrappers + ServiceNow
vars/vlans/              # Per-DC VLAN DB - one YAML file per VLAN (primary SSOT)
vars/services/           # Optional multi-VLAN service bundles + prune.retain
roles/vlan_discovery/    # Read-only discovery + VLAN-centric reports
roles/service_db/        # Load service bundles / prune.retain
roles/netbox_export/     # Standalone NetBox sync (not in workflow)
docs/WORKFLOWS.md        # Architecture
docs/USAGE_GUIDE.md      # Operator reference
```

## Data model

Each data center has its own VLAN database directory under `vars/vlans/<dc>/` (one file per VLAN).
Filename: `{vid:04d}_{slug}.yml` - see `vars/vlans/README.md`.

```yaml
# vars/vlans/lisle/0100_legacy_web.yml
id: 100
name: legacy_web
action: migrate
service_type: l3          # l2 | l3 - see docs/VXLAN_SERVICE_TYPES.md
gateway_mode: distributed_anycast   # L3 only; default. centralized_anycast needs two gateway_leafs
gateway_leafs: []         # L3 centralized_anycast: the leaf pair hosting the gateway (never inferred)
vni: 50100
vrf: default
gateway: 10.10.100.1     # optional; filled from SVI VR / HSRP by discovery
prefixes:                # optional; derived from SVI CIDRs
  - 10.10.100.0/24
target_switches:          # CVP configlet targets
  - chi01-blf01
  - chi01-blf02
discovery_switches:       # optional; defaults to target_switches
  - chi01-blf01
  - fnts-chi01-aggpe-ml01
```

## Safety controls

- `--check` / `--diff` supported end-to-end.
- `cvp_apply_configlets=false` by default (generate files only).
- CVP change controls are **pending** by default; manual approval in CloudVision.
- Discovery and trunk analysis are **read-only** - no device or trunk config changes. Prune CLI in the report is for a human change window.
- On `main`, discovery runs for **NXOS + EOS** by default; IOS requires `discovery_enable_ios=true` ([OS_SUPPORT.md](docs/OS_SUPPORT.md)).

## AAP integration

- Job Templates: see [docs/USAGE_GUIDE.md § AAP](docs/USAGE_GUIDE.md#7-aap-job-template-mapping).
- Inventory groups: `dc_lisle`, `dc_omaha`.
- Separate Job Templates for Core vs Advanced tiers.
