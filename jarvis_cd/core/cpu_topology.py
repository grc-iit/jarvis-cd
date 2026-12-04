"""The nodes' CPU topology: one source, the resource graph JARVIS places ranks from.

The graph's ``cpu`` section (``jarvis rg build`` reads it from sysfs on the
nodes) is the only topology that sizes anything: the submit plan's cores
block, ``jarvis sched info`` and any caller that turns cores into a
scheduler's CPUs. A graph without it is a typed unknown, with the reason and,
as evidence only, what the scheduler's own configuration reports
(``scheduler_reports``). That evidence is also recorded as a ``cpu``
proposal from ``scheduler_config``, so a person can confirm it into the graph
(``jarvis rg confirm cpu``); until then scheduler configuration is never used
for sizing.
"""

from typing import Any, Dict, List, Optional

SCHEMA = "jarvis.cpu-topology.v1"
FIELDS = ("sockets_per_node", "cores_per_socket", "threads_per_core",
          "physical_cores_per_node", "cpus_per_node", "heterogeneous")
#: graph ``cpu.smallest`` key for each field (``heterogeneous`` is the section's)
_GRAPH_KEYS = {"sockets_per_node": "sockets", "cores_per_socket": "cores_per_socket",
               "threads_per_core": "threads_per_core",
               "physical_cores_per_node": "physical_cores", "cpus_per_node": "cpus"}
CONFIRM = "jarvis rg confirm cpu"
EVIDENCE_NOTE = ("the scheduler's configuration, unconfirmed: never used for sizing; "
                 f"it is recorded as a cpu proposal: confirm it into the resource graph "
                 f"({CONFIRM}), or collect the nodes' own (jarvis rg build)")


def _graph() -> "tuple[Optional[str], Optional[Dict[str, Any]], Optional[str]]":
    """The graph's name, its ``cpu`` section, and why there is none."""
    from jarvis_cd.core.config import Jarvis

    try:
        jarvis = Jarvis.get_instance()
        path = jarvis.resource_graph_file
    except Exception as error:
        return None, None, f"JARVIS cannot name its resource graph: {error}"
    name = str(path)
    if not path.exists():
        return name, None, f"there is no resource graph at {name}"
    try:
        loaded = jarvis.load_resource_graph()
    except Exception as error:
        return name, None, f"cannot read the resource graph {name}: {error}"
    cpu = loaded.get("cpu") if isinstance(loaded, dict) else None
    if not isinstance(cpu, dict):
        return name, None, f"the resource graph {name} has no cpu section ({CONFIRM})"
    return name, cpu, None


def _count(value: Any) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        return None
    return value


def cpu_topology(partition: Optional[str] = None, *,
                 evidence: bool = True) -> Dict[str, Any]:
    """``jarvis.cpu-topology.v1``: the nodes' topology from the resource graph.

    ``source`` is ``resource_graph.cpu`` when the graph has the section, else
    ``None`` with ``unknown`` saying why. The fields are the graph's smallest
    node (``heterogeneous`` when the nodes differ), so sizing from them fits
    every node. A graph that names no ``threads_per_core`` is unknown too.
    With ``evidence`` an unknown carries ``scheduler_reports``: the
    scheduler's configuration for ``partition`` (every partition when
    ``None``), labelled unconfirmed and never used; it is also recorded as
    a ``cpu`` proposal (best effort), named by ``proposal``.
    """
    graph, cpu, unknown = _graph()
    found: Dict[str, Any] = {"schema_version": SCHEMA, "source": None, "graph": graph,
                             **dict.fromkeys(FIELDS), "unknown": unknown,
                             "scheduler_reports": None}
    if cpu is not None:
        smallest = cpu.get("smallest") if isinstance(cpu.get("smallest"), dict) else {}
        for key, graph_key in _GRAPH_KEYS.items():
            found[key] = _count(smallest.get(graph_key))
        if isinstance(cpu.get("heterogeneous"), bool):
            found["heterogeneous"] = cpu["heterogeneous"]
        if found["threads_per_core"] is None:
            found["unknown"] = f"the resource graph {graph} names no threads_per_core"
        else:
            found["source"] = "resource_graph.cpu"
    if found["unknown"] is not None and evidence:
        found["scheduler_reports"] = scheduler_reports(partition)
        proposal = _propose(cpu, found["scheduler_reports"])
        if proposal is not None:
            found["proposal"] = proposal
    return found


def proposal_value(reports: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The scheduler's reports shaped like the graph's ``cpu`` section.

    ``smallest`` holds each field's minimum over the reported partitions
    (``cpus`` = physical cores times threads per core when both are known);
    ``heterogeneous`` when the partitions differ or one of them does.
    """
    partitions = [item for item in reports.get("partitions") or [] if isinstance(item, dict)]
    if not partitions:
        return None
    keys = {"sockets": "sockets_per_node", "cores_per_socket": "cores_per_socket",
            "threads_per_core": "threads_per_core",
            "physical_cores": "physical_cores_per_node"}
    smallest: Dict[str, Any] = {}
    for graph_key, report_key in keys.items():
        known = [item[report_key] for item in partitions
                 if _count(item.get(report_key)) is not None]
        smallest[graph_key] = min(known) if known else None
    cores, threads = smallest["physical_cores"], smallest["threads_per_core"]
    smallest["cpus"] = cores * threads if cores and threads else None
    shapes = {tuple(item.get(key) for key in keys.values()) for item in partitions}
    heterogeneous = len(shapes) > 1 or any(item.get("heterogeneous") for item in partitions)
    return {"smallest": {key: smallest[key] for key in
                         ("physical_cores", "threads_per_core", "cpus", "sockets",
                          "cores_per_socket")},
            "heterogeneous": bool(heterogeneous)}


def _propose(cpu: Optional[Dict[str, Any]],
             reports: Optional[Dict[str, Any]]) -> Optional[str]:
    """Record the scheduler's reports as a ``cpu`` proposal; never raises."""
    try:
        if not reports:
            return None
        value = proposal_value(reports)
        if value is None:
            return None
        from jarvis_cd.core import graph_proposals

        path = graph_proposals.record(
            "cpu", value, "scheduler_config",
            why=graph_proposals.gap_reason("cpu", cpu, value),
            reasons=["cpu_missing" if cpu is None else "cpu_threads_per_core_unknown"],
            detail={"command": reports.get("command"),
                    "partitions": reports.get("partitions")},
        )
        return str(path)
    except Exception:
        return None


def scheduler_reports(partition: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """What the scheduler's configuration says of the nodes' topology, as evidence only.

    Slurm's ``sinfo`` ``%X|%Y|%Z`` per partition (the smallest node of each,
    ``heterogeneous`` when its nodes differ); ``None`` on another scheduler or
    when sinfo does not answer.
    """
    import shutil

    if not shutil.which("sinfo"):
        return None
    from jarvis_cd.core.queues import run_query

    command = ["sinfo", "--noheader", "--format=%P|%X|%Y|%Z"]
    listing, _diagnostic = run_query(command)
    if listing is None or listing.returncode != 0:
        return None
    merged: Dict[str, Dict[str, Any]] = {}
    for raw_line in listing.stdout.splitlines():
        fields = [field.strip() for field in raw_line.split("|")]
        if len(fields) != 4 or not fields[0]:
            continue
        name = fields[0].rstrip("*")
        if partition and name != partition:
            continue
        line = {key: _count(int(text.rstrip("+"))) if text.rstrip("+").isdigit() else None
                for key, text in zip(("sockets_per_node", "cores_per_socket",
                                      "threads_per_core"), fields[1:])}
        sockets, cores = line["sockets_per_node"], line["cores_per_socket"]
        line["physical_cores_per_node"] = sockets * cores if sockets and cores else None
        entry = merged.get(name)
        if entry is None:
            merged[name] = {"partition": name, **line, "heterogeneous": False}
            continue
        for key, value in line.items():
            if value != entry[key]:
                entry["heterogeneous"] = True
            known = [item for item in (entry[key], value) if item is not None]
            entry[key] = min(known) if known else None
    partitions: List[Dict[str, Any]] = list(merged.values())
    if not partitions:
        return None
    return {"what": EVIDENCE_NOTE, "command": " ".join(command), "confirmed": False,
            "partitions": partitions}
