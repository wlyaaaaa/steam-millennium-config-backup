"""Millennium configuration snapshots, verified replicas and reversible restores.

Python 3.11+ standard library only. Public bundles contain configuration/metadata,
not executable assets or plugin-private data. No command downloads or runs plugins.
"""
from __future__ import annotations

import argparse
import configparser
import contextlib
import copy
import datetime as dt
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import sys
import time
import uuid
from typing import Any, Callable
sys.path.insert(0, str(Path(__file__).resolve().parent))
from backup_file_warnings import file_warning, defender_removed, defender_attempt

VERSION = "2.0.1"
SCHEMA = "millennium.snapshot.v2"
MANIFEST = "snapshot-manifest.json"
MANAGED = ("config", "plugins", "themes")
LOCK = ".millennium-backup.lock"
JOURNAL = ".millennium-transaction"
MAX_FILE = 8 * 1024 * 1024
MAX_TOTAL = 64 * 1024 * 1024
MAX_FILES = 4096
PLUGIN_FILES = ("plugin.json", "metadata.json", "install-state.json")
THEME_FILES = ("metadata.json", "skin.json", "theme.json", "options.json", "waifus.json")
IDENTIFIER = re.compile(r"[\w][\w .()-]{0,127}\Z", re.UNICODE)
GENERATION = re.compile(r"[0-9]{8}T[0-9]{6}Z-[0-9a-f]{12}\Z")
SENSITIVE_KEY = re.compile(r"(?:password|passwd|secret|token|apikey|authorization|cookie|proxyauth|proxyusername|steamid64)$", re.I)
SENSITIVE_TEXT = re.compile(r"7656119\d{10}|-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----|(?:ghp_|github_pat_)[A-Za-z0-9_]{20,}|https?://[^\s/@:]+:[^\s/@]+@", re.I)
# Deliberately small schema: new core fields are reported, not silently published.
CORE_FIELDS = {
    "general": {"accentColor": str, "checkForMillenniumUpdates": bool,
        "checkForPluginAndThemeUpdates": bool, "injectCSS": bool, "injectJavascript": bool,
        "millenniumUpdateChannel": str, "onMillenniumUpdate": int,
        "shouldShowThemePluginUpdateNotifications": bool},
    "misc": {"hasShownWelcomeModal": bool},
    "network": {"proxy": str, "proxyPassword": str, "proxyUsername": str},
    "notifications": {"showNotifications": bool, "showPluginNotifications": bool, "showUpdateNotifications": bool},
    "plugins": {"enabledPlugins": list},
    "themes": {"activeTheme": str, "allowedScripts": bool, "allowedStyles": bool,
        "conditions": dict, "themeColors": dict},
}
COVERAGE = {
    "restorable": ["supported core settings", "quick.css"],
    "inventory_only": ["plugin manifests", "theme definitions", "installation metadata"],
    "excluded": ["plugin-private settings", "account caches", "game-library caches", "logs", "executables", "plugin/theme program and media assets"],
    "unknown": ["plugin-private settings are not inspected; recheck in each plugin"],
}


class BackupError(RuntimeError):
    """A bounded, content-free diagnostic suitable for receipts."""


def utc() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z")


def generation_id() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ-") + uuid.uuid4().hex[:12]


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def encoded(value: Any) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False) + "\n").encode("utf-8")


def pairs_no_duplicates(pairs: list[tuple[str, Any]]) -> dict:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise BackupError("duplicate_json_key")
        result[key] = value
    return result


def parse_json(data: bytes, label: str) -> Any:
    try:
        return json.loads(data.decode("utf-8-sig"), object_pairs_hook=pairs_no_duplicates,
                          parse_constant=lambda _: (_ for _ in ()).throw(BackupError("nonfinite_json")))
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise BackupError(f"invalid_utf8_json:{label}") from exc


def no_links(path: Path) -> Path:
    """Reject reparse/symlink components, including junction aliases and leaf links."""
    path = Path(os.path.abspath(path))
    for part in (path, *path.parents):
        try:
            s = part.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(s.st_mode) or getattr(s, "st_file_attributes", 0) & 0x400:
            raise BackupError("linked_path_not_supported")
    return path


def norm(path: Path) -> str:
    return os.path.normcase(str(no_links(path))).casefold()


def overlap(a: Path, b: Path) -> bool:
    a_s, b_s = norm(a).rstrip("\\/"), norm(b).rstrip("\\/")
    return a_s == b_s or a_s.startswith(b_s + os.sep) or b_s.startswith(a_s + os.sep)


def safe_rel(value: str, *, manifest: bool = False) -> str:
    if not isinstance(value, str) or "\\" in value or ":" in value or "\x00" in value:
        raise BackupError("invalid_relative_path")
    p = PurePosixPath(value)
    if p.is_absolute() or ".." in p.parts or str(p) != value:
        raise BackupError("invalid_relative_path")
    if any(part.split('.')[0].upper() in {'CON', 'PRN', 'AUX', 'NUL', *(f'COM{i}' for i in range(1, 10)), *(f'LPT{i}' for i in range(1, 10))} for part in p.parts):
        raise BackupError("reserved_windows_path")
    if manifest and value == MANIFEST:
        return value
    if len(p.parts) == 2 and p.parts[0] == "config" and p.name in ("config.json", "quick.css"):
        return value
    if len(p.parts) == 3 and IDENTIFIER.fullmatch(p.parts[1]) and not p.parts[1].endswith((" ", ".")):
        if p.parts[0] == "plugins" and p.name in PLUGIN_FILES:
            return value
        if p.parts[0] == "themes" and p.name in THEME_FILES:
            return value
    raise BackupError("non_allowlisted_path")


def path_for(root: Path, relative: str, *, manifest: bool = False) -> Path:
    return no_links(root / safe_rel(relative, manifest=manifest))


def read_bytes(path: Path) -> bytes:
    path = no_links(path)
    try:
        return _read_bytes_checked(path)
    except OSError as exc:
        exc.warning_path = path
        raise


def _read_bytes_checked(path: Path) -> bytes:
    with path.open("rb") as f:
        size = os.fstat(f.fileno()).st_size
        if size > MAX_FILE:
            raise BackupError("file_size_limit")
        data = f.read(MAX_FILE + 1)
        if len(data) > MAX_FILE:
            raise BackupError("file_size_limit")
    return data


def atomic_write(path: Path, data: bytes) -> None:
    path = no_links(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name("." + path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        with temp.open("xb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        # Windows can transiently deny file replacement while another process scans it.
        for delay in (0.025, 0.075, 0.15, None):
            try:
                os.replace(temp, path)
                break
            except OSError as exc:
                if delay is None or getattr(exc, "winerror", None) not in (5, 32):
                    raise
                time.sleep(delay)
    except OSError as exc:
        exc.warning_path = path
        raise
    finally:
        if temp.exists():
            temp.unlink()


def atomic_json(path: Path, value: Any) -> None:
    atomic_write(path, encoded(value))


def remove_owned_tree(path: Path) -> None:
    # Never traverse a reparse point introduced into our scratch/history.
    if not path.exists():
        return
    no_links(path)
    for parent, dirs, files in os.walk(path, followlinks=False):
        for name in dirs + files:
            no_links(Path(parent) / name)
    shutil.rmtree(path)


@contextlib.contextmanager
def writer_lock(root: Path):
    root = no_links(root)
    root.mkdir(parents=True, exist_ok=True)
    handle = no_links(root / LOCK).open("a+b")
    try:
        handle.seek(0)
        if os.name == "nt":
            import msvcrt
            if os.fstat(handle.fileno()).st_size == 0:
                handle.write(b"0")
                handle.flush()
            handle.seek(0)
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise BackupError("writer_busy") from exc
        else:
            import fcntl
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise BackupError("writer_busy") from exc
        yield
    finally:
        handle.close()  # OS releases the lock after crashes too. Never unlink the inode.


def check_sensitive(value: Any, label: str = "config", depth: int = 0) -> None:
    if depth > 64:
        raise BackupError("json_depth_limit")
    if isinstance(value, dict):
        for key, item in value.items():
            normalized = re.sub(r"[^a-z0-9]", "", key.lower())
            if SENSITIVE_KEY.search(normalized) and item not in (None, "", False, [], {}):
                raise BackupError(f"sensitive_field:{label}")
            check_sensitive(item, label, depth + 1)
    elif isinstance(value, list):
        for item in value:
            check_sensitive(item, label, depth + 1)
    elif isinstance(value, str) and SENSITIVE_TEXT.search(value):
        raise BackupError(f"sensitive_value:{label}")


def project_core(value: Any) -> tuple[dict, list[str]]:
    if not isinstance(value, dict) or not isinstance(value.get("themes"), dict) or not isinstance(value.get("plugins"), dict):
        raise BackupError("unsupported_core_layout")
    result: dict[str, Any] = {}
    omitted: list[str] = []
    for section, contents in value.items():
        if section not in CORE_FIELDS:
            omitted.append(section)
            continue
        if not isinstance(contents, dict):
            raise BackupError("invalid_core_section_type")
        result[section] = {}
        for key, item in contents.items():
            expected = CORE_FIELDS[section].get(key)
            if expected is None:
                omitted.append(section + "." + key)
                continue
            if type(item) is not expected:
                raise BackupError(f"invalid_core_type:{section}.{key}")
            if section == "network" and item:
                # Public projection must not carry a proxy endpoint/account/credential.
                omitted.append(section + "." + key)
                continue
            check_sensitive({key: item}, "core")
            result[section][key] = item
    enabled = result.get("plugins", {}).get("enabledPlugins")
    active = result.get("themes", {}).get("activeTheme")
    if not isinstance(enabled, list) or any(not isinstance(x, str) or not IDENTIFIER.fullmatch(x) for x in enabled):
        raise BackupError("invalid_enabled_plugins")
    if not isinstance(active, str) or (active and not IDENTIFIER.fullmatch(active)):
        raise BackupError("invalid_active_theme")
    for kind in ("conditions", "themeColors"):
        groups = result.get("themes", {}).get(kind, {})
        for theme, settings in groups.items():
            if not IDENTIFIER.fullmatch(theme) or not isinstance(settings, dict):
                raise BackupError("invalid_theme_settings")
            if any(not isinstance(v, (str, bool, int, float)) for v in settings.values()):
                raise BackupError("unsupported_theme_setting_type")
    return result, sorted(omitted)


def validate_payload(relative: str, data: bytes, *, core_projection: bool = True) -> bytes:
    safe_rel(relative)
    if relative.endswith(".json"):
        value = parse_json(data, relative)
        if not isinstance(value, dict) and not (relative.startswith("themes/") and relative.endswith(("/options.json", "/waifus.json")) and isinstance(value, list)):
            raise BackupError(f"json_object_required:{relative}")
        if relative == "config/config.json" and core_projection:
            value, _ = project_core(value)
        check_sensitive(value, relative)
        return encoded(value)
    try:
        text = data.decode("utf-8-sig")
    except UnicodeError as exc:
        raise BackupError("invalid_css_utf8") from exc
    check_sensitive(text, relative)
    return text.replace("\r\n", "\n").encode("utf-8")


def source_membership(source: Path) -> list[str]:
    members = []
    for group in MANAGED:
        folder = no_links(source / group)
        if not folder.is_dir():
            raise BackupError(f"source_incomplete:{group}")
        if group == "config":
            members.extend(f"config/{name}" for name in ("config.json", "quick.css") if (folder/name).exists())
        else:
            allowed = PLUGIN_FILES if group == "plugins" else THEME_FILES
            for component in folder.iterdir():
                no_links(component)
                if component.is_dir():
                    members.append(group+"/"+component.name+"/")
                    members.extend(f"{group}/{component.name}/{name}" for name in allowed if (component/name).exists())
    return sorted(members)


def read_source(source: Path, *, fallback=None, file_warnings=None) -> tuple[dict[str, bytes], dict]:
    fallback = fallback or {}
    file_warnings = file_warnings if file_warnings is not None else []
    source = no_links(source)
    for directory in MANAGED:
        if not no_links(source / directory).is_dir():
            raise BackupError(f"source_incomplete:{directory}")
    initial_membership = source_membership(source)
    paths = ["config/config.json"]
    if (source / "config/quick.css").exists():
        paths.append("config/quick.css")
    names: dict[str, list[str]] = {}
    for directory, allowed, required in (("plugins", PLUGIN_FILES, "plugin.json"), ("themes", THEME_FILES, "skin.json")):
        names[directory] = []
        for item in sorted((source / directory).iterdir()):
            no_links(item)
            if not item.is_dir():
                continue
            if not IDENTIFIER.fullmatch(item.name) or item.name.endswith((" ", ".")):
                raise BackupError("unsupported_install_directory_name")
            if not (item / required).is_file():
                raise BackupError(f"incomplete_installed_component:{directory}/{item.name}")
            names[directory].append(item.name)
            for filename in allowed:
                relative = f"{directory}/{item.name}/{filename}"
                if (source / relative).exists():
                    paths.append(relative)
    if len(paths) > MAX_FILES:
        raise BackupError("file_count_limit")
    def read_enumerated(rel):
        try:
            return read_bytes(path_for(source, rel))
        except OSError as exc:
            exc.warning_path = source / rel
            exc.enumerated_optional = rel != "config/config.json" and not rel.endswith(("/plugin.json", "/skin.json"))
            warning = file_warning(exc, rel, "source_read", enumerated=exc.enumerated_optional)
            if warning is None or not source.is_dir() or any(not (source / group).is_dir() for group in MANAGED):
                raise
            if rel not in fallback and not exc.enumerated_optional:
                raise
            if warning not in file_warnings:
                file_warnings.append(warning)
            return fallback.get(rel)
    raw = {rel: data for rel in paths if (data := read_enumerated(rel)) is not None}
    if sum(map(len, raw.values())) > MAX_TOTAL:
        raise BackupError("snapshot_size_limit")
    core, omitted = project_core(parse_json(raw["config/config.json"], "core"))
    enabled = core["plugins"]["enabledPlugins"]
    if any(name not in names["plugins"] for name in enabled):
        raise BackupError("enabled_plugin_missing")
    active = core["themes"]["activeTheme"]
    if active and active.lower() != "default" and active not in names["themes"]:
        raise BackupError("active_theme_missing")
    projected = {rel: validate_payload(rel, data) for rel, data in raw.items()}
    # Read again after validation: source mutation or incomplete enumeration is not deletion.
    raw_check: dict[str, bytes] = {}
    for rel in paths:
        data = read_enumerated(rel)
        if data is not None:
            raw_check[rel] = data
    skipped = {w["relative_path"] for w in file_warnings}
    for rel in skipped:
        if rel in raw_check:
            raw[rel] = raw_check[rel]
        else:
            raw.pop(rel, None)
    if raw != raw_check or [p for p in source_membership(source) if p not in skipped] != [p for p in initial_membership if p not in skipped]:
        raise BackupError("source_changed_during_read")
    core, omitted = project_core(parse_json(raw["config/config.json"], "core"))
    projected = {rel: validate_payload(rel, data) for rel, data in raw.items()}
    return projected, {"layout": names, "omitted_core_fields": omitted,
                       "raw_fingerprint": digest(encoded({p: digest(b) for p, b in raw.items()}))}


def managed_files(root: Path) -> dict[str, bytes]:
    files: dict[str, bytes] = {}
    for directory in MANAGED:
        parent = no_links(root / directory)
        if not parent.exists():
            continue
        if not parent.is_dir():
            raise BackupError("managed_directory_not_directory")
        for current, dirs, leaves in os.walk(parent, followlinks=False):
            for name in dirs + leaves:
                no_links(Path(current) / name)
            for name in leaves:
                relative = (Path(current) / name).relative_to(root).as_posix()
                safe_rel(relative)
                files[relative] = read_bytes(root / relative)
                if len(files) > MAX_FILES:
                    raise BackupError("file_count_limit")
    return files


def make_manifest(files: dict[str, bytes], *, generation: str | None = None,
                  versions: dict | None = None, coverage: dict | None = None) -> dict:
    return {"schema": SCHEMA, "tool_version": VERSION,
            "generation": generation or generation_id(), "created_utc": utc(),
            "versions": versions or {}, "coverage": coverage or copy.deepcopy(COVERAGE),
            "files": [{"path": p, "bytes": len(b), "sha256": digest(b),
                       "role": "settings" if p.startswith("config/") else "inventory_only"}
                      for p, b in sorted(files.items())]}


def verify_bundle(root: Path, *, allow_pending: bool = False, protected_missing=()) -> tuple[dict[str, bytes], dict]:
    root = no_links(root)
    if not allow_pending and (root / JOURNAL).exists():
        raise BackupError("pending_transaction")
    manifest_data = read_bytes(root / MANIFEST)
    manifest = parse_json(manifest_data, MANIFEST)
    if not isinstance(manifest, dict) or manifest.get("schema") != SCHEMA or not GENERATION.fullmatch(str(manifest.get("generation", ""))):
        raise BackupError("unsupported_snapshot_manifest")
    coverage = manifest.get("coverage", {})
    for key in ("file_warnings", "replica_warnings"):
        warnings = coverage.get(key, [])
        if not isinstance(warnings, list):
            raise BackupError("invalid_manifest_warnings")
        for warning in warnings:
            if not isinstance(warning, dict) or not isinstance(warning.get("reason"), str):
                raise BackupError("invalid_manifest_warning")
            safe_rel(warning.get("relative_path"))
    entries = manifest.get("files")
    if not isinstance(entries, list) or not entries or len(entries) > MAX_FILES:
        raise BackupError("invalid_manifest_files")
    files = managed_files(root)
    seen: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise BackupError("invalid_manifest_entry")
        p = safe_rel(entry.get("path"))
        if p.casefold() in seen:
            raise BackupError("duplicate_manifest_path")
        seen.add(p.casefold())
        data = files.get(p)
        if data is None and (p in protected_missing or defender_removed(root / p)):
            exc = FileNotFoundError(2, "antivirus_removed", str(root / p))
            exc.winerror = 226
            exc.warning_path = root / p
            raise exc
        if data is None or entry.get("bytes") != len(data) or entry.get("sha256") != digest(data):
            raise BackupError(f"snapshot_hash_mismatch:{p}")
        projected = validate_payload(p, data)
        if p == "config/config.json" and parse_json(projected, p) != parse_json(data, p):
            raise BackupError("bundle_contains_nonpublic_core_fields")
    check_sensitive(manifest, "manifest")
    if len(files) != len(entries) or "config/config.json" not in files:
        raise BackupError("snapshot_file_set_mismatch")
    # Detect publication crossing a read. Official readers never accept a mixed bundle.
    if read_bytes(root / MANIFEST) != manifest_data or (not allow_pending and (root / JOURNAL).exists()):
        raise BackupError("snapshot_changed_during_read")
    return files, manifest


def write_bundle(root: Path, files: dict[str, bytes], manifest: dict) -> None:
    if root.exists():
        raise BackupError("bundle_destination_exists")
    staging = no_links(root.with_name(".building-" + root.name))
    if staging.exists():
        # No final bundle was published; bounded scratch may be discarded only after
        # its owner marker and target are proven. Unmarked directories stay untouched.
        marker = parse_json(read_bytes(staging / "building.json"), "building")
        if marker != {"schema": "millennium.building.v1", "destination": norm(root)}:
            raise BackupError("unowned_bundle_staging")
        remove_owned_tree(staging)
    staging.mkdir(parents=True)
    atomic_json(staging / "building.json", {"schema": "millennium.building.v1", "destination": norm(root)})
    try:
        for directory in MANAGED:
            (staging / directory).mkdir()
        for p, b in files.items():
            atomic_write(path_for(staging, p), b)
        atomic_json(staging / MANIFEST, manifest)
        verify_bundle(staging)
        # Windows can deny a directory rename while a reader holds a child open.
        for delay in (0.025, 0.075, 0.15, None):
            try:
                os.replace(staging, root)
                break
            except PermissionError as exc:
                if delay is None or getattr(exc, "winerror", None) != 5 or root.exists():
                    raise
                time.sleep(delay)
        (root / "building.json").unlink()
    except Exception:
        remove_owned_tree(staging)
        raise


def git_health(root: Path) -> None:
    if not (root / ".git").exists():
        return
    try:
        result = subprocess.run(["git", "-C", str(root), "status", "--porcelain=v1", "-z", "--untracked-files=all"],
                                capture_output=True, timeout=30,
                                env={**os.environ, "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0"},
                                creationflags=0x08000000 if os.name == "nt" else 0)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise BackupError("git_status_unavailable") from exc
    if result.returncode:
        raise BackupError("git_status_failed")


def current_hash(path: Path) -> str | None:
    return digest(read_bytes(path)) if path.exists() else None


def finalize_restore_record(root: Path, journal: dict) -> None:
    identifier = journal.get("restore_record")
    if identifier is None:
        return
    if journal.get("purpose") != "restore" or not GENERATION.fullmatch(str(identifier)):
        raise BackupError("invalid_restore_transaction_record")
    state = journal.get("final_restore_status")
    if state not in ("complete", "rolled_back", "aborted"):
        raise BackupError("invalid_restore_final_status")
    path = no_links(root / ".millennium-restore-history" / identifier / "rollback.json")
    record = parse_json(read_bytes(path), "rollback")
    if record.get("schema") != "millennium.restore-rollback.v2" or record.get("target") != norm(root):
        raise BackupError("restore_record_binding_mismatch")
    record["status"] = state
    atomic_json(path, record)


def recover_transaction(root: Path, *, rollback_committed: bool = False) -> str:
    journal_root = no_links(root / JOURNAL)
    if not journal_root.exists():
        return "not_needed"
    if not (journal_root / "journal.json").exists() and not list(journal_root.iterdir()):
        journal_root.rmdir()
        return "discarded_empty_preparation"
    journal = parse_json(read_bytes(journal_root / "journal.json"), "transaction")
    if journal.get("schema") != "millennium.transaction.v1" or journal.get("target") != norm(root):
        raise BackupError("transaction_binding_mismatch")
    if journal.get("purpose") == "restore":
        assert_steam_stopped(root)
    if journal.get("status") == "preparing":
        if any(current_hash(path_for(root, e["path"], manifest=True)) != e["before"] for e in journal["entries"]):
            raise BackupError("preparing_transaction_target_changed")
        if journal.get("purpose") == "restore":
            journal["final_restore_status"] = "complete" if journal.get("final_restore_status") == "rolled_back" else "aborted"
            finalize_restore_record(root, journal)
        remove_owned_tree(journal_root)
        return "discarded_preparation"
    if journal.get("status") == "committed" and not rollback_committed:
        for entry in journal["entries"]:
            if current_hash(path_for(root, entry["path"], manifest=True)) != entry["after"]:
                raise BackupError("committed_transaction_changed")
        finalize_restore_record(root, journal)
        remove_owned_tree(journal_root)
        return "finalized"
    # First check ALL paths; never clobber edits made after the interrupted operation.
    for entry in journal["entries"]:
        p = safe_rel(entry["path"], manifest=True)
        live = path_for(root, p, manifest=True)
        current = current_hash(live)
        removed_by_antivirus = current is None and defender_removed(live)
        if current not in (entry["before"], entry["after"]) and not removed_by_antivirus:
            raise BackupError(f"transaction_recovery_conflict:{p}")
        if entry["before"] is not None and current_hash(path_for(journal_root / "before", p, manifest=True)) != entry["before"]:
            raise BackupError("transaction_preimage_corrupt")
    for entry in reversed(journal["entries"]):
        p = entry["path"]
        target = path_for(root, p, manifest=True)
        if entry["before"] is None:
            if target.exists():
                target.unlink()
        else:
            atomic_write(target, read_bytes(path_for(journal_root / "before", p, manifest=True)))
    if journal.get("purpose") == "restore":
        journal["final_restore_status"] = "complete" if journal.get("final_restore_status") == "rolled_back" else "aborted"
        finalize_restore_record(root, journal)
    remove_owned_tree(journal_root)
    return "rolled_back"


def transact(root: Path, writes: dict[str, bytes | None], *, before: dict[str, str | None],
             fault: Callable[[int], None] | None = None, purpose: str = "snapshot",
             restore_record: str | None = None, final_restore_status: str = "complete") -> None:
    """Recoverable multi-file publication, not a claim of filesystem-wide atomicity.

    Call while holding writer_lock(root). Every preimage is durable before changes.
    The callback is an in-process fault-injection seam, never exposed by the CLI.
    """
    if (root / JOURNAL).exists():
        raise BackupError("pending_transaction")
    if set(before) != set(writes):
        raise BackupError("transaction_precondition_missing")
    for p, expected in before.items():
        if current_hash(path_for(root, p, manifest=True)) != expected:
            raise BackupError("destination_changed_before_write")
    journal_root = root / JOURNAL
    journal_root.mkdir()
    entries = [{"path": p, "before": before[p], "after": digest(b) if b is not None else None}
               for p, b in writes.items()]
    journal = {"schema": "millennium.transaction.v1", "target": norm(root), "purpose": purpose,
               "status": "preparing", "entries": entries,
               "restore_record": restore_record, "final_restore_status": final_restore_status}
    atomic_json(journal_root / "journal.json", journal)
    try:
        for p, b in writes.items():
            old = path_for(root, p, manifest=True)
            if before[p] is not None:
                atomic_write(path_for(journal_root / "before", p, manifest=True), read_bytes(old))
            if b is not None:
                atomic_write(path_for(journal_root / "after", p, manifest=True), b)
        journal["status"] = "prepared"
        atomic_json(journal_root / "journal.json", journal)
    except Exception:
        remove_owned_tree(journal_root)  # No target mutation has begun.
        raise
    try:
        for index, entry in enumerate(entries):
            p = entry["path"]
            target = path_for(root, p, manifest=True)
            if current_hash(target) != entry["before"]:
                raise BackupError("destination_changed_during_write")
            if entry["after"] is None:
                if target.exists():
                    target.unlink()
            else:
                atomic_write(target, read_bytes(path_for(journal_root / "after", p, manifest=True)))
            if fault:
                fault(index)
        for entry in entries:
            target = path_for(root, entry["path"], manifest=True)
            observed = current_hash(target)
            if observed is None and entry["after"] is not None and defender_removed(target):
                exc = FileNotFoundError(2, "antivirus_removed", str(target))
                exc.winerror = 226
                exc.warning_path = target
                raise exc
            if observed != entry["after"]:
                raise BackupError("publication_readback_failed")
        journal["status"] = "committed"
        atomic_json(journal_root / "journal.json", journal)
    except Exception:
        recover_transaction(root, rollback_committed=True)
        raise
    finalize_restore_record(root, journal)
    remove_owned_tree(journal_root)


def publish(root: Path, files: dict[str, bytes], manifest: dict,
            before_files: dict[str, bytes], *, fault=None) -> None:
    writes: dict[str, bytes | None] = {p: files.get(p) for p in sorted(set(files) | set(before_files))
                                     if files.get(p) != before_files.get(p)}
    writes[MANIFEST] = encoded(manifest)  # Completion marker always last.
    before = {p: digest(before_files[p]) if p in before_files else None for p in writes if p != MANIFEST}
    before[MANIFEST] = current_hash(root / MANIFEST)
    transact(root, writes, before=before, fault=fault)
    verify_bundle(root)


def parse_vdf(text: str) -> dict:
    # KeyValues text only. Unsupported directives, duplicates and malformed data
    # fall back to a byte summary. Never follow includes or read other files.
    token = re.compile(r'\s+|//[^\n]*|"(?:\\.|[^"\\])*"|[{}]|[^\s{}"]+')
    stack, key, pos = [{}], None, 0
    for match in token.finditer(text):
        if match.start() != pos:
            raise ValueError
        pos = match.end()
        word = match[0]
        if word.isspace() or word.startswith("//"):
            continue
        if word == "}":
            if len(stack) == 1 or key is not None:
                raise ValueError
            stack.pop()
        elif word == "{":
            if key is None or len(stack) >= 64:
                raise ValueError
            stack[-1][key] = child = {}
            stack.append(child)
            key = None
        else:
            word = word[1:-1] if word.startswith('"') else word
            if key is None:
                if word in stack[-1] or word.startswith("#"):
                    raise ValueError
                key = word
            else:
                stack[-1][key], key = word, None
    if pos != len(text) or len(stack) != 1 or key is not None:
        raise ValueError
    return stack[0]


def summary_fields(path: str, data: bytes):
    suffix = PurePosixPath(path).suffix.lower()
    if suffix == ".json":
        return parse_json(data, path)
    text = data.decode("utf-8-sig")
    if "\0" in text:
        raise ValueError
    if suffix == ".vdf":
        return parse_vdf(text)
    if suffix == ".ini":
        parser = configparser.ConfigParser(interpolation=None)
        parser.optionxform = str
        parser.read_string("[DEFAULT]\n" + text)
        return {s: dict(parser[s]) for s in parser if parser[s]}
    if suffix == ".css":
        # Compare declaration names, never echo selectors, URLs or values.
        fields = {}
        # A quoted value can itself contain "; name: ...". Keep it opaque.
        text = re.sub(r"""("(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')|/\*.*?\*/""",
                      lambda m: digest(m[1].encode()) if m[1] else "", text, flags=re.S)
        for name, value in re.findall(r"(?:[{;])\s*([\w-]+)\s*:\s*([^;{}]*)", text):
            fields.setdefault(name, []).append(value.strip())
        return {name: tuple(values) for name, values in fields.items()}
    raise ValueError


def public_label(name: str) -> str:
    if any(name in keys for keys in CORE_FIELDS.values()) and not SENSITIVE_KEY.search(name):
        return name
    if (not re.fullmatch(r"[\w .()'-]{1,64}", name) or SENSITIVE_TEXT.search(name)
            or re.search(r"pass.?word|passwd|secret|token|api.?key|auth(?!ors?$)|cookie|account|user.?name|"
                         r"steam.?id|credential|private.?key|session|登录|密码|账号|\d{7,}|[a-z0-9]{32,}|"
                         r"^(users?|login|email|pwd|credentials?)$", name, re.I)):
        return "（已隐藏）"
    return name


def field_changes(old, new, keys=()):
    if type(old) is type(new) and not isinstance(old, (list, dict)) and old == new:
        return
    label = ".".join(keys) or "内容"
    if keys and keys[-1] == "（已隐藏）":
        if old != new:
            yield "修改 " + label
    elif isinstance(old, dict) and isinstance(new, dict):
        for key in sorted(old.keys() | new.keys()):
            path = (*keys, public_label(key))
            if key in old and key in new:
                yield from field_changes(old[key], new[key], path)
            else:
                yield ("新增 " if key in new else "删除 ") + ".".join(path)
    elif isinstance(old, list) and isinstance(new, list):
        if keys == ("plugins", "enabledPlugins") and all(isinstance(x, str) for x in old + new):
            before, after = set(old), set(new)
            for name in sorted(after - before):
                yield "启用插件 " + public_label(name)
            for name in sorted(before - after):
                yield "停用插件 " + public_label(name)
            if before == after and old != new:
                yield "修改插件顺序或重复项"
        else:
            for i, (a, b) in enumerate(zip(old, new)):
                yield from field_changes(a, b, (*keys, str(i)))
            if len(old) != len(new):
                yield f"{label} 项数 {len(old)} → {len(new)}"
    elif keys == ("themes", "activeTheme") and isinstance(old, str) and isinstance(new, str):
        yield f"切换主题 {public_label(old) if old else '默认'} → {public_label(new) if new else '默认'}"
    elif isinstance(old, bool) and isinstance(new, bool):
        yield ("开启 " if new else "关闭 ") + label
    else:
        yield "修改 " + label


def change_detail(path: str, old: bytes | None, new: bytes | None) -> str:
    if old == new:
        return ""
    def stamp(data):
        return "无" if data is None else f"{len(data)} 字节 SHA-256 {digest(data)[:12]}"
    if old is not None and new is not None:
        try:
            parts = []
            for part in field_changes(summary_fields(path, old), summary_fields(path, new)):
                if len(parts) == 8 or len("；".join([*parts, part])) > 237:
                    return "；".join(parts) + "；…" if parts else part[:237] + "…"
                parts.append(part)
            if parts:
                return "；".join(parts)
        except (BackupError, ValueError, configparser.Error, RecursionError):
            pass
    action = "新增文件 " if old is None else "删除文件 " if new is None else ""
    return f"{action}{stamp(old)} → {stamp(new)}"


def change_summaries(before, after):
    result = {}
    for path in sorted(before.keys() | after.keys()):
        if before.get(path) != after.get(path):
            result[path] = change_detail(path, before.get(path), after.get(path))
            if len(result) == 12:
                break
    return result


class SnapshotStore:
    def __init__(self, source: Path, destination: Path, runtime: Path | None = None):
        self.source, self.destination = no_links(source), no_links(destination)
        self.runtime = no_links(runtime or self.destination / "runtime")
        if overlap(self.source, self.destination) or overlap(self.source, self.runtime):
            raise BackupError("source_destination_runtime_overlap")
        # Runtime may be exactly destination/runtime; otherwise it must be disjoint.
        if overlap(self.destination, self.runtime) and norm(self.runtime) != norm(self.destination / "runtime"):
            raise BackupError("unsafe_runtime_location")
        if self.destination == self.destination.parent or self.runtime == self.runtime.parent:
            raise BackupError("volume_root_not_allowed")

    def receipt(self, status: str, **extra) -> dict:
        value = {"schema": "millennium.run.v2", "status": status, "attempt_utc": utc(),
                 "source": str(self.source), "destination": str(self.destination), **extra}
        atomic_json(self.runtime / "last-run.json", value)
        return value

    def snapshot(self, *, adopt_existing: bool = False, keep: int = 4, versions: dict | None = None,
                 fault=None) -> dict:
        return self._snapshot(adopt_existing=adopt_existing, keep=keep, versions=versions, fault=fault)

    def _snapshot(self, *, adopt_existing=False, keep=4, versions=None, fault=None):
        if not 2 <= keep <= 32:
            raise BackupError("retention_must_be_between_2_and_32")
        # Check source BEFORE creating destination/lock/runtime: missing is not empty.
        fallback = {}
        if (self.destination / MANIFEST).is_file() and not (self.destination / JOURNAL).exists():
            try:
                fallback = verify_bundle(self.destination)[0]
            except BackupError:
                pass  # The locked destination validation below still rejects corruption.
        file_warnings = []
        try:
            files, observation = read_source(self.source, fallback=fallback, file_warnings=file_warnings)
        except Exception as exc:
            binding_path = self.runtime / "binding.json"
            if binding_path.exists():
                identity = parse_json(read_bytes(binding_path), "binding")
                if identity.get("source") == norm(self.source) and identity.get("destination") == norm(self.destination):
                    self.receipt("failed", reason=str(exc) if isinstance(exc, BackupError) else type(exc).__name__)
            raise
        with writer_lock(self.destination):
            self.runtime.mkdir(parents=True, exist_ok=True)
            binding = self.runtime / "binding.json"
            identity = {"schema": "millennium.binding.v1", "source": norm(self.source), "destination": norm(self.destination)}
            if binding.exists() and parse_json(read_bytes(binding), "binding") != identity:
                raise BackupError("runtime_bound_to_other_pair")
            atomic_json(binding, identity)
            try:
                recovered = recover_transaction(self.destination)
                git_health(self.destination)
                previous = managed_files(self.destination)
                if (self.destination / MANIFEST).exists():
                    verified, previous_manifest = verify_bundle(self.destination)
                    if verified != previous:
                        raise BackupError("destination_changed_during_read")
                elif previous:
                    if not adopt_existing:
                        raise BackupError("legacy_snapshot_requires_explicit_adoption")
                    for p, b in previous.items():
                        projected = validate_payload(p, b)
                        if p == "config/config.json" and parse_json(projected, p) != parse_json(b, p):
                            raise BackupError("legacy_contains_nonpublic_core_fields")
                    previous_manifest = make_manifest(previous, coverage={**COVERAGE, "legacy_adopted": True})
                    old_bundle = self.runtime / "snapshots" / previous_manifest["generation"]
                    write_bundle(old_bundle, previous, previous_manifest)
                    publish(self.destination, previous, previous_manifest, previous)
                else:
                    previous_manifest = None
                if previous_manifest:
                    old_bundle = self.runtime / "snapshots" / previous_manifest["generation"]
                    if not old_bundle.exists():
                        write_bundle(old_bundle, previous, previous_manifest)
                files_check, check = read_source(self.source, fallback=fallback, file_warnings=file_warnings)
                if files_check != files or check != observation:
                    raise BackupError("source_changed_during_collection")
                skipped = {w["relative_path"] for w in file_warnings}
                if file_warnings:
                    # Only a fully readable scan can confirm deletions. Keep saving
                    # files that were read, without claiming retained paths as new.
                    for rel in sorted(previous.keys() - files.keys() - skipped):
                        file_warnings.append({"relative_path": rel, "reason": "deletion_unconfirmed",
                                              "stage": "source_scan", "error_code": None})
                        skipped.add(rel)
                    files = previous | files
                    if sum(map(len, files.values())) > MAX_TOTAL:
                        raise BackupError("snapshot_size_limit")
                # Equal bytes can be freshly confirmed or retained from an older scan.
                coverage = {**copy.deepcopy(COVERAGE), "omitted_core_fields": observation["omitted_core_fields"],
                            "file_warnings": file_warnings}
                if (previous_manifest and files == previous and previous_manifest.get("versions", {}) == (versions or {})
                        and previous_manifest.get("coverage") == coverage):
                    bundle = self.runtime / "snapshots" / previous_manifest["generation"]
                    if not bundle.exists():
                        write_bundle(bundle, previous, previous_manifest)
                    else:
                        verify_bundle(bundle)
                    manifest = previous_manifest
                    outcome = "unchanged"
                else:
                    manifest = make_manifest(files, versions=versions, coverage=coverage)
                    bundle = self.runtime / "snapshots" / manifest["generation"]
                    write_bundle(bundle, files, manifest)
                    publish(self.destination, files, manifest, previous, fault=fault)
                    outcome = "complete"
                pointer = {"schema": "millennium.current.v2", "generation": manifest["generation"],
                           "manifest_sha256": digest(read_bytes(bundle / MANIFEST)), "verified_utc": utc()}
                atomic_json(self.runtime / "current.json", pointer)
                state_path = self.runtime / "snapshot-state.json"
                success = pointer["verified_utc"]
                if file_warnings:
                    success = None
                    if previous_manifest and state_path.is_file():
                        prior = parse_json(read_bytes(state_path), "snapshot-state")
                        if prior.get("manifest_sha256") == digest(encoded(previous_manifest)):
                            coverage = previous_manifest.get("coverage", {})
                            success = prior.get("lastCompleteUtc")
                            if "file_warnings" in coverage and not bundle_warnings(coverage):
                                success = prior.get("lastSnapshotUtc")
                # Compatibility projection for old human/owner references, now hash-bound.
                atomic_json(state_path, {"schema": "millennium.snapshot-state.v2", "lastCompleteUtc": success,
                    "lastSnapshotUtc": pointer["verified_utc"], "sourceRoot": str(self.source),
                    "destinationRoot": str(self.destination), "copiedFiles": len(files.keys() - skipped),
                    "generation": manifest["generation"], "manifest_sha256": pointer["manifest_sha256"]})
                self.prune(keep, manifest["generation"], partial=bool(file_warnings))
                result = self.receipt("complete" if file_warnings else outcome,
                                    generation=manifest["generation"], verified_files=len(files),
                                    recovered=recovered, omitted_core_fields=observation["omitted_core_fields"],
                                    file_warnings=file_warnings, current_data_copied=not bool(file_warnings),
                                    updated_files=[p for p in files if p not in skipped],
                                    verification_scope="current_files_with_previous_same_path_fallback" if file_warnings else "complete_current_generation")
                # Only this invocation reports the delta. Persisting it in last_run
                # would repeat stale changes on every subsequent healthy Status.
                if previous_manifest and not file_warnings and previous != files:
                    result["change_summary"] = change_summaries(previous, files)
                return result
            except Exception as exc:
                self.receipt("failed", reason=str(exc) if isinstance(exc, BackupError) else type(exc).__name__)
                raise

    def prune(self, keep: int, current: str, *, partial: bool = False) -> None:
        history = self.runtime / "snapshots"
        items = sorted((p for p in history.iterdir() if GENERATION.fullmatch(p.name) and p.is_dir()),
                       key=lambda p: p.stat().st_mtime_ns, reverse=True) if history.exists() else []
        survivors = {current}
        if partial and (anchor := recovery_anchor(history)):
            survivors.add(anchor["generation"])
        for item in items:
            if len(survivors) < keep:
                survivors.add(item.name)
            elif item.name not in survivors:
                verify_bundle(item)
                remove_owned_tree(item)

    def status(self) -> dict:
        # Strict zero-write: not even mkdir/lock/receipt updates.
        value = {"schema": "millennium.status.v2", "write_mode": "zero_write", "status": "healthy"}
        try:
            files, manifest = verify_bundle(self.destination)
            value.update(generation=manifest["generation"], verified_files=len(files), coverage=manifest["coverage"])
            file_warnings = []
            source_files, observation = read_source(self.source, file_warnings=file_warnings)
            changes = None if file_warnings else [{"path": p, "change": "added" if p not in files else "deleted" if p not in source_files else "modified"}
                       for p in sorted(set(files) | set(source_files)) if files.get(p) != source_files.get(p)]
            value.update(changes=changes, omitted_core_fields=observation["omitted_core_fields"])
            if changes:
                value["status"] = "source_changed"
                value["change_summary"] = change_summaries(files, source_files)
            if bundle_warnings(manifest["coverage"]):
                value.update(status="needs_attention", reason="snapshot_incomplete")
            if file_warnings:
                value.update(status="needs_attention", reason="source_optional_files_unreadable", file_warnings=file_warnings)
        except (BackupError, OSError) as exc:
            value.update(status="needs_attention", reason=str(exc) if isinstance(exc, BackupError) else type(exc).__name__)
        binding_path = self.runtime / "binding.json"
        if binding_path.exists():
            binding = parse_json(read_bytes(binding_path), "binding")
            if binding.get("source") != norm(self.source) or binding.get("destination") != norm(self.destination):
                value.update(status="needs_attention", reason="runtime_binding_mismatch")
                return value
        if (self.runtime / "last-run.json").exists():
            value["last_run"] = parse_json(read_bytes(self.runtime / "last-run.json"), "last-run")
            if value["last_run"].get("status") == "failed":
                value["status"] = "needs_attention"
        state_path = self.runtime / "snapshot-state.json"
        if state_path.exists():
            state = parse_json(read_bytes(state_path), "snapshot-state")
            if state.get("schema") == "millennium.snapshot-state.v2" and (state.get("generation") != value.get("generation") or state.get("manifest_sha256") != current_hash(self.destination / MANIFEST)):
                value.update(status="needs_attention", reason="state_manifest_mismatch")
            stamp = state.get("lastCompleteUtc", None if bundle_warnings(value.get("coverage", {})) else state["lastSnapshotUtc"])
            if not stamp:
                return value
            last = dt.datetime.fromisoformat(stamp.replace("Z", "+00:00"))
            age = (dt.datetime.now(dt.timezone.utc) - last).total_seconds() / 3600
            value["last_success_utc"] = stamp
            value["age_hours"] = round(age, 2)
            if age < -1:
                value["status"] = "needs_attention"
                value["freshness"] = "clock_anomaly"
        return value


def bundle_warnings(coverage: dict) -> list:
    return coverage.get("file_warnings", []) + coverage.get("replica_warnings", [])


def recovery_anchor(history: Path) -> dict | None:
    """Prefer the newest fully captured generation, then a verified legacy bundle."""
    if not no_links(history).is_dir():
        return None
    candidates = []
    for item in history.iterdir():
        if not GENERATION.fullmatch(item.name) or not item.is_dir():
            continue
        manifest = verify_bundle(item)[1]
        if manifest["generation"] != item.name:
            raise BackupError("history_generation_mismatch")
        if not bundle_warnings(manifest.get("coverage", {})):
            candidates.append(manifest)
    return max(candidates, key=lambda m: ("file_warnings" in m.get("coverage", {}), m["created_utc"]), default=None)


def replicate(bundle_root: Path, target: Path, runtime: Path | None = None) -> dict:
    with defender_attempt():
        return _replicate_with_warnings(bundle_root, target, runtime)


def _replicate_with_warnings(bundle_root: Path, target: Path, runtime: Path | None = None) -> dict:
    try:
        return _replicate(bundle_root, target, runtime)
    except OSError as exc:
        path = getattr(exc, "warning_path", None)
        if path is None:
            raise
        root = target if Path(path).is_relative_to(target) else bundle_root
        if not Path(path).is_relative_to(root):
            raise
        warning = file_warning(exc, Path(path).relative_to(root), "replica_copy")
        if Path(path).is_relative_to(root / "history"):
            warning = _replica_warning(exc, root, "history_copy")
        if warning is None:
            raise
        # Transactions retain durable preimages; never label blocked bytes verified.
        result = {"schema": "millennium.replica.v2", "status": "complete", "file_warnings": [warning],
                  "current_data_copied": False, "verification_scope": "retained_recoverable_state",
                  "destination": str(target), "retry_required": True}
        atomic_json(target / "replica-receipt.json", result)
        return result


def _replicate(bundle_root: Path, target: Path, runtime: Path | None = None) -> dict:
    """Export the verified public bundle; never copy arbitrary runtime/private files."""
    bundle_root, target = no_links(bundle_root), no_links(target)
    if overlap(bundle_root, target) or target == target.parent:
        raise BackupError("unsafe_replica_target")
    files, manifest = verify_bundle(bundle_root)
    source_generation = manifest["generation"]
    coverage = manifest.get("coverage", {})
    inherited = bundle_warnings(coverage)
    file_warnings = []
    with writer_lock(target):
        recover_transaction(target)
        previous = None
        if (target / MANIFEST).exists():
            existing, previous = verify_bundle(target, protected_missing=_unresolved_replica_paths(target))
        elif existing := managed_files(target):
            raise BackupError("unowned_replica_destination")
        source_runtime = no_links(runtime or bundle_root / "runtime")
        if runtime is not None:
            binding = parse_json(read_bytes(source_runtime / "binding.json"), "binding")
            if binding.get("destination") != norm(bundle_root):
                raise BackupError("replica_runtime_binding_mismatch")
        source_history = no_links(source_runtime / "snapshots")
        if runtime is None and (bundle_root / "replica-receipt.json").is_file():
            receipt = parse_json(read_bytes(bundle_root / "replica-receipt.json"), "replica")
            if receipt.get("schema") != "millennium.replica.v2" or receipt.get("status") != "complete" or receipt.get("generation") != manifest["generation"] or receipt.get("manifest_sha256") != current_hash(bundle_root / MANIFEST):
                raise BackupError("source_replica_receipt_mismatch")
            source_history = no_links(bundle_root / "history")
            # A history transfer can fail without changing the current projection.
            inherited.extend(w for w in receipt.get("file_warnings", []) if w not in inherited)
        wanted = {manifest["generation"]: (files, manifest)}
        if source_history.exists():
            candidates = sorted((x for x in source_history.iterdir() if GENERATION.fullmatch(x.name) and x.is_dir()),
                                key=lambda p: p.stat().st_mtime_ns, reverse=True)[:32]
            for item in candidates:
                saved = verify_bundle(item)
                if saved[1]["generation"] != item.name:
                    raise BackupError("history_generation_mismatch")
                wanted[item.name] = saved
        history = no_links(target / "history")
        for name, (history_files, history_manifest) in wanted.items():
            saved = history / name
            if saved.exists():
                saved_files, saved_manifest = verify_bundle(saved)
                if saved_files != history_files or saved_manifest != history_manifest:
                    raise BackupError("replica_history_conflict")
            else:
                try:
                    write_bundle(saved, history_files, history_manifest)
                except OSError as exc:
                    warning = _replica_warning(exc, target, "history_copy")
                    if warning is None:
                        raise
                    file_warnings.append(warning)
                    # An interrupted historical bundle is not advertised as verified.
        for attempt in range(len(files) + 1):
            # A prior history copy may have failed even though the root was complete.
            if previous and (file_warnings or inherited) and not bundle_warnings(previous.get("coverage", {})):
                old = history / previous["generation"]
                if not old.exists():
                    write_bundle(old, existing, previous)
            try:
                publish(target, files, manifest, existing)
                break
            except OSError as exc:
                warning = _replica_warning(exc, target, "current_copy")
                if warning is None:
                    raise
                rel = warning["relative_path"]
                if rel not in files or any(w["relative_path"] == rel and w["stage"] == "current_copy" for w in file_warnings):
                    raise  # A blocked rollback/preimage is not safe to skip.
                if rel not in existing and rel == "config/config.json":
                    raise  # No valid core projection can be fabricated on first capture.
                file_warnings.append(warning)
                files = dict(files)
                if rel in existing:
                    files[rel] = existing[rel]
                else:
                    files.pop(rel, None)
                prior = coverage.get("replica_warnings", [])
                if warning not in prior:
                    coverage = {**coverage, "replica_warnings": prior + [warning]}
                manifest = make_manifest(files, versions=manifest.get("versions"), coverage=coverage)
        else:
            raise BackupError("replica_retry_limit")
        verified_files, verified_manifest = verify_bundle(target)
        if verified_files != files or verified_manifest != manifest:
            raise BackupError("replica_projection_readback_failed")
        file_warnings.extend(w for w in inherited if w not in file_warnings)
        retained = set(wanted)
        if file_warnings and (anchor := recovery_anchor(history)):
            retained.add(anchor["generation"])
        for item in history.iterdir():
            if GENERATION.fullmatch(item.name) and item.name not in retained:
                verify_bundle(item)
                remove_owned_tree(item)
        retained_count = sum((history / name).is_dir() for name in retained)
        current = not file_warnings
        scope = "complete_current_generation" if current else "current_files_with_previous_same_path_fallback"
        if current and "file_warnings" not in coverage:
            current, scope = None, "source_coverage_unknown"
        receipt = {"schema": "millennium.replica.v2", "status": "complete", "completed_utc": utc(),
                   "generation": manifest["generation"], "verified_files": len(files), "retained_generations": retained_count,
                   "manifest_sha256": digest(read_bytes(target / MANIFEST)), "destination": str(target),
                   "source_generation": source_generation, "file_warnings": file_warnings,
                   "current_data_copied": current, "verification_scope": scope}
        atomic_json(target / "replica-receipt.json", receipt)
        return receipt


def _replica_warning(exc, target, stage):
    path = getattr(exc, "warning_path", None)
    if path is None or not Path(path).is_relative_to(target):
        return None
    parts = Path(path).relative_to(target).parts
    # Staging/transaction prefixes are implementation details, not payload paths.
    index = next((i for i, part in enumerate(parts) if part in MANAGED), None)
    if index is None:
        return None
    return file_warning(exc, Path(*parts[index:]).as_posix(), stage)


def _unresolved_replica_paths(target):
    """Prior unresolved warnings protect only the initial pre-copy observation."""
    path = target / "replica-receipt.json"
    if not path.is_file():
        return set()
    receipt = parse_json(read_bytes(path), "replica-receipt")
    if (receipt.get("status") != "complete" or receipt.get("retry_required") is not True
            or receipt.get("verification_scope") != "retained_recoverable_state"):
        return set()
    return {safe_rel(w["relative_path"]) for w in receipt.get("file_warnings", [])
            if w.get("reason") == "antivirus_removed" and w.get("stage") != "history_copy"}


def assert_steam_stopped(target: Path | None = None) -> None:
    if target is not None and not no_links(target.parent / "steam.exe").is_file():
        return
    if os.name != "nt":
        return
    try:
        result = subprocess.run(["tasklist.exe", "/FI", "IMAGENAME eq steam.exe", "/FO", "CSV", "/NH"],
                                capture_output=True, timeout=15, creationflags=0x08000000)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise BackupError("steam_process_status_unknown") from exc
    if result.returncode or b'"steam.exe"' in result.stdout.lower():
        raise BackupError("steam_must_be_closed_or_status_unknown")


def resource_references(value: Any) -> list[str]:
    result: list[str] = []
    if isinstance(value, dict):
        for key, item in value.items():
            if key.lower() == "src":
                candidates = [item] if isinstance(item, str) else item if isinstance(item, list) else []
                result.extend(x for x in candidates if isinstance(x, str))
            else:
                result.extend(resource_references(item))
    elif isinstance(value, list):
        for item in value:
            result.extend(resource_references(item))
    return result


def deep_merge(base: dict, overlay: dict) -> dict:
    result = copy.deepcopy(base)
    for k, v in overlay.items():
        result[k] = deep_merge(result[k], v) if isinstance(v, dict) and isinstance(result.get(k), dict) else copy.deepcopy(v)
    return result


def restore_plan(bundle: Path, target: Path) -> tuple[dict, dict[str, bytes]]:
    bundle, target = no_links(bundle), no_links(target)
    if overlap(bundle, target):
        raise BackupError("restore_roots_overlap")
    files, manifest = verify_bundle(bundle)
    if (target / JOURNAL).exists():
        raise BackupError("pending_transaction")
    core, _ = project_core(parse_json(files["config/config.json"], "core"))
    current = parse_json(read_bytes(path_for(target, "config/config.json")), "target-core")
    if not isinstance(current, dict):
        raise BackupError("target_config_object_required")
    project_core(current)  # Detect incompatible known target types before merging.
    blockers, warnings = [], []
    # Require every enabled component and the active theme to have the same captured
    # manifest/definition bytes. This is a narrow compatibility proof, not UI proof.
    checks = [("plugins", p, PLUGIN_FILES) for p in core["plugins"]["enabledPlugins"]]
    active = core["themes"]["activeTheme"]
    theme_names = set(core["themes"].get("conditions", {})) | set(core["themes"].get("themeColors", {}))
    if active and active.lower() != "default":
        theme_names.add(active)
    checks.extend(("themes", name, THEME_FILES) for name in sorted(theme_names))
    for group, name, filenames in checks:
        required = f"{group}/{name}/" + ("plugin.json" if group == "plugins" else "skin.json")
        if required not in files:
            blockers.append("missing_snapshot_component:" + required)
        for filename in filenames:
            rel = f"{group}/{name}/{filename}"
            if filename == "install-state.json":
                continue
            if rel in files:
                live = path_for(target, rel)
                if not live.is_file():
                    blockers.append("missing_component_file:" + rel)
                elif validate_payload(rel, read_bytes(live)) != validate_payload(rel, files[rel]):
                    blockers.append("component_version_mismatch:" + rel)
            elif rel != required and path_for(target, rel).exists():
                # Updates can add definitions or revision metadata without changing
                # skin.json or plugin.json. Installation state is excluded above.
                blockers.append("component_version_mismatch:" + rel)
        if group == "themes":
            skin_rel = f"themes/{name}/skin.json"
            if skin_rel in files:
                for ref in resource_references(parse_json(files[skin_rel], skin_rel)):
                    # Resource paths are never copied or executed; check bounded local
                    # existence. Absolute/escaping/remote references need manual review.
                    rel = PurePosixPath(ref.replace("\\", "/"))
                    if rel.is_absolute() or ".." in rel.parts or ":" in ref:
                        blockers.append("unsupported_resource_reference:" + name)
                    elif not no_links(target / group / name / Path(str(rel))).is_file():
                        blockers.append("missing_theme_resource:" + name + "/" + str(rel))
    # Network is deliberately not restored from the public projection (including empty
    # values); preserve target proxy/credentials. Unknown target fields survive merging.
    core.pop("network", None)
    writes = {"config/config.json": encoded(deep_merge(current, core))}
    if "config/quick.css" in files:
        writes["config/quick.css"] = files["config/quick.css"]
    warnings += ["plugin_private_settings_not_restored", "component_program_assets_must_be_installed", "steam_ui_acceptance_separate"]
    coverage = manifest.get("coverage", {})
    if coverage.get("omitted_core_fields"):
        warnings.append("unsupported_core_fields_omitted")
    if "file_warnings" not in coverage:
        warnings.append("source_coverage_unknown")
    for warning in bundle_warnings(coverage):
        rel = warning["relative_path"]
        kind = "snapshot_file_may_be_previous" if rel in files else "snapshot_file_not_captured"
        warnings.append(f"{kind}:{rel}:{warning['reason']}")
    plan = {"schema": "millennium.restore-plan.v2", "write_mode": "zero_write", "status": "blocked" if blockers else "ready",
            "generation": manifest["generation"], "target": str(target), "blockers": sorted(set(blockers)), "warnings": warnings,
            "files": [{"path": p, "before": current_hash(path_for(target, p)), "after": digest(b)} for p, b in writes.items()],
            "inventory_files_written": False}
    plan["plan_sha256"] = digest(encoded(plan))
    return plan, writes


def prune_restore_history(target: Path, current: str) -> dict:
    """Best-effort retention after a committed restore; never hide its rollback ID.

    Incomplete/unreadable records are preserved for inspection. The new restore is
    pinned even when an older directory has a newer timestamp. Caller holds lock.
    """
    result = {"status": "complete", "pruned_records": 0, "issues": []}
    try:
        history = no_links(target / ".millennium-restore-history")
        completed = []
        for item in history.iterdir():
            if not GENERATION.fullmatch(item.name):
                continue
            try:
                no_links(item)
                candidate = parse_json(read_bytes(item / "rollback.json"), "rollback")
                if (not isinstance(candidate, dict) or
                        candidate.get("schema") != "millennium.restore-rollback.v2" or
                        candidate.get("id") != item.name or candidate.get("target") != norm(target)):
                    raise BackupError("invalid_restore_history_record")
                if candidate.get("status") not in ("complete", "rolled_back", "aborted"):
                    raise BackupError("incomplete_restore_history_record")
                if item.name != current:
                    completed.append((item.stat().st_mtime_ns, item.name, item))
            except (BackupError, OSError) as exc:
                result["issues"].append({"record": item.name,
                    "reason": str(exc) if isinstance(exc, BackupError) else type(exc).__name__})
        # Four completed records in total: current plus three predecessors.
        for _, name, item in sorted(completed, reverse=True)[3:]:
            try:
                remove_owned_tree(item)
                result["pruned_records"] += 1
            except (BackupError, OSError) as exc:
                result["issues"].append({"record": name, "reason": "cleanup_" + type(exc).__name__})
    except (BackupError, OSError) as exc:
        result["issues"].append({"record": None, "reason": "enumeration_" + type(exc).__name__})
    if result["issues"]:
        result["status"] = "needs_attention"
    return result


def restore(bundle: Path, target: Path, *, expected_plan: str, fault=None) -> dict:
    target = no_links(target)
    with writer_lock(target):
        plan, writes = restore_plan(bundle, target)
        if plan["status"] != "ready":
            raise BackupError("restore_preflight_blocked")
        if plan["plan_sha256"] != expected_plan:
            raise BackupError("restore_plan_changed")
        # The wrapper checks live Steam processes; engine also checks on Windows.
        assert_steam_stopped(target)
        identifier = generation_id()
        archive = target / ".millennium-restore-history" / identifier
        old = {p: read_bytes(path_for(target, p)) for p in writes if path_for(target, p).exists()}
        archive.mkdir(parents=True)
        for p, data in old.items():
            atomic_write(path_for(archive, p), data)
        record = {"schema": "millennium.restore-rollback.v2", "id": identifier, "target": norm(target),
                  "files": plan["files"], "created_utc": utc(), "status": "prepared"}
        atomic_json(archive / "rollback.json", record)
        transact(target, writes, before={e["path"]: e["before"] for e in plan["files"]}, fault=fault, purpose="restore", restore_record=identifier)
        # transact has already durably finalized the rollback record.
        retention = prune_restore_history(target, identifier)
        warnings = list(plan["warnings"])
        if retention["status"] != "complete":
            warnings.append("restore_history_needs_attention")
        return {"schema": "millennium.restore.v2", "status": "complete", "rollback_id": identifier,
                "verified_files": len(writes), "ui_acceptance": "not_performed",
                "warnings": warnings, "history_cleanup": retention}


def rollback_restore(target: Path, identifier: str) -> dict:
    if not GENERATION.fullmatch(identifier):
        raise BackupError("invalid_rollback_id")
    target = no_links(target)
    with writer_lock(target):
        assert_steam_stopped(target)
        if (target / JOURNAL).exists():
            raise BackupError("recover_pending_transaction_first")
        archive = no_links(target / ".millennium-restore-history" / identifier)
        record = parse_json(read_bytes(archive / "rollback.json"), "rollback")
        if record.get("schema") != "millennium.restore-rollback.v2" or record.get("target") != norm(target) or record.get("status") != "complete":
            raise BackupError("rollback_binding_or_state_invalid")
        writes = {}
        for entry in record["files"]:
            p = safe_rel(entry["path"])
            if not p.startswith("config/"):
                raise BackupError("rollback_path_not_settings")
            if current_hash(path_for(target, p)) != entry["after"]:
                raise BackupError("rollback_target_changed")
            b = read_bytes(path_for(archive, p)) if entry["before"] is not None else None
            if (digest(b) if b is not None else None) != entry["before"]:
                raise BackupError("rollback_preimage_corrupt")
            writes[p] = b
        transact(target, writes, before={e["path"]: e["after"] for e in record["files"]}, purpose="restore", restore_record=identifier, final_restore_status="rolled_back")
        # transact owns the durable terminal record; do not rewrite it afterward.
        return {"schema": "millennium.restore.v2", "status": "rolled_back", "rollback_id": identifier, "verified_files": len(writes)}


def source_size():
    root = Path(__file__).resolve().parents[1]
    docs = [root / name for name in ("README.md", "AGENTS.md")]
    code = [p for folder in ("tools", "tests") for p in (root/folder).rglob("*") if p.suffix in {".py", ".ps1", ".vbs"}]
    code += [root / "config/quick.css"]
    tracked = subprocess.run(["git", "-C", str(root), "ls-files"], check=True, capture_output=True, text=True, encoding="utf-8").stdout.splitlines()
    metrics = dict(docs_files=len(docs), code_files=len(code), tracked_files=len(tracked),
        config_files=sum(p in tracked for p in (".gitignore", "config/config.json", "snapshot-manifest.json", "docs/live.contract.json")))
    size = dict(docs_chars=sum(sum(not c.isspace() for c in p.read_text("utf-8-sig")) for p in docs),
        code_lines=sum(len(p.read_text("utf-8-sig").splitlines()) for p in code),
        code_chars=sum(sum(not c.isspace() for c in p.read_text("utf-8-sig")) for p in code))
    return size, metrics


def snapshot_time(metadata: dict, directory: str) -> tuple[dt.datetime, str]:
    stamp = metadata.get("created_utc")
    try:
        created = dt.datetime.fromisoformat(stamp)
    except (TypeError, ValueError):
        # The generation name records UTC to the second, followed by a random suffix.
        created = dt.datetime.fromisoformat(directory.partition("-")[0])
        stamp = created.isoformat().replace("+00:00", "Z")
    if created.tzinfo is None:
        created = created.replace(tzinfo=dt.timezone.utc)
    return created, stamp


def export_live(store, output: Path, static_output: Path | None = None) -> dict:
    """Publish measurements only; never capture, restore or execute components."""
    at = utc()
    metrics = dict.fromkeys(("plugins", "themes", "restore", "changes", "unknown", "saved_at",
                             "plugin_files", "theme_files"))
    value = dict(v=1, at=at, scope="已保存的核心设置、快捷样式和组件清单；不含插件程序、素材和插件私有设置", metrics=metrics)
    try:
        files, manifest = verify_bundle(store.destination)
        core = parse_json(files["config/config.json"], "core")
        names = {group: sorted({p.split("/")[1] for p in files if p.startswith(group+"/")}) for group in ("plugins", "themes")}
        enabled, active = core["plugins"]["enabledPlugins"], core["themes"]["activeTheme"]
        rows = [dict(text=name, state_text="已启用" if name in enabled else "未启用") for name in names["plugins"]]
        skins = [dict(text=name, state_text="正在穿" if name == active else "未选中") for name in names["themes"]]
        restorable = sum(p.startswith("config/") for p in files)
        size = sum(map(len, files.values()))
        metrics.update(plugins=dict(count=len(rows), enabled=len(enabled), text=f"{len(rows)} 个，其中 {len(enabled)} 个开着"),
            themes=dict(count=len(skins), active=active, text=f"{len(skins)} 套，正在穿 {active or '默认皮肤'}"),
            restore=dict(files=len(files), bytes=size, restorable=restorable, inventory=len(files)-restorable,
                text=f"共 {len(files)} 个文件、{size/1024:.1f} KB；能直接带回 {restorable} 样，其余 {len(files)-restorable} 个是清单"),
            saved_at=snapshot_time(manifest, manifest["generation"])[1], plugin_files=sum(p.startswith("plugins/") for p in files),
            theme_files=sum(p.startswith("themes/") for p in files))
        value.update(plugin_list=rows, theme_list=skins)
        if bundle_warnings(manifest["coverage"]):
            metrics["saved_at"] = None
            value["scope"] += "；本次有文件没存全，保存日期只算上次完整备份"
            state_path = store.runtime / "snapshot-state.json"
            state = parse_json(read_bytes(state_path), "snapshot-state") if state_path.is_file() else {}
            if state.get("manifest_sha256") == digest(encoded(manifest)):
                anchor = recovery_anchor(store.runtime / "snapshots")
                metrics["saved_at"] = anchor["created_utc"] if anchor and "file_warnings" in anchor.get("coverage", {}) else None
        value["file_list"] = [dict(text=p, bytes=len(b), state_text="可直接恢复" if p.startswith("config/") else "仅清单")
                              for p, b in sorted(files.items())]
        warnings = []
        source, observation = read_source(store.source, file_warnings=warnings)
        if warnings:
            raise BackupError("source_observation_incomplete")
        if parse_json(read_bytes(store.destination / MANIFEST), MANIFEST) != manifest or (store.destination / JOURNAL).exists():
            raise BackupError("snapshot_changed_during_read")
        changes = {"added": sorted(source.keys() - files.keys()),
                   "modified": sorted(p for p in files.keys() & source.keys() if files[p] != source[p]),
                   "deleted": sorted(files.keys() - source.keys())}
        counts = {kind: len(paths) for kind, paths in changes.items()}
        total = sum(counts.values())
        labels = {"added": "多出", "modified": "改了", "deleted": "少了"}
        summaries = change_summaries(files, source)
        value["change_list"] = [dict(text=path, state_text=labels[kind] + (" · " + summaries[path]
                                     if kind == "modified" and path in summaries else ""))
                                for kind, paths in changes.items() for path in paths]
        current = parse_json(source["config/config.json"], "core")
        metrics["themes"]["current_active"] = current["themes"]["activeTheme"]
        short_text = f"{total} 处"
        explanation_text = f"多出 {counts['added']}、改了 {counts['modified']}、少了 {counts['deleted']}"
        metrics.update(changes=dict(total=total, **counts, text=f"{short_text}（{explanation_text}）",
            short_text=short_text, explanation_text=explanation_text), unknown=len(observation["omitted_core_fields"]))
    except (BackupError, OSError, ValueError, KeyError) as exc:
        metrics.update(changes=None, unknown=None)
        value.update(reason="无法完整读取现用外观或核对旧衣橱，暂时读不到差异", error=type(exc).__name__)
        value["scope"] += "；"+value["reason"]
    atomic_json(output, value)
    if static_output:
        if metrics["saved_at"] is None:
            raise BackupError("static_requires_verified_snapshot")
        prior = parse_json(static_output.read_bytes(), "live-static") if static_output.exists() else {}
        snapshots = []
        for bundle in (store.runtime / "snapshots").glob("*/"):
            if not GENERATION.fullmatch(bundle.name):
                continue
            saved, metadata = verify_bundle(bundle)
            created, stamp = snapshot_time(metadata, bundle.name)
            selected = parse_json(saved["config/config.json"], "core")["themes"]["activeTheme"]
            # Keep only verified file hashes while ordering the snapshots.
            hashes = {entry["path"]: entry["sha256"] for entry in metadata["files"]}
            snapshots.append((created, bundle.name, stamp, hashes, selected))
        history, previous = [], None
        for _, _, stamp, hashes, selected in sorted(snapshots):
            plugins = {p.split("/")[1] for p in hashes if p.startswith("plugins/")}
            row = dict(at=stamp, state_text="已保存", added=None, removed=None,
                       theme_before=None, theme_after=selected, text="可用历史起点；没有更早一份可比")
            if previous:
                old, old_plugins, old_theme = previous
                added, removed = sorted(plugins-old_plugins), sorted(old_plugins-plugins)
                changed = sum(old.get(p) != hashes.get(p) for p in old.keys() | hashes.keys())
                text = f"多了：{'、'.join(added) or '无'}；少了：{'、'.join(removed) or '无'}；皮肤：{old_theme} → {selected}；设置或清单变化 {changed} 个文件"
                row.update(added=added, removed=removed, theme_before=old_theme, files_changed=changed, text=text)
            history.append(row)
            previous = hashes, plugins, selected
        size, source_counts = source_size()
        static = dict(v=1, at=prior.get("at", at), scope="已保存的换装记录", metrics=dict(history=history[::-1], **source_counts),
            size=dict(size, at=prior.get("size", {}).get("at", at)))
        if replica := prior.get("metrics", {}).get("replica_history"):
            static["metrics"]["replica_history"] = replica
        artifacts = []
        beijing = dt.timezone(dt.timedelta(hours=8))
        def clock(stamp, pattern="%Y-%m-%d %H:%M:%S（北京时间）"):
            return dt.datetime.fromisoformat(stamp.replace("Z", "+00:00")).astimezone(beijing).strftime(pattern)
        for name, title, lines, created in (
            ("wardrobe", "停用自动备份前保存的衣橱清单", [f"存下的日子：{clock(metrics['saved_at'])}", "可直接带回：核心设置、quick.css", "插件："]+
             [f"- {r['text']}（{r['state_text']}）" for r in value.get("plugin_list", [])]+["皮肤："]+
             [f"- {r['text']}（{r['state_text']}）" for r in value.get("theme_list", [])], metrics["saved_at"]),
            ("wardrobe-history", "停用自动备份前的换装记录", [f"- {clock(r['at'])}：{r['text']}" for r in history[::-1]], prior.get("at", at) if history else None)):
            if not created:
                continue
            content = f"# {title}\n\n"+"\n\n".join(lines)+"\n"
            path = static_output.parent / (name+".md")
            changed = not path.exists() or path.read_text("utf-8-sig") != content
            if changed:
                atomic_write(path, content.encode("utf-8"))
            if name == "wardrobe-history":
                created = at if changed else next((a["at"] for a in prior.get("artifacts", []) if a["open"]["source"] == "millennium."+name), created)
            artifact_title = clock(created, "%m月%d日 衣橱清单") if name == "wardrobe" else "换装记录"
            artifacts.append(dict(at=created, kind="inventory", title=artifact_title, status="completed", public="same",
                open=dict(source="millennium."+name, href="https://github.com/wlyaaaaa/steam-millennium-config-backup/blob/HEAD/docs/"+name+".md")))
        static["artifacts"] = artifacts
        if prior != static:
            static["at"] = at
            static["size"]["at"] = at
            atomic_json(static_output, static)
    return value


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("action", choices=["snapshot", "status", "live", "verify", "replicate", "restore-plan", "restore", "rollback", "recover"])
    p.add_argument("--source", type=Path)
    p.add_argument("--destination", type=Path, required=True)
    p.add_argument("--runtime", type=Path)
    p.add_argument("--live-output", type=Path)
    p.add_argument("--static-output", type=Path)
    p.add_argument("--target", type=Path)
    p.add_argument("--adopt-existing", action="store_true")
    p.add_argument("--keep", type=int, default=4)
    p.add_argument("--versions-json", default="{}")
    p.add_argument("--expected-plan", default="")
    p.add_argument("--rollback-id", default="")
    return p


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    args = parser().parse_args(argv)
    try:
        if args.action in ("snapshot", "status", "live"):
            if args.source is None:
                raise BackupError("source_required")
            store = SnapshotStore(args.source, args.destination, args.runtime)
            if args.action == "live":
                result = export_live(store, args.live_output or store.runtime / "live.json", args.static_output)
            elif args.action == "snapshot":
                result = store.snapshot(adopt_existing=args.adopt_existing, keep=args.keep,
                                        versions=parse_json(args.versions_json.encode(), "versions"))
                export_live(store, store.runtime / "live.json")
            else:
                result = store.status()
        elif args.action == "verify":
            files, manifest = verify_bundle(args.destination)
            result = {"status": "verified", "schema": "millennium.verify.v2", "write_mode": "zero_write",
                      "generation": manifest["generation"], "verified_files": len(files), "coverage": manifest["coverage"]}
        elif args.action == "recover":
            with writer_lock(args.destination):
                result = {"status": recover_transaction(args.destination)}
        elif args.action == "rollback":
            result = rollback_restore(args.destination, args.rollback_id)
        else:
            if args.target is None:
                raise BackupError("target_required")
            if args.action == "replicate":
                result = replicate(args.destination, args.target, args.runtime)
            elif args.action == "restore-plan":
                result, _ = restore_plan(args.destination, args.target)
            else:
                result = restore(args.destination, args.target, expected_plan=args.expected_plan)
        print(json.dumps(result, ensure_ascii=False, allow_nan=False))
        return 2 if result.get("status") in ("blocked", "needs_attention") else 0
    except Exception as exc:
        print(json.dumps({"schema": "millennium.error.v2", "status": "failed",
                          "reason": str(exc) if isinstance(exc, BackupError) else type(exc).__name__}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
