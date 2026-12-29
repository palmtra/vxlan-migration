# -*- coding: utf-8 -*-
"""Action plugin: one VLAN's record from the source of truth (read-only).

Runs on the control node. With ``provider: netbox`` it reads, for the VLAN
in this data center's VLAN group:

* ``ipam/vlans/?vid=`` (scoped by ``vlan_query``, narrowed by vlan_lib.netbox.netbox_vlan_pick)
* ``ipam/prefixes/?vlan_id=`` and, per prefix, ``ipam/ip-addresses/?parent=``
* the route target (vlan_lib.netbox_vni.route_target_decision, never writing)
* the VXLAN-EVPN L2VPN terminated on the VLAN (``<app>/l2vpn-terminations/?vlan_id=``)

and resolves them with the git overlay (vlan_lib.sot.resolve_vlan_source).
With ``provider: git`` it makes no request. Nothing is ever written.

Arguments:
  provider          netbox | git
  overlay           the git record (flat, vlan_lib.db.parse_vlan_record), {} if none
  vlan_id, data_center
  url, token, validate_certs (false), timeout (30)    (netbox only)
  vlan_query        extra /ipam/vlans/ filters for this DC (group, site)
  ranges, internal_tenants, default_pool, extra_used  (the route-target decision)
  l2vpn_apps        where L2VPNs live (["vpn", "ipam"])
  gateway_roles     IP address roles that mark the gateway

Returns: provider, record, provenance, fingerprint, problems, warnings,
notes, netbox_status, netbox_error. The token is never returned.
"""

from __future__ import absolute_import, division, print_function

__metaclass__ = type

import os
import sys

from ansible.plugins.action import ActionBase

_PLUGINS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _PLUGINS_DIR not in sys.path:
    sys.path.insert(0, _PLUGINS_DIR)

from vlan_lib.netbox import netbox_l2vpn_evpn, netbox_vlan_pick  # noqa: E402
from vlan_lib.netbox_api import Netbox as _Netbox, NetboxError  # noqa: E402
from vlan_lib.netbox_vni import route_target_decision  # noqa: E402
from vlan_lib.sot import resolve_vlan_source  # noqa: E402


class ActionModule(ActionBase):
    TRANSFERS_FILES = False
    _VALID_ARGS = frozenset((
        "provider", "overlay", "vlan_id", "data_center", "url", "token", "validate_certs", "timeout",
        "vlan_query", "ranges", "internal_tenants", "default_pool", "extra_used", "l2vpn_apps", "gateway_roles",
    ))

    def run(self, tmp=None, task_vars=None):
        result = super(ActionModule, self).run(tmp, task_vars)
        args = self._task.args
        unknown = sorted(set(args) - self._VALID_ARGS)
        if unknown:
            result.update(failed=True, msg="netbox_vlan_source: unknown arguments %s" % ", ".join(unknown))
            return result
        provider = str(args.get("provider") or "").strip().lower()
        overlay = args.get("overlay") if isinstance(args.get("overlay"), dict) else {}
        dc = str(args.get("data_center") or "").strip()
        fetched = {"status": "not_configured"}
        if provider == "netbox":
            if args.get("url") and args.get("token"):
                netbox = _Netbox(args.get("url"), args.get("token"), self._bool(args.get("validate_certs", False)),
                                 int(args.get("timeout") or 30))
                try:
                    fetched = self._fetch(netbox, args, overlay, dc)
                except NetboxError as exc:
                    fetched = {"status": "unreachable", "error": str(exc)}
        out = resolve_vlan_source(provider, overlay, fetched, dc, args.get("gateway_roles") or None)
        out.update(changed=False, netbox_status=fetched.get("status", ""), netbox_error=fetched.get("error", ""))
        result.update(out)
        return result

    @staticmethod
    def _bool(value):
        return str(value).strip().lower() in ("true", "yes", "1", "on")

    @staticmethod
    def _fetch(netbox, args, overlay, dc):
        vlan_id = int(args["vlan_id"])
        params = {"vid": vlan_id}
        params.update(args.get("vlan_query") or {})
        picked = netbox_vlan_pick({"results": netbox.all("ipam/vlans/", params)}, vlan_id, dc)
        if picked["problem"]:
            return {"status": "ambiguous", "error": picked["problem"]}
        vlan = picked["vlan"]
        if not vlan:
            return {"status": "missing"}

        prefixes = netbox.all("ipam/prefixes/", {"vlan_id": vlan["id"]})
        ip_addresses = []
        for prefix in prefixes:
            ip_addresses.extend(netbox.all("ipam/ip-addresses/", {"parent": prefix.get("prefix")}))

        # The route target: read only (reserve=False); the overlay's VNI, if any, is checked against it.
        rt_args = dict(args, record=overlay)
        route_target = route_target_decision(netbox, rt_args, reserve=False)

        l2vpn = {"found": False}
        for app in args.get("l2vpn_apps") or ["vpn", "ipam"]:
            terminations = netbox.request("%s/l2vpn-terminations/" % app, {"vlan_id": vlan["id"]}, missing_ok=True)
            if terminations is None:
                continue
            objects = []
            for term in terminations.get("results") or []:
                ref = term.get("l2vpn") if isinstance(term.get("l2vpn"), dict) else {}
                if ref.get("id") is not None:
                    full = netbox.request("%s/l2vpns/%s/" % (app, ref["id"]), missing_ok=True)
                    objects.append(full or ref)
            l2vpn = netbox_l2vpn_evpn(terminations, objects)
            if l2vpn.get("found"):
                evpn = [o for o in objects if str((o.get("type") or {}).get("value") if isinstance(o.get("type"), dict)
                                                  else o.get("type") or "").lower() in ("vxlan-evpn", "vxlan")]
                if evpn:
                    l2vpn.update(id=evpn[0].get("id"), last_updated=evpn[0].get("last_updated") or "")
            break
        return {"status": "found", "vlan": vlan, "prefixes": prefixes, "ip_addresses": ip_addresses,
                "route_target": route_target, "l2vpn": l2vpn}
