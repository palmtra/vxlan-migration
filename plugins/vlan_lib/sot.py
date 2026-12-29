# -*- coding: utf-8 -*-
"""Source of truth: one VLAN record from NetBox and the git overlay.

``sot_provider`` (inventory group_vars) picks where a VLAN's facts come from:

* ``netbox``: NetBox owns the VLAN's identity and addressing (VLAN in the
  DC's group, name, status, tenant, VRF, prefixes, gateway IP, L2 VNI and
  route target). The git file under ``vars/vlans/<dc>/`` is the *overlay*:
  the migration design NetBox does not model (service type, gateway mode
  and leaves, placement, legacy interconnect, protected VLAN, ...).
* ``git``: the git record holds everything, as before (lab, or a recorded
  break-glass with ``sot_override_reason``).

There is no fallback between them: with ``netbox``, anything other than one
active VLAN in the DC's group, with what an L3 VLAN needs, is a problem and
the run stops. Design: docs/SOURCE_OF_TRUTH.md.

``resolve_vlan_source`` is pure (no requests): the action plugin
``plugins/action/netbox_vlan_source.py`` fetches the NetBox objects and the
route-target answer (``vlan_lib.netbox_rt`` via netbox_vni_allocate) and
passes them in. It returns the record, where each field came from, a
fingerprint of the NetBox objects behind it, and the problems.
``sot_fingerprint_diff`` compares two fingerprints field by field (stage 2's
frozen record against stage 3's re-read).
"""

import hashlib
import ipaddress
import json
from collections.abc import Mapping

PROVIDERS = ("netbox", "git")
# Flat record keys (vlan_lib.db.parse_vlan_record) NetBox owns with sot_provider netbox.
NETBOX_FIELDS = (
    "name",
    "tenant",
    "vrf",
    "prefixes",
    "secondary_prefixes",
    "gateway",
    "vni",
    "l2_rt",
    "l2_rt_import",
    "l2_rt_export",
)
# VLAN status values a migration may use (NetBox: active, reserved, deprecated).
USABLE_STATUS = ("active", "reserved")
# IP address roles that mark the VLAN's gateway in NetBox.
DEFAULT_GATEWAY_ROLES = ("anycast", "vip", "hsrp", "vrrp", "glbp", "carp")


def _choice(value):
    if isinstance(value, Mapping):
        return str(value.get("value") or "").strip().lower()
    return str(value or "").strip().lower()


def _name(value):
    if isinstance(value, Mapping):
        return str(value.get("name") or "").strip()
    return str(value or "").strip()


def _empty(value):
    return value in (None, "", [], {})


def _norm(key, value):
    """Comparable form of one field: VNIs as numbers, prefix lists sorted, text trimmed."""
    if _empty(value):
        return None
    if key == "vni":
        try:
            return int(value)
        except (TypeError, ValueError):
            return str(value).strip()
    if key in ("prefixes", "secondary_prefixes"):
        items = value if isinstance(value, list) else [value]
        out = []
        for item in items:
            try:
                out.append(str(ipaddress.ip_network(str(item).strip(), strict=False)))
            except ValueError:
                out.append(str(item).strip())
        return sorted(out)
    if key == "gateway":
        return str(value).split("/")[0].strip()
    if key == "vrf":
        text = str(value).strip()
        return "default" if text.lower() in ("default", "global") else text
    return str(value).strip()


def _object_ref(kind, obj):
    obj = obj if isinstance(obj, Mapping) else {}
    return {"type": kind, "id": obj.get("id"), "last_updated": str(obj.get("last_updated") or "")}


def _hash(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, default=str).encode("utf-8")).hexdigest()


def _prefix_rows(prefixes):
    rows = []
    for item in prefixes or []:
        if not isinstance(item, Mapping):
            continue
        try:
            network = ipaddress.ip_network(str(item.get("prefix") or "").strip(), strict=False)
        except ValueError:
            continue
        rows.append({"obj": item, "network": network, "vrf": _name(item.get("vrf")) or "default"})
    return sorted(rows, key=lambda row: (row["network"].version, row["network"]))


def _gateway_ips(ip_addresses, roles):
    out = []
    for item in ip_addresses or []:
        if not isinstance(item, Mapping):
            continue
        if _choice(item.get("role")) not in roles:
            continue
        try:
            iface = ipaddress.ip_interface(str(item.get("address") or "").strip())
        except ValueError:
            continue
        out.append({"obj": item, "ip": iface.ip, "vrf": _name(item.get("vrf")) or "default"})
    return out


def _netbox_facts(netbox, l3, gateway_roles):
    """``(values, provenance, objects, problems, notes)`` from the fetched NetBox objects."""
    values, provenance, objects, problems, notes = {}, {}, [], [], []
    vlan = netbox.get("vlan") if isinstance(netbox.get("vlan"), Mapping) else {}
    objects.append(_object_ref("ipam.vlan", vlan))
    vid = vlan.get("vid")

    def put(key, value, kind, obj):
        values[key] = value
        provenance[key] = {"source": "netbox", "object": kind, "id": (obj or {}).get("id")}

    status = _choice(vlan.get("status")) or "active"
    if status not in USABLE_STATUS:
        problems.append("NetBox VLAN %s (id %s) is %s: only an active or reserved VLAN is migrated."
                        % (vid, vlan.get("id"), status))
    put("name", str(vlan.get("name") or "").strip(), "ipam.vlan", vlan)
    tenant = _name(vlan.get("tenant"))
    put("tenant", tenant, "ipam.vlan", vlan)
    if not tenant:
        problems.append("NetBox VLAN %s (id %s) has no tenant: the VNI range and the route target depend on it."
                        % (vid, vlan.get("id")))

    prefixes = _prefix_rows(netbox.get("prefixes"))
    objects.extend(_object_ref("ipam.prefix", row["obj"]) for row in prefixes)
    gateways = _gateway_ips(netbox.get("ip_addresses"), gateway_roles)
    objects.extend(_object_ref("ipam.ip_address", gw["obj"]) for gw in gateways)

    primary = None
    gateway = None
    v4 = [row for row in prefixes if row["network"].version == 4]
    in_v4 = [(gw, row) for gw in gateways for row in v4 if gw["ip"] in row["network"] and gw["vrf"] == row["vrf"]]
    if len(in_v4) == 1:
        gateway, primary = in_v4[0]
    elif len(in_v4) > 1:
        problems.append(
            "NetBox has %d gateway IPs (roles %s) in the prefixes of VLAN %s (%s): one is the gateway."
            % (len(in_v4), ", ".join(gateway_roles), vid, ", ".join(str(gw["ip"]) for gw, _row in in_v4))
        )
    elif len(v4) == 1:
        primary = v4[0]
    for gw in gateways:
        if not any(gw["ip"] in row["network"] for row in prefixes):
            problems.append("NetBox gateway IP %s (id %s) is in none of VLAN %s's prefixes (%s)."
                            % (gw["obj"].get("address"), gw["obj"].get("id"), vid,
                               ", ".join(str(row["network"]) for row in prefixes) or "none"))

    if l3:
        if not prefixes:
            problems.append("L3 VLAN %s has no prefix assigned to it in NetBox." % vid)
        elif primary is None:
            problems.append(
                "L3 VLAN %s has %d IPv4 prefixes in NetBox and no gateway IP (roles %s) in one of them: "
                "mark the gateway address so the primary prefix is known." % (vid, len(v4), ", ".join(gateway_roles))
            )
        elif gateway is None:
            problems.append(
                "L3 VLAN %s: NetBox has no gateway IP (an IP address with role %s) in %s."
                % (vid, " / ".join(gateway_roles), primary["network"])
            )
    if primary is not None:
        put("prefixes", [str(primary["network"])], "ipam.prefix", primary["obj"])
        put("vrf", primary["vrf"], "ipam.prefix", primary["obj"])
        others = [str(row["network"]) for row in v4 if row is not primary]
        put("secondary_prefixes", others, "ipam.prefix", primary["obj"])
        if others:
            notes.append("VLAN %s has secondary prefixes in NetBox (%s): flagged, not migrated."
                         % (vid, ", ".join(others)))
        vrfs = sorted({row["vrf"] for row in v4})
        if len(vrfs) > 1:
            problems.append("VLAN %s's prefixes are in different VRFs in NetBox (%s)." % (vid, ", ".join(vrfs)))
    if gateway is not None:
        put("gateway", str(gateway["ip"]), "ipam.ip_address", gateway["obj"])
    return values, provenance, objects, problems, notes


def _evpn_facts(netbox, vid, values, provenance, objects, problems):
    """L2 VNI and route target from the route-target answer; the L2VPN must agree."""
    rt = netbox.get("route_target") if isinstance(netbox.get("route_target"), Mapping) else {}
    l2vpn = netbox.get("l2vpn") if isinstance(netbox.get("l2vpn"), Mapping) else {}
    for problem in rt.get("problems") or []:
        problems.append("NetBox route target: %s" % problem)
    source = rt.get("source") or ""
    if source == "netbox":
        values["vni"] = rt.get("vni")
        values["l2_rt"] = rt.get("route_target") or ""
        existing = rt.get("existing") if isinstance(rt.get("existing"), Mapping) else {}
        provenance["vni"] = provenance["l2_rt"] = {"source": "netbox", "object": "ipam.route_target",
                                                   "id": existing.get("id")}
        objects.append(_object_ref("ipam.route_target", existing))
    elif source == "allocated" and rt.get("reserved"):
        values["vni"] = rt.get("vni")
        values["l2_rt"] = rt.get("route_target") or ""
        provenance["vni"] = provenance["l2_rt"] = {"source": "netbox", "object": "ipam.route_target",
                                                   "id": rt.get("reserved_id")}
        objects.append({"type": "ipam.route_target", "id": rt.get("reserved_id"), "last_updated": "reserved"})
    elif source == "allocated":
        problems.append(
            "VLAN %s has no route target in NetBox. The next free VNI is %s (%s): reserve it first "
            "(-e netbox_reserve_rt=true -e netbox_reserve_approval=approve, or playbooks/allocate_vni.yml)."
            % (vid, rt.get("vni"), rt.get("route_target"))
        )
    elif source == "record":
        problems.append(
            "VLAN %s: the overlay names VNI %s but NetBox holds no route target for it. With sot_provider netbox "
            "the VNI lives in NetBox: reserve it there and drop it from the overlay." % (vid, rt.get("vni"))
        )
    elif not rt.get("problems"):
        problems.append("VLAN %s: NetBox has no route target and none can be allocated (no VNI range for the DC?)." % vid)

    if l2vpn.get("found"):
        objects.append({"type": "vpn.l2vpn", "id": l2vpn.get("id"), "last_updated": str(l2vpn.get("last_updated") or "")})
        for problem in l2vpn.get("problems") or []:
            problems.append("NetBox L2VPN: %s" % problem)
        if values.get("vni") is not None and l2vpn.get("vni") is not None and int(l2vpn["vni"]) != int(values["vni"]):
            problems.append(
                "NetBox disagrees with itself on VLAN %s's VNI: route target %s, L2VPN %s identifier %s."
                % (vid, values.get("l2_rt"), l2vpn.get("name"), l2vpn.get("vni"))
            )
        targets = set(l2vpn.get("import") or []) | set(l2vpn.get("export") or [])
        if values.get("l2_rt") and targets and targets != {values["l2_rt"]}:
            problems.append(
                "NetBox disagrees with itself on VLAN %s's route target: IPAM %s, L2VPN %s import %s / export %s."
                % (vid, values["l2_rt"], l2vpn.get("name"), ", ".join(l2vpn.get("import") or []) or "-",
                   ", ".join(l2vpn.get("export") or []) or "-")
            )


def resolve_vlan_source(provider, overlay, netbox=None, data_center="", gateway_roles=None):
    """The VLAN record for this run and where each field came from.

    *provider*: ``netbox`` or ``git``. *overlay*: the git record (flat, as
    vlan_lib.db.parse_vlan_record returns it), possibly ``{}`` for a VLAN
    only NetBox has. *netbox*: what plugins/action/netbox_vlan_source.py
    fetched::

        {status: found | missing | ambiguous | unreachable | not_configured,
         error, vlan, prefixes, ip_addresses, route_target, l2vpn}

    Returns ``{provider, record, provenance, fingerprint, problems,
    warnings, notes}``. ``problems`` stop the run; ``warnings`` (an overlay
    field that repeats NetBox's value) do not.
    """
    provider = str(provider or "").strip().lower()
    overlay = dict(overlay or {})
    problems, warnings, notes = [], [], []
    if provider not in PROVIDERS:
        return {"provider": provider, "record": overlay, "provenance": {}, "fingerprint": {},
                "problems": ["sot_provider must be netbox or git; got %r." % provider],
                "warnings": [], "notes": []}

    if provider == "git":
        provenance = {key: {"source": "git"} for key, value in overlay.items() if not str(key).startswith("_")}
        if not overlay.get("id"):
            problems.append("sot_provider git: no VLAN record in vars/vlans/%s/ for this VLAN." % data_center)
        record_hash = _hash({k: v for k, v in overlay.items() if not str(k).startswith("_")})
        return {"provider": "git", "record": overlay, "provenance": provenance,
                "fingerprint": {"provider": "git", "objects": [], "values": {}, "record_sha256": record_hash},
                "problems": problems, "warnings": [], "notes": []}

    netbox = dict(netbox or {})
    status = netbox.get("status") or "not_configured"
    vid = (netbox.get("vlan") or {}).get("vid") or overlay.get("id")
    if status != "found":
        reason = {
            "not_configured": "netbox_url / netbox_token are not set",
            "unreachable": "NetBox did not answer",
            "missing": "NetBox has no VLAN %s in %s's VLAN group" % (vid, data_center),
            "ambiguous": "NetBox has VLAN %s in several groups or sites" % vid,
        }.get(status, "NetBox status %s" % status)
        problems.append(
            "sot_provider netbox: %s%s. There is no fallback to the git record; fix NetBox, or for a recorded "
            "break-glass run with -e sot_provider=git -e sot_override_reason=\"...\"."
            % (reason, (" (%s)" % netbox["error"]) if netbox.get("error") else "")
        )
        return {"provider": "netbox", "record": overlay, "provenance": {}, "fingerprint": {},
                "problems": problems, "warnings": [], "notes": []}

    vlan = netbox.get("vlan") or {}
    if overlay.get("id") not in (None, "") and str(overlay.get("id")) != str(vlan.get("vid")):
        problems.append("NetBox answered VLAN %s for the overlay of VLAN %s." % (vlan.get("vid"), overlay.get("id")))
    l3 = str(overlay.get("service_type") or "").lower() == "l3"
    roles = tuple(r.lower() for r in (gateway_roles or DEFAULT_GATEWAY_ROLES))
    values, provenance, objects, nb_problems, nb_notes = _netbox_facts(netbox, l3, roles)
    problems.extend(nb_problems)
    notes.extend(nb_notes)
    _evpn_facts(netbox, vlan.get("vid"), values, provenance, objects, problems)

    # One home per fact: an overlay field NetBox owns must match NetBox, or the run stops.
    for key in NETBOX_FIELDS:
        if key not in overlay or _empty(overlay.get(key)):
            continue
        if key == "vrf" and _norm(key, overlay[key]) == "default":
            # vlan_lib.db fills vrf "default" when the file names none: not a claim.
            continue
        if key == "name" and key in values:
            # The overlay's file name carries the VLAN name; it must still be NetBox's.
            if _norm(key, overlay[key]).lower() != str(_norm(key, values[key]) or "").lower():
                problems.append("VLAN %s name: the overlay says %r, NetBox says %r. Rename the overlay file and "
                                "its name to NetBox's." % (vlan.get("vid"), overlay[key], values[key]))
            continue
        if key not in values or _empty(values.get(key)):
            problems.append(
                "VLAN %s %s: the overlay says %r and NetBox has none. With sot_provider netbox it belongs in "
                "NetBox; add it there and drop it from the overlay." % (vlan.get("vid"), key, overlay[key])
            )
        elif _norm(key, overlay[key]) != _norm(key, values[key]):
            problems.append(
                "VLAN %s %s conflict: the overlay says %r, NetBox says %r. NetBox is the source of truth: "
                "fix whichever is wrong and drop it from the overlay." % (vlan.get("vid"), key, overlay[key], values[key])
            )
        else:
            warnings.append("VLAN %s %s is in NetBox and the overlay (same value): drop it from the overlay."
                            % (vlan.get("vid"), key))

    record = {key: value for key, value in overlay.items() if key not in NETBOX_FIELDS or key == "name"}
    record.update({key: value for key, value in values.items() if not _empty(value) or key == "secondary_prefixes"})
    record["id"] = vlan.get("vid")
    provenance["id"] = {"source": "netbox", "object": "ipam.vlan", "id": vlan.get("id")}
    record.setdefault("data_center", data_center)
    record["_sot"] = "netbox"
    for key in record:
        if key not in provenance and not str(key).startswith("_"):
            provenance[key] = {"source": "git overlay"}

    fingerprint = {
        "provider": "netbox",
        "objects": sorted(objects, key=lambda o: (o["type"], str(o["id"]))),
        "values": {key: _norm(key, values.get(key)) for key in NETBOX_FIELDS if key in values},
    }
    fingerprint["sha256"] = _hash(fingerprint["values"])
    return {"provider": "netbox", "record": record, "provenance": provenance, "fingerprint": fingerprint,
            "problems": problems, "warnings": warnings, "notes": notes}


def sot_fingerprint_diff(frozen, current):
    """What changed in NetBox since *frozen* (stage 2), as lines; ``[]`` when nothing did.

    Compares the resolved NetBox values field by field, then the objects
    (an object edited or replaced with the same values is reported too).
    """
    frozen = frozen if isinstance(frozen, Mapping) else {}
    current = current if isinstance(current, Mapping) else {}
    if not frozen:
        return ["No frozen source in the run record: run playbooks/2_plan.yml first."]
    if frozen.get("provider") != current.get("provider"):
        return ["sot_provider changed from %s to %s since the plan." % (frozen.get("provider"), current.get("provider"))]
    if frozen.get("provider") == "git":
        if frozen.get("record_sha256") != current.get("record_sha256"):
            return ["The git VLAN record changed since the plan."]
        return []
    lines = []
    old, new = frozen.get("values") or {}, current.get("values") or {}
    for key in sorted(set(old) | set(new)):
        if old.get(key) != new.get(key):
            lines.append("%s: %s at the plan, %s now" % (key, json.dumps(old.get(key)), json.dumps(new.get(key))))
    old_objects = {(o.get("type"), str(o.get("id"))): o.get("last_updated") for o in frozen.get("objects") or []}
    new_objects = {(o.get("type"), str(o.get("id"))): o.get("last_updated") for o in current.get("objects") or []}
    for key in sorted(set(old_objects) | set(new_objects), key=str):
        if key not in new_objects:
            lines.append("NetBox %s %s is gone" % key)
        elif key not in old_objects:
            lines.append("NetBox %s %s is new" % key)
        elif old_objects[key] != new_objects[key] and old_objects[key] != "reserved":
            lines.append("NetBox %s %s was edited (%s, then %s)" % (key[0], key[1], old_objects[key], new_objects[key]))
    return lines
