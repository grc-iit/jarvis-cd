"""The scheduler block maps onto one PSI/J job that covers every package slice."""
import subprocess
import sys
from pathlib import Path

import pytest

from jarvis_cd.core.scheduler import Scheduler, node_shape
from jarvis_cd.submit import entry as entry_module
from jarvis_cd.submit.entry import Entry, _parser, allocation_hosts


def _mapping(tmp_path: Path, **spec):
    return Scheduler({"name": "slurm", **spec}, tmp_path, pipeline_name="demo")._mapping


def test_scheduler_keys_land_on_psij_fields(tmp_path):
    mapping = _mapping(
        tmp_path, job_name="gs", nodes=2, ntasks_per_node=4, cpus_per_task=2,
        exclusive=True, mem="8G", time="01:30:00", partition="compute",
        account="proj", reservation="res1", qos="debug", gres="gpu:1",
        sbatch_args=["--hint=nomultithread"])
    resources = mapping["resources"]
    assert (resources["node_count"], resources["processes_per_node"],
            resources["cpu_cores_per_process"]) == (2, 4, 2)
    assert resources["exclusive_node_use"] is True
    assert resources["memory"] == 8 * 1024 ** 3
    assert mapping["attributes"] == {
        "queue_name": "compute", "account": "proj", "reservation_id": "res1",
        "duration_seconds": 5400}
    assert mapping["name"] == "gs"
    assert mapping["custom_attributes"]["slurm.qos"] == "debug"
    assert mapping["custom_attributes"]["slurm.gres"] == "gpu:1"
    assert mapping["custom_attributes"]["slurm.hint"] == "nomultithread"


@pytest.mark.parametrize("spec", [
    {"array": "0-3"},
    {"hetjob": "yes"},
    {"clusters": "other"},
    {"sbatch_args": ["--array=0-3"]},
    {"output": "/scratch/job-%j.out"},
    {"ntasks": 5, "nodes": 2, "ntasks_per_node": 2},
    {"constraint": True},
])
def test_unsupported_requests_are_refused(tmp_path, spec):
    with pytest.raises(ValueError):
        _mapping(tmp_path, **spec)


def _package(pkg_id, **config):
    return {"pkg_id": pkg_id, "config": config}


def test_node_count_covers_every_slice_and_largest_per_node_demand():
    packages = [
        _package("sim", host_slice="0:4", nprocs=16),
        _package("viz", host_slice="4:6", ppn=8),
        _package("own", hostfile="/etc/hosts", host_slice="0:64"),
    ]
    nodes, per_node, problems = node_shape(packages, declared_nodes=2)
    assert (nodes, per_node, problems) == (6, 8, [])
    assert node_shape(packages, declared_nodes=10)[0] == 10


def test_slice_that_selects_no_node_is_reported():
    nodes, _per_node, problems = node_shape([_package("bad", host_slice="3:1")], 2)
    assert nodes == 2
    assert problems and problems[0]["pkg_id"] == "bad"


def test_ranks_at_their_ppn_size_the_allocation():
    assert node_shape([_package("wx", nprocs=8, ppn=4)], None)[:2] == (2, 4)
    shaped = node_shape([_package("a", nprocs=4, ppn=2), _package("b", host_slice="-3:", nprocs=3, ppn=1)], None)
    assert shaped == (3, 2, [])
    nodes, _per_node, problems = node_shape([_package("narrow", host_slice="0:1", nprocs=8, ppn=4)], None)
    assert nodes == 1 and problems[0]["pkg_id"] == "narrow"


def test_allocation_hosts_dedupes_in_allocation_order(tmp_path):
    nodefile = tmp_path / "nodes"
    nodefile.write_text("n3\nn3\nn1\nn1\nn2\n", encoding="utf-8")
    assert allocation_hosts(str(nodefile), "-ib") == ["n3-ib", "n1-ib", "n2-ib"]
    assert allocation_hosts("n2 n1 n2") == ["n2", "n1"]
    assert allocation_hosts(None) == ["localhost"]


def test_local_job_runs_on_the_hosts_sealed_at_submit(tmp_path):
    local = Scheduler({"name": "local"}, tmp_path, pipeline_name="demo", pipeline_yaml="p.yaml",
                      local_hosts=["vm-0", "vm-1", "vm-2"])
    local.write_script()
    nodefile = tmp_path / Scheduler.LOCAL_NODEFILE_NAME
    arguments = local.entry_arguments()
    assert arguments[arguments.index("--nodefile") + 1] == str(nodefile)
    assert allocation_hosts(str(nodefile)) == ["vm-0", "vm-1", "vm-2"]
    batch = Scheduler({"name": "slurm"}, tmp_path / "b", pipeline_name="demo", pipeline_yaml="p.yaml",
                      local_hosts=["vm-0"])
    assert "--nodefile" not in batch.entry_arguments()


def _stopping_entry(tmp_path, monkeypatch, stop_wait):
    """An entry whose ``ppl stop`` only writes the ABORT file an application polls."""
    abort = tmp_path / "ABORT"
    recorded = {}

    def fake_stop(commands, env, timeout=None):
        abort.touch()
        return 0

    def record(self, phase, **fields):
        recorded[phase] = fields
        return None

    monkeypatch.setattr(entry_module, "_run_steps", fake_stop)
    monkeypatch.setattr(Entry, "_record_termination", record)
    arguments = _parser().parse_args([
        "--provider", "local", "--work-dir", str(tmp_path), "--hostfile",
        str(tmp_path / "hostfile"), "--pipeline-yaml", "p.yaml",
        "--stop-wait", str(stop_wait), "--stop-grace", "5"])
    return Entry(arguments), abort, recorded


def test_stop_request_lets_the_application_end_on_its_own(tmp_path, monkeypatch):
    entry, abort, recorded = _stopping_entry(tmp_path, monkeypatch, stop_wait=30)
    # Notices the stop only on its next poll, well after ppl stop returns.
    script = ("import pathlib, sys, time\n"
              f"abort = pathlib.Path({str(abort)!r})\n"
              "while not abort.exists():\n"
              "    time.sleep(0.1)\n"
              "time.sleep(1.5)\n"
              "sys.exit(0)\n")
    child = subprocess.Popen([sys.executable, "-c", script], start_new_session=True)
    assert entry.terminate(child, None, by_file=True) == 0
    assert child.returncode == 0
    stopped = recorded["stopped"]
    assert stopped["child_ended"] == "on_its_own"
    assert stopped["child_return_code"] == 0
    assert stopped["stop_wait"] == 30


def test_stop_request_signals_an_application_that_does_not_end(tmp_path, monkeypatch):
    entry, _abort, recorded = _stopping_entry(tmp_path, monkeypatch, stop_wait=1)
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                             start_new_session=True)
    assert entry.terminate(child, None, by_file=True) == 0
    assert recorded["stopped"]["child_ended"] == "after_term"
    assert child.returncode != 0


def test_a_timed_out_stop_is_recorded_before_any_signal_and_is_not_clean(tmp_path, monkeypatch):
    entry, _abort, recorded = _stopping_entry(tmp_path, monkeypatch, stop_wait=30)
    monkeypatch.setattr(entry_module, "_run_steps", lambda commands, env, timeout=None: 124)
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                             start_new_session=True)
    assert entry.terminate(child, None, by_file=True) == 1
    assert list(recorded) == ["received", "stop_ended", "stopped"]
    assert recorded["stop_ended"]["stop_timed_out"] is True
    assert recorded["stop_ended"]["stop_reached"] == []
    assert recorded["stopped"]["child_ended"] == "after_term"
    assert recorded["stopped"]["stop_wait"] is None
