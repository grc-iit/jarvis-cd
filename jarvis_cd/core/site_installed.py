"""What a site already has installed, for ``jarvis sched info`` (``installed``).

Each Spack JARVIS finds lists its installed specs (``spack find``), and the
module system lists its modules (its own record, the one site copies read).
A caller finds an existing install here; a package then names it in
``install_query``, and the site-copy question offers the matching installs
(or, in a Spack JARVIS keeps in its own site home, Spack's reuse answers).
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, List, Mapping, Sequence

from jarvis_cd.core.issues import make_jarvis_issue

SCHEMA = "jarvis.site-installed.v1"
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

    root = str(item["root"])
    executable = str(item.get("executable") or Path(root) / "bin" / "spack")
    entry: Dict[str, Any] = {
        "root": root, "version": item.get("version"), "source": item.get("source"),
        "builds_with": builds_with, "command": f"spack find --format '{_FORMAT}'",
        "specs": [],
    }
    rc, output = _run_spack(executable, ["find", "--format", _FORMAT], root)
    if rc != 0:
        entry["error"] = {"exit_code": rc, "output": output.strip()[-1024:]}
        _unreadable(issues, "spack", {"root": root},
                    f"`spack find` of {root} failed (exit {rc})", entry["error"])
        return entry
    rc, explicit = _run_spack(executable, ["find", "-x", "--format", "{hash}"], root)
    roots = set(explicit.split()) if rc == 0 else None
    for line in output.splitlines():
        parts = line.rstrip("\n").split("\t")
        if len(parts) != len(_FIELDS) or not re.fullmatch(r"[a-z0-9]{32}", parts[0]):
            continue
        spec: Dict[str, Any] = dict(zip(_FIELDS, (part.strip() for part in parts)))
        spec["explicit"] = None if roots is None else spec["hash"] in roots
        entry["specs"].append(spec)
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


def site_installed(spacks: Sequence[Mapping[str, Any]], build: Sequence[Mapping[str, Any]],
                   issues: List[Dict[str, Any]]) -> Dict[str, Any]:
    """``installed``: every Spack's installed specs (``build`` first) and the modules.

    ``build`` are the Spacks JARVIS builds with, each with where that came from.
    """
    seen: set = set()
    listed: List[Dict[str, Any]] = []
    builds = {str(item["root"]) for item in build}
    for item in [*build, *spacks]:
        if str(item["root"]) in seen:
            continue
        seen.add(str(item["root"]))
        listed.append(spack_specs(item, str(item["root"]) in builds, issues))
    return {"schema_version": SCHEMA, "spack": listed, "modules": site_modules(issues)}
