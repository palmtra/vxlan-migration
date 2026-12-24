# AAP configuration as code

`aap/` defines every Ansible Automation Platform object vxlan-migration needs, so the controller can be rebuilt from git. It is applied with [infra.aap_configuration](https://github.com/redhat-cop/infra.aap_configuration) (AAP 2.5 or later).

## Apply

```bash
ansible-galaxy collection install -r aap/collections/requirements.yml
cp aap/secrets.yml.example aap/secrets.yml        # fill in
ansible-vault encrypt aap/secrets.yml
ansible-playbook aap/configure.yml -e @aap/secrets.yml --ask-vault-pass
```

It creates or updates objects and never deletes any. Run it again after changing a file in `aap/config/`.

## What it creates

| File | Objects |
|---|---|
| `config/credentials.yml` | Credential types **CloudVision token**, **NetBox API**, **ServiceNow**, **Run store (git)** (they inject `vault_cvp_token`, `netbox_url`/`netbox_token`, `snow_*` with `itsm_provider: servicenow`, the variables `vault.yml` holds on the CLI), and one credential each, plus **Network switches** (Machine) |
| `config/project.yml` | Execution environment, project (updates on launch, so a VLAN record just committed is in the next job), inventory synced from `inventory/hosts.yml` |
| `config/job_templates.yml` | One job template per stage, each with a survey |
| `config/workflows.yml` | **VXLAN migration** workflow |

## Surveys

Nothing is typed as extra vars. The VLAN is an integer field (2 to 4094). Everything else is a dropdown: the data center (`omaha`, `lisle`), yes/no options as `true`/`false` (AAP has no checkbox type), the MLS cutover action (`plan`, `apply`), the EOS commit timer (after the change control only), and the loop kill switch (`dry_run`, `confirm`). Every dropdown defaults to the safe answer: dry run, no NetBox, no advanced removal.

| Job template | Playbook | Survey |
|---|---|---|
| VXLAN 0 - Preflight | `playbooks/0_preflight.yml` | VLAN, data center, NetBox |
| VXLAN 1 - Discover | `playbooks/1_discover.yml` | VLAN, data center, start a new run |
| VXLAN 2 - Plan | `playbooks/2_plan.yml` | VLAN, data center, NetBox |
| VXLAN 3 - MLS cutover | `playbooks/3_cutover.yml` | VLAN, data center, plan or apply, remove SVI and VLAN, commit timer, verified by hand |
| VXLAN 4 - Push to CloudVision | `playbooks/4_push.yml` | VLAN, data center, NetBox |
| VXLAN 5 - Execute the change control | `playbooks/5_execute.yml` | VLAN, data center |
| VXLAN 6 - Verify | `playbooks/6_verify.yml` | VLAN, data center |
| VXLAN 7 - Finalize | `playbooks/7_finalize.yml` | VLAN, data center, verified by hand |
| VXLAN 9 - Roll back | `playbooks/9_rollback.yml` | VLAN, data center, dry run, fabric side removed by hand |
| VXLAN - Loop kill switch | `playbooks/core/loop_break.yml` | VLAN, data center, dry run or confirm |

## Workflow

The workflow asks for the VLAN, the data center and NetBox once, then runs:

1. Preflight, then discover.
2. Approval: the VLAN record has been reviewed and committed to `vars/vlans/<dc>/`.
3. Project sync, then plan (configlets for review, nothing pushed).
4. Approval: the plan is reviewed and the change window is open (the VLAN loses its gateway next).
5. MLS cutover apply (trunks off, SVI shut; EOS committed at once, no commit timer).
6. Push to CloudVision (pending change control). If it fails, the MLS cutover is rolled back.
7. Approval: the change control has been approved and executed in CloudVision. Deny to roll the MLS cutover back instead.
8. Stage 5 confirms it completed. If it failed, the MLS cutover is rolled back.
9. Verify.
10. Passed: approval to keep it (finalize: MLS saved, run closed). Failed, or keep denied: approval to roll back, after the fabric side has been removed in CloudVision (otherwise two gateways answer).

The MLS cutover runs before the push (`mls_cutover_stage: before_push`), so the VLAN has no gateway from stage 3 until the change control completes. No approval has a timeout: with no commit timer on the MLS, nothing rolls back by itself.

Approval nodes replace the long waits, so no job holds an AAP slot while people work in CloudVision. Each stage also checks the run record before it acts (roles/migration_run), so a stage launched out of order on its own refuses with what to run first.

## Run store

Each AAP job runs in a fresh container, so the stages keep their run record and reports in a git repository of their own (the **Run store (git)** credential, attached to every job template). Every stage pulls it first and pushes one commit when it ends, for example `VLAN 3040 omaha: 4 push to CloudVision`. Discovery's report and starter record are read there too. The runs repository must exist before the first run; see `run_store_*` in `docs/USAGE_GUIDE.md`.

## Before the first workflow run

- Create the runs repository and a token that can push to it.
- Build the execution environment from `execution-environment/` and push it where `aap_ee_image` points.
