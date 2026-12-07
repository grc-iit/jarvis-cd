"""Per-node site facts the person confirmed, kept in the resource graph.

The graph's ``node_facts`` section (``jarvis.resource-graph.node-facts.v1``)
records what was measured about one node: its clock, that it is slow or
unhealthy, anything else. Keys are open (dotted names, e.g. ``cpu.clock_ghz``
or ``health``); a ``null`` value is an explicit unknown. A node or key that
is not listed is unknown.

Each fact carries its provenance::

    node_facts:
      schema_version: jarvis.resource-graph.node-facts.v1
      nodes:
        <host>:
          <key>:
            value: <any JSON value>
            measured: {by, method, at, evidence}
            recorded: {by, at, reason}
            previous: {value, measured, recorded}   # the fact it replaced

A fact is the person's record, never a collected one: it is never proposed
and a rebuild keeps it. It is written through the one path that writes
person-confirmed sections (:func:`graph_proposals.write_section`), so with a
cluster's site graph it lands in the person's site copy when the cluster's
file can't be written. JARVIS never acts on a fact by itself: reading it and
choosing a placement stays the caller's.
"""

from __future__ import annotations

import copy
import getpass
import json
import os
import re
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from jarvis_cd.core import graph_proposals
from jarvis_cd.core.issues import JarvisIssueError, make_jarvis_issue
from jarvis_cd.util import site_state

SECTION = "node_facts"
SECTION_SCHEMA = "jarvis.resource-graph.node-facts.v1"
REPORT_SCHEMA = "jarvis.node-facts.v1"
RECORD_SCHEMA = "jarvis.node-fact-record.v1"
UNKNOWN = ("A node or key not listed here is unknown; "
           "a null value is a fact recorded as unknown.")
EVIDENCE_LIMIT = 16384
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _user() -> str:
    try:
        return getpass.getuser()
    except Exception:
        return os.environ.get("USER") or os.environ.get("USERNAME") or "unknown"


def _refuse(kind: str, message: str, *, node: Optional[str] = None,
            key: Optional[str] = None, field: Optional[str] = None,
            remedy: Optional[str] = None, **details: Any) -> JarvisIssueError:
    identity = {name: value for name, value in (("node", node), ("key", key)) if value}
    return JarvisIssueError([make_jarvis_issue(
        kind=kind, subject="resource_graph", message=message,
        identity=identity or None, field=field,
        details={name: value for name, value in details.items() if value is not None},
        remedy=remedy,
    )])


def parse_value(text: Optional[str]) -> Any:
    """A fact value from the command line: JSON when it parses, else the text."""
    if text is None:
        raise _refuse("node_fact_invalid",
                      "a node fact needs a value (null records an explicit unknown)",
                      field="value")
    try:
        return json.loads(text)
    except ValueError:
        return text


def _check_name(field: str, value: Optional[str]) -> str:
    if not value or not _NAME.match(value):
        raise _refuse("node_fact_invalid",
                      f"{field} {value!r} is not a plain name (letters, digits, '.', '_', '-')",
                      field=field)
    return value


def _required(field: str, value: Optional[str]) -> str:
    if value is None or not str(value).strip():
        raise _refuse("node_fact_invalid", f"a node fact needs {field}", field=field)
    return str(value)


def _graph() -> Dict[str, Any]:
    return site_state.read_graph_file(site_state.graph_file()) or {}


def _nodes(graph: Dict[str, Any]) -> Dict[str, Any]:
    section = graph.get(SECTION)
    nodes = section.get("nodes") if isinstance(section, dict) else None
    return nodes if isinstance(nodes, dict) else {}


def report(node: Optional[str] = None) -> Dict[str, Any]:
    """``jarvis.node-facts.v1``: the facts in the graph JARVIS reads."""
    status = site_state.graph_status()
    nodes = _nodes(_graph())
    if node:
        nodes = {node: nodes[node]} if node in nodes else {}
    return {
        "schema_version": REPORT_SCHEMA,
        "graph": status["graph"],
        "origin": status["origin"],
        "nodes": nodes,
        "count": sum(len(facts) for facts in nodes.values() if isinstance(facts, dict)),
        "unknown": UNKNOWN,
    }


def _write(nodes: Dict[str, Any]) -> Dict[str, Any]:
    section = {"schema_version": SECTION_SCHEMA, "nodes": nodes}
    written, path = graph_proposals.write_section(SECTION, section, None)
    return {"graph": str(path), "written": written}


def record(node: str, key: str, value: Any, *, evidence: Optional[str],
           method: Optional[str], measured_by: Optional[str],
           measured_at: Optional[str] = None, recorded_by: Optional[str] = None,
           reason: Optional[str] = None) -> Dict[str, Any]:
    """Record one person-confirmed fact about ``node``; return the record.

    ``evidence`` is kept verbatim. A fact already recorded for the same key
    is replaced and kept as ``previous``. Raises :class:`JarvisIssueError`.
    """
    _check_name("node", node)
    _check_name("key", key)
    evidence = _required("evidence", evidence)
    if len(evidence.encode("utf-8")) > EVIDENCE_LIMIT:
        raise _refuse("node_fact_invalid",
                      f"the evidence is over {EVIDENCE_LIMIT} bytes; keep the lines that show it",
                      node=node, key=key, field="evidence")
    fact: Dict[str, Any] = {
        "value": value,
        "measured": {"by": _required("measured_by", measured_by),
                     "method": _required("method", method),
                     "at": measured_at or _now(), "evidence": evidence},
        "recorded": {"by": recorded_by or _user(), "at": _now(), "reason": reason},
    }
    with graph_proposals.locked():
        nodes = copy.deepcopy(_nodes(_graph()))
        facts = nodes.get(node)
        facts = dict(facts) if isinstance(facts, dict) else {}
        previous = facts.get(key)
        if isinstance(previous, dict):
            fact["previous"] = {name: previous.get(name)
                                for name in ("value", "measured", "recorded")}
        facts[key] = fact
        nodes[node] = facts
        where = _write(nodes)
    graph_proposals._forget_cached_graph()
    return {"schema_version": RECORD_SCHEMA, "action": "set", "node": node, "key": key,
            "fact": fact, **where}


def clear(node: str, key: str, *, recorded_by: Optional[str] = None,
          reason: Optional[str] = None) -> Dict[str, Any]:
    """Drop one recorded fact; return what was dropped. Raises :class:`JarvisIssueError`."""
    _check_name("node", node)
    _check_name("key", key)
    with graph_proposals.locked():
        nodes = copy.deepcopy(_nodes(_graph()))
        facts = nodes.get(node)
        if not isinstance(facts, dict) or key not in facts:
            raise _refuse("node_fact_missing", f"no {key!r} fact is recorded for {node}",
                          node=node, key=key, graph=str(site_state.graph_file()),
                          remedy="jarvis rg nodefacts show")
        facts = dict(facts)
        dropped = facts.pop(key)
        if facts:
            nodes[node] = facts
        else:
            nodes.pop(node)
        where = _write(nodes)
    graph_proposals._forget_cached_graph()
    return {"schema_version": RECORD_SCHEMA, "action": "clear", "node": node, "key": key,
            "dropped": dropped,
            "cleared": {"by": recorded_by or _user(), "at": _now(), "reason": reason},
            **where}
