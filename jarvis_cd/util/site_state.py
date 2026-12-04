"""Which resource graph JARVIS reads, and where it keeps its own per-site state.

There is one graph per site, one file, and every reader reads that file
alone (:func:`graph_file`); nothing is merged at read time.

* With ``JARVIS_RESOURCE_GRAPH`` the graph is the file it names: the
  cluster's graph. JARVIS never writes it on its own. A gap JARVIS finds in
  it (a section missing, in the legacy form, missing some hosts, or
  differing from what a collection produced) becomes a proposal in the
  site home, and only ``jarvis rg confirm`` writes a proposal into the
  graph, one section at a time (:mod:`jarvis_cd.core.graph_proposals`).
  When the person can't write the cluster's file, the confirm writes the
  person's site copy instead: the cluster file's exact bytes with the
  confirmed sections spliced in. While that copy's origin record names
  this same cluster file, the copy is the graph.
* Without it the graph is ``<site home>/resource_graph.yaml`` (the JARVIS
  root's when the site home is not shared), and JARVIS writes it directly:
  ``rg build``, the net facts a launch collects, placement answers.

The site home is:

* ``JARVIS_SITE_HOME`` when set, with or without a site graph;
* else, when a site graph is named, ``~/.ppi-jarvis/site``: one home shared
  by every JARVIS root of this person (a relay's per-job roots included);
* else the JARVIS root (``JARVIS_ROOT``, else ``~/.ppi-jarvis``), as before.

It holds the proposals (``graph-proposals.yaml``), the site copy
(``site-graph-copy.yaml`` and its origin record ``site-graph-copy.json``),
the ``site-facts/`` answers, ``skills/``, ``miniforge3/`` and the chained
``spacks/``; and, without a site graph, the graph itself. A
``resource_graph.yaml`` left in the site home beside a site graph (an older
JARVIS kept its own sections there) is no longer read; :func:`graph_status`
names it.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

RESOURCE_GRAPH_ENVIRONMENT = "JARVIS_RESOURCE_GRAPH"
SITE_HOME_ENVIRONMENT = "JARVIS_SITE_HOME"
GRAPH_NAME = "resource_graph.yaml"
PROPOSALS_NAME = "graph-proposals.yaml"
SITE_COPY_STEM = "site-graph-copy"
SITE_COPY_SCHEMA = "jarvis.site-graph-copy.v1"
GRAPH_STATUS_SCHEMA = "jarvis.graph-status.v1"
LOCK_NAME = ".resource_graph.lock"


def site_graph_file() -> Optional[Path]:
    """The cluster's graph (``JARVIS_RESOURCE_GRAPH``), or None when none is named."""
    value = os.environ.get(RESOURCE_GRAPH_ENVIRONMENT, "").strip()
    return Path(value).expanduser().resolve() if value else None


def _jarvis_root() -> Path:
    try:
        from jarvis_cd.core.config import Jarvis

        instance = Jarvis._instance
        if instance is not None and getattr(instance, "_initialized", False):
            return Path(instance.jarvis_root)
    except Exception:
        pass
    root = os.environ.get("JARVIS_ROOT", "").strip()
    return Path(root).expanduser() if root else Path.home() / ".ppi-jarvis"


def configured_site_home() -> Optional[Path]:
    """``JARVIS_SITE_HOME``, or None when it is not set."""
    value = os.environ.get(SITE_HOME_ENVIRONMENT, "").strip()
    return Path(value).expanduser().resolve() if value else None


def shared_site_home() -> bool:
    """Whether the site home is shared by roots (a site graph or JARVIS_SITE_HOME).

    False only when every root is its own site record.
    """
    return site_graph_file() is not None or configured_site_home() is not None


def site_home() -> Path:
    """The directory where JARVIS keeps its own per-site state (writable).

    ``JARVIS_SITE_HOME`` when set; else ``~/.ppi-jarvis/site`` with a site
    graph; else the JARVIS root, so every root is its own site record.
    """
    configured = configured_site_home()
    if configured is not None:
        return configured
    if site_graph_file() is None:
        return _jarvis_root()
    return (Path.home() / ".ppi-jarvis" / "site").resolve()


def _state_home() -> Path:
    """:func:`site_home`, refused when it would hold the site graph itself.

    Raises ValueError when ``JARVIS_SITE_HOME`` names the site graph's
    directory: JARVIS's state (proposals, site copy, answers) would then
    sit in the cluster's directory.
    """
    home = site_home()
    site = site_graph_file()
    if site is not None and (home / GRAPH_NAME).resolve() == site:
        raise ValueError(
            f"{SITE_HOME_ENVIRONMENT} {home} holds the site graph {site} "
            f"({RESOURCE_GRAPH_ENVIRONMENT}); JARVIS never writes that graph on "
            f"its own, so its own state needs another directory"
        )
    return home


def home_graph_file() -> Path:
    """``<site home>/resource_graph.yaml``.

    The graph itself when no site graph is named. Beside a site graph it is
    a former JARVIS graph that is no longer read (see :func:`graph_status`).
    Raises ValueError as :func:`_state_home` does.
    """
    return _state_home() / GRAPH_NAME


def proposals_file() -> Path:
    """``<site home>/graph-proposals.yaml``: proposed sections, never graph data."""
    return _state_home() / PROPOSALS_NAME


def site_copy_file(site: Optional[Path] = None) -> Path:
    """The person's copy of the cluster graph, in the site home.

    ``site-graph-copy.yaml``; ``site-graph-copy.graph.json`` when the
    cluster's graph is JSON (``site-graph-copy.json`` is the origin record).
    """
    site = site if site is not None else site_graph_file()
    if site is not None and site.suffix.lower() == ".json":
        return _state_home() / f"{SITE_COPY_STEM}.graph.json"
    return _state_home() / f"{SITE_COPY_STEM}.yaml"


def site_copy_record_file() -> Path:
    """``<site home>/site-graph-copy.json``: what the site copy is a copy of."""
    return _state_home() / f"{SITE_COPY_STEM}.json"


def read_site_copy_record() -> Optional[Dict[str, Any]]:
    """The site copy's origin record, or None when absent or unreadable."""
    try:
        data = json.loads(site_copy_record_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("schema_version") != SITE_COPY_SCHEMA:
        return None
    return data


def _active_site_copy(site: Path) -> Optional[Path]:
    """The site copy when it exists and its origin record names ``site``."""
    try:
        copy = site_copy_file(site)
        record = read_site_copy_record()
    except ValueError:
        return None
    if record is None or str(record.get("copy_of") or "") != str(site):
        return None
    return copy if copy.is_file() else None


def graph_file() -> Path:
    """The one graph every reader reads.

    With ``JARVIS_RESOURCE_GRAPH``: that file, or the person's site copy
    when it exists and its origin record names that same file. Without it:
    ``<site home>/resource_graph.yaml``.
    """
    site = site_graph_file()
    if site is None:
        return site_home() / GRAPH_NAME
    return _active_site_copy(site) or site


def published_dir(name: str) -> Optional[Path]:
    """``<site graph dir>/<name>`` (read-only), or None without a site graph."""
    site = site_graph_file()
    if site is None:
        return None
    directory = site.parent / name
    try:
        if directory.resolve() == (site_home() / name).resolve():
            return None
    except (OSError, RuntimeError):
        return None
    return directory


def load_graph_file(path: Optional[Path]
                    ) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """One graph file as ``(mapping, error)``.

    An absent file is ``(None, None)``. A file that exists but can't be read
    or parsed, or is not a mapping, is ``(None, {"path", "error"})`` with the
    reader's own error text.
    """
    if path is None:
        return None, None
    import yaml

    try:
        text = Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        return None, None
    except OSError as error:
        return None, {"path": str(path), "error": str(error)[:1024]}
    try:
        data = json.loads(text) if Path(path).suffix.lower() == ".json" else yaml.safe_load(text)
    except (ValueError, yaml.YAMLError) as error:
        return None, {"path": str(path), "error": str(error)[:1024]}
    if data is None:
        return None, None
    if not isinstance(data, dict):
        return None, {"path": str(path),
                      "error": f"the graph is a {type(data).__name__}, not a mapping"}
    return data, None


def read_graph_file(path: Optional[Path]) -> Optional[Dict[str, Any]]:
    """One graph file as a mapping; None when absent, empty or unreadable."""
    return load_graph_file(path)[0]


def effective_graph() -> Dict[str, Any]:
    """The graph JARVIS acts on: :func:`graph_file`, read as it is."""
    return effective_graph_status()["graph"]


def effective_graph_status() -> Dict[str, Any]:
    """The graph with its file and read errors.

    ``graph``: the mapping in :func:`graph_file`. ``section_files``: per
    top-level section, that file. ``files``: the file read. ``errors``:
    ``{"path", "error"}`` when the file exists but could not be read.
    """
    path = graph_file()
    graph, error = load_graph_file(path)
    return {
        "graph": dict(graph or {}),
        "section_files": {key: str(path) for key in (graph or {})},
        "files": [str(path)],
        "errors": [error] if error else [],
    }


def sha256_file(path: Path) -> Optional[str]:
    """The file's sha256, or None when it can't be read."""
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return None


def graph_status() -> Dict[str, Any]:
    """``jarvis.graph-status.v1``: which graph JARVIS reads and what is beside it.

    ``origin`` is ``site`` (the cluster's file), ``site_copy`` (the person's
    copy of it) or ``jarvis`` (no site graph: JARVIS's own). ``copy`` says
    what the site copy copies and whether the cluster file changed since.
    ``unused`` names a former JARVIS graph in the site home beside a site
    graph; it is never read, changed or deleted.
    """
    site = site_graph_file()
    path = graph_file()
    origin = "jarvis" if site is None else ("site" if path == site else "site_copy")
    copy: Optional[Dict[str, Any]] = None
    if origin == "site_copy" and site is not None:
        record = read_site_copy_record() or {}
        copy = {"copy_of": record.get("copy_of"), "copied_at": record.get("copied_at"),
                "source_changed": sha256_file(site) != record.get("source_sha256")}
    unused: List[Dict[str, Any]] = []
    proposals: Optional[str] = None
    try:
        proposals = str(proposals_file())
        leftover = home_graph_file() if site is not None else None
    except ValueError:
        leftover = None
    if leftover is not None and leftover.is_file():
        data, _error = load_graph_file(leftover)
        unused.append({"path": str(leftover), "sections": sorted(data or {}),
                       "why": "JARVIS's former graph beside the site's graph: no longer read"})
    return {
        "schema_version": GRAPH_STATUS_SCHEMA,
        "graph": str(path),
        "origin": origin,
        "site_graph": str(site) if site is not None else None,
        "copy": copy,
        "unused": unused,
        "proposals": proposals,
    }


def graph_sources() -> Dict[str, Any]:
    """The graph read and the site home, for records."""
    site = site_graph_file()
    return {
        "site_graph": str(site) if site is not None else None,
        "graph": str(graph_file()),
        "site_home": str(site_home()),
    }


@contextlib.contextmanager
def state_lock(directory: Path) -> Iterator[None]:
    """Hold ``<directory>/.resource_graph.lock`` (flock where there is one)."""
    directory.mkdir(parents=True, exist_ok=True)
    with open(directory / LOCK_NAME, "a+") as lock:
        try:
            import fcntl

            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)  # type: ignore[attr-defined]
        except ImportError:  # pragma: no cover - non-POSIX
            pass
        yield


def write_private(path: Path, text: str, *, mode: int = 0o600) -> None:
    """Write ``text`` to ``path`` atomically with ``mode`` (temp, fsync, replace)."""
    import tempfile

    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.",
                                             suffix=".tmp", text=True)
    try:
        if os.name != "nt":
            os.fchmod(descriptor, mode)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)
