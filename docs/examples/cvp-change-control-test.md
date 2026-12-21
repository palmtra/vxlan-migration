# Test the CloudVision push with a change control you decline

Proves the Network Provisioning path works (configlet push, configlet added to
the switch, change control created) without changing the network. The change is
one new, unused VLAN on one switch. The change control is left **pending
approval**: you decline it in CloudVision, then a cleanup run removes everything
the test created.

It uses the same code as a migration (`roles/cvp_change_control`,
`cvp_deploy_method: configlets`). Only the configlet text is different.

## 1. Pick a switch and a VLAN

- **Switch:** an EOS switch in the inventory that CloudVision has in a
  container (not Undefined / Unassigned, see
  [cvp-container-onboarding.md](cvp-container-onboarding.md)).
- **VLAN:** an ID that is not used anywhere (for example `3998`). The playbook
  refuses it if it has a record under `vars/vlans/`, if the switch already has it,
  or if EOS uses it as an internal VLAN.

## 2. Create the change control

```bash
ansible-playbook -i inventory/hosts.yml playbooks/cvp_change_control_test.yml -e cc_test_switch=fnts-chi01-aggacc-sw11 -e cc_test_vlan_id=3998
```

Before it pushes anything, it stops if:

| Check | Why |
|---|---|
| CloudVision reports no hostname for the switch | Configlets are assigned by CloudVision hostname, so the push would fail after the configlet is created |
| The switch has a pending task in CloudVision | The test configlet would join that task, and declining it would drop the other change too |
| The switch's config is out of compliance | The task would carry that drift as well as the VLAN. After checking the drift yourself, `-e cc_test_allow_noncompliant=true` skips this check |
| `cvp_change_control_state`, `cvp_change_control_auto_execute_allowed` or `cvp_deploy_method` is set on the command line | The test never approves or runs the change control |

`-e cc_test_precheck=false` skips the read-only check on the switch (use it
only when the playbook cannot log in to the switch).

It creates:

| In CloudVision | Name |
|---|---|
| Configlet | `cc_test_vlan3998_fnts-chi01-aggacc-sw11` (`vlan 3998` / `name CC_TEST_DO_NOT_APPROVE`) |
| Task | One, for the switch |
| Change control | `TEST - DECLINE - VLAN 3998 on fnts-chi01-aggacc-sw11`, pending approval |

The record is written to
`reports/cvp_change_controls/test/cc_test_<switch>_vlan<id>.json` (change
control ID and task IDs). The cleanup reads it.

## 3. Review it in CloudVision, then decline it

1. Open the task and check its config diff: it should add only the two VLAN
   lines.
2. Decline the change control (**Reject**, or delete it). Do not approve it.

## 4. Clean up

```bash
ansible-playbook -i inventory/hosts.yml playbooks/cvp_change_control_test.yml -e cc_test_switch=fnts-chi01-aggacc-sw11 -e cc_test_vlan_id=3998 -e cc_test_action=cleanup
```

It:

1. Stops if the change control was approved and ran: the VLAN may be on the
   switch, and removing it is a real change, made in CloudVision.
2. Deletes the change control if it still exists.
3. Cancels the test's task. CloudVision then takes the configlet off the
   switch again.
4. Checks that the switch no longer has the configlet, then deletes the
   configlet.

If step 4 stops (the configlet is still on the switch), remove it from the
switch in Network Provisioning, cancel the task that creates, and run the cleanup
again.

Back to [examples](README.md).
