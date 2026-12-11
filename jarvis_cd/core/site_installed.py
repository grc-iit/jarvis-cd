"""What a site already has installed, for ``jarvis sched info`` (``installed``).

Each Spack JARVIS finds lists its installed specs (``spack find``), and the
module system lists its modules (its own record, the one site copies read).
They are written whole to a JSON Lines file in the site home, which the
section names with its format, digest and counts.
A caller finds an existing install there; a package then names it in
``install_query``, and the site-copy question offers the matching installs
(or, in a Spack JARVIS keeps in its own site home, Spack's reuse answers).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Mapping, Sequence

from jarvis_cd.core.issues import make_jarvis_issue

SCHEMA = "jarvis.site-installed.v1"
FILE_NAME = "installed.jsonl"
FORMAT = ("JSON Lines: one JSON object per line, every line whole. kind spack_spec is "
          "one installed spec of the Spack at spack_root (hash, name, version, namespace, "
          "prefix, variants, explicit); kind module is one module of the module system "
          "(system, module, package, version, module_file, load_first, spack_hash7). "
          "spack[] and modules give the counts and where each was read")
_FIELDS = ("hash", "name", "version", "namespace", "prefix", "variants")
_FORMAT = "\t".join("{%s}" % field for field in _FIELDS)


def _unreadable(issues: List[Dict[str, Any]], subject: str, identity: Mapping[str, Any],
                message: str, details: Mapping[str, Any]) -> None:
    issues.append(make_jarvis_issue(kind="site_installed_unreadable", subject=subject,
                                    message=message, identity=identity, details=details))


def spack_specs(item: Mapping[str, Any], builds_with: bool,
                issues: List[Dict[str, Any]]) -> Dict[str, Any]:
    """One Spack's installed specs, read as site copies read that Spack."""
    from jarvis_cd.core.site_copies import _run_spack
    from jarvis_cd.core.spack_facts_cache import (
        cache_get,
        cache_put,
        explicit_hashes_from_db,
        inspect_spack_state,
    )

    root = str(item["root"])
    executable = str(item.get("executable") or Path(root) / "bin" / "spack")
    entry: Dict[str, Any] = {
        "root": root, "version": item.get("version"), "source": item.get("source"),
        "builds_with": builds_with, "command": f"spack find --format '{_FORMAT}'",
        "specs": [],
    }
    fingerprint, trees = inspect_spack_state(root)
    hit, cached = cache_get("spack_specs", root, fingerprint)
    if hit and isinstance(cached, list):
        entry["specs"] = cached
        return entry
    rc, output = _run_spack(executable, ["find", "--format", _FORMAT], root)
    if rc != 0:
        entry["error"] = {"exit_code": rc, "output": output.strip()[-1024:]}
        _unreadable(issues, "spack", {"root": root},
                    f"`spack find` of {root} failed (exit {rc})", entry["error"])
        return entry
    roots = explicit_hashes_from_db(trees) if trees is not None else None
    if roots is None:
        rc_explicit, explicit = _run_spack(executable, ["find", "-x", "--format", "{hash}"], root)
        roots = set(explicit.split()) if rc_explicit == 0 else None
    for line in output.splitlines():
        parts = line.rstrip("\n").split("\t")
        if len(parts) != len(_FIELDS) or not re.fullmatch(r"[a-z0-9]{32}", parts[0]):
            continue
        spec: Dict[str, Any] = dict(zip(_FIELDS, (part.strip() for part in parts)))
        spec["explicit"] = None if roots is None else spec["hash"] in roots
        entry["specs"].append(spec)
    if roots is not None:
        cache_put("spack_specs", root, fingerprint, entry["specs"])
    return entry


def site_modules(issues: List[Dict[str, Any]]) -> Dict[str, Any]:
    """The module system's record of every module, one entry per module file."""
    from jarvis_cd.core.site_copies import (
        _MODULE_RECORD_SCRIPT, _RECORD_COMMANDS, _login, _sections, module_record,
        record_entries)

    rc, output = _login(_MODULE_RECORD_SCRIPT, [])
    sections = _sections(output)
    if "NOMODULE" in sections:
        return {"system": None, "modules": [],
                "note": "no `module` command in a login shell"}
    if not any(key.startswith("MODULEPATH=") for key in sections):
        error = {"exit_code": rc, "output": output.strip()[-1024:]}
        _unreadable(issues, "modules", {}, f"the login shell failed (exit {rc})", error)
        return {"system": None, "modules": [], "error": error}
    system, module_path, source, records = module_record(sections)
    found: Dict[str, Any] = {"system": system, "modulepath": module_path,
                             "record": _RECORD_COMMANDS.get(source), "modules": []}
    if records is None:
        why = (f"`{_RECORD_COMMANDS[source]}` gave no record JARVIS reads" if source
               else f"{system} keeps no record JARVIS reads")
        _unreadable(issues, "modules", {"system": system}, why, {"modulepath": module_path})
        found["error"] = {"output": why}
        return found
    for entry in record_entries(records, None, source):
        found["modules"].append({
            "module": entry["module"], "package": entry["identity"]["package"],
            "version": entry["version"], "module_file": entry["module_file"],
            "load_first": entry["prereqs"], "spack_hash7": entry["spack_hash7"]})
    return found


def _write(path: Path, lines: List[str]) -> Dict[str, Any]:
    data = "".join(line + "\n" for line in lines).encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(f".{path.name}.{os.getpid()}")
    partial.write_bytes(data)
    os.replace(partial, path)
    return {"sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data),
            "lines": len(lines)}


def site_installed(spacks: Sequence[Mapping[str, Any]], build: Sequence[Mapping[str, Any]],
                   issues: List[Dict[str, Any]]) -> Dict[str, Any]:
    """``installed``: counts per Spack and module system, and the file listing them all.

    Every installed spec of every Spack (``build`` first) and every module is
    one line of ``<site home>/installed.jsonl``; the section names that file
    and its format. ``build`` are the Spacks JARVIS builds with, each with
    where that came from.
    """
    from jarvis_cd.util.site_state import site_home

    seen: set = set()
    listed: List[Dict[str, Any]] = []
    lines: List[str] = []
    builds = {str(item["root"]) for item in build}
    for item in [*build, *spacks]:
        if str(item["root"]) in seen:
            continue
        seen.add(str(item["root"]))
        entry = spack_specs(item, str(item["root"]) in builds, issues)
        specs = entry.pop("specs")
        entry["spec_count"] = len(specs)
        lines.extend(sorted(json.dumps({"kind": "spack_spec", "spack_root": entry["root"],
                                        **spec}, sort_keys=True) for spec in specs))
        listed.append(entry)
    modules = site_modules(issues)
    found = modules.pop("modules")
    modules["module_count"] = len(found)
    lines.extend(sorted(json.dumps({"kind": "module", "system": modules["system"], **module},
                                   sort_keys=True) for module in found))
    path = site_home() / FILE_NAME
    section: Dict[str, Any] = {"schema_version": SCHEMA, "file": str(path), "format": FORMAT}
    try:
        section.update(_write(path, lines))
    except OSError as error:
        section["file"] = None
        section["error"] = {"path": str(path), "output": str(error)}
        issues.append(make_jarvis_issue(
            kind="site_installed_unwritable", subject="installed", identity={"path": str(path)},
            message=f"JARVIS could not write {path}: {error}", details=section["error"]))
    section.update({"spack": listed, "modules": modules})
    return section
