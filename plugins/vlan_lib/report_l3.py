# -*- coding: utf-8 -*-
"""L3 context of a discovered VLAN: SVIs, FHRP, BGP and static routes in its VRF.

Part of the discovery report (vlan_lib.reports builds the report from these).
"""


_SHARED_VRF_NOTE = (
    "This VRF may be shared by other VLANs. Neighbors, static routes, RD/RT, "
    "and VRF teardown are not unique to this VLAN. Review with the app owner; "
    "do not remove them solely because this VLAN is migrating."
)


def _norm_vrf(vrf):
    return str(vrf or "default")


def _filter_by_vrf(items, vrf):
    want = _norm_vrf(vrf)
    return [
        item
        for item in (items or [])
        if isinstance(item, dict) and _norm_vrf(item.get("vrf")) == want
    ]


def build_l3_discovery(vlan_id, devices):
    """First-class L3 view for a VLAN: SVI/HSRP, VRF, statics, BGP.

    Objects are scoped to the SVI VRF. The VRF is always labelled shared -
    discovery cannot prove uniqueness without scanning every other VLAN.
    """
    devices_l3 = []
    vrfs = []
    for device in devices:
        if not device.get("svi_present"):
            continue
        details = device.get("svi_details") or {}
        vrf = device.get("svi_vrf") or details.get("vrf") or "default"
        if vrf and vrf not in vrfs:
            vrfs.append(vrf)
        statics = _filter_by_vrf(device.get("static_routes") or [], vrf)
        neighbors = _filter_by_vrf(device.get("bgp_neighbors") or [], vrf)
        vlan_bgp = [
            block
            for block in (device.get("bgp_vlan_blocks") or [])
            if str(block.get("vlan_id")) == str(vlan_id)
        ]
        vrf_bgp = [
            item
            for item in (device.get("bgp_vrfs") or [])
            if _norm_vrf(item.get("name") or item.get("vrf")) == _norm_vrf(vrf)
        ]
        bgp_as = device.get("bgp_as") or ""
        if not bgp_as and neighbors:
            bgp_as = neighbors[0].get("bgp_as") or ""
        devices_l3.append(
            {
                "hostname": device.get("hostname"),
                "os_family": device.get("os_family"),
                "vrf": vrf,
                "shared_vrf": True,
                "svi": {
                    "description": details.get("description") or "",
                    "mtu": details.get("mtu"),
                    "ip_addresses": details.get("ip_addresses") or [],
                    "virtual_router_addresses": details.get("virtual_router_addresses")
                    or [],
                    "hsrp_addresses": details.get("hsrp_addresses") or [],
                    "hsrp_groups": details.get("hsrp_groups") or [],
                },
                "arp_count": len(device.get("arp_entries") or []),
                "static_routes": statics,
                "bgp_as": bgp_as,
                "bgp_neighbors": neighbors,
                "bgp_vlan": vlan_bgp,
                "bgp_vrf": vrf_bgp,
            }
        )
    return {
        "present": bool(devices_l3),
        "vrfs": vrfs,
        "shared_vrf": bool(vrfs),
        "shared_vrf_note": _SHARED_VRF_NOTE if vrfs else "",
        "devices": devices_l3,
    }
