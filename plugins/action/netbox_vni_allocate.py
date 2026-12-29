# -*- coding: utf-8 -*-
"""Action plugin: a VLAN's L2 VNI and route target from NetBox IPAM route targets.

Runs on the control node. Reads NetBox, decides with
``plugins/vlan_lib/netbox_rt.py``, and writes one route target only when
``reserve`` is true (the role asks for an approval word first).

Arguments:
  url, token, validate_certs (false), timeout (30)
  vlan_id, data_center, ranges (vni_ranges)
  record            the VLAN record (vni, l2_rt, tenant / ownership.tenant,
                    customer_type, name); may be empty for a VLAN not in the DB
  vlan_query        extra /ipam/vlans/ filters for this DC (group, site)
  internal_tenants  tenants that use the internal range (["0000001"])
  default_pool      pool without a tenant or customer_type (external)
  extra_used        VNIs taken outside NetBox (VLAN records, discovered maps)
  l2vpn_apps        where L2VPNs live (["vpn", "ipam"])
  reserve           true: create the route target when NetBox has none
  description_marker  text after the VLAN name in the description

Returns: vni, route_target, source (netbox | record | allocated | ""),
pool, pool_source, range, tenant, existing, reserved, would_reserve,
problems (stop the run), notes. The token is never returned.
"""

from __future__ import absolute_import, division, print_function

__metaclass__ = type

import os
import sys

from ansible.plugins.action import ActionBase

_PLUGINS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _PLUGINS_DIR not in sys.path:
    sys.path.insert(0, _PLUGINS_DIR)

from vlan_lib.netbox_api import Netbox as _Netbox, NetboxError  # noqa: E402
from vlan_lib.netbox_vni import route_target_decision  # noqa: E402


class ActionModule(ActionBase):
    TRANSFERS_FILES = False
    _VALID_ARGS = frozenset((
        "url", "token", "validate_certs", "timeout", "vlan_id", "data_center", "ranges", "record",
        "vlan_query", "internal_tenants", "default_pool", "extra_used", "l2vpn_apps", "reserve",
        "description_marker",
    ))

    def run(self, tmp=None, task_vars=None):
        result = super(ActionModule, self).run(tmp, task_vars)
        args = self._task.args
        unknown = sorted(set(args) - self._VALID_ARGS)
        if unknown:
            result.update(failed=True, msg="netbox_vni_allocate: unknown arguments %s" % ", ".join(unknown))
            return result
        netbox = _Netbox(
            args.get("url"), args.get("token"),
            self._bool(args.get("validate_certs", False)), int(args.get("timeout") or 30),
        )
        try:
            reserve = self._bool(args.get("reserve", False)) and not self._task.check_mode
            result.update(route_target_decision(netbox, args, reserve))
        except NetboxError as exc:
            result.update(failed=True, msg=str(exc))
        return result

    @staticmethod
    def _bool(value):
        return str(value).strip().lower() in ("true", "yes", "1", "on")
