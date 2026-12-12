"""Ranks claim whole cores: the Slurm request, the plan's cores, the graph's cpu."""
from pathlib import Path
from unittest.mock import patch

from jarvis_cd.core.scheduler import Scheduler
from jarvis_cd.core.submit_plan import cores_plan
from jarvis_cd.core.queues import core_request
from jarvis_cd.util.placement import cpu_topology, node_threads_per_core
from jarvis_cd.util.resource_graph import ResourceGraph, merge_cpu_facts

ARES_GRAPH = {
    "schema_version": "jarvis.cpu-topology.v1", "source": "resource_graph.cpu",
    "graph": "/site/resource_graph.yaml", "sockets_per_node": 2,
    "cores_per_socket": 10, "threads_per_core": 2, "physical_cores_per_node": 20,
    "cpus_per_node": 40, "heterogeneous": False, "unknown": None,
    "scheduler_reports": None,
}
NO_CPU = {
    "schema_version": "jarvis.cpu-topology.v1", "source": None,
    "graph": "/site/resource_graph.yaml", "sockets_per_node": None,
    "cores_per_socket": None, "threads_per_core": None, "physical_cores_per_node": None,
    "cpus_per_node": None, "heterogeneous": None,
    "unknown": "the resource graph /site/resource_graph.yaml has no cpu section "
               "(jarvis rg confirm cpu)",
    "scheduler_reports": {"confirmed": False, "partitions": [
        {"partition": "compute", "threads_per_core": 2, "physical_cores_per_node": 20}]},
}


def _custom(tmp_path: Path, **spec):
    mapping = Scheduler({"name": "slurm", **spec}, tmp_path)._mapping
    return mapping["custom_attributes"]


def test_rank_request_claims_one_core_per_task(tmp_path):
    custom = _custom(tmp_path, nodes=2, ntasks_per_node=16)
    assert custom["slurm.ntasks-per-core"] == "1"
    assert _custom(tmp_path, ntasks=1)["slurm.ntasks-per-core"] == "1"


def test_no_rank_request_adds_nothing(tmp_path):
    assert "slurm.ntasks-per-core" not in _custom(tmp_path, nodes=2)


def test_person_mapping_wins(tmp_path):
    off = _custom(tmp_path, ntasks_per_node=24, ntasks_per_core=False)
    assert "slurm.ntasks-per-core" not in off
    two = _custom(tmp_path, ntasks_per_node=24, ntasks_per_core=2)
    assert two["slurm.ntasks-per-core"] == "2"
    hint = _custom(tmp_path, ntasks_per_node=4, sbatch_args=["--hint=multithread"])
    assert "slurm.ntasks-per-core" not in hint and hint["slurm.hint"] == "multithread"
    threads = _custom(tmp_path, ntasks_per_node=4, threads_per_core=1)
    assert "slurm.ntasks-per-core" not in threads
    assert core_request("slurm", {"ntasks_per_node": 4, "hint": "nomultithread"})[
        "source"] == "pipeline.scheduler"


def _plan(spec, nodes=2, topology=ARES_GRAPH):
    with patch("jarvis_cd.core.cpu_topology.cpu_topology", return_value=dict(topology)):
        return cores_plan("slurm", {"partition": "compute", **spec}, nodes)


def test_plan_says_what_ranks_claim():
    plan = _plan({"nodes": 2, "ntasks_per_node": 16})
    assert plan["source"] == "resource_graph.cpu" and plan["partition"] == "compute"
    assert plan["ntasks_per_core"] == 1 and plan["ntasks_per_core_source"] == "jarvis"
    assert plan["cores_per_rank"] == 1
    assert plan["cores_claimed_per_node"] == 16
    assert plan["fits"] is True
    assert "16 of the 20 physical cores" in plan["meaning"]
    assert "exclusive is not set" in plan["meaning"]


def test_plan_names_the_partition_or_the_site_default():
    assert "core) on partition compute" in _plan({"nodes": 1, "ntasks_per_node": 4})["meaning"]
    plan = _plan({"nodes": 1, "ntasks_per_node": 4, "partition": None})
    assert plan["meaning"].endswith("on the site's default partition; other jobs may use "
                                    "the remaining cores (exclusive is not set)")
    assert "None" not in plan["meaning"]


def test_plan_cpus_per_task_rounds_up_to_whole_cores():
    plan = _plan({"nodes": 1, "ntasks_per_node": 4, "cpus_per_task": 3})
    assert plan["cores_per_rank"] == 2 and plan["cores_claimed_per_node"] == 8


def test_plan_flags_more_ranks_than_cores():
    plan = _plan({"nodes": 1, "ntasks_per_node": 24})
    assert plan["fits"] is False
    assert "refuses" in plan["meaning"]


def test_plan_person_opt_out_and_unknown_topology():
    plan = _plan({"nodes": 1, "ntasks_per_node": 24, "ntasks_per_core": False})
    assert plan["fits"] is None and plan["ntasks_per_core_source"] == "pipeline.scheduler"
    assert "set in the job request" in plan["meaning"]
    assert "cannot work out the cores" in plan["meaning"]
    assert "person" not in plan["meaning"]
    plan = _plan({"nodes": 1, "ntasks_per_node": 4}, topology=NO_CPU)
    assert plan["source"] is None and plan["fits"] is None
    assert plan["cores_per_rank"] is None and plan["threads_per_core"] is None
    assert "has no cpu section" in plan["meaning"]
    # the scheduler's configuration is carried as unconfirmed evidence, never sized from
    assert plan["scheduler_reports"]["confirmed"] is False


def test_plan_reads_numeric_ntasks_per_core_from_job_request():
    plan = _plan({"nodes": 1, "ntasks_per_node": 20, "cpus_per_task": 1,
                  "ntasks_per_core": "1", "exclusive": True, "partition": None})
    assert plan["ntasks_per_core"] == 1
    assert plan["ntasks_per_core_source"] == "pipeline.scheduler"
    assert plan["cores_per_rank"] == 1
    assert plan["cores_claimed_per_node"] == 20
    assert plan["fits"] is True
    assert plan["meaning"] == (
        "each rank claims 1 whole core(s): 20 ranks per node claim 20 of the 20 "
        "physical cores (2 hardware thread(s) per core) on the site's default partition")

    shared = _plan({"nodes": 1, "ntasks_per_node": 40, "ntasks_per_core": "2",
                    "exclusive": True})
    assert shared["ntasks_per_core"] == 2
    assert shared["cores_per_rank"] is None
    assert shared["cores_claimed_per_node"] == 20
    assert shared["fits"] is True
    assert "up to 2 ranks share a core" in shared["meaning"]

    no_smt = {**ARES_GRAPH, "threads_per_core": 1, "cpus_per_node": 20}
    capped = _plan({"nodes": 1, "ntasks_per_node": 24, "ntasks_per_core": 2},
                   topology=no_smt)
    assert capped["cores_per_rank"] == 1
    assert capped["cores_claimed_per_node"] == 24
    assert capped["fits"] is False

    bad = _plan({"nodes": 1, "ntasks_per_node": 20, "ntasks_per_core": "auto"})
    assert bad["fits"] is None and "cannot work out the cores" in bad["meaning"]
    raw = _plan({"nodes": 1, "ntasks_per_node": 20, "sbatch_args": ["--ntasks-per-core=1"]})
    assert raw["fits"] is None and "cannot work out the cores" in raw["meaning"]
    assert core_request("pbs", {"ntasks_per_node": 20, "ntasks_per_core": "1"})["source"] == "unset"


def _fake_sysfs(root: Path, siblings: int, cores: int, sockets: int) -> None:
    cpu = 0
    total = siblings * cores * sockets
    for _thread in range(siblings):
        for package in range(sockets):
            for core in range(cores):
                topo = root / f"cpu{cpu}" / "topology"
                topo.mkdir(parents=True)
                (topo / "core_id").write_text(f"{core}\n")
                (topo / "physical_package_id").write_text(f"{package}\n")
                cpu += 1
    (root / "online").write_text(f"0-{total - 1}\n")


def test_cpu_topology_counts_cores_once(tmp_path):
    _fake_sysfs(tmp_path, siblings=2, cores=10, sockets=2)
    topology = cpu_topology(str(tmp_path))
    assert topology == {"cpus": 40, "sockets": 2, "physical_cores": 20,
                        "cores_per_socket": 10, "threads_per_core": 2, "source": "sysfs"}
    assert node_threads_per_core(str(tmp_path)) == {"value": 2, "source": "sysfs"}
    assert node_threads_per_core(str(tmp_path / "missing"))["value"] == 1


def test_graph_cpu_merges_per_host_and_round_trips(tmp_path):
    fat = {"cpus": 40, "sockets": 2, "cores_per_socket": 10, "physical_cores": 20,
           "threads_per_core": 2}
    thin = {**fat, "cpus": 16, "cores_per_socket": 4, "physical_cores": 8}
    first = merge_cpu_facts(None, {"ares-comp-21": fat})
    assert first["smallest"]["physical_cores"] == 20 and first["heterogeneous"] is False
    merged = merge_cpu_facts(first, {"ares-comp-01": thin})
    assert sorted(merged["hosts"]) == ["ares-comp-01", "ares-comp-21"]
    assert merged["smallest"]["physical_cores"] == 8 and merged["heterogeneous"] is True
    assert merge_cpu_facts(merged, {}) is merged
    graph = ResourceGraph()
    graph.cpu = merged
    path = tmp_path / "graph.yaml"
    graph.save_to_file(path)
    loaded = ResourceGraph()
    loaded.load_from_file(path, quiet=True)
    assert loaded.cpu == merged


def _graph_at(tmp_path, document):
    from types import SimpleNamespace

    own = tmp_path / "resource_graph.yaml"
    own.write_text("{}\n")
    return SimpleNamespace(resource_graph_file=own, site_graph_file=None,
                           load_resource_graph=lambda: document)


def test_cpu_topology_comes_from_the_graph_only(tmp_path):
    from jarvis_cd.core import cpu_topology as module

    graph = {"cpu": {"smallest": {"cpus": 40, "sockets": 2, "cores_per_socket": 10,
                                  "physical_cores": 20, "threads_per_core": 2},
                     "heterogeneous": False}}
    with patch("jarvis_cd.core.config.Jarvis.get_instance",
               return_value=_graph_at(tmp_path, graph)), \
            patch("shutil.which", return_value="/usr/bin/sinfo"):
        found = module.cpu_topology("compute")
    assert found["source"] == "resource_graph.cpu" and found["unknown"] is None
    assert (found["threads_per_core"], found["physical_cores_per_node"]) == (2, 20)
    assert found["scheduler_reports"] is None


def test_cpu_topology_without_a_cpu_section_is_unknown_with_scheduler_evidence(
        tmp_path, monkeypatch):
    from types import SimpleNamespace

    from jarvis_cd.core import cpu_topology as module
    from jarvis_cd.core import graph_proposals

    monkeypatch.delenv("JARVIS_RESOURCE_GRAPH", raising=False)
    monkeypatch.setenv("JARVIS_SITE_HOME", str(tmp_path / "home"))
    listing = SimpleNamespace(returncode=0, stdout="compute*|2|10|2\ndebug|2|10|2\n")
    with patch("jarvis_cd.core.config.Jarvis.get_instance",
               return_value=_graph_at(tmp_path, {"storage": {}})), \
            patch("shutil.which", return_value="/usr/bin/sinfo"), \
            patch("jarvis_cd.core.queues.run_query", return_value=(listing, None)):
        found = module.cpu_topology("compute")
    assert found["source"] is None and found["threads_per_core"] is None
    assert found["unknown"].endswith("has no cpu section (jarvis rg confirm cpu)")
    reports = found["scheduler_reports"]
    assert reports["confirmed"] is False and "never used for sizing" in reports["what"]
    assert reports["partitions"] == [{"partition": "compute", "sockets_per_node": 2,
                                      "cores_per_socket": 10, "threads_per_core": 2,
                                      "physical_cores_per_node": 20,
                                      "heterogeneous": False}]
    # the evidence is recorded as a cpu proposal, shaped like the graph's section
    assert found["proposal"] == str((tmp_path / "home").resolve() / "graph-proposals.yaml")
    proposal = graph_proposals.load()["sections"]["cpu"]
    assert proposal["why"] == "missing"
    assert proposal["alternatives"]["scheduler_config"]["value"] == {
        "smallest": {"physical_cores": 20, "threads_per_core": 2, "cpus": 40,
                     "sockets": 2, "cores_per_socket": 10},
        "heterogeneous": False}
    assert proposal["alternatives"]["scheduler_config"]["detail"]["command"] == (
        "sinfo --noheader --format=%P|%X|%Y|%Z")


def test_scheduler_reports_proposal_takes_the_smallest_partition():
    from jarvis_cd.core.cpu_topology import proposal_value

    value = proposal_value({"partitions": [
        {"partition": "big", "sockets_per_node": 2, "cores_per_socket": 16,
         "threads_per_core": 2, "physical_cores_per_node": 32, "heterogeneous": False},
        {"partition": "small", "sockets_per_node": 2, "cores_per_socket": 8,
         "threads_per_core": 1, "physical_cores_per_node": 16, "heterogeneous": False},
    ]})
    assert value == {"smallest": {"physical_cores": 16, "threads_per_core": 1, "cpus": 16,
                                  "sockets": 2, "cores_per_socket": 8},
                     "heterogeneous": True}
