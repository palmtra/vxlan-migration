# -*- coding: utf-8 -*-
"""A VLAN's L2 VNI and route target from NetBox IPAM route targets (with requests).

``route_target_decision`` reads NetBox through a ``vlan_lib.netbox_api``
client and decides with ``vlan_lib.netbox_rt``; it writes one route target
only when *reserve* is true. Used by plugins/action/netbox_vni_allocate.py
and plugins/action/netbox_vlan_source.py.
"""

from vlan_lib.netbox import ROUTE_TARGET_DESCRIPTION, DESCRIPTION_MAX, netbox_vlan_pick
from vlan_lib.netbox_api import NetboxError
from vlan_lib.netbox_rt import (
    FNTS_TENANTS,
    allocate_route_target,
    dc_spans,
    existing_route_target,
    name_prefixes,
    pool_for_tenant,
    taken_by_other_vlan,
    tenant_name,
)


def _record_tenant(record):
    ownership = record.get("ownership") if isinstance(record.get("ownership"), dict) else {}
    return tenant_name(record.get("tenant") or ownership.get("tenant") or "")


def route_target_decision(netbox, args, reserve=False):
    """What ``netbox_vni_allocate`` returns (its docstring), as a dict; writes only when *reserve*."""
    vlan_id = int(args["vlan_id"])
    dc = str(args.get("data_center") or "").strip()
    ranges = args.get("ranges") or {}
    record = args.get("record") if isinstance(args.get("record"), dict) else {}
    notes, problems = [], []
    out = {
        "changed": False, "vlan_id": vlan_id, "data_center": dc, "vni": None, "route_target": "",
        "source": "", "pool": "", "pool_source": "", "range": "", "tenant": "", "existing": {},
        "reserved": False, "would_reserve": {}, "problems": problems, "notes": notes,
    }
    if not dc_spans(dc, ranges):
        problems.append("No VNI range for data center %r in vni_ranges." % dc)
        return out

    # The VLAN's tenant: NetBox first (the VLAN group of this DC), then the record.
    params = {"vid": vlan_id}
    params.update(args.get("vlan_query") or {})
    picked = netbox_vlan_pick({"results": netbox.all("ipam/vlans/", params)}, vlan_id, dc)
    tenant = tenant_name((picked["vlan"] or {}).get("tenant"))
    if picked["problem"]:
        notes.append(picked["problem"])
    if tenant:
        tenant_source = "NetBox VLAN %s" % picked["vlan"].get("id")
    else:
        tenant = _record_tenant(record)
        tenant_source = "VLAN record" if tenant else ""
        if not picked["vlan"] and not picked["problem"]:
            notes.append("VLAN %s is not in NetBox for %s." % (vlan_id, dc))
    pool = pool_for_tenant(
        tenant, args.get("internal_tenants") or FNTS_TENANTS,
        record.get("customer_type") or "", args.get("default_pool") or "external",
    )
    out.update(tenant=tenant, tenant_source=tenant_source, pool=pool["pool"], pool_source=pool["source"])
    span = dc_spans(dc, ranges).get(pool["pool"])
    out["range"] = "%s-%s" % span if span else ""

    # A route target this VLAN already has in this DC's ranges wins.
    existing = existing_route_target(
        netbox.all("ipam/route-targets/", {"name__iew": ":%s" % vlan_id}), vlan_id, dc, ranges
    )
    out["existing"] = existing
    problems.extend(existing["problems"])
    if existing["elsewhere"]:
        notes.append("Route targets for VLAN %s in other data centers' ranges: %s." % (vlan_id, ", ".join(existing["elsewhere"])))
    if problems:
        return out

    record_vni = record.get("vni")
    record_vni = int(record_vni) if str(record_vni or "").strip().isdigit() and int(record_vni) > 0 else None
    if existing["found"]:
        out.update(vni=existing["vni"], route_target=existing["name"], source="netbox")
        if record_vni is not None and record_vni != existing["vni"]:
            problems.append(
                "VNI conflict for VLAN %s: the record says %s, NetBox route target %s says %s."
                % (vlan_id, record_vni, existing["name"], existing["vni"])
            )
        if existing["pool"] != pool["pool"]:
            notes.append(
                "Route target %s is in the %s range, but %s points to %s."
                % (existing["name"], existing["pool"], pool["source"], pool["pool"])
            )
        return out

    if record_vni is not None:
        others = taken_by_other_vlan(netbox.all("ipam/route-targets/", {"name__isw": "%s:" % record_vni}), record_vni, vlan_id)
        out.update(vni=record_vni, route_target="%s:%s" % (record_vni, vlan_id), source="record")
        if others:
            problems.append(
                "VNI %s of VLAN %s is already in NetBox for another VLAN: %s." % (record_vni, vlan_id, ", ".join(others))
            )
            return out
    else:
        if not span:
            problems.append("No %s VNI range for %s in vni_ranges." % (pool["pool"], dc))
            return out
        route_targets = []
        for prefix in name_prefixes(span):
            route_targets.extend(netbox.all("ipam/route-targets/", {"name__isw": prefix}))
        identifiers = []
        for app in args.get("l2vpn_apps") or ["vpn", "ipam"]:
            l2vpns = netbox.all(
                "%s/l2vpns/" % app, {"identifier__gte": span[0], "identifier__lte": span[1]}, missing_ok=True
            )
            if l2vpns is not None:
                identifiers = [item.get("identifier") for item in l2vpns]
                break
        allocation = allocate_route_target(
            vlan_id, dc, pool["pool"], ranges, route_targets, identifiers, args.get("extra_used") or []
        )
        if not allocation.get("vni"):
            problems.append("No free VNI for VLAN %s: %s." % (vlan_id, allocation.get("reason")))
            return out
        out.update(vni=allocation["vni"], route_target=allocation["route_target"], source="allocated",
                   reason=allocation["reason"])

    # The VLAN has no route target in NetBox yet: write it, or say what would be written.
    marker = args.get("description_marker") or ROUTE_TARGET_DESCRIPTION
    vlan_name = str(record.get("vlan_name") or record.get("name") or (picked["vlan"] or {}).get("name") or "").strip()
    suffix = " - %s" % marker
    payload = {
        "name": out["route_target"],
        "description": (vlan_name[:DESCRIPTION_MAX - len(suffix)] + suffix) if vlan_name else marker,
    }
    if tenant:
        tenants = netbox.all("tenancy/tenants/", {"name": tenant})
        if tenants:
            payload["tenant"] = tenants[0].get("id")
        else:
            notes.append("Tenant %s is not in NetBox (Tenancy > Tenants): the route target is written without it." % tenant)
    out["would_reserve"] = payload
    if reserve:
        try:
            created = netbox.request("ipam/route-targets/", method="POST", body=payload)
        except NetboxError as exc:
            problems.append(
                "Could not write route target %s (another run may have taken it; run again): %s"
                % (payload["name"], exc)
            )
            return out
        out.update(reserved=True, changed=True, reserved_id=created.get("id"))
        # Read back: a parallel run that wrote another route target for this VLAN shows up here.
        again = existing_route_target(
            netbox.all("ipam/route-targets/", {"name__iew": ":%s" % vlan_id}), vlan_id, dc, ranges
        )
        if again["problems"]:
            problems.extend(again["problems"])
            problems.append("Route target %s was written (id %s), but another run wrote one for VLAN %s too: "
                            "delete the extra one in NetBox and run again." % (payload["name"], created.get("id"), vlan_id))
    return out
