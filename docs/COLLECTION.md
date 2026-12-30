# The palmtra.vxlan_migration collection

The roles and plugins in this repo form the Ansible collection `palmtra.vxlan_migration` (`galaxy.yml` at the repo root). The playbooks, inventory and VLAN records stay in the repo: they are the project that uses the collection.

## Full names

Every role, filter, test and action plugin of the repo is called by its full name, in roles and playbooks alike:

```yaml
- ansible.builtin.include_role:
    name: palmtra.vxlan_migration.vlan_db

- ansible.builtin.set_fact:
    _plans: "{{ reports | palmtra.vxlan_migration.mls_cutover_plans(vlan_id) }}"

- palmtra.vxlan_migration.netbox_vlan_source:
    provider: netbox
```

Short names do not work: inside a collection, Ansible finds a role's own modules by short name but not its filters or tests, so one naming rule for everything keeps a checkout and an installed copy the same. `ansible.cfg` no longer points at `plugins/filter`, `plugins/action`, `plugins/test` or `roles/`, so a short name fails at once instead of working in one place and not the other. The callback (`plugins/callback/vxlan_capture.py`) stays a project plugin.

## From a checkout

`collections/ansible_collections/palmtra/vxlan_migration` is a link to the repo root (`../../..`), committed with the repo. `ansible.cfg` puts `./collections` first on the collections path, so running from the repo root uses the checkout's own roles and plugins, with nothing to install. The pinned collections from `collections/requirements.yml` sit beside the link as before.

## Building and installing

```bash
ansible-galaxy collection build --output-path dist/
ansible-galaxy collection install --force dist/palmtra-vxlan_migration-0.1.0.tar.gz -p <collections path>
```

The archive holds `roles/`, `plugins/`, `schemas/` (read by `plugins/vlan_lib/schema.py` from the collection root), `docs/`, `meta/runtime.yml`, the README, LICENSE and CHANGELOG. `build_ignore` in `galaxy.yml` leaves out the project: playbooks, inventory, VLAN records, reports, AAP and EDA files, tests.

An execution environment can install the archive (or the collection from this repo with `type: git`) next to the pinned collections. The project's playbooks then find the installed copy when no `./collections` link is present.

CI builds the archive on every run, installs it outside the repo, points the link at the installed copy and runs the discovery mock against it, so a file the roles need but the archive leaves out fails CI.

## Version

`version` in `galaxy.yml` starts at 0.1.0. Raise it, and add a line to `CHANGELOG.md`, when a build is handed to an execution environment.

`requires_ansible` in `meta/runtime.yml` is `>=2.18.0,<2.19.0`, the same range as `requirements.txt`: arista.cvp 3.12 does not support ansible-core 2.19.
