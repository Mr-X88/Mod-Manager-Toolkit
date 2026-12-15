"""Direct, API-free reader/writer for Vortex' state.v2 LevelDB.

The implementation reads and writes Vortex's native storage layout: UTF-8
keys use ``###`` as path separator and each leaf value is JSON-encoded. Vortex must be fully closed while this module accesses the DB.

The DB adapter is deliberately small and injectable so the format can be tested
without shipping or mocking a live Vortex installation.
"""
# SPDX-License-Identifier: GPL-3.0-or-later
# Additional attribution and modified-version terms: see NOTICE.md.
from __future__ import annotations

import json
import logging
import shutil
import sys
import threading
from collections import OrderedDict
from copy import deepcopy
from pathlib import Path
from typing import Any, Callable, Iterable


_SCAN_STATE_CACHE_LOCK = threading.RLock()
_SCAN_STATE_CACHE: "OrderedDict[tuple[Any, ...], dict[str, Any]]" = OrderedDict()
_SCAN_STATE_CACHE_LIMIT = 3


class VortexLevelDBError(RuntimeError):
    """Raised when Vortex' state.v2 database cannot be safely accessed."""


def _default_db_factory() -> Callable[..., Any]:
    """Load the LevelDB binding, installing a compatible wheel on demand."""
    try:
        import plyvel_next as plyvel  # type: ignore[import-not-found]
        return plyvel.DB
    except (ImportError, OSError) as next_error:
        # Keep compatibility with legacy installations which expose ``plyvel``.
        try:
            import plyvel  # type: ignore[no-redef,import-not-found]
            return plyvel.DB
        except (ImportError, OSError) as legacy_error:
            if sys.version_info < (3, 12) or sys.version_info >= (3, 15):
                message = (
                    "Direct Vortex state.v2 access requires Python 3.12, 3.13 or 3.14. "
                    "Upgrade Python or select the Vortex CLI / JSON snapshot method."
                )
            else:
                # Retry the dependency setup at the point of use as well. This
                # covers launches which bypassed the root BAT/launcher or had a
                # stale availability flag. Installation is into a persistent,
                # per-user path and is verified in this exact process.
                from .dependency_setup import ensure_plyvel_next_available

                available, diagnostic = ensure_plyvel_next_available()
                if available:
                    try:
                        import importlib
                        importlib.invalidate_caches()
                        module = importlib.import_module("plyvel_next")
                        return module.DB
                    except (ImportError, OSError) as retry_error:
                        diagnostic = (
                            f"Dependency installer reported success, but import failed: {retry_error}"
                        )
                message = (
                    "The direct Vortex database method requires 'plyvel-next' in this "
                    "application's Python environment.\n"
                    f"Active interpreter: {sys.executable}\n"
                    f"Modern binding error: {next_error}\n"
                    f"Legacy binding error: {legacy_error}\n"
                    f"Automatic installation result: {diagnostic}\n"
                    "Restart the application after repairing the Python dependency, or use the "
                    "Vortex CLI / JSON method."
                )
            raise VortexLevelDBError(message) from next_error


def flatten_nested_dict(nested: dict[str, Any], prefix: str = "") -> dict[str, str]:
    """Flatten nested Vortex state into compatible ``###`` key/value rows."""
    flattened: dict[str, str] = {}

    def visit(value: dict[str, Any], path: str) -> None:
        for key, item in value.items():
            key_text = str(key)
            if not key_text or "###" in key_text:
                raise VortexLevelDBError(f"Unsafe Vortex database key component: {key_text!r}")
            next_path = f"{path}{key_text}"
            if isinstance(item, dict):
                visit(item, next_path + "###")
            else:
                flattened[next_path] = json.dumps(
                    item, ensure_ascii=False, separators=(",", ":"),
                )

    visit(nested, prefix)
    return flattened


def _decode_leveldb_text(value: Any) -> str:
    """Normalize bytes-like LevelDB keys/values into UTF-8 text."""
    if isinstance(value, str):
        return value
    if isinstance(value, memoryview):
        value = value.tobytes()
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8")
    return str(value)


def parse_flat_dict(rows: dict[str, str]) -> dict[str, Any]:
    """Rebuild a nested state dictionary from Vortex' flattened LevelDB rows."""
    result: dict[str, Any] = {}
    for raw_key, raw_value in rows.items():
        parts = str(raw_key).split("###")
        if not parts or any(not part for part in parts):
            continue
        try:
            value = json.loads(raw_value)
        except (TypeError, ValueError, json.JSONDecodeError):
            # Vortex state values should be JSON. Preserve non-JSON leaf text
            # rather than dropping unrelated keys from a read-only scan.
            value = raw_value
        current: dict[str, Any] = result
        for part in parts[:-1]:
            existing = current.get(part)
            if not isinstance(existing, dict):
                existing = {}
                current[part] = existing
            current = existing
        current[parts[-1]] = value
    return result


def copy_leveldb_snapshot(source: str | Path, destination: str | Path) -> dict[str, Any]:
    """Copy a closed LevelDB database into a private, read-only snapshot folder.

    Vortex must be closed before calling this function. Table files are copied
    first, then log/manifest metadata, and CURRENT last so the copied manifest
    reference is not published before its supporting files have arrived. LOCK
    is deliberately excluded because it is process-specific, not database data.
    """
    source_path = Path(source).expanduser().resolve()
    destination_path = Path(destination).expanduser().resolve()
    if not source_path.is_dir():
        raise VortexLevelDBError(f"Vortex state.v2 source is not a directory: {source_path}")
    destination_path.mkdir(parents=True, exist_ok=True)

    entries = [
        item for item in source_path.iterdir()
        if item.is_file() and item.name.casefold() != "lock"
    ]
    if not entries:
        raise VortexLevelDBError(f"Vortex state.v2 contains no database files: {source_path}")

    def copy_rank(path: Path) -> tuple[int, str]:
        name = path.name
        lower = name.casefold()
        if lower.endswith((".ldb", ".sst")):
            return (0, name.casefold())
        if name == "CURRENT":
            return (2, name.casefold())
        return (1, name.casefold())

    entries.sort(key=copy_rank)
    copied: list[str] = []
    for item in entries:
        target = destination_path / item.name
        try:
            shutil.copyfile(item, target)
        except FileNotFoundError:
            # Ignore a transient file removal only for log/table files; CURRENT
            # and the manifest are required to locate a consistent DB view.
            if item.name == "CURRENT" or item.name.startswith("MANIFEST-"):
                raise
            continue
        copied.append(item.name)

    current_path = destination_path / "CURRENT"
    if not current_path.is_file():
        raise VortexLevelDBError("The state.v2 snapshot is missing CURRENT; it cannot be opened safely.")
    manifest_name = current_path.read_text(encoding="ascii", errors="strict").strip()
    if not manifest_name or not (destination_path / manifest_name).is_file():
        raise VortexLevelDBError(
            f"The state.v2 snapshot CURRENT file references a missing manifest: {manifest_name!r}"
        )

    return {
        "copied_files": len(copied),
        "table_files": sum(name.casefold().endswith((".ldb", ".sst")) for name in copied),
        "manifest": manifest_name,
        "file_names": copied,
    }


class VortexLevelDB:
    """Small context-managed wrapper matching the LevelDB access pattern."""

    def __init__(
        self,
        db_path: str | Path,
        *,
        db_factory: Callable[..., Any] | None = None,
        logger: logging.Logger | None = None,
        read_only: bool = False,
    ) -> None:
        self.path = Path(db_path).expanduser().resolve()
        if self.path.name.casefold() != "state.v2" or not self.path.is_dir():
            raise VortexLevelDBError(f"Not a Vortex state.v2 database directory: {self.path}")
        self.logger = logger or logging.getLogger(__name__)
        self.read_only = bool(read_only)
        self.last_read_stats: dict[str, Any] = {}
        factory = db_factory or _default_db_factory()
        try:
            if self.read_only:
                # A private copy is used for automatic exports, so opening it
                # read-only avoids creating or mutating LevelDB metadata there.
                attempts = (
                    {"create_if_missing": False, "read_only": True},
                    {"read_only": True},
                    {"create_if_missing": False},
                    {},
                )
            else:
                attempts = ({"create_if_missing": False}, {})
            last_type_error: TypeError | None = None
            for options in attempts:
                try:
                    self._db = factory(str(self.path), **options)
                    break
                except TypeError as exc:
                    last_type_error = exc
            else:
                raise last_type_error or TypeError("No compatible LevelDB constructor signature")
        except Exception as exc:
            raise VortexLevelDBError(
                f"Could not open Vortex state.v2 directly: {exc}. "
                "Make sure Vortex is fully closed and the database is not locked."
            ) from exc
        self._closed = False

    def close(self) -> None:
        if self._closed:
            return
        try:
            close = getattr(self._db, "close", None)
            if callable(close):
                close()
        finally:
            self._closed = True

    def __enter__(self) -> "VortexLevelDB":
        return self

    def __exit__(self, _exc_type: Any, _exc: Any, _tb: Any) -> None:
        self.close()

    def read_prefix(self, prefix: str) -> dict[str, Any]:
        return self.read_prefixes((prefix,))

    def read_prefixes(self, prefixes: Iterable[str]) -> dict[str, Any]:
        """Read and hydrate several key ranges with one JSON reconstruction pass."""
        if self._closed:
            raise VortexLevelDBError("The Vortex database is already closed.")
        rows: dict[str, str] = {}
        key_roots: dict[str, int] = {}
        rows_by_prefix: dict[str, int] = {}
        for raw_prefix in prefixes:
            prefix = str(raw_prefix)
            iterator = None
            count = 0
            try:
                iterator = self._db.iterator(prefix=prefix.encode("utf-8"))
                for key, value in iterator:
                    decoded_key = _decode_leveldb_text(key)
                    decoded_value = _decode_leveldb_text(value)
                    rows[decoded_key] = decoded_value
                    root = decoded_key.split("###", 1)[0]
                    key_roots[root] = key_roots.get(root, 0) + 1
                    count += 1
            except Exception as exc:
                raise VortexLevelDBError(
                    f"Could not read Vortex state.v2 prefix {prefix!r}: {exc}"
                ) from exc
            finally:
                close = getattr(iterator, "close", None)
                if callable(close):
                    try:
                        close()
                    except Exception:
                        self.logger.debug(
                            "Could not explicitly close Vortex LevelDB prefix iterator", exc_info=True,
                        )
            rows_by_prefix[prefix] = count
        self.last_read_stats = {
            "prefixes": list(rows_by_prefix),
            "rows_by_prefix": rows_by_prefix,
            "row_count": len(rows),
            "key_roots": key_roots,
        }
        return parse_flat_dict(rows)

    def read_discovery_state(self) -> dict[str, Any]:
        """Read only the Vortex hives required to populate scan selectors.

        The regular ``read_state`` also hydrates the entire downloads/history
        portion of ``persistent``.  A source scan only needs mod records,
        profiles and basic settings.  Keeping those ranges separate avoids
        parsing all download records just to display game/profile/collection
        choices.  Collection detection is based on the native collection key
        and/or the collection record type, so the downloads hive is not needed.
        """
        state = self.read_prefixes((
            "persistent###mods###",
            "persistent###profiles###",
            "settings###",
        ))
        persistent = state.get("persistent")
        if not isinstance(persistent, dict):
            raise VortexLevelDBError(
                "Vortex state.v2 has no readable persistent mod/profile records."
            )
        persistent.setdefault("mods", {})
        persistent.setdefault("profiles", {})
        settings = state.get("settings")
        if not isinstance(settings, dict):
            state["settings"] = {}
        self.logger.info(
            "Vortex LevelDB discovery scan read %d rows from targeted prefixes: %s",
            self.last_read_stats.get("row_count", 0),
            self.last_read_stats.get("rows_by_prefix", {}),
        )
        return state

    def read_full_state(self) -> dict[str, Any]:
        """Read every JSON state row to build a complete CLI merge-base snapshot.

        Unlike ``read_state()``, this deliberately does not limit the scan to
        the two hives consumed by the Bridge. The CLI merge base must preserve
        unrelated Vortex state as well, so every valid LevelDB key is retained.
        """
        if self._closed:
            raise VortexLevelDBError("The Vortex database is already closed.")
        rows: dict[str, str] = {}
        iterator = None
        key_roots: dict[str, int] = {}
        sample_keys: list[str] = []
        try:
            iterator = self._db.iterator()
            for key, value in iterator:
                decoded_key = _decode_leveldb_text(key)
                decoded_value = _decode_leveldb_text(value)
                rows[decoded_key] = decoded_value
                root = decoded_key.split("###", 1)[0]
                key_roots[root] = key_roots.get(root, 0) + 1
                if len(sample_keys) < 12:
                    sample_keys.append(decoded_key[:160])
        except Exception as exc:
            raise VortexLevelDBError(
                f"Could not read the complete Vortex state.v2 database: {exc}"
            ) from exc
        finally:
            close = getattr(iterator, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    self.logger.debug("Could not explicitly close the Vortex LevelDB iterator", exc_info=True)
        self.last_read_stats = {
            "row_count": len(rows),
            "key_roots": key_roots,
            "sample_keys": sample_keys,
        }
        self.logger.info(
            "Vortex LevelDB iterator read %d rows across %d root hives",
            len(rows), len(key_roots),
        )
        return parse_flat_dict(rows)

    def read_state(self) -> dict[str, Any]:
        """Read only the Vortex hives needed by the Bridge.

        ``persistent`` and ``settings`` contain the profile/mod data. ``session``
        contains the selected game's cached identity (including its Nexus
        domain), while ``app`` contains Vortex's own app version. Reading these
        two small additional hives makes the Direct LevelDB export use the same
        game-identity/version inputs as a full JSON snapshot without scanning
        unrelated database roots.
        """
        persistent_data = self.read_prefix("persistent###")
        settings_data = self.read_prefix("settings###")
        session_data = self.read_prefix("session###")
        app_data = self.read_prefix("app###")
        persistent = persistent_data.get("persistent")
        settings = settings_data.get("settings")
        session = session_data.get("session")
        app = app_data.get("app")
        if not isinstance(persistent, dict):
            raise VortexLevelDBError(
                "Vortex state.v2 has no readable 'persistent' hive. "
                "The database format may have changed or the selected folder is wrong."
            )
        if not isinstance(settings, dict):
            settings = {}
        persistent.setdefault("mods", {})
        persistent.setdefault("profiles", {})
        state: dict[str, Any] = {"persistent": persistent, "settings": settings}
        if isinstance(session, dict):
            state["session"] = session
        if isinstance(app, dict):
            state["app"] = app
        return state

    def write_patch(self, patch: dict[str, Any]) -> int:
        """Apply only the supplied state leaves in a single LevelDB write batch."""
        return self.write_cleanup_patch(patch, [])

    def write_cleanup_patch(self, patch: dict[str, Any], delete_prefixes: Iterable[str]) -> int:
        """Delete only the selected LevelDB key ranges and apply replacement leaves.

        Each prefix is handled as an exact key lookup plus a prefix iterator for
        its ``###`` descendants. This avoids scanning unrelated Vortex hives and
        does not accidentally match sibling names such as ``mod-ab`` when the
        requested prefix is ``mod-a``.
        """
        if self.read_only:
            raise VortexLevelDBError("Refusing to write through a read-only Vortex LevelDB snapshot.")
        if self._closed:
            raise VortexLevelDBError("The Vortex database is already closed.")
        rows = flatten_nested_dict(patch or {})
        prefixes = sorted({str(value).strip().rstrip("#") for value in (delete_prefixes or []) if str(value).strip()})
        if not rows and not prefixes:
            raise VortexLevelDBError("The direct Vortex cleanup patch contains no database operations.")

        deleted_keys: set[bytes] = set()
        scanned_keys = 0
        iterators: list[Any] = []
        try:
            get_value = getattr(self._db, "get", None)
            for value in prefixes:
                encoded = value.encode("utf-8")
                descendant_prefix = encoded + b"###"

                # The exact key is checked separately so the iterator never
                # needs to scan longer sibling names sharing the same prefix.
                if callable(get_value):
                    if get_value(encoded) is not None:
                        deleted_keys.add(encoded)
                    iterator_prefix = descendant_prefix
                else:
                    # Compatibility for lightweight adapters which expose an
                    # iterator but not LevelDB's normal get() method.
                    iterator_prefix = encoded

                try:
                    iterator = self._db.iterator(prefix=iterator_prefix)
                except TypeError:
                    # Older test adapters may not implement prefix iteration;
                    # retain correctness while the real LevelDB path stays bounded.
                    iterator = self._db.iterator()
                iterators.append(iterator)
                for raw_key, _raw_value in iterator:
                    scanned_keys += 1
                    key = bytes(raw_key)
                    if key == encoded or key.startswith(descendant_prefix):
                        deleted_keys.add(key)
        except Exception as exc:
            raise VortexLevelDBError(f"Could not prepare the Vortex cleanup key ranges: {exc}") from exc
        finally:
            for iterator in iterators:
                close = getattr(iterator, "close", None)
                if callable(close):
                    try:
                        close()
                    except Exception:
                        self.logger.debug("Could not close cleanup LevelDB iterator", exc_info=True)

        try:
            with self._db.write_batch() as batch:
                for key in deleted_keys:
                    batch.delete(key)
                for key, value in rows.items():
                    batch.put(key.encode("utf-8"), value.encode("utf-8"))
        except Exception as exc:
            raise VortexLevelDBError(f"Could not commit the Vortex cleanup write batch: {exc}") from exc

        self.logger.info(
            "Applied targeted Vortex cleanup write batch: prefixes=%d scanned_keys=%d deleted_keys=%d replacement_rows=%d",
            len(prefixes), scanned_keys, len(deleted_keys), len(rows),
        )
        return len(deleted_keys) + len(rows)



def load_vortex_leveldb_state(
    user_data: str | Path,
    logger: logging.Logger,
    *,
    db_factory: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Read live Vortex manager metadata directly from ``state.v2`` (no CLI/API)."""
    from .vortex_files import resolve_vortex_user_data_folder
    resolved_user_data = resolve_vortex_user_data_folder(user_data)
    db_path = resolved_user_data / "state.v2"
    logger.info("Reading Vortex state directly from LevelDB: %s (user-data=%s)", db_path, resolved_user_data)
    with VortexLevelDB(db_path, db_factory=db_factory, logger=logger) as database:
        state = database.read_state()
    profiles = state.get("persistent", {}).get("profiles", {})
    mods = state.get("persistent", {}).get("mods", {})
    logger.info(
        "Direct Vortex database read complete: profiles=%d games_with_mods=%d",
        len(profiles) if isinstance(profiles, dict) else 0,
        len(mods) if isinstance(mods, dict) else 0,
    )
    return state


def _discovery_db_fingerprint(db_path: Path) -> tuple[Any, ...] | None:
    """Return a cheap state.v2 inventory key for scan-cache invalidation."""
    try:
        entries: list[tuple[Any, ...]] = []
        for item in db_path.iterdir():
            folded = item.name.casefold()
            # LOCK and unnumbered diagnostic logs are process/diagnostic data,
            # not the persisted state. Numbered LevelDB WAL files are retained
            # because they can contain recent committed changes.
            if folded == "lock" or folded == "log" or folded.startswith("log."):
                continue
            try:
                stat = item.stat(follow_symlinks=False)
            except OSError:
                continue
            entries.append((
                item.name, stat.st_mode, stat.st_size, stat.st_mtime_ns,
                getattr(stat, "st_ino", 0),
            ))
        return tuple(sorted(entries)) if entries else None
    except (OSError, RuntimeError, ValueError):
        return None


def load_vortex_leveldb_discovery_state(
    user_data: str | Path,
    logger: logging.Logger,
    *,
    db_factory: Callable[..., Any] | None = None,
    use_cache: bool = True,
) -> dict[str, Any]:
    """Load a lightweight Vortex state for GUI scans and reuse unchanged scans.

    Cache entries are keyed by the exact user-data path and the on-disk
    LevelDB inventory. The cache is deliberately disabled for injected DB
    adapters (tests/embedded callers) unless explicitly requested, so a fake
    or alternate database can never inherit a real installation's state.
    """
    from .vortex_files import resolve_vortex_user_data_folder

    resolved_user_data = resolve_vortex_user_data_folder(user_data)
    db_path = resolved_user_data / "state.v2"
    fingerprint = _discovery_db_fingerprint(db_path)
    cache_allowed = bool(use_cache and db_factory is None and fingerprint is not None)
    cache_key = (str(resolved_user_data), fingerprint)
    if cache_allowed:
        with _SCAN_STATE_CACHE_LOCK:
            cached = _SCAN_STATE_CACHE.get(cache_key)
            if cached is not None:
                _SCAN_STATE_CACHE.move_to_end(cache_key)
                logger.info(
                    "Reusing unchanged Vortex discovery scan from cache: %s (games=%d profiles=%d)",
                    resolved_user_data,
                    len(cached.get("persistent", {}).get("mods", {})),
                    len(cached.get("persistent", {}).get("profiles", {})),
                )
                return deepcopy(cached)

    logger.info("Reading targeted Vortex discovery state from LevelDB: %s", db_path)
    with VortexLevelDB(db_path, db_factory=db_factory, logger=logger) as database:
        state = database.read_discovery_state()
        read_stats = dict(database.last_read_stats)
    logger.info(
        "Vortex discovery read complete: profiles=%d games_with_mods=%d rows=%d prefixes=%s",
        len(state.get("persistent", {}).get("profiles", {})),
        len(state.get("persistent", {}).get("mods", {})),
        read_stats.get("row_count", 0), read_stats.get("rows_by_prefix", {}),
    )

    if cache_allowed:
        with _SCAN_STATE_CACHE_LOCK:
            _SCAN_STATE_CACHE[cache_key] = deepcopy(state)
            _SCAN_STATE_CACHE.move_to_end(cache_key)
            while len(_SCAN_STATE_CACHE) > _SCAN_STATE_CACHE_LIMIT:
                _SCAN_STATE_CACHE.popitem(last=False)
    return state


def clear_vortex_discovery_scan_cache() -> None:
    """Clear the bounded in-memory GUI scan cache (primarily for tests)."""
    with _SCAN_STATE_CACHE_LOCK:
        _SCAN_STATE_CACHE.clear()


def write_vortex_leveldb_patch(
    user_data: str | Path,
    patch: dict[str, Any],
    logger: logging.Logger,
    *,
    db_factory: Callable[..., Any] | None = None,
) -> int:
    """Write a minimal MO2→Vortex profile/mod patch directly into state.v2."""
    from .vortex_files import resolve_vortex_user_data_folder
    resolved_user_data = resolve_vortex_user_data_folder(user_data)
    db_path = resolved_user_data / "state.v2"
    logger.info("Writing Vortex profile and mod metadata directly to LevelDB: %s (user-data=%s)", db_path, resolved_user_data)
    with VortexLevelDB(db_path, db_factory=db_factory, logger=logger) as database:
        return database.write_patch(patch)


def write_vortex_leveldb_cleanup(
    user_data: str | Path,
    patch: dict[str, Any],
    delete_prefixes: Iterable[str],
    logger: logging.Logger,
    *,
    db_factory: Callable[..., Any] | None = None,
) -> int:
    """Atomically remove selected mod/profile/download branches from state.v2."""
    from .vortex_files import resolve_vortex_user_data_folder
    resolved_user_data = resolve_vortex_user_data_folder(user_data)
    db_path = resolved_user_data / "state.v2"
    with VortexLevelDB(db_path, db_factory=db_factory, logger=logger) as database:
        return database.write_cleanup_patch(patch, delete_prefixes)

def load_vortex_leveldb_prefix(
    user_data: str | Path,
    prefix: str,
    logger: logging.Logger,
    *,
    db_factory: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Read one targeted Vortex LevelDB prefix instead of reopening full state."""
    from .vortex_files import resolve_vortex_user_data_folder
    resolved_user_data = resolve_vortex_user_data_folder(user_data)
    db_path = resolved_user_data / "state.v2"
    with VortexLevelDB(db_path, db_factory=db_factory, logger=logger) as database:
        result = database.read_prefix(prefix)
        stats = dict(database.last_read_stats)
    logger.info(
        "Read targeted Vortex LevelDB prefix: prefix=%s rows=%d",
        prefix, int(stats.get("row_count", 0)),
    )
    return result

def load_vortex_cleanup_state(
    user_data: str | Path,
    logger: logging.Logger,
    *,
    db_factory: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Read only the Vortex hives used by cleanup, excluding unrelated state."""
    from .vortex_files import resolve_vortex_user_data_folder
    resolved_user_data = resolve_vortex_user_data_folder(user_data)
    db_path = resolved_user_data / "state.v2"
    prefixes = (
        "persistent###mods###",
        "persistent###profiles###",
        "persistent###downloads###files###",
        "persistent###deployment###",
        "persistent###history###",
        "settings###mods###",
        "settings###downloads###",
        "settings###profiles###",
        "settings###gameMode###",
    )
    state: dict[str, Any] = {"persistent": {}, "settings": {}}
    row_counts: dict[str, int] = {}
    with VortexLevelDB(db_path, db_factory=db_factory, logger=logger) as database:
        for prefix in prefixes:
            partial = database.read_prefix(prefix)
            row_counts[prefix] = int(database.last_read_stats.get("row_count", 0))
            for root_name in ("persistent", "settings"):
                branch = partial.get(root_name) if isinstance(partial.get(root_name), dict) else {}
                if branch:
                    state[root_name].update(branch)
    state["persistent"].setdefault("mods", {})
    state["persistent"].setdefault("profiles", {})
    downloads = state["persistent"].setdefault("downloads", {})
    if isinstance(downloads, dict):
        downloads.setdefault("files", {})
    logger.info(
        "Vortex cleanup state read complete: targeted_prefixes=%d rows=%d details=%s",
        len(prefixes), sum(row_counts.values()), row_counts,
    )
    return state

