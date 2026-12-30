# Event-Driven Ansible: VLAN to VXLAN migration

`rulebooks/vlan_to_vxlan_migration.yml` turns three events into the stage playbooks an operator would run at that point ([docs/examples/stages.md](../docs/examples/stages.md)). The stages write the same run record and stop at the same gates, so an event that comes out of order (a change window before a plan, an approval before the cutover) makes the stage refuse and change nothing.

| Event | Webhook | Entry point | Stages | Changes |
|---|---|---|---|---|
| Migration request (ServiceNow) | `:5000/vlan_migration` | `eda_deploy_entrypoint.yml` | 0 preflight, 1 discover, 2 plan | Nothing. Ends with the plan and the configlets for review |
| Change window opened (ticket moves to implement) | `:5002/change_window` | `eda_window_entrypoint.yml` | 3 MLS cutover (apply), 4 push | The legacy MLS, then CloudVision. **The VLAN has no gateway from stage 3 until the change control completes** |
| Change control approved (CloudVision) | `:5001/cvp_approval` | `eda_verify_entrypoint.yml` | 5 execute (waits for the change control), 6 verify | The leaves, through the change control someone approved |

Stage 7 (finalize) and 9 (rollback) are not triggered by events: someone looks at the verify outcome first. With `mls_cutover_stage: after_change_control` the window event runs only stage 4, and the approval event runs 5, then 3, then 6.

## Payloads

```json
POST :5000/vlan_migration  {"vlan_id": 3040, "data_center": "omaha", "change_ticket": "<change_request sys_id>"}
POST :5002/change_window   {"vlan_id": 3040, "data_center": "omaha", "change_state": "implement"}
POST :5001/cvp_approval    {"vlan_id": 3040, "data_center": "omaha", "change_control_status": "approved"}
```

The request also accepts the earlier names `snow_vlan_id`, `snow_data_center` and `snow_ticket_sys_id`. `snow_target_vrf` is no longer read: the VRF comes from the VLAN record (or NetBox, `sot_provider: netbox`). The change ticket is kept in the run record, and every stage posts its work note to it with `itsm_provider: servicenow`. Any other `change_state` or `change_control_status` is logged and runs nothing.

Configure ServiceNow to POST the request when the change is approved for planning, and the window when it moves to implement. The approval is sent by whatever watches CloudVision change controls (a CloudVision notification, or a scheduled job that polls `arista.cvp.cv_change_control_v3`); that piece depends on the CloudVision setup and is not included.

## Running

`ansible-rulebook` needs a JVM, the `ansible-rulebook` package and the `ansible.eda` collection:

```bash
sudo apt-get install default-jre-headless
pip install ansible-rulebook
ansible-galaxy collection install ansible.eda -p collections/

ANSIBLE_COLLECTIONS_PATH=./collections ansible-rulebook \
  --rulebook eda/rulebooks/vlan_to_vxlan_migration.yml \
  --inventory inventory \
  --vars eda/extra_vars.yml
```

- `ANSIBLE_COLLECTIONS_PATH=./collections`: `ansible-rulebook` does not read `ansible.cfg`, and `./collections` holds `ansible.eda`, the pinned collections and `palmtra.vxlan_migration` (a link to this checkout, [docs/COLLECTION.md](../docs/COLLECTION.md)).
- `--inventory inventory`, the directory: `run_playbook` copies the inventory path it is given, so `inventory/hosts.yml` alone would lose `group_vars/`.
- `eda/extra_vars.yml` (from `extra_vars.yml.example`, not committed) carries the CloudVision, NetBox and ServiceNow credentials that the webhooks do not.

The rulesets use `hosts: all`: `run_playbook` turns it into `--limit all`, and the stages refuse a `--limit` that leaves out `localhost` (it is listed in `inventory/hosts.yml`, so `all` keeps it).

## Why the entry points are at the repo root

`run_playbook` copies the parent directory of the playbook it runs into an isolated project directory. A playbook under `playbooks/` would arrive without `roles/`, `plugins/`, `inventory/`, `collections/` and `ansible.cfg`. The entry points are short `import_playbook` files at the repo root, so the copy is the whole repo. Under AAP this does not matter: AAP syncs the whole project.

## Under AAP

In an AAP Event-Driven Ansible controller, replace each `run_playbook` with `run_job_template` (or `run_workflow_template`) and map the same payload fields to the job template's `vlan_id`, `dc` and `change_ticket`:

| Event | Job templates ([aap/](../aap/README.md)) |
|---|---|
| Request | `VXLAN 0 - Preflight`, `VXLAN 1 - Discover`, `VXLAN 2 - Plan` |
| Change window | `VXLAN 3 - MLS cutover` (cutover apply), `VXLAN 4 - Push to CloudVision` |
| Approval | `VXLAN 5 - Execute the change control`, `VXLAN 6 - Verify` |

Keep the credentials in AAP credentials, not in `eda/extra_vars.yml`.

## Tests

`tests/run_stages_mock.sh` scenario E (on the `test` branch) runs the three entry points against the Omaha mock the way `ansible-rulebook` runs them (`--limit all`): the request runs stages 0 to 2 and keeps the change ticket, an approval before the window is refused, the window cuts over and pushes, the approval executes and verifies, and nothing finalizes. The rulebook itself (webhooks, conditions) is not run in CI.
