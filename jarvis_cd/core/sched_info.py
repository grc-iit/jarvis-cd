"""``jarvis sched info``: what the site scheduler, MPI and network offer.

One ``jarvis.sched-info.v1`` document built from light, short reads only
(``sinfo``, ``scontrol show partition``, ``spack find``, the resource graph),
so it is safe on a login node:

* ``provider``: the scheduler (``--provider``, else the client on PATH);
* ``partitions``: state, default, node counts (allocated/idle/other/total),
  CPUs, memory and GPUs per node, gres, and limits (max/default time, min/max
  nodes, QoS, allowed accounts). Slurm reads ``sinfo`` and ``scontrol show
  partition -o``; PBS ``qstat -Qf``/``-Bf``, LSF ``bqueues -l``/``bparams``
  and Flux ``flux queue list`` give their queues the same ``limits`` keys,
  and ``pbsnodes -a``, ``bhosts``/``lshosts`` and ``flux resource list``/``R``
  the same node keys; a key nobody read is null and named in
  ``nodes_unknown`` (see :mod:`jarvis_cd.core.queues`);
* ``account``: what jarvis would submit with (``SBATCH_ACCOUNT``...);
* ``mpi``: the Spack MPI candidates the installer would offer, the MPI
  launchers jarvis supports, and ``mpiexec`` on PATH;
* ``installed``: what the site already has installed: every Spack's installed
  specs and the module system's modules, written whole to a JSON Lines file
  the section names (:mod:`jarvis_cd.core.site_installed`);
* ``net``: the resource graph's effective data/control network;
* ``cpu``: the resource graph's per-node topology section, and
  ``cpu_topology`` (``jarvis.cpu-topology.v1``): the one topology that sizes
  anything, the graph's smallest node, or a typed unknown with its reason and
  the scheduler's configuration as unconfirmed evidence
  (:mod:`jarvis_cd.core.cpu_topology`). Partitions carry no topology;
* ``site_skills``: the skills stored next to the graph.

Missing pieces become ``issues`` (``jarvis.issue.v1``), never an exception.
"""

from __future__ import annotations

import os
import shutil
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SCHED_INFO_SCHEMA = "jarvis.sched-info.v1"

#: scheduler client on PATH -> jarvis provider name
_CLIENTS = (("sbatch", "slurm"), ("qsub", "pbs"), ("bsub", "lsf"), ("flux", "flux"))


def detect_provider() -> Optional[str]:
    for client, provider in _CLIENTS:
        if shutil.which(client):
            return provider
    return None


def partitions(provider: str) -> Tuple[List[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """Partitions (queues) with their limits, and the raw error of a failed read."""
    from jarvis_cd.core.queues import QUEUE_READERS, attach_slurm_limits, partition_facts

    if provider == "slurm":
        facts = partition_facts(provider)
        if not facts:
            return [], None
        return facts, attach_slurm_limits(facts)
    reader = QUEUE_READERS.get(provider)
    return reader() if reader else ([], None)


def account_facts() -> Dict[str, Any]:
    names = ("SBATCH_ACCOUNT", "SLURM_ACCOUNT", "SBATCH_QOS", "SBATCH_PARTITION",
             "PBS_ACCOUNT", "LSB_DEFAULTPROJECT")
    return {name: os.environ[name] for name in names if os.environ.get(name)}


def mpi_facts(issues: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Spack MPI candidates (light ``spack find``), launchers, PATH mpiexec."""
    from jarvis_cd.core.spack_facts_cache import cache_get, cache_put, inspect_spack_state
    from jarvis_cd.core.spack_install import (
        InstallContext,
        SpackPlanner,
        _resolved_spack_root,
        discover_site_spacks,
        spack_missing_issue,
        spack_unavailable_reason,
    )

    from jarvis_cd.shell.exec_info import ExecType

    supported = [kind.value for kind in ExecType
                 if kind.value in ("openmpi", "mpich", "intel_mpi", "cray_mpich")]
    document: Dict[str, Any] = {
        "launchers": supported,
        "path_mpiexec": shutil.which("mpiexec") or shutil.which("mpirun"),
        "spack_candidates": [],
        "spack_available": False,
        "choice_needed": False,
    }
    reason = spack_unavailable_reason()
    if reason is not None:
        issue = spack_missing_issue(reason, discover_site_spacks())
        issues.append(issue)
        return document
    document["spack_available"] = True
    root = _resolved_spack_root()
    fingerprint = inspect_spack_state(root)[0] if root is not None else None
    hit, cached = cache_get("mpi_candidates", root, fingerprint) if root is not None else (False, None)
    if hit and isinstance(cached, list):
        serialized = cached
    else:
        with tempfile.TemporaryDirectory(prefix="jarvis-sched-info-") as scratch:
            context = InstallContext(install_dir=Path(scratch), mode="check",
                                     decisions_path=Path(scratch) / "decisions.yaml")
            try:
                candidates = SpackPlanner(context).mpi_candidates()
            except RuntimeError as error:
                document["spack_error"] = str(error)[:1024]
                return document
        serialized = [
            {key: candidate.get(key) for key in
             ("id", "key", "name", "version", "constraint", "aliases", "prefix", "hashes",
              "external_hashes", "modules", "source")}
            for candidate in candidates
        ]
        if root is not None:
            cache_put("mpi_candidates", root, fingerprint, serialized)
    document["spack_candidates"] = serialized
    document["choice_needed"] = len(serialized) > 1
    if len(serialized) > 1:
        document["note"] = ("several MPIs: an install asks ambiguous_provider unless "
                            "a package or answer pins one")
    return document


def build_spacks(issues: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The Spack JARVIS builds with, resolved as an install resolves it.

    Without one in the environment, the site's recorded ``spack`` answer
    (``JARVIS_SPACK_DECISIONS``) becomes this process's ``JARVIS_SPACK_ROOT``,
    as an install replays it, so the MPI read and ``spack_missing`` agree
    with what a job uses.
    """
    from jarvis_cd.core.issues import make_jarvis_issue
    from jarvis_cd.core.spack_install import (
        Decisions,
        _resolved_spack_root,
        recorded_spack_root,
        spack_checkout_version,
        spack_unavailable_reason,
    )

    configured = os.environ.get("JARVIS_SPACK_DECISIONS", "").strip()
    source = "environment"
    if spack_unavailable_reason() is not None and configured:
        source = f"the site's recorded answer `spack` ({configured})"
        try:
            recorded = recorded_spack_root(Decisions(Path(configured)))
        except (OSError, ValueError) as error:
            issues.append(make_jarvis_issue(
                kind="decisions_unreadable", subject="spack", identity={"path": configured},
                message=f"{configured}: {str(error)[:512]}"))
            recorded = None
        if recorded is not None and (recorded / "bin" / "spack").is_file():
            os.environ["JARVIS_SPACK_ROOT"] = str(recorded)
    root = _resolved_spack_root() if spack_unavailable_reason() is None else None
    return ([] if root is None else
            [{"root": str(root), "version": spack_checkout_version(root), "source": source}])


def sched_info(jarvis: Any, provider: Optional[str] = None, *, include_mpi: bool = True,
               include_installed: bool = True, scheduler_only: bool = False,
               extra_issues: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    from jarvis_cd.core.issues import make_jarvis_issue
    from jarvis_cd.core.queues import QUEUE_READERS
    from jarvis_cd.core.scheduler import SUPPORTED_SCHEDULERS as _SCHEDULERS
    from jarvis_cd.core.spack_install import current_allocation

    issues: List[Dict[str, Any]] = list(extra_issues or [])
    build = [] if scheduler_only else build_spacks(issues)
    chosen = (provider or "").strip().lower() or detect_provider()
    document: Dict[str, Any] = {
        "schema_version": SCHED_INFO_SCHEMA,
        "observed_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "host": os.uname().nodename if hasattr(os, "uname") else None,
        "provider": chosen,
        "providers_supported": sorted(_SCHEDULERS),
        "providers_queues_readable": sorted(set(_SCHEDULERS) | set(QUEUE_READERS)),
        "in_allocation": current_allocation(),
        "partitions": [],
        "account": account_facts(),
    }
    if chosen is None:
        issues.append(make_jarvis_issue(
            kind="scheduler_missing", subject="scheduler",
            message="no scheduler client (sbatch, qsub, bsub, flux) on PATH",
            field="--provider"))
    elif chosen not in _SCHEDULERS and chosen not in QUEUE_READERS:
        issues.append(make_jarvis_issue(
            kind="scheduler_unsupported", subject="scheduler",
            message=f"jarvis has no {chosen} scheduler provider yet",
            identity={"provider": chosen}, field="--provider",
            details={"supported": sorted(_SCHEDULERS),
                     "queues_readable": sorted(QUEUE_READERS)}))
    elif chosen == "local":
        document["partitions"] = []
    else:
        if chosen not in _SCHEDULERS:
            issues.append(make_jarvis_issue(
                kind="scheduler_unsupported", subject="scheduler",
                message=(f"jarvis reads {chosen} queues and their limits, "
                         f"but cannot submit to {chosen} yet"),
                identity={"provider": chosen}, field="--provider",
                details={"supported": sorted(_SCHEDULERS), "queues_read": True}))
        document["partitions"], error = partitions(chosen)
        if error is not None:
            issues.append(make_jarvis_issue(
                kind="scheduler_query_failed", subject="scheduler",
                message=f"{error['command']} failed: {error.get('output') or ''}".strip(),
                identity={"provider": chosen, "command": error["command"]},
                details=error))
        elif not document["partitions"]:
            issues.append(make_jarvis_issue(
                kind="scheduler_query_failed", subject="scheduler",
                message=f"{chosen} reported no partitions", identity={"provider": chosen}))
        node_errors = {entry["nodes_source"]["error"]["command"]: entry["nodes_source"]["error"]
                       for entry in document["partitions"]
                       if (entry.get("nodes_source") or {}).get("error")}
        for command, node_error in node_errors.items():
            issues.append(make_jarvis_issue(
                kind="scheduler_query_failed", subject="scheduler",
                message=(f"{command} failed; the node keys each partition lists in "
                         f"nodes_unknown were not read: {node_error.get('output') or ''}").strip(),
                identity={"provider": chosen, "command": command}, details=node_error))
    if scheduler_only:
        document["issues"] = issues
        return document
    if include_mpi:
        document["mpi"] = mpi_facts(issues)
    if include_installed:
        from jarvis_cd.core.site_installed import site_installed
        from jarvis_cd.core.spack_install import discover_site_spacks

        document["installed"] = site_installed(discover_site_spacks(), build, issues)
    try:
        from jarvis_cd.core.resource_graph import ResourceGraphManager

        report = ResourceGraphManager().net_report()
        document["net"] = {key: report.get(key) for key in
                           ("graph", "site_graph", "graph_status", "present", "form",
                            "effective", "override", "collected_at", "collected_in",
                            "legacy", "error")}
        issues.extend(report.get("issues") or [])
        # per-node topology a collector read on the nodes: the only topology source
        document["cpu"] = ResourceGraphManager().resource_graph.cpu
    except Exception as error:
        document["net"] = {"error": str(error)[:1024]}
    try:
        from jarvis_cd.core.cpu_topology import cpu_topology

        document["cpu_topology"] = cpu_topology()
    except Exception as error:
        document["cpu_topology"] = {"schema_version": "jarvis.cpu-topology.v1",
                                    "source": None,
                                    "unknown": f"JARVIS could not read the resource "
                                               f"graph: {str(error)[:1024]}"}
    try:
        from jarvis_cd.core.site_skills import SiteSkills

        document["site_skills"] = SiteSkills(
            getattr(jarvis, "home_graph_file", None) or jarvis.resource_graph_file,
            site=bool(getattr(jarvis, "resource_graph_is_site", False)),
        ).summary()
    except Exception as error:
        document["site_skills"] = []
        document["site_skills_error"] = str(error)[:1024]
    document["issues"] = issues
    return document
