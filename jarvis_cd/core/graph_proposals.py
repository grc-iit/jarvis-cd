"""Proposed graph sections, and the confirm that writes one into the graph.

With a site graph (``JARVIS_RESOURCE_GRAPH``) JARVIS never writes the graph
on its own. When a collection finds a gap (a top-level section that is
missing, in the legacy form, missing some hosts, or different from what the
collection produced) the collected value becomes a proposal in
``<site home>/graph-proposals.yaml``. Proposals are never read as graph
data. ``jarvis rg confirm SECTION`` writes one proposed section into the
graph and keeps every other byte of the file and its mode; when the person
can't write the cluster's file it writes the person's site copy instead
(see :mod:`jarvis_cd.util.site_state`).

Without a site graph JARVIS writes its own graph directly; proposals then
come only from evidence JARVIS does not write on its own (the scheduler's
configuration), and the confirm writes into JARVIS's own graph.

The proposals file (``jarvis.graph-proposals.v1``)::

    schema_version: jarvis.graph-proposals.v1
    graph: <the graph file the proposals are for>
    sections:
      <section>:
        why: missing | legacy_form | missing_hosts | differs
        reasons: [...]
        alternatives:
          <source>:
            value: <the section>
            proposed_at: <UTC ISO>
            detail: {...}
        agree: true | false
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

from jarvis_cd.core.issues import JarvisIssueError, make_jarvis_issue
from jarvis_cd.util import site_state

SCHEMA = "jarvis.graph-proposals.v1"
CONFIRM_SCHEMA = "jarvis.graph-confirm.v1"
SOURCES = ("collector", "sysfs", "scheduler_config", "rg_build", "rg_load", "net_set")
# Which alternative a confirm takes when the alternatives agree.
PICK_ORDER = ("sysfs", "collector", "rg_build", "rg_load", "net_set", "scheduler_config")
WHY = ("missing", "legacy_form", "missing_hosts", "differs")
# Person records, not collected facts: never proposed.
PERSON_SECTIONS = ("install_placement", "software", "node_facts")
PROVENANCE_KEY = "confirmed"
DEFAULT_SOURCES = {"cpu": "sysfs", "net": "collector"}


class GraphSpliceError(ValueError):
    """The section can't be written into the graph without changing other data."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _plain(value: Any) -> Any:
    """``value`` as plain JSON-like data (what YAML safe_dump accepts)."""
    return json.loads(json.dumps(value, default=str))


def _strip(value: Any) -> Any:
    """``value`` without its confirm provenance."""
    if isinstance(value, dict) and PROVENANCE_KEY in value:
        return {key: item for key, item in value.items() if key != PROVENANCE_KEY}
    return value


def _short(host: Any) -> str:
    return str(host).split(".", 1)[0]


def _cpu_sizing(value: Any) -> Tuple[Any, Any, bool]:
    value = value if isinstance(value, dict) else {}
    smallest = value.get("smallest") if isinstance(value.get("smallest"), dict) else {}
    return (smallest.get("threads_per_core"), smallest.get("physical_cores"),
            bool(value.get("heterogeneous")))


def values_agree(section: str, values: Sequence[Any]) -> bool:
    """Whether proposed values agree.

    For ``cpu`` only the sizing fields count (``smallest.threads_per_core``,
    ``smallest.physical_cores`` and ``heterogeneous``); any other section's
    values must be equal.
    """
    if len(values) <= 1:
        return True
    if section == "cpu":
        return len({_cpu_sizing(value) for value in values}) == 1
    first = _strip(values[0])
    return all(_strip(value) == first for value in values[1:])


def _refuse(kind: str, message: str, *, section: Optional[str] = None,
            candidates: Iterable[Dict[str, Any]] = (), remedy: Optional[str] = None,
            **details: Any) -> JarvisIssueError:
    return JarvisIssueError([make_jarvis_issue(
        kind=kind, subject="resource_graph", message=message,
        identity={"section": section} if section else None,
        field="--source" if kind == "graph_proposal_conflict" else None,
        details={key: value for key, value in details.items() if value is not None},
        candidates=list(candidates), remedy=remedy,
    )])


@contextlib.contextmanager
def locked() -> Iterator[None]:
    """Hold the site home's ``.resource_graph.lock`` (not reentrant)."""
    with site_state.state_lock(site_state.proposals_file().parent):
        yield


def proposals_graph() -> str:
    """The graph the proposals are for.

    The site graph when one is named (its site copy is the same graph, so
    proposals survive the first confirm into a copy); else JARVIS's own.
    """
    site = site_state.site_graph_file()
    return str(site if site is not None else site_state.graph_file())


def _empty(graph: str) -> Dict[str, Any]:
    return {"schema_version": SCHEMA, "graph": graph, "sections": {}}


def load() -> Dict[str, Any]:
    """The stored proposals for the current graph.

    Proposals stored for another graph file (the site graph changed) are
    left out: they were gaps in a graph JARVIS no longer reads.
    """
    import yaml

    graph = proposals_graph()
    try:
        data = yaml.safe_load(site_state.proposals_file().read_text(encoding="utf-8"))
    except (OSError, ValueError, yaml.YAMLError):
        return _empty(graph)
    if (not isinstance(data, dict) or data.get("schema_version") != SCHEMA
            or str(data.get("graph") or "") != graph
            or not isinstance(data.get("sections"), dict)):
        return _empty(graph)
    sections = {str(name): entry for name, entry in data["sections"].items()
                if isinstance(entry, dict) and isinstance(entry.get("alternatives"), dict)}
    return {"schema_version": SCHEMA, "graph": graph, "sections": sections}


def _save(document: Dict[str, Any]) -> Path:
    import yaml

    path = site_state.proposals_file()
    site_state.write_private(path, yaml.safe_dump(document, sort_keys=False,
                                                  default_flow_style=False))
    return path


def record(section: str, value: Any, source: str, *, why: str,
           reasons: Optional[Iterable[str]] = None,
           detail: Optional[Dict[str, Any]] = None, holding_lock: bool = False) -> Path:
    """Record ``value`` as ``source``'s proposal for ``section``; return the file.

    A later proposal from the same source replaces the earlier one; other
    sources' alternatives are kept. Never writes the graph.
    ``holding_lock``: the caller already holds :func:`locked`.
    """
    if why not in WHY:
        raise ValueError(f"unknown proposal reason {why!r}; expected one of {WHY}")
    context = contextlib.nullcontext() if holding_lock else locked()
    with context:
        document = load()
        entry = document["sections"].get(section) or {}
        alternatives = dict(entry.get("alternatives") or {})
        alternatives[source] = {"value": _plain(value), "proposed_at": _now(),
                                "detail": _plain(detail or {})}
        kept_reasons = list(reasons) if reasons is not None else list(entry.get("reasons") or [])
        document["sections"][section] = {
            "why": why,
            "reasons": kept_reasons,
            "alternatives": alternatives,
            "agree": values_agree(section, [item["value"] for item in alternatives.values()]),
        }
        return _save(document)


def alternative(section: str, source: str) -> Optional[Dict[str, Any]]:
    """One stored alternative (``value``, ``proposed_at``, ``detail``), or None."""
    entry = load()["sections"].get(section) or {}
    found = (entry.get("alternatives") or {}).get(source)
    return found if isinstance(found, dict) else None


def _net_hosts(value: Any) -> set:
    if not isinstance(value, dict):
        return set()
    return {_short(host) for host in value.get("collected_on") or []}


def gap_reason(section: str, existing: Any, value: Any) -> str:
    """Why ``value`` is a proposal against the graph's ``existing`` value."""
    if existing is None:
        return "missing"
    if section == "net":
        from jarvis_cd.util.network import NET_LEGACY_FORM, classify_net_section

        form = classify_net_section(existing)["form"]
        if form == NET_LEGACY_FORM:
            return "legacy_form"
        if form == "v1" and _net_hosts(value) - _net_hosts(existing):
            return "missing_hosts"
    return "differs"


def _detail(section: str, value: Any) -> Dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    if section == "net":
        return {"hosts": value.get("collected_on"), "job": value.get("collected_in"),
                "collected_at": value.get("collected_at")}
    if section == "cpu":
        return {"hosts": sorted(value.get("hosts") or {}), "source": value.get("source")}
    return {}


def propose_graph(graph: Dict[str, Any], *, source: Optional[str] = None,
                  sections: Optional[Iterable[str]] = None) -> Dict[str, Any]:
    """Record every section of ``graph`` that differs from the graph file.

    ``sections`` limits which top-level sections are looked at (all but
    the person's ``install_placement``, ``software`` and ``node_facts`` by default);
    ``source`` names where they come from (``sysfs`` for ``cpu``,
    ``collector`` for ``net``, ``rg_build`` otherwise). Returns
    ``{"proposed": [sections], "proposals": <file>}``.
    """
    current = site_state.read_graph_file(site_state.graph_file()) or {}
    names = list(sections) if sections is not None else list(graph)
    proposed: List[str] = []
    for name in names:
        if name in PERSON_SECTIONS:
            continue
        value = graph.get(name)
        if value is None or value == {} or value == []:
            continue
        value = _plain(value)
        existing = current.get(name)
        if existing is not None and _strip(existing) == _strip(value):
            continue
        record(name, value, source or DEFAULT_SOURCES.get(name, "rg_build"),
               why=gap_reason(name, existing, value), detail=_detail(name, value))
        proposed.append(name)
    return {"proposed": proposed, "proposals": str(site_state.proposals_file())}


def _settled(section: str, existing: Any, entry: Dict[str, Any]) -> bool:
    """Whether the graph already answers this proposal with nothing new."""
    if existing is None:
        return False
    values = [item.get("value") for item in (entry.get("alternatives") or {}).values()
              if isinstance(item, dict)]
    if any(_strip(existing) == _strip(value) for value in values):
        return True
    if section == "net":
        from jarvis_cd.util.network import classify_net_section

        if classify_net_section(existing)["form"] != "v1":
            return False
        covered = _net_hosts(existing)
        return all(_net_hosts(value) <= covered for value in values)
    if section == "cpu":
        sizing = _cpu_sizing(existing)
        return sizing[0] is not None and all(_cpu_sizing(value) == sizing for value in values)
    return False


def report() -> Dict[str, Any]:
    """The ``jarvis rg proposals`` document.

    ``graph_status`` plus the stored sections the graph does not already
    answer: a section whose graph value equals one alternative, or that the
    graph has in its current form with nothing new, is left out.
    """
    status = site_state.graph_status()
    current = site_state.read_graph_file(Path(status["graph"])) or {}
    sections = {name: entry for name, entry in load()["sections"].items()
                if not _settled(name, current.get(name), entry)}
    return {"schema_version": SCHEMA, "graph_status": status, "sections": sections}


def _trim(value: Any, depth: int = 0) -> Any:
    """``value`` kept short enough for a provenance record."""
    if depth > 4:
        return "..."
    if isinstance(value, dict):
        return {str(key): _trim(item, depth + 1) for key, item in list(value.items())[:32]}
    if isinstance(value, list):
        return [_trim(item, depth + 1) for item in value[:64]]
    if isinstance(value, str) and len(value) > 500:
        return value[:500] + "..."
    return value


# --- splicing one section into a graph file ---------------------------------

_TOP_KEY = re.compile(r"^[^\s#-][^:]*:")


def _single_mapping(text: str) -> Dict[str, Any]:
    """The one YAML mapping in ``text`` (empty text is an empty mapping)."""
    import yaml

    try:
        documents = [item for item in yaml.safe_load_all(text)]
    except yaml.YAMLError as error:
        raise GraphSpliceError(f"the graph can't be parsed: {error}") from error
    if len(documents) > 1:
        raise GraphSpliceError("the graph file holds more than one YAML document")
    data = documents[0] if documents else None
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise GraphSpliceError(f"the graph is a {type(data).__name__}, not a mapping")
    return data


def _is_document_marker(line: str) -> bool:
    bare = line.rstrip("\r\n")
    return bare in ("---", "...") or bare.startswith("--- ") or bare.startswith("... ")


def splice_section(text: str, section: str, value: Any) -> str:
    """``text`` with the top-level block for ``section`` replaced by ``value``.

    The block starts at the column-0 line ``<section>:`` and runs to the next
    column-0 line that starts a top-level key, or a ``---``/``...`` document
    marker; column-0 ``- `` lines belong to it (the legacy list form puts its
    items there). Blank lines and column-0 comments just before the next key
    stay where they are. An absent section is appended. Every other byte is
    kept. Raises :class:`GraphSpliceError` when the block can't be found
    exactly once.
    """
    import yaml

    old = _single_mapping(text)
    block = yaml.safe_dump({section: value}, sort_keys=False, default_flow_style=False)
    lines = text.splitlines(keepends=True)
    start_pattern = re.compile(rf"^{re.escape(section)}\s*:")
    starts = [index for index, line in enumerate(lines) if start_pattern.match(line)]
    if len(starts) > 1:
        raise GraphSpliceError(f"the graph has {len(starts)} top-level lines for {section!r}")
    if not starts:
        if section in old:
            raise GraphSpliceError(
                f"the graph has a {section!r} section that is not a plain column-0 "
                f"'{section}:' line, so it can't be replaced on its own")
        prefix = text if not text or text.endswith("\n") else text + "\n"
        return prefix + block
    start = starts[0]
    end = len(lines)
    for index in range(start + 1, len(lines)):
        line = lines[index]
        if _is_document_marker(line) or _TOP_KEY.match(line):
            end = index
            break
    while end > start + 1 and (not lines[end - 1].strip() or lines[end - 1].startswith("#")):
        end -= 1
    tail = "".join(lines[end:])
    if tail and not block.endswith("\n"):
        block += "\n"
    return "".join(lines[:start]) + block + tail


def splice_graph_text(text: str, section: str, value: Any,
                      provenance: Optional[Dict[str, Any]] = None, *,
                      json_file: bool = False) -> str:
    """The graph text with ``section`` set to ``value`` (and its provenance).

    A mapping section carries its provenance in a ``confirmed`` key; any
    other value (a list) gets a separate top-level ``<section>_confirmed``
    entry. YAML is spliced (:func:`splice_section`) and the result must
    parse to the old mapping with only those keys changed, else
    :class:`GraphSpliceError`. A JSON graph is rewritten with two-space
    indentation.
    """
    value = _plain(value)
    extra: Dict[str, Any] = {}
    if provenance is not None:
        if isinstance(value, dict):
            value = dict(value)
            value[PROVENANCE_KEY] = provenance
        else:
            extra[f"{section}_{PROVENANCE_KEY}"] = provenance
    if json_file:
        try:
            data = json.loads(text) if text.strip() else {}
        except ValueError as error:
            raise GraphSpliceError(f"the graph can't be parsed: {error}") from error
        if not isinstance(data, dict):
            raise GraphSpliceError(f"the graph is a {type(data).__name__}, not a mapping")
        data[section] = value
        data.update(extra)
        return json.dumps(data, indent=2) + "\n"
    import yaml

    old = _single_mapping(text)
    new = splice_section(text, section, value)
    for key, item in extra.items():
        new = splice_section(new, key, item)
    expected = dict(old)
    expected[section] = value
    expected.update(extra)
    try:
        parsed = yaml.safe_load(new)
    except yaml.YAMLError as error:
        raise GraphSpliceError(f"the spliced graph does not parse: {error}") from error
    if parsed != expected:
        raise GraphSpliceError(
            f"splicing {section!r} would change other parts of the graph; nothing was written")
    return new


# --- writing a graph file -------------------------------------------------------

def _read_text(path: Path) -> str:
    try:
        return path.read_bytes().decode("utf-8")
    except FileNotFoundError:
        return ""


def _mode_text(path: Path) -> str:
    return f"{path.stat().st_mode & 0o7777:04o}"


def _replace_file(real: Path, text: str, *, mode: Optional[int],
                  owner: Optional[os.stat_result]) -> None:
    descriptor, temporary = tempfile.mkstemp(dir=real.parent, prefix=f".{real.name}.",
                                             suffix=".tmp")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        if mode is not None:
            os.chmod(temporary, mode)
        if owner is not None and hasattr(os, "chown"):
            try:
                os.chown(temporary, owner.st_uid, owner.st_gid)
            except OSError:
                try:
                    os.chown(temporary, -1, owner.st_gid)
                except OSError:
                    pass
        os.replace(temporary, real)
    finally:
        Path(temporary).unlink(missing_ok=True)


def write_graph_text(path: Path, text: str, *, mode: Optional[int] = None) -> Optional[str]:
    """Write a whole graph file, keeping its mode and owner.

    Returns ``"replaced"`` (a temp file beside it, then a rename),
    ``"in_place"`` (the directory is not writable but the file is), or None
    when neither can be written. A new file gets ``mode`` (0600 by default).
    """
    real = Path(os.path.realpath(path))
    stat = real.stat() if real.exists() else None
    if stat is None:
        real.parent.mkdir(parents=True, exist_ok=True)
    keep = mode if mode is not None else (stat.st_mode & 0o7777 if stat else 0o600)
    if os.access(real.parent, os.W_OK | os.X_OK):
        _replace_file(real, text, mode=keep, owner=stat)
        return "replaced"
    if stat is not None and os.access(real, os.W_OK):
        with open(real, "r+", encoding="utf-8", newline="") as stream:
            stream.seek(0)
            stream.truncate()
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        return "in_place"
    return None


def _write_site_copy(site: Path, section: str, value: Any,
                     provenance: Optional[Dict[str, Any]], *, from_copy: bool) -> Path:
    """Splice into the person's site copy (made from the cluster's bytes)."""
    import hashlib

    copy = site_state.site_copy_file(site)
    record_file = site_state.site_copy_record_file()
    record_data = site_state.read_site_copy_record() if from_copy else None
    if record_data is not None and str(record_data.get("copy_of") or "") == str(site):
        source_bytes = None
        text = _read_text(copy)
    else:
        record_data = None
        source_bytes = site.read_bytes()
        text = source_bytes.decode("utf-8")
    new = splice_graph_text(text, section, value, provenance,
                            json_file=site.suffix.lower() == ".json")
    site_mode = site.stat().st_mode & 0o7777
    copy.parent.mkdir(parents=True, exist_ok=True)
    _replace_file(copy, new, mode=site_mode if source_bytes is not None
                  else copy.stat().st_mode & 0o7777, owner=None)
    if record_data is None:
        record_data = {
            "schema_version": site_state.SITE_COPY_SCHEMA,
            "copy_of": str(site),
            "copied_at": _now(),
            "source_sha256": hashlib.sha256(source_bytes or b"").hexdigest(),
            "confirmed": [],
        }
    confirmed = [name for name in record_data.get("confirmed") or [] if name != section]
    record_data["confirmed"] = confirmed + [section]
    site_state.write_private(record_file, json.dumps(record_data, indent=2) + "\n")
    return copy


def _pick(section: str, alternatives: Dict[str, Any], source: Optional[str]) -> str:
    candidates = [{"source": name, "proposed_at": item.get("proposed_at"),
                   "value": item.get("value")} for name, item in alternatives.items()]
    if source is not None:
        if source not in alternatives:
            raise _refuse("graph_proposal_source_unknown",
                          f"no {source!r} proposal for the {section} section",
                          section=section, candidates=candidates,
                          remedy=f"choose one of: {', '.join(alternatives)}")
        return source
    if len(alternatives) == 1:
        return next(iter(alternatives))
    if values_agree(section, [item.get("value") for item in alternatives.values()]):
        for name in PICK_ORDER:
            if name in alternatives:
                return name
        return next(iter(alternatives))
    raise _refuse("graph_proposal_conflict",
                  f"the {section} proposals disagree ({', '.join(alternatives)}); "
                  f"say which one to confirm with --source",
                  section=section, candidates=candidates,
                  remedy=f"jarvis rg confirm {section} --source <{'|'.join(alternatives)}>")


def _forget_cached_graph() -> None:
    try:
        from jarvis_cd.core.config import Jarvis

        instance = Jarvis._instance
        if instance is not None and hasattr(instance, "_resource_graph"):
            instance._resource_graph = None
    except Exception:
        pass


def write_section(section: str, value: Any,
                  provenance: Optional[Dict[str, Any]]) -> Tuple[str, Path]:
    """Write one person-confirmed section into the graph JARVIS reads.

    The one write path for person-confirmed sections. Returns ``(written,
    path)``: ``written`` is ``replaced``, ``in_place`` or ``site_copy``.
    When the person can't write the cluster's file, the section goes into
    the person's site copy, which then is the graph. Every other byte of
    the graph and its mode are kept. Call it holding :func:`locked`.
    Raises :class:`JarvisIssueError` with typed issues on refusal.
    """
    site = site_state.site_graph_file()
    target = site_state.graph_file()
    try:
        if site is not None and target != site:
            return "site_copy", _write_site_copy(site, section, value, provenance,
                                                 from_copy=True)
        real = Path(os.path.realpath(target))
        new = splice_graph_text(_read_text(real), section, value, provenance,
                                json_file=real.suffix.lower() == ".json")
        how = write_graph_text(real, new)
        if how is not None:
            return how, real
        if site is not None:
            return "site_copy", _write_site_copy(site, section, value, provenance,
                                                 from_copy=False)
        raise PermissionError(f"{real} is not writable")
    except GraphSpliceError as error:
        raise _refuse("graph_confirm_refused", str(error), section=section,
                      graph=str(target)) from error
    except OSError as error:
        raise _refuse("graph_confirm_unwritable", f"can't write {target}: {error}",
                      section=section, graph=str(target)) from error


def confirm(section: str, source: Optional[str] = None) -> Dict[str, Any]:
    """Write one proposed section into the graph; return ``jarvis.graph-confirm.v1``.

    Several alternatives that disagree need ``source``. The value written is
    the alternative's value plus its provenance (``confirmed``: source,
    proposed_at, confirmed_at, detail). Every other byte of the graph and
    its mode are kept. When the person can't write the cluster's file, the
    section goes into the person's site copy, which then is the graph.
    Raises :class:`JarvisIssueError` with typed issues on refusal.
    """
    with locked():
        document = load()
        entry = document["sections"].get(section)
        alternatives = (entry or {}).get("alternatives") or {}
        if not alternatives:
            raise _refuse("graph_proposal_missing",
                          f"there is no proposal for the {section} section",
                          section=section, proposals=str(site_state.proposals_file()),
                          remedy="jarvis rg proposals")
        chosen = _pick(section, alternatives, source)
        picked = alternatives[chosen]
        provenance = {"source": chosen, "proposed_at": picked.get("proposed_at"),
                      "confirmed_at": _now(), "detail": _trim(picked.get("detail") or {})}
        written, written_path = write_section(section, picked.get("value"), provenance)
        document["sections"].pop(section, None)
        proposals = _save(document)
    _forget_cached_graph()
    return {
        "schema_version": CONFIRM_SCHEMA,
        "section": section,
        "source": chosen,
        "graph": str(written_path),
        "written": written,
        "mode": _mode_text(written_path),
        "proposals": str(proposals),
    }
