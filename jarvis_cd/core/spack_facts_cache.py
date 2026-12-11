"""Persistent, strictly fingerprinted cache for Spack-derived site facts.

``jarvis sched info`` queries Spack for MPI candidates and installed specs.
On a cold NFS, starting Spack's Python interpreter and reading its database
costs several seconds per invocation. This module caches those read-only
facts in ``<site_home>/spack-facts-cache.json``, keyed on a SHA-256
fingerprint of every input that can change Spack's answer:

* the Spack checkout pin (resolved root, ``bin/spack``, ``__init__.py``,
  and git ``HEAD`` when present);
* Spack environment variables that select config scopes or environments
  (``SPACK_DISABLE_LOCAL_CONFIG``, ``SPACK_USER_CONFIG_PATH``,
  ``SPACK_SYSTEM_CONFIG_PATH``, ``SPACK_ENV``);
* every ``.yaml``/``.yml`` file in the active Spack config scopes
  (defaults, system, site, user, plus their immediate platform subdirs);
* every Spack database directory (the checkout's own ``install_tree`` and
  every upstream ``install_tree`` from ``upstreams.yaml``): its
  ``.spack-db/index_verifier`` bytes and ``.spack-db/index.json`` stat,
  read via ``os.scandir`` so NFS negative-lookup caches cannot hide updates.

When any input cannot be resolved or verified (for example an unknown
``$var`` in ``install_tree.root``, an unreadable ``.spack-db``, or an
unreadable ``SPACK_ENV``), the fingerprint is ``None`` and the caller runs
Spack live rather than guessing. Failed Spack runs are never cached.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

import yaml

CACHE_SCHEMA = "jarvis.spack-facts-cache.v1"
CACHE_FILE_NAME = "spack-facts-cache.json"

_CONFIG_ENV_VARS = (
    "SPACK_DISABLE_LOCAL_CONFIG",
    "SPACK_USER_CONFIG_PATH",
    "SPACK_SYSTEM_CONFIG_PATH",
    "SPACK_ENV",
)
_SKIP_CONFIG_SUBDIRS = frozenset({"cache", "bootstrap", "reports", "environments", ".git"})
_UNRESOLVED_VAR = re.compile(r"\$[A-Za-z_{]")


def _cache_path() -> Path:
    from jarvis_cd.util.site_state import site_home

    return site_home() / CACHE_FILE_NAME


def _stat_sig(path: Path) -> Optional[List[int]]:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return [st.st_mtime_ns, st.st_size]


def _git_pin(root: Path) -> Optional[Any]:
    git_dir = root / ".git"
    try:
        if git_dir.is_file():
            head_text = git_dir.read_text(encoding="utf-8", errors="replace").strip()
            return ["gitfile", head_text]
        head_file = git_dir / "HEAD"
        if not head_file.is_file():
            return None
        head = head_file.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None
    if head.startswith("ref:"):
        ref_name = head[4:].strip()
        ref_file = git_dir / ref_name
        try:
            if ref_file.is_file():
                return [head, ref_file.read_text(encoding="utf-8", errors="replace").strip()]
        except OSError:
            pass
        return [head, _stat_sig(git_dir / "packed-refs")]
    return [head]


def _disable_local_config(env: Mapping[str, str]) -> bool:
    return bool(env.get("SPACK_DISABLE_LOCAL_CONFIG", "").strip())


def _config_scope_dirs(resolved_root: Path, env: Mapping[str, str]) -> List[Path]:
    """Active Spack config scope directories in precedence order (low -> high)."""
    scopes: List[Path] = [resolved_root / "etc" / "spack" / "defaults"]
    disable_local = _disable_local_config(env)
    if not disable_local:
        sys_path = env.get("SPACK_SYSTEM_CONFIG_PATH", "").strip()
        scopes.append(Path(sys_path).expanduser() if sys_path else Path("/etc/spack"))
    scopes.append(resolved_root / "etc" / "spack" / "site")
    scopes.append(resolved_root / "etc" / "spack")
    if not disable_local:
        user_path = env.get("SPACK_USER_CONFIG_PATH", "").strip()
        scopes.append(Path(user_path).expanduser() if user_path else Path.home() / ".spack")
    return scopes


def _scan_yaml_files(scope_dir: Path) -> Optional[List[Tuple[str, List[int]]]]:
    """NFS-safe scan of ``.yaml``/``.yml`` files in ``scope_dir`` and one subdir level."""
    try:
        entries = list(os.scandir(scope_dir))
    except FileNotFoundError:
        return []
    except NotADirectoryError:
        return []
    except OSError:
        return None

    found: List[Tuple[str, List[int]]] = []
    for entry in entries:
        try:
            if entry.is_file(follow_symlinks=True):
                if entry.name.endswith((".yaml", ".yml")):
                    st = entry.stat(follow_symlinks=True)
                    found.append((entry.path, [st.st_mtime_ns, st.st_size]))
            elif entry.is_dir(follow_symlinks=True) and entry.name not in _SKIP_CONFIG_SUBDIRS:
                try:
                    sub_entries = list(os.scandir(entry.path))
                except OSError:
                    return None
                for sub in sub_entries:
                    if sub.name.endswith((".yaml", ".yml")) and sub.is_file(follow_symlinks=True):
                        st = sub.stat(follow_symlinks=True)
                        found.append((sub.path, [st.st_mtime_ns, st.st_size]))
        except OSError:
            return None
    found.sort(key=lambda item: item[0])
    return found


def _expand_spack_path(raw: str, resolved_root: Path, env: Mapping[str, str]) -> Optional[Path]:
    """Expand known Spack path tokens; return None if an unknown ``$var`` remains."""
    value = raw.strip()
    if not value:
        return None
    replacements = {
        "$spack": str(resolved_root),
        "${spack}": str(resolved_root),
        "$user": env.get("USER") or env.get("USERNAME") or "",
        "${user}": env.get("USER") or env.get("USERNAME") or "",
        "$tempdir": tempfile.gettempdir(),
        "${tempdir}": tempfile.gettempdir(),
    }
    for token, target in replacements.items():
        if token in value:
            if not target:
                return None
            value = value.replace(token, target)
    if _UNRESOLVED_VAR.search(value):
        return None
    try:
        return Path(value).expanduser().resolve()
    except (OSError, RuntimeError):
        return None


def _resolve_install_trees(
    resolved_root: Path,
    yaml_files: Sequence[Tuple[str, List[int]]],
    env: Mapping[str, str],
) -> Optional[Tuple[Path, List[Path]]]:
    """Resolve ``(own_install_tree, upstream_install_trees)`` from config scopes.

    Returns ``None`` if any ``config.yaml`` or ``upstreams.yaml`` cannot be
    parsed or contains an unresolvable path expression.
    """
    own_tree = resolved_root / "opt" / "spack"
    upstreams: List[Path] = []
    seen_upstreams: Set[str] = set()

    for file_path, _ in yaml_files:
        name = os.path.basename(file_path)
        if name not in ("config.yaml", "upstreams.yaml"):
            continue
        try:
            doc = yaml.safe_load(Path(file_path).read_text(encoding="utf-8", errors="replace"))
        except (OSError, yaml.YAMLError):
            return None
        if not isinstance(doc, dict):
            continue
        if name == "config.yaml":
            cfg = doc.get("config")
            if isinstance(cfg, dict) and "install_tree" in cfg:
                tree_cfg = cfg["install_tree"]
                raw_root: Optional[str] = None
                if isinstance(tree_cfg, str):
                    raw_root = tree_cfg
                elif isinstance(tree_cfg, dict) and isinstance(tree_cfg.get("root"), str):
                    raw_root = tree_cfg["root"]
                if raw_root is not None:
                    expanded = _expand_spack_path(raw_root, resolved_root, env)
                    if expanded is None:
                        return None
                    own_tree = expanded
        elif name == "upstreams.yaml":
            ups = doc.get("upstreams")
            if isinstance(ups, dict):
                for entry in ups.values():
                    if not isinstance(entry, dict):
                        continue
                    raw_up = entry.get("install_tree")
                    if isinstance(raw_up, str):
                        expanded = _expand_spack_path(raw_up, resolved_root, env)
                        if expanded is None:
                            return None
                        key = str(expanded)
                        if key not in seen_upstreams:
                            seen_upstreams.add(key)
                            upstreams.append(expanded)
    return own_tree, upstreams


def _db_signature(tree_path: Path) -> Optional[Any]:
    """NFS-safe signature of ``<tree_path>/.spack-db``."""
    db_dir = tree_path / ".spack-db"
    try:
        entries = {entry.name: entry for entry in os.scandir(db_dir)}
    except FileNotFoundError:
        return [str(db_dir), "absent"]
    except OSError:
        return None

    verifier_sig: Any = None
    index_sig: Any = None
    if "index_verifier" in entries:
        try:
            v_entry = entries["index_verifier"]
            st = v_entry.stat(follow_symlinks=True)
            content = Path(v_entry.path).read_bytes().hex()
            verifier_sig = [st.st_mtime_ns, st.st_size, content]
        except OSError:
            return None
    if "index.json" in entries:
        try:
            st = entries["index.json"].stat(follow_symlinks=True)
            index_sig = [st.st_mtime_ns, st.st_size]
        except OSError:
            return None
    if verifier_sig is None and index_sig is None:
        return None
    return [str(db_dir), verifier_sig, index_sig]


def inspect_spack_state(
    root: Any,
    env: Optional[Mapping[str, str]] = None,
) -> Tuple[Optional[str], Optional[Tuple[Path, List[Path]]]]:
    """Return ``(fingerprint, (own_tree, upstream_trees))`` for a Spack root.

    ``fingerprint`` is ``None`` when the Spack state cannot be fully verified
    (the caller must bypass the cache and run Spack live).
    """
    active_env = os.environ if env is None else env
    try:
        resolved_root = Path(str(root)).expanduser().resolve()
    except (OSError, RuntimeError):
        return None, None

    bin_sig = _stat_sig(resolved_root / "bin" / "spack")
    if bin_sig is None:
        return None, None

    env_part = {name: active_env.get(name, "") for name in _CONFIG_ENV_VARS}
    spack_env_sig: Any = None
    spack_env_val = env_part["SPACK_ENV"].strip()
    if spack_env_val:
        env_path = Path(spack_env_val).expanduser()
        if env_path.is_dir():
            yaml_sig = _stat_sig(env_path / "spack.yaml")
            lock_sig = _stat_sig(env_path / "spack.lock")
            if yaml_sig is None and lock_sig is None:
                return None, None
            spack_env_sig = [str(env_path), yaml_sig, lock_sig]
        else:
            file_sig = _stat_sig(env_path)
            if file_sig is None:
                return None, None
            spack_env_sig = [str(env_path), file_sig]

    all_yamls: List[Tuple[str, List[int]]] = []
    scope_sigs: List[Any] = []
    for scope_dir in _config_scope_dirs(resolved_root, active_env):
        scanned = _scan_yaml_files(scope_dir)
        if scanned is None:
            return None, None
        scope_sigs.append([str(scope_dir), scanned])
        all_yamls.extend(scanned)

    trees = _resolve_install_trees(resolved_root, all_yamls, active_env)
    if trees is None:
        return None, None
    own_tree, upstream_trees = trees

    db_sigs: List[Any] = []
    for tree in [own_tree, *upstream_trees]:
        sig = _db_signature(tree)
        if sig is None:
            return None, None
        db_sigs.append(sig)

    payload = {
        "schema": CACHE_SCHEMA,
        "root": str(resolved_root),
        "bin_spack": bin_sig,
        "init_py": _stat_sig(resolved_root / "lib" / "spack" / "spack" / "__init__.py"),
        "git": _git_pin(resolved_root),
        "env": env_part,
        "spack_env": spack_env_sig,
        "scopes": scope_sigs,
        "dbs": db_sigs,
    }
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return digest, (own_tree, upstream_trees)


def explicit_hashes_from_db(trees: Tuple[Path, List[Path]]) -> Optional[Set[str]]:
    """Read explicit-root spec hashes directly from ``.spack-db/index.json``.

    Returns ``None`` when any existing database cannot be read or does not
    match the expected ``database.installs`` layout, so the caller falls back
    to ``spack find -x``.
    """
    own_tree, upstream_trees = trees
    explicit: Set[str] = set()
    for tree in [own_tree, *upstream_trees]:
        index_path = tree / ".spack-db" / "index.json"
        if not index_path.exists():
            continue
        try:
            data = json.loads(index_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        db = data.get("database") if isinstance(data, dict) else None
        installs = db.get("installs") if isinstance(db, dict) else None
        if not isinstance(installs, dict):
            return None
        for spec_hash, record in installs.items():
            if (
                isinstance(spec_hash, str)
                and isinstance(record, dict)
                and record.get("installed")
                and record.get("explicit") is True
            ):
                explicit.add(spec_hash)
    return explicit


def _load_store(path: Path) -> Dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"schema_version": CACHE_SCHEMA, "entries": {}}
    if (
        not isinstance(data, dict)
        or data.get("schema_version") != CACHE_SCHEMA
        or not isinstance(data.get("entries"), dict)
    ):
        return {"schema_version": CACHE_SCHEMA, "entries": {}}
    return data


def _save_store(path: Path, store: Mapping[str, Any]) -> None:
    try:
        data = json.dumps(store, sort_keys=True).encode("utf-8")
        path.parent.mkdir(parents=True, exist_ok=True)
        partial = path.with_name(f".{path.name}.{os.getpid()}")
        partial.write_bytes(data)
        os.replace(partial, path)
    except OSError:
        pass


def _entry_key(kind: str, root: Any) -> str:
    try:
        resolved = str(Path(str(root)).expanduser().resolve())
    except (OSError, RuntimeError):
        resolved = str(root)
    return f"{kind}:{resolved}"


def cache_get(kind: str, root: Any, fingerprint: Optional[str]) -> Tuple[bool, Any]:
    """Return ``(hit, value)`` for ``(kind, root)`` when ``fingerprint`` matches."""
    if not fingerprint:
        return False, None
    store = _load_store(_cache_path())
    entry = store["entries"].get(_entry_key(kind, root))
    if not isinstance(entry, dict) or entry.get("fingerprint") != fingerprint:
        return False, None
    if "value" not in entry:
        return False, None
    return True, entry["value"]


def cache_put(kind: str, root: Any, fingerprint: Optional[str], value: Any) -> None:
    """Persist ``value`` for ``(kind, root)`` under ``fingerprint`` (best effort)."""
    if not fingerprint:
        return
    path = _cache_path()
    store = _load_store(path)
    store["entries"][_entry_key(kind, root)] = {
        "fingerprint": fingerprint,
        "updated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "value": value,
    }
    _save_store(path, store)
