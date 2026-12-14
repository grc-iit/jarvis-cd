"""Scheduler queue reads and the job move, per scheduler.

Submission, status and cancel go through PSI/J
(:mod:`jarvis_cd.core.scheduler`). This module is the one place where
scheduler-specific commands remain, all light and read-only except the move:

* partitions: node state, CPUs, memory and GPUs with the same keys
  (:data:`NODE_KEYS`) for every scheduler; never the nodes' topology, which
  is the resource graph's (:mod:`jarvis_cd.core.cpu_topology`), from its node command (Slurm ``sinfo``, PBS
  ``pbsnodes -a``, LSF ``bhosts -w`` and ``lshosts -w``/``-gpu``, Flux
  ``flux resource list`` and ``R``). A key the command did not give is
  ``None`` and listed in ``nodes_unknown``, never ``0``; ``nodes_scope``
  says whether the counts are the queue's own nodes (``partition``) or every
  node the scheduler lists because the queue maps to no node set
  (``scheduler``); ``nodes_source`` names the command, the native field per
  key, and the raw ``error`` of a failed read. Per-queue limits carry
  the same ``limits`` keys (:data:`LIMIT_KEYS`) for every scheduler
  (Slurm ``scontrol show partition -o``, PBS ``qstat -Qf``/``-Bf``, LSF
  ``bqueues -l``/``bparams``, Flux ``flux queue list``). A key the scheduler
  reports holds its value (``None`` for Slurm ``NONE``, ``"UNLIMITED"`` for
  unlimited); a key it does not expose is ``None`` and listed in
  ``limits_unknown``; ``limits_source`` names the provider, the command, the
  native field per key, and the raw ``error`` of a failed read. Queue states
  use Slurm's words: ``UP``, ``DOWN``, ``DRAIN``, ``INACTIVE``;
* pending-job facts (``squeue``) and moving a pending job to another
  partition (``scontrol update``), Slurm only;
* the allocation identity a job sees in its environment, and when it started;
* the per-core default JARVIS adds to a Slurm request.

No query uses ``sacct``: many sites run without accounting.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from jarvis_cd.util import stall as _stall

_SLURM_NATIVE_ID = re.compile(r"^[0-9]{1,64}$")
_NAME = re.compile(r"[A-Za-z0-9_.-]{1,64}")


def run_query(
    argv: List[str],
) -> Tuple[Optional[subprocess.CompletedProcess[str]], Optional[str]]:
    """Run one scheduler query without a shell.

    No time limit (a busy controller can take a while to answer); a query
    that stalls (:mod:`jarvis_cd.util.stall`) is stopped, not retried: the
    caller's next poll is the retry.
    """
    try:
        completed = _stall.run(argv, what=argv[0], attempts=1)
    except OSError as exc:
        return None, f"{argv[0]} query failed: {str(exc)[:1024]}"
    stalled = _stall.stall_error(completed)
    if stalled is not None:
        return None, f"{argv[0]} query {stalled}"
    if completed.returncode == 0:
        return completed, None
    diagnostic = (completed.stderr or completed.stdout or "").strip()
    if len(diagnostic) > 1024:
        diagnostic = "[truncated] " + diagnostic[-1024:]
    return completed, (
        f"{argv[0]} query exited {completed.returncode}"
        + (f": {diagnostic}" if diagnostic else "")
    )


def parse_slurm_duration(value: str) -> Optional[int]:
    """Seconds for a Slurm time limit; ``None`` for unlimited or unknown."""
    text = value.strip()
    if not text or text.upper() in {"UNLIMITED", "INFINITE", "NOT_SET", "N/A"}:
        return None
    days = 0
    if "-" in text:
        day_text, text = text.split("-", 1)
        if not day_text.isdigit():
            return None
        days = int(day_text)
        parts = text.split(":")
        if not all(part.isdigit() for part in parts) or len(parts) > 3:
            return None
        hours, minutes, seconds = ([int(part) for part in parts] + [0, 0])[:3]
    else:
        parts = text.split(":")
        if not all(part.isdigit() for part in parts) or len(parts) > 3:
            return None
        numbers = [int(part) for part in parts]
        if len(numbers) == 1:
            hours, minutes, seconds = 0, numbers[0], 0
        elif len(numbers) == 2:
            hours, minutes, seconds = 0, numbers[0], numbers[1]
        else:
            hours, minutes, seconds = numbers
    return ((days * 24 + hours) * 60 + minutes) * 60 + seconds


#: keys (and sbatch flags) that already say how tasks map to cores or
#: hardware threads; any of them leaves the per-core request to the job request
_CORE_KEYS = ("ntasks_per_core", "threads_per_core", "cores_per_socket",
              "sockets_per_node", "hint", "extra_node_info")
_CORE_FLAGS = ("--ntasks-per-core", "--threads-per-core", "--cores-per-socket",
               "--sockets-per-node", "--hint", "--extra-node-info", "-B")


def _parse_ntasks_per_core(value: Any) -> Any:
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return value
    return value


def core_request(provider: str, spec: Mapping[str, Any]) -> Dict[str, Any]:
    """How ranks claim cores: Slurm ``--ntasks-per-core=1`` unless the job request sets one.

    With ``CR_CORE`` on nodes with several hardware threads per core, a task
    otherwise counts one hardware thread, so two ranks share a core. One task
    per core makes each rank claim a whole core; nodes without SMT are
    unchanged. A rank request is ``ntasks`` or ``ntasks_per_node``. Other
    schedulers get no default.
    """
    if provider != "slurm":
        return {"ntasks_per_core": None, "source": "unset", "key": None}
    for key in _CORE_KEYS:
        if key in spec:
            value = (_parse_ntasks_per_core(spec.get(key))
                     if key == "ntasks_per_core" else None)
            return {"ntasks_per_core": value,
                    "source": "pipeline.scheduler", "key": key}
    for raw in spec.get("sbatch_args") or []:
        flag = str(raw).split("=", 1)[0]
        if flag in _CORE_FLAGS:
            return {"ntasks_per_core": None, "source": "pipeline.scheduler.sbatch_args",
                    "key": flag}
    ranks = any(spec.get(key) not in (None, False, 0)
                for key in ("ntasks", "ntasks_per_node"))
    if not ranks:
        return {"ntasks_per_core": None, "source": "unset", "key": None}
    return {"ntasks_per_core": 1, "source": "jarvis", "key": "ntasks_per_core"}


def _matching_line(stdout: str, native_id: str, field_count: int) -> Optional[List[str]]:
    for raw_line in stdout.splitlines():
        fields = [field.strip() for field in raw_line.strip().strip("|").split("|")]
        if len(fields) == field_count and fields[0] == native_id:
            return fields
    return None


def partition_facts(provider: str) -> List[Dict[str, Any]]:
    """Every partition with availability, node counts, time limit, CPUs, memory and GPUs.

    Scheduler facts only: the nodes' topology (sockets, cores, threads per
    core) is the resource graph's (:mod:`jarvis_cd.core.cpu_topology`).
    """
    if provider != "slurm":
        return []
    listing, _diagnostic = run_query(
        ["sinfo", "--noheader", "--format=%P|%a|%F|%l|%c|%m|%G"]
    )

    def count(text: str) -> Optional[int]:
        text = text.rstrip("+")
        return int(text) if text.isdigit() else None

    def smallest(current: Optional[int], new: Optional[int]) -> Optional[int]:
        if current is None or new is None:
            return new if current is None else current
        return min(current, new)

    if listing is None or listing.returncode != 0:
        return []
    merged: Dict[str, Dict[str, Any]] = {}
    for raw_line in listing.stdout.splitlines():
        fields = [field.strip() for field in raw_line.split("|")]
        if len(fields) < 4 or not fields[0]:
            continue
        name = fields[0]
        default = name.endswith("*")
        name = name.rstrip("*")
        counts = fields[2].split("/")
        if len(counts) != 4 or not all(item.isdigit() for item in counts):
            continue
        entry = merged.setdefault(name, {
            "partition": name,
            "default": default,
            "available": fields[1],
            "allocated_nodes": 0,
            "idle_nodes": 0,
            "other_nodes": 0,
            "total_nodes": 0,
            "max_time": fields[3],
            "max_time_s": parse_slurm_duration(fields[3]),
            "cpus_per_node": None,
            "memory_mb_per_node": None,
            "gpus_per_node": None,
            "gres": None,
            "heterogeneous": False,
        })
        seen = "_seen" in entry
        entry["_seen"] = True
        for key, value in zip(
            ("allocated_nodes", "idle_nodes", "other_nodes", "total_nodes"), counts
        ):
            entry[key] += int(value)
        # One sinfo line per node configuration. A partition with several
        # reports the smallest node, so sizing from it fits every node.
        if len(fields) >= 7:
            line = {
                "cpus_per_node": count(fields[4]),
                "memory_mb_per_node": count(fields[5]),
                "gpus_per_node": gres_gpus(fields[6]),
            }
            for key, value in line.items():
                if seen and entry[key] is not None and value != entry[key]:
                    entry["heterogeneous"] = True
                entry[key] = smallest(entry[key], value) if seen else value
            if entry["gres"] is None:
                entry["gres"] = None if fields[6] in {"", "(null)"} else fields[6]
    for entry in merged.values():
        entry.pop("_seen", None)
        entry["nodes_scope"] = "partition"
        entry["nodes_unknown"] = [key for key in NODE_KEYS if entry[key] is None]
        entry["nodes_source"] = {
            "provider": "slurm", "command": SINFO_COMMAND,
            "fields": {key: native for key, native in SINFO_FIELDS.items()
                       if entry[key] is not None},
        }
    return list(merged.values())


SINFO_COMMAND = "sinfo --noheader --format=%P|%a|%F|%l|%c|%m|%G"
SINFO_FIELDS = {
    "allocated_nodes": "%F", "idle_nodes": "%F", "other_nodes": "%F", "total_nodes": "%F",
    "cpus_per_node": "%c", "memory_mb_per_node": "%m", "gpus_per_node": "%G",
}


def gres_gpus(gres: str) -> Optional[int]:
    """GPUs in a Slurm GRES string (``gpu:a100:4(S:0-1),nvme:1`` -> 4); ``(null)`` -> 0."""
    if gres in ("", "(null)"):
        return 0
    total = 0
    for item in re.sub(r"\([^)]*\)", "", gres).split(","):
        parts = item.strip().split(":")
        if parts[0] == "gpu":
            if len(parts) < 2 or not parts[-1].isdigit():
                return None
            total += int(parts[-1])
    return total


_JOB_HOLD_REASONS = ("dependency", "begintime", "jobheld", "held", "jobarraytasklimit")
_LIMIT_REASONS = ("assoc", "qos", "partitiontimelimit", "partitionnodelimit")


def slurm_hostnames(text: str) -> List[str]:
    """Expand a Slurm host list (``a-[01-03,07],b-2``); empty for ``(null)``."""
    from jarvis_cd.util.hostfile import Hostfile

    text = text.strip()
    if text in ("", "(null)", "N/A"):
        return []
    parts, depth, start = [], 0, 0
    for index, char in enumerate(text):
        depth += char == "["
        depth -= char == "]"
        if char == "," and depth == 0:
            parts.append(text[start:index])
            start = index + 1
    parts.append(text[start:])
    expander = Hostfile(hosts=[], find_ips=False)
    return [host for part in parts if part.strip()
            for host in expander._expand_host_pattern(part.strip())]


def _partition_node_states() -> Optional[Dict[str, Dict[str, str]]]:
    """``{partition: {node: compact state}}`` from ``sinfo -N``; ``None`` if unread.

    ``%F`` counts a node the scheduler has planned for another pending job
    (``plnd``) as idle, so room for a job is read per node.
    """
    listing, _diagnostic = run_query(
        ["sinfo", "--noheader", "--Node", "--format=%N|%P|%t"]
    )
    if listing is None or listing.returncode != 0:
        return None
    states: Dict[str, Dict[str, str]] = {}
    for raw_line in listing.stdout.splitlines():
        fields = [field.strip() for field in raw_line.split("|")]
        if len(fields) == 3 and fields[0] and fields[1]:
            states.setdefault(fields[1].rstrip("*"), {})[fields[0]] = fields[2].lower()
    return states


def queue_facts(provider: str, native_id: str) -> Optional[Dict[str, Any]]:
    """Queue facts (``jarvis.scheduler.queue.v1``) for one pending job.

    The job's partition, pending reason, the scheduler's estimated start, and
    every other available partition with its idle nodes and whether the job
    ``fits`` there. ``fits`` counts only ``startable_node_list``: idle nodes
    the job could start on now, leaving out nodes planned for other pending
    jobs (``planned_nodes``) and the job's own excluded nodes
    (``excluded_nodes``). ``None`` when the job is not pending or the
    scheduler has no such query.
    """
    if provider != "slurm" or _SLURM_NATIVE_ID.fullmatch(native_id) is None:
        return None
    # %x (excluded nodes) is often empty, so it is not the last field, which
    # _matching_line's strip("|") would drop.
    job, _diagnostic = run_query([
        "squeue", "--noheader", "--states=PENDING", "--jobs", native_id,
        "--format=%i|%x|%P|%r|%S|%D|%l",
    ])
    if job is None or job.returncode != 0:
        return None
    row = _matching_line(job.stdout, native_id, 7)
    if row is None:
        return None
    _job_id, excluded_text, partition, reason, start_text, nodes_text, limit_text = row
    excluded = set(slurm_hostnames(excluded_text))
    nodes = int(nodes_text) if nodes_text.isdigit() else None
    limit_s = parse_slurm_duration(limit_text)
    estimated_start: Optional[str] = None
    starts_in_s: Optional[int] = None
    try:
        start: Optional[datetime] = datetime.fromisoformat(start_text)
    except ValueError:
        start = None
    if start is not None:
        estimated_start = start.isoformat()
        starts_in_s = max(0, int((start - datetime.now()).total_seconds()))
    lowered = reason.lower()
    if any(lowered.startswith(prefix) for prefix in _JOB_HOLD_REASONS):
        reason_kind = "job_hold"
    elif any(lowered.startswith(prefix) for prefix in _LIMIT_REASONS):
        reason_kind = "limit"
    elif lowered.startswith(("resources", "priority", "reqnodenotavail", "reservation")):
        reason_kind = "resources"
    else:
        reason_kind = "other"
    current = {item for item in partition.split(",") if item}
    partitions = [entry for entry in partition_facts(provider)
                  if entry["partition"] not in current and entry["available"] == "up"]
    node_states = _partition_node_states()
    rooms: Dict[str, int] = {}
    for entry in partitions:
        states = (node_states or {}).get(entry["partition"])
        if states is None:
            entry.update(startable_nodes=None, startable_node_list=None,
                         planned_nodes=None, excluded_nodes=None)
        else:
            idle = sorted(node for node, state in states.items() if state == "idle")
            entry["startable_node_list"] = [node for node in idle if node not in excluded]
            entry["startable_nodes"] = len(entry["startable_node_list"])
            entry["planned_nodes"] = sorted(
                node for node, state in states.items()
                if state.rstrip("*~#!%$@^-") in ("plnd", "planned"))
            entry["excluded_nodes"] = [node for node in idle if node in excluded]
        room = entry["startable_nodes"]
        if room is None:
            room = entry["idle_nodes"]
        time_ok = entry["max_time_s"] is None or (
            limit_s is not None and entry["max_time_s"] >= limit_s
        )
        entry["fits"] = bool(nodes is not None and room >= nodes and time_ok)
        rooms[entry["partition"]] = room
    partitions.sort(key=lambda entry: (not entry["fits"], -rooms[entry["partition"]]))
    return {
        "schema_version": "jarvis.scheduler.queue.v1",
        "provider": provider,
        "native_id": native_id,
        "observed_at": _iso_utc(datetime.now(timezone.utc)),
        "state": "pending",
        "partition": partition,
        "reason": reason,
        "reason_kind": reason_kind,
        "estimated_start": estimated_start,
        "starts_in_s": starts_in_s,
        "nodes": nodes,
        "time_limit": limit_text,
        "time_limit_s": limit_s,
        "partitions": partitions,
        "move_supported": True,
    }


_MOVE_REFUSALS = (
    ("no longer pending", "not_pending"),
    ("already completing or completed", "not_pending"),
    ("invalid job id", "not_pending"),
    ("invalid partition", "invalid_queue"),
    ("node configuration is not available", "does_not_fit"),
    ("partition configuration not available", "does_not_fit"),
    ("time limit", "does_not_fit"),
    ("access denied", "not_permitted"),
    ("not authorized", "not_permitted"),
    ("permission denied", "not_permitted"),
)


def move_argv(provider: str, native_id: str, queue: str, *,
              cluster: Optional[str] = None) -> List[str]:
    """``scontrol update`` argv that moves a pending Slurm job to ``queue``."""
    from jarvis_cd.core.scheduler import SchedulerControlUnsupported

    if provider != "slurm":
        raise SchedulerControlUnsupported(
            f"JARVIS has no move command for scheduler provider {provider!r}")
    if _SLURM_NATIVE_ID.fullmatch(native_id) is None:
        raise ValueError("SLURM move requires a numeric job ID")
    if _NAME.fullmatch(queue) is None:
        raise ValueError("SLURM partition name is invalid")
    argv = ["scontrol"]
    if cluster is not None:
        if _NAME.fullmatch(cluster) is None:
            raise ValueError("SLURM cluster name is invalid")
        argv.append(f"--clusters={cluster}")
    argv.extend(["update", f"JobId={native_id}", f"Partition={queue}"])
    return argv


def move_job(provider: str, native_id: str, queue: str, *,
             cluster: Optional[str] = None) -> Dict[str, Any]:
    """Move one pending job; ``{command, return_code, accepted, refusal, diagnostic}``.

    Raises ``SchedulerControlUnsupported`` for a scheduler with no move.
    """
    argv = move_argv(provider, native_id, queue, cluster=cluster)
    completed: Optional[subprocess.CompletedProcess[str]]
    try:
        completed = _stall.run(argv, what=argv[0], attempts=1)
        diagnostic = None
        stalled = _stall.stall_error(completed)
        if stalled is not None:
            completed, diagnostic = None, f"{argv[0]} {stalled}"
    except OSError as exc:
        completed, diagnostic = None, f"{argv[0]} failed: {str(exc)[:1024]}"
    accepted, refusal, detail = False, "scheduler_unavailable", diagnostic
    if completed is not None:
        text = " ".join(part.strip() for part in (completed.stderr, completed.stdout) if part)
        accepted = completed.returncode == 0
        refusal = None if accepted else "scheduler_rejected"
        detail = text[:2048] or (None if accepted else diagnostic)
        lowered = text.lower()
        for marker, reason in () if accepted else _MOVE_REFUSALS:
            if marker in lowered:
                refusal = reason
                break
    return {
        "command": argv,
        "return_code": None if completed is None else completed.returncode,
        "accepted": accepted,
        "refusal": refusal,
        "diagnostic": detail,
    }


#: environment variable naming the job id -> scheduler, as a job sees it
_JOB_ID_VARIABLES = (
    ("SLURM_JOB_ID", "slurm"),
    ("PBS_JOBID", "pbs"),
    ("LSB_JOBID", "lsf"),
    ("FLUX_JOB_ID", "flux"),
    ("COBALT_JOBID", "cobalt"),
)


def allocation_identity(
    environ: Optional[Mapping[str, str]] = None,
) -> Optional[Tuple[str, str, Optional[str]]]:
    """``(provider, job id, cluster)`` of the allocation this process runs in."""
    env = os.environ if environ is None else environ
    for variable, provider in _JOB_ID_VARIABLES:
        value = str(env.get(variable) or "").strip()
        if value:
            cluster = env.get("SLURM_CLUSTER_NAME") if provider == "slurm" else None
            return provider, value, (cluster or None)
    return None


def _iso_utc(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _local_iso(text: str, fmt: str) -> Optional[str]:
    """A scheduler's local wall-clock time (no zone) as ISO-8601 UTC."""
    try:
        return _iso_utc(datetime.strptime(text.strip(), fmt).astimezone())
    except ValueError:
        return None


#: Slurm ``scontrol show job`` states where ``EndTime`` is the actual end, not
#: the projected time-limit end.
_SLURM_FINAL_STATES = frozenset({
    "BOOT_FAIL", "BF",
    "CANCELLED", "CA",
    "COMPLETED", "CD",
    "DEADLINE", "DL",
    "FAILED", "F",
    "NODE_FAIL", "NF",
    "OUT_OF_MEMORY", "OOM",
    "PREEMPTED", "PR",
    "REVOKED", "RV",
    "SPECIAL_EXIT", "SE",
    "TIMEOUT", "TO",
})

_LSF_TIME_FORMATS: Tuple[str, ...] = (
    "%Y-%m-%dT%H:%M:%S",
    "%a %b %d %H:%M:%S %Y",
    "%b %d %H:%M:%S %Y",
    "%b %d %H:%M %Y",
)


def _local_iso_any(text: str, formats: Tuple[str, ...]) -> Optional[str]:
    for fmt in formats:
        parsed = _local_iso(text, fmt)
        if parsed is not None:
            return parsed
    return None


def _epoch_iso(text: str) -> Optional[str]:
    try:
        value = float(text.strip())
    except ValueError:
        return None
    if value <= 0:
        return None
    return _iso_utc(datetime.fromtimestamp(value, tz=timezone.utc))


def _query_job_times(
    provider: str, job_id: str
) -> Tuple[Optional[str], Optional[str], Optional[str], Optional[str]]:
    """Query the scheduler for ``(started_at, ended_at, source, end_reason)``."""
    if provider == "slurm":
        shown, _ = run_query(["scontrol", "show", "job", "--oneliner", job_id])
        if shown is None:
            return None, None, None, "query_failed"
        if shown.returncode != 0:
            return None, None, None, "not_in_scheduler"
        text = shown.stdout or ""
        start_match = re.search(r"(?:^|\s)StartTime=(\S+)", text)
        started = (
            _local_iso(start_match.group(1), "%Y-%m-%dT%H:%M:%S")
            if start_match
            else None
        )
        state_match = re.search(r"(?:^|\s)JobState=(\S+)", text)
        state = state_match.group(1).upper().rstrip("+") if state_match else ""
        if state and state not in _SLURM_FINAL_STATES:
            return started, None, "scontrol", "job_not_ended"
        end_match = re.search(r"(?:^|\s)EndTime=(\S+)", text)
        ended = (
            _local_iso(end_match.group(1), "%Y-%m-%dT%H:%M:%S")
            if end_match
            else None
        )
        return started, ended, "scontrol", None if ended else "end_time_unknown"

    if provider == "pbs":
        shown, _ = run_query(["qstat", "-xf", job_id])
        if shown is None or shown.returncode != 0:
            fallback, _ = run_query(["qstat", "-f", job_id])
            if fallback is not None:
                shown = fallback
        if shown is None:
            return None, None, None, "query_failed"
        if shown.returncode != 0:
            return None, None, None, "not_in_scheduler"
        text = shown.stdout or ""
        start_match = re.search(r"^\s*stime\s*=\s*(.+?)\s*$", text, re.MULTILINE)
        started = (
            _local_iso(start_match.group(1), "%a %b %d %H:%M:%S %Y")
            if start_match
            else None
        )
        state_match = re.search(r"^\s*job_state\s*=\s*(\S+)", text, re.MULTILINE)
        state = state_match.group(1).upper() if state_match else ""
        if state and state not in {"F", "C"}:
            return started, None, "qstat", "job_not_ended"
        end_match = re.search(
            r"^\s*comp_time\s*=\s*(.+?)\s*$", text, re.MULTILINE
        ) or re.search(r"^\s*mtime\s*=\s*(.+?)\s*$", text, re.MULTILINE)
        ended = (
            _local_iso(end_match.group(1), "%a %b %d %H:%M:%S %Y")
            if end_match
            else None
        )
        return started, ended, "qstat", None if ended else "end_time_unknown"

    if provider == "lsf":
        shown, _ = run_query(
            ["bjobs", "-json", "-o", "stat start_time finish_time", job_id]
        )
        if shown is None:
            return None, None, None, "query_failed"
        if shown.returncode != 0:
            return None, None, None, "not_in_scheduler"
        try:
            payload = json.loads(shown.stdout or "{}")
            records = payload.get("RECORDS") if isinstance(payload, dict) else None
            record = records[0] if isinstance(records, list) and records else None
        except ValueError:
            record = None
        if not isinstance(record, dict) or record.get("ERROR"):
            return None, None, None, "not_in_scheduler"
        started = _local_iso_any(
            str(record.get("START_TIME") or ""), _LSF_TIME_FORMATS
        )
        stat = str(record.get("STAT") or "").strip().upper()
        if stat and stat not in {"DONE", "EXIT"}:
            return started, None, "bjobs", "job_not_ended"
        ended = _local_iso_any(
            str(record.get("FINISH_TIME") or ""), _LSF_TIME_FORMATS
        )
        return started, ended, "bjobs", None if ended else "end_time_unknown"

    if provider == "flux":
        shown, _ = run_query(
            ["flux", "jobs", "-a", "-n", "-o", "{state} {t_run} {t_inactive}", job_id]
        )
        if shown is None:
            return None, None, None, "query_failed"
        if shown.returncode != 0:
            return None, None, None, "not_in_scheduler"
        parts = (shown.stdout or "").strip().split()
        if len(parts) < 3:
            return None, None, None, "not_in_scheduler"
        state, t_run, t_inactive = parts[0].upper(), parts[1], parts[2]
        started = _epoch_iso(t_run)
        if state != "INACTIVE":
            return started, None, "flux", "job_not_ended"
        ended = _epoch_iso(t_inactive)
        return started, ended, "flux", None if ended else "end_time_unknown"

    return None, None, None, "unsupported_provider"


def _query_start(provider: str, job_id: str) -> Tuple[Optional[str], Optional[str]]:
    started, _ended, source, _reason = _query_job_times(provider, job_id)
    if started and source:
        return started, source
    return None, None


def scheduler_job_end(provider: str, job_id: str) -> Dict[str, Optional[str]]:
    """When the scheduler says ``job_id`` ended, or ``None`` with its reason.

    Uses the same scheduler inspection path as :func:`scheduler_job_start`:
    ``scontrol`` (Slurm ``EndTime`` while still in memory; no accounting),
    ``qstat`` (PBS), ``bjobs`` (LSF), or ``flux jobs`` (Flux).
    """
    _started, ended, source, reason = _query_job_times(provider, job_id)
    if ended and source:
        return {
            "ended_at": ended,
            "ended_at_source": source,
            "ended_at_reason": None,
        }
    return {
        "ended_at": None,
        "ended_at_source": None,
        "ended_at_reason": reason or "end_time_unknown",
    }


def scheduler_job_start(
    environ: Optional[Dict[str, str]] = None,
) -> Optional[Dict[str, Any]]:
    """When the allocation this process runs in really started.

    ``None`` outside an allocation. Otherwise ``{provider, job_id, started_at,
    source}``: ``started_at`` is ISO-8601 UTC, from ``SLURM_JOB_START_TIME``,
    else ``scontrol`` (Slurm) or ``qstat`` (PBS), else this moment with
    ``source: run_start``.
    """
    env = os.environ if environ is None else environ
    identity = allocation_identity(env)
    if identity is None:
        return None
    provider, job_id, _cluster = identity
    started: Optional[str] = None
    source: Optional[str] = None
    epoch = str(env.get("SLURM_JOB_START_TIME") or "").strip()
    if provider == "slurm" and epoch.isdigit() and int(epoch) > 0:
        started = _iso_utc(datetime.fromtimestamp(int(epoch), tz=timezone.utc))
        source = "SLURM_JOB_START_TIME"
    else:
        started, source = _query_start(provider, job_id)
    if not started:
        started, source = _iso_utc(datetime.now(timezone.utc)), "run_start"
    return {"provider": provider, "job_id": job_id, "started_at": started, "source": source}


#: the ``limits`` keys every partition carries, for every scheduler
LIMIT_KEYS: Tuple[str, ...] = (
    "max_time", "max_time_s", "default_time", "default_time_s",
    "min_nodes", "max_nodes", "max_cpus_per_node",
    "default_mem_per_cpu_mb", "max_mem_per_node_mb",
    "qos", "allow_accounts", "allow_qos", "allow_groups", "state",
    "total_nodes", "total_cpus", "priority_tier", "oversubscribe", "exclusive_user",
)

#: the entry keys Slurm's sinfo gives; other schedulers fill what they know
ENTRY_KEYS: Tuple[str, ...] = (
    "partition", "default", "available", "allocated_nodes", "idle_nodes",
    "other_nodes", "total_nodes", "max_time", "max_time_s", "cpus_per_node",
    "memory_mb_per_node", "gpus_per_node", "gres", "heterogeneous",
)

#: the entry keys a node command fills, for every scheduler; one it did not
#: give is ``None`` and listed in ``nodes_unknown``. Scheduler facts only: the
#: nodes' topology is the resource graph's (:mod:`jarvis_cd.core.cpu_topology`)
NODE_KEYS: Tuple[str, ...] = (
    "allocated_nodes", "idle_nodes", "other_nodes", "total_nodes",
    "cpus_per_node", "memory_mb_per_node", "gpus_per_node", "heterogeneous",
)
_SHAPE_KEYS = NODE_KEYS[4:-1]

_AVAILABLE = {"UP": "up", "DOWN": "down", "DRAIN": "drain", "INACTIVE": "inact"}

#: one known value: (value, native field it came from)
Known = Dict[str, Tuple[Any, str]]


def finish_limits(provider: str, command: str, known: Optional[Known],
                  error: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """``limits``, ``limits_unknown`` and ``limits_source`` for one partition."""
    known = known or {}
    source: Dict[str, Any] = {
        "provider": provider, "command": command,
        "fields": {key: known[key][1] for key in LIMIT_KEYS if key in known},
    }
    if error:
        source["error"] = error
    return {
        "limits": {key: known[key][0] if key in known else None for key in LIMIT_KEYS},
        "limits_unknown": [key for key in LIMIT_KEYS if key not in known],
        "limits_source": source,
    }


def _number(text: Any) -> Any:
    text = str(text).strip()
    if re.fullmatch(r"-?\d+", text):
        return int(text)
    return text


def _state(enabled: Optional[bool], started: Optional[bool]) -> Optional[str]:
    if enabled is None or started is None:
        return None
    return {(True, True): "UP", (True, False): "DOWN",
            (False, True): "DRAIN", (False, False): "INACTIVE"}[(enabled, started)]


def _query(argv: List[str]) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
    """stdout of one bounded query, or the raw error (command, exit code, output)."""
    completed, diagnostic = run_query(argv)
    if completed is not None and completed.returncode == 0:
        return completed.stdout, None
    return None, {"command": " ".join(argv),
                  "exit_code": completed.returncode if completed is not None else None,
                  "output": diagnostic}


def _entry(provider: str, command: str, name: Optional[str], known: Known,
           default: Optional[bool], extra: Optional[Dict[str, Any]] = None,
           error: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    entry: Dict[str, Any] = {key: None for key in ENTRY_KEYS}
    entry.update(finish_limits(provider, command, known, error))
    limits = entry["limits"]
    entry.update({
        "partition": name,
        "default": default,
        "available": _AVAILABLE.get(str(limits["state"])) if limits["state"] else None,
        "total_nodes": limits["total_nodes"],
        "max_time": limits["max_time"],
        "max_time_s": limits["max_time_s"],
    })
    entry.update(extra or {})
    return entry


# --------------------------------------------------------------------- nodes

#: one node as a reader returns it: ``name``, ``state`` (``idle``,
#: ``allocated`` or ``other``, as sinfo's A/I/O), ``queues`` it is tied to,
#: any :data:`_SHAPE_KEYS` it read, and ``fields`` (key -> native field)
Node = Dict[str, Any]
_STATE_ORDER = {"idle": 0, "allocated": 1, "other": 2}


def _int(text: Any) -> Optional[int]:
    text = str(text if text is not None else "").strip()
    return int(text) if text.isdigit() else None


_SIZE_UNITS = {"": 1, "k": 1 << 10, "m": 1 << 20, "g": 1 << 30, "t": 1 << 40, "p": 1 << 50}


def _size_mb(text: Any, bare: Optional[int] = 1) -> Optional[int]:
    """MiB in a size (``527941716kb``, ``257.5G``); a bare number counts ``bare`` bytes."""
    match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([kmgtp]?b?)", str(text).strip().lower())
    if match is None or (not match.group(2) and bare is None):
        return None
    unit = _SIZE_UNITS[match.group(2).rstrip("b")] if match.group(2) else (bare or 1)
    return int(float(match.group(1)) * unit) >> 20


def _idset(text: str) -> List[int]:
    """The ids of an RFC 22 idset (``0-3,7``)."""
    ids: List[int] = []
    for part in text.strip().strip("[]").split(","):
        low, _, high = part.strip().partition("-")
        if low.isdigit() and (not high or high.isdigit()):
            ids.extend(range(int(low), int(high or low) + 1))
    return ids


def node_summary(nodes: List[Node]) -> Dict[str, Any]:
    """Counts and the smallest node's shape, as sinfo merges a partition."""
    summary: Dict[str, Any] = {key: None for key in NODE_KEYS}
    summary.update(allocated_nodes=0, idle_nodes=0, other_nodes=0,
                   total_nodes=len(nodes), heterogeneous=None)
    for node in nodes:
        summary[f"{node['state']}_nodes"] += 1
    for key in _SHAPE_KEYS:
        values = {node[key] for node in nodes if node.get(key) is not None}
        if values:
            summary[key] = min(values)
            summary["heterogeneous"] = bool(summary["heterogeneous"]) or len(values) > 1
    return summary


def read_nodes(queries: Tuple[List[str], ...], parse: Callable[[str], List[Node]],
               ) -> Tuple[Optional[List[Node]], str, Optional[Dict[str, Any]]]:
    """Nodes from the first query that answers, its command, and the error if none did."""
    error: Optional[Dict[str, Any]] = None
    for argv in queries:
        stdout, error = _query(argv)
        nodes = parse(stdout) if stdout is not None else None
        if nodes:
            return nodes, " ".join(argv), None
        if stdout is not None:
            error = {"command": " ".join(argv), "exit_code": 0,
                     "output": "no nodes in the output: " + stdout[:1024]}
    return None, " ".join(queries[0]), error


def attach_nodes(provider: str, entries: List[Dict[str, Any]], nodes: Optional[List[Node]],
                 command: str, count_field: str,
                 error: Optional[Dict[str, Any]] = None) -> None:
    """Give queue entries the node state of the scheduler's node command.

    A queue that nodes name (``queues``) gets its own nodes
    (``nodes_scope: partition``); any other queue, such as a PBS routing
    queue, gets every node the command listed (``nodes_scope: scheduler``),
    never an invented split. ``nodes`` ``None`` (the read failed) leaves
    every key unknown, except a ``total_nodes`` the limits read gave.
    """
    own: Dict[str, List[Node]] = {}
    for node in nodes or []:
        for queue in node.get("queues") or ():
            own.setdefault(queue, []).append(node)
    for entry in entries:
        fields: Dict[str, str] = {}
        if nodes is None:
            values: Dict[str, Any] = {key: None for key in NODE_KEYS}
            values["total_nodes"] = entry.get("total_nodes")
            limit_field = ((entry.get("limits_source") or {}).get("fields") or {}).get("total_nodes")
            if values["total_nodes"] is not None and limit_field:
                fields["total_nodes"] = f"{entry['limits_source']['command']} {limit_field}"
            scope = None
        else:
            members = own.get(str(entry.get("partition")))
            scope = "partition" if members else "scheduler"
            values = node_summary(members or nodes)
            for key in ("allocated_nodes", "idle_nodes", "other_nodes", "total_nodes"):
                fields[key] = count_field
            for node in members or nodes:
                for key, native in (node.get("fields") or {}).items():
                    fields.setdefault(key, native)
        source: Dict[str, Any] = {
            "provider": provider, "command": command,
            "fields": {key: fields[key] for key in NODE_KEYS
                       if key in fields and values[key] is not None},
        }
        if error:
            source["error"] = error
        entry.update(values)
        entry.update({"nodes_scope": scope,
                      "nodes_unknown": [key for key in NODE_KEYS if values[key] is None],
                      "nodes_source": source})


# --------------------------------------------------------------------- Slurm

#: ``scontrol show partition -o`` field -> limits key
SLURM_FIELDS = {
    "MaxTime": "max_time",
    "DefaultTime": "default_time",
    "MinNodes": "min_nodes",
    "MaxNodes": "max_nodes",
    "MaxCPUsPerNode": "max_cpus_per_node",
    "DefMemPerCPU": "default_mem_per_cpu_mb",
    "MaxMemPerNode": "max_mem_per_node_mb",
    "QoS": "qos",
    "AllowAccounts": "allow_accounts",
    "AllowQos": "allow_qos",
    "AllowGroups": "allow_groups",
    "State": "state",
    "TotalNodes": "total_nodes",
    "TotalCPUs": "total_cpus",
    "PriorityTier": "priority_tier",
    "OverSubscribe": "oversubscribe",
    "ExclusiveUser": "exclusive_user",
}
SLURM_COMMAND = "scontrol show partition -o"


def _slurm_value(text: str) -> Any:
    if text in ("NONE", "N/A", "(null)", ""):
        return None
    return text if text == "UNLIMITED" else _number(text)


def parse_slurm_partitions(text: str) -> Dict[str, Known]:
    """Known limits per partition from ``scontrol show partition -o``."""
    result: Dict[str, Known] = {}
    for line in text.splitlines():
        fields = dict(token.split("=", 1) for token in line.split() if "=" in token)
        name = fields.get("PartitionName")
        if not name:
            continue
        known: Known = {}
        for native, key in SLURM_FIELDS.items():
            if native not in fields:
                continue
            raw = fields[native]
            if key in ("max_time", "default_time"):
                value = None if raw in ("NONE", "N/A", "") else raw
                known[key] = (value, native)
                known[f"{key}_s"] = (
                    parse_slurm_duration(raw) if value not in (None, "UNLIMITED") else None,
                    native)
            elif key in ("allow_accounts", "allow_qos", "allow_groups"):
                known[key] = (raw.split(",") if raw not in ("", "(null)") else None, native)
            else:
                known[key] = (_slurm_value(raw), native)
        result[name] = known
    return result


def slurm_limits() -> Tuple[Dict[str, Known], Optional[Dict[str, Any]]]:
    stdout, error = _query(["scontrol", "show", "partition", "-o"])
    return (parse_slurm_partitions(stdout) if stdout is not None else {}), error


def attach_slurm_limits(entries: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Give sinfo's partition entries their ``scontrol`` limits; the error if it failed."""
    per_partition, error = slurm_limits()
    for entry in entries:
        known = per_partition.get(entry["partition"])
        missing = error or (None if known is not None else {
            "command": SLURM_COMMAND, "exit_code": 0,
            "output": f"partition {entry['partition']} is not in the output"})
        entry.update(finish_limits("slurm", SLURM_COMMAND, known, missing))
    return error


# ----------------------------------------------------------------------- PBS

PBS_COMMAND = "qstat -Qf"


def parse_pbs_status(text: str, header: str = "Queue") -> Dict[str, Dict[str, str]]:
    """``qstat -Qf`` / ``qstat -Bf`` text: attributes per object.

    Attributes are ``    name = value``. Long values wrap onto lines that
    start with a tab (or the 8 spaces a copy turns it into), sometimes inside
    a token, so continuations are joined as they are.
    """
    objects: Dict[str, Dict[str, str]] = {}
    current: Optional[Dict[str, str]] = None
    last: Optional[str] = None
    for raw in text.splitlines():
        if not raw.strip():
            continue
        if raw.startswith(f"{header}: ") or raw.startswith(f"{header}:\t"):
            current = objects.setdefault(raw.split(":", 1)[1].strip(), {})
            last = None
        elif current is None:
            continue
        elif (raw.startswith("\t") or raw.startswith(" " * 8)) and last is not None:
            current[last] += raw.strip()
        elif " = " in raw:
            key, value = raw.strip().split(" = ", 1)
            current[key.strip()] = value.strip()
            last = key.strip()
    return objects


def _pbs_seconds(text: str) -> Optional[int]:
    """Seconds for a PBS walltime, ``[[hours:]minutes:]seconds[.ms]``."""
    parts = text.strip().split(":")
    if not parts or len(parts) > 3:
        return None
    try:
        numbers = [float(part) for part in parts]
    except ValueError:
        return None
    seconds = 0.0
    for number in numbers:
        seconds = seconds * 60 + number
    return int(seconds)


def _pbs_bool(text: Optional[str]) -> Optional[bool]:
    if text is None:
        return None
    return text.strip().lower() in ("true", "t", "1", "yes", "y")


def pbs_known(queue: Dict[str, str], server: Dict[str, str]) -> Known:
    """Known limits for one PBS queue; unset queue limits inherit the server's."""
    known: Known = {}

    def pick(attribute: str) -> Optional[Tuple[str, str]]:
        if attribute in queue:
            return queue[attribute], attribute
        if attribute in server:
            return server[attribute], f"server {attribute}"
        return None

    for key, attribute in (("max_time", "resources_max.walltime"),
                           ("default_time", "resources_default.walltime")):
        found = pick(attribute)
        if found:
            known[key] = (found[0], found[1])
            known[f"{key}_s"] = (_pbs_seconds(found[0]), found[1])
    for key, attribute in (("min_nodes", "resources_min.nodect"),
                           ("max_nodes", "resources_max.nodect")):
        found = pick(attribute)
        if found:
            known[key] = (_number(found[0]), found[1])
    if "max_nodes" not in known:
        found = pick("resources_max.nodes")
        match = re.fullmatch(r"(\d+)(:.*)?", found[0]) if found else None
        if found and match:
            known["max_nodes"] = (int(match.group(1)), found[1])
    enabled, started = _pbs_bool(queue.get("enabled")), _pbs_bool(queue.get("started"))
    if enabled is not None and started is not None:
        known["state"] = (_state(enabled, started), "enabled,started")
    acl = _pbs_bool(queue.get("acl_group_enable"))
    if acl is True and queue.get("acl_groups"):
        known["allow_groups"] = (queue["acl_groups"].split(","), "acl_groups")
    elif acl is False:
        known["allow_groups"] = (["ALL"], "acl_group_enable")
    for key, attribute in (("total_nodes", "resources_available.nodect"),
                           ("total_cpus", "resources_available.ncpus"),
                           ("priority_tier", "Priority")):
        if attribute in queue:
            known[key] = (_number(queue[attribute]), attribute)
    return known


def pbs_entries(queues_text: str, server_text: Optional[str]) -> List[Dict[str, Any]]:
    servers = parse_pbs_status(server_text or "", "Server")
    server = next(iter(servers.values()), {})
    default_queue = server.get("default_queue")
    entries = []
    for name, queue in parse_pbs_status(queues_text).items():
        routes = queue.get("route_destinations")
        entries.append(_entry(
            "pbs", PBS_COMMAND, name, pbs_known(queue, server),
            (name == default_queue) if default_queue else None,
            {"queue_type": queue.get("queue_type"),
             "route_destinations": routes.split(",") if routes else None,
             "from_route_only": _pbs_bool(queue.get("from_route_only"))}))
    return entries


def pbs_partitions() -> Tuple[List[Dict[str, Any]], Optional[Dict[str, Any]]]:
    queues, error = _query(["qstat", "-Qf"])
    if queues is None:
        return [], error
    server, _server_error = _query(["qstat", "-Bf"])
    entries = pbs_entries(queues, server)
    nodes, command, node_error = read_nodes(PBS_NODE_QUERIES, parse_pbsnodes)
    attach_nodes("pbs", entries, nodes, command, "state", node_error)
    return entries, None


#: ``-F json`` (PBS Pro 18+, OpenPBS) first; Torque and older PBS print text
PBS_NODE_QUERIES: Tuple[List[str], ...] = (
    ["pbsnodes", "-a", "-F", "json"],
    ["pbsnodes", "-a"],
)
_PBS_BUSY = {"job-busy", "job-exclusive", "job-sharing", "resv-exclusive"}


def _flatten(attributes: Dict[str, Any], prefix: str = "") -> Dict[str, str]:
    flat: Dict[str, str] = {}
    for key, value in attributes.items():
        if isinstance(value, dict):
            flat.update(_flatten(value, f"{prefix}{key}."))
        else:
            flat[f"{prefix}{key}"] = (",".join(map(str, value)) if isinstance(value, list)
                                      else str(value))
    return flat


def _pbs_node(name: str, attributes: Dict[str, str]) -> Node:
    """One vnode: PBS Pro ``resources_available.*``, else Torque ``np``/``gpus``/``status``."""
    states = {item.strip() for item in attributes["state"].split(",") if item.strip()}
    if states and states <= {"free"} | _PBS_BUSY:
        busy = (states & _PBS_BUSY or attributes.get("jobs", "").strip()
                or _int(attributes.get("resources_assigned.ncpus")))
        state = "allocated" if busy else "idle"
    else:
        state = "other"
    node: Node = {"name": name, "state": state, "fields": {},
                  "queues": {attributes["queue"]} if attributes.get("queue") else set()}
    physmem = re.search(r"(?:^|,)physmem=([^,]+)", attributes.get("status", ""))
    if physmem:
        attributes = {**attributes, "status physmem": physmem.group(1)}
    for key, natives, convert in (
        ("cpus_per_node", ("resources_available.ncpus", "np"), _int),
        ("memory_mb_per_node", ("resources_available.mem", "status physmem"), _size_mb),
        ("gpus_per_node", ("resources_available.ngpus", "gpus"), _int),
    ):
        for native in natives:
            value = convert(attributes[native]) if native in attributes else None
            if value is not None:
                node[key], node["fields"][key] = value, native
                break
    # the node's resources were listed and name no GPU: the scheduler has none to give
    torque = "np" in attributes
    if "gpus_per_node" not in node and (torque or any(
            key.startswith("resources_available.") for key in attributes)):
        node["gpus_per_node"] = 0
        node["fields"]["gpus_per_node"] = ("gpus" if torque else "resources_available.ngpus") + " absent"
    return node


def parse_pbsnodes(text: str) -> List[Node]:
    """``pbsnodes -a`` (text or ``-F json``): one node per host.

    Vnodes that share ``resources_available.host`` are one node: their
    resources add up and the node takes its busiest state.
    """
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    raw: Dict[str, Dict[str, str]] = {}
    if isinstance(data, dict) and isinstance(data.get("nodes"), dict):
        raw = {str(name): _flatten(attributes) for name, attributes in data["nodes"].items()
               if isinstance(attributes, dict)}
    else:
        current: Optional[Dict[str, str]] = None
        for line in text.splitlines():
            if not line.strip():
                continue
            if not line[:1].isspace():
                current = raw.setdefault(line.strip(), {})
            elif current is not None and "=" in line:
                key, _, value = line.partition("=")
                current[key.strip()] = value.strip()
    hosts: Dict[str, Node] = {}
    for name, attributes in raw.items():
        if "state" not in attributes:
            continue
        node = _pbs_node(name, attributes)
        host = attributes.get("resources_available.host") or name
        if host not in hosts:
            hosts[host] = node
            continue
        merged = hosts[host]
        if _STATE_ORDER[node["state"]] > _STATE_ORDER[merged["state"]]:
            merged["state"] = node["state"]
        merged["queues"] |= node["queues"]
        for key in _SHAPE_KEYS:
            if node.get(key) is not None:
                merged[key] = (merged.get(key) or 0) + node[key]
                if merged["fields"].get(key, " absent").endswith(" absent"):
                    merged["fields"][key] = node["fields"][key]
    return list(hosts.values())


# ----------------------------------------------------------------------- LSF

LSF_COMMAND = "bqueues -l"
_LSF_STATES = {("Open", True): "UP", ("Open", False): "DOWN",
               ("Closed", True): "DRAIN", ("Closed", False): "INACTIVE"}


def _lsf_block(header: str, values: str) -> Dict[str, str]:
    """One limits block: values sit under their header names, right-aligned."""
    spans = list(re.finditer(r"\S+", header))
    result: Dict[str, str] = {}
    for index, span in enumerate(spans):
        start = spans[index - 1].end() if index else 0
        end = span.end() if index + 1 < len(spans) else len(values)
        result[span.group()] = values[start:end].strip()
    return result


def parse_bqueues_long(text: str) -> Dict[str, Dict[str, Any]]:
    """``bqueues -l``: per queue its statistics row, limits, users and hosts."""
    queues: Dict[str, Dict[str, Any]] = {}
    for block in re.split(r"(?m)^QUEUE:\s*", text)[1:]:
        lines = block.splitlines()
        queue: Dict[str, Any] = {"params": {}, "default": {}, "maximum": {},
                                 "users": None, "hosts": None}
        queues[lines[0].strip()] = queue
        section: Optional[str] = None
        index = 1
        while index < len(lines):
            line = lines[index]
            stripped = line.strip()
            if stripped == "PARAMETERS/STATISTICS" and index + 2 < len(lines):
                queue["params"] = dict(zip(lines[index + 1].split(), lines[index + 2].split()))
                index += 2
            elif stripped in ("DEFAULT LIMITS:", "MAXIMUM LIMITS:"):
                section = "default" if stripped.startswith("DEFAULT") else "maximum"
            elif stripped.startswith("USERS:"):
                queue["users"] = stripped.split(":", 1)[1].split()
                section = None
            elif stripped.startswith("HOSTS:"):
                queue["hosts"] = stripped.split(":", 1)[1].split()
                section = None
            elif stripped and not line[:1].isspace():
                section = None
            elif (section and re.fullmatch(r"[A-Z_]+( +[A-Z_]+)*", stripped)
                  and index + 1 < len(lines) and lines[index + 1].strip()):
                queue[section].update(_lsf_block(line, lines[index + 1]))
                index += 1
            index += 1
    return queues


def _lsf_minutes(text: str) -> Optional[int]:
    match = re.match(r"\s*(\d+(?:\.\d+)?)\s*min\b", text)
    return int(float(match.group(1)) * 60) if match else None


def lsf_known(queue: Dict[str, Any]) -> Known:
    known: Known = {}
    for key, section in (("max_time", "maximum"), ("default_time", "default")):
        value = queue[section].get("RUNLIMIT")
        if value:
            known[key] = (value, f"{section.upper()} LIMITS RUNLIMIT")
            known[f"{key}_s"] = (_lsf_minutes(value), f"{section.upper()} LIMITS RUNLIMIT")
    hosts = queue["maximum"].get("HOSTLIMIT_PER_JOB")
    if hosts:
        known["max_nodes"] = (_number(hosts), "MAXIMUM LIMITS HOSTLIMIT_PER_JOB")
    status = queue["params"].get("STATUS")
    if status and ":" in status:
        opened, active = status.split(":", 1)
        state = _LSF_STATES.get((opened, active == "Active"))
        if state:
            known["state"] = (state, "STATUS")
    if queue["params"].get("PRIO"):
        known["priority_tier"] = (_number(queue["params"]["PRIO"]), "PRIO")
    users = queue["users"]
    if users == ["all"]:
        known["allow_groups"] = (["ALL"], "USERS")
    elif users and all(user.endswith("/") for user in users):
        known["allow_groups"] = ([user.rstrip("/") for user in users], "USERS")
    return known


def parse_bparams_default_queues(text: str) -> Optional[List[str]]:
    for line in (text or "").splitlines():
        if line.strip().startswith("Default Queues:"):
            return line.split(":", 1)[1].split()
    return None


def lsf_entries(queues_text: str, params_text: Optional[str]) -> List[Dict[str, Any]]:
    defaults = parse_bparams_default_queues(params_text or "")
    return [
        _entry("lsf", LSF_COMMAND, name, lsf_known(queue),
               (name in defaults) if defaults is not None else None)
        for name, queue in parse_bqueues_long(queues_text).items()
    ]


def lsf_partitions() -> Tuple[List[Dict[str, Any]], Optional[Dict[str, Any]]]:
    queues, error = _query(["bqueues", "-l"])
    if queues is None:
        return [], error
    params, _params_error = _query(["bparams"])
    entries = lsf_entries(queues, params)
    nodes, command, node_error = read_nodes((["bhosts", "-w"],), parse_bhosts)
    if nodes is not None:
        node_error = lsf_shape(nodes)
        lsf_queue_hosts(parse_bqueues_long(queues), nodes)
    attach_nodes("lsf", entries, nodes, command, "STATUS", node_error)
    return entries, None


#: ``bhosts -w`` STATUS of a host that runs jobs and takes no more
_LSF_FULL = {"closed_Full", "closed_Excl", "closed_cu_excl"}


def _table(text: str) -> Tuple[List[str], List[List[str]]]:
    lines = [line.split() for line in text.splitlines() if line.strip()]
    return (lines[0], lines[1:]) if lines else ([], [])


def parse_bhosts(text: str) -> List[Node]:
    """``bhosts -w``: each server host's state from STATUS and NJOBS."""
    header, rows = _table(text)
    if header[:2] != ["HOST_NAME", "STATUS"]:
        return []
    nodes = []
    for row in rows:
        values = dict(zip(header, row))
        status, jobs = values.get("STATUS", ""), _int(values.get("NJOBS")) or 0
        if status == "ok":
            state = "allocated" if jobs else "idle"
        elif status in _LSF_FULL or (status == "closed" and jobs):
            state = "allocated"
        else:
            state = "other"
        nodes.append({"name": row[0], "state": state, "queues": set(), "fields": {}})
    return nodes


def parse_lshosts(text: str) -> Dict[str, Dict[str, Tuple[Any, str]]]:
    """``lshosts -w``: per host its ncpus and maxmem."""
    header, rows = _table(text)
    shapes: Dict[str, Dict[str, Tuple[Any, str]]] = {}
    for row in rows if header[:1] == ["HOST_NAME"] else []:
        values = dict(zip(header, row))
        shape: Dict[str, Tuple[Any, str]] = {}
        for key, column, convert in (
            ("cpus_per_node", "ncpus", _int),
            ("memory_mb_per_node", "maxmem", lambda text: _size_mb(text, bare=None)),
        ):
            value = convert(values.get(column))
            if value is not None:
                shape[key] = (value, f"lshosts {column}")
        shapes[row[0]] = shape
    return shapes


def parse_lshosts_gpu(text: str) -> Optional[Dict[str, int]]:
    """``lshosts -gpu -w``: GPUs per host (one row per GPU; a GPU host's
    later rows leave HOST_NAME blank)."""
    lines = [line for line in text.splitlines() if line.strip()]
    if not lines or lines[0].split()[:2] != ["HOST_NAME", "gpu_id"]:
        return {} if re.search(r"no\s+gpu", text, re.IGNORECASE) else None
    counts: Dict[str, int] = {}
    host: Optional[str] = None
    for line in lines[1:]:
        if not line[:1].isspace():
            host = line.split()[0]
        if host is not None:
            counts[host] = counts.get(host, 0) + 1
    return counts


def lsf_shape(nodes: List[Node]) -> Optional[Dict[str, Any]]:
    """Fill hosts' cores, memory and GPUs from ``lshosts``; the first failed read."""
    error: Optional[Dict[str, Any]]
    stdout, error = _query(["lshosts", "-w"])
    shapes = parse_lshosts(stdout) if stdout is not None else {}
    gpu_out, gpu_error = _query(["lshosts", "-gpu", "-w"])
    gpus = parse_lshosts_gpu(gpu_out) if gpu_out is not None else None
    if gpus is None and gpu_error is None:
        gpu_error = {"command": "lshosts -gpu -w", "exit_code": 0,
                     "output": "no GPU table in the output: " + (gpu_out or "")[:1024]}
    for node in nodes:
        for key, (value, native) in shapes.get(node["name"], {}).items():
            node[key], node["fields"][key] = value, native
        if gpus is not None:
            # the table lists every GPU LSF sees, so a host it omits has none
            node["gpus_per_node"] = gpus.get(node["name"], 0)
            node["fields"]["gpus_per_node"] = "lshosts -gpu"
    return error or gpu_error


def lsf_queue_hosts(queues: Dict[str, Dict[str, Any]], nodes: List[Node]) -> None:
    """Tie hosts to a queue whose ``HOSTS`` names only hosts (``host+2`` preference
    kept). ``all``, host groups (``name/``) and exclusions leave the queue untied."""
    by_name = {node["name"]: node for node in nodes}
    for name, queue in queues.items():
        hosts = [re.sub(r"\+\d*$", "", host) for host in queue.get("hosts") or []]
        if hosts and all(host in by_name for host in hosts):
            for host in hosts:
                by_name[host]["queues"].add(name)


# ---------------------------------------------------------------------- Flux

_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_FLUX_YES = {"✔": True, "y": True, "✗": False, "n": False, "⏸": False, "p": False}
_FSD = {"": 1, "ms": 0.001, "s": 1, "m": 60, "h": 3600, "d": 86400}


def _flux_seconds(text: str) -> Optional[int]:
    match = re.fullmatch(r"(\d+(?:\.\d+)?)(ms|s|m|h|d)?", text)
    return int(float(match.group(1)) * _FSD[match.group(2) or ""]) if match else None


def _flux_time(text: str, column: str) -> Known:
    if text == "inf":
        return {"value": ("UNLIMITED", column), "seconds": (None, column)}
    return {"value": (text, column), "seconds": (_flux_seconds(text), column)}


def parse_flux_queue_list(text: str) -> List[Dict[str, Optional[str]]]:
    """``flux queue list`` rows keyed by heading (colour codes removed)."""
    lines = [_ANSI.sub("", line).rstrip() for line in text.splitlines() if line.strip()]
    if not lines:
        return []
    header = lines[0].split()
    rows = []
    for line in lines[1:]:
        values: List[Optional[str]] = list(line.split())
        if "PARENT" in header and len(values) == len(header) - 1:
            values.insert(header.index("PARENT"), None)
        if len(values) == len(header):
            rows.append(dict(zip(header, values)))
    return rows


def flux_known(row: Dict[str, Optional[str]], nodes_field: str = "limits.range.nnodes") -> Known:
    known: Known = {}
    for key, column in (("max_time", "TLIMIT"), ("default_time", "TDEFAULT")):
        if row.get(column):
            parsed = _flux_time(str(row[column]), column)
            known[key], known[f"{key}_s"] = parsed["value"], parsed["seconds"]
    nodes = row.get("NNODES")
    if nodes:
        low, _, high = nodes.partition("-")
        known["min_nodes"] = (_number(low), nodes_field)
        high = high or low
        known["max_nodes"] = ("UNLIMITED" if high == "inf" else _number(high), nodes_field)
    enabled = _FLUX_YES.get(row.get("EN") or "")
    started = _FLUX_YES.get(row.get("ST") or "")
    if enabled is not None and started is not None:
        known["state"] = (_state(enabled, started), "EN,ST")
    return known


def flux_entries(text: str, command: str,
                 nodes_field: str = "limits.range.nnodes") -> List[Dict[str, Any]]:
    entries = []
    for row in parse_flux_queue_list(text):
        name = row.get("QUEUE")
        # without named queues Flux has one anonymous queue and no QUEUE column
        default = True if name is None else name.endswith("*")
        entries.append(_entry("flux", command, name.rstrip("*") if name else None,
                              flux_known(row, nodes_field), default,
                              {"parent": row.get("PARENT")} if "PARENT" in row else None))
    return entries


#: the configured (policy) limits, without the built-in formats' 8-character
#: queue-name cut; ``?:`` drops the column when there are no named queues
FLUX_FORMAT = ("?:{queuem} {enabled.ascii} {started.ascii} {defaults.timelimit!F} "
               "{limits.timelimit!F} {limits.range.nnodes}")

#: (argv, native field of NNODES); older flux-core releases fall through to
#: the named ``policy`` format, then to the default (effective-range) table
FLUX_QUERIES: Tuple[Tuple[List[str], str], ...] = (
    (["flux", "queue", "list", "-o", FLUX_FORMAT], "limits.range.nnodes"),
    (["flux", "queue", "list", "-o", "policy"], "limits.range.nnodes"),
    (["flux", "queue", "list"], "limits.range.effective.nnodes"),
)


def flux_partitions() -> Tuple[List[Dict[str, Any]], Optional[Dict[str, Any]]]:
    error: Optional[Dict[str, Any]] = None
    for argv, nodes_field in FLUX_QUERIES:
        stdout, error = _query(argv)
        if stdout is not None and "NNODES" in stdout.split("\n", 1)[0]:
            entries = flux_entries(stdout, " ".join(argv), nodes_field)
            nodes, command, node_error = read_nodes(FLUX_NODE_QUERIES, parse_flux_resource_list)
            if nodes is not None:
                node_error = flux_shape(nodes)
            attach_nodes("flux", entries, nodes, command, "state", node_error)
            return entries, None
        if stdout is not None:
            error = {"command": " ".join(argv), "exit_code": 0, "output": stdout[:1024]}
    return [], error


#: the scheduler view per broker rank; flux-core without the ``queue`` field
#: falls back to ranks alone (every queue then gets every node)
FLUX_NODE_QUERIES: Tuple[List[str], ...] = (
    ["flux", "resource", "list", "-n", "-o", "{state} {ranks} {queue}"],
    ["flux", "resource", "list", "-n", "-o", "{state} {ranks}"],
)
_FLUX_STATES = {"free": "idle", "allocated": "allocated", "down": "other"}


def parse_flux_resource_list(text: str) -> List[Node]:
    """``flux resource list -o "{state} {ranks} {queue}"``: one node per rank.

    A rank with some cores free and some allocated is in both rows, so it
    counts allocated (sinfo's mixed); a down rank (drained, offline) is other.
    """
    ranks: Dict[int, Node] = {}
    for line in text.splitlines():
        parts = _ANSI.sub("", line).split(None, 2)
        if len(parts) < 2 or parts[0] not in _FLUX_STATES:
            continue
        state = _FLUX_STATES[parts[0]]
        queues = {queue for queue in (parts[2] if len(parts) > 2 else "").split(",") if queue}
        for rank in _idset(parts[1]):
            node = ranks.setdefault(rank, {"name": str(rank), "state": state,
                                           "queues": set(), "fields": {}})
            if _STATE_ORDER[state] > _STATE_ORDER[node["state"]]:
                node["state"] = state
            node["queues"] |= queues
    return [ranks[rank] for rank in sorted(ranks)]


def parse_flux_r(text: str) -> Dict[int, Tuple[int, int]]:
    """``flux resource R`` (RFC 20): ``(cores, gpus)`` per broker rank."""
    shapes: Dict[int, Tuple[int, int]] = {}
    for item in json.loads(text)["execution"]["R_lite"]:
        children = item.get("children") or {}
        shape = (len(_idset(str(children.get("core", "")))),
                 len(_idset(str(children.get("gpu", "")))))
        for rank in _idset(str(item["rank"])):
            shapes[rank] = shape
    return shapes


def flux_shape(nodes: List[Node]) -> Optional[Dict[str, Any]]:
    """Fill ranks' cores and GPUs from ``flux resource R``; its error if that failed.

    Flux schedules cores (hwloc Cores), so ``cpus_per_node`` is the core
    count. Flux tracks no memory.
    """
    stdout, error = _query(["flux", "resource", "R"])
    if stdout is None:
        return error
    try:
        shapes = parse_flux_r(stdout)
    except (ValueError, KeyError, TypeError, AttributeError):
        return {"command": "flux resource R", "exit_code": 0,
                "output": "not an RFC 20 resource set: " + stdout[:1024]}
    for node in nodes:
        shape = shapes.get(int(node["name"]))
        if shape is not None:
            for key, value, native in (("cpus_per_node", shape[0], "R_lite core"),
                                       ("gpus_per_node", shape[1], "R_lite gpu")):
                node[key], node["fields"][key] = value, native
    return None


#: provider -> reader for schedulers JARVIS reads queues from but cannot submit to
QUEUE_READERS: Dict[str, Callable[[], Tuple[List[Dict[str, Any]], Optional[Dict[str, Any]]]]] = {
    "pbs": pbs_partitions,
    "lsf": lsf_partitions,
    "flux": flux_partitions,
}
