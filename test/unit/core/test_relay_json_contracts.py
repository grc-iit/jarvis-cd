"""Contract tests for clio-relay's real ``+json`` CLI surface and core invariants.

Cross-checked against ``clio-relay`` develop ``fe642787`` (``src/clio_relay/jarvis_*.py``):
- Setup: ``no_builtin`` at ``jarvis init`` and ``repo list +json`` (``jarvis.repos.v1``)
- Resource graph: read-only ``JARVIS_RESOURCE_GRAPH`` + ``JARVIS_SITE_HOME`` isolation,
  ``jarvis.graph-status.v1``, ``rg net show +json``, ``rg proposals +json``,
  ``rg confirm +json`` (``jarvis.graph-confirm.v1``), ``rg facts show|answer +json``
  (``site_fact_uncertain``), ``rg nodefacts show +json``, ``rg skill list +json``
- Sizing: ``jarvis_cd.core.cpu_topology`` (imported by relay's ``CORES_PY``),
  ``jarvis.cpu-topology.v1``, ``jarvis.submit-plan.v1``, ``jarvis.submit-cores.v1``,
  ``--plan_sha256`` exit-5 refusal, and ``sched info +json`` (``LIMIT_KEYS``/``NODE_KEYS``)
- Pipeline & execution verbs: ``ppl check yaml +json``, ``ppl install yaml +check +json``,
  ``execution get|artifacts|service-runtimes|move +json``, ``spack prepare +json``
- Exits: 4 (``build_outside_allocation``), 5 (``jarvis.refusal.v1``),
  6 (``jarvis.failure.v1`` with ``issues.jsonl`` and ``settings`` offers),
  plus ``JARVIS_SPACK_DECISIONS`` isolation.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml

from jarvis_cd.core import cpu_topology as cpu_topology_mod
from jarvis_cd.core import graph_proposals
from jarvis_cd.core.config import Jarvis
from jarvis_cd.core.execution import ExecutionStore
from jarvis_cd.core.queues import LIMIT_KEYS, NODE_KEYS, finish_limits
from jarvis_cd.core.spack_install import (
    BUILD_REFUSED_EXIT_CODE,
    INSTALL_FAILED_EXIT_CODE,
    BuildOutsideAllocation,
    InstallContext,
    InstallFailed,
    failure_record,
)
from jarvis_cd.util import site_state

TINY_PKG_CODE = textwrap.dedent(
    """\
    from jarvis_cd.core.pkg import Application

    class ContractPkg(Application):
        def _init(self):
            pass

        def _configure_menu(self):
            return []

        def _configure(self, **kwargs):
            self.update_config(kwargs, rebuild=False)

        def start(self):
            pass

        def stop(self):
            pass

        def clean(self):
            pass
    """
)

SITE_GRAPH_TEXT = textwrap.dedent(
    """\
    # read-only site resource graph
    fs:
    - mount: /scratch
      avail: 1T
    net:
      schema_version: jarvis.net.v2
      collected_on:
      - node1
      fabrics:
      - cidr: 10.0.0.0/24
        interface: eth0
        interfaces: [eth0]
        kind: ethernet
        speed_mbps: 10000
        nodes: [node1]
        reaches_all: true
        usable: true
      selected:
        data:
          cidr: 10.0.0.0/24
          interface: eth0
          kind: ethernet
        control:
          cidr: 10.0.0.0/24
          interface: eth0
          kind: ethernet
      nodes:
        node1:
          control_addrs: [10.0.0.1]
          interfaces:
          - name: eth0
            cidr: 10.0.0.0/24
            addr: 10.0.0.1
            kind: ethernet
            speed_mbps: 10000
            state: up
    storage: {}
    """
)


def _run_jarvis(
    args: List[str],
    env: Dict[str, str],
    cwd: Path,
    *,
    timeout: float = 60.0,
) -> subprocess.CompletedProcess[str]:
    cmd = [sys.executable, "-c", "from jarvis_cd.core.cli import main; main()", *args]
    return subprocess.run(
        cmd,
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _parse_json(stdout: str) -> Dict[str, Any]:
    text = stdout.strip()
    assert text, "expected JSON on stdout"
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        for line in reversed(text.splitlines()):
            line = line.strip()
            if line.startswith("{"):
                return json.loads(line)
        raise


@pytest.fixture
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    root = tmp_path / "jarvis_root"
    site_home = tmp_path / "site_home"
    work_dir = tmp_path / "work"
    work_dir.mkdir()

    custom_repo = tmp_path / "contract_repo"
    pkg_dir = custom_repo / "contract_repo" / "contract_pkg"
    pkg_dir.mkdir(parents=True)
    (custom_repo / "contract_repo" / "__init__.py").write_text("", encoding="utf-8")
    (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
    (pkg_dir / "pkg.py").write_text(TINY_PKG_CODE, encoding="utf-8")

    env = os.environ.copy()
    env["JARVIS_ROOT"] = str(root)
    env["JARVIS_SITE_HOME"] = str(site_home)
    env["JARVIS_NO_BUILTIN"] = "1"
    env.pop("JARVIS_RESOURCE_GRAPH", None)

    monkeypatch.setenv("JARVIS_ROOT", str(root))
    monkeypatch.setenv("JARVIS_SITE_HOME", str(site_home))
    monkeypatch.setenv("JARVIS_NO_BUILTIN", "1")
    monkeypatch.delenv("JARVIS_RESOURCE_GRAPH", raising=False)
    Jarvis._instance = None

    init_proc = _run_jarvis(
        [
            "init",
            str(root / "config"),
            str(root / "private"),
            str(root / "shared"),
            "+no_builtin",
        ],
        env=env,
        cwd=work_dir,
    )
    assert init_proc.returncode == 0, init_proc.stderr or init_proc.stdout

    add_proc = _run_jarvis(["repo", "add", str(custom_repo)], env=env, cwd=work_dir)
    assert add_proc.returncode == 0, add_proc.stderr or add_proc.stdout

    yield {
        "root": root,
        "site_home": site_home,
        "work_dir": work_dir,
        "custom_repo": custom_repo,
        "env": env,
    }
    Jarvis._instance = None


# ---------------------------------------------------------------------------
# 1. Setup: no_builtin & repo list +json (jarvis.repos.v1)
# ---------------------------------------------------------------------------


def test_setup_no_builtin_and_repo_list_json(
    isolated_env: Dict[str, Any], tmp_path: Path
) -> None:
    env = isolated_env["env"]
    cwd = isolated_env["work_dir"]

    proc = _run_jarvis(["repo", "list", "+json"], env=env, cwd=cwd)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    doc = _parse_json(proc.stdout)
    assert doc["schema_version"] == "jarvis.repos.v1"
    assert [r["name"] for r in doc["repos"]] == ["contract_repo"]

    # Adding a repo named "builtin" is refused while no_builtin is active
    fake_builtin = tmp_path / "builtin"
    (fake_builtin / "builtin").mkdir(parents=True)
    bad = _run_jarvis(["repo", "add", str(fake_builtin)], env=env, cwd=cwd)
    assert bad.returncode != 0


# ---------------------------------------------------------------------------
# 2. Resource graph: read-only JARVIS_RESOURCE_GRAPH, proposals, confirm,
#    facts show/answer (site_fact_uncertain), net show, nodefacts, skill list
# ---------------------------------------------------------------------------


def test_resource_graph_readonly_isolation_and_cli_json(
    isolated_env: Dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = dict(isolated_env["env"])
    cwd = isolated_env["work_dir"]
    site_home: Path = isolated_env["site_home"]

    site_dir = tmp_path / "readonly_site"
    site_dir.mkdir()
    site_graph = site_dir / "resource_graph.yaml"
    site_graph.write_text(SITE_GRAPH_TEXT, encoding="utf-8")
    env["JARVIS_RESOURCE_GRAPH"] = str(site_graph)
    monkeypatch.setenv("JARVIS_RESOURCE_GRAPH", str(site_graph))
    Jarvis._instance = None

    if os.name != "nt":
        site_graph.chmod(stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
        site_dir.chmod(stat.S_IRUSR | stat.S_IXUSR)

    try:
        # graph-status.v1 reflects read-only site graph
        status = site_state.graph_status()
        assert status["schema_version"] == "jarvis.graph-status.v1"
        assert status["origin"] == "site"
        assert status["site_graph"] == str(site_graph.resolve())

        # Record a proposal in JARVIS_SITE_HOME (never touching readonly_site)
        cpu_proposal = {
            "smallest": {
                "physical_cores": 20,
                "threads_per_core": 2,
                "cpus": 40,
                "sockets": 2,
                "cores_per_socket": 10,
            },
            "heterogeneous": False,
        }
        graph_proposals.record("cpu", cpu_proposal, "collector", why="missing")

        # rg proposals +json
        prop_proc = _run_jarvis(["rg", "proposals", "+json"], env=env, cwd=cwd)
        assert prop_proc.returncode == 0, prop_proc.stderr or prop_proc.stdout
        prop_doc = _parse_json(prop_proc.stdout)
        assert prop_doc["schema_version"] == "jarvis.graph-proposals.v1"
        assert prop_doc["graph_status"]["schema_version"] == "jarvis.graph-status.v1"
        assert "cpu" in prop_doc["sections"]

        # rg confirm cpu --source collector +json writes site-graph-copy inside JARVIS_SITE_HOME
        confirm_proc = _run_jarvis(
            ["rg", "confirm", "cpu", "--source", "collector", "+json"],
            env=env,
            cwd=cwd,
        )
        assert confirm_proc.returncode == 0, confirm_proc.stderr or confirm_proc.stdout
        confirm_doc = _parse_json(confirm_proc.stdout)
        assert confirm_doc["schema_version"] == "jarvis.graph-confirm.v1"
        assert confirm_doc["section"] == "cpu"
        assert Path(confirm_doc["graph"]).parent == site_home.resolve()
        # Original site graph bytes untouched
        assert site_graph.read_text(encoding="utf-8") == SITE_GRAPH_TEXT

        # rg net show +json
        net_proc = _run_jarvis(["rg", "net", "show", "+json"], env=env, cwd=cwd)
        assert net_proc.returncode == 0, net_proc.stderr or net_proc.stdout
        net_doc = _parse_json(net_proc.stdout)
        assert net_doc["graph_status"]["schema_version"] == "jarvis.graph-status.v1"
        assert net_doc["effective"]["data"]["interface"] == "eth0"

        # rg facts show +json (surfaces site_fact_uncertain when nodes > collected_on)
        facts_proc = _run_jarvis(
            ["rg", "facts", "show", "--nodes", "2", "--flavour", "openmpi", "+json"],
            env=env,
            cwd=cwd,
        )
        assert facts_proc.returncode == 0, facts_proc.stderr or facts_proc.stdout
        facts_doc = _parse_json(facts_proc.stdout)
        assert "issues" in facts_doc and "confirmed" in facts_doc
        uncertain = [
            q for q in facts_doc["issues"] if q.get("kind") == "site_fact_uncertain"
        ]
        assert uncertain, f"expected site_fact_uncertain issue, got: {facts_doc}"

        # rg facts answer <issue_id> --value accept --reason ... +json
        issue_id = uncertain[0]["issue_id"]
        ans_proc = _run_jarvis(
            [
                "rg",
                "facts",
                "answer",
                issue_id,
                "--value",
                "accept",
                "--reason",
                "confirmed for contract test",
                "+json",
            ],
            env=env,
            cwd=cwd,
        )
        assert ans_proc.returncode == 0, ans_proc.stderr or ans_proc.stdout
        ans_doc = _parse_json(ans_proc.stdout)
        assert ans_doc.get("recorded") or ans_doc.get("fact") or ans_doc.get("answers")

        # rg nodefacts show +json
        nf_proc = _run_jarvis(["rg", "nodefacts", "show", "+json"], env=env, cwd=cwd)
        assert nf_proc.returncode == 0, nf_proc.stderr or nf_proc.stdout
        nf_doc = _parse_json(nf_proc.stdout)
        assert isinstance(nf_doc, dict)

        # rg skill list +json
        sk_proc = _run_jarvis(["rg", "skill", "list", "+json"], env=env, cwd=cwd)
        assert sk_proc.returncode == 0, sk_proc.stderr or sk_proc.stdout
        sk_doc = _parse_json(sk_proc.stdout)
        assert "skills" in sk_doc and isinstance(sk_doc["skills"], list)
    finally:
        if os.name != "nt":
            site_dir.chmod(stat.S_IRWXU)
            site_graph.chmod(stat.S_IRUSR | stat.S_IWUSR)


# ---------------------------------------------------------------------------
# 3. Sizing: cpu_topology (relay CORES_PY), sched info (LIMIT_KEYS/NODE_KEYS),
#    ppl check yaml +json, ppl submit +plan +json (submit-plan.v1 & submit-cores.v1)
# ---------------------------------------------------------------------------


def test_sizing_cpu_topology_sched_info_and_submit_plan(
    isolated_env: Dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    env = isolated_env["env"]
    cwd = isolated_env["work_dir"]
    site_home: Path = isolated_env["site_home"]

    # Direct import contract used by clio-relay's CORES_PY:
    # 1. Without a confirmed cpu section -> unknown + scheduler_reports
    unconfirmed = cpu_topology_mod.cpu_topology(evidence=True)
    assert unconfirmed["schema_version"] == "jarvis.cpu-topology.v1"
    assert unconfirmed["source"] is None
    assert unconfirmed["physical_cores_per_node"] is None
    assert unconfirmed["unknown"] is not None
    assert "scheduler_reports" in unconfirmed

    # 2. With a confirmed cpu section in JARVIS_SITE_HOME/resource_graph.yaml
    site_home.mkdir(parents=True, exist_ok=True)
    (site_home / "resource_graph.yaml").write_text(
        yaml.safe_dump(
            {
                "cpu": {
                    "smallest": {
                        "physical_cores": 20,
                        "threads_per_core": 2,
                        "cpus": 40,
                        "sockets": 2,
                        "cores_per_socket": 10,
                    },
                    "heterogeneous": False,
                }
            }
        ),
        encoding="utf-8",
    )
    Jarvis._instance = None
    topo = cpu_topology_mod.cpu_topology(evidence=False)
    assert topo["schema_version"] == "jarvis.cpu-topology.v1"
    assert topo["source"] == "resource_graph.cpu"
    assert topo["physical_cores_per_node"] == 20
    assert topo["threads_per_core"] == 2

    # queues.finish_limits & NODE_KEYS contract
    finished = finish_limits(
        "slurm",
        "scontrol show partition",
        {"max_time": ("2-00:00:00", "MaxTime"), "max_nodes": (8, "MaxNodes")},
    )
    assert set(LIMIT_KEYS) == set(finished["limits"].keys())
    assert finished["limits"]["max_nodes"] == 8
    assert "cpus_per_node" in NODE_KEYS and "total_nodes" in NODE_KEYS

    # sched info +json CLI contract
    sched_proc = _run_jarvis(["sched", "info", "+json"], env=env, cwd=cwd)
    assert sched_proc.returncode == 0, sched_proc.stderr or sched_proc.stdout
    sched_doc = _parse_json(sched_proc.stdout)
    assert "provider" in sched_doc and "partitions" in sched_doc
    assert sched_doc["cpu_topology"]["schema_version"] == "jarvis.cpu-topology.v1"

    # ppl check yaml +json and ppl submit +plan +json for slurm (submit-cores.v1)
    slurm_yaml = cwd / "slurm_plan.yaml"
    slurm_yaml.write_text(
        yaml.safe_dump(
            {
                "name": "contract_slurm_plan",
                "scheduler": {
                    "name": "slurm",
                    "partition": "compute",
                    "nodes": 2,
                    "time": "00:15:00",
                },
                "pkgs": [
                    {
                        "pkg_type": "contract_repo.contract_pkg",
                        "pkg_name": "app",
                    }
                ],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    chk_proc = _run_jarvis(
        ["ppl", "check", "yaml", str(slurm_yaml), "+json"], env=env, cwd=cwd
    )
    assert chk_proc.returncode == 0, chk_proc.stderr or chk_proc.stdout
    chk_doc = _parse_json(chk_proc.stdout)
    assert chk_doc["ok"] is True

    plan_proc = _run_jarvis(
        [
            "ppl",
            "submit",
            str(slurm_yaml),
            "--execution-id",
            "plan-contract-001",
            "+plan",
            "+json",
        ],
        env=env,
        cwd=cwd,
    )
    assert plan_proc.returncode == 0, plan_proc.stderr or plan_proc.stdout
    plan_doc = _parse_json(plan_proc.stdout)
    assert plan_doc["schema_version"] == "jarvis.submit-plan.v1"
    assert plan_doc["scheduler"] == "slurm"
    assert plan_doc["cores"]["schema_version"] == "jarvis.submit-cores.v1"
    assert len(plan_doc["plan_sha256"]) == 64

    # --plan_sha256 mismatch refuses with exit 5 (jarvis.refusal.v1)
    bad_plan = _run_jarvis(
        [
            "ppl",
            "submit",
            str(slurm_yaml),
            "--execution-id",
            "plan-contract-001",
            "--plan_sha256",
            "f" * 64,
            "+json",
        ],
        env=env,
        cwd=cwd,
    )
    assert bad_plan.returncode == 5, bad_plan.stderr or bad_plan.stdout
    refusal = _parse_json(bad_plan.stdout)
    assert refusal["schema_version"] == "jarvis.refusal.v1"
    assert refusal["issues"][0]["kind"] == "submission_plan_changed"


# ---------------------------------------------------------------------------
# 4. Execution verbs: get, artifacts, service-runtimes, move (+json)
# ---------------------------------------------------------------------------


def test_execution_json_verbs_contract(isolated_env: Dict[str, Any]) -> None:
    env = isolated_env["env"]
    cwd = isolated_env["work_dir"]
    root: Path = isolated_env["root"]

    # Create a minimal pipeline + durable execution record in JARVIS_ROOT
    ppl_yaml = cwd / "exec_contract.yaml"
    ppl_yaml.write_text(
        yaml.safe_dump(
            {
                "name": "exec_contract_ppl",
                "scheduler": {"name": "local"},
                "pkgs": [
                    {
                        "pkg_type": "contract_repo.contract_pkg",
                        "pkg_name": "app",
                    }
                ],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    assert (
        _run_jarvis(
            ["ppl", "check", "yaml", str(ppl_yaml), "+json"], env=env, cwd=cwd
        ).returncode
        == 0
    )

    store = ExecutionStore(
        root / "shared" / "exec_contract_ppl" / "executions", "exec_contract_ppl"
    )
    exec_id = "exec-contract-001"
    store.create(
        exec_id,
        mode="scheduler",
        scheduler_provider="local",
    )

    get_proc = _run_jarvis(
        ["execution", "get", exec_id, "--pipeline-id", "exec_contract_ppl", "+json"],
        env=env,
        cwd=cwd,
    )
    assert get_proc.returncode == 0, get_proc.stderr or get_proc.stdout
    assert (
        _parse_json(get_proc.stdout)["schema_version"] == "jarvis.execution.record.v1"
    )

    art_proc = _run_jarvis(
        [
            "execution",
            "artifacts",
            exec_id,
            "--pipeline-id",
            "exec_contract_ppl",
            "+json",
        ],
        env=env,
        cwd=cwd,
    )
    assert art_proc.returncode == 0, art_proc.stderr or art_proc.stdout
    assert (
        _parse_json(art_proc.stdout)["schema_version"]
        == "jarvis.execution.artifacts.v1"
    )

    sr_proc = _run_jarvis(
        [
            "execution",
            "service-runtimes",
            exec_id,
            "--pipeline-id",
            "exec_contract_ppl",
            "+json",
        ],
        env=env,
        cwd=cwd,
    )
    assert sr_proc.returncode == 0, sr_proc.stderr or sr_proc.stdout
    assert (
        _parse_json(sr_proc.stdout)["schema_version"]
        == "jarvis.execution.service-runtimes.v1"
    )

    # Moving a completed/local execution refuses with exit 5 and jarvis.refusal.v1
    move_proc = _run_jarvis(
        [
            "execution",
            "move",
            exec_id,
            "--pipeline-id",
            "exec_contract_ppl",
            "--queue",
            "debug",
            "+json",
        ],
        env=env,
        cwd=cwd,
    )
    assert move_proc.returncode == 5, move_proc.stderr or move_proc.stdout
    move_doc = _parse_json(move_proc.stdout)
    assert move_doc["schema_version"] == "jarvis.refusal.v1"


# ---------------------------------------------------------------------------
# 5. Install, spack prepare +json, JARVIS_SPACK_DECISIONS, and exits 4 / 5 / 6
# ---------------------------------------------------------------------------


def test_install_spack_prepare_decisions_and_exit_contracts(
    isolated_env: Dict[str, Any], tmp_path: Path
) -> None:
    env = dict(isolated_env["env"])
    cwd = isolated_env["work_dir"]
    decisions_path = tmp_path / "custom_spack_decisions.yaml"
    env["JARVIS_SPACK_DECISIONS"] = str(decisions_path)

    # ppl install yaml +check +json on a package with no external install specs
    ok_yaml = cwd / "install_ok.yaml"
    ok_yaml.write_text(
        yaml.safe_dump(
            {
                "name": "contract_install_ok",
                "scheduler": {"name": "local"},
                "pkgs": [
                    {
                        "pkg_type": "contract_repo.contract_pkg",
                        "pkg_name": "app",
                    }
                ],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    inst_proc = _run_jarvis(
        ["ppl", "install", "yaml", str(ok_yaml), "+check", "+json"],
        env=env,
        cwd=cwd,
    )
    assert inst_proc.returncode == 0, inst_proc.stderr or inst_proc.stdout
    inst_doc = _parse_json(inst_proc.stdout)
    assert inst_doc["satisfied"] is True

    # spack prepare +no_clone +json
    spack_root = tmp_path / "empty_spack"
    spack_root.mkdir()
    prep_proc = _run_jarvis(
        ["spack", "prepare", "--root", str(spack_root), "+no_clone", "+json"],
        env=env,
        cwd=cwd,
    )
    # Without a spack checkout, +no_clone reports structured JSON (exit 0 or refusal/failure)
    prep_doc = _parse_json(prep_proc.stdout)
    assert isinstance(prep_doc, dict)

    # Exit 4: build_outside_allocation
    exc4 = BuildOutsideAllocation("spack install", ["hdf5"])
    assert exc4.exit_code == BUILD_REFUSED_EXIT_CODE == 4
    d4 = exc4.to_dict()
    assert d4["kind"] == "build_outside_allocation"
    assert d4["exit_code"] == 4
    assert d4["packages"] == ["hdf5"]

    # Exit 5: jarvis.refusal.v1 on invalid install_query (spack:/<hash>)
    bad_yaml = cwd / "install_bad_query.yaml"
    bad_yaml.write_text(
        yaml.safe_dump(
            {
                "name": "contract_bad_query",
                "scheduler": {"name": "local"},
                "pkgs": [
                    {
                        "pkg_type": "contract_repo.contract_pkg",
                        "pkg_name": "app",
                        "install_method": "spack",
                        "install_query": "spack:/dy77wrb",
                    }
                ],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    bad_proc = _run_jarvis(
        ["ppl", "check", "yaml", str(bad_yaml), "+json"],
        env=env,
        cwd=cwd,
    )
    assert bad_proc.returncode == 5, bad_proc.stderr or bad_proc.stdout
    bad_doc = _parse_json(bad_proc.stdout)
    assert bad_doc["schema_version"] == "jarvis.refusal.v1"

    # Valid Spack spec with edge attributes (virtual provider) passes ppl check
    virt_yaml = cwd / "install_virtual_provider.yaml"
    virt_yaml.write_text(
        yaml.safe_dump(
            {
                "name": "contract_virtual_provider",
                "scheduler": {"name": "local"},
                "pkgs": [
                    {
                        "pkg_type": "contract_repo.contract_pkg",
                        "pkg_name": "app",
                        "install_method": "spack",
                        "install_query": (
                            "paraview@5.13.1 +mpi +adios2 +python ~qt "
                            "^[virtuals=gl] osmesa"
                        ),
                    }
                ],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    virt_proc = _run_jarvis(
        ["ppl", "check", "yaml", str(virt_yaml), "+json"],
        env=env,
        cwd=cwd,
    )
    assert virt_proc.returncode == 0, virt_proc.stderr or virt_proc.stdout
    virt_doc = _parse_json(virt_proc.stdout)
    assert virt_doc["ok"] is True

    # Exit 6: jarvis.failure.v1 with issues.jsonl, settings offers, and JARVIS_SPACK_DECISIONS
    install_dir = tmp_path / "install_failure_ctx"
    ctx = InstallContext(
        install_dir=install_dir,
        mode="install",
        decisions_path=decisions_path,
    )
    ctx.install_settings.append(
        {
            "key": "install_tmpdir",
            "value": "/tmp/custom-build-stage",
            "source": "site_default",
        }
    )
    ctx.open()
    try:
        rec = failure_record(
            ctx,
            stage="spack_install",
            doing="spack install hdf5",
            command=["spack", "install", "hdf5"],
            exit_code=1,
            output="No space left on device",
            packages=["hdf5"],
        )
        ctx.issues_path.write_text(json.dumps(rec) + "\n", encoding="utf-8")
        err = InstallFailed([rec], ctx.issues_path)
    finally:
        ctx.close()

    assert err.exit_code == INSTALL_FAILED_EXIT_CODE == 6
    doc6 = err.to_dict()
    assert doc6["schema_version"] == "jarvis.install-report.v1"
    assert doc6["exit_code"] == 6
    assert doc6["issues"][0]["failure_schema"] == "jarvis.failure.v1"
    assert Path(doc6["issues_path"]) == ctx.issues_path
    lines = [
        json.loads(line)
        for line in ctx.issues_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(lines) == 1
    assert lines[0]["kind"] == "failure"
    assert lines[0]["failure_schema"] == "jarvis.failure.v1"
    assert lines[0]["settings"][0]["key"] == "install_tmpdir"


def test_scheduler_end_time_contracts(monkeypatch: pytest.MonkeyPatch) -> None:
    """scheduler_end.ended_at uses the shared scheduler query path for Slurm/PBS/LSF/Flux."""
    from jarvis_cd.core import queues
    from jarvis_cd.core.scheduler import SCHEDULER_END_SCHEMA, scheduler_end

    def _completed(rc: int, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            args=["mock"], returncode=rc, stdout=stdout, stderr=stderr
        )

    # 1. Slurm completed job in scontrol memory: StartTime + EndTime both from scontrol
    scontrol_cd = (
        "JobId=12345 JobName=tiny JobState=COMPLETED Reason=None "
        "StartTime=2026-12-13T10:00:00 EndTime=2026-12-13T10:00:05\n"
    )
    monkeypatch.setattr(queues, "run_query", lambda argv: (_completed(0, scontrol_cd), None))
    start_doc = queues.scheduler_job_start({"SLURM_JOB_ID": "12345"})
    assert start_doc is not None
    assert start_doc["source"] == "scontrol"
    assert start_doc["started_at"].endswith("Z")

    squeue_cd = "JOBID ST REASON\n12345 CD None\n"
    end_doc = scheduler_end("slurm", "12345", squeue_cd, "COMPLETED", None)
    assert end_doc is not None
    assert end_doc["schema_version"] == SCHEDULER_END_SCHEMA
    assert end_doc["basis"] == "queue"
    assert end_doc["native_state"] == "CD"
    assert end_doc["ended_at"] is not None and end_doc["ended_at"].endswith("Z")
    assert end_doc["ended_at_source"] == "scontrol"
    assert end_doc["ended_at_reason"] is None

    # 2. Slurm non-final state in scontrol: projected EndTime is ignored
    scontrol_run = (
        "JobId=12345 JobState=RUNNING StartTime=2026-12-13T10:00:00 "
        "EndTime=2026-12-13T11:00:00\n"
    )
    monkeypatch.setattr(queues, "run_query", lambda argv: (_completed(0, scontrol_run), None))
    running_end = queues.scheduler_job_end("slurm", "12345")
    assert running_end["ended_at"] is None
    assert running_end["ended_at_source"] is None
    assert running_end["ended_at_reason"] == "job_not_ended"

    # 3. Slurm job aged out of scontrol memory: null with reason
    monkeypatch.setattr(
        queues,
        "run_query",
        lambda argv: (_completed(1, "", "slurm_load_jobs error: Invalid job id specified"), None),
    )
    aged_end = scheduler_end("slurm", "12345", squeue_cd, "COMPLETED", None)
    assert aged_end is not None
    assert aged_end["ended_at"] is None
    assert aged_end["ended_at_source"] is None
    assert aged_end["ended_at_reason"] == "not_in_scheduler"

    # 4. PBS finished job via qstat -xf
    qstat_f = (
        "Job Id: 77.pbs\n"
        "    job_state = F\n"
        "    stime = Sun Dec 13 10:00:00 2026\n"
        "    mtime = Sun Dec 13 10:00:12 2026\n"
    )
    monkeypatch.setattr(queues, "run_query", lambda argv: (_completed(0, qstat_f), None))
    pbs_end = queues.scheduler_job_end("pbs", "77.pbs")
    assert pbs_end["ended_at"] is not None and pbs_end["ended_at"].endswith("Z")
    assert pbs_end["ended_at_source"] == "qstat"
    assert pbs_end["ended_at_reason"] is None

    # 5. LSF finished job via bjobs -json
    bjobs_out = json.dumps({
        "RECORDS": [{
            "STAT": "DONE",
            "START_TIME": "2026-12-13T10:00:00",
            "FINISH_TIME": "2026-12-13T10:00:09",
        }]
    })
    monkeypatch.setattr(queues, "run_query", lambda argv: (_completed(0, bjobs_out), None))
    lsf_end = queues.scheduler_job_end("lsf", "88")
    assert lsf_end["ended_at"] is not None and lsf_end["ended_at"].endswith("Z")
    assert lsf_end["ended_at_source"] == "bjobs"
    assert lsf_end["ended_at_reason"] is None

    # 6. Flux inactive job via flux jobs
    monkeypatch.setattr(
        queues,
        "run_query",
        lambda argv: (_completed(0, "INACTIVE 1765620000.0 1765620007.0\n"), None),
    )
    flux_end = queues.scheduler_job_end("flux", "f123")
    assert flux_end["ended_at"] == "2025-12-13T10:00:07Z"
    assert flux_end["ended_at_source"] == "flux"
    assert flux_end["ended_at_reason"] is None

    # 7. Unsupported provider gives null with reason
    cobalt_end = queues.scheduler_job_end("cobalt", "99")
    assert cobalt_end == {
        "ended_at": None,
        "ended_at_source": None,
        "ended_at_reason": "unsupported_provider",
    }

