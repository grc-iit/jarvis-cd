"""Thread counts per rank at MPI launch (OMP/OPENBLAS/MKL_NUM_THREADS)."""
import os
from unittest.mock import patch

import pytest

from jarvis_cd.shell.exec_info import MpiExecInfo
from jarvis_cd.shell.mpi_exec import CrayMpichExec, IntelMpiExec, MpichExec, OpenMpiExec
from jarvis_cd.util import placement
from jarvis_cd.util.hostfile import Hostfile
from jarvis_cd.util.placement import THREAD_VARIABLES, rank_threads

SLURM = {
    "SLURM_JOB_ID": "29114",
    "SLURM_JOB_NODELIST": "ares-comp-[21-22]",
    "SLURM_JOB_CPUS_PER_NODE": "40(x2)",
}


@pytest.fixture(autouse=True)
def _no_smt(monkeypatch):
    """One hardware thread per core unless a test says otherwise."""
    monkeypatch.setattr(placement, "node_threads_per_core",
                        lambda: {"value": 1, "source": "test"})
    monkeypatch.setattr(placement, "node_cores_per_package", lambda: 40)


def test_threads_count_whole_cores_on_smt_nodes(monkeypatch):
    monkeypatch.setattr(placement, "node_threads_per_core",
                        lambda: {"value": 2, "source": "sysfs"})
    env = {}
    # --ntasks-per-core=1: 16 ranks per node own 16 cores = 32 CPUs
    record = rank_threads(32, 16, ["ares-comp-21", "ares-comp-22"], env,
                          {**SLURM, "SLURM_JOB_CPUS_PER_NODE": "32(x2)"})
    assert record["cpus_per_rank"] == 2
    assert record["threads_per_core"] == {"value": 2, "source": "sysfs"}
    assert record["threads_per_rank"] == 1
    assert env["OMP_NUM_THREADS"] == "1"
    env = {}
    record = rank_threads(4, 4, ["ares-comp-21"], env, {**SLURM, "SLURM_CPUS_PER_TASK": "8"})
    assert record["threads_per_rank"] == 4


def test_cpus_per_node_divided_by_ranks_per_node():
    env = {}
    record = rank_threads(32, 16, ["ares-comp-21", "ares-comp-22"], env, SLURM)
    assert record["threads_per_rank"] == 2
    assert record["ranks_per_node"] == 16
    assert record["cpus"]["source"] == "SLURM_JOB_CPUS_PER_NODE"
    assert {k: env[k] for k in THREAD_VARIABLES} == dict.fromkeys(THREAD_VARIABLES, "2")
    assert record["set"] == dict.fromkeys(THREAD_VARIABLES, "2")
    assert record["kept"] == {}


def test_ranks_per_node_from_nprocs_when_no_ppn():
    env = {}
    record = rank_threads(8, None, ["ares-comp-21", "ares-comp-22"], env, SLURM)
    assert record["ranks_per_node"] == 4
    assert env["OMP_NUM_THREADS"] == "10"


def test_cpus_per_task_wins():
    env = {}
    record = rank_threads(4, 4, ["ares-comp-21"], env,
                          {**SLURM, "SLURM_CPUS_PER_TASK": "5"})
    assert record["cpus"]["source"] == "SLURM_CPUS_PER_TASK"
    assert env["OMP_NUM_THREADS"] == "5"


def test_oversubscribed_floor_is_one():
    env = {}
    rank_threads(64, 64, ["ares-comp-21"], env, SLURM)
    assert env["MKL_NUM_THREADS"] == "1"


def test_package_and_person_values_are_kept():
    env = {"OMP_NUM_THREADS": "4"}
    record = rank_threads(32, 16, ["ares-comp-21"], env,
                          {**SLURM, "OPENBLAS_NUM_THREADS": "1"})
    assert env["OMP_NUM_THREADS"] == "4"
    assert env["OPENBLAS_NUM_THREADS"] == "1"
    assert env["MKL_NUM_THREADS"] == "2"
    assert record["kept"] == {
        "OMP_NUM_THREADS": {"value": "4", "from": "rank_env"},
        "OPENBLAS_NUM_THREADS": {"value": "1", "from": "environment"},
    }
    assert record["set"] == {"MKL_NUM_THREADS": "2"}


def test_off_switch_and_outside_allocation_set_nothing():
    env = {"JARVIS_MPI_THREADS": "off"}
    record = rank_threads(32, 16, ["ares-comp-21"], env, SLURM)
    assert record["disabled"] is True
    assert not any(k in env for k in THREAD_VARIABLES)
    env = {}
    assert rank_threads(32, 16, ["localhost"], env, {}) is None
    assert env == {}


def test_launch_passes_threads_to_ranks_and_records_them():
    hostfile = Hostfile(hosts=["ares-comp-21"], find_ips=False)
    package_env = {"TEST_VAR": "x"}
    info = MpiExecInfo(nprocs=4, ppn=4, hostfile=hostfile, env=package_env,
                       dry_run=True)
    environ = {k: v for k, v in os.environ.items() if k not in THREAD_VARIABLES}
    environ.update(SLURM, SLURM_JOB_NODELIST="ares-comp-21",
                   SLURM_JOB_CPUS_PER_NODE="40", SLURM_NTASKS_PER_NODE="4")
    with patch.dict(os.environ, environ, clear=True), \
            patch.object(OpenMpiExec, "_collect_launch_net", return_value=None):
        launch = OpenMpiExec("./myapp", info)
    assert '-x OMP_NUM_THREADS="10"' in launch.get_cmd()
    assert launch.threads["set"]["OPENBLAS_NUM_THREADS"] == "10"
    assert launch.placement["threads"] is launch.threads
    assert launch.launch_record()["threads"]["threads_per_rank"] == 10
    assert "OMP_NUM_THREADS" not in package_env


def _launch(cls, ppn=1, mpi_cmd=None, env=None, extra=None):
    """A dry-run launch of 2 ranks on 2 hosts with 40 CPUs each."""
    hosts = ["ares-comp-21", "ares-comp-22"]
    info = MpiExecInfo(nprocs=2, ppn=ppn, hostfile=Hostfile(hosts=hosts, find_ips=False),
                       env=dict(env or {}), mpi_cmd=mpi_cmd, dry_run=True)
    names = (*THREAD_VARIABLES, "OMP_PROC_BIND", "OMP_PLACES", "JARVIS_MPI_BIND")
    environ = {k: v for k, v in os.environ.items() if k not in names}
    environ.update(SLURM, **(extra or {}))
    with patch.dict(os.environ, environ, clear=True), \
            patch.object(cls, "_collect_launch_net", return_value=None):
        return cls("./myapp", info)


def test_a_rank_with_many_cores_is_bound_to_its_own(monkeypatch):
    monkeypatch.setattr(placement, "node_threads_per_core",
                        lambda: {"value": 2, "source": "sysfs"})
    launch = _launch(OpenMpiExec)
    cmd = launch.get_cmd()
    assert "--map-by ppr:1:node:PE=20:OVERSUBSCRIBE --bind-to core" in cmd
    assert "--oversubscribe" not in cmd and "-npernode" not in cmd
    assert '-x OMP_PLACES="cores"' in cmd and '-x OMP_PROC_BIND="spread"' in cmd
    binding = launch.launch_record()["binding"]
    assert binding["applied"] and binding["cores_per_rank"] == 20
    assert binding["cpus_per_rank"] == 40
    assert launch.placement["binding"] is binding


def test_open_mpi_leaves_a_rank_wider_than_a_package_to_openmp(monkeypatch):
    # PRRTE refuses PE=20 on 2 x 10-core packages; the rank keeps its node
    monkeypatch.setattr(placement, "node_threads_per_core",
                        lambda: {"value": 2, "source": "sysfs"})
    monkeypatch.setattr(placement, "node_cores_per_package", lambda: 10)
    launch = _launch(OpenMpiExec)
    assert "--map-by ppr:1:node:OVERSUBSCRIBE --bind-to none" in launch.get_cmd()
    assert "PE=" not in launch.get_cmd()
    assert launch.binding["bound_to"] == "node"
    assert launch.binding["set"] == {"OMP_PROC_BIND": "spread", "OMP_PLACES": "cores"}


def test_each_launcher_binds_in_its_own_terms():
    assert "-ppn 1 -bind-to core:40" in _launch(MpichExec).get_cmd()
    assert "--ppn 1 --depth=40 --cpu-bind depth" in _launch(CrayMpichExec).get_cmd()
    intel = _launch(IntelMpiExec).get_cmd()
    assert '-genv I_MPI_PIN_DOMAIN="40:compact"' in intel and "-bind-to" not in intel


def test_a_binding_already_set_is_kept():
    launch = _launch(OpenMpiExec, mpi_cmd="mpiexec --bind-to none")
    assert launch.binding["kept"] == {"setting": "--bind-to", "from": "mpi_cmd"}
    assert "--oversubscribe" in launch.get_cmd() and "OMP_PLACES" not in launch.get_cmd()
    launch = _launch(MpichExec, extra={"HYDRA_BINDING": "socket"})
    assert launch.binding["kept"]["from"] == "environment"
    launch = _launch(OpenMpiExec, env={"OMP_PLACES": "threads"})
    assert launch.binding["kept"]["OMP_PLACES"] == {"value": "threads", "from": "rank_env"}
    assert not _launch(OpenMpiExec, extra={"JARVIS_MPI_BIND": "off"}).binding["applied"]


def test_one_core_per_rank_keeps_todays_command():
    launch = _launch(OpenMpiExec, extra={"SLURM_JOB_CPUS_PER_NODE": "1(x2)"})
    assert launch.binding["applied"] is False
    assert "--oversubscribe" in launch.get_cmd() and "-npernode 1" in launch.get_cmd()


def test_a_ppn_that_does_not_fit_is_refused_not_changed():
    from jarvis_cd.core.issues import JarvisIssueError
    from jarvis_cd.util.placement import resolve_ppn

    hosts = ["ares-comp-21"]
    with pytest.raises(JarvisIssueError, match="8 ranks at ppn 4 on 1 host"):
        resolve_ppn(8, 4, hosts, SLURM)
    with pytest.raises(JarvisIssueError, match="exceed the 4 tasks per node"):
        resolve_ppn(8, 8, hosts, {**SLURM, "SLURM_NTASKS_PER_NODE": "4"})
    ppn, record = resolve_ppn(8, 4, ["ares-comp-21", "ares-comp-22"], SLURM)
    assert ppn == 4 and record["source"] == "package"
    assert resolve_ppn(8, None, ["ares-comp-21", "ares-comp-22"], SLURM)[0] == 4
