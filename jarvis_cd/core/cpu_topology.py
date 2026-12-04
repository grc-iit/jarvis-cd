"""The nodes' CPU topology: one source, the resource graph JARVIS places ranks from.

The graph's ``cpu`` section (``jarvis rg build`` reads it from sysfs on the
nodes) is the only topology that sizes anything: the submit plan's cores
block, ``jarvis sched info`` and any caller that turns cores into a
scheduler's CPUs. A graph without it is a typed unknown, with the reason and,
as evidence only, what the scheduler's own configuration reports
(``scheduler_reports``), so a person can confirm it into the graph. Scheduler
configuration is never used for sizing.
"""

from typing import Any, Dict, List, Optional

SCHEMA = "jarvis.cpu-topology.v1"
FIELDS = ("sockets_per_node", "cores_per_socket", "threads_per_core",
          "physical_cores_per_node", "cpus_per_node", "heterogeneous")
#: graph ``cpu.smallest`` key for each field (``heterogeneous`` is the section's)
_GRAPH_KEYS = {"sockets_per_node": "sockets", "cores_per_socket": "cores_per_socket",
               "threads_per_core": "threads_per_core",
               "physical_cores_per_node": "physical_cores", "cpus_per_node": "cpus"}
CONFIRM = "jarvis rg build"
EVIDENCE_NOTE = ("the scheduler's configuration, unconfirmed: never used for sizing; "
                 f"confirm the nodes' topology into the resource graph ({CONFIRM})")


def _graph() -> "tuple[Optional[str], Optional[Dict[str, Any]], Optional[str]]":
    """The graph's name, its ``cpu`` section, and why there is none."""
    from jarvis_cd.core.config import Jarvis

    try:
        jarvis = Jarvis.get_instance()
        own = jarvis.resource_graph_file
        site = getattr(jarvis, "site_graph_file", None)
    except Exception as error:
        return None, None, f"JARVIS cannot name its resource graph: {error}"
    name = str(site if site is not None else own)
    if not own.exists() and (site is None or not site.exists()):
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
    ``None``), labelled unconfirmed and never used.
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
    return found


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
