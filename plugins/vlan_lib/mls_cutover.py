# -*- coding: utf-8 -*-
"""MLS cutover: the legacy side of a VLAN, pruned from the MLS only.

Used by playbooks/3_cutover.yml (core/mls_cutover.yml), before the CloudVision
push by default (mls_cutover_stage), or after the change control has put the
VLAN on the fabric (the anycast gateway leaves leave the legacy L2 in that
change, see loop_guard.py). On each legacy MLS switch that still carries the
VLAN:

* default: take the VLAN off every trunk to other switches (the vPC / MLAG
  peer-link is kept), then shut the SVI (``interface Vlan<id>`` /
  ``shutdown``). Reversible on the box with ``no shutdown``.
* advanced: the same trunks, then ``no interface Vlan<id>`` and
  ``no vlan <id>``.

Nothing is planned on other switches. Each plan carries the same execution
(EOS configure session with a commit timer, NX-OS checkpoint) the prune role
applies, records and rolls back.
"""

from ansible.errors import AnsibleFilterError

from vlan_lib.l2_domain import device_role, vlan_live_on_vtep
from vlan_lib.parsers import _normalize_interface_name
from vlan_lib.prune import _prune_action, _svi_remove_cli, _trunk_remove_cli, _vlan_remove_cli, build_prune_execution


def _svi_shutdown_cli(vlan_id, os_family):
    indent = "  " if os_family == "nxos" else "   "
    return "interface Vlan%s\n%sshutdown" % (int(vlan_id), indent)


def _report_for(reports, vlan_id):
    for report in reports or []:
        if isinstance(report, dict) and (vlan_id is None or str(report.get("vlan_id")) == str(vlan_id)):
            return report
    return {}


def _mls_trunks(device, base_plan):
    """Trunks to other switches carrying the VLAN, as the discovery prune plan has them."""
    trunks = []
    for action in list(base_plan.get("actions") or []) + list(base_plan.get("blocked_actions") or []):
        if action.get("op") == "trunk_remove_vlans" and action.get("interface"):
            trunks.append(action["interface"])
    if not trunks:
        skip = {
            _normalize_interface_name(i)
            for i in list(device.get("peer_link_ports") or []) + list(device.get("exempt_trunk_ports") or [])
        }
        candidates = device.get("switch_uplink_ports")
        if candidates is None:
            candidates = device.get("trunk_ports") or []
        trunks = [i for i in candidates if _normalize_interface_name(i) not in skip]
    unique = []
    seen = set()
    for iface in trunks:
        key = _normalize_interface_name(iface)
        if key not in seen:
            seen.add(key)
            unique.append(iface)
    return unique


def mls_cutover_plans(reports, vlan_id=None, advanced=False, commit_timer=None, before_push=False):
    """One plan per legacy MLS switch that still carries *vlan_id*.

    ``status`` is ``ready`` (``actions`` filled), or why it waits
    (``blocked_until_vni_live``, ``blocked_by_compute_endpoints``) with the
    CLI under ``blocked_actions``. A switch with nothing left to do (VLAN and
    SVI already gone, or SVI shut and no trunk carrying it) gets no plan.

    *before_push* (``mls_cutover_stage: before_push``): the cutover runs
    before the CloudVision push, so no leaf maps the VLAN to a VNI yet and
    that does not block it. The VLAN has no gateway until the change control
    runs. The shutdown (not advanced) is committed at once with its inverse
    recorded (``commit_mode`` ``now``): a commit timer could expire after the
    anycast gateway is live and bring the MLS gateway back next to it.
    """
    if not isinstance(reports, list):
        raise AnsibleFilterError("mls_cutover_plans expects the discovery reports list, got %s" % type(reports))
    report = _report_for(reports, vlan_id)
    if not report:
        return []
    vid = int(report.get("vlan_id"))
    advanced = str(advanced).strip().lower() in ("true", "yes", "1")
    before_push = str(before_push).strip().lower() in ("true", "yes", "1")
    devices = [d for d in report.get("devices") or [] if isinstance(d, dict) and d.get("hostname")]
    # Discovery's own roles first (it tells a legacy-tier access switch from an MLS).
    known = (report.get("l2_attachment") or {}).get("roles") or {}
    roles = {d["hostname"]: known.get(d["hostname"]) or device_role(d) for d in devices}
    vni_live = sorted(d["hostname"] for d in devices if roles[d["hostname"]] == "vtep" and vlan_live_on_vtep(d, vid))
    base_plans = {p.get("hostname"): p for p in report.get("prune_plans") or [] if isinstance(p, dict)}

    plans = []
    for device in sorted(devices, key=lambda d: d["hostname"]):
        host = device["hostname"]
        if roles[host] != "mls":
            continue
        if not device.get("vlan_present") and not device.get("svi_present"):
            continue
        os_family = str(device.get("os_family") or "eos").lower()
        base = base_plans.get(host) or {}
        actions = [
            _prune_action(
                "trunk_remove_vlans",
                interface=iface,
                vlans=[vid],
                cli=_trunk_remove_cli(iface, [vid], os_family),
                source="discovery",
                confidence="high",
            )
            for iface in _mls_trunks(device, base)
        ]
        svi_shut = bool((device.get("svi_details") or {}).get("shutdown"))
        if advanced:
            if device.get("svi_present"):
                actions.append(_prune_action("no_interface_vlan", vlan_id=vid, cli=_svi_remove_cli(vid),
                                             note="Removes the legacy gateway SVI."))
            if device.get("vlan_present"):
                actions.append(_prune_action("no_vlan", vlan_id=vid, cli=_vlan_remove_cli(vid),
                                             note="Last: after the trunks and the SVI."))
        elif device.get("svi_present") and not svi_shut:
            actions.append(_prune_action("svi_shutdown", vlan_id=vid, cli=_svi_shutdown_cli(vid, os_family),
                                         note="Shuts the legacy gateway; the anycast gateway on the leaves takes over."))
        if not actions:
            continue

        status, reason = "ready", ""
        if not vni_live and not before_push:
            status = "blocked_until_vni_live"
            reason = ("No leaf maps VLAN %s to a VNI yet: run the change control (step 3) first. "
                      "Shutting the MLS gateway now drops it for every endpoint." % vid)
        elif base.get("endpoint_ports"):
            status = "blocked_by_compute_endpoints"
            reason = ("%s has endpoints on VLAN %s on %s: they lose the gateway. Re-home them to the "
                      "fabric first." % (host, vid, ", ".join(base["endpoint_ports"])))

        ready = status == "ready"
        plans.append(
            {
                "hostname": host,
                "os_family": os_family,
                "vlan_ids": [vid],
                "placement_role": "mls_cutover",
                "mode": "advanced" if advanced else "shutdown",
                "phase": 1,
                "phase_label": ("MLS: trunks, remove the SVI and the VLAN" if advanced
                                else "MLS: trunks, shut the gateway SVI"),
                "source_gateway": bool(device.get("svi_present")),
                "status": status,
                "blocked_reason": reason,
                "actions": actions if ready else [],
                "blocked_actions": [] if ready else actions,
                "vni_live_on": vni_live,
                "destructive": advanced,
                "human_required": True,
                "apply_automated": False,
                # The CLI is shown for a waiting plan too; only ready plans are applied.
                "cutover_stage": "before_push" if before_push else "after_change_control",
                "execution": build_prune_execution(
                    os_family, [vid], actions, commit_timer, host,
                    commit_mode="now" if before_push and not advanced else "timer",
                ),
            }
        )
    return plans
