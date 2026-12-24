# -*- coding: utf-8 -*-
"""Human-review prune plan builders (trunk / SVI / VLAN only).

Static routes, BGP neighbors, and VRF teardown are parked: they are listed
under ``l3_review`` for operators, never as prune actions. Discovery never
applies deletes.
"""

import re

from ansible.errors import AnsibleFilterError

_L3_PARKED_NOTE = (
    "Parked: static routes, BGP neighbors, and VRF teardown are not prune "
    "candidates. Shown for human L3 review only. Automated prune apply is out "
    "of scope."
)

_DEFAULT_VRF_PARKED_NOTE = (
    "Parked: SVI VRF is default. Fabric default-route and iBGP must not be "
    "treated as VLAN prune candidates."
)


def normalize_prune_retain(retain):
    """Normalize service prune.retain into comparable sets."""
    retain = retain or {}
    if not isinstance(retain, dict):
        raise AnsibleFilterError(
            "normalize_prune_retain expects a dict, got %s" % type(retain)
        )

    vrfs = {str(item) for item in (retain.get("vrfs") or []) if item}
    interfaces = {str(item) for item in (retain.get("interfaces") or []) if item}
    neighbors = set()
    for item in retain.get("bgp_neighbors") or []:
        if not isinstance(item, dict):
            continue
        vrf = str(item.get("vrf") or "default")
        neighbor = str(item.get("neighbor") or "")
        if neighbor:
            neighbors.add((vrf, neighbor))
    static_names = {
        str(item) for item in (retain.get("static_route_names") or []) if item
    }
    return {
        "vrfs": vrfs,
        "interfaces": interfaces,
        "bgp_neighbors": neighbors,
        "static_route_names": static_names,
    }


def _prune_action(op, **fields):
    action = {"op": op, "human_required": True}
    action.update(fields)
    return action


def _os_family_from_inputs(hostname, per_vlan):
    for entry in per_vlan or []:
        if isinstance(entry, dict) and entry.get("os_family"):
            return str(entry.get("os_family")).lower()
    host = str(hostname or "").lower()
    if host.startswith("nxos"):
        return "nxos"
    if host.startswith("ios"):
        return "ios"
    return "eos"


def _trunk_remove_cli(interface, vlan_ids, os_family):
    vlan_list = ",".join(str(vid) for vid in vlan_ids)
    indent = "  " if os_family == "nxos" else "   "
    return "interface %s\n%sswitchport trunk allowed vlan remove %s" % (
        interface,
        indent,
        vlan_list,
    )


def _svi_remove_cli(vlan_id):
    return "no interface Vlan%s" % int(vlan_id)


def _vlan_remove_cli(vlan_id):
    return "no vlan %s" % int(vlan_id)


_DEFAULT_COMMIT_TIMER = "00:20:00"
_EOS_SESSION_NAME_MAX = 32


def _sanitize_session_name(vlan_ids):
    parts = ["prune"] + ["v%s" % int(vid) for vid in (vlan_ids or [])[:5]]
    name = "_".join(parts)
    name = re.sub(r"[^A-Za-z0-9_-]", "", name)
    return (name or "prune_vlan")[:_EOS_SESSION_NAME_MAX]


def _actions_config_body(actions):
    lines = []
    for action in actions or []:
        cli = (action.get("cli") or "").strip()
        if cli:
            lines.append(cli)
    return "\n".join(lines)


def prune_apply_commands(execution):
    """Commands an approved prune sends. EOS stops at ``commit timer``
    (``commit`` when ``commit_mode`` is ``now``).

    The confirming ``configure session <name> commit`` is not included. The
    operator commits the session on the switch before the timer expires, or
    lets the timer roll it back. NXOS is checkpointed and not saved.
    IOS returns no commands.
    """
    if not isinstance(execution, dict):
        raise AnsibleFilterError(
            "prune_apply_commands expects an execution dict, got %s" % type(execution)
        )
    platform = str(execution.get("platform") or "")
    body = []
    for line in str(execution.get("config_body") or "").splitlines():
        stripped = line.strip()
        if stripped and stripped != "!":
            body.append(line)
    if not body:
        return []
    if platform == "eos":
        commands = [
            execution.get("enter") or "",
            *body,
            execution.get("show_diffs") or "show session-config diffs",
            (execution.get("commit_cmd") or "commit") if execution.get("commit_mode") == "now"
            else execution.get("commit_timer_cmd") or "",
        ]
        return [command for command in commands if command]
    if platform == "nxos":
        commands = [
            execution.get("enter") or "",
            "configure terminal",
            *body,
            "end",
        ]
        return [command for command in commands if command]
    return []


_NXOS_CHECKPOINT_MAX = 31


def _with_run_suffix(base, run, limit):
    keep = max(limit - len(run) - 1, 1)
    return "%s_%s" % (base[:keep], run)


def prune_execution_for_run(execution, run_id):
    """Give one apply run its own EOS session / NX-OS checkpoint name.

    The names discovery writes (``prune_v<id>``) are the same on every run, so
    a retest of the same VLAN would hit the session or checkpoint the last run
    left on the switch (EOS keeps completed sessions; NX-OS refuses a
    checkpoint name that exists). *run_id* (letters and digits, e.g.
    ``261214153000``) is appended, the base name shortened to fit. Every field
    that carries the name (enter, confirm, abort, rollback, full_cli) follows.
    """
    if not isinstance(execution, dict):
        raise AnsibleFilterError(
            "prune_execution_for_run expects an execution dict, got %s" % type(execution)
        )
    result = dict(execution)
    run = re.sub(r"[^A-Za-z0-9]", "", str(run_id or ""))
    if not run:
        return result
    platform = str(result.get("platform") or "")
    full_cli = str(result.get("full_cli") or "")
    if platform == "eos":
        old = str(result.get("session_name") or "prune_vlan")
        name = _with_run_suffix(old, run, _EOS_SESSION_NAME_MAX)
        result.update(
            {
                "session_name": name,
                "enter": "configure session %s" % name,
                "confirm": "configure session %s commit" % name,
                "abort": "configure session %s abort" % name,
                "full_cli": full_cli.replace(
                    "configure session %s\n" % old, "configure session %s\n" % name, 1
                ),
                "run_id": run,
            }
        )
        if result.get("undo_session"):
            result["undo_session"] = _with_run_suffix(name, "undo", _EOS_SESSION_NAME_MAX)
    elif platform == "nxos":
        old = str(result.get("checkpoint") or "prune_vlan")
        name = _with_run_suffix(old, run, _NXOS_CHECKPOINT_MAX)
        result.update(
            {
                "checkpoint": name,
                "enter": "checkpoint %s" % name,
                "rollback": "rollback running-config checkpoint %s" % name,
                "full_cli": full_cli.replace("checkpoint %s\n" % old, "checkpoint %s\n" % name, 1),
                "run_id": run,
            }
        )
    return result


def prune_finalize_commands(record, action):
    """Commands that keep (``commit``) or undo (``rollback``) one applied prune.

    *record* is the apply record ``vlan_prune`` wrote for one plan. EOS:
    commit or abort the configure session still under its commit timer; a
    session committed at once (``commit_mode`` ``now``) is saved, or undone
    with its recorded inverse in a new session. NX-OS:
    save the running-config, or roll back to the checkpoint taken before the
    change. Returns ``[]`` when the record cannot be acted on (IOS, unknown).
    """
    if not isinstance(record, dict):
        raise AnsibleFilterError(
            "prune_finalize_commands expects a record dict, got %s" % type(record)
        )
    if action not in ("commit", "rollback"):
        raise AnsibleFilterError("prune action must be commit or rollback, got %r" % (action,))
    platform = str(record.get("platform") or "")
    if platform == "eos" and record.get("commit_mode") == "now" and record.get("undo_body"):
        # Committed when applied: keep saves it, undo applies the inverse.
        if action == "commit":
            return [record.get("save") or "copy running-config startup-config"]
        body = [line for line in str(record["undo_body"]).splitlines() if line.strip()]
        return ["configure session %s" % record.get("undo_session", "prune_undo"), *body, "commit"]
    if platform == "eos" and record.get("session_name"):
        verb = "commit" if action == "commit" else "abort"
        return ["configure session %s %s" % (record["session_name"], verb)]
    if platform == "nxos" and record.get("checkpoint"):
        if action == "commit":
            return [record.get("save") or "copy running-config startup-config"]
        return ["rollback running-config checkpoint %s" % record["checkpoint"]]
    return []


def eos_session_pending_commit(show_sessions, session_name):
    """Is *session_name* still waiting on its commit timer?

    *show_sessions* is ``show configuration sessions | json``. Returns
    ``{"pending": bool, "state": str}``; state ``absent`` when the switch no
    longer lists the session.
    """
    sessions = {}
    if isinstance(show_sessions, dict):
        sessions = show_sessions.get("sessions") or {}
    entry = sessions.get(session_name) if isinstance(sessions, dict) else None
    if not isinstance(entry, dict):
        return {"pending": False, "state": "absent"}
    state = str(entry.get("state") or "")
    compact = state.replace(" ", "").lower()
    return {"pending": "pendingcommit" in compact or "committimer" in compact, "state": state}


def _undo_cli(action, os_family):
    """The CLI that reverses one action, or None when it cannot be reversed.

    Only the MLS cutover's trunk prune and SVI shutdown have an exact inverse.
    """
    indent = "  " if os_family == "nxos" else "   "
    op = action.get("op")
    if op == "trunk_remove_vlans" and action.get("interface"):
        vlans = ",".join(str(int(vid)) for vid in action.get("vlans") or [])
        return "interface %s\n%sswitchport trunk allowed vlan add %s" % (action["interface"], indent, vlans)
    if op == "svi_shutdown" and action.get("vlan_id") is not None:
        return "interface Vlan%s\n%sno shutdown" % (int(action["vlan_id"]), indent)
    return None


def prune_undo_body(actions, os_family="eos"):
    """The config that reverses *actions*, in reverse order.

    Returns ``""`` when any action has no exact inverse (removing the SVI or
    the VLAN): such a change keeps the commit timer instead.
    """
    lines = []
    for action in reversed(actions or []):
        cli = _undo_cli(action, str(os_family or "eos").lower())
        if cli is None:
            return ""
        lines.append(cli)
    return "\n".join(lines)


def build_prune_execution(
    os_family, vlan_ids, actions, commit_timer=None, hostname="", name_suffix="", commit_mode="timer"
):
    """Build copy-paste execution text. Never applied by discovery.

    *name_suffix* tells two changes on the same switch apart (their EOS
    session or NX-OS checkpoint names would otherwise be the same).

    *commit_mode* (EOS only): ``timer`` (default) leaves the session under
    ``commit timer``: the switch rolls it back unless it is confirmed.
    ``now`` commits the session at once and records the exact inverse
    (``undo_body``), applied by a rollback in its own session. Used when the
    change must outlive steps of unknown length (the MLS cutover before the
    CloudVision push, which waits for the change control's approval). It
    needs every action to have an inverse; otherwise ``timer`` is kept.
    """
    timer = commit_timer or _DEFAULT_COMMIT_TIMER
    family = str(os_family or "eos").lower()
    vids = [int(vid) for vid in (vlan_ids or [])]
    session_name = _sanitize_session_name(vids)
    if name_suffix:
        suffix = re.sub(r"[^A-Za-z0-9_-]", "", "_%s" % name_suffix)
        session_name = session_name[: _EOS_SESSION_NAME_MAX - len(suffix)] + suffix
    config_body = _actions_config_body(actions)
    undo_body = prune_undo_body(actions, family) if commit_mode == "now" else ""
    if family == "eos" and undo_body:
        undo_session = session_name[: _EOS_SESSION_NAME_MAX - 5] + "_undo"
        full_cli = "configure session %s\n" % session_name
        if config_body:
            full_cli += config_body + "\n"
        full_cli += "!\nshow session-config diffs\ncommit\n"
        return {
            "platform": "eos",
            "commit_mode": "now",
            "session_name": session_name,
            "commit_timer": "",
            "enter": "configure session %s" % session_name,
            "show_diffs": "show session-config diffs",
            "commit_cmd": "commit",
            "undo_session": undo_session,
            "undo_body": undo_body,
            "save": "copy running-config startup-config",
            "config_body": config_body,
            "full_cli": full_cli,
            "notes": [
                "Committed at once, no commit timer: the change must stay through the push and the change control.",
                "Undo: the inverse config (undo_body) in session %s, committed." % undo_session,
                "This report does not apply the session.",
            ],
        }
    if family == "eos":
        full_cli = "configure session %s\n" % session_name
        if config_body:
            full_cli += config_body + "\n"
        full_cli += "!\nshow session-config diffs\ncommit timer %s\n" % timer
        return {
            "platform": "eos",
            "session_name": session_name,
            "commit_timer": timer,
            "enter": "configure session %s" % session_name,
            "show_diffs": "show session-config diffs",
            "commit_timer_cmd": "commit timer %s" % timer,
            # Committing the session again before the timer expires keeps it.
            "confirm": "configure session %s commit" % session_name,
            "abort": "configure session %s abort" % session_name,
            "config_body": config_body,
            "full_cli": full_cli,
            "notes": [
                "Paste the session, review diffs, then commit with the rollback timer.",
                "Confirm only after checks pass. If checks fail, wait: the timer rolls back.",
                "This report does not apply the session.",
            ],
        }
    if family == "nxos":
        checkpoint = session_name[:31]
        full_cli = "checkpoint %s\nconfigure terminal\n" % checkpoint
        if config_body:
            full_cli += config_body + "\n"
        full_cli += "end\n"
        return {
            "platform": "nxos",
            "checkpoint": checkpoint,
            "enter": "checkpoint %s" % checkpoint,
            "rollback": "rollback running-config checkpoint %s" % checkpoint,
            "save": "copy running-config startup-config",
            "config_body": config_body,
            "full_cli": full_cli,
            "notes": [
                "Create the checkpoint first so you can roll back.",
                "Save running-config only after verification.",
                "This report does not apply the config.",
            ],
        }
    return {
        "platform": family,
        "config_body": config_body,
        "full_cli": (config_body + "\n") if config_body else "",
        "notes": [
            "IOS prune is parked on main. Review and paste manually.",
            "This report does not apply the config.",
        ],
    }


def build_device_prune_plan(
    hostname,
    per_vlan,
    retain=None,
    static_routes=None,
    bgp_neighbors=None,
    vlan_ids=None,
    commit_timer=None,
):
    """Build a human-review prune candidate plan for one device (read-only).

    Actions are limited to trunk VLAN remove, SVI delete, and VLAN delete.
    Routing objects are parked in ``l3_review``.
    """
    if not isinstance(per_vlan, list):
        raise AnsibleFilterError(
            "build_device_prune_plan expects per_vlan list, got %s" % type(per_vlan)
        )

    retain_norm = normalize_prune_retain(retain)
    wanted = None
    if vlan_ids is not None:
        wanted = {str(vid) for vid in vlan_ids}

    os_family = _os_family_from_inputs(hostname, per_vlan)
    actions = []
    l3_review = []
    blocked = []
    svi_vrfs = set()
    vlan_id_list = []
    endpoint_ports = []
    svi_inventory = []

    for entry in per_vlan:
        if not isinstance(entry, dict):
            continue
        vlan_id = entry.get("vlan_id")
        if vlan_id is None:
            continue
        if wanted is not None and str(vlan_id) not in wanted:
            continue

        vlan_id_list.append(int(vlan_id))
        svi_vrf = entry.get("svi_vrf") or (entry.get("svi_details") or {}).get("vrf") or ""
        if svi_vrf:
            svi_vrfs.add(str(svi_vrf))

        compute_ports = entry.get("compute_ports")
        unknown_ports = entry.get("unknown_ports")
        if compute_ports is None and unknown_ports is None:
            endpoint_candidates = list(entry.get("access_ports") or [])
        else:
            endpoint_candidates = list(compute_ports or []) + list(unknown_ports or [])
        for iface in endpoint_candidates:
            if iface not in endpoint_ports:
                endpoint_ports.append(iface)

        details = entry.get("svi_details") or {}
        if entry.get("svi_present"):
            svi_inventory.append(
                {
                    "vlan_id": int(vlan_id),
                    "vrf": svi_vrf or "default",
                    "ip_addresses": details.get("ip_addresses") or [],
                    "virtual_router_addresses": details.get("virtual_router_addresses")
                    or [],
                    "hsrp_addresses": details.get("hsrp_addresses") or [],
                    "hsrp_groups": details.get("hsrp_groups") or [],
                    "description": details.get("description") or "",
                    "note": (
                        "Human must remove this SVI after endpoints have moved. "
                        "Deleting it drops the gateway."
                    ),
                }
            )

        prune_trunks = entry.get("switch_uplink_ports")
        if prune_trunks is None:
            prune_trunks = entry.get("trunk_ports") or []
        for iface in prune_trunks:
            actions.append(
                _prune_action(
                    "trunk_remove_vlans",
                    interface=iface,
                    vlans=[int(vlan_id)],
                    cli=_trunk_remove_cli(iface, [int(vlan_id)], os_family),
                    source="discovery",
                    confidence="high",
                )
            )

        if entry.get("svi_present"):
            actions.append(
                _prune_action(
                    "no_interface_vlan",
                    vlan_id=int(vlan_id),
                    vrf=svi_vrf or "",
                    cli=_svi_remove_cli(vlan_id),
                    source="discovery",
                    confidence="high",
                    note="Removes the SVI/gateway. Confirm overlay is live first.",
                )
            )

        if entry.get("vlan_present"):
            actions.append(
                _prune_action(
                    "no_vlan",
                    vlan_id=int(vlan_id),
                    cli=_vlan_remove_cli(vlan_id),
                    source="discovery",
                    confidence="high",
                    note="Last step after trunks and SVI are gone.",
                )
            )

    # Trunk removals first, then SVI, then VLAN. One action per interface and
    # VLAN: two VLANs on the same trunk are never merged into one
    # `remove 3039,3040` line, so each VLAN's change stays separate.
    trunk_pairs = set()
    svi_actions = []
    vlan_actions = []
    for action in actions:
        if action["op"] == "trunk_remove_vlans":
            for vid in action.get("vlans") or []:
                trunk_pairs.add((action["interface"], int(vid)))
        elif action["op"] == "no_interface_vlan":
            svi_actions.append(action)
        else:
            vlan_actions.append(action)

    trunk_actions = [
        _prune_action(
            "trunk_remove_vlans",
            interface=iface,
            vlans=[vid],
            cli=_trunk_remove_cli(iface, [vid], os_family),
            source="discovery",
            confidence="high",
        )
        for iface, vid in sorted(trunk_pairs)
    ]
    actions = trunk_actions + svi_actions + vlan_actions

    default_vrf_in_scope = "default" in svi_vrfs

    # Routing objects are only in scope when this device has an SVI for the
    # VLAN(s). Empty svi_vrfs means L2-only - do not attach fabric default-VRF
    # statics/iBGP as if they belonged to the VLAN.
    if svi_vrfs:
        for route in static_routes or []:
            vrf = str(route.get("vrf") or "default")
            if vrf not in svi_vrfs:
                continue
            action = _prune_action(
                "no_ip_route",
                vrf=vrf,
                prefix=route.get("prefix", ""),
                next_hop=route.get("next_hop", ""),
                name=route.get("name", ""),
                source="discovery",
                parked=True,
                note=_DEFAULT_VRF_PARKED_NOTE if vrf == "default" else _L3_PARKED_NOTE,
            )
            route_name = route.get("name") or ""
            if vrf in retain_norm["vrfs"] or (
                route_name and route_name in retain_norm["static_route_names"]
            ):
                action["reason"] = "matched prune.retain"
                blocked.append(action)
            else:
                l3_review.append(action)

        for neighbor in bgp_neighbors or []:
            vrf = str(neighbor.get("vrf") or "default")
            neighbor_ip = str(neighbor.get("neighbor") or "")
            if not neighbor_ip:
                continue
            if vrf not in svi_vrfs:
                continue
            action = _prune_action(
                "no_bgp_neighbor",
                vrf=vrf,
                neighbor=neighbor_ip,
                remote_as=neighbor.get("remote_as", ""),
                update_source=neighbor.get("update_source", ""),
                description=neighbor.get("description", ""),
                route_maps=neighbor.get("route_maps", []),
                source="discovery",
                parked=True,
                note=_DEFAULT_VRF_PARKED_NOTE if vrf == "default" else _L3_PARKED_NOTE,
            )
            if (vrf, neighbor_ip) in retain_norm["bgp_neighbors"] or vrf in retain_norm[
                "vrfs"
            ]:
                action["reason"] = "matched prune.retain"
                blocked.append(action)
            else:
                l3_review.append(action)

        for vrf in sorted(svi_vrfs):
            if vrf in ("", "default"):
                continue
            action = _prune_action(
                "no_vrf",
                name=vrf,
                source="discovery",
                parked=True,
                note=_L3_PARKED_NOTE,
            )
            if vrf in retain_norm["vrfs"]:
                action["reason"] = "matched prune.retain"
                blocked.append(action)
            else:
                l3_review.append(action)

    status = "candidate"
    if endpoint_ports:
        status = "blocked_by_compute_endpoints"
    elif not actions:
        status = "none"

    return {
        "hostname": hostname,
        "os_family": os_family,
        "vlan_ids": sorted(set(vlan_id_list)),
        "svi_vrfs": sorted(svi_vrfs),
        "endpoint_ports": endpoint_ports,
        "svi_inventory": svi_inventory,
        "actions": actions,
        "l3_review": l3_review,
        "blocked_by_retain": blocked,
        "retain": {
            "vrfs": sorted(retain_norm["vrfs"]),
            "bgp_neighbors": [
                {"vrf": vrf, "neighbor": neighbor}
                for vrf, neighbor in sorted(retain_norm["bgp_neighbors"])
            ],
            "interfaces": sorted(retain_norm["interfaces"]),
            "static_route_names": sorted(retain_norm["static_route_names"]),
        },
        "destructive": False,
        "human_required": True,
        "apply_automated": False,
        "status": status,
        "default_vrf_routing_parked": default_vrf_in_scope,
        "order": [
            "Rehome or shut compute endpoints (servers / IBM Z / Nutanix / UCS / HCI)",
            "Remove VLAN from switch-to-switch trunks (EOS session + commit timer)",
            "no interface Vlan<id> (gateway)",
            "no vlan <id>",
        ],
        "execution": build_prune_execution(
            os_family, vlan_id_list, actions, commit_timer, hostname
        ),
    }
