"""Typed, machine-readable JARVIS issues (``jarvis.issue.v1``).

Every refusal or gap JARVIS reports to a caller (a relay, a UI, a person) is
one issue document with a stable ``issue_id``. The id digests the kind, the
subject and the identity fields, so the same situation keeps its id and a
changed situation gets a new one. Install questions use the richer
``jarvis.install-issue.v1`` from :mod:`jarvis_cd.core.spack_install`.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any, Dict, Mapping, Optional, Sequence

ISSUE_SCHEMA = "jarvis.issue.v1"

#: CLI exit code for a typed refusal (3 = install decision, 4 = build refused)
EXIT_REFUSED = 5


def make_jarvis_issue(
    *,
    kind: str,
    subject: str,
    message: str,
    identity: Optional[Mapping[str, Any]] = None,
    field: Optional[str] = None,
    details: Optional[Mapping[str, Any]] = None,
    candidates: Sequence[Mapping[str, Any]] = (),
    remedy: Optional[str] = None,
) -> Dict[str, Any]:
    """Build one ``jarvis.issue.v1`` document.

    ``field`` names the configuration a person can change to resolve it (for
    example ``resource_graph.net.override`` or ``pkgs[1].nprocs``).
    """
    digest = hashlib.sha256(
        json.dumps(
            {"kind": kind, "subject": subject, "identity": dict(identity or {})},
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode("utf-8")
    ).hexdigest()
    issue: Dict[str, Any] = {
        "schema": ISSUE_SCHEMA,
        "issue_id": f"sha256:{digest}",
        "kind": kind,
        "subject": subject,
        "message": message,
        "created_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }
    if field is not None:
        issue["field"] = field
    if details:
        issue["details"] = dict(details)
    if candidates:
        issue["candidates"] = [dict(item) for item in candidates]
    if remedy:
        issue["remedy"] = remedy
    return issue


class JarvisIssueError(RuntimeError):
    """A refusal that carries typed issues; the CLI exits ``exit_code``."""

    def __init__(
        self,
        issues: Sequence[Mapping[str, Any]],
        *,
        exit_code: int = EXIT_REFUSED,
        document: Optional[Mapping[str, Any]] = None,
    ):
        self.issues = [dict(issue) for issue in issues]
        self.exit_code = exit_code
        self.document = dict(document or {})
        super().__init__("; ".join(str(issue.get("message")) for issue in self.issues))

    def to_dict(self) -> Dict[str, Any]:
        document = {
            "schema_version": "jarvis.refusal.v1",
            "refused": True,
            "exit_code": self.exit_code,
            "issues": self.issues,
        }
        document.update(self.document)
        return document


class RequiredConfigMissing(JarvisIssueError, ValueError):
    """A package parameter the menu declares required has no value: exit 5, typed.

    It is a ``ValueError`` too, as the load always raised, so callers that
    catch that still do; the CLI prints it as a ``jarvis.refusal.v1`` with one
    ``configuration_required_missing`` issue whose ``details.missing`` lists the
    parameters, ``details.parameters`` each one's ``name`` and menu ``msg``
    (and ``field`` names it when there is one).
    """

    def __init__(
        self,
        package_spec: str,
        missing: Sequence[str],
        descriptions: Optional[Mapping[str, str]] = None,
    ):
        descriptions = dict(descriptions or {})
        named = [
            f"{name} ({descriptions[name]})" if descriptions.get(name) else name
            for name in missing
        ]
        message = (
            f"Missing required configuration parameters for {package_spec}: "
            f"{', '.join(named)}"
        )
        issue = make_jarvis_issue(
            kind="configuration_required_missing",
            subject=package_spec,
            message=message,
            identity={"pkg_type": package_spec, "missing": sorted(missing)},
            field=missing[0] if len(missing) == 1 else None,
            details={
                "pkg_type": package_spec,
                "missing": list(missing),
                "parameters": [
                    {"name": name, "msg": descriptions.get(name, "")}
                    for name in missing
                ],
            },
            remedy=(
                f"Give {', '.join(missing)} in the package's configuration; "
                "the package's menu declares no default for "
                f"{'it' if len(missing) == 1 else 'them'}."
            ),
        )
        super().__init__([issue])


class InstallQueryInvalid(JarvisIssueError, ValueError):
    """A package's ``install_query`` cannot be parsed for its ``install_method``.

    Exits 5 (``EXIT_REFUSED``) with one typed ``install_query_invalid`` issue
    naming the query text, the unreadable part, and what ``install_query``
    accepts for that ``install_method``. Also subclasses ``ValueError`` so
    low-level callers that catch ``ValueError`` keep working.
    """

    def __init__(
        self,
        *,
        query: str,
        unreadable: str,
        install_method: str,
        expected: str,
        reason: str = "",
        subject: str = "install_query",
        field: str = "install_query",
        remedy: Optional[str] = None,
    ):
        self.query = query
        self.unreadable = unreadable
        self.install_method = install_method
        self.expected = expected
        self.reason = reason
        method_label = install_method or "spack"
        part = f" (could not read {unreadable!r})" if unreadable else ""
        why = f" {reason}" if reason else ""
        prefix = f"{subject}: " if subject and subject != "install_query" else ""
        message = (
            f"{prefix}invalid {field} {query!r} for install_method={method_label!r}"
            f"{part}.{why} Expected: {expected}"
        )
        issue = make_jarvis_issue(
            kind="install_query_invalid",
            subject=subject,
            message=message,
            identity={
                "subject": subject,
                "field": field,
                "install_method": method_label,
                "query": query,
            },
            field=field,
            details={
                "install_method": method_label,
                "query": query,
                "unreadable": unreadable,
                "reason": reason,
                "expected": expected,
            },
            remedy=remedy or (
                f"Set {field} to a valid value for install_method={method_label!r}: "
                f"{expected}"
            ),
        )
        super().__init__([issue])

