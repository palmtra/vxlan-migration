# -*- coding: utf-8 -*-
"""L2 loop guard for the cutover: one bridge between EVPN and legacy L2.

Before the change, the VLAN is one legacy L2 domain (MLS plus plain trunks to
the leaves) that STP keeps loop-free. Once the change control maps the VLAN
to a VNI, the overlay is a second L2 domain for the same VLAN. Every leaf
pair that has the VNI and still carries the VLAN on a trunk to the MLS
bridges the two, and so does a non-VTEP switch linked both to such a leaf
and to the MLS. STP does not see a loop through the overlay (BPDUs do not
cross VXLAN), so two bridges or more are a loop from the moment the change
control executes.

The guard keeps exactly one bridge, the designated interconnect:

* ``legacy_interconnect`` in the VLAN record names the leaf pair that keeps
  its MLS trunk during the migration (it keeps the MLS gateway in reach).
  With a single bridge discovered, that one is used without naming it.
* Every other leaf that gets the VNI loses the VLAN from its MLS-facing
  trunk **in the same configlet** as the VNI mapping, so it leaves the
  legacy domain in the same commit that joins it to the overlay. A CVP
  rollback of the change control puts the trunk back.
* Anything else that would still bridge (a second bridge with no
  designation, a non-VTEP switch attached to both domains) stops the deploy
  unless the engineer accepts the risk for the run.
"""

from vlan_lib.parsers import _normalize_interface_name

from ansible.errors import AnsibleFilterError


def _hosts(value):
    if isinstance(value, dict):
        value = value.get("switches") or []
    if isinstance(value, str):
        value = [part.strip() for part in value.split(",")]
    return [str(item).strip() for item in value or [] if str(item).strip()]


def _report_for(reports, vlan_id):
    for report in reports or []:
        if not isinstance(report, dict):
            continue
        if vlan_id is None or str(report.get("vlan_id")) == str(vlan_id):
            return report
    return {}


def _bridge_key(item):
    """Bridges are counted per bundle, so an MLAG leaf pair counts once:

    * by the MLS-side port-channel: the pair's bundle lands on the same vPC /
      MLAG port-channel number on both MLS switches;
    * else (the MLS side did not report a port-channel) by the leaf pair's
      shared VTEP address and the leaf-side port-channel: an MLAG pair shares
      its VTEP (Loopback1), unrelated leaves never do;
    * else per leaf port. Counting too many only asks for legacy_interconnect;
      counting too few would hide a loop, so nothing else is merged.
    """
    mls_if = _normalize_interface_name(item.get("mls_if") or "")
    if mls_if.startswith("po"):
        return "mls %s" % mls_if
    vtep_if = _normalize_interface_name(item.get("vtep_if") or "")
    vtep_ip = str(item.get("vtep_ip") or "").strip()
    if vtep_ip and vtep_if.startswith("po"):
        return "vtep %s %s" % (vtep_ip, vtep_if)
    return "leaf %s %s" % (item.get("vtep"), vtep_if)


def _as_cuts(items):
    cuts = {}
    for item in items:
        iface = item.get("vtep_if") or ""
        if not iface:
            continue
        ports = cuts.setdefault(item["vtep"], [])
        if iface not in ports:
            ports.append(iface)
    return cuts


def legacy_loop_plan(reports, record=None, vni_hosts=None, vlan_id=None, risk_accepted=False):
    """Decide the one EVPN-legacy bridge for the cutover and what to cut.

    *reports* are this run's discovery reports, *record* the VLAN record,
    *vni_hosts* the switches the change control gives the VNI. Returns
    ``{status, blockers, warnings, interconnect, cuts, bridges_before,
    bridges_after, dual_attached, risk_accepted}``. ``interconnect`` and
    ``cuts`` are ``{switch: [interface, ...]}`` on the leaf side. ``status``
    is ``ok``, ``blocked``, ``risk_accepted`` or ``no_discovery``.
    """
    record = record if isinstance(record, dict) else {}
    vni_hosts = set(_hosts(vni_hosts))
    vlan_id = vlan_id if vlan_id is not None else record.get("id")
    designated = _hosts(record.get("legacy_interconnect"))
    report = _report_for(reports, vlan_id)
    plan = {
        "vlan_id": vlan_id,
        "status": "ok",
        "blockers": [],
        "warnings": [],
        "designated": designated,
        "interconnect": {},
        "cuts": {},
        "bridges_before": [],
        "bridges_after": [],
        "dual_attached": [],
        "risk_accepted": bool(risk_accepted),
    }
    if not report:
        # No discovery in this run (deploy_discovery=false): only what the
        # record says. The interconnect is the named pair, cuts the recorded ones.
        plan["status"] = "no_discovery"
        recorded = record.get("legacy_trunk_cuts") if isinstance(record.get("legacy_trunk_cuts"), dict) else {}
        plan["cuts"] = {host: list(ports or []) for host, ports in recorded.items() if host in vni_hosts or not vni_hosts}
        plan["warnings"].append(
            "No discovery in this run: the L2 loop guard could not check the leaf-to-MLS trunks. "
            "Cuts come from the record's legacy_trunk_cuts only (%s)."
            % (", ".join("%s %s" % (h, "/".join(p)) for h, p in sorted(plan["cuts"].items())) or "none")
        )
        return plan

    l2 = report.get("l2_attachment") or {}
    links = [
        item
        for item in l2.get("interconnects") or []
        if isinstance(item, dict) and item.get("vtep") in vni_hosts and item.get("vtep_if")
    ]
    keys = {}
    for item in links:
        keys.setdefault(_bridge_key(item), []).append(item)
    plan["bridges_before"] = [
        "%s (%s)" % (key, ", ".join(sorted({"%s %s" % (i["vtep"], i["vtep_if"]) for i in items})))
        for key, items in sorted(keys.items())
    ]

    dual = []
    for group in l2.get("groups") or []:
        if group.get("status") != "dual_attached":
            continue
        vteps = {link.get("peer") for link in group.get("vtep_links") or []}
        if vteps & vni_hosts:
            dual.append(
                "%s (VTEP %s; MLS %s)"
                % (
                    ", ".join(group.get("members") or []),
                    ", ".join(sorted(vteps & vni_hosts)),
                    ", ".join(
                        "%s via %s" % (link.get("peer"), link.get("member_if") or "?")
                        for link in group.get("mls_links") or []
                    ),
                )
            )
    plan["dual_attached"] = dual

    if designated:
        keep = [item for item in links if item["vtep"] in designated]
        cut = [item for item in links if item["vtep"] not in designated]
        missing = [host for host in designated if host not in vni_hosts]
        if missing:
            plan["blockers"].append(
                "legacy_interconnect %s does not get the VNI in this change (not in target_switches): "
                "the overlay would have no path to the legacy side. Name a pair that gets the VNI."
                % ", ".join(missing)
            )
        if not keep:
            plan["blockers"].append(
                "legacy_interconnect %s has no trunk to the MLS carrying VLAN %s in this discovery. "
                "Name the leaf pair that is linked to the MLS, or check its LLDP neighbors."
                % (", ".join(designated), vlan_id)
            )
        plan["interconnect"] = _as_cuts(keep)
        plan["cuts"] = _as_cuts(cut)
        bridges_after = ["designated %s" % ", ".join(designated)] if keep else []
    elif len(keys) > 1:
        plan["blockers"].append(
            "VLAN %s would be bridged between EVPN and legacy L2 at %d points once the VNI is live: %s. "
            "STP does not see a loop through the overlay. Name the one leaf pair that keeps its MLS trunk "
            "in the record (legacy_interconnect: [<leaf>, <leaf>]); the others lose the VLAN from their "
            "MLS trunk in the same change." % (vlan_id, len(keys), "; ".join(plan["bridges_before"]))
        )
        bridges_after = list(plan["bridges_before"])
    else:
        plan["interconnect"] = _as_cuts(links)
        bridges_after = list(plan["bridges_before"])
        if links:
            plan["warnings"].append(
                "One EVPN-legacy bridge, used as the interconnect: %s. Name it in legacy_interconnect "
                "to make it explicit." % "; ".join(plan["bridges_before"])
            )
    plan["bridges_after"] = bridges_after + ["non-VTEP %s" % item for item in dual]

    if dual and len(plan["bridges_after"]) > 1:
        plan["blockers"].append(
            "Non-VTEP switches attached to both a leaf that gets the VNI and the MLS bridge EVPN and "
            "legacy L2 too: %s. With the interconnect that is a loop until their MLS link is pruned "
            "(phase 1, only possible once the VNI is live). Cut that link at the cutover, re-home the "
            "switch, or accept the risk for this run with -e loop_risk_accepted=true."
            % "; ".join(dual)
        )

    if plan["blockers"]:
        plan["status"] = "risk_accepted" if risk_accepted else "blocked"
    return plan


def legacy_trunk_cut_cli(cuts, host, vlan_id, indent="   "):
    """EOS CLI that takes *vlan_id* off *host*'s MLS-facing trunks."""
    if not isinstance(cuts, dict):
        raise AnsibleFilterError("legacy_trunk_cut_cli expects a {switch: [interface]} dict, got %s" % type(cuts))
    lines = []
    for iface in cuts.get(host) or []:
        lines.append("interface %s" % iface)
        lines.append("%sswitchport trunk allowed vlan remove %s" % (indent, int(vlan_id)))
        lines.append("!")
    return lines


def legacy_loop_summary(plan):
    """Lines for the run output."""
    plan = plan or {}
    lines = [
        "L2 loop guard for VLAN %s: %s" % (plan.get("vlan_id"), plan.get("status", "")),
        "EVPN-legacy bridges found: %s" % ("; ".join(plan.get("bridges_before") or []) or "none"),
        "Interconnect kept: %s"
        % ("; ".join("%s %s" % (h, "/".join(p)) for h, p in sorted((plan.get("interconnect") or {}).items())) or "none"),
        "Cut in the change (VLAN off the MLS trunk, same configlet as the VNI): %s"
        % ("; ".join("%s %s" % (h, "/".join(p)) for h, p in sorted((plan.get("cuts") or {}).items())) or "none"),
    ]
    lines += ["BLOCKER: %s" % item for item in plan.get("blockers") or []]
    lines += ["Warning: %s" % item for item in plan.get("warnings") or []]
    return lines
