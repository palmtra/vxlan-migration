# -*- coding: utf-8 -*-
"""VLAN labels from discovery (name, VRF, description) and the VLAN DB record
(SSOT snippet) a discovery proposes.

Part of the discovery report (vlan_lib.reports builds the report from these).
"""

import re

from vlan_lib.common import _str_equal
from vlan_lib.parsers import network_prefix


_PLACEHOLDER_VLAN_NAME = re.compile(r"^vlan[_-]?\d+$", re.I)


def _placeholder_vlan_name(name, vlan_id):
    """True for an empty name or the synthetic vlan_<id> placeholder."""
    text = str(name or "").strip()
    if not text:
        return True
    if _PLACEHOLDER_VLAN_NAME.match(text):
        return True
    if vlan_id is not None and text.lower() in (
        "vlan%s" % vlan_id,
        "vlan_%s" % vlan_id,
        "vlan-%s" % vlan_id,
    ):
        return True
    return False


def _named_vrf(value):
    """Return a tenant VRF name. The global table is not a gateway VRF."""
    text = str(value or "").strip()
    if not text or text.lower() == "default":
        return ""
    return text


def _unique_texts(values):
    found = []
    for value in values:
        text = str(value or "").strip()
        if text and text not in found:
            found.append(text)
    return found


def resolve_discovered_labels(vlan, devices):
    """Choose the VLAN name and the previous-gateway interface description.

    The VLAN name is the on-box name. A source gateway (SVI present) wins
    over any other switch. One agreed value is used. Differing values are
    left for the operator to answer.

    The interface description is the description on that previous gateway
    SVI, with the same agree-or-ask rule. A placeholder record name is not
    used as a description.

    The gateway VRF is the VRF on that same SVI. The fabric SVI and the BGP
    network statement both use it. ``default`` is not a gateway VRF.
    """
    vlan = vlan or {}
    vlan_id = vlan.get("id")
    source_names = []
    other_names = []
    source_descriptions = []
    source_vrfs = []
    for device in devices or []:
        if not isinstance(device, dict):
            continue
        name = str(device.get("vlan_name_on_box") or "").strip()
        if name and _placeholder_vlan_name(name, vlan_id):
            name = ""
        details = device.get("svi_details") or {}
        description = str(details.get("description") or "").strip()
        if description and _placeholder_vlan_name(description, vlan_id):
            description = ""
        if device.get("svi_present"):
            if name:
                source_names.append(name)
            if description:
                source_descriptions.append(description)
            vrf_text = str(
                device.get("svi_vrf") or details.get("vrf") or ""
            ).strip()
            if vrf_text:
                source_vrfs.append(vrf_text)
        elif name:
            other_names.append(name)

    record_name = str(vlan.get("vlan_name") or vlan.get("name") or "").strip()
    record_description = str(
        vlan.get("svi_description") or vlan.get("description") or ""
    ).strip()
    record_vrf = _named_vrf(vlan.get("vrf"))

    name_candidates = _unique_texts(source_names) or _unique_texts(other_names)
    description_candidates = _unique_texts(source_descriptions)
    vrf_candidates = _unique_texts(source_vrfs)
    named_vrfs = [_named_vrf(item) for item in vrf_candidates if _named_vrf(item)]

    vlan_name = ""
    name_source = ""
    if len(name_candidates) == 1:
        vlan_name = name_candidates[0]
        name_source = "discovery"
    elif (
        not name_candidates
        and record_name
        and not _placeholder_vlan_name(record_name, vlan_id)
    ):
        vlan_name = record_name
        name_source = "record"

    gateway_vrf = ""
    vrf_source = ""
    if len(vrf_candidates) > 1:
        gateway_vrf = ""
    elif len(named_vrfs) == 1:
        gateway_vrf = named_vrfs[0]
        vrf_source = "source_gateway"
    elif record_vrf:
        gateway_vrf = record_vrf
        vrf_source = "record"

    svi_description = ""
    description_source = ""
    if len(description_candidates) == 1:
        svi_description = description_candidates[0]
        description_source = "source_gateway"
    elif (
        not description_candidates
        and record_description
        and not _placeholder_vlan_name(record_description, vlan_id)
    ):
        svi_description = record_description
        description_source = "record"

    return {
        "vlan_name": vlan_name,
        "vlan_name_on_box": name_candidates[0] if name_candidates else "",
        "name_candidates": name_candidates,
        "name_source": name_source,
        "needs_vlan_name": not bool(vlan_name),
        "svi_description": svi_description,
        "description_candidates": description_candidates,
        "description_source": description_source,
        "needs_svi_description": not bool(svi_description),
        "gateway_vrf": gateway_vrf,
        "vrf_candidates": vrf_candidates,
        "vrf_source": vrf_source,
        "needs_vrf": not bool(gateway_vrf),
    }


def merge_discovered_labels(record, reports):
    """Copy a resolved discovery name and SVI description onto a VLAN record."""
    if not isinstance(record, dict):
        record = {}
    else:
        record = dict(record)
    report = {}
    for item in reports or []:
        if isinstance(item, dict) and _str_equal(item.get("vlan_id"), record.get("id")):
            report = item
            break
    name = str(report.get("discovered_vlan_name") or "").strip()
    if name:
        record["name"] = name
        record["vlan_name"] = name
    description = str(report.get("svi_description") or "").strip()
    if description:
        record["description"] = description
        record["svi_description"] = description
    gateway_vrf = _named_vrf(report.get("gateway_vrf"))
    if gateway_vrf:
        record["vrf"] = gateway_vrf
    record["_label_needs_vlan_name"] = bool(report.get("needs_vlan_name"))
    record["_label_needs_svi_description"] = bool(report.get("needs_svi_description"))
    record["_label_needs_vrf"] = bool(report.get("needs_vrf"))
    record["_name_candidates"] = list(report.get("name_candidates") or [])
    record["_description_candidates"] = list(report.get("description_candidates") or [])
    record["_vrf_candidates"] = list(report.get("vrf_candidates") or [])
    return record


def _ssot_from_discovery(vlan, devices):
    """Derive paste-ready VLAN facts from discovery. Migration type is set by placement."""
    prefixes = []
    prefix_seen = set()
    gateways = []
    gateway_seen = set()
    vrfs = []
    names_on_box = []
    svi_inventory = []
    discovery_switches = []
    target_switches = []

    for device in devices:
        hostname = device.get("hostname")
        if device.get("vlan_present") and hostname:
            discovery_switches.append(hostname)
        box_name = device.get("vlan_name_on_box") or ""
        if box_name:
            names_on_box.append(box_name)
        details = device.get("svi_details") or {}
        if not device.get("svi_present"):
            continue
        vrf = device.get("svi_vrf") or details.get("vrf") or "default"
        if vrf and vrf not in vrfs:
            vrfs.append(vrf)
        ips = list(details.get("ip_addresses") or [])
        vips = list(details.get("virtual_router_addresses") or [])
        hsrp = list(details.get("hsrp_addresses") or [])
        all_gateways = list(details.get("gateway_addresses") or (vips + hsrp))
        svi_inventory.append(
            {
                "hostname": hostname,
                "vrf": vrf,
                "ip_addresses": ips,
                "virtual_router_addresses": vips,
                "hsrp_addresses": hsrp,
                "hsrp_groups": details.get("hsrp_groups") or [],
                "description": details.get("description") or "",
            }
        )
        for cidr in ips:
            prefix = network_prefix(cidr)
            if prefix and prefix not in prefix_seen:
                prefix_seen.add(prefix)
                prefixes.append(prefix)
        for vip in all_gateways:
            if vip and vip not in gateway_seen:
                gateway_seen.add(vip)
                gateways.append(vip)
        os_family = str(device.get("os_family") or "").lower()
        if hostname and os_family == "eos" and hostname not in target_switches:
            target_switches.append(hostname)

    if not target_switches:
        for device in devices:
            hostname = device.get("hostname")
            if hostname and (
                device.get("svi_present")
                or device.get("access_ports")
                or device.get("compute_ports")
            ):
                if hostname not in target_switches:
                    target_switches.append(hostname)

    # Placement finalizes L2 vs L3. Endpoint attachment is not an l2_l3 type.
    inferred = "l2"

    labels = resolve_discovered_labels(vlan, devices)
    discovered_vrf = vrfs[0] if vrfs else (vlan.get("vrf") or "default")

    return {
        "name": labels["vlan_name"] or vlan.get("name") or "",
        "discovered_vlan_name": labels["vlan_name"],
        "vlan_name_on_box": labels["vlan_name_on_box"] or (names_on_box[0] if names_on_box else ""),
        "name_candidates": labels["name_candidates"],
        "needs_vlan_name": labels["needs_vlan_name"],
        "svi_description": labels["svi_description"],
        "description_candidates": labels["description_candidates"],
        "needs_svi_description": labels["needs_svi_description"],
        "gateway_vrf": labels["gateway_vrf"],
        "vrf_candidates": labels["vrf_candidates"],
        "needs_vrf": labels["needs_vrf"],
        "inferred_service_type": inferred,
        "discovered_vrf": discovered_vrf,
        "gateway": gateways[0] if gateways else "",
        "prefixes": prefixes,
        "svi_inventory": svi_inventory,
        "discovery_switches": discovery_switches,
        "target_switches": target_switches,
    }
