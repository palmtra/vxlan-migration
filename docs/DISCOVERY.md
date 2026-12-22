# Discovery: how the code fits together

A map of the discovery code for a reviewer. It covers where each part of a discovery report comes from, in the order the code runs. For how to run discovery, see [examples/discover-vlan.md](examples/discover-vlan.md). For the MOP input contract, see [MOP_INPUT.md](MOP_INPUT.md).

## Flow

```mermaid
flowchart LR
    PB[playbooks/core/discover_vlan.yml] --> G[gather.yml<br/>read every switch]
    G --> P[vlan_lib.parsers<br/>CLI text to facts]
    P --> B[build_reports.yml<br/>vlan_lib.reports]
    B --> L[labels.yml<br/>name, description, VRF]
    L --> W[write_reports.yml<br/>templates/]
    W --> M[mop_input.yml<br/>vlan_lib.mop]
    M --> I[write_run_index.yml<br/>run index + manifest]
```

Discovery is read-only. It never changes a switch.

## Ansible side: `roles/vlan_discovery/tasks/`

| File | Does |
|---|---|
| `main.yml` | Runs the phases below in order |
| `gather.yml` | Discovery profile per switch, endpoint tables (ARP refresh, bulk JSON), the per-OS gather tasks, the border-leaf BGP view |
| `gather_eos*.yml`, `gather_nxos*.yml` | The `show` commands per OS, split by topic: VLAN, trunks, topology, L3 context |
| `gather_endpoint_tables*.yml`, `refresh_endpoints.yml` | MAC, ARP and ND tables read on every switch at the same moments |
| `build_reports.yml` | One report per VLAN from the per-switch facts (`build_vlan_discovery_reports`) |
| `labels.yml` | VLAN name, previous-gateway description and gateway VRF: from discovery, else extra vars, else asked for |
| `write_reports.yml` | The report files, endpoint baseline, VLAN DB snippet, prune reports and per-device prune plans |
| `mop_input.yml` | The MOP input per VLAN |
| `write_run_index.yml` | The run index and a manifest (size, sha256) of every file written |

## Python side: `plugins/vlan_lib/`

The filters in `plugins/filter/vlan_filters.py` are thin wrappers around these modules.

| Module | Does |
|---|---|
| `parsers.py` | EOS and NX-OS CLI text (or JSON) to structured facts: VLANs, trunks, MAC/ARP/ND, SVIs, BGP, routes |
| `topology.py` | LLDP/CDP neighbors, port-channels, STP, VXLAN |
| `endpoints.py` | Endpoint tables: bulk JSON collection, IPv6 neighbors, samples, ARP refresh |
| `l2_domain.py` | Where each switch attaches to the VLAN after migration |
| `placement.py` | Per switch: participating, l2_attached, legacy_retained or prune; gateway assessment; deployment model |
| `reports.py` | `build_vlan_discovery_reports`: assembles one report per VLAN from the modules below, plus the exports |
| `report_endpoints.py` | Endpoint inventory and table (edge port per endpoint), gateway MAC change, collection and STP summaries |
| `report_l3.py` | SVIs, FHRP, BGP and static routes in the VLAN's VRF (L3 review, never prune actions) |
| `report_prune.py` | Link prunes by phase, the teardown gate while an SVI is still the gateway, idle ports |
| `report_findings.py` | Fabric readiness, findings, action items, the L3 VNI |
| `report_labels.py` | Name and VRF labels, and the proposed VLAN DB record |
| `prune.py` | Per-device prune plans and the CLI to apply them |
| `vni.py` | The VNI proposal from the data center's ranges |
| `mop.py` | MOP input: facts, findings and change steps |

`reports.py` re-exports every public builder of the `report_*` modules, so code that imports from `vlan_lib.reports` keeps working.

## Report files: `roles/vlan_discovery/templates/`

Every file is written under `reports/<dc>/<vlan_slug>/` with the run's timestamp.

| Template | File | Reader |
|---|---|---|
| `vlan_discovery_report.md.j2` | `<vlan>_discovery_<ts>.md` | Engineer, app owner |
| `vlan_discovery_report.json.j2` | `.json` (full analysis, raw output) | Tools, the LLM |
| `vlan_discovery_report.yaml.j2` | `.yml` (deployable model) | Config generation |
| `vlan_discovery_report.csv.j2` | `.csv` | Spreadsheet review |
| `vlan_endpoints.csv.j2` | `<vlan>_endpoints_<ts>.csv` | Before/after endpoint comparison |
| `vlan_db_snippet.yml.j2` | the starter VLAN record | Copied to `vars/vlans/<dc>/` |
| `vlan_prune_report.md.j2`, `.json.j2` | `<vlan>_prune_<ts>.*` | MLS cutover review |
| `run_index.md.j2` | `_runs/run_<ts>.md` | Index of the run |

The Markdown report groups its Action items by the finding's kind (`build_findings` in `report_findings.py`). The JSON keeps the flat `action_items` list, and the MOP input carries every finding with its kind, category, severity and ID.

## Checking a change

`make mock` and `make mock-omaha` run discovery end to end against canned CLI output (from the `test` branch). A change to the code above should leave their report files identical, apart from timestamps.
