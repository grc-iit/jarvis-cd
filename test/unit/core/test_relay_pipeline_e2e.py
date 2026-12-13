"""End-to-end relay pipeline lifecycle driven through PSI/J's real local JobExecutor.

Uses a tiny custom repo package under ``JARVIS_NO_BUILTIN=1`` and ``scheduler: {name: local}``
with no fake scheduler scripts and no legacy ``ppl create/append/status/stop`` verbs.
Exercises:
- ``jarvis init ... +no_builtin`` and ``jarvis repo add`` / ``jarvis repo list +json``
- ``jarvis ppl submit yaml <file> +plan +json`` and ``--plan_sha256`` binding + exit-5 refusal
- Real PSI/J ``local`` ``JobExecutor`` running ``jarvis_cd.submit.entry`` -> hostfile ->
  snapshot ``ppl run yaml`` -> ``components.jsonl`` (``jarvis.job.v1``)
- ``jarvis execution get|artifacts +json``
- ``jarvis execution stop|cancel +json`` on a running local PSI/J job
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
import yaml

pytestmark = pytest.mark.skipif(
    os.name == "nt",
    reason="PSI/J local JobExecutor batch shell entrypoint requires POSIX",
)

CUSTOM_PKG_CODE = textwrap.dedent(
    '''\
    import json
    import os
    import time
    from pathlib import Path

    from jarvis_cd.core.pkg import Application


    class RelayProbe(Application):
        """Tiny custom repo package for real PSI/J local E2E testing."""

        def _init(self):
            pass

        def _configure_menu(self):
            return [
                {"name": "mode", "msg": "fast or wait", "type": str, "default": "fast"},
                {"name": "marker_dir", "msg": "Marker directory", "type": str, "default": ""},
                {"name": "sleep_s", "msg": "Max wait seconds", "type": float, "default": 30.0},
            ]

        def _configure(self, **kwargs):
            self.update_config(kwargs, rebuild=False)

        def start(self):
            marker_dir = Path(self.config["marker_dir"])
            marker_dir.mkdir(parents=True, exist_ok=True)
            hostfile = self.jarvis.hostfile.path if self.jarvis.hostfile else None
            payload = {
                "mode": self.config["mode"],
                "hostfile": str(hostfile) if hostfile else None,
                "pid": os.getpid(),
            }
            (marker_dir / "started.json").write_text(
                json.dumps(payload), encoding="utf-8"
            )
            if self.config["mode"] == "wait":
                stop_file = marker_dir / "stop.signal"
                deadline = time.monotonic() + float(self.config["sleep_s"])
                while time.monotonic() < deadline:
                    if stop_file.exists():
                        break
                    time.sleep(0.1)
            (marker_dir / "finished.txt").write_text("done\\n", encoding="utf-8")

        def stop(self):
            marker_dir = Path(self.config["marker_dir"])
            marker_dir.mkdir(parents=True, exist_ok=True)
            (marker_dir / "stop.signal").write_text("stopped\\n", encoding="utf-8")

        def clean(self):
            pass
    '''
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


def _parse_last_json(stdout: str) -> Dict[str, Any]:
    text = stdout.strip()
    assert text, "expected JSON output on stdout"
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        for line in reversed(text.splitlines()):
            line = line.strip()
            if line.startswith("{"):
                return json.loads(line)
        raise


def _poll_execution(
    env: Dict[str, str],
    cwd: Path,
    pipeline_id: str,
    execution_id: str,
    *,
    timeout_s: float = 45.0,
) -> Dict[str, Any]:
    terminal = {"completed", "failed", "canceled"}
    deadline = time.monotonic() + timeout_s
    last: Optional[Dict[str, Any]] = None
    while time.monotonic() < deadline:
        proc = _run_jarvis(
            [
                "execution",
                "get",
                execution_id,
                "--pipeline-id",
                pipeline_id,
                "+json",
            ],
            env=env,
            cwd=cwd,
        )
        assert proc.returncode == 0, proc.stderr or proc.stdout
        last = _parse_last_json(proc.stdout)
        if last.get("state") in terminal:
            return last
        time.sleep(0.25)
    raise AssertionError(
        f"execution {execution_id} did not reach terminal state: {last}"
    )


@pytest.fixture
def relay_workspace(tmp_path: Path) -> Dict[str, Any]:
    """Isolated JARVIS_ROOT with JARVIS_NO_BUILTIN=1 and a tiny custom repo."""
    root = tmp_path / "jarvis_root"
    site_home = tmp_path / "site_home"
    work_dir = tmp_path / "work"
    work_dir.mkdir()

    custom_repo = tmp_path / "custom_repo"
    pkg_dir = custom_repo / "custom_repo" / "relay_probe"
    pkg_dir.mkdir(parents=True)
    (custom_repo / "custom_repo" / "__init__.py").write_text("", encoding="utf-8")
    (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
    (pkg_dir / "pkg.py").write_text(CUSTOM_PKG_CODE, encoding="utf-8")

    env = os.environ.copy()
    env["JARVIS_ROOT"] = str(root)
    env["JARVIS_SITE_HOME"] = str(site_home)
    env["JARVIS_NO_BUILTIN"] = "1"
    env.pop("JARVIS_RESOURCE_GRAPH", None)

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

    list_proc = _run_jarvis(["repo", "list", "+json"], env=env, cwd=work_dir)
    assert list_proc.returncode == 0, list_proc.stderr or list_proc.stdout
    repos_doc = _parse_last_json(list_proc.stdout)
    assert repos_doc["schema_version"] == "jarvis.repos.v1"
    assert repos_doc["builtin_disabled"] is True
    assert [r["name"] for r in repos_doc["repos"]] == ["custom_repo"]

    return {
        "root": root,
        "site_home": site_home,
        "work_dir": work_dir,
        "custom_repo": custom_repo,
        "env": env,
    }


def _write_pipeline_yaml(
    path: Path,
    *,
    name: str,
    mode: str,
    marker_dir: Path,
    sleep_s: float = 30.0,
) -> Path:
    doc = {
        "name": name,
        "scheduler": {"name": "local"},
        "pkgs": [
            {
                "pkg_type": "custom_repo.relay_probe",
                "pkg_name": "probe",
                "mode": mode,
                "marker_dir": str(marker_dir),
                "sleep_s": sleep_s,
            }
        ],
    }
    path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return path


def test_relay_local_psij_plan_submit_run_and_artifacts(
    relay_workspace: Dict[str, Any], tmp_path: Path
) -> None:
    """Real PSI/J local execution: plan -> bind -> entry -> hostfile -> components.jsonl -> artifacts."""
    env = relay_workspace["env"]
    cwd = relay_workspace["work_dir"]
    marker_dir = tmp_path / "markers_fast"
    ppl_yaml = _write_pipeline_yaml(
        cwd / "fast.yaml",
        name="relay_e2e_fast",
        mode="fast",
        marker_dir=marker_dir,
    )
    execution_id = "e2e-fast-001"

    # 1. Plan (+plan +json)
    plan_proc = _run_jarvis(
        [
            "ppl",
            "submit",
            "yaml",
            str(ppl_yaml),
            "--execution-id",
            execution_id,
            "+plan",
            "+json",
        ],
        env=env,
        cwd=cwd,
    )
    assert plan_proc.returncode == 0, plan_proc.stderr or plan_proc.stdout
    plan = _parse_last_json(plan_proc.stdout)
    assert plan["schema_version"] == "jarvis.submit-plan.v1"
    assert plan["scheduler"] == "local"
    assert plan["would_submit"] is True
    plan_sha = plan["plan_sha256"]
    assert isinstance(plan_sha, str) and len(plan_sha) == 64

    # 2. Wrong --plan_sha256 refuses with exit 5 (jarvis.refusal.v1)
    bad_proc = _run_jarvis(
        [
            "ppl",
            "submit",
            "yaml",
            str(ppl_yaml),
            "--execution-id",
            execution_id,
            "--plan_sha256",
            "0" * 64,
            "+json",
        ],
        env=env,
        cwd=cwd,
    )
    assert bad_proc.returncode == 5, bad_proc.stderr or bad_proc.stdout
    refusal = _parse_last_json(bad_proc.stdout)
    assert refusal["schema_version"] == "jarvis.refusal.v1"
    assert refusal["kind"] == "submission_plan_changed"

    # 3. Bound submit via real PSI/J local JobExecutor
    submit_proc = _run_jarvis(
        [
            "ppl",
            "submit",
            "yaml",
            str(ppl_yaml),
            "--execution-id",
            execution_id,
            "--plan_sha256",
            plan_sha,
            "+json",
        ],
        env=env,
        cwd=cwd,
    )
    assert submit_proc.returncode == 0, submit_proc.stderr or submit_proc.stdout
    handle = _parse_last_json(submit_proc.stdout)
    assert handle["schema_version"] == "jarvis.execution.handle.v1"
    assert handle["execution_id"] == execution_id
    assert handle["scheduler_provider"] == "local"

    # 4. Poll execution get +json to completion
    record = _poll_execution(env, cwd, "relay_e2e_fast", execution_id)
    assert record["schema_version"] == "jarvis.execution.record.v1"
    assert record["state"] == "completed", record
    assert record["return_code"] == 0

    # 5. Verify jarvis_cd.submit.entry wrote hostfile, ran snapshot, and logged components.jsonl
    started = json.loads((marker_dir / "started.json").read_text(encoding="utf-8"))
    assert started["mode"] == "fast"
    assert (marker_dir / "finished.txt").read_text(encoding="utf-8").strip() == "done"

    hostfile = Path(plan["hostfile"])
    assert hostfile.is_file() and hostfile.read_text(encoding="utf-8").strip()

    components_path = Path(plan["component_states"])
    assert components_path.is_file()
    events = [
        json.loads(line)
        for line in components_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert events
    assert all(ev.get("schema_version") == "jarvis.job.v1" for ev in events)
    assert any(ev.get("component") == "probe" for ev in events)

    # 6. Verify execution artifacts +json
    art_proc = _run_jarvis(
        [
            "execution",
            "artifacts",
            execution_id,
            "--pipeline-id",
            "relay_e2e_fast",
            "+json",
        ],
        env=env,
        cwd=cwd,
    )
    assert art_proc.returncode == 0, art_proc.stderr or art_proc.stdout
    artifacts = _parse_last_json(art_proc.stdout)
    assert artifacts["schema_version"] == "jarvis.execution.artifacts.v1"
    assert artifacts["execution_id"] == execution_id
    artifact_ids = {item["artifact_id"] for item in artifacts["artifacts"]}
    assert {"stdout", "stderr"}.issubset(artifact_ids)


def test_relay_local_psij_execution_stop_and_cancel(
    relay_workspace: Dict[str, Any], tmp_path: Path
) -> None:
    """Real PSI/J local execution: execution stop +json and execution cancel +json."""
    env = relay_workspace["env"]
    cwd = relay_workspace["work_dir"]

    # --- execution stop +json ---
    stop_markers = tmp_path / "markers_stop"
    stop_yaml = _write_pipeline_yaml(
        cwd / "wait_stop.yaml",
        name="relay_e2e_stop",
        mode="wait",
        marker_dir=stop_markers,
        sleep_s=60.0,
    )
    stop_id = "e2e-stop-001"
    sub_stop = _run_jarvis(
        [
            "ppl",
            "submit",
            "yaml",
            str(stop_yaml),
            "--execution-id",
            stop_id,
            "+json",
        ],
        env=env,
        cwd=cwd,
    )
    assert sub_stop.returncode == 0, sub_stop.stderr or sub_stop.stdout

    deadline = time.monotonic() + 20.0
    while not (stop_markers / "started.json").exists():
        assert time.monotonic() < deadline, "wait_stop package never started"
        time.sleep(0.1)

    stop_proc = _run_jarvis(
        [
            "execution",
            "stop",
            stop_id,
            "--pipeline-id",
            "relay_e2e_stop",
            "+wait",
            "--timeout",
            "20",
            "+json",
        ],
        env=env,
        cwd=cwd,
    )
    assert stop_proc.returncode == 0, stop_proc.stderr or stop_proc.stdout
    stopped_record = _parse_last_json(stop_proc.stdout)
    assert stopped_record["schema_version"] == "jarvis.execution.record.v1"
    assert stopped_record["state"] in {"completed", "canceled"}
    assert (stop_markers / "stop.signal").exists()

    # --- execution cancel +json ---
    cancel_markers = tmp_path / "markers_cancel"
    cancel_yaml = _write_pipeline_yaml(
        cwd / "wait_cancel.yaml",
        name="relay_e2e_cancel",
        mode="wait",
        marker_dir=cancel_markers,
        sleep_s=60.0,
    )
    cancel_id = "e2e-cancel-001"
    sub_cancel = _run_jarvis(
        [
            "ppl",
            "submit",
            "yaml",
            str(cancel_yaml),
            "--execution-id",
            cancel_id,
            "+json",
        ],
        env=env,
        cwd=cwd,
    )
    assert sub_cancel.returncode == 0, sub_cancel.stderr or sub_cancel.stdout

    deadline = time.monotonic() + 20.0
    while not (cancel_markers / "started.json").exists():
        assert time.monotonic() < deadline, "wait_cancel package never started"
        time.sleep(0.1)

    cancel_proc = _run_jarvis(
        [
            "execution",
            "cancel",
            cancel_id,
            "--pipeline-id",
            "relay_e2e_cancel",
            "+json",
        ],
        env=env,
        cwd=cwd,
    )
    assert cancel_proc.returncode == 0, cancel_proc.stderr or cancel_proc.stdout
    canceled_record = _parse_last_json(cancel_proc.stdout)
    assert canceled_record["schema_version"] == "jarvis.execution.record.v1"
    final_cancel = _poll_execution(env, cwd, "relay_e2e_cancel", cancel_id)
    assert final_cancel["state"] in {"canceled", "failed", "completed"}
