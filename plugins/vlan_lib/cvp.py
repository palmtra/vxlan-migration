# -*- coding: utf-8 -*-
"""CloudVision helpers for the configlet push and its change control.

The ``arista.cvp`` v3 modules run on the CloudVision inventory host (httpapi
connection; ``ansible_user: cvaas`` with a token for CVaaS, ``svc_account``
for on-prem). These functions shape their inputs and read their results:

- the container each target device already sits in (cv_device_v3 moves a
  device when ``parentContainerName`` differs, so it must be the current one);
- the task IDs that applying configlets creates;
- the change control that runs those tasks;
- the state of that change control while the playbook waits for it.
"""

import re

from ansible.errors import AnsibleFilterError

# Status values CloudVision reports for a change control (resource API).
_CC_STATUS = {
    "CHANGE_CONTROL_STATUS_COMPLETED": "completed",
    "CHANGE_CONTROL_STATUS_RUNNING": "running",
    "CHANGE_CONTROL_STATUS_SCHEDULED": "scheduled",
    "CHANGE_CONTROL_STATUS_NOT_STARTED": "not_started",
    "CHANGE_CONTROL_STATUS_UNSPECIFIED": "unknown",
}
# Containers CloudVision uses for a device that is streaming but not
# provisioned (Network Provisioning shows "Undefined"; some CVaaS views say
# "Unassigned"). Configlets cannot be applied to a device in one of these.
_UNPROVISIONED = {"undefined", "unassigned"}
# Placeholders cv_device_v3 returns instead of task IDs in check mode.
_NOT_TASKS = {"check_mode", "unsupported_in_check_mode"}


def _short(name):
    return str(name or "").split(".")[0].lower()


def _find_list(data, key):
    """The first list stored under *key* anywhere in *data*."""
    stack = [data]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            if isinstance(item.get(key), list):
                return item[key]
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)
    return []


def cvp_device_containers(facts_result, hostnames):
    """Map each target switch to its CloudVision device record.

    *facts_result* is a registered ``cv_facts_v3`` result (``facts:
    [devices]``). A switch matches on hostname, or on the short name of its
    FQDN. Returns ``{found: {host: {container, serial, fqdn}}, missing: [...],
    unassigned: [...]}``. *missing* lists every switch that cannot take
    configlets; *unassigned* is the subset CloudVision knows but has not placed
    in a container (fix in Network Provisioning, not in the inventory).
    """
    by_name = {}
    for device in _find_list(facts_result, "cvp_devices"):
        if not isinstance(device, dict):
            continue
        record = {
            "container": device.get("parentContainerName") or "",
            "serial": device.get("serialNumber") or "",
            "fqdn": device.get("fqdn") or "",
            "hostname": device.get("hostname") or "",
        }
        for name in (device.get("hostname"), device.get("fqdn")):
            if name:
                by_name.setdefault(_short(name), record)
    found = {}
    missing = []
    unassigned = []
    for host in hostnames or []:
        record = by_name.get(_short(host))
        if record and record["container"] and record["container"].strip().lower() not in _UNPROVISIONED:
            found[host] = record
        else:
            missing.append(host)
            if record:
                unassigned.append(host)
    return {"found": found, "missing": missing, "unassigned": unassigned}


def cvp_device_assignments(assignments, containers):
    """cv_device_v3 ``devices`` input: add configlets, keep each device where it is.

    *assignments* maps a switch to the configlet names it gets. *containers*
    is the ``found`` map from cvp_device_containers. Used with ``apply_mode:
    loose`` (configlets are added, none removed) and ``search_key: hostname``.

    With ``search_key: hostname``, arista.cvp's cv_device_v3 looks each
    device's ``fqdn`` field up among CloudVision's *hostnames*
    (DeviceTools.check_device_existence), so ``fqdn`` carries CloudVision's
    hostname exactly as CloudVision reports it, not the device's FQDN.
    """
    devices = []
    for host in sorted(assignments or {}):
        record = (containers or {}).get(host)
        if not record:
            raise AnsibleFilterError("No CloudVision container known for %s" % host)
        cv_hostname = record.get("hostname") or ""
        if not cv_hostname:
            raise AnsibleFilterError(
                "CloudVision reports no hostname for %s (fqdn %s); configlets are assigned by hostname"
                % (host, record.get("fqdn") or "none")
            )
        devices.append(
            {
                "fqdn": cv_hostname,
                "hostname": cv_hostname,
                "parentContainerName": record["container"],
                "configlets": list(assignments[host]),
            }
        )
    return devices


def cvp_task_ids(device_results):
    """Task IDs cv_device_v3 created (one registered result, or a list of them)."""
    results = list(device_results) if isinstance(device_results, list) else [device_results]
    ids = []
    for result in results:
        if isinstance(result, dict) and isinstance(result.get("results"), list):
            results.extend(result["results"])
            continue
        for task_id in _find_list(result, "taskIds"):
            text = str(task_id)
            if text and text not in _NOT_TASKS and text not in ids:
                ids.append(text)
    return ids


def _find_dict(data, key):
    """The first dict stored under *key* anywhere in *data*."""
    stack = [data]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            if isinstance(item.get(key), dict):
                return item[key]
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)
    return {}


def cvp_device_record(facts_result, hostname):
    """The CloudVision device record of *hostname* from a ``cv_facts_v3`` devices result.

    Matches on hostname, or the short name of its FQDN. Returns ``{}`` when
    CloudVision does not know the switch. The record carries ``configlets``
    (the names attached to the device itself) and, with ``verbose: long``,
    ``complianceCode`` (``0000`` when the running config matches the designed one).
    """
    want = _short(hostname)
    for device in _find_list(facts_result, "cvp_devices"):
        if not isinstance(device, dict):
            continue
        if want in (_short(device.get("hostname")), _short(device.get("fqdn"))):
            return device
    return {}


def cvp_switch_pending_tasks(facts_result, hostname):
    """IDs of the tasks still Pending for *hostname* in a ``cv_facts_v3`` tasks result.

    A configlet assigned to a switch that already has a pending task joins
    that task, so a change control built from it would carry the other change too.
    """
    want = _short(hostname)
    ids = []
    for key, task in _find_dict(facts_result, "cvp_tasks").items():
        if not isinstance(task, dict):
            continue
        if str(task.get("workOrderUserDefinedStatus") or "").lower() != "pending":
            continue
        details = task.get("workOrderDetails") or {}
        if _short(details.get("netElementHostName")) != want:
            continue
        task_id = str(task.get("workOrderId") or key)
        if task_id not in ids:
            ids.append(task_id)
    return sorted(ids, key=lambda t: (len(t), t))


def _one_line(text, limit=480):
    """Change-control text: CloudVision's schema takes a single line."""
    flat = re.sub(r"\s+", " ", str(text or "")).strip()
    return flat[:limit]


def cvp_change_control(name, notes, task_ids, stage="Configlet push", mode="parallel"):
    """cv_change_control_v3 ``change`` input that runs *task_ids* in one stage."""
    tasks = [str(t) for t in task_ids or [] if str(t)]
    if not tasks:
        raise AnsibleFilterError("A change control needs at least one task ID")
    return {
        "name": _one_line(name, 120),
        "notes": _one_line(notes),
        "activities": [{"task_id": task_id, "stage": stage} for task_id in tasks],
        "stages": [{"name": stage, "mode": mode}],
    }


def _find_value(data, key):
    stack = [data]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            if key in item and not isinstance(item[key], (dict, list)):
                return item[key]
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)
    return None


def cvp_change_control_state(show_result):
    """``{status, approved, error, done}`` from a ``cv_change_control_v3`` show.

    *status* is completed, failed, running, scheduled, not_started (created,
    not yet run), not_found or unknown. *done* is true for completed and
    failed: the wait can stop.
    """
    controls = _find_list(show_result, "change_controls")
    control = next((c for c in controls if c), None)
    if not control:
        return {"status": "not_found", "approved": False, "error": "", "done": False}
    raw = _find_value(control, "status") or ""
    error = _find_value(control, "error") or ""
    approve = control.get("value", control).get("approve") if isinstance(control, dict) else None
    approved = bool(approve.get("value")) if isinstance(approve, dict) else False
    status = _CC_STATUS.get(str(raw), "unknown")
    if error and str(error).strip():
        status = "failed"
    return {
        "status": status,
        "approved": approved,
        "error": str(error or "").strip(),
        "done": status in ("completed", "failed"),
    }


# --- Studios (arista.avd.cv_deploy) -----------------------------------------
# cv_deploy keeps ONE configlet per switch in Static Configuration Studio and
# overwrites it on every run. A leaf's configlet must therefore hold every
# VLAN migrated onto it, not only the VLAN of this run.


def _record_id(record):
    try:
        return int((record or {}).get("id"))
    except (TypeError, ValueError):
        return None


def cv_studio_leaf_vlans(records, current, hosts, exclude_current=False):
    """VLAN records that belong in each leaf's Studios configlet.

    *records* are the data center's VLAN records; *current* is this run's
    record (its NetBox VNI merged in); *hosts* are the leaves this run deploys.
    A leaf gets every record with ``deployed: true`` and ``action: migrate``
    that places config on it, plus *current* unless *exclude_current* (a
    rollback, which re-renders the leaf without that VLAN).

    Returns ``{leafs: {leaf: [record, ...] sorted by id}, problems: [...]}``.
    A problem is a deployed record that cannot be rendered from disk (no VNI),
    which would otherwise drop that VLAN from the leaf.
    """
    from vlan_lib.placement import vlan_config_hosts

    hosts = [str(h) for h in (hosts or [])]
    current_id = _record_id(current)
    leafs = {host: {} for host in hosts}
    problems = []
    for record in records or []:
        if not isinstance(record, dict) or record.get("_probe"):
            continue
        vid = _record_id(record)
        if vid is None or vid == current_id:
            continue
        if record.get("deployed") is not True or str(record.get("action") or "migrate") != "migrate":
            continue
        on = [h for h in vlan_config_hosts(record) if h in leafs]
        if not on:
            continue
        if not str(record.get("vni") or "").strip().isdigit():
            problems.append(
                "VLAN %s is deployed on %s but its record has no vni on disk: add it (evpn.l2.vni) "
                "or it would be removed from those leaves" % (vid, ", ".join(on))
            )
            continue
        for host in on:
            leafs[host][vid] = record
    if not exclude_current and current_id is not None:
        for host in vlan_config_hosts(current):
            if host in leafs:
                leafs[host][current_id] = current
    return {
        "leafs": {host: [by_id[k] for k in sorted(by_id)] for host, by_id in leafs.items()},
        "problems": problems,
    }


def cv_studio_structured_config(parts, hostname):
    """Merge per-VLAN AVD structured configs into one for *hostname*.

    hostname is not set: the switch keeps the one CloudVision already has.

    Each part has ``vlans`` (list) and ``eos_cli`` (text), as rendered by
    roles/avd_vxlan_config/templates/avd_structured_config.yml.j2.
    """
    vlans = []
    blocks = []
    for part in parts or []:
        if not isinstance(part, dict):
            continue
        vlans.extend(part.get("vlans") or [])
        text = str(part.get("eos_cli") or "").rstrip()
        if text:
            blocks.append(text)
    merged = {"vlans": sorted(vlans, key=lambda v: int(v.get("id", 0)))}
    if blocks:
        merged["eos_cli"] = "\n".join(blocks) + "\n"
    return merged
