"""Ranks per node for an MPI launch inside a scheduler allocation.

Inside an allocation the scheduler's task geometry says how many ranks each
node may run:

* Slurm: ``SLURM_NTASKS_PER_NODE``, else ``SLURM_TASKS_PER_NODE`` paired
  with ``SLURM_JOB_NODELIST`` (only when the job asked for tasks, i.e.
  ``SLURM_NTASKS``/``SLURM_NPROCS`` or ``SLURM_NTASKS_PER_NODE`` is set);
* PBS: one ``PBS_NODEFILE`` line per MPI slot (else ``PBS_NUM_PPN``);
* LSF: ``LSB_MCPU_HOSTS`` (``host slots host slots ...``).

A package's ``ppn`` is never changed: a launch whose ``ppn`` cannot place
its ranks on its hosts, or exceeds the tasks per node granted, is refused
with the numbers (:func:`resolve_ppn`). Outside an allocation nothing is
checked.
"""

from __future__ import annotations

import math
import os
import re
from typing import Any, Dict, List, Mapping, Optional

PLACEMENT_SCHEMA = "jarvis.launch-placement.v1"

_ALLOCATION_IDS = (
    ("slurm", "SLURM_JOB_ID"),
    ("pbs", "PBS_JOBID"),
    ("lsf", "LSB_JOBID"),
    ("flux", "FLUX_JOB_ID"),
)


def _short(host: str) -> str:
    return str(host).split(".", 1)[0]


def _split_top(text: str) -> List[str]:
    parts, depth, current = [], 0, ""
    for char in text:
        if char == "[":
            depth += 1
        elif char == "]":
            depth -= 1
        if char == "," and depth == 0:
            parts.append(current)
            current = ""
        else:
            current += char
    if current:
        parts.append(current)
    return [part.strip() for part in parts if part.strip()]


def expand_nodelist(nodelist: str) -> List[str]:
    """Expand a Slurm hostlist (``node[01-03,07],login``) like scontrol."""
    hosts: List[str] = []
    for item in _split_top(nodelist or ""):
        match = re.match(r"^([^\[]*)\[([^\]]+)\](.*)$", item)
        if not match:
            hosts.append(item)
            continue
        prefix, ranges, rest = match.groups()
        for chunk in ranges.split(","):
            if "-" in chunk:
                low, high = chunk.split("-", 1)
                width = len(low)
                for number in range(int(low), int(high) + 1):
                    hosts.extend(expand_nodelist(f"{prefix}{number:0{width}d}{rest}"))
            else:
                hosts.extend(expand_nodelist(f"{prefix}{chunk}{rest}"))
    return hosts


def _expand_tasks_per_node(value: str) -> List[int]:
    """``2(x3),1`` -> ``[2, 2, 2, 1]``."""
    counts: List[int] = []
    for item in (value or "").split(","):
        match = re.fullmatch(r"\s*(\d+)(?:\(x(\d+)\))?\s*", item)
        if not match:
            return []
        counts.extend([int(match.group(1))] * int(match.group(2) or 1))
    return counts


def allocation(environ: Mapping[str, str]) -> Optional[Dict[str, str]]:
    """The scheduler allocation this process runs in, if any."""
    for scheduler, variable in _ALLOCATION_IDS:
        if environ.get(variable):
            return {"scheduler": scheduler, "job_id": environ[variable]}
    return None


def task_geometry(environ: Mapping[str, str]) -> Optional[Dict[str, Any]]:
    """Tasks per node the scheduler granted, or None when the job set none."""
    if environ.get("SLURM_JOB_ID"):
        asked = any(
            environ.get(name)
            for name in ("SLURM_NTASKS_PER_NODE", "SLURM_NTASKS", "SLURM_NPROCS")
        )
        if not asked:
            return None
        uniform = environ.get("SLURM_NTASKS_PER_NODE", "")
        if uniform.isdigit() and int(uniform) > 0:
            return {"scheduler": "slurm", "variable": "SLURM_NTASKS_PER_NODE",
                    "value": uniform, "uniform": int(uniform), "per_host": None}
        raw = environ.get("SLURM_TASKS_PER_NODE", "")
        counts = _expand_tasks_per_node(raw)
        if not counts:
            return None
        hosts = expand_nodelist(environ.get("SLURM_JOB_NODELIST", ""))
        per_host = (
            {_short(h): c for h, c in zip(hosts, counts)}
            if len(hosts) == len(counts) else None
        )
        return {"scheduler": "slurm", "variable": "SLURM_TASKS_PER_NODE",
                "value": raw,
                "uniform": counts[0] if len(set(counts)) == 1 else None,
                "per_host": per_host, "min": min(counts)}
    if environ.get("PBS_JOBID"):
        nodefile = environ.get("PBS_NODEFILE")
        if nodefile:
            try:
                with open(nodefile, encoding="utf-8") as stream:
                    lines = [_short(line.strip()) for line in stream if line.strip()]
            except OSError:
                lines = []
            if lines:
                per_host: Dict[str, int] = {}
                for host in lines:
                    per_host[host] = per_host.get(host, 0) + 1
                counts = list(per_host.values())
                return {"scheduler": "pbs", "variable": "PBS_NODEFILE",
                        "value": nodefile,
                        "uniform": counts[0] if len(set(counts)) == 1 else None,
                        "per_host": per_host, "min": min(counts)}
        ppn = environ.get("PBS_NUM_PPN", "")
        if ppn.isdigit() and int(ppn) > 0:
            return {"scheduler": "pbs", "variable": "PBS_NUM_PPN", "value": ppn,
                    "uniform": int(ppn), "per_host": None}
        return None
    if environ.get("LSB_JOBID"):
        tokens = (environ.get("LSB_MCPU_HOSTS") or "").split()
        if tokens and len(tokens) % 2 == 0 and all(t.isdigit() for t in tokens[1::2]):
            per_host = {}
            for host, slots in zip(tokens[::2], tokens[1::2]):
                per_host[_short(host)] = per_host.get(_short(host), 0) + int(slots)
            counts = list(per_host.values())
            return {"scheduler": "lsf", "variable": "LSB_MCPU_HOSTS",
                    "value": environ["LSB_MCPU_HOSTS"],
                    "uniform": counts[0] if len(set(counts)) == 1 else None,
                    "per_host": per_host, "min": min(counts)}
    return None


def _geometry_bound(geometry: Mapping[str, Any], hosts: List[str]) -> int:
    """Smallest task count among the launch hosts (a host_slice may differ)."""
    if geometry.get("uniform"):
        return int(geometry["uniform"])
    per_host = geometry.get("per_host") or {}
    counts = []
    for host in hosts:
        short = _short(host)
        if short in per_host:
            counts.append(per_host[short])
            continue
        # A hostfile suffix (e.g. node1-40g) still names node1.
        owners = [name for name in per_host if short.startswith(name)]
        if owners:
            counts.append(per_host[max(owners, key=len)])
    if counts:
        return min(counts)
    return int(geometry.get("min") or 1)


def _online_cpus(root: str) -> List[int]:
    """The CPU ids in ``<root>/online`` (e.g. ``0-39``), empty when unreadable."""
    try:
        with open(os.path.join(root, "online"), encoding="utf-8") as stream:
            text = stream.read().strip()
    except OSError:
        return []
    cpus: List[int] = []
    for part in text.split(","):
        start, _, end = part.partition("-")
        if start.isdigit() and (not end or end.isdigit()):
            cpus.extend(range(int(start), int(end or start) + 1))
    return cpus


def cpu_topology(root: str = "/sys/devices/system/cpu") -> Optional[Dict[str, Any]]:
    """This node's CPU topology as the kernel reports it (``/sys`` topology).

    ``cpus`` are hardware threads; ``physical_cores`` counts each core once
    (distinct ``(physical_package_id, core_id)``). None when unreadable.
    """
    cores: Dict[tuple, int] = {}
    sockets = set()
    cpus = _online_cpus(root)
    for cpu in cpus:
        base = os.path.join(root, f"cpu{cpu}", "topology")
        try:
            with open(os.path.join(base, "core_id"), encoding="utf-8") as stream:
                core = stream.read().strip()
            with open(os.path.join(base, "physical_package_id"), encoding="utf-8") as stream:
                package = stream.read().strip()
        except OSError:
            return None
        sockets.add(package)
        cores[(package, core)] = cores.get((package, core), 0) + 1
    if not cores:
        return None
    return {
        "cpus": len(cpus),
        "sockets": len(sockets),
        "physical_cores": len(cores),
        "cores_per_socket": len(cores) // max(1, len(sockets)),
        "threads_per_core": max(cores.values()),
        "source": "sysfs",
    }


def node_threads_per_core(root: str = "/sys/devices/system/cpu") -> Dict[str, Any]:
    """Hardware threads per physical core on this node (1 when unknown)."""
    topology = cpu_topology(root)
    if topology is None:
        return {"value": 1, "source": "unknown"}
    return {"value": int(topology["threads_per_core"]), "source": "sysfs"}


def node_cores_per_package(root: str = "/sys/devices/system/cpu") -> Optional[int]:
    """Physical cores per CPU package (socket) on this node (None when unknown)."""
    topology = cpu_topology(root)
    return int(topology["cores_per_socket"]) if topology else None


def resolve_ppn(
    nprocs: Optional[int],
    ppn: Optional[int],
    hosts: List[str],
    environ: Mapping[str, str],
) -> tuple[Optional[int], Optional[Dict[str, Any]]]:
    """Return ``(ppn, placement record)`` for one launch, or refuse one that does not fit.

    A package's ``ppn`` is never changed. Inside an allocation it must place
    every rank on the launch hosts (``ppn * hosts >= nprocs``) and stay within
    the tasks per node the scheduler granted; with no ``ppn`` the ranks are
    spread evenly, ``ceil(nprocs / hosts)``, which must fit the grant too. A
    launch that does not fit raises :class:`JarvisIssueError`
    (``launch_does_not_fit``) with the numbers. The record is None outside an
    allocation, where the package's ``ppn`` goes to the launcher as it is.
    """
    job = allocation(environ)
    if job is None:
        return ppn, None
    n_hosts = max(1, len(hosts))
    total = int(nprocs) if isinstance(nprocs, int) and nprocs > 0 else None
    geometry = task_geometry(environ)
    bound = _geometry_bound(geometry, hosts) if geometry is not None else None
    resolved = ppn if ppn is not None else (math.ceil(total / n_hosts) if total else None)
    problem = None
    if ppn is not None and total and ppn * n_hosts < total:
        problem = (f"{total} ranks at ppn {ppn} on {n_hosts} host(s) place only "
                   f"{ppn * n_hosts}")
    elif bound is not None and resolved is not None and resolved > bound:
        problem = (f"{total} ranks on {n_hosts} host(s) at {resolved} per node exceed the "
                   f"{bound} tasks per node the allocation granted")
    if problem:
        from jarvis_cd.core.issues import JarvisIssueError, make_jarvis_issue

        raise JarvisIssueError([make_jarvis_issue(
            kind="launch_does_not_fit", subject=f"{job['scheduler']} job {job['job_id']}",
            message=problem, field="ppn",
            details={"nprocs": total, "ppn": ppn, "hosts": list(hosts), "granted": bound},
            remedy="give the package hosts for nprocs / ppn (host_slice or scheduler.nodes), "
                   "or change nprocs or ppn")])
    return resolved, {
        "schema_version": PLACEMENT_SCHEMA,
        "scheduler": job["scheduler"],
        "job_id": job["job_id"],
        "nprocs": nprocs,
        "hosts": n_hosts,
        "ppn_requested": ppn,
        "ppn": resolved,
        "granted": bound,
        "geometry": geometry,
        "source": "package" if ppn is not None else "even_spread",
    }


#: the thread-count variables a launch sets per rank (OpenMP, OpenBLAS, MKL)
THREAD_VARIABLES = ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS")


def _expand_counts_per_host(value: str, environ: Mapping[str, str]) -> Optional[Dict[str, int]]:
    counts = _expand_tasks_per_node(value)
    hosts = expand_nodelist(environ.get("SLURM_JOB_NODELIST", ""))
    if not counts or len(hosts) != len(counts):
        return None
    return {_short(h): c for h, c in zip(hosts, counts)}


def allocation_cpus(
    environ: Mapping[str, str], hosts: List[str]
) -> Optional[Dict[str, Any]]:
    """CPUs per rank (``SLURM_CPUS_PER_TASK``) or per node the allocation gives.

    Slurm: ``SLURM_CPUS_PER_TASK`` when the job asked for it, else
    ``SLURM_JOB_CPUS_PER_NODE`` paired with ``SLURM_JOB_NODELIST`` (the
    smallest count among the launch hosts). Otherwise the CPUs this process
    may run on (its affinity), as the launch host's share.
    """
    per_task = environ.get("SLURM_CPUS_PER_TASK", "")
    if environ.get("SLURM_JOB_ID") and per_task.isdigit() and int(per_task) > 0:
        return {"per_rank": int(per_task), "source": "SLURM_CPUS_PER_TASK",
                "value": per_task}
    raw = environ.get("SLURM_JOB_CPUS_PER_NODE", "")
    if environ.get("SLURM_JOB_ID") and raw:
        per_host = _expand_counts_per_host(raw, environ)
        if per_host:
            bound = _geometry_bound({"per_host": per_host, "min": min(per_host.values())},
                                    hosts)
            return {"per_node": bound, "source": "SLURM_JOB_CPUS_PER_NODE", "value": raw}
        counts = _expand_tasks_per_node(raw)
        if counts:
            return {"per_node": min(counts), "source": "SLURM_JOB_CPUS_PER_NODE",
                    "value": raw}
    try:
        cpus = len(os.sched_getaffinity(0))
    except (AttributeError, OSError):
        cpus = os.cpu_count() or 0
    if cpus > 0:
        return {"per_node": cpus, "source": "launcher_affinity", "value": str(cpus)}
    return None


def rank_threads(
    nprocs: Optional[int],
    ppn: Optional[int],
    hosts: List[str],
    rank_env: Dict[str, Any],
    environ: Mapping[str, str],
) -> Optional[Dict[str, Any]]:
    """Set each rank's thread counts to the physical cores the allocation gives it.

    Inside an allocation, ``OMP_NUM_THREADS``, ``OPENBLAS_NUM_THREADS`` and
    ``MKL_NUM_THREADS`` go into ``rank_env`` as the allocation's CPUs per
    rank (``SLURM_CPUS_PER_TASK``, else CPUs per node divided by the ranks
    per node: ``ppn``, else ``ceil(nprocs / hosts)``) divided by the node's
    hardware threads per core, at least 1: one thread per whole core. A value
    already in the rank env (the package's or pipeline's env) is kept; one
    set in the launcher's environment is kept and forwarded to every rank.
    ``JARVIS_MPI_THREADS=off`` (rank env or environment) sets nothing.
    Returns the record of what was set and why (None outside an allocation).
    """
    job = allocation(environ)
    if job is None:
        return None
    switch = str(rank_env.get("JARVIS_MPI_THREADS") or environ.get("JARVIS_MPI_THREADS")
                 or "").strip().lower()
    record: Dict[str, Any] = {"schema_version": "jarvis.launch-threads.v1"}
    if switch in {"off", "0", "false", "no"}:
        record.update(disabled=True, reason="JARVIS_MPI_THREADS=off")
        return record
    n_hosts = max(1, len(hosts))
    if ppn:
        ranks_per_node = int(ppn)
    elif isinstance(nprocs, int) and nprocs > 0:
        ranks_per_node = math.ceil(nprocs / n_hosts)
    else:
        ranks_per_node = 1
    cpus = allocation_cpus(environ, hosts)
    per_core = node_threads_per_core()
    threads: Optional[int] = None
    cpus_per_rank: Optional[int] = None
    if cpus is not None:
        if "per_rank" in cpus:
            cpus_per_rank = int(cpus["per_rank"])
        else:
            cpus_per_rank = int(cpus["per_node"]) // max(1, ranks_per_node)
        threads = max(1, cpus_per_rank // max(1, int(per_core["value"])))
    record.update(ranks_per_node=ranks_per_node, cpus=cpus, cpus_per_rank=cpus_per_rank,
                  threads_per_core=per_core, threads_per_rank=threads, set={}, kept={})
    for name in THREAD_VARIABLES:
        if rank_env.get(name) not in (None, ""):
            record["kept"][name] = {"value": str(rank_env[name]), "from": "rank_env"}
        elif environ.get(name):
            rank_env[name] = environ[name]
            record["kept"][name] = {"value": environ[name], "from": "environment"}
        elif threads is not None:
            rank_env[name] = str(threads)
            record["set"][name] = str(threads)
    record["override"] = ("set the variable in the package's or pipeline's env, or "
                          "JARVIS_MPI_THREADS=off to set none")
    return record


#: OpenMP placement of a bound rank's threads: one thread per core of its own
BIND_VARIABLES = {"OMP_PROC_BIND": "spread", "OMP_PLACES": "cores"}

_OFF = {"off", "0", "false", "no"}


def rank_binding(
    threads: Optional[Dict[str, Any]],
    rank_env: Dict[str, Any],
    environ: Mapping[str, str],
    launcher: Optional[str],
    preset: Optional[Dict[str, str]],
) -> Optional[Dict[str, Any]]:
    """Decide whether each rank is bound to its own cores; see ``rank_threads``.

    A rank the allocation gives more than one core (``threads_per_rank > 1``)
    is bound to that many whole cores (``cores_per_rank``, i.e.
    ``cpus_per_rank`` hardware threads) in its launcher's terms, and its
    OpenMP threads go one per core (``OMP_PROC_BIND=spread``,
    ``OMP_PLACES=cores``; a value in the rank env or the environment is kept).
    One core per rank keeps the launcher's default placement. ``preset``
    names a binding the pipeline or launcher environment already sets, which
    is kept with nothing added. ``JARVIS_MPI_BIND=off`` binds nothing.
    Returns the record (None outside an allocation); the launcher adds its
    ``args``.
    """
    if threads is None:
        return None
    record: Dict[str, Any] = {"schema_version": "jarvis.launch-binding.v1",
                              "launcher": launcher, "applied": False}
    switch = str(rank_env.get("JARVIS_MPI_BIND") or environ.get("JARVIS_MPI_BIND")
                 or "").strip().lower()
    cores = threads.get("threads_per_rank")
    if switch in _OFF:
        record["reason"] = "JARVIS_MPI_BIND=off"
    elif threads.get("disabled"):
        record["reason"] = "JARVIS_MPI_THREADS=off: no cores per rank were worked out"
    elif not isinstance(cores, int) or cores <= 1:
        record["reason"] = "one core per rank: the launcher's default placement"
    elif preset is not None:
        record.update(reason="a binding the pipeline or launcher environment sets",
                      kept=preset)
    elif launcher is None:
        record["reason"] = "this launcher has no binding JARVIS knows"
    else:
        per_core = int((threads.get("threads_per_core") or {}).get("value") or 1)
        record.update(applied=True, cores_per_rank=cores, cpus_per_rank=cores * per_core,
                      set={}, kept={})
        for name, value in BIND_VARIABLES.items():
            if rank_env.get(name) not in (None, ""):
                record["kept"][name] = {"value": str(rank_env[name]), "from": "rank_env"}
            elif environ.get(name):
                rank_env[name] = environ[name]
                record["kept"][name] = {"value": environ[name], "from": "environment"}
            else:
                rank_env[name] = value
                record["set"][name] = value
    record["override"] = ("bind in the pipeline's mpi_cmd or env (the launcher's own "
                          "options), or JARVIS_MPI_BIND=off to bind nothing")
    return record
