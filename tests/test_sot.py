"""Source of truth: NetBox primary, git overlay (plugins/vlan_lib/sot.py).

One test per row of the failure table in docs/SOURCE_OF_TRUTH.md that the
resolver decides (the stage wiring is covered by tests/run_stages_mock.sh).
"""

import copy
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "plugins"))

from vlan_lib.sot import resolve_vlan_source, sot_fingerprint_diff  # noqa: E402

OVERLAY = {
    "id": 3040,
    "name": "APP",
    "action": "migrate",
    "service_type": "l3",
    "gateway_mode": "distributed_anycast",
    "gateway_leafs": ["leaf-01", "leaf-02"],
    "target_switches": ["leaf-01", "leaf-02"],
}


def _netbox(**overrides):
    nb = {
        "status": "found",
        "vlan": {"id": 501, "vid": 3040, "name": "APP", "status": {"value": "active"},
                 "tenant": {"id": 9, "name": "0000001"}, "last_updated": "2026-12-01T10:00:00Z"},
        "prefixes": [{"id": 71, "prefix": "10.101.26.0/24", "vrf": {"id": 3, "name": "v0000001b"},
                      "last_updated": "2026-12-01T10:00:00Z"}],
        "ip_addresses": [{"id": 88, "address": "10.101.26.1/24", "role": {"value": "anycast"},
                          "vrf": {"id": 3, "name": "v0000001b"}, "last_updated": "2026-12-01T10:00:00Z"}],
        "route_target": {"source": "netbox", "vni": 20040, "route_target": "20040:3040", "problems": [],
                         "existing": {"id": 640, "name": "20040:3040", "last_updated": "2026-12-01T10:00:00Z"}},
        "l2vpn": {"found": False},
    }
    nb.update(overrides)
    return nb


class ResolveNetboxTests(unittest.TestCase):
    def test_netbox_owns_identity_and_addressing(self):
        out = resolve_vlan_source("netbox", OVERLAY, _netbox(), "omaha")
        self.assertEqual(out["problems"], [])
        rec = out["record"]
        self.assertEqual((rec["vni"], rec["l2_rt"], rec["vrf"], rec["gateway"], rec["prefixes"], rec["tenant"]),
                         (20040, "20040:3040", "v0000001b", "10.101.26.1", ["10.101.26.0/24"], "0000001"))
        self.assertEqual(rec["gateway_leafs"], ["leaf-01", "leaf-02"])  # design stays in the overlay
        self.assertEqual(out["provenance"]["vni"], {"source": "netbox", "object": "ipam.route_target", "id": 640})
        self.assertEqual(out["provenance"]["gateway"]["object"], "ipam.ip_address")
        self.assertEqual(out["provenance"]["gateway_mode"], {"source": "git overlay"})
        self.assertEqual(rec["_sot"], "netbox")
        self.assertEqual(len(out["fingerprint"]["sha256"]), 64)

    def test_no_fallback_when_netbox_cannot_answer(self):
        for status in ("unreachable", "missing", "ambiguous", "not_configured"):
            out = resolve_vlan_source("netbox", OVERLAY, {"status": status, "error": "HTTP 503"}, "omaha")
            self.assertEqual(len(out["problems"]), 1, status)
            self.assertIn("There is no fallback to the git record", out["problems"][0])
            self.assertEqual(out["fingerprint"], {})

    def test_deprecated_vlan_stops(self):
        nb = _netbox()
        nb["vlan"]["status"] = {"value": "deprecated"}
        self.assertIn("deprecated", resolve_vlan_source("netbox", OVERLAY, nb)["problems"][0])

    def test_no_tenant_stops(self):
        nb = _netbox()
        nb["vlan"]["tenant"] = None
        self.assertTrue(any("no tenant" in p for p in resolve_vlan_source("netbox", OVERLAY, nb)["problems"]))

    def test_l3_without_prefix_or_gateway_stops(self):
        out = resolve_vlan_source("netbox", OVERLAY, _netbox(prefixes=[], ip_addresses=[]))
        self.assertTrue(any("no prefix assigned" in p for p in out["problems"]))
        out = resolve_vlan_source("netbox", OVERLAY, _netbox(ip_addresses=[]))
        self.assertTrue(any("no gateway IP" in p for p in out["problems"]))

    def test_l2_vlan_needs_no_gateway(self):
        overlay = dict(OVERLAY, service_type="l2")
        out = resolve_vlan_source("netbox", overlay, _netbox(ip_addresses=[]))
        self.assertEqual(out["problems"], [])
        self.assertNotIn("gateway", out["record"])

    def test_gateway_outside_the_prefix_stops(self):
        nb = _netbox()
        nb["ip_addresses"][0]["address"] = "10.9.9.1/24"
        out = resolve_vlan_source("netbox", OVERLAY, nb)
        self.assertTrue(any("is in none of VLAN 3040's prefixes" in p for p in out["problems"]))

    def test_gateway_picks_the_primary_prefix_and_flags_secondaries(self):
        nb = _netbox()
        nb["prefixes"].insert(0, {"id": 72, "prefix": "10.101.27.0/24", "vrf": {"name": "v0000001b"}})
        out = resolve_vlan_source("netbox", OVERLAY, nb)
        self.assertEqual(out["problems"], [])
        self.assertEqual(out["record"]["prefixes"], ["10.101.26.0/24"])
        self.assertEqual(out["record"]["secondary_prefixes"], ["10.101.27.0/24"])
        self.assertIn("not migrated", out["notes"][0])

    def test_several_prefixes_and_no_gateway_stops(self):
        nb = _netbox(ip_addresses=[])
        nb["prefixes"].append({"id": 72, "prefix": "10.101.27.0/24", "vrf": {"name": "v0000001b"}})
        out = resolve_vlan_source("netbox", OVERLAY, nb)
        self.assertTrue(any("2 IPv4 prefixes" in p for p in out["problems"]))

    def test_two_gateway_ips_stop(self):
        nb = _netbox()
        nb["ip_addresses"].append({"id": 89, "address": "10.101.26.254/24", "role": {"value": "vip"},
                                   "vrf": {"name": "v0000001b"}})
        self.assertTrue(any("2 gateway IPs" in p for p in resolve_vlan_source("netbox", OVERLAY, nb)["problems"]))

    def test_global_table_prefix_is_vrf_default(self):
        nb = _netbox()
        nb["prefixes"][0]["vrf"] = None
        nb["ip_addresses"][0]["vrf"] = None
        self.assertEqual(resolve_vlan_source("netbox", OVERLAY, nb)["record"]["vrf"], "default")

    def test_vni_not_reserved_in_netbox_stops(self):
        nb = _netbox(route_target={"source": "allocated", "vni": 20041, "route_target": "20041:3040",
                                   "reserved": False, "problems": []})
        out = resolve_vlan_source("netbox", OVERLAY, nb)
        self.assertTrue(any("reserve it first" in p for p in out["problems"]))
        self.assertNotIn("vni", out["record"])

    def test_vni_reserved_by_this_run_is_used(self):
        nb = _netbox(route_target={"source": "allocated", "vni": 20041, "route_target": "20041:3040",
                                   "reserved": True, "reserved_id": 700, "problems": []})
        out = resolve_vlan_source("netbox", OVERLAY, nb)
        self.assertEqual(out["problems"], [])
        self.assertEqual(out["record"]["vni"], 20041)

    def test_vni_only_in_the_overlay_stops(self):
        nb = _netbox(route_target={"source": "record", "vni": 20040, "route_target": "20040:3040", "problems": []})
        out = resolve_vlan_source("netbox", dict(OVERLAY, vni=20040), nb)
        self.assertTrue(any("NetBox holds no route target" in p for p in out["problems"]))

    def test_route_target_problems_pass_through(self):
        nb = _netbox(route_target={"source": "", "problems": ["VNI 30000 is outside omaha's ranges"]})
        self.assertIn("NetBox route target: VNI 30000 is outside omaha's ranges",
                      resolve_vlan_source("netbox", OVERLAY, nb)["problems"])

    def test_l2vpn_must_agree_with_the_route_target(self):
        nb = _netbox(l2vpn={"found": True, "id": 12, "name": "APP", "vni": 20099,
                            "import": ["20099:3040"], "export": ["20099:3040"], "problems": []})
        problems = resolve_vlan_source("netbox", OVERLAY, nb)["problems"]
        self.assertTrue(any("disagrees with itself on VLAN 3040's VNI" in p for p in problems))
        self.assertTrue(any("disagrees with itself on VLAN 3040's route target" in p for p in problems))
        nb["l2vpn"].update(vni=20040, **{"import": ["20040:3040"], "export": ["20040:3040"]})
        self.assertEqual(resolve_vlan_source("netbox", OVERLAY, nb)["problems"], [])

    def test_overlay_conflict_stops_and_a_repeat_warns(self):
        out = resolve_vlan_source("netbox", dict(OVERLAY, vrf="v0000999z", vni=20040), _netbox())
        self.assertTrue(any("vrf conflict" in p for p in out["problems"]))
        self.assertTrue(any("vni is in NetBox and the overlay" in w for w in out["warnings"]))
        self.assertEqual(out["record"]["vrf"], "v0000001b")  # NetBox's, never the overlay's

    def test_overlay_vrf_default_is_the_loaders_fill_not_a_claim(self):
        out = resolve_vlan_source("netbox", dict(OVERLAY, vrf="default"), _netbox())
        self.assertEqual((out["problems"], out["warnings"]), ([], []))
        self.assertEqual(out["record"]["vrf"], "v0000001b")

    def test_prefix_spelling_is_not_a_conflict(self):
        out = resolve_vlan_source("netbox", dict(OVERLAY, prefixes=["10.101.26.5/24"], gateway="10.101.26.1/24"),
                                  _netbox())
        self.assertEqual(out["problems"], [])
        self.assertEqual(len(out["warnings"]), 2)

    def test_overlay_field_netbox_lacks_stops(self):
        out = resolve_vlan_source("netbox", dict(OVERLAY, service_type="l2", gateway="10.101.26.1"),
                                  _netbox(ip_addresses=[]))
        self.assertTrue(any("NetBox has none" in p for p in out["problems"]))

    def test_name_mismatch_stops(self):
        out = resolve_vlan_source("netbox", dict(OVERLAY, name="OLD_APP"), _netbox())
        self.assertTrue(any("name: the overlay says 'OLD_APP'" in p for p in out["problems"]))

    def test_vlan_only_in_netbox_has_an_empty_overlay(self):
        out = resolve_vlan_source("netbox", {}, _netbox(ip_addresses=[]))
        self.assertEqual(out["record"]["id"], 3040)
        self.assertEqual(out["problems"], [])  # no service_type yet: the starter overlay asks for it

    def test_unknown_provider(self):
        self.assertIn("netbox or git", resolve_vlan_source("nb", OVERLAY)["problems"][0])


class ResolveGitTests(unittest.TestCase):
    def test_git_takes_the_record_as_is(self):
        rec = dict(OVERLAY, vni=20040, vrf="v0000001b")
        out = resolve_vlan_source("git", rec)
        self.assertEqual(out["record"], rec)
        self.assertEqual(out["provenance"]["vni"], {"source": "git"})
        self.assertEqual(out["problems"], [])

    def test_git_without_a_record_stops(self):
        self.assertIn("no VLAN record", resolve_vlan_source("git", {}, data_center="omaha")["problems"][0])


class FingerprintTests(unittest.TestCase):
    def test_nothing_changed(self):
        a = resolve_vlan_source("netbox", OVERLAY, _netbox())["fingerprint"]
        b = resolve_vlan_source("netbox", OVERLAY, _netbox())["fingerprint"]
        self.assertEqual(sot_fingerprint_diff(a, b), [])

    def test_value_change_is_named(self):
        a = resolve_vlan_source("netbox", OVERLAY, _netbox())["fingerprint"]
        nb = _netbox()
        nb["prefixes"][0]["vrf"] = {"name": "v0000002c"}
        nb["ip_addresses"][0]["vrf"] = {"name": "v0000002c"}
        nb["prefixes"][0]["last_updated"] = "2026-12-29T09:00:00Z"
        diff = sot_fingerprint_diff(a, resolve_vlan_source("netbox", OVERLAY, nb)["fingerprint"])
        self.assertIn('vrf: "v0000001b" at the plan, "v0000002c" now', diff)
        self.assertTrue(any("ipam.prefix 71 was edited" in line for line in diff))

    def test_replaced_object_is_named(self):
        a = resolve_vlan_source("netbox", OVERLAY, _netbox())["fingerprint"]
        nb = _netbox()
        nb["ip_addresses"][0]["id"] = 90
        diff = sot_fingerprint_diff(a, resolve_vlan_source("netbox", OVERLAY, nb)["fingerprint"])
        self.assertEqual(diff, ["NetBox ipam.ip_address 88 is gone", "NetBox ipam.ip_address 90 is new"])

    def test_reserved_then_read_is_not_a_change(self):
        reserved = _netbox(route_target={"source": "allocated", "vni": 20040, "route_target": "20040:3040",
                                         "reserved": True, "reserved_id": 640, "problems": []})
        a = resolve_vlan_source("netbox", OVERLAY, reserved)["fingerprint"]
        b = resolve_vlan_source("netbox", OVERLAY, _netbox())["fingerprint"]
        self.assertEqual(sot_fingerprint_diff(a, b), [])

    def test_provider_change_and_missing_plan(self):
        a = resolve_vlan_source("netbox", OVERLAY, _netbox())["fingerprint"]
        g = resolve_vlan_source("git", dict(OVERLAY, vni=1))["fingerprint"]
        self.assertIn("sot_provider changed from netbox to git", sot_fingerprint_diff(a, g)[0])
        self.assertIn("run playbooks/2_plan.yml first", sot_fingerprint_diff({}, a)[0])

    def test_git_record_change(self):
        a = resolve_vlan_source("git", dict(OVERLAY, vni=1))["fingerprint"]
        b = resolve_vlan_source("git", dict(OVERLAY, vni=2))["fingerprint"]
        self.assertEqual(sot_fingerprint_diff(a, b), ["The git VLAN record changed since the plan."])
        self.assertEqual(sot_fingerprint_diff(a, copy.deepcopy(a)), [])


if __name__ == "__main__":
    unittest.main()
