"""One graph per site: what JARVIS collects is a proposal; confirm writes one section."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest
import yaml

from jarvis_cd.core import graph_proposals
from jarvis_cd.core.config import Jarvis
from jarvis_cd.core.graph_proposals import GraphSpliceError, splice_graph_text, splice_section
from jarvis_cd.core.issues import JarvisIssueError
from jarvis_cd.util import site_state
from jarvis_cd.util.network import classify_net_section, persist_net_section

POSIX = os.name != "nt"
LEGACY_NET = [
    {"domain": "eth0", "fabric": "10.0.0.0/24", "provider": "tcp", "shared": True},
    {"domain": "ib0", "fabric": "10.1.0.0/24", "provider": "verbs", "shared": True},
]
GRAPH_TEXT = (
    "# the cluster's graph: keep this comment\n"
    "fs:\n"
    "- mount: /scratch   # inline comment\n"
    "  avail: 1T\n"
    "\n"
    "# the network, legacy form\n"
    "net:\n"
    "- domain: eth0\n"
    "  fabric: 10.0.0.0/24\n"
    "  provider: tcp\n"
    "  shared: true\n"
    "- domain: ib0\n"
    "  fabric: 10.1.0.0/24\n"
    "  provider: verbs\n"
    "  shared: true\n"
    "\n"
    "# storage last\n"
    "storage: {}\n"
)
CPU = {"smallest": {"physical_cores": 20, "threads_per_core": 2, "cpus": 40,
                    "sockets": 2, "cores_per_socket": 10},
       "heterogeneous": False}


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.delenv("JARVIS_RESOURCE_GRAPH", raising=False)
    monkeypatch.setenv("JARVIS_SITE_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("JARVIS_ROOT", str(tmp_path / "root"))
    Jarvis._instance = None
    yield (tmp_path / "home").resolve()
    Jarvis._instance = None


@pytest.fixture
def site_graph(home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    graph = tmp_path / "cluster" / "resource_graph.yaml"
    graph.parent.mkdir()
    graph.write_text(GRAPH_TEXT, encoding="utf-8")
    monkeypatch.setenv("JARVIS_RESOURCE_GRAPH", str(graph))
    Jarvis._instance = None
    return graph.resolve()


# -- which graph is read -------------------------------------------------------


def test_without_a_site_graph_the_graph_is_the_site_homes(home: Path):
    assert site_state.graph_file() == home / "resource_graph.yaml"
    status = site_state.graph_status()
    assert status["origin"] == "jarvis" and status["site_graph"] is None
    assert status["unused"] == [] and status["copy"] is None
    assert status["proposals"] == str(home / "graph-proposals.yaml")


def test_a_site_graph_is_read_alone_and_the_former_graph_is_named(site_graph: Path,
                                                                  home: Path):
    home.mkdir(parents=True)
    former = home / "resource_graph.yaml"
    former.write_text(yaml.safe_dump({"net": {"selected": {"interface": "eth9"}},
                                      "cpu": CPU}))
    assert site_state.graph_file() == site_graph
    graph = site_state.effective_graph()
    assert graph["net"] == LEGACY_NET and "cpu" not in graph
    status = site_state.graph_status()
    assert status["origin"] == "site" and status["graph"] == str(site_graph)
    assert status["unused"] == [{"path": str(former), "sections": ["cpu", "net"],
                                 "why": "JARVIS's former graph beside the site's graph: "
                                        "no longer read"}]
    assert yaml.safe_load(former.read_text())["cpu"] == CPU


def test_the_site_copy_is_read_only_when_its_record_names_the_site_graph(
        site_graph: Path, home: Path):
    home.mkdir(parents=True)
    copy = home / "site-graph-copy.yaml"
    copy.write_text(GRAPH_TEXT + "cpu: {}\n")
    record = {"schema_version": site_state.SITE_COPY_SCHEMA, "copy_of": str(site_graph),
              "copied_at": "2026-01-01T00:00:00Z",
              "source_sha256": site_state.sha256_file(site_graph), "confirmed": ["cpu"]}
    (home / "site-graph-copy.json").write_text(json.dumps(record))
    assert site_state.graph_file() == copy
    status = site_state.graph_status()
    assert status["origin"] == "site_copy"
    assert status["copy"]["source_changed"] is False

    site_graph.write_text(GRAPH_TEXT + "# changed\n")
    assert site_state.graph_status()["copy"]["source_changed"] is True

    record["copy_of"] = str(site_graph.parent / "other.yaml")
    (home / "site-graph-copy.json").write_text(json.dumps(record))
    assert site_state.graph_file() == site_graph


# -- splicing one section ---------------------------------------------------------


def test_splice_replaces_a_legacy_column_zero_list_and_keeps_every_other_byte():
    value = {"schema_version": "jarvis.net.v1", "collected_on": ["n1", "n2"]}
    new = splice_section(GRAPH_TEXT, "net", value)
    head = GRAPH_TEXT[:GRAPH_TEXT.index("net:\n")]
    tail = GRAPH_TEXT[GRAPH_TEXT.index("\n# storage last"):]
    assert new.startswith(head) and new.endswith(tail)
    assert yaml.safe_load(new)["net"] == value
    assert "# the network, legacy form\n" in new and "# inline comment" in new


def test_splice_appends_an_absent_section():
    new = splice_section("fs: []", "cpu", CPU)
    assert new.startswith("fs: []\ncpu:\n")
    assert yaml.safe_load(new) == {"fs": [], "cpu": CPU}


def test_splice_graph_text_places_the_provenance():
    provenance = {"source": "sysfs", "confirmed_at": "now"}
    mapping = yaml.safe_load(splice_graph_text(GRAPH_TEXT, "cpu", CPU, provenance))
    assert mapping["cpu"]["confirmed"] == provenance
    assert mapping["cpu"]["smallest"] == CPU["smallest"]
    listed = yaml.safe_load(splice_graph_text(GRAPH_TEXT, "fs", [{"mount": "/x"}],
                                              provenance))
    assert listed["fs"] == [{"mount": "/x"}] and listed["fs_confirmed"] == provenance
    as_json = json.loads(splice_graph_text('{"fs": []}', "cpu", CPU, provenance,
                                           json_file=True))
    assert as_json["fs"] == [] and as_json["cpu"]["confirmed"] == provenance


@pytest.mark.parametrize("text", [
    "{net: [], fs: []}\n",           # the section is not a column-0 line
    "net: 1\nnet: 2\n",              # twice
    "a: 1\n---\nb: 2\n",             # two documents
    "- a\n- b\n",                    # not a mapping
    "base: &b {x: 1}\nother: *b\n",  # replacing base would break the alias
])
def test_splice_refuses_what_it_cannot_do_alone(text: str):
    section = "base" if "base" in text else "net"
    with pytest.raises(GraphSpliceError):
        splice_graph_text(text, section, {"x": 2}, {"source": "sysfs"})


# -- proposals and confirm --------------------------------------------------------


def test_a_launch_collection_with_a_site_graph_is_a_proposal(site_graph: Path, home: Path):
    before = site_graph.read_bytes()
    net = {"schema_version": "jarvis.net.v1", "collected_on": ["n1", "n2"],
           "selected": {"data": {"cidr": "10.1.0.0/24"}}}
    result = persist_net_section(net, reasons=["net_legacy_form"])
    assert result["persisted"] is False and result["proposed"] is True
    assert result["net"]["collected_on"] == ["n1", "n2"]
    assert result["proposals"] == str(home / "graph-proposals.yaml")
    assert site_graph.read_bytes() == before
    assert not (home / "resource_graph.yaml").exists()
    if POSIX:
        assert stat.S_IMODE((home / "graph-proposals.yaml").stat().st_mode) == 0o600

    document = graph_proposals.report()
    entry = document["sections"]["net"]
    assert entry["why"] == "legacy_form" and entry["reasons"] == ["net_legacy_form"]
    assert list(entry["alternatives"]) == ["collector"] and entry["agree"] is True
    assert document["graph_status"]["origin"] == "site"
    # proposals are never graph data
    assert site_state.effective_graph()["net"] == LEGACY_NET


def test_confirm_writes_the_section_alone_and_keeps_the_mode(site_graph: Path, home: Path):
    if POSIX:
        site_graph.chmod(0o644)
    persist_net_section({"schema_version": "jarvis.net.v1", "collected_on": ["n1"],
                         "selected": {}}, reasons=["net_legacy_form"])
    result = graph_proposals.confirm("net")
    assert result["schema_version"] == "jarvis.graph-confirm.v1"
    assert (result["section"], result["source"], result["written"]) == (
        "net", "collector", "replaced")
    assert result["graph"] == str(site_graph)
    text = site_graph.read_text(encoding="utf-8")
    assert text.startswith("# the cluster's graph: keep this comment\nfs:\n")
    assert text.endswith("\n# storage last\nstorage: {}\n")
    net = yaml.safe_load(text)["net"]
    assert classify_net_section(net)["form"] == "v1"
    assert net["confirmed"]["source"] == "collector"
    if POSIX:
        assert result["mode"] == "0644"
        assert stat.S_IMODE(site_graph.stat().st_mode) == 0o644
    assert graph_proposals.report()["sections"] == {}


def test_confirm_needs_a_source_when_the_proposals_disagree(home: Path):
    graph_proposals.record("cpu", CPU, "sysfs", why="missing")
    other = {"smallest": {**CPU["smallest"], "threads_per_core": 1, "cpus": 20},
             "heterogeneous": False}
    graph_proposals.record("cpu", other, "scheduler_config", why="missing")
    assert graph_proposals.load()["sections"]["cpu"]["agree"] is False
    with pytest.raises(JarvisIssueError) as refused:
        graph_proposals.confirm("cpu")
    issue, = refused.value.issues
    assert issue["kind"] == "graph_proposal_conflict"
    assert {item["source"] for item in issue["candidates"]} == {"sysfs", "scheduler_config"}
    assert not (home / "resource_graph.yaml").exists()

    result = graph_proposals.confirm("cpu", source="sysfs")
    assert result["written"] == "replaced"
    written = yaml.safe_load((home / "resource_graph.yaml").read_text())
    assert written["cpu"]["smallest"]["threads_per_core"] == 2
    assert written["cpu"]["confirmed"]["source"] == "sysfs"
    if POSIX:
        assert result["mode"] == "0600"


@pytest.mark.skipif(not POSIX or os.geteuid() == 0, reason="needs POSIX permissions")
def test_an_unwritable_cluster_graph_gets_a_site_copy(site_graph: Path, home: Path):
    before = site_graph.read_bytes()
    site_graph.chmod(0o444)
    site_graph.parent.chmod(0o555)
    try:
        graph_proposals.record("cpu", CPU, "sysfs", why="missing")
        result = graph_proposals.confirm("cpu")
        copy = home / "site-graph-copy.yaml"
        assert result["written"] == "site_copy" and result["graph"] == str(copy)
        assert site_graph.read_bytes() == before
        assert stat.S_IMODE(copy.stat().st_mode) == 0o444
        assert copy.read_text().startswith(before.decode())
        record = json.loads((home / "site-graph-copy.json").read_text())
        assert record["copy_of"] == str(site_graph) and record["confirmed"] == ["cpu"]
        assert site_state.graph_file() == copy
        assert site_state.effective_graph()["cpu"]["smallest"] == CPU["smallest"]

        # a later confirm splices into the copy
        graph_proposals.record("fs", [{"mount": "/new"}], "rg_build", why="differs")
        graph_proposals.confirm("fs")
        data = yaml.safe_load(copy.read_text())
        assert data["fs"] == [{"mount": "/new"}] and "cpu" in data
        record = json.loads((home / "site-graph-copy.json").read_text())
        assert record["confirmed"] == ["cpu", "fs"]
    finally:
        site_graph.parent.chmod(0o755)
        site_graph.chmod(0o644)
