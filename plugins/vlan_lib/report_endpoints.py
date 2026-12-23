# -*- coding: utf-8 -*-
"""Endpoints of a discovered VLAN: the MAC/ARP inventory, the endpoint table
(edge port per endpoint), the gateway MAC change, and the collection and
spanning-tree summaries.

Part of the discovery report (vlan_lib.reports builds the report from these).
"""

import re

from vlan_lib.endpoints import ipv6_is_link_local
from vlan_lib.parsers import _normalize_interface_name, normalize_mac_address


def _build_endpoint_inventory(devices):
    endpoints = []
    compute = []
    uplinks = []
    unknown = []
    access = []
    trunks = []
    for device in devices:
        hostname = device.get("hostname")
        for entry in device.get("endpoint_mac_entries") or []:
            endpoints.append(
                {
                    "hostname": hostname,
                    "mac": entry.get("mac", ""),
                    "interface": entry.get("interface", ""),
                    "port_role": entry.get("port_role", "unknown"),
                    "attachment_role": entry.get("attachment_role", "unknown"),
                    "description": entry.get("description", ""),
                    "entry_type": entry.get("entry_type", "learned"),
                }
            )
        for item in device.get("port_attachments") or []:
            row = {
                "hostname": hostname,
                "interface": item.get("interface", ""),
                "role": item.get("role", "unknown"),
                "description": item.get("description", ""),
                "mode": item.get("mode", ""),
                "raw": item.get("raw", ""),
                "mac_count": item.get("mac_count", 0),
            }
            role = item.get("role")
            if role == "compute":
                compute.append(row)
            elif role == "switch_uplink":
                uplinks.append(row)
            elif role == "peer_link":
                uplinks.append(dict(row, exempt=True))
            else:
                unknown.append(row)
        for iface in device.get("access_ports") or []:
            access.append({"hostname": hostname, "interface": iface})
        for iface in device.get("switch_uplink_ports") or device.get("trunk_ports") or []:
            trunks.append(
                {
                    "hostname": hostname,
                    "interface": iface,
                    "prune_candidate": True,
                    "exempt": False,
                }
            )
        for iface in device.get("peer_link_ports") or device.get("exempt_trunk_ports") or []:
            trunks.append(
                {
                    "hostname": hostname,
                    "interface": iface,
                    "prune_candidate": False,
                    "exempt": True,
                }
            )
    return endpoints, access, trunks, compute, uplinks, unknown


_ENDPOINT_ROLES = frozenset(
    {"compute", "unknown", "access", "network_service", "downstream_switch", "fabric_interconnect"}
)
# When a MAC is learned on several endpoint-facing ports, the most specific
# port is where it lives. A downstream switch or an unclassified port is only
# the path toward it.
_EDGE_ROLE_RANK = {
    "compute": 0,
    "network_service": 1,
    "fabric_interconnect": 2,
    "access": 3,
    "unknown": 4,
    "downstream_switch": 5,
}
# Ports that end at a device rather than lead on to more switches. Two of
# these for one MAC (other than one dual-homed port-channel) is a conflict.
_TERMINAL_ROLES = frozenset({"compute", "network_service", "fabric_interconnect", "access"})
# Flags that mark a row as the gateway, not a host. verify.py skips these too.
_INFRA_FLAGS = frozenset({"gateway", "fhrp_mac"})
# HSRP v1/v2 and VRRP virtual MACs. These are gateways, not hosts.
_FHRP_MAC_PREFIXES = ("00:00:0c:07:ac", "00:00:0c:9f:f", "00:00:5e:00:01", "00:00:5e:00:02")


def _ip_sort_key(text):
    try:
        return tuple(int(part) for part in str(text).split("."))
    except ValueError:
        return (999,)


def _host_part(cidr):
    return str(cidr or "").split("/")[0]


def _is_port_channel(interface):
    return bool(re.match(r"^po\d", _normalize_interface_name(interface or "")))


def _attachments_by_port(device):
    return {
        _normalize_interface_name(item.get("interface") or ""): item
        for item in device.get("port_attachments") or []
        if isinstance(item, dict) and item.get("interface")
    }


def _resolve_edge(places):
    """Pick where a MAC lives from the ports it was learned on.

    Returns ``(primary, others, flags)``. The most specific port wins
    (_EDGE_ROLE_RANK, then switch and port name, so the answer never depends on
    play order). The same port-channel on two switches is one dual-homed
    attachment (vPC / MLAG). Two different device-facing ports are a conflict
    (a loop, a move during discovery, or a misread port role).
    """
    ordered = sorted(
        places,
        key=lambda p: (_EDGE_ROLE_RANK.get(p["role"], 9), p["hostname"], _normalize_interface_name(p["interface"])),
    )
    primary = ordered[0]
    others = ordered[1:]
    flags = []
    norm = _normalize_interface_name(primary["interface"])
    if _is_port_channel(primary["interface"]) and any(
        o["hostname"] != primary["hostname"] and _normalize_interface_name(o["interface"]) == norm for o in others
    ):
        flags.append("dual_homed")
    if primary["role"] in _TERMINAL_ROLES:
        conflicting = [
            o
            for o in others
            if o["role"] in _TERMINAL_ROLES
            and not (o["hostname"] != primary["hostname"] and _normalize_interface_name(o["interface"]) == norm
                     and _is_port_channel(o["interface"]))
        ]
        if conflicting:
            flags.append("multiple_edge_ports")
    if any((p.get("moves") or 0) > 1 for p in places):
        flags.append("mac_moved")
    return primary, others, flags


def build_endpoint_table(devices, gateway=None):
    """One row per active IP endpoint, located at its edge port.

    ARP (from the SVI owners) gives IP to MAC. The MAC table gives the port;
    when it has aged out, the port EOS prints in the ARP row is used instead
    (flag ``located_by_arp``). A MAC seen only on switch-to-switch trunks or a
    vPC peer-link is ``uplink_only``: it sits behind a switch outside
    discovery scope. Gateway and FHRP addresses are flagged so they are not
    mistaken for hosts. Conflicts are flagged, never dropped: an IP answered by
    two MACs (``ip_conflict``), a MAC on two device-facing ports
    (``multiple_edge_ports``), a MAC that moved (``mac_moved``, EOS).

    IPv6 neighbors add global addresses to the row of their MAC (``ipv6``);
    a MAC known only from IPv6 gets a MAC-only row. With several samples
    (bulk collection), ``seen`` is how many samples saw the endpoint and
    ``intermittent`` flags one that was missing from some.
    """
    gateway = gateway or {}
    infra_ips = set()
    for entry in list(gateway.get("svis") or []) + list(gateway.get("inactive_svis") or []):
        for cidr in entry.get("ip_addresses") or []:
            infra_ips.add(_host_part(cidr))
        infra_ips.update(entry.get("gateway_addresses") or [])

    edge = {}
    uplink = {}
    seen = {}
    passes = max(
        [int((device.get("endpoint_collection") or {}).get("passes") or 1) for device in devices or []] or [1]
    )

    def note_seen(key, entry):
        if entry.get("seen") is not None:
            seen[key] = max(seen.get(key, 0), int(entry["seen"]))

    def note_uplink(mac, hostname):
        uplink.setdefault(mac, [])
        if hostname and hostname not in uplink[mac]:
            uplink[mac].append(hostname)

    for device in devices or []:
        hostname = device.get("hostname") or ""
        for entry in device.get("mac_entries") or []:
            if not isinstance(entry, dict):
                continue
            mac = normalize_mac_address(entry.get("mac"))
            if not mac:
                continue
            note_seen(mac, entry)
            role = entry.get("attachment_role") or entry.get("port_role") or "unknown"
            if role in _ENDPOINT_ROLES:
                edge.setdefault(mac, []).append(
                    {
                        "hostname": hostname,
                        "interface": entry.get("interface") or "",
                        "description": entry.get("description") or "",
                        "neighbor": entry.get("neighbor") or "",
                        "role": role,
                        "moves": entry.get("moves"),
                    }
                )
            else:
                note_uplink(mac, hostname)
        # The vPC peer learned it: it is behind the peer, not on this switch.
        for entry in device.get("peer_link_mac_entries") or []:
            if isinstance(entry, dict) and entry.get("mac"):
                note_uplink(normalize_mac_address(entry.get("mac")), hostname)

    arp = {}
    arp_ports = {}
    ipv6 = {}
    for device in devices or []:
        hostname = device.get("hostname") or ""
        attachments = _attachments_by_port(device)
        neighbors = [("4", e) for e in device.get("arp_entries") or []]
        neighbors += [("6", e) for e in device.get("nd_entries") or []]
        for family, entry in neighbors:
            if not isinstance(entry, dict) or not entry.get("ip"):
                continue
            mac = normalize_mac_address(entry.get("mac"))
            if family == "4":
                row = arp.setdefault(entry["ip"], {"macs": {}, "age": entry.get("age") or ""})
                seen_by = row["macs"].setdefault(mac, [])
                if hostname not in seen_by:
                    seen_by.append(hostname)
                note_seen((entry["ip"], mac), entry)
            elif mac:
                if not ipv6_is_link_local(entry["ip"]):
                    ipv6.setdefault(mac, set()).add(entry["ip"])
                else:
                    ipv6.setdefault(mac, set())
                note_seen(mac, entry)
            port = entry.get("port") or ""
            if port and mac:
                attached = attachments.get(_normalize_interface_name(port), {})
                arp_ports.setdefault(mac, []).append(
                    {
                        "hostname": hostname,
                        "interface": attached.get("interface") or port,
                        "description": attached.get("description") or "",
                        "neighbor": attached.get("neighbor") or "",
                        "role": attached.get("role") or "unknown",
                    }
                )

    def located(mac):
        """``(location, primary, others, flags)`` for one MAC."""
        if edge.get(mac):
            primary, others, flags = _resolve_edge(edge[mac])
            return "edge", primary, others, flags
        by_arp = [p for p in arp_ports.get(mac) or [] if p["role"] in _ENDPOINT_ROLES]
        if by_arp:
            primary, others, flags = _resolve_edge(by_arp)
            return "edge", primary, others, ["located_by_arp"] + flags
        for place in arp_ports.get(mac) or []:
            note_uplink(mac, place["hostname"])
        if mac in uplink:
            return "uplink_only", {}, [], []
        return "not_in_mac_table", {}, [], []

    def pick_mac(macs):
        """The MAC most SVI owners agree on; ties go to a located MAC, then the lowest."""
        return sorted(
            macs,
            key=lambda m: (-len(macs[m]), 0 if edge.get(m) else 1, m),
        )[0]

    rows = []
    ips_by_mac = {}
    for ip_addr in sorted(arp, key=_ip_sort_key):
        macs = arp[ip_addr]["macs"]
        mac = pick_mac(macs)
        ips_by_mac.setdefault(mac, []).append(ip_addr)
        where, place, others, flags = located(mac)
        flags = list(flags)
        if ip_addr in infra_ips:
            flags.insert(0, "gateway")
        if mac.startswith(_FHRP_MAC_PREFIXES):
            flags.insert(0, "fhrp_mac")
        other_macs = sorted(m for m in macs if m != mac)
        if other_macs:
            flags.append("ip_conflict")
        row_seen = max(seen.get((ip_addr, mac), 0), seen.get(mac, 0)) or None
        if passes > 1 and row_seen is not None and row_seen < passes:
            flags.append("intermittent")
        arp_from = []
        for seen_by in macs.values():
            arp_from.extend(host for host in seen_by if host not in arp_from)
        rows.append(
            {
                "ip": ip_addr,
                "mac": mac,
                "location": where,
                "hostname": place.get("hostname", ""),
                "interface": place.get("interface", ""),
                "port_label": place.get("neighbor") or place.get("description") or "",
                "role": place.get("role", ""),
                "also_on": ["%s %s" % (o["hostname"], o["interface"]) for o in others],
                "arp_from": arp_from,
                "uplink_seen_on": uplink.get(mac, []) if where != "edge" else [],
                "other_macs": other_macs,
                "ipv6": sorted(ipv6.get(mac, ())),
                "seen": row_seen,
                "flags": flags,
            }
        )
    for row in rows:
        if len(ips_by_mac.get(row["mac"], [])) > 1 and not set(row["flags"]) & _INFRA_FLAGS:
            row["flags"].append("shared_mac")

    arp_macs = set()
    for item in arp.values():
        arp_macs.update(item["macs"])
    mac_only = []
    for mac in sorted(edge):
        if mac in arp_macs:
            continue
        place, others, flags = _resolve_edge(edge[mac])
        mac_only.append(
            {
                "ip": "",
                "mac": mac,
                "location": "edge",
                "hostname": place["hostname"],
                "interface": place["interface"],
                "port_label": place.get("neighbor") or place.get("description") or "",
                "role": place["role"],
                "also_on": ["%s %s" % (o["hostname"], o["interface"]) for o in others],
                "arp_from": [],
                "uplink_seen_on": [],
                "other_macs": [],
                "ipv6": sorted(ipv6.get(mac, ())),
                "seen": seen.get(mac),
                "flags": (["fhrp_mac"] if mac.startswith(_FHRP_MAC_PREFIXES) else []) + flags
                + (["intermittent"] if passes > 1 and seen.get(mac) and seen[mac] < passes else []),
            }
        )
    # IPv6-only hosts: no ARP entry and no MAC on an edge port.
    for mac in sorted(ipv6):
        if mac in arp_macs or mac in edge or not ipv6[mac]:
            continue
        where, place, others, flags = located(mac)
        if where == "uplink_only":
            continue  # listed with the trunk-only MACs below
        mac_only.append(
            {
                "ip": "",
                "mac": mac,
                "location": where,
                "hostname": place.get("hostname", ""),
                "interface": place.get("interface", ""),
                "port_label": place.get("neighbor") or place.get("description") or "",
                "role": place.get("role", ""),
                "also_on": ["%s %s" % (o["hostname"], o["interface"]) for o in others],
                "arp_from": [],
                "uplink_seen_on": [],
                "other_macs": [],
                "ipv6": sorted(ipv6[mac]),
                "seen": seen.get(mac),
                "flags": list(flags) + (["intermittent"] if passes > 1 and seen.get(mac) and seen[mac] < passes else []),
            }
        )
    listed = {row["mac"] for row in mac_only}
    # Seen only on trunks and never in ARP: behind a switch outside discovery
    # scope. Listed so they are not lost; their edge switch must be found.
    for mac in sorted(uplink):
        if mac in arp_macs or mac in edge or mac in listed:
            continue
        mac_only.append(
            {
                "ip": "",
                "mac": mac,
                "location": "uplink_only",
                "hostname": "",
                "interface": "",
                "port_label": "",
                "role": "",
                "also_on": [],
                "arp_from": [],
                "uplink_seen_on": list(uplink[mac]),
                "other_macs": [],
                "ipv6": sorted(ipv6.get(mac, ())),
                "seen": seen.get(mac),
                "flags": ["fhrp_mac"] if mac.startswith(_FHRP_MAC_PREFIXES) else [],
            }
        )

    hosts = [row for row in rows if not set(row["flags"]) & _INFRA_FLAGS]

    def count(items, flag):
        return len([row for row in items if flag in row["flags"]])

    return {
        "endpoints": rows,
        "mac_only": mac_only,
        "summary": {
            "rows": len(rows),
            "active_ips": len(hosts),
            "gateway_or_fhrp": len(rows) - len(hosts),
            "mac_only": len([row for row in mac_only if row["location"] == "edge"]),
            "mac_only_uplink": len([row for row in mac_only if row["location"] == "uplink_only"]),
            "uplink_only": len([row for row in hosts if row["location"] == "uplink_only"]),
            "not_in_mac_table": len([row for row in hosts if row["location"] == "not_in_mac_table"]),
            "located_by_arp": count(hosts, "located_by_arp"),
            "ip_conflicts": count(rows, "ip_conflict"),
            "multiple_edge_ports": count(hosts + mac_only, "multiple_edge_ports"),
            "dual_homed": count(hosts + mac_only, "dual_homed"),
            "mac_moved": count(hosts + mac_only, "mac_moved"),
            "intermittent": count(hosts + mac_only, "intermittent"),
            "ipv6_hosts": len([mac for mac, addrs in ipv6.items() if addrs]),
            "passes": passes,
            "arp_available": any(device.get("svi_present") for device in devices or []),
        },
    }


def build_gateway_mac_change(report):
    """The MAC hosts use for the gateway today, and the one the fabric will use.

    Hosts cache the gateway's MAC in ARP. Today it is the HSRP/VRRP virtual
    MAC of the legacy SVIs; after the move it is the fabric's
    ``ip virtual-router mac-address``. Returns ``{applies, legacy: [...],
    legacy_macs, fabric_mac, fabric_macs: {mac: [hosts]}, fabric_missing,
    changes}``. Only an L3 migration moves the gateway.
    """
    gateway = report.get("gateway_assessment") or {}
    placement = (report.get("deployment_model") or {}).get("placement") or {}
    applies = report.get("migration_type") == "l3" and gateway.get("location") == "legacy"
    legacy = []
    for svi in gateway.get("svis") or []:
        for group in svi.get("fhrp_groups") or []:
            if group.get("family") != "ipv4" or not group.get("ip"):
                continue
            legacy.append(
                {
                    "hostname": svi.get("hostname") or "",
                    "protocol": group.get("protocol") or "",
                    "group": group.get("group"),
                    "vip": group.get("ip"),
                    "virtual_mac": group.get("virtual_mac") or "",
                    "mac_source": group.get("mac_source") or "unknown",
                }
            )
    legacy_macs = sorted({item["virtual_mac"] for item in legacy if item["virtual_mac"]})
    fabric_hosts = [
        item.get("hostname") if isinstance(item, dict) else item
        for item in (placement.get("gateway_leafs") or placement.get("participating_leafs") or [])
    ]
    by_host = {d.get("hostname"): d for d in report.get("devices") or []}
    fabric_macs = {}
    missing = []
    for host in fabric_hosts:
        mac = (by_host.get(host) or {}).get("virtual_router_mac") or ""
        if mac:
            fabric_macs.setdefault(mac, []).append(host)
        else:
            missing.append(host)
    fabric_mac = sorted(fabric_macs)[0] if len(fabric_macs) == 1 else ""
    return {
        "applies": bool(applies),
        "legacy": legacy,
        "legacy_macs": legacy_macs,
        "fabric_hosts": fabric_hosts,
        "fabric_mac": fabric_mac,
        "fabric_macs": fabric_macs,
        "fabric_missing": missing,
        "changes": bool(applies and fabric_mac and legacy_macs and legacy_macs != [fabric_mac]),
    }


def summarize_endpoint_collection(devices):
    """How the endpoint tables were read, across the switches of one VLAN.

    ``{modes: {mode: [hosts]}, passes, refresh: {sent, answered,
    skipped_subnets}, notes: [text]}``. The report states it so a reader knows
    how complete the endpoint list can be.
    """
    modes = {}
    passes = 1
    refresh = {"sent": 0, "answered": 0, "skipped_subnets": []}
    notes = []
    for device in devices or []:
        info = device.get("endpoint_collection") or {}
        if not info:
            continue
        hostname = device.get("hostname") or ""
        modes.setdefault(info.get("mode") or "per_vlan", []).append(hostname)
        passes = max(passes, int(info.get("passes") or 1))
        sweep = info.get("arp_refresh") or {}
        refresh["sent"] += int(sweep.get("sent") or 0)
        refresh["answered"] += int(sweep.get("answered") or 0)
        for item in sweep.get("skipped_subnets") or []:
            text = "%s: %s" % (hostname, item)
            if text not in refresh["skipped_subnets"]:
                refresh["skipped_subnets"].append(text)
        if info.get("note"):
            notes.append("%s: %s" % (hostname, info["note"]))
    return {"modes": modes, "passes": passes, "refresh": refresh, "notes": notes}


def summarize_spanning_tree(devices):
    """Resolve the STP root bridge to a discovered switch, or flag it as outside."""
    by_bridge = {}
    roots = []
    for device in devices or []:
        stp = device.get("stp") or {}
        if stp.get("bridge_address"):
            by_bridge[stp["bridge_address"]] = device.get("hostname")
        if stp.get("present") and stp.get("root_address"):
            roots.append((device.get("hostname"), stp))
    if not roots:
        return {"present": False}
    addresses = []
    for _host, stp in roots:
        if stp["root_address"] not in addresses:
            addresses.append(stp["root_address"])
    root_address = addresses[0]
    return {
        "present": True,
        "root_address": root_address,
        "root_priority": roots[0][1].get("root_priority"),
        "root_hostname": by_bridge.get(root_address, ""),
        "inconsistent_roots": addresses[1:],
        "blocked": [
            {"hostname": host, "ports": stp["blocked_ports"]}
            for host, stp in roots
            if stp.get("blocked_ports")
        ],
    }
