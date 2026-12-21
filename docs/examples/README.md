# Examples

Focused, copy-paste runnable examples. Each file covers one operator task.

| Example | Description |
|---|---|
| [five-steps.md](five-steps.md) | Five playbooks, `-e vlan_id -e dc` only: discover, push to CloudVision, deploy (manual change control approval), verify, prune the MLS with rollback |
| [migrate-vlan.md](migrate-vlan.md) | One command, end to end: discovery, readiness check, NetBox VNI / route targets, configlets, CloudVision change control, verification, prune dry run |
| [collect-validation-data.md](collect-validation-data.md) | Read-only capture of switch outputs, NetBox L2VPN answers and CloudVision results (secrets removed) to check the code against real data |
| [discover-vlan.md](discover-vlan.md) | Read-only VLAN discovery plus a separate prune report (EOS sessions) |
| [loop-guard.md](loop-guard.md) | L2 loop guard: one EVPN-legacy bridge at the cutover, trunk cuts in the VNI configlet, and the `loop_break.yml` kill switch |
| [prune-vlan.md](prune-vlan.md) | Prune eligible switches: dry-run by default, apply only with approval; post-prune check, automatic rollback, keep or undo with `prune_finalize.yml` |
| [generate-config-without-cvp-push.md](generate-config-without-cvp-push.md) | Generate migration configlets locally without CVP push |
| [export-vlan-to-netbox.md](export-vlan-to-netbox.md) | Standalone NetBox export (dry-run default) |
| [cvp-studios-onboarding.md](cvp-studios-onboarding.md) | Onboard switches to Static Configuration Studio for `cvp_deploy_method: studios` (AVD `cv_deploy`) |
| [cvp-change-control-test.md](cvp-change-control-test.md) | Test the CloudVision push with one unused VLAN on one switch: a change control you decline, then a cleanup |
| [cvp-container-onboarding.md](cvp-container-onboarding.md) | Move switches out of CloudVision's Undefined / Unassigned container so configlets can be applied |
| [netbox-drift.md](netbox-drift.md) | Read-only report: VLAN records vs NetBox (VLAN, tenant, VNI, route targets, prefixes / VRF) |
| [allocate-vni.md](allocate-vni.md) | A VLAN's VNI and route target from NetBox IPAM route targets: reuse, or the next free number per DC and tenant |

For the full flag reference, see [USAGE_GUIDE.md](../USAGE_GUIDE.md).

Back to [documentation index](../README.md).
