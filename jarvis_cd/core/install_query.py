"""Validation of package ``install_query`` values for every ``install_method``.

Any ``install_query`` JARVIS cannot read cleanly for its ``install_method`` is
rejected early (at configure, YAML load, ``ppl check``, or before install/site
search) with :class:`~jarvis_cd.core.issues.InstallQueryInvalid`, naming the
raw query, the unreadable part, and what ``install_query`` accepts for that
method.
"""

from __future__ import annotations

import os
import re
import shlex
from typing import Any, List, Mapping, Optional, Sequence

from jarvis_cd.core.issues import InstallQueryInvalid
from jarvis_cd.core.site_copies import (
    METHOD as SITE_METHOD,
    SPACK_BUILD as SPACK_METHOD,
    validate_spack_query,
)

PIP_QUERY_EXPECTED = (
    "one or more PEP 508 pip requirements (e.g. 'numpy>=1.26', "
    "'scipy[extra]==1.13'), local paths, URLs, or pip flags"
)
CONDA_QUERY_EXPECTED = (
    "one or more conda match specs (e.g. 'numpy>=1.26', "
    "'conda-forge::scipy=1.13')"
)
CONTAINER_QUERY_EXPECTED = (
    "one container image reference (e.g. 'ubuntu:22.04', "
    "'ghcr.io/org/image:tag', or 'docker://ubuntu:22.04')"
)

_WINDOWS_DRIVE = re.compile(r"^[A-Za-z]:[\\/]")
_CONDA_SPEC = re.compile(
    r"^(?:[A-Za-z0-9_./-]+::)?"
    r"[A-Za-z0-9_][A-Za-z0-9_.-]*"
    r"(?:(?:\s*(?:==|!=|>=|<=|>|<|=)\s*[^\s:]+|\s*\[[^\]]+\]))?$"
)
_CONTAINER_SCHEME = re.compile(
    r"^(?:docker|oci|oras|library|shub)://", re.IGNORECASE
)
_CONTAINER_REF = re.compile(
    r"^(?:(?:(?:[A-Za-z0-9-]+\.)+[A-Za-z0-9-]+(?::\d+)?|localhost(?::\d+)?)/)?"
    r"[a-z0-9]+(?:[._-][a-z0-9]+)*(?:/[a-z0-9]+(?:[._-][a-z0-9]+)*)*"
    r"(?::[A-Za-z0-9_][A-Za-z0-9_.-]{0,127})?"
    r"(?:@[A-Za-z0-9+._-]+:[0-9a-fA-F]+)?$"
)
_PEP508_FALLBACK = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?"
    r"(?:\[[A-Za-z0-9_.,\s-]+\])?"
    r"(?:\s*(?:===|==|!=|~=|>=|<=|>|<)\s*[^\s,;:]+"
    r"(?:\s*,\s*(?:===|==|!=|~=|>=|<=|>|<)\s*[^\s,;:]+)*)?"
    r"(?:\s*;\s*.+)?$"
)

_PIP_NO_ARG_FLAGS = frozenset({"--pre", "--upgrade", "-U", "--no-deps", "--user"})


def _load_pip_requirement_cls():
    for module_name in (
        "packaging.requirements",
        "pip._vendor.packaging.requirements",
    ):
        try:
            mod = __import__(module_name, fromlist=["Requirement", "InvalidRequirement"])
            return mod.Requirement, mod.InvalidRequirement
        except Exception:
            continue
    return None, None


_PIP_REQ_CLS, _PIP_INVALID_CLS = _load_pip_requirement_cls()


def _tokenize_query(
    query: Any,
    *,
    install_method: str,
    expected: str,
    subject: str,
    field: str,
) -> tuple[str, List[str]]:
    if isinstance(query, (list, tuple)):
        tokens = [str(item).strip() for item in query if str(item).strip()]
        return " ".join(tokens), tokens
    if not isinstance(query, str):
        raw = repr(query)
        raise InstallQueryInvalid(
            query=raw,
            unreadable=raw,
            install_method=install_method,
            expected=expected,
            reason=f"Expected a string, got {type(query).__name__}.",
            subject=subject,
            field=field,
        )
    raw = query
    if not raw.strip():
        return raw, []
    try:
        tokens = shlex.split(raw)
    except ValueError as exc:
        raise InstallQueryInvalid(
            query=raw,
            unreadable=raw.strip(),
            install_method=install_method,
            expected=expected,
            reason=f"Shell quoting error: {exc}.",
            subject=subject,
            field=field,
        ) from exc
    return raw, tokens


def _requirement_tokens(tokens: Sequence[str]) -> List[str]:
    """Requirement tokens of a pip/conda query (options and their values left out)."""
    found: List[str] = []
    skip = False
    for token in tokens:
        if skip:
            skip = False
            continue
        if token.startswith("-"):
            skip = "=" not in token and token not in _PIP_NO_ARG_FLAGS
            continue
        found.append(token)
    return found


def _is_local_path_or_url(token: str, *, archives: Sequence[str] = ()) -> bool:
    if "://" in token:
        return True
    if token.startswith(("git+", "hg+", "svn+", "bzr+", "file:")):
        return True
    if token.startswith((".", "/", "~", "\\")) or _WINDOWS_DRIVE.match(token):
        return True
    lower = token.lower()
    if any(lower.endswith(suffix) for suffix in archives):
        return True
    return os.path.exists(token)


def _validate_pip_query(
    query: Any, *, subject: str, field: str
) -> None:
    raw, tokens = _tokenize_query(
        query,
        install_method="pip",
        expected=PIP_QUERY_EXPECTED,
        subject=subject,
        field=field,
    )
    if not tokens:
        return
    for token in _requirement_tokens(tokens):
        if _is_local_path_or_url(
            token, archives=(".whl", ".tar.gz", ".tgz", ".zip")
        ):
            continue
        if _PIP_REQ_CLS is not None and _PIP_INVALID_CLS is not None:
            try:
                _PIP_REQ_CLS(token)
            except _PIP_INVALID_CLS as exc:
                raise InstallQueryInvalid(
                    query=raw,
                    unreadable=token,
                    install_method="pip",
                    expected=PIP_QUERY_EXPECTED,
                    reason=f"Not a valid pip requirement ({exc}).",
                    subject=subject,
                    field=field,
                ) from exc
        elif not _PEP508_FALLBACK.match(token):
            raise InstallQueryInvalid(
                query=raw,
                unreadable=token,
                install_method="pip",
                expected=PIP_QUERY_EXPECTED,
                subject=subject,
                field=field,
            )


def _validate_conda_query(
    query: Any, *, subject: str, field: str
) -> None:
    raw, tokens = _tokenize_query(
        query,
        install_method="conda",
        expected=CONDA_QUERY_EXPECTED,
        subject=subject,
        field=field,
    )
    if not tokens:
        return
    for token in _requirement_tokens(tokens):
        if "://" in token or token.lower().endswith((".tar.bz2", ".conda")):
            continue
        if not _CONDA_SPEC.match(token):
            raise InstallQueryInvalid(
                query=raw,
                unreadable=token,
                install_method="conda",
                expected=CONDA_QUERY_EXPECTED,
                subject=subject,
                field=field,
            )


def _validate_container_query(
    query: Any, *, subject: str, field: str
) -> None:
    raw, tokens = _tokenize_query(
        query,
        install_method="container",
        expected=CONTAINER_QUERY_EXPECTED,
        subject=subject,
        field=field,
    )
    if not tokens:
        return
    if len(tokens) > 1:
        raise InstallQueryInvalid(
            query=raw,
            unreadable=" ".join(tokens[1:]),
            install_method="container",
            expected=CONTAINER_QUERY_EXPECTED,
            reason="Only one container image reference is allowed.",
            subject=subject,
            field=field,
        )
    token = tokens[0]
    if token.startswith((".", "/", "~", "\\")) or _WINDOWS_DRIVE.match(token):
        return
    if token.lower().endswith((".sif", ".sqsh", ".tar", ".tar.gz", ".tgz")):
        return
    ref = _CONTAINER_SCHEME.sub("", token)
    if not ref or not _CONTAINER_REF.match(ref):
        raise InstallQueryInvalid(
            query=raw,
            unreadable=token,
            install_method="container",
            expected=CONTAINER_QUERY_EXPECTED,
            subject=subject,
            field=field,
        )


def validate_install_query(
    query: Any,
    install_method: Optional[str],
    *,
    subject: str = "install_query",
    field: str = "install_query",
) -> None:
    """Validate ``query`` against the syntax accepted by ``install_method``.

    Empty / unset queries are allowed (they mean no query). Unknown or empty
    methods are left alone unless ``install_method`` names one of the known
    installers (``spack``, ``site``, ``pip``, ``conda``, ``container``).
    """
    if query is None:
        return
    if isinstance(query, str) and not query.strip():
        return
    method = str(install_method or "").strip().lower()
    if not method:
        return
    if method in (SPACK_METHOD, SITE_METHOD):
        if isinstance(query, (list, tuple)):
            text = " ".join(str(item).strip() for item in query if str(item).strip())
        elif isinstance(query, str):
            text = query
        else:
            from jarvis_cd.core.site_copies import _spack_expected

            raw = repr(query)
            raise InstallQueryInvalid(
                query=raw,
                unreadable=raw,
                install_method=method,
                expected=_spack_expected(method),
                reason=f"Expected a string, got {type(query).__name__}.",
                subject=subject,
                field=field,
            )
        validate_spack_query(
            text, install_method=method, subject=subject, field=field
        )
    elif method == "pip":
        _validate_pip_query(query, subject=subject, field=field)
    elif method == "conda":
        _validate_conda_query(query, subject=subject, field=field)
    elif method == "container":
        _validate_container_query(query, subject=subject, field=field)


def collect_package_install_query_errors(
    pkg_config: Optional[Mapping[str, Any]],
    *,
    subject: str,
    base_deploy_mode: Optional[str] = None,
) -> List[InstallQueryInvalid]:
    """Return every :class:`InstallQueryInvalid` found in a package's config."""
    cfg = dict(pkg_config or {})
    errors: List[InstallQueryInvalid] = []

    raw_query = cfg.get("install_query")
    query_field = "install_query"
    if not raw_query and cfg.get("install"):
        raw_query = cfg.get("install")
        query_field = "install"

    method = str(cfg.get("install_method") or "").strip().lower()
    methods = cfg.get("install_methods")
    if not method and not methods and base_deploy_mode in ("container", "spack"):
        method = str(base_deploy_mode).strip().lower()

    if method and raw_query:
        try:
            validate_install_query(
                raw_query, method, subject=subject, field=query_field
            )
        except InstallQueryInvalid as exc:
            errors.append(exc)

    if isinstance(methods, (list, tuple)):
        for idx, item in enumerate(methods):
            if isinstance(item, Mapping):
                item_method = str(item.get("method") or "").strip().lower()
                if not item_method:
                    continue
                if "query" in item and item.get("query") not in (None, ""):
                    target_query = item.get("query")
                    target_field = f"install_methods[{idx}].query"
                else:
                    target_query = raw_query
                    target_field = query_field
                if target_query:
                    try:
                        validate_install_query(
                            target_query,
                            item_method,
                            subject=subject,
                            field=target_field,
                        )
                    except InstallQueryInvalid as exc:
                        errors.append(exc)
            elif isinstance(item, str) and item.strip() and raw_query:
                try:
                    validate_install_query(
                        raw_query,
                        item.strip(),
                        subject=subject,
                        field=query_field,
                    )
                except InstallQueryInvalid as exc:
                    errors.append(exc)

    return errors


def validate_package_install_queries(
    pkg_config: Optional[Mapping[str, Any]],
    *,
    subject: str,
    base_deploy_mode: Optional[str] = None,
) -> None:
    """Validate all ``install_query`` fields in a package's config, raising on the first error."""
    errors = collect_package_install_query_errors(
        pkg_config, subject=subject, base_deploy_mode=base_deploy_mode
    )
    if errors:
        raise errors[0]
