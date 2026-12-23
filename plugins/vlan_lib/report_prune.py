# -*- coding: utf-8 -*-
"""Prune planning in the discovery report: link prunes per phase, the
teardown gate while an SVI is still the gateway, and idle ports.

Part of the discovery report (vlan_lib.reports builds the report from these).
"""

from vlan_lib.parsers import _normalize_interface_name
from vlan_lib.prune import _prune_action, _trunk_remove_cli, build_prune_execution


def gateway_reachable_from_fabric(gateway, interconnects):
    """Empty when endpoints keep their gateway after leaving the MLS, else why not.

    The gateway is reachable when an active SVI is on a fabric switch, a
    firewall/router faces a fabric switch, or a fabric-legacy interconnect
    still carries the VLAN to the MLS.
    """
    gateway = gateway or {}
    if interconnects:
        return ""
    if any(item.get("tier") == "fabric" for item in gateway.get("svis") or []):
        return ""
    if any(item.get("tier") == "fabric" for item in gateway.get("external_exits") or []):
        return ""
    where = "the legacy MLS" if gateway.get("svis") else "a firewall/router on the legacy side"
    return (
        "the gateway is still only on %s and no fabric-legacy interconnect carries the VLAN; "
        "the endpoints would lose their gateway" % where
    )


PRUNE_PHASES = {"mls_link": 1, "non_vtep_link": 2, "teardown": 3}
PRUNE_PHASE_LABELS = {
    1: "MLS links to non-VTEP switches (cuts the EVPN-legacy loop)",
    2: "non-VTEP side of those links (secondary cleanup)",
    3: "teardown after the gateway moved (trunks, SVI, VLAN)",
}


def active_svi(device):
    """True when the switch still answers as the gateway for the VLAN."""
    details = (device or {}).get("svi_details") or {}
    return bool(
        (device or {}).get("svi_present")
        and details.get("ip_addresses")
        and not details.get("shutdown")
    )


def gate_teardown_plans(prune_plans, devices, gateway_validated=False):
    """Block a full prune on a source gateway until the new gateway is validated.

    Removing the SVI before the gateway moves to the fabric drops the
    gateway for every endpoint. A plan whose SVI is still up waits for the
    gateway move (``blocked_until_gateway_moved``). Once the SVI is shut, a
    source gateway still waits until the new gateway is validated
    (``blocked_until_gateway_validated``): *gateway_validated* is true after a
    migrate_vlan.yml run verified the change with no endpoint problems, or
    when the engineer says so (``-e new_gateway_validated=true``). The CLI
    stays under ``blocked_actions`` meanwhile.
    """
    by_host = {d.get("hostname"): d for d in devices or []}
    for plan in prune_plans:
        plan.setdefault("phase", PRUNE_PHASES["teardown"])
        if plan.get("placement_role") != "prune_eligible" or not plan.get("actions"):
            continue
        device = by_host.get(plan.get("hostname"))
        if active_svi(device):
            status = "blocked_until_gateway_moved"
            reason = (
                "Vlan SVI on %s is still the active gateway; move the gateway to the fabric first"
                % plan.get("hostname")
            )
        elif (plan.get("source_gateway") or (device or {}).get("svi_present")) and not gateway_validated:
            status = "blocked_until_gateway_validated"
            reason = (
                "%s is a source gateway: its prune waits until the new gateway is validated (a "
                "migrate_vlan.yml run with verification passed and no endpoint problems, or "
                "-e new_gateway_validated=true after the MOP's validation step)" % plan.get("hostname")
            )
        else:
            continue
        plan["blocked_actions"] = list(plan.get("actions") or [])
        plan["actions"] = []
        plan["status"] = status
        plan["blocked_reason"] = reason
    return prune_plans


def _vlan_in(value, vlan_id):
    """``gateway_validated``: true/false for every VLAN, or a list of VLAN IDs."""
    if isinstance(value, (list, tuple, set)):
        return str(vlan_id) in {str(item) for item in value}
    return str(value).strip().lower() in ("true", "yes", "1")


def build_link_prune_plans(vlan_id, devices, link_prunes, roles_by_host, extra_block=""):
    """One plan per switch for the MLS links a non-VTEP switch must drop.

    Phase 1 is the MLS side: pruning the MLS trunk isolates the legacy L2
    and removes the loop while the interconnect keeps the MLS gateway in
    reach. Phase 2 is the non-VTEP side, a secondary cleanup. A plan has
    actions only when ready (the VLAN is VNI-mapped on the VTEPs the non-VTEP
    switch uplinks to, and the gateway is reachable from the fabric);
    otherwise the CLI is kept under ``blocked_actions``.
    """
    os_by_host = {d.get("hostname"): d.get("os_family") or "eos" for d in devices or []}
    plans = {}
    for item in link_prunes or []:
        host = item.get("hostname")
        if not host or not item.get("interface"):
            continue
        os_family = os_by_host.get(host, "eos")
        action = {
            "op": "trunk_remove_vlans",
            "scope": "link",
            "interface": item["interface"],
            "vlans": [int(vlan_id)],
            "peer": item.get("peer") or "",
            "peer_interface": item.get("peer_interface") or "",
            "reason": item.get("reason") or "",
            "cli": _trunk_remove_cli(item["interface"], [int(vlan_id)], os_family),
            "human_required": True,
        }
        plan = plans.setdefault(
            host,
            {
                "hostname": host,
                "os_family": os_family,
                "vlan_ids": [int(vlan_id)],
                "placement_role": "link_prune",
                "phase": PRUNE_PHASES["mls_link"] if item.get("side") == "mls" else PRUNE_PHASES["non_vtep_link"],
                "status": "ready",
                "actions": [],
                "blocked_actions": [],
                "blocked_reason": "",
                "destructive": False,
                "human_required": True,
                "apply_automated": False,
                "order": [
                    "Confirm the VLAN is VNI-mapped and forwarding on the VTEP uplinks",
                    "Remove the VLAN from the MLS-facing trunk on both ends",
                    "Check the endpoints from the baseline CSV",
                ],
            },
        )
        if item.get("ready") and not extra_block:
            plan["actions"].append(action)
        else:
            plan["blocked_actions"].append(action)
            plan["status"] = (
                "blocked_until_vni_live" if not item.get("ready") else "blocked_until_gateway_in_fabric"
            )
            plan["blocked_reason"] = "; ".join(
                reason for reason in (item.get("blocked_reason") or "", extra_block) if reason
            )
    result = []
    for plan in plans.values():
        if plan["blocked_actions"]:
            # All or nothing per switch: never prune half of a dual attachment.
            plan["blocked_actions"] = plan["blocked_actions"] + plan["actions"]
            plan["actions"] = []
        plan["execution"] = build_prune_execution(
            plan["os_family"], plan["vlan_ids"], plan["actions"] or plan["blocked_actions"]
        )
        result.append(plan)
    return result


def _prune_idle_ports(plan, device, decision, vlan_id):
    """Prune a switch whose endpoint-facing ports carry no MACs on the VLAN.

    Idle trunk ports lose the VLAN with the uplinks; every idle port is named
    in ``warnings``. Endpoint ports without MACs no longer block the plan.
    """
    plan = dict(plan)
    actions = list(plan.get("actions") or [])
    done = {
        _normalize_interface_name(action.get("interface") or "")
        for action in actions
        if action.get("op") == "trunk_remove_vlans"
    }
    trunks = {_normalize_interface_name(iface): iface for iface in device.get("trunk_ports") or []}
    os_family = plan.get("os_family") or device.get("os_family") or "eos"
    extra = []
    for iface in decision.get("idle_port_names") or []:
        trunk = trunks.get(_normalize_interface_name(iface))
        if trunk and _normalize_interface_name(trunk) not in done:
            done.add(_normalize_interface_name(trunk))
            extra.append(
                _prune_action(
                    "trunk_remove_vlans",
                    interface=trunk,
                    vlans=[int(vlan_id)],
                    cli=_trunk_remove_cli(trunk, [int(vlan_id)], os_family),
                    source="discovery",
                    confidence="medium",
                    note="idle port: no MACs on the VLAN",
                )
            )
    if extra:
        first_vlan_op = next(
            (index for index, action in enumerate(actions) if action.get("op") in ("no_interface_vlan", "no_vlan")),
            len(actions),
        )
        actions = actions[:first_vlan_op] + extra + actions[first_vlan_op:]
        plan["actions"] = actions
        plan["execution"] = build_prune_execution(os_family, [int(vlan_id)], actions)
    if actions and plan.get("status") == "blocked_by_compute_endpoints":
        plan["status"] = "candidate"
    plan["warnings"] = [
        "No MACs on VLAN %s, pruned anyway: %s." % (vlan_id, ", ".join(decision.get("idle_ports") or []))
    ]
    return plan
