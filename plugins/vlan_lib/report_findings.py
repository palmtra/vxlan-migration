# -*- coding: utf-8 -*-
"""Findings and action items of a discovery report, the fabric readiness
summary and the L3 VNI the VLAN resolves to.

Part of the discovery report (vlan_lib.reports builds the report from these).
"""

from vlan_lib.common import vlan_db_record_filename
from vlan_lib.placement import device_tier, vlan_gateway_hosts


def _vni_findings(vlan, devices):
    vlan_id = int(vlan.get("id"))
    wanted = vlan.get("vni")
    already = []
    conflicts = []
    for device in devices or []:
        for item in device.get("vxlan_mappings") or []:
            if item.get("vlan_id") == vlan_id:
                already.append({"hostname": device.get("hostname"), "vni": item.get("vni")})
            elif wanted not in (None, "") and str(item.get("vni")) == str(wanted):
                conflicts.append(
                    {"hostname": device.get("hostname"), "vlan_id": item.get("vlan_id"), "vni": wanted}
                )
    return already, conflicts


EOS_SVI_MTU_MAX = 9214


def _split_gateway_for_fabric(model, gateway):
    """Shape the routing and gateway blocks for the fabric SVI.

    Only the primary subnet moves: secondary subnets stay out of the fabric
    and are flagged. Statics and BGP were already associated using every
    subnet. The SVI keeps the legacy MTU, capped at the EOS maximum.
    """
    notes = []
    routing = model.setdefault("routing", {})
    secondary = [
        item["prefix"] for item in (gateway or {}).get("subnets") or [] if item.get("secondary")
    ]
    if secondary:
        routing["prefixes"] = [p for p in routing.get("prefixes") or [] if p not in secondary]
        routing["secondary_prefixes"] = secondary
        notes.append(
            "Renumber the hosts in secondary subnet(s) %s, or plan to carry them: they are not "
            "migrated, and lose their gateway when the MLS SVI goes." % ", ".join(secondary)
        )
    mtu = (gateway or {}).get("mtu")
    block = model.setdefault("gateway", {})
    if mtu:
        block["svi_mtu"] = min(int(mtu), EOS_SVI_MTU_MAX)
        if int(mtu) > EOS_SVI_MTU_MAX:
            notes.append(
                "Nothing to do: legacy SVI MTU %s is above the EOS maximum, so the fabric SVI "
                "is generated with %s." % (mtu, EOS_SVI_MTU_MAX)
            )
    return notes


def fabric_readiness(report):
    """Is every fabric leaf that will carry the VLAN a ready HER VTEP?

    The fabric is Arista EOS built by AVD. BUM is head-end replication with
    an EVPN flood list, sourced from the VTEP loopback. For an L3 migration
    the gateway VRF must already have an L3 VNI on each leaf that hosts the
    SVI: every participating leaf (distributed_anycast) or the gateway leaf
    pair (centralized_anycast).
    """
    devices = {device.get("hostname"): device for device in report.get("devices") or []}
    placement = (report.get("deployment_model") or {}).get("placement") or {}
    wanted = []
    for key in ("gateway_leafs", "participating_leafs"):
        for leaf in placement.get(key) or []:
            hostname = leaf.get("hostname") if isinstance(leaf, dict) else leaf
            if hostname and hostname not in wanted:
                wanted.append(hostname)
    gateway = report.get("gateway_assessment") or {}
    vrf = gateway.get("vrf") or ""
    l3 = report.get("migration_type") == "l3" and vrf not in ("", "default")
    svi_hosts = vlan_gateway_hosts(
        {
            "service_type": report.get("migration_type"),
            "gateway_mode": gateway.get("mode"),
            "target_switches": placement.get("participating_leafs"),
            "gateway_leafs": placement.get("gateway_leafs"),
        }
    )
    checked = []
    issues = []
    missing_vrf = []
    for hostname in wanted:
        device = devices.get(hostname)
        if device is None:
            issues.append(
                "Re-run discovery with %s reachable: it is a fabric leaf for this VLAN and its VTEP "
                "is unchecked." % hostname
            )
            continue
        if device_tier(device) != "fabric":
            continue
        vxlan = device.get("vxlan_interface") or {}
        expected = device.get("expected_vtep_source") or "Loopback1"
        row = {
            "hostname": hostname,
            "present": bool(vxlan.get("present")),
            "source_interface": vxlan.get("source_interface") or "",
            "source_ip": vxlan.get("source_ip") or "",
            "replication_mode": vxlan.get("replication_mode") or "",
            "flood_list_source": vxlan.get("flood_list_source") or "",
            "l3_vni": (vxlan.get("vrf_vni") or {}).get(vrf) if vrf else None,
            "svi_host": hostname in svi_hosts,
        }
        checked.append(row)
        if not row["present"]:
            issues.append(
                "Build the VTEP on %s before the VNI goes there (Vxlan1 sourced from %s, head-end "
                "replication, EVPN flood list): it has no Vxlan interface." % (hostname, expected)
            )
            continue
        if row["replication_mode"] != "headend":
            issues.append(
                "Set head-end replication on %s: it floods BUM with %s."
                % (hostname, row["replication_mode"] or "an unknown mode")
            )
        if row["flood_list_source"].upper() != "EVPN":
            issues.append(
                "Build the head-end flood list on %s from EVPN type-3 routes: it uses %s."
                % (hostname, row["flood_list_source"] or "an unknown source")
            )
        if row["source_interface"].lower() != expected.lower():
            issues.append(
                "Change the VTEP source on %s to %s: it is %s."
                % (hostname, expected, row["source_interface"] or "unset")
            )
        if l3 and row["l3_vni"] is None and hostname in svi_hosts:
            missing_vrf.append(hostname)
    if missing_vrf:
        subject = {1: "the leaf does not have", 2: "neither leaf has"}.get(
            len(missing_vrf), "none of these leaves has"
        )
        issues.append(
            "Create VRF %s on %s first: %s that VRF set up for routing in the fabric (no L3 VNI). "
            "Add it in AVD with its L3 VNI and deploy it before the gateway moves; the VLAN "
            "configlet puts the SVI in the VRF but does not create it."
            % (vrf, ", ".join(missing_vrf), subject)
        )
    return {"checked": checked, "issues": issues, "vrf": vrf if l3 else ""}


def _rebuild_items(report):
    """L3 objects the generated VLAN configlet does not carry; rebuilt by hand."""
    if report.get("migration_type") != "l3":
        return []
    items = []
    services = (report.get("gateway_assessment") or {}).get("services") or {}
    parts = []
    for item in services.get("dhcp_relay") or []:
        parts.append("DHCP relay %s%s" % (item.get("server"), " (vrf %s)" % item["vrf"] if item.get("vrf") else ""))
    for item in services.get("acls") or []:
        parts.append("ACL %s %s" % (item.get("name"), item.get("direction") or ""))
    for key, label in (("pbr", "PBR"), ("ipv6_addresses", "IPv6"), ("multicast", "multicast"), ("nat", "NAT"), ("urpf", "uRPF")):
        for value in services.get(key) or []:
            parts.append("%s %s" % (label, value))
    if parts:
        items.append(
            "Rebuild on the fabric SVI by hand, the VLAN configlet does not carry them: %s."
            % "; ".join(part.strip() for part in parts)
        )
    if services.get("other_lines"):
        items.append(
            "Review these legacy SVI lines, discovery did not recognise them: %s."
            % ", ".join("`%s`" % line for line in services["other_lines"])
        )
    routing = (report.get("deployment_model") or {}).get("routing") or {}
    parts = []
    for route in routing.get("static_routes") or []:
        parts.append(
            "static %s via %s%s%s"
            % (
                route.get("prefix"),
                route.get("next_hop") or route.get("interface"),
                " vrf %s" % route["vrf"] if route.get("vrf") else "",
                " (%s)" % route["name"] if route.get("name") else "",
            )
        )
    for peer in routing.get("bgp_peers") or []:
        parts.append(
            "BGP peer %s AS %s%s%s"
            % (
                peer.get("neighbor"),
                peer.get("remote_as") or "?",
                " vrf %s" % peer["vrf"] if peer.get("vrf") else "",
                " (%s)" % peer["description"] if peer.get("description") else "",
            )
        )
    if parts:
        items.append(
            "Recreate in the fabric before the gateway moves, the VLAN configlet does not carry them: %s."
            % "; ".join(parts)
        )
    return items


def resolve_l3_vni(report):
    """The L3 VNI of the gateway VRF: ``{vni, source, by_vni}``.

    The SSOT record's ``evpn.l3.vni`` wins. Otherwise it is the VNI every
    gateway leaf maps the VRF to in ``show interfaces Vxlan1`` (from
    fabric_readiness). When the leaves disagree, *vni* is None and *by_vni*
    names who has which. L2 migrations have no L3 VNI.
    """
    if report.get("migration_type") != "l3":
        return {"vni": None, "source": "not needed (L2 migration)", "by_vni": {}}
    record = (((report.get("deployment_model") or {}).get("evpn") or {}).get("l3") or {}).get("vni")
    if record not in (None, ""):
        return {"vni": int(record), "source": "SSOT record (evpn.l3.vni)", "by_vni": {}}
    readiness = report.get("fabric_readiness") or {}
    by_vni = {}
    for row in readiness.get("checked") or []:
        if row.get("svi_host") and row.get("l3_vni") is not None:
            by_vni.setdefault(int(row["l3_vni"]), []).append(row.get("hostname"))
    if len(by_vni) == 1:
        vni, hosts = next(iter(by_vni.items()))
        return {
            "vni": vni,
            "source": "fabric: VRF %s maps to it on %s (show interfaces Vxlan1)" % (readiness.get("vrf"), ", ".join(hosts)),
            "by_vni": by_vni,
        }
    if len(by_vni) > 1:
        return {"vni": None, "source": "fabric leaves disagree", "by_vni": by_vni}
    return {"vni": None, "source": "not found: no gateway leaf maps the VRF to a VNI", "by_vni": {}}


def _finding_vni(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def build_findings(report):
    """Everything an engineer must resolve or know before this VLAN migrates.

    Each finding is ``{kind, category, severity, text}``:

    - kind: ``blocker`` (fix before the change), ``decision`` (an engineer
      or app owner must choose or confirm), ``risk`` (proceed with the
      mitigation named), ``task`` (work the generated config does not do),
      ``sequencing`` (waits on an earlier step), ``info``.
    - category: coverage, scope, gateway, fabric, routing, l2, prune,
      placement, naming, vni, endpoints.
    - severity: high, medium, low.

    L2 VNI findings also carry ``topic`` (``proposed``, ``missing``,
    ``existing_mapping``) and ``vni``, so the migration gate can tell which
    ones a VNI from NetBox settles.

    The order is stable, so IDs assigned from it are stable between runs of
    the same network state.
    """
    found = []

    def add(kind, category, severity, text, **extra):
        found.append(dict({"kind": kind, "category": category, "severity": severity, "text": text}, **extra))

    def add_all(kind, category, severity, texts):
        for text in texts or []:
            add(kind, category, severity, text)

    def add_gateway_notes(texts):
        for text in texts or []:
            if str(text).startswith("Nothing to do"):
                add("info", "gateway", "low", text)
            else:
                add("risk", "gateway", "medium", text)

    if report.get("in_vlan_db") is False:
        data_center = (
            report.get("data_center")
            or ((report.get("deployment_model") or {}).get("site") or {}).get("data_center")
            or "<dc>"
        )
        starter_path = (report.get("vni_allocation") or {}).get("path") or "reports/%s/%s/%s" % (
            data_center,
            report.get("vlan_slug") or "<vlan>",
            vlan_db_record_filename(report.get("vlan_id") or 0, report.get("vlan_name") or "vlan"),
        )
        add("blocker", "scope", "high",
            "VLAN %s is not in the VLAN DB (vars/vlans/%s/). Copy the starter record discovery wrote (%s) "
            "there and set evpn.l2.vni: the VLAN record is authoritative, and nothing in this report replaces it."
            % (report.get("vlan_id"), data_center, starter_path),
        )
    for host in report.get("not_discovered") or []:
        add("blocker", "coverage", "high", 
            "Fix reachability to %s and re-run discovery: it was not discovered (unreachable or failed), "
            "so placement and prune lists may be incomplete." % host
        )
    for device in report.get("devices") or []:
        for error in device.get("errors") or []:
            add("blocker", "coverage", "high", 
                "%s: `%s` failed: %s. Re-run discovery or run the command by hand."
                % (device.get("hostname"), error.get("command"), error.get("error"))
            )
        for table, check in sorted((device.get("parse_checks") or {}).items()):
            for problem in (check or {}).get("problems") or []:
                add("blocker", "coverage", "high", 
                    "%s: the %s output was not fully read (%s). Endpoints may be missing: send the raw "
                    "output (in the JSON report) so the parser can be fixed."
                    % (device.get("hostname"), "MAC table" if table == "mac_table" else "ARP", problem)
                )
    if not report.get("switches_vlan_defined") and not report.get("switches_with_svi"):
        add("info", "scope", "low", 
            "VLAN %s is not configured on any discovered switch. Nothing to migrate or prune here."
            % report.get("vlan_id")
        )
        return found
    add_all("risk", "gateway", "medium", (report.get("gateway_assessment") or {}).get("warnings") or [])
    add_all("blocker", "fabric", "high", (report.get("fabric_readiness") or {}).get("issues") or [])
    l3_vni = resolve_l3_vni(report)
    if len(l3_vni["by_vni"]) > 1:
        add(
            "blocker",
            "fabric",
            "high",
            "Make the L3 VNI of VRF %s the same on every gateway leaf: %s."
            % (
                (report.get("fabric_readiness") or {}).get("vrf") or "",
                "; ".join("%s on %s" % (vni, ", ".join(hosts)) for vni, hosts in sorted(l3_vni["by_vni"].items())),
            ),
        )
    add_gateway_notes(report.get("gateway_notes") or [])
    add_all("task", "routing", "high", _rebuild_items(report))
    add_all("risk", "l2", "medium", (report.get("l2_attachment") or {}).get("issues") or [])
    for plan in report.get("link_prune_plans") or []:
        if str(plan.get("status") or "").startswith("blocked"):
            add("sequencing", "prune", "low", 
                "Link prune on %s is blocked: %s." % (plan["hostname"], plan.get("blocked_reason") or "")
            )
    for plan in report.get("prune_plans") or []:
        if plan.get("status") == "blocked_until_gateway_moved":
            add("sequencing", "prune", "low", "Teardown of %s is blocked: %s." % (plan["hostname"], plan.get("blocked_reason") or ""))
    for item in (report.get("placement_analysis") or {}).get("switches") or []:
        if item.get("role") == "prune_eligible" and item.get("idle_ports"):
            add("decision", "prune", "medium", 
                "Confirm nothing needs VLAN %s on %s before pruning: these ports face endpoints or other "
                "devices but carry no MACs on the VLAN, and the prune removes it from them: %s."
                % (report.get("vlan_id"), item.get("hostname"), ", ".join(item["idle_ports"]))
            )
        if item.get("role") == "review":
            add("decision", "placement", "medium", 
                "Review %s before migrating: %s" % (item.get("hostname"), "; ".join(item.get("nonqualifying") or []))
            )
    if report.get("needs_vlan_name"):
        add("decision", "naming", "medium", 
            "Agree the VLAN name and set site.vlan.name (or -e manual_vlan_name=): switches disagree (%s)."
            % (", ".join(report.get("name_candidates") or []) or "none found")
        )
    stp = report.get("spanning_tree") or {}
    if stp.get("present") and not stp.get("root_hostname"):
        add("blocker", "coverage", "medium", 
            "Find the switch that is STP root %s and add it to discovery: it is not a discovered switch, "
            "so the VLAN extends beyond discovery scope." % stp.get("root_address")
        )
    if stp.get("inconsistent_roots"):
        add("risk", "l2", "high", 
            "Check the L2 domain for a split: switches disagree on the STP root (%s)."
            % ", ".join([stp.get("root_address")] + stp["inconsistent_roots"])
        )
    for item in report.get("vni_conflicts") or []:
        add("blocker", "vni", "high", 
            "Pick another VNI: %s is already mapped to VLAN %s on %s." % (item["vni"], item["vlan_id"], item["hostname"])
        )
    for item in report.get("vxlan_already_mapped") or []:
        add("decision", "vni", "medium", 
            "Confirm VNI %s matches evpn.l2.vni: the VLAN is already VXLAN-mapped on %s."
            % (item["vni"], item["hostname"]),
            topic="existing_mapping", vni=_finding_vni(item.get("vni")),
        )
    summary = (report.get("endpoint_table") or {}).get("summary") or {}
    if summary.get("uplink_only"):
        add("risk", "endpoints", "medium", 
            "Extend discovery to the switches behind those trunks: %s active IP(s) are only seen on "
            "switch-to-switch trunks, so their edge switch is outside discovery scope." % summary["uplink_only"]
        )
    gmac = report.get("gateway_mac") or {}
    if gmac.get("applies"):
        for item in gmac.get("legacy") or []:
            if not item.get("virtual_mac"):
                add("decision", "gateway", "medium", 
                    "Find the MAC hosts use for gateway %s: %s group %s on %s has no well-known virtual MAC (%s). "
                    "Read it from a host's ARP table or `show %s` before the cutover."
                    % (item["vip"], item["protocol"].upper(), item["group"], item["hostname"], item["mac_source"],
                       item["protocol"])
                )
        if gmac.get("fabric_missing"):
            add("blocker", "fabric", "high", 
                "Set `ip virtual-router mac-address` on %s before the gateway moves: `ip address virtual` needs it, "
                "and discovery found none there." % ", ".join(gmac["fabric_missing"])
            )
        if len(gmac.get("fabric_macs") or {}) > 1:
            add("blocker", "fabric", "high", 
                "Make the anycast gateway MAC the same on every gateway leaf: %s."
                % "; ".join("%s on %s" % (mac, ", ".join(hosts)) for mac, hosts in sorted(gmac["fabric_macs"].items()))
            )
        if gmac.get("changes"):
            vips = ", ".join(sorted({item["vip"] for item in gmac.get("legacy") or []}))
            add("risk", "gateway", "high", 
                "The gateway MAC changes at cutover: hosts cache %s as %s; the fabric answers with %s. A host updates "
                "its entry when the fabric gateway ARPs for it (the post-cutover ping of every baseline endpoint does "
                "this) or when the entry ages out; until then it sends to the old MAC. Ping every endpoint from the "
                "fabric gateway right after the cutover, and check hosts that do not answer."
                % (vips, ", ".join(gmac.get("legacy_macs") or []), gmac["fabric_mac"])
            )
    collection = report.get("endpoint_collection") or {}
    for note in collection.get("notes") or []:
        add("risk", "coverage", "low", "Endpoint tables: %s. Check the JSON output on that switch." % note)
    for item in (collection.get("refresh") or {}).get("skipped_subnets") or []:
        add("risk", "coverage", "medium", 
            "ARP refresh skipped %s: silent hosts there may be missing. Raise "
            "discovery_arp_refresh_max_hosts or check those subnets by hand." % item
        )
    if summary.get("mac_only_uplink"):
        add("risk", "endpoints", "medium", 
            "Extend discovery to the switches behind those trunks: %s MAC(s) with no ARP entry are only seen "
            "on switch-to-switch trunks or a vPC peer-link, so their edge switch is outside discovery scope."
            % summary["mac_only_uplink"]
        )
    if summary.get("ip_conflicts"):
        conflicts = [
            "%s (%s)" % (row["ip"], ", ".join([row["mac"]] + row.get("other_macs", [])))
            for row in (report.get("endpoint_table") or {}).get("endpoints") or []
            if "ip_conflict" in row.get("flags", [])
        ]
        add("risk", "endpoints", "high", 
            "Resolve duplicate IPs before migrating: the gateways map these IPs to more than one MAC: %s."
            % "; ".join(conflicts)
        )
    if summary.get("multiple_edge_ports"):
        rows = [
            row
            for row in list((report.get("endpoint_table") or {}).get("endpoints") or [])
            + list((report.get("endpoint_table") or {}).get("mac_only") or [])
            if "multiple_edge_ports" in row.get("flags", [])
        ]
        add("risk", "endpoints", "medium", 
            "Check where these MACs really are: each is learned on more than one device-facing port "
            "(loop, a move during discovery, or a port role read wrong): %s."
            % "; ".join(
                "%s on %s" % (row["mac"], ", ".join(["%s %s" % (row["hostname"], row["interface"])] + row["also_on"]))
                for row in rows
            )
        )
    if summary.get("not_in_mac_table"):
        add("risk", "endpoints", "low", 
            "Re-run discovery or check them by hand: %s active IP(s) are in ARP but not in any MAC table "
            "(aged out, or behind a switch that was not discovered)." % summary["not_in_mac_table"]
        )
    allocation = report.get("vni_allocation") or {}
    if allocation.get("vni") and allocation.get("source") == "starter":
        for vlan_id in allocation.get("used_by_records") or []:
            add("blocker", "vni", "high",
                "VNI %s from the starter record is already the VNI of VLAN %s in the VLAN DB. Pick another "
                "VNI in the starter record." % (allocation["vni"], vlan_id),
            )
        add("decision", "vni", "medium",
            "VNI %s %s. Confirm it in evpn.l2.vni of the VLAN record." % (allocation["vni"], allocation.get("reason")),
            topic="proposed", vni=_finding_vni(allocation.get("vni")),
        )
    elif allocation.get("vni"):
        add("decision", "vni", "medium", 
            "VNI %s proposed (%s). Confirm it in evpn.l2.vni of the SSOT record."
            % (allocation["vni"], allocation.get("reason")),
            topic="proposed", vni=_finding_vni(allocation.get("vni")),
        )
    elif report.get("vni") in (None, "", 0) and report.get("vlan_id") is not None:
        add("blocker", "vni", "high", 
            "No VNI: %s. Set evpn.l2.vni in the SSOT record."
            % (allocation.get("reason") or "assign one"),
            topic="missing",
        )
    add_all("blocker", "vni", "high", report.get("vni_range_problems") or [])
    return found


def build_action_items(report):
    """The finding texts, in order (the report's Action items list)."""
    return [item["text"] for item in build_findings(report)]
