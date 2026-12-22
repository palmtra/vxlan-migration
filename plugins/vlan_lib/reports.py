# -*- coding: utf-8 -*-
"""The VLAN discovery report.

build_vlan_discovery_reports() turns the per-switch discovery facts into one
report per VLAN. It calls, in order:

- report_endpoints: MAC/ARP inventory, endpoint table, gateway MAC change;
- report_l3: SVIs, FHRP, BGP and statics in the VLAN's VRF;
- placement (vlan_lib.placement): which switch participates, keeps or prunes;
- report_prune: link prunes by phase, teardown gate, idle ports;
- report_findings: fabric readiness, findings and action items;
- report_labels: name / VRF labels and the proposed VLAN DB record.

Every public builder of those modules is re-exported here, so callers and
filters keep importing from vlan_lib.reports.
"""

from ansible.errors import AnsibleFilterError

from vlan_lib.common import _str_equal, sanitize_report_slug
from vlan_lib.placement import (
    PRUNE_STATUS_BY_ROLE,
    attach_associated_routes,
    build_vlan_placement,
    condense_associated_routes,
    device_tier,
)
from vlan_lib.vni import allocate_vni, used_vnis, vni_range_problems
from vlan_lib.prune import _trunk_remove_cli, build_device_prune_plan, build_prune_execution
from vlan_lib.report_l3 import (  # noqa: F401 (re-exported: vlan_lib.reports stays the public entry point)
    build_l3_discovery,
)
from vlan_lib.report_endpoints import (  # noqa: F401 (re-exported: vlan_lib.reports stays the public entry point)
    _build_endpoint_inventory,
    build_endpoint_table,
    build_gateway_mac_change,
    summarize_endpoint_collection,
    summarize_spanning_tree,
)
from vlan_lib.report_prune import (  # noqa: F401 (re-exported: vlan_lib.reports stays the public entry point)
    PRUNE_PHASES,
    PRUNE_PHASE_LABELS,
    _prune_idle_ports,
    _vlan_in,
    active_svi,
    build_link_prune_plans,
    gate_teardown_plans,
    gateway_reachable_from_fabric,
)
from vlan_lib.report_findings import (  # noqa: F401 (re-exported: vlan_lib.reports stays the public entry point)
    EOS_SVI_MTU_MAX,
    _split_gateway_for_fabric,
    _vni_findings,
    build_action_items,
    build_findings,
    fabric_readiness,
    resolve_l3_vni,
)
from vlan_lib.report_labels import (  # noqa: F401 (re-exported: vlan_lib.reports stays the public entry point)
    _named_vrf,
    _ssot_from_discovery,
    merge_discovered_labels,
    resolve_discovered_labels,
)


def build_vlan_discovery_reports(
    vlans, play_hosts, hostvars, all_hosts=None, vni_allocation=None, placement_options=None
):
    """Build one aggregated discovery report dict per VLAN in *vlans*.

    *all_hosts* (``ansible_play_hosts_all``) lets the report name switches
    that dropped out of the play (unreachable or failed). Hosts that were
    skipped on purpose set ``_discovery_skipped`` and are not listed.

    *vni_allocation* (``{ranges, records, default_pool, starter_vnis}``)
    proposes a VNI for a VLAN without one: the next free VNI in its DC and
    pool. A VNI the record holds is never replaced. ``starter_vnis``
    (``{vlan id: {vni, path}}``, see ``load_starter_vnis``) keeps the VNI of
    the starter record an earlier run wrote for a VLAN that is not in the
    VLAN DB. ``records`` is the VLAN DB: a VLAN missing from it is a blocker.

    *placement_options* (``{keep_idle_endpoint_ports, gateway_validated}``):
    ``keep_idle_endpoint_ports`` true keeps a switch whose endpoint-facing
    ports carry no MACs on the VLAN; the default prunes it with a warning
    naming those ports. ``gateway_validated`` (bool, or the VLAN IDs whose
    new gateway is validated, see ``gateway_validated_vlans``) releases the
    source gateways' prune.
    """
    vni_allocation = vni_allocation if isinstance(vni_allocation, dict) else {}
    placement_options = placement_options if isinstance(placement_options, dict) else {}
    keep_idle = str(placement_options.get("keep_idle_endpoint_ports") or "").lower() in ("true", "yes", "1")
    vni_ranges = vni_allocation.get("ranges") or {}
    range_problems = vni_range_problems(vni_ranges)
    taken_vnis = used_vnis(list(vni_allocation.get("records") or []) + list(vlans))
    db_ids = {
        str(item.get("id"))
        for item in vni_allocation.get("records") or []
        if isinstance(item, dict) and item.get("id") is not None
    }
    starter_vnis = vni_allocation.get("starter_vnis") if isinstance(vni_allocation.get("starter_vnis"), dict) else {}
    starter_vnis = {str(key): value for key, value in starter_vnis.items() if isinstance(value, dict)}
    if not isinstance(vlans, list):
        raise AnsibleFilterError(
            "build_vlan_discovery_reports expects a list, got %s" % type(vlans)
        )
    if not isinstance(play_hosts, list):
        raise AnsibleFilterError(
            "build_vlan_discovery_reports expects play_hosts list, got %s"
            % type(play_hosts)
        )

    not_discovered = []
    for host in all_hosts or []:
        if host in play_hosts or host == "localhost":
            continue
        host_data = hostvars.get(host, {}) or {}
        if host_data.get("_discovery_skipped"):
            continue
        if host_data.get("_vlan_discovery"):
            continue
        not_discovered.append(host)

    reports = []
    for vlan in vlans:
        vlan_id = vlan.get("id")
        devices = []
        for host in play_hosts:
            host_data = hostvars.get(host, {})
            discovery = host_data.get("_vlan_discovery", {})
            per_vlan = {}
            for entry in discovery.get("per_vlan", []) or []:
                if _str_equal(entry.get("vlan_id"), vlan_id):
                    per_vlan = entry
                    break
            devices.append(
                {
                    "hostname": discovery.get("hostname", host),
                    "data_center": discovery.get(
                        "data_center", host_data.get("data_center", "unknown")
                    ),
                    "os_family": discovery.get("os_family", "")
                    or per_vlan.get("os_family", ""),
                    "timestamp": discovery.get("timestamp", ""),
                    "vlan_present": per_vlan.get("vlan_present", False),
                    "vlan_name_on_box": per_vlan.get("vlan_name_on_box", ""),
                    "has_port_membership": per_vlan.get("has_port_membership", False),
                    "svi_present": per_vlan.get("svi_present", False),
                    "trunks_present": per_vlan.get("trunks_present", False),
                    "access_ports": per_vlan.get("access_ports", []),
                    "trunk_ports": per_vlan.get("trunk_ports", []),
                    "exempt_trunk_ports": per_vlan.get("exempt_trunk_ports", []),
                    "compute_ports": per_vlan.get("compute_ports", []),
                    "switch_uplink_ports": per_vlan.get("switch_uplink_ports", []),
                    "peer_link_ports": per_vlan.get("peer_link_ports", []),
                    "unknown_ports": per_vlan.get("unknown_ports", []),
                    "service_ports": per_vlan.get("service_ports", []),
                    "downstream_switch_ports": per_vlan.get("downstream_switch_ports", []),
                    "mlag_peer_ports": per_vlan.get("mlag_peer_ports", []),
                    "vxlan_mapped": per_vlan.get("vxlan_mapped", False),
                    "stp": per_vlan.get("stp", {}),
                    "bgp_prefix_detail": per_vlan.get("bgp_prefix_detail", []),
                    "border_bgp": [
                        item
                        for item in discovery.get("border_bgp") or []
                        if isinstance(item, dict) and _str_equal(item.get("vlan_id"), vlan_id)
                    ],
                    # Each key once: these two used to repeat further down, and the
                    # later values (no loopback0 fallback) were the ones in effect.
                    "router_id": discovery.get("router_id", ""),
                    "bgp_as": discovery.get("bgp_as", ""),
                    "errors": list(discovery.get("errors") or [])
                    + list(per_vlan.get("errors") or []),
                    "migration_tier": discovery.get("migration_tier", ""),
                    "neighbor_count": len(discovery.get("neighbors") or []),
                    "prefix_lists": discovery.get("prefix_lists", {}),
                    "route_maps": discovery.get("route_maps", {}),
                    "vxlan_mappings": discovery.get("vxlan_mappings", []),
                    "vxlan_interface": discovery.get("vxlan_interface", {}),
                    "expected_vtep_source": discovery.get("expected_vtep_source", ""),
                    "acl_configs": per_vlan.get("acl_configs", {}),
                    "port_attachments": per_vlan.get("port_attachments", []),
                    "trunk_allowed": per_vlan.get("trunk_allowed", []),
                    "all_ports": per_vlan.get("all_ports", []),
                    "ports_raw": per_vlan.get("ports_raw", ""),
                    "mac_learned": per_vlan.get("mac_learned", False),
                    "arp_learned": per_vlan.get("arp_learned", False),
                    "mac_entries": per_vlan.get("mac_entries", []),
                    "endpoint_mac_entries": per_vlan.get("endpoint_mac_entries", []),
                    "peer_link_mac_entries": per_vlan.get("peer_link_mac_entries", []),
                    "overlay_mac_entries": per_vlan.get("overlay_mac_entries", []),
                    "arp_entries": per_vlan.get("arp_entries", []),
                    "nd_entries": per_vlan.get("nd_entries", []),
                    "endpoint_collection": per_vlan.get("endpoint_collection", {}),
                    "parse_checks": per_vlan.get("parse_checks", {}),
                    "uplinks": per_vlan.get("uplinks", []),
                    "svi_vrf": per_vlan.get("svi_vrf", ""),
                    "svi_details": per_vlan.get("svi_details", {}),
                    "vlan_id_raw": per_vlan.get("vlan_id_raw", ""),
                    "svi_raw": per_vlan.get("svi_raw", ""),
                    "target_vrf": per_vlan.get("svi_vrf")
                    or per_vlan.get("target_vrf", vlan.get("vrf", "default")),
                    "mac_table_raw": per_vlan.get("mac_table_raw", ""),
                    "arp_raw": per_vlan.get("arp_raw", ""),
                    "trunk_cleanup_recommendations": per_vlan.get(
                        "trunk_cleanup_recommendations", []
                    ),
                    "static_routes": discovery.get("static_routes", []),
                    "bgp_neighbors": discovery.get("bgp_neighbors", []),
                    "bgp_vlan_blocks": discovery.get("bgp_vlan_blocks", []),
                    "bgp_vrfs": discovery.get("bgp_vrfs", []),
                    "loopback0": discovery.get("loopback0", ""),
                    "loopback1": discovery.get("loopback1", ""),
                    "virtual_router_mac": discovery.get("virtual_router_mac", ""),
                    "ip_route_raw": discovery.get("ip_route_raw", ""),
                    "bgp_raw": discovery.get("bgp_raw", ""),
                    "prune_plan": discovery.get("prune_plan", {}),
                    "vxlan_raw": discovery.get("vxlan_raw", ""),
                }
            )

        trunk_cleanup_candidates = []
        for device in devices:
            for entry in device.get("trunk_cleanup_recommendations", []) or []:
                trunk_cleanup_candidates.append(
                    {
                        "hostname": device["hostname"],
                        "interface": entry.get("interface"),
                        "port_role": entry.get("port_role", "trunk"),
                        "cli": entry.get("cli", ""),
                        "recommendation": entry.get("recommendation"),
                    }
                )

        switches_found = [
            device["hostname"]
            for device in devices
            if device.get("has_port_membership")
        ]
        switches_vlan_defined = [
            device["hostname"]
            for device in devices
            if device.get("vlan_present")
        ]
        switches_with_access_ports = [
            device["hostname"]
            for device in devices
            if device.get("access_ports")
        ]
        switches_with_compute_ports = [
            device["hostname"]
            for device in devices
            if device.get("compute_ports")
        ]
        switches_with_trunk_ports = [
            device["hostname"]
            for device in devices
            if device.get("switch_uplink_ports") or device.get("trunk_ports")
        ]
        switches_with_mac_learning = [
            device["hostname"]
            for device in devices
            if device.get("endpoint_mac_entries") or device.get("mac_learned")
        ]
        switches_with_compute_macs = [
            device["hostname"]
            for device in devices
            if device.get("endpoint_mac_entries")
        ]
        switches_with_svi = [
            device["hostname"]
            for device in devices
            if device.get("svi_present")
        ]
        switches_with_arp = [
            device["hostname"]
            for device in devices
            if device.get("arp_learned")
        ]

        # Classify before prune. Participating leaves and named gateway leaves
        # are withheld. Source gateways with no local endpoints stay
        # prune-eligible and are ordered first.
        placement = build_vlan_placement(vlan, devices, keep_idle)
        by_placement = placement["by_hostname"]

        # VLAN-scoped prune plans (routing objects stay in l3_review, never actions).
        prune_plans = []
        for device in devices:
            device_plan = device.get("prune_plan") or {}
            if not device_plan:
                device_plan = build_device_prune_plan(
                    device.get("hostname", ""),
                    [
                        {
                            "vlan_id": vlan_id,
                            "os_family": device.get("os_family"),
                            "vlan_present": device.get("vlan_present"),
                            "svi_present": device.get("svi_present"),
                            "svi_vrf": device.get("svi_vrf"),
                            "svi_details": device.get("svi_details"),
                            "trunk_ports": device.get("trunk_ports"),
                            "access_ports": device.get("access_ports"),
                            "compute_ports": device.get("compute_ports"),
                            "unknown_ports": device.get("unknown_ports"),
                            "switch_uplink_ports": device.get("switch_uplink_ports"),
                        }
                    ],
                    retain=None,
                    static_routes=device.get("static_routes"),
                    bgp_neighbors=device.get("bgp_neighbors"),
                    vlan_ids=[vlan_id],
                )
            else:
                vlan_actions = []
                for action in device_plan.get("actions") or []:
                    op = action.get("op")
                    if op in ("no_vlan", "no_interface_vlan") and str(
                        action.get("vlan_id")
                    ) == str(vlan_id):
                        vlan_actions.append(action)
                    elif op == "trunk_remove_vlans" and int(vlan_id) in (
                        action.get("vlans") or []
                    ):
                        # Rebuild the CLI for this VLAN alone: the device plan
                        # covers every VLAN of the run, and its line may name
                        # another VLAN on the same trunk.
                        vlan_actions.append(
                            dict(
                                action,
                                vlans=[int(vlan_id)],
                                cli=_trunk_remove_cli(
                                    action.get("interface"),
                                    [int(vlan_id)],
                                    str(device.get("os_family") or device_plan.get("os_family") or "eos").lower(),
                                ),
                            )
                        )
                l3_review = list(device_plan.get("l3_review") or [])
                blocked = list(device_plan.get("blocked_by_retain") or [])
                endpoint_ports = list(device.get("compute_ports") or []) + list(
                    device.get("unknown_ports") or []
                )
                if not endpoint_ports:
                    endpoint_ports = list(device.get("access_ports") or [])
                status = device_plan.get("status") or "candidate"
                if endpoint_ports:
                    status = "blocked_by_compute_endpoints"
                elif not vlan_actions:
                    status = "none"
                os_family = device.get("os_family") or device_plan.get("os_family", "")
                device_plan = {
                    "hostname": device.get("hostname"),
                    "os_family": os_family,
                    "vlan_ids": [int(vlan_id)],
                    "svi_vrfs": [device.get("svi_vrf")] if device.get("svi_vrf") else [],
                    "endpoint_ports": endpoint_ports,
                    "svi_inventory": device_plan.get("svi_inventory") or [],
                    "actions": vlan_actions,
                    "l3_review": l3_review,
                    "blocked_by_retain": blocked,
                    "retain": device_plan.get("retain", {}),
                    "destructive": False,
                    "human_required": True,
                    "apply_automated": False,
                    "status": status,
                    "order": device_plan.get("order")
                    or [
                        "Rehome or shut compute endpoints (servers / IBM Z / Nutanix / UCS / HCI)",
                        "Remove VLAN from switch-to-switch trunks (EOS session + commit timer)",
                        "no interface Vlan<id> (gateway)",
                        "no vlan <id>",
                    ],
                    "execution": build_prune_execution(
                        os_family, [vlan_id], vlan_actions
                    ),
                }
            decision = by_placement.get(device.get("hostname")) or {}
            role = decision.get("role") or "absent"
            device["placement_role"] = role
            if role != "prune_eligible":
                device_plan = dict(device_plan)
                device_plan["actions"] = []
                device_plan["status"] = PRUNE_STATUS_BY_ROLE.get(
                    role, "not_prune_eligible"
                )
                device_plan["placement_role"] = role
                device_plan["execution"] = build_prune_execution(
                    device_plan.get("os_family") or device.get("os_family"),
                    [vlan_id],
                    [],
                )
            else:
                device_plan["placement_role"] = "prune_eligible"
                device_plan["source_gateway"] = bool(decision.get("source_gateway"))
                if decision.get("idle_port_names"):
                    device_plan = _prune_idle_ports(device_plan, device, decision, vlan_id)
            if (
                device_plan.get("actions")
                or device_plan.get("l3_review")
                or device_plan.get("blocked_by_retain")
                or device_plan.get("endpoint_ports")
                or device_plan.get("svi_inventory")
            ):
                prune_plans.append(device_plan)

        prune_rank = {
            hostname: index
            for index, hostname in enumerate(placement["prune_order"])
        }
        prune_plans.sort(
            key=lambda plan: prune_rank.get(plan.get("hostname"), len(prune_rank))
        )
        # Link prunes cut the EVPN-legacy bridge at cutover, before the MLS goes.
        link_prune_plans = build_link_prune_plans(
            vlan_id,
            devices,
            placement["l2"]["link_prunes"],
            {host: item.get("role") for host, item in by_placement.items()},
            gateway_reachable_from_fabric(placement["gateway"], placement["l2"]["interconnects"]),
        )
        gate_teardown_plans(
            prune_plans, devices, _vlan_in(placement_options.get("gateway_validated", False), vlan_id)
        )
        prune_plans = sorted(
            link_prune_plans + prune_plans, key=lambda plan: plan.get("phase") or 9
        )
        for plan in prune_plans:
            plan["phase_label"] = PRUNE_PHASE_LABELS.get(plan.get("phase"), "")

        ssot = _ssot_from_discovery(vlan, devices)
        ssot["inferred_service_type"] = placement["migration_type"]
        ssot["target_switches"] = [
            leaf["hostname"]
            for leaf in placement["deployment_model"]["placement"]["participating_leafs"]
        ]
        routing = placement["deployment_model"]["routing"]
        record_routing = vlan.get("routing") if isinstance(vlan.get("routing"), dict) else {}
        if not (vlan.get("gateway") or record_routing.get("gateway_ip")):
            routing["gateway_ip"] = ssot.get("gateway") or ""
        if not (vlan.get("prefixes") or record_routing.get("prefixes")):
            routing["prefixes"] = list(ssot.get("prefixes") or [])
        if ssot.get("gateway_vrf"):
            routing["vrf"] = ssot["gateway_vrf"]
        elif (
            not _named_vrf(vlan.get("vrf"))
            and not _named_vrf(record_routing.get("vrf"))
            and _named_vrf(ssot.get("discovered_vrf"))
        ):
            routing["vrf"] = _named_vrf(ssot["discovered_vrf"])
        site_vlan = placement["deployment_model"]["site"]["vlan"]
        if ssot.get("discovered_vlan_name"):
            site_vlan["name"] = ssot["discovered_vlan_name"]
        elif not site_vlan.get("name"):
            site_vlan["name"] = ssot.get("name") or vlan.get("name") or ""
        if ssot.get("svi_description"):
            site_vlan["description"] = ssot["svi_description"]
        # Full per-switch routing detail goes to the reports; the model keeps
        # the condensed summary (discovery_model_routing_detail adds it back).
        routing_detail = attach_associated_routes(placement["deployment_model"], vlan_id, devices)
        routing.pop("associated", None)
        routing.update(condense_associated_routes(routing_detail, devices))
        gateway_notes = _split_gateway_for_fabric(placement["deployment_model"], placement["gateway"])
        (
            endpoints,
            access_inventory,
            trunk_inventory,
            compute_inventory,
            uplink_inventory,
            unknown_inventory,
        ) = _build_endpoint_inventory(devices)
        l3_discovery = build_l3_discovery(vlan_id, devices)
        gateway = placement["gateway"]
        endpoint_table = build_endpoint_table(devices, gateway)
        # A VNI the record holds is never replaced. A VLAN that is not in the
        # VLAN DB keeps the VNI of the starter record an earlier discovery
        # wrote under reports/ (the engineer may have set it there); only a
        # VLAN with neither gets a proposal.
        # None when the caller did not pass the VLAN DB (no way to tell).
        in_vlan_db = (str(vlan_id) in db_ids) if "records" in vni_allocation else None
        starter = starter_vnis.get(str(vlan_id)) or {}
        vni_source = "record" if vlan.get("vni") not in (None, "", 0) else ""
        proposed = {}
        if not vni_source and starter.get("vni"):
            vlan = dict(vlan, vni=int(starter["vni"]))
            vni_source = "starter"
            proposed = {
                "vni": int(starter["vni"]),
                "source": "starter",
                "path": starter.get("path") or "",
                "reason": "kept from the starter record %s" % (starter.get("path") or "under reports/"),
                "used_by_records": sorted(
                    int(item.get("id"))
                    for item in vni_allocation.get("records") or []
                    if isinstance(item, dict)
                    and str(item.get("id")) != str(vlan_id)
                    and str(item.get("vni") or "") == str(starter["vni"])
                ),
            }
        already_mapped, vni_conflicts = _vni_findings(vlan, devices)
        taken_vnis |= used_vnis(None, devices)
        if vlan.get("vni") in (None, "", 0) and vni_allocation:
            proposed = allocate_vni(
                vlan.get("data_center") or "",
                vlan.get("customer_type") or vni_allocation.get("default_pool") or "external",
                vni_ranges,
                taken_vnis,
            )
            if proposed.get("vni"):
                taken_vnis.add(proposed["vni"])
                proposed["source"] = "proposed"
                vni_source = "proposed"
        for device in devices:
            device["migration_tier"] = device_tier(device)

        report = {
            "vlan_id": vlan_id,
            "vlan_name": ssot.get("name") or vlan.get("name", ""),
            "vlan_slug": sanitize_report_slug(
                ssot.get("name") or vlan.get("name")
            ),
            "vlan_name_on_box": ssot.get("vlan_name_on_box", ""),
            "discovered_vlan_name": ssot.get("discovered_vlan_name", ""),
            "name_candidates": ssot.get("name_candidates", []),
            "needs_vlan_name": ssot.get("needs_vlan_name", False),
            "svi_description": ssot.get("svi_description", ""),
            "description_candidates": ssot.get("description_candidates", []),
            "needs_svi_description": ssot.get("needs_svi_description", False),
            "gateway_vrf": ssot.get("gateway_vrf", ""),
            "vrf_candidates": ssot.get("vrf_candidates", []),
            "needs_vrf": ssot.get("needs_vrf", False),
            "service_type": placement["migration_type"],
            "inferred_service_type": ssot.get("inferred_service_type", ""),
            "target_switches": vlan.get("target_switches")
            or ssot.get("target_switches", []),
            "snippet_target_switches": ssot.get("target_switches", []),
            "snippet_discovery_switches": ssot.get("discovery_switches", []),
            "switches_found": switches_found,
            "switches_vlan_defined": switches_vlan_defined,
            "switches_with_access_ports": switches_with_access_ports,
            "switches_with_compute_ports": switches_with_compute_ports,
            "switches_with_trunk_ports": switches_with_trunk_ports,
            "switches_with_mac_learning": switches_with_mac_learning,
            "switches_with_compute_macs": switches_with_compute_macs,
            "switches_with_svi": switches_with_svi,
            "switches_with_arp": switches_with_arp,
            "trunk_cleanup_candidates": trunk_cleanup_candidates,
            "prune_plans": prune_plans,
            "vni": vlan.get("vni"),
            "vrf": vlan.get("vrf") or ssot.get("discovered_vrf", "default"),
            "discovered_vrf": ssot.get("discovered_vrf", ""),
            "gateway": ssot.get("gateway", ""),
            "prefixes": ssot.get("prefixes", []),
            "svi_inventory": ssot.get("svi_inventory", []),
            "endpoint_inventory": endpoints,
            "access_inventory": access_inventory,
            "trunk_inventory": trunk_inventory,
            "compute_inventory": compute_inventory,
            "uplink_inventory": uplink_inventory,
            "unknown_inventory": unknown_inventory,
            "l3_discovery": l3_discovery,
            "routing_detail": routing_detail,
            "data_center": vlan.get("data_center", ""),
            "devices": devices,
            "migration_type": placement["migration_type"],
            "migration_reason": placement["migration_reason"],
            "deployment_model": placement["deployment_model"],
            "placement_analysis": placement["analysis"],
            "gateway_assessment": gateway,
            "l2_attachment": placement["l2"],
            "link_prune_plans": link_prune_plans,
            "endpoint_table": endpoint_table,
            "endpoint_collection": summarize_endpoint_collection(devices),
            "spanning_tree": summarize_spanning_tree(devices),
            "vxlan_already_mapped": already_mapped,
            "vni_conflicts": vni_conflicts,
            "vni_allocation": proposed,
            "gateway_notes": gateway_notes,
            "vni_range_problems": range_problems,
            "not_discovered": list(not_discovered),
            "switches_scanned": [device["hostname"] for device in devices],
        }
        l2_evpn = report["deployment_model"].setdefault("evpn", {}).setdefault("l2", {})
        if proposed.get("vni"):
            l2_evpn["vni"] = proposed["vni"]
            if proposed.get("source") == "proposed":
                l2_evpn["vni_proposed"] = "%s pool %s" % (proposed.get("pool"), proposed.get("range"))
        if vni_source:
            l2_evpn["vni_source"] = vni_source
        report["vni_source"] = vni_source
        report["in_vlan_db"] = in_vlan_db
        report["fabric_readiness"] = fabric_readiness(report)
        report["gateway_mac"] = build_gateway_mac_change(report)
        # The texts are the Action items list; the full findings (kind,
        # category, severity) let the Markdown report group them by kind.
        report["action_item_findings"] = build_findings(report)
        report["action_items"] = [item["text"] for item in report["action_item_findings"]]
        report["deployment_model"]["site"]["data_center"] = (
            report["deployment_model"]["site"].get("data_center")
            or vlan.get("data_center")
            or ""
        )
        report["discovery_export"] = _discovery_export(report)
        report["prune_export"] = _prune_export(report)
        reports.append(report)
    return reports


_DISCOVERY_OMIT = frozenset(
    {
        "prune_plans",
        "trunk_cleanup_candidates",
        "discovery_export",
        "prune_export",
        "deployment_model",
        "placement_analysis",
        # The JSON keeps action_items; the kinds are for the Markdown layout.
        "action_item_findings",
    }
)
_DEVICE_DISCOVERY_OMIT = frozenset(
    {"prune_plan", "trunk_cleanup_recommendations"}
)


def _discovery_export(report):
    """Public discovery payload: no prune CLI or session text."""
    export = {key: value for key, value in report.items() if key not in _DISCOVERY_OMIT}
    devices = []
    for device in export.get("devices") or []:
        devices.append(
            {
                key: value
                for key, value in device.items()
                if key not in _DEVICE_DISCOVERY_OMIT
            }
        )
    export["devices"] = devices
    return export


def _prune_export(report):
    """Public prune payload: execution-shaped CLI plus L3 review."""
    return {
        "vlan_id": report.get("vlan_id"),
        "vlan_name": report.get("vlan_name"),
        "vlan_slug": report.get("vlan_slug"),
        "data_center": report.get("data_center"),
        "gateway": report.get("gateway"),
        "prefixes": report.get("prefixes"),
        "compute_inventory": report.get("compute_inventory"),
        "unknown_inventory": report.get("unknown_inventory"),
        "uplink_inventory": report.get("uplink_inventory"),
        "svi_inventory": report.get("svi_inventory"),
        "l3_discovery": report.get("l3_discovery"),
        "trunk_cleanup_candidates": report.get("trunk_cleanup_candidates"),
        "prune_plans": report.get("prune_plans"),
        "link_prune_plans": report.get("link_prune_plans"),
        "l2_attachment": report.get("l2_attachment"),
        "placement": (report.get("deployment_model") or {}).get("placement") or {},
        "withheld": [
            {
                "hostname": item.get("hostname"),
                "role": item.get("role"),
                "reason": item.get("role"),
            }
            for item in ((report.get("placement_analysis") or {}).get("switches") or [])
            if item.get("role") != "prune_eligible"
        ],
        "apply_automated": False,
        "human_required": True,
    }


def union_vlan_discovery_hosts(vlans):
    """Return a de-duplicated list of discovery switches across VLAN records."""
    if not isinstance(vlans, list):
        raise AnsibleFilterError(
            "union_vlan_discovery_hosts expects a list, got %s" % type(vlans)
        )

    hosts = []
    seen = set()
    for vlan in vlans:
        if not isinstance(vlan, dict):
            continue
        candidates = vlan.get("discovery_switches") or vlan.get("target_switches") or []
        for host in candidates:
            host_key = str(host)
            if host_key in seen:
                continue
            seen.add(host_key)
            hosts.append(host)
    return hosts
