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
| `config/credentials.yml` | Credential types **CloudVision token**, **NetBox API**, **ServiceNow**, **Run store (git)** (they inject `vault_cvp_token`, `netbox_url`/`netbox_token`, `snow_*`, the variables `vault.yml` holds on the CLI), and one credential each, plus **Network switches** (Machine) |
| `config/project.yml` | Execution environment, project (updates on launch, so a VLAN record just committed is in the next job), inventory synced from `inventory/hosts.yml` |
| `config/job_templates.yml` | One job template per step, each with a survey |
| `config/workflows.yml` | **VXLAN migration - five steps** workflow |

## Surveys

Nothing is typed as extra vars. The VLAN is an integer field (2 to 4094). Everything else is a dropdown: the data center (`omaha`, `lisle`), yes/no options as `true`/`false` (AAP has no checkbox type), the MLS action (`plan`, `apply`, `commit`, `rollback`), the EOS commit timer (after the change control only), and the loop kill switch (`dry_run`, `confirm`). Every dropdown defaults to the safe answer: dry run, no NetBox, no advanced removal.

| Job template | Playbook | Survey |
|---|---|---|
| VXLAN 1 - Discover | `playbooks/1_discover.yml` | VLAN, data center |
| VXLAN 2 - Push to CloudVision | `playbooks/2_push_to_cvp.yml` | VLAN, data center, NetBox, push or generate only |
| VXLAN 3 - Wait for the change control | `playbooks/3_deploy.yml` | VLAN, data center |
| VXLAN 4 - Verify | `playbooks/4_verify.yml` | VLAN, data center |
| VXLAN 5 - MLS cutover | `playbooks/5_prune_mls.yml` | VLAN, data center, action, remove SVI and VLAN, commit timer, verified by hand |
| VXLAN - Loop kill switch | `playbooks/core/loop_break.yml` | VLAN, data center, dry run or confirm |

## Workflow

The workflow asks for the VLAN, the data center and NetBox once, then runs:

1. Discover.
2. Approval: the VLAN record has been reviewed and committed to `vars/vlans/<dc>/`.
3. Project sync.
4. Approval: the change window is open (the VLAN loses its gateway next).
5. MLS cutover apply (trunks off, SVI shut; EOS committed at once, no commit timer).
6. Push to CloudVision (pending change control). If it fails, the MLS cutover is rolled back.
7. Approval: the change control has been approved and executed in CloudVision. Deny to roll the MLS cutover back instead.
8. Step 3 confirms it completed. If it failed, the MLS cutover is rolled back.
9. Verify.
10. Passed: approval to keep the cutover (commit, saved) or roll it back. Failed: approval to roll the MLS back, after the fabric side has been removed in CloudVision (otherwise two gateways answer).

The MLS cutover runs before the push (`mls_cutover_stage: before_push`), so the VLAN has no gateway from step 5 until the change control completes. No approval has a timeout: with no commit timer on the MLS, nothing rolls back by itself.

Approval nodes replace the long waits, so no job holds an AAP slot while people work in CloudVision.

## Run store

Each AAP job runs in a fresh container, so the steps keep their run record and reports in a git repository of their own (the **Run store (git)** credential, attached to every job template). Every step pulls it first and pushes one commit when it ends, for example `VLAN 3040 omaha: 2 push to CloudVision`. Discovery's report and starter record are read there too. The runs repository must exist before the first run; see `run_store_*` in `docs/USAGE_GUIDE.md`.

## Before the first workflow run

- Merge the run store change (`roles/run_store`). Without it, steps 3 to 5 cannot find step 2's run.
- Create the runs repository and a token that can push to it.
- Build the execution environment from `execution-environment/` and push it where `aap_ee_image` points.
