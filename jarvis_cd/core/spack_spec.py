"""Spack spec parsing for JARVIS ``install_query`` validation and matching.

Prefers Spack's own spec parser (``spack.spec_parser`` on Spack 1.x or
``spack.parser`` on Spack 0.22/0.23) whenever JARVIS can reach a Spack
checkout via ``JARVIS_SPACK_ROOT``, ``SPACK_ROOT``, or ``spack`` on ``PATH``.
Spack's parser is invoked in a lightweight Python subprocess with
``SPACK_DISABLE_LOCAL_CONFIG=1`` (never ``bin/spack python``) so it performs
no repository clones, database loads, or config writes, and results are
cached per ``(spack_root, query)``.

When no Spack checkout is reachable (or Spack's parser cannot be imported),
falls back to a hand-rolled lexer and recursive-descent parser that follows
Spack's documented EBNF spec grammar, including edge attributes
(``^[virtuals=...]``, ``%[virtuals=...]``, ``%%[...]``, ``^[deptypes=...]``,
``^[when=...]``), virtual assignments (``^v=pkg``, ``%v=pkg``), propagated
and concrete variants, git versions, quoted values, and DAG hashes.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from jarvis_cd.core.issues import InstallQueryInvalid

# ---------------------------------------------------------------------------
# Public AST node (re-exported by jarvis_cd.core.site_copies as Requirement)
# ---------------------------------------------------------------------------


@dataclass
class Requirement:
    """One node of a Spack query: namespace, name, versions, variants, compiler."""

    name: Optional[str] = None
    versions: List[str] = field(default_factory=list)
    variants: Dict[str, Any] = field(default_factory=dict)
    compiler: Optional[str] = None
    hash: Optional[str] = None
    unparsed: List[str] = field(default_factory=list)
    #: the recipe repo a fully qualified name gives (``builtin`` of ``builtin.zlib``)
    namespace: Optional[str] = None
    #: edge attributes when this node is a dependency (``^[virtuals=gl]``, etc.)
    edge_virtuals: Tuple[str, ...] = ()
    edge_deptypes: Tuple[str, ...] = ()
    edge_when: Optional[str] = None
    direct: bool = False
    propagated: bool = False

    def text(self) -> str:
        parts = [(f"{self.namespace}." if self.namespace else "") + (self.name or "")]
        if self.versions:
            parts.append("@" + ",".join(self.versions))
        for key, value in self.variants.items():
            parts.append(
                ("+" if value else "~") + key
                if isinstance(value, bool)
                else f" {key}={value}"
            )
        if self.hash:
            parts.append("/" + self.hash)
        return "".join(parts)


# ---------------------------------------------------------------------------
# Reserved non-variant key=value names (match Spack's SpecNodeParser)
# ---------------------------------------------------------------------------

_COMPILER_FLAG_KEYS = frozenset(
    {"cflags", "cxxflags", "fflags", "cppflags", "ldflags", "ldlibs"}
)
_ARCH_KEYS = frozenset({"arch", "platform", "os", "target"})
_NON_VARIANT_KEYS = _COMPILER_FLAG_KEYS | _ARCH_KEYS
_VALID_DEPTYPES = frozenset({"build", "link", "run", "test"})
_VALID_EDGE_ATTRS = frozenset({"virtuals", "deptypes", "when"})

_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*m")


# ---------------------------------------------------------------------------
# Spack-backed parser (preferred when JARVIS can reach a Spack checkout)
# ---------------------------------------------------------------------------

_SPACK_PARSE_CACHE: Dict[Tuple[str, str], Dict[str, Any]] = {}
_SPACK_CACHE_LIMIT = 512

# Lightweight helper executed with PYTHONPATH pointing directly at Spack's
# lib/spack (plus external/_vendoring) and SPACK_DISABLE_LOCAL_CONFIG=1.
# Imports spack.spec before spack.parser to avoid a circular import in Spack 0.23.
_SPACK_PARSE_SCRIPT = r"""
import json, re, sys

query = sys.argv[1]
ansi_re = re.compile(r"\x1b\[[0-9;]*m")

try:
    import spack.spec  # noqa: F401
    import spack.deptypes as dt
    import spack.error
    try:
        import spack.spec_parser as spack_parser
    except ImportError:
        import spack.parser as spack_parser
except Exception as exc:
    print(json.dumps({"status": "unavailable", "detail": str(exc)}))
    sys.exit(0)


def _variant_value(variant):
    val = getattr(variant, "value", None)
    if isinstance(val, bool):
        return val
    if isinstance(val, (tuple, list)):
        if len(val) == 1 and isinstance(val[0], bool):
            return val[0]
        return ",".join(str(item) for item in val)
    return str(val)


def _node_dict(spec):
    versions = []
    if getattr(spec, "versions", None):
        vstr = str(spec.versions)
        if vstr and vstr != ":":
            versions = [part for part in vstr.split(",") if part]
    variants = {}
    for key, var in (getattr(spec, "variants", None) or {}).items():
        variants[str(key)] = _variant_value(var)
    compiler = None
    if getattr(spec, "compiler", None):
        compiler = str(spec.compiler)
    dag_hash = getattr(spec, "_hash", None)
    has_extra_attrs = bool(getattr(spec, "compiler_flags", None)) or bool(
        getattr(spec, "architecture", None)
    )
    return {
        "name": spec.name or None,
        "namespace": getattr(spec, "namespace", None) or None,
        "versions": versions,
        "variants": variants,
        "compiler": compiler,
        "hash": dag_hash or None,
        "has_extra_attrs": has_extra_attrs,
    }


def _extract_invalid(exc):
    msg = ansi_re.sub("", str(exc))
    lines = [line for line in msg.splitlines() if line.strip()]
    reason = lines[0].strip() if lines else exc.__class__.__name__
    unreadable = query.strip()
    if len(lines) >= 3:
        caret_line = lines[-1]
        if "^" in caret_line and set(caret_line.strip()) == {"^"}:
            start = caret_line.find("^")
            end = caret_line.rfind("^") + 1
            if exc.__class__.__name__ == "SpecTokenizationError":
                snippet = query[start:].strip()
            else:
                snippet = query[start:end].strip()
            if snippet:
                unreadable = snippet
    return {
        "status": "invalid",
        "reason": reason,
        "unreadable": unreadable,
    }


_parse_errors = [spack.error.SpackError, ValueError]
for _err_name in ("SpecSyntaxError", "SpecParsingError", "SpecTokenizationError"):
    _err_cls = getattr(spack_parser, _err_name, None)
    if isinstance(_err_cls, type) and issubclass(_err_cls, BaseException):
        _parse_errors.append(_err_cls)

try:
    spec = spack_parser.parse_one_or_raise(query)
except tuple(_parse_errors) as exc:
    print(json.dumps(_extract_invalid(exc)))
    sys.exit(0)
except Exception as exc:
    print(json.dumps({"status": "unavailable", "detail": str(exc)}))
    sys.exit(0)

root = _node_dict(spec)
deps = []
for edge in spec.traverse_edges(root=False):
    dep = _node_dict(edge.spec)
    virtuals = tuple(str(v) for v in (getattr(edge, "virtuals", None) or ()))
    depflag = getattr(edge, "depflag", 0) or 0
    deptypes = tuple(dt.flag_to_tuple(depflag)) if depflag else ()
    when_obj = getattr(edge, "when", None)
    when_str = str(when_obj).strip() if when_obj is not None else ""
    direct = bool(getattr(edge, "direct", False))
    propagated = bool(getattr(edge, "propagated", False))
    # Normalize a bare direct compiler edge on the root (`%gcc@11.4.0` in
    # Spack 1.x) into root.compiler so Spack 0.23, Spack 1.x, and the fallback
    # parser agree on Requirement/Needs shape.
    if (
        edge.parent is spec
        and direct
        and not propagated
        and not virtuals
        and not deptypes
        and not when_str
        and dep["name"]
        and not dep["variants"]
        and not dep["hash"]
        and not root["compiler"]
    ):
        comp = dep["name"]
        if dep["versions"]:
            comp = f"{comp}@{','.join(dep['versions'])}"
        root["compiler"] = comp
        continue
    dep["edge_virtuals"] = list(virtuals)
    dep["edge_deptypes"] = list(deptypes)
    dep["edge_when"] = when_str or None
    dep["direct"] = direct
    dep["propagated"] = propagated
    deps.append(dep)

print(json.dumps({"status": "ok", "root": root, "deps": deps}))
"""


def _find_spack_root() -> Optional[Path]:
    """Return a reachable Spack checkout containing Spack's Python spec parser."""
    try:
        from jarvis_cd.core.spack_install import _resolved_spack_root

        root = _resolved_spack_root()
    except Exception:
        root = None
    if root is None:
        return None
    spack_pkg = root / "lib" / "spack" / "spack"
    if (spack_pkg / "spec_parser.py").is_file() or (spack_pkg / "parser.py").is_file():
        return root
    return None


def _python_candidates() -> List[str]:
    candidates: List[str] = []
    spack_python = os.environ.get("SPACK_PYTHON")
    if spack_python and os.path.isfile(spack_python):
        candidates.append(spack_python)
    if sys.executable:
        candidates.append(sys.executable)
    py3 = shutil.which("python3")
    if py3 and py3 not in candidates:
        candidates.append(py3)
    return candidates


def _spack_pythonpath(root: Path) -> str:
    entries = [
        root / "lib" / "spack",
        root / "lib" / "spack" / "external",
        root / "lib" / "spack" / "external" / "_vendoring",
    ]
    parts = [str(path) for path in entries if path.is_dir()]
    existing = os.environ.get("PYTHONPATH")
    if existing:
        parts.append(existing)
    return os.pathsep.join(parts)


def _requirement_from_dict(data: Dict[str, Any]) -> Requirement:
    return Requirement(
        name=data.get("name") or None,
        versions=list(data.get("versions") or ()),
        variants=dict(data.get("variants") or {}),
        compiler=data.get("compiler") or None,
        hash=data.get("hash") or None,
        namespace=data.get("namespace") or None,
        edge_virtuals=tuple(data.get("edge_virtuals") or ()),
        edge_deptypes=tuple(data.get("edge_deptypes") or ()),
        edge_when=data.get("edge_when") or None,
        direct=bool(data.get("direct", False)),
        propagated=bool(data.get("propagated", False)),
    )


def _invoke_spack_parser(root: Path, query: str) -> Optional[Dict[str, Any]]:
    cache_key = (str(root), query)
    cached = _SPACK_PARSE_CACHE.get(cache_key)
    if cached is not None:
        return cached

    env = dict(os.environ)
    env["PYTHONPATH"] = _spack_pythonpath(root)
    env["SPACK_DISABLE_LOCAL_CONFIG"] = "1"
    env.pop("SPACK_ENV", None)
    env.pop("SPACK_ENV_VIEW", None)

    for interpreter in _python_candidates():
        try:
            proc = subprocess.run(
                [interpreter, "-c", _SPACK_PARSE_SCRIPT, query],
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=15,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if proc.returncode != 0 or not proc.stdout.strip():
            continue
        try:
            payload = json.loads(proc.stdout.splitlines()[-1])
        except ValueError:
            continue
        status = payload.get("status")
        if status in ("ok", "invalid"):
            if len(_SPACK_PARSE_CACHE) >= _SPACK_CACHE_LIMIT:
                _SPACK_PARSE_CACHE.clear()
            _SPACK_PARSE_CACHE[cache_key] = payload
            return payload
    return None


def clear_spack_parser_cache() -> None:
    """Clear the in-process Spack spec-parser cache (mainly for tests)."""
    _SPACK_PARSE_CACHE.clear()


# ---------------------------------------------------------------------------
# Fallback hand-rolled Spack EBNF spec lexer and parser
# ---------------------------------------------------------------------------
#
# Mirrors Spack's documented spec EBNF (lib/spack/spack/spec_parser.py):
#
#   spec            ::= node ( edge_sigil node )*
#   edge_sigil      ::= ('^' | '%' | '%%') [ '[' edge_props ']' ] [ virtual_assign ]
#   edge_props      ::= ( key '=' value )*   (keys: virtuals, deptypes, when)
#   virtual_assign  ::= ident (',' ident)* '=' pkg_name
#   node            ::= filename
#                     | [ pkg_name | '*' ] node_attr*
#   node_attr       ::= version_hash | git_version | version_list
#                     | bool_variant | kv_variant | dag_hash

_STAR = r"\*"
_IDENTIFIER = r"\w[\w-]*"
_DOTTED_IDENTIFIER = rf"(?:{_IDENTIFIER})(?:\.{_IDENTIFIER})+"
_NAME = r"[a-zA-Z0-9_][a-zA-Z0-9_\-]*"
_VALUE = r"(?:[a-zA-Z0-9_/+*.,:=\-@~]+)"
_QUOTED_VALUE = r"(?:'[^']*'|\"[^\"]*\")"
_HASH = r"[a-zA-Z0-9]+"

_VERSION = r"(?:[\w.-]+)"
_VERSION_RANGE = rf"(?:{_VERSION}:{_VERSION}|{_VERSION}:|:{_VERSION}|=?\s*{_VERSION}|:)"
_VERSION_LIST = rf"(?:{_VERSION_RANGE}(?:,{_VERSION_RANGE})*)"
_GIT_VERSION_PATTERN = r"git\.[^\s@%+~^=]+"

_UNIX_FILENAME = r"(?:\.|\/|[a-zA-Z0-9-_]*\/)(?:[a-zA-Z0-9-_./]*)(?:\.json|\.yaml)"
_WINDOWS_FILENAME = (
    r"(?:[a-zA-Z]:\\|[a-zA-Z0-9-_]*\\|\.)(?:[a-zA-Z0-9-_.\s\\]*)(?:\.json|\.yaml)"
)

_VIRTUAL_ASSIGNMENT_NOCAP = (
    rf"(?:{_IDENTIFIER}(?:,{_IDENTIFIER})*=(?:{_DOTTED_IDENTIFIER}|{_IDENTIFIER}))"
)
_VIRTUAL_ASSIGNMENT_RE = re.compile(
    rf"^(?P<virtuals>{_IDENTIFIER}(?:,{_IDENTIFIER})*)"
    rf"=(?P<substitute>{_DOTTED_IDENTIFIER}|{_IDENTIFIER})$"
)
_IDENTIFIER_RE = re.compile(rf"^{_IDENTIFIER}$")

_TOKEN_SPECS: Sequence[Tuple[str, str]] = (
    ("START_EDGE_PROPERTIES", r"(?:(?:\^|%%|%)\[)"),
    ("END_EDGE_PROPERTIES", rf"(?:\](?:\s*{_VIRTUAL_ASSIGNMENT_NOCAP})?)"),
    ("DEPENDENCY", rf"(?:(?:\^|%%|%)(?:\s*{_VIRTUAL_ASSIGNMENT_NOCAP})?)"),
    ("VERSION_HASH_PAIR", rf"(?:@(?:{_GIT_VERSION_PATTERN})=(?:{_VERSION}))"),
    ("GIT_VERSION", rf"(?:@(?:{_GIT_VERSION_PATTERN}))"),
    ("VERSION", rf"(?:@\s*(?:{_VERSION_LIST}))"),
    ("PROPAGATED_BOOL_VARIANT", rf"(?:(?:\+\+|~~|--)\s*{_NAME})"),
    ("BOOL_VARIANT", rf"(?:[~+-]\s*{_NAME})"),
    ("PROPAGATED_KEY_VALUE_PAIR", rf"(?:{_NAME}:?==(?:{_QUOTED_VALUE}|{_VALUE}))"),
    ("KEY_VALUE_PAIR", rf"(?:{_NAME}:?=(?:{_QUOTED_VALUE}|{_VALUE}))"),
    ("FILENAME", rf"(?:{_UNIX_FILENAME}|{_WINDOWS_FILENAME})"),
    ("FULLY_QUALIFIED_PACKAGE_NAME", rf"(?:{_DOTTED_IDENTIFIER})"),
    ("UNQUALIFIED_PACKAGE_NAME", rf"(?:{_IDENTIFIER}|{_STAR})"),
    ("DAG_HASH", rf"(?:/(?:{_HASH}))"),
    ("WS", r"(?:\s+)"),
    ("UNEXPECTED", r"(?:.[\s]*)"),
)

_TOKEN_MASTER_RE = re.compile(
    "|".join(f"(?P<{kind}>{pattern})" for kind, pattern in _TOKEN_SPECS)
)


@dataclass(frozen=True)
class _Token:
    kind: str
    value: str
    start: int
    end: int


class _FallbackSpecError(Exception):
    def __init__(self, reason: str, unreadable: str):
        super().__init__(reason)
        self.reason = reason
        self.unreadable = unreadable


def _tokenize(text: str) -> List[_Token]:
    tokens: List[_Token] = []
    for match in _TOKEN_MASTER_RE.finditer(text):
        kind = match.lastgroup
        if kind is None or kind == "WS":
            continue
        if kind == "UNEXPECTED":
            raise _FallbackSpecError(
                "Unexpected characters in Spack spec.",
                text[match.start() :].strip(),
            )
        tokens.append(_Token(kind, match.group(kind), match.start(), match.end()))
    return tokens


def _unquote(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        return value[1:-1]
    return value


def _split_kv(raw: str) -> Tuple[str, str]:
    for op in (":==", "==", ":=", "="):
        idx = raw.find(op)
        if idx != -1:
            return raw[:idx], _unquote(raw[idx + len(op) :])
    raise _FallbackSpecError("Malformed key=value pair in Spack spec.", raw)


def _split_virtual_assignment(tail: str) -> Tuple[Tuple[str, ...], Optional[str]]:
    rest = tail.strip()
    if not rest:
        return (), None
    match = _VIRTUAL_ASSIGNMENT_RE.match(rest)
    if match is None:
        raise _FallbackSpecError("Malformed virtual provider assignment.", rest)
    virtuals = tuple(v.strip() for v in match.group("virtuals").split(",") if v.strip())
    return virtuals, match.group("substitute")


def _sigil_flags(sigil: str) -> Tuple[bool, bool]:
    if sigil.startswith("%%"):
        return True, True
    if sigil.startswith("%"):
        return True, False
    return False, False


def _assign_pkg_name(req: Requirement, token_value: str) -> None:
    if token_value == "*":
        return
    namespace, _, name = token_value.rpartition(".")
    req.namespace = namespace or None
    req.name = name


class _FallbackSpecParser:
    def __init__(self, text: str):
        self.text = text
        self.tokens = _tokenize(text)
        self.pos = 0

    def _peek(self) -> Optional[_Token]:
        return self.tokens[self.pos] if self.pos < len(self.tokens) else None

    def _advance(self) -> _Token:
        tok = self.tokens[self.pos]
        self.pos += 1
        return tok

    def parse(
        self, *, allow_anonymous_root: bool = False
    ) -> Tuple[Requirement, List[Requirement]]:
        if not self.tokens:
            return Requirement(), []

        first = self._peek()
        if first is not None and first.kind in ("DEPENDENCY", "START_EDGE_PROPERTIES"):
            if not allow_anonymous_root:
                raise _FallbackSpecError(
                    "Missing root package spec before dependency sigil.",
                    self.text.strip(),
                )
            root = Requirement()
        else:
            root, root_nonempty = self._parse_node()
            if not root_nonempty:
                tok = self._peek()
                bad = tok.value if tok else self.text.strip()
                raise _FallbackSpecError("Expected a Spack package spec.", bad)

        deps: List[Requirement] = []
        while self._peek() is not None:
            tok = self._peek()
            assert tok is not None
            if tok.kind not in ("DEPENDENCY", "START_EDGE_PROPERTIES"):
                leftover = self.text[tok.start :].strip()
                raise _FallbackSpecError(
                    "Expected a single Spack spec, found trailing tokens.",
                    leftover,
                )
            dep = self._parse_dependency()
            if (
                dep.direct
                and not dep.propagated
                and not dep.edge_virtuals
                and not dep.edge_deptypes
                and not dep.edge_when
                and dep.name
                and not dep.variants
                and not dep.hash
                and not root.compiler
            ):
                comp = dep.name
                if dep.versions:
                    comp = f"{comp}@{','.join(dep.versions)}"
                root.compiler = comp
                continue
            deps.append(dep)

        return root, deps

    def _parse_dependency(self) -> Requirement:
        tok = self._advance()
        direct, propagated = _sigil_flags(tok.value)
        virtuals: Tuple[str, ...] = ()
        deptypes: Tuple[str, ...] = ()
        when_str: Optional[str] = None
        substitute: Optional[str] = None
        sigil_start = tok.start
        sigil_end = tok.end

        if tok.kind == "DEPENDENCY":
            tail = tok.value[2:] if tok.value.startswith("%%") else tok.value[1:]
            virtuals, substitute = _split_virtual_assignment(tail)
        else:
            # START_EDGE_PROPERTIES: "^[", "%[", or "%%["
            seen_keys: set[str] = set()
            while True:
                nxt = self._peek()
                if nxt is None:
                    raise _FallbackSpecError(
                        "Unclosed '[' in dependency edge attributes.",
                        self.text[sigil_start:].strip(),
                    )
                if nxt.kind == "END_EDGE_PROPERTIES":
                    end_tok = self._advance()
                    sigil_end = end_tok.end
                    tail_virtuals, substitute = _split_virtual_assignment(
                        end_tok.value[1:]
                    )
                    if tail_virtuals:
                        if virtuals:
                            raise _FallbackSpecError(
                                "Cannot specify 'virtuals' both inside '[...]' and after ']'.",
                                end_tok.value.strip(),
                            )
                        virtuals = tail_virtuals
                    break
                if nxt.kind != "KEY_VALUE_PAIR":
                    raise _FallbackSpecError(
                        "Expected edge attribute 'key=value' inside '[...]'.",
                        nxt.value,
                    )
                kv_tok = self._advance()
                key, val = _split_kv(kv_tok.value)
                if key not in _VALID_EDGE_ATTRS:
                    raise _FallbackSpecError(
                        f"Unknown edge attribute '{key}' (expected virtuals, deptypes, or when).",
                        kv_tok.value,
                    )
                if key in seen_keys:
                    raise _FallbackSpecError(
                        f"Duplicate edge attribute '{key}'.",
                        kv_tok.value,
                    )
                seen_keys.add(key)
                if key == "virtuals":
                    parts = [item.strip() for item in val.split(",") if item.strip()]
                    if not parts or not all(
                        _IDENTIFIER_RE.match(item) for item in parts
                    ):
                        raise _FallbackSpecError(
                            f"Invalid virtuals list '{val}' in edge attribute.",
                            kv_tok.value,
                        )
                    virtuals = tuple(parts)
                elif key == "deptypes":
                    parts = [item.strip() for item in val.split(",") if item.strip()]
                    if not parts or any(item not in _VALID_DEPTYPES for item in parts):
                        raise _FallbackSpecError(
                            f"Invalid deptypes '{val}' (expected build, link, run, or test).",
                            kv_tok.value,
                        )
                    deptypes = tuple(parts)
                elif key == "when":
                    when_clean = val.strip()
                    if not when_clean:
                        raise _FallbackSpecError(
                            "Empty 'when' condition in edge attribute.",
                            kv_tok.value,
                        )
                    try:
                        _FallbackSpecParser(when_clean).parse(allow_anonymous_root=True)
                    except _FallbackSpecError as exc:
                        raise _FallbackSpecError(
                            f"Invalid 'when' spec in edge attribute: {exc.reason}",
                            kv_tok.value,
                        ) from exc
                    when_str = when_clean

        dep, nonempty = self._parse_node(preset_name=substitute)
        if not nonempty:
            raise _FallbackSpecError(
                "Dependency sigil must be followed by a package name or node attributes.",
                self.text[sigil_start:sigil_end].strip(),
            )
        dep.edge_virtuals = virtuals
        dep.edge_deptypes = deptypes
        dep.edge_when = when_str
        dep.direct = direct
        dep.propagated = propagated
        return dep

    def _parse_node(
        self, *, preset_name: Optional[str] = None
    ) -> Tuple[Requirement, bool]:
        req = Requirement()
        nonempty = False
        has_version = False
        has_hash = False

        if preset_name is not None:
            _assign_pkg_name(req, preset_name)
            nonempty = True
        else:
            first = self._peek()
            if first is not None and first.kind == "FILENAME":
                tok = self._advance()
                req.name = tok.value
                return req, True
            if first is not None and first.kind in (
                "FULLY_QUALIFIED_PACKAGE_NAME",
                "UNQUALIFIED_PACKAGE_NAME",
            ):
                tok = self._advance()
                _assign_pkg_name(req, tok.value)
                nonempty = True

        while True:
            tok = self._peek()
            if tok is None:
                break
            if tok.kind in ("VERSION", "GIT_VERSION", "VERSION_HASH_PAIR"):
                if has_version:
                    raise _FallbackSpecError(
                        "A spec node cannot have multiple version constraints.",
                        tok.value,
                    )
                self._advance()
                has_version = True
                nonempty = True
                raw_ver = tok.value[1:].strip()
                if tok.kind == "VERSION":
                    req.versions.extend(
                        part.strip() for part in raw_ver.split(",") if part.strip()
                    )
                else:
                    req.versions.append(raw_ver)
            elif tok.kind in ("BOOL_VARIANT", "PROPAGATED_BOOL_VARIANT"):
                self._advance()
                nonempty = True
                text = tok.value
                if text.startswith("++"):
                    req.variants[text[2:].strip()] = True
                elif text.startswith("+"):
                    req.variants[text[1:].strip()] = True
                elif text.startswith(("~~", "--")):
                    req.variants[text[2:].strip()] = False
                else:
                    req.variants[text[1:].strip()] = False
            elif tok.kind in ("KEY_VALUE_PAIR", "PROPAGATED_KEY_VALUE_PAIR"):
                self._advance()
                nonempty = True
                key, val = _split_kv(tok.value)
                if key not in _NON_VARIANT_KEYS:
                    req.variants[key] = val
            elif tok.kind == "DAG_HASH":
                if has_hash:
                    raise _FallbackSpecError(
                        "A spec node cannot have multiple DAG hashes.",
                        tok.value,
                    )
                self._advance()
                has_hash = True
                nonempty = True
                req.hash = tok.value[1:]
            else:
                break

        return req, nonempty


def parse_spack_spec_fallback(
    query: str,
) -> Tuple[Requirement, Tuple[Requirement, ...]]:
    """Parse a single Spack spec using the built-in EBNF fallback parser."""
    root, deps = _FallbackSpecParser(query).parse(allow_anonymous_root=False)
    return root, tuple(deps)


def parse_single_requirement(text: str) -> Requirement:
    """Best-effort parser for one Spack node (never raises; populates ``unparsed``).

    Preserves the historical contract of :func:`site_copies.parse_requirement`.
    """
    raw = str(text or "").strip()
    if not raw:
        return Requirement()
    try:
        parser = _FallbackSpecParser(raw)
        req, deps = parser.parse(allow_anonymous_root=True)
    except _FallbackSpecError as exc:
        req = Requirement()
        req.unparsed.append(exc.unreadable or raw)
        return req
    if deps:
        req.unparsed.extend(dep.text() or "^" for dep in deps)
    return req


def parse_spack_spec(
    query: str,
    *,
    install_method: str,
    expected: str,
    subject: str = "install_query",
    field: str = "install_query",
    use_spack: bool = True,
) -> Tuple[Requirement, Tuple[Requirement, ...]]:
    """Parse and strictly validate a Spack spec for ``install_query``.

    Uses the reachable Spack checkout's own parser when available, falling back
    to the built-in Spack EBNF parser otherwise. Requires a named root package.
    Raises :class:`~jarvis_cd.core.issues.InstallQueryInvalid` on invalid specs.
    """
    raw = str(query or "")
    text = raw.strip()
    if not text:
        return Requirement(), ()

    if use_spack:
        spack_root = _find_spack_root()
        if spack_root is not None:
            result = _invoke_spack_parser(spack_root, text)
            if result is not None:
                if result["status"] == "invalid":
                    raise InstallQueryInvalid(
                        query=raw,
                        unreadable=str(result.get("unreadable") or text),
                        install_method=install_method,
                        expected=expected,
                        reason=str(result.get("reason") or ""),
                        subject=subject,
                        field=field,
                    )
                root = _requirement_from_dict(result["root"])
                raw_deps = result["deps"]
                for raw_dep in raw_deps:
                    if (
                        not raw_dep.get("name")
                        and not raw_dep.get("versions")
                        and not raw_dep.get("variants")
                        and not raw_dep.get("hash")
                        and not raw_dep.get("has_extra_attrs")
                    ):
                        raise InstallQueryInvalid(
                            query=raw,
                            unreadable="^",
                            install_method=install_method,
                            expected=expected,
                            reason=(
                                "Dependency sigil must be followed by a package "
                                "name or node attributes."
                            ),
                            subject=subject,
                            field=field,
                        )
                deps = tuple(_requirement_from_dict(dep) for dep in raw_deps)
                if not root.name:
                    raise InstallQueryInvalid(
                        query=raw,
                        unreadable=text,
                        install_method=install_method,
                        expected=expected,
                        reason="Missing package name.",
                        subject=subject,
                        field=field,
                    )
                return root, deps

    try:
        root, deps = parse_spack_spec_fallback(text)
    except _FallbackSpecError as exc:
        raise InstallQueryInvalid(
            query=raw,
            unreadable=exc.unreadable or text,
            install_method=install_method,
            expected=expected,
            reason=exc.reason,
            subject=subject,
            field=field,
        ) from exc

    if not root.name:
        raise InstallQueryInvalid(
            query=raw,
            unreadable=text,
            install_method=install_method,
            expected=expected,
            reason="Missing package name.",
            subject=subject,
            field=field,
        )
    return root, deps
