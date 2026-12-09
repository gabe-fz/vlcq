from __future__ import annotations

import json
import os
import re
import sqlite3
from collections.abc import Callable, Iterable, Sequence
from datetime import UTC, datetime
from functools import wraps
from pathlib import Path
from threading import RLock
from typing import Any

from .identity import FileIdentity, file_identity
from .models import HistoryProjection, QueueEntry
from .paths import canonical_root, canonical_roots, is_beneath, root_for
from .progress import (
    clipped_coverage_ms,
    coverage_is_watched,
    coverage_percentage,
    is_watched,
    merge_intervals,
)
from .subtitles import SubtitleDescriptor, SubtitleError, scoped_show_key

SCHEMA_VERSION = 6
# Version 5 introduced volume UUIDs; version 6 makes media uniqueness follow
# the same identity rule as ``FileIdentity.matches``.
_VOLUME_UUID_SCHEMA_VERSION = 5
_MEDIA_COLUMNS = (
    "id,path,device,inode,size,mtime_ns,position_ms,duration_ms,completion_observed,"
    "first_observed,last_observed,resume_position_ms,last_played_at,"
    "coverage_initialized_at,volume_uuid"
)
_CREATE_MEDIA_TABLE = (
    "CREATE TABLE {name}("
    "id INTEGER PRIMARY KEY, path TEXT NOT NULL, "
    "device INTEGER NOT NULL, inode INTEGER NOT NULL, size INTEGER NOT NULL, "
    "mtime_ns INTEGER NOT NULL, position_ms INTEGER NOT NULL DEFAULT 0, "
    "duration_ms INTEGER NOT NULL DEFAULT 0, "
    "completion_observed INTEGER NOT NULL DEFAULT 0, "
    "first_observed TEXT NOT NULL, last_observed TEXT NOT NULL, "
    "resume_position_ms INTEGER, last_played_at TEXT, "
    "coverage_initialized_at TEXT, volume_uuid TEXT)"
)
# A UUID-pinned row is identified by its volume regardless of the (mount-local)
# device number; an unpinned row keeps strict device-based identity.  The old
# UNIQUE(path,device,inode,size,mtime_ns) rejected a different volume that
# happened to reuse a device number with identical file metadata.
_CREATE_MEDIA_IDENTITY_INDEX = (
    "CREATE UNIQUE INDEX media_identity ON media("
    "path, inode, size, mtime_ns, COALESCE(volume_uuid, 'device:' || device))"
)
SUBTITLE_REMEMBER_SETTING = "remember_subtitles_by_show"
SUBTITLE_ENGLISH_SETTING = "prefer_english_subtitles"


def _locked_method(method: Callable[..., Any]) -> Callable[..., Any]:
    """Serialize access to the shared SQLite connection across UI workers."""

    @wraps(method)
    def locked(self: Database, *args: Any, **kwargs: Any) -> Any:
        with self._connection_lock:
            return method(self, *args, **kwargs)

    return locked


def _serialize_database_methods[DatabaseClass: type[Any]](
    cls: DatabaseClass,
) -> DatabaseClass:
    """Apply the connection lock to every instance operation except construction."""
    for name, attribute in tuple(vars(cls).items()):
        if name == "__init__" or isinstance(attribute, (staticmethod, classmethod)):
            continue
        if callable(attribute):
            setattr(cls, name, _locked_method(attribute))
    return cls


class DatabaseMigrationError(RuntimeError):
    """A schema migration failed without changing the source database."""

    def __init__(self, path: Path, cause: Exception) -> None:
        super().__init__(
            f"database migration failed for {path}: {cause}. "
            "The original database was preserved. Recovery: close vlcq, make a "
            "private SQLite backup before retrying, or restore a known-good backup; "
            "do not delete or downgrade the database in place."
        )


_VALID_STATES = frozenset(
    {"queued", "playing", "paused", "stopped", "skipped", "completed", "missing", "failed"}
)


@_serialize_database_methods
class Database:
    def __init__(self, path: str | Path) -> None:
        self._connection_lock = RLock()
        self.path = Path(path).expanduser()
        parent_existed = self.path.parent.exists()
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.path.is_symlink() or self.path.parent.is_symlink():
            raise RuntimeError("refusing a symlinked database location")
        if not parent_existed:
            os.chmod(self.path.parent, 0o700)
        self.connection = sqlite3.connect(
            self.path,
            timeout=5,
            isolation_level=None,
            check_same_thread=False,
        )
        self.connection.row_factory = sqlite3.Row
        self._selected_identity_invalidated = False
        self.last_preference_error: str | None = None
        # Playback-history change tracking lets readers revalidate only the
        # paths this connection wrote; ``data_version`` exposes commits made
        # by any other connection (for example a concurrent CLI process).
        self._history_revision = 0
        self._history_changes: dict[Path, int] = {}
        self._history_data_version: int | None = None
        self.connection.execute("PRAGMA journal_mode=WAL")
        self.connection.execute("PRAGMA busy_timeout=5000")
        self.connection.execute("PRAGMA foreign_keys=ON")
        try:
            self._migrate()
        except DatabaseMigrationError:
            self._close_after_migration_failure()
            raise
        try:
            self._consolidate_grown_media()
        except sqlite3.Error:
            # Best-effort repair: the split rows stay intact and readable, and
            # the next open (or the next playback of that file) retries.
            pass
        self._secure_files()

    def _close_after_migration_failure(self) -> None:
        try:
            if self.connection.in_transaction:
                self.connection.rollback()
        except sqlite3.DatabaseError:
            pass
        finally:
            self.connection.close()
            self._secure_files()

    def _secure_files(self) -> None:
        for candidate in (
            self.path,
            self.path.with_name(self.path.name + "-wal"),
            self.path.with_name(self.path.name + "-shm"),
        ):
            if candidate.exists() and not candidate.is_symlink():
                os.chmod(candidate, 0o600)

    def _transactional_schema_change(self, statements: Iterable[str], version: int) -> None:
        """Apply DDL without replacing or partially upgrading the database.

        SQLite DDL participates in an explicit transaction.  In particular,
        do not use ``executescript`` here: it may commit an outer transaction
        before running the script, which would make an injected migration
        failure impossible to roll back as one unit.
        """
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            for statement in statements:
                self.connection.execute(statement)
            columns = {row[1] for row in self.connection.execute("PRAGMA table_info(media)")}
            if version >= _VOLUME_UUID_SCHEMA_VERSION and "volume_uuid" not in columns:
                self.connection.execute("ALTER TABLE media ADD COLUMN volume_uuid TEXT")
                self._pin_legacy_volumes()
            self.connection.execute(f"PRAGMA user_version={version}")
            self.connection.execute("COMMIT")
        except BaseException:
            try:
                self.connection.execute("ROLLBACK")
            except sqlite3.DatabaseError:
                pass
            raise

    def _create_schema(self) -> None:
        self._transactional_schema_change(
            (
                "CREATE TABLE settings(key TEXT PRIMARY KEY, value TEXT NOT NULL)",
                (
                    "CREATE TABLE queues("
                    "id INTEGER PRIMARY KEY, root TEXT NOT NULL, "
                    "created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
                ),
                _CREATE_MEDIA_TABLE.format(name="media"),
                _CREATE_MEDIA_IDENTITY_INDEX,
                (
                    "CREATE TABLE coverage_ranges("
                    "media_id INTEGER NOT NULL REFERENCES media(id) ON DELETE CASCADE, "
                    "start_ms INTEGER NOT NULL, end_ms INTEGER NOT NULL, "
                    "CHECK(start_ms>=0 AND end_ms>start_ms), "
                    "PRIMARY KEY(media_id,start_ms,end_ms))"
                ),
                (
                    "CREATE TABLE queue_entries("
                    "id INTEGER PRIMARY KEY, queue_id INTEGER NOT NULL REFERENCES queues(id), "
                    "position INTEGER NOT NULL, media_id INTEGER NOT NULL REFERENCES media(id), "
                    "state TEXT NOT NULL DEFAULT 'queued', UNIQUE(queue_id, position))"
                ),
                (
                    "CREATE TABLE subtitle_preferences("
                    "show_key_hash TEXT PRIMARY KEY, descriptor_version INTEGER NOT NULL, "
                    "descriptor_json TEXT NOT NULL, updated_at TEXT NOT NULL, "
                    "CHECK(descriptor_version IN (1,2)), CHECK(length(descriptor_json)<=4096))"
                ),
                "INSERT INTO settings(key,value) VALUES('remember_subtitles_by_show','0')",
                "INSERT INTO settings(key,value) VALUES('prefer_english_subtitles','1')",
            ),
            SCHEMA_VERSION,
        )

    def _upgrade_subtitle_descriptor_constraint(self) -> None:
        row = self.connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='subtitle_preferences'"
        ).fetchone()
        definition = str(row[0]) if row and row[0] is not None else ""
        if "descriptor_version=1" not in definition.replace(" ", "").lower():
            return
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            self.connection.execute("ALTER TABLE subtitle_preferences RENAME TO subtitle_preferences_old")
            self.connection.execute(
                "CREATE TABLE subtitle_preferences("
                "show_key_hash TEXT PRIMARY KEY, descriptor_version INTEGER NOT NULL, "
                "descriptor_json TEXT NOT NULL, updated_at TEXT NOT NULL, "
                "CHECK(descriptor_version IN (1,2)), CHECK(length(descriptor_json)<=4096))"
            )
            self.connection.execute(
                "INSERT INTO subtitle_preferences "
                "SELECT show_key_hash,descriptor_version,descriptor_json,updated_at "
                "FROM subtitle_preferences_old"
            )
            self.connection.execute("DROP TABLE subtitle_preferences_old")
            self.connection.execute("COMMIT")
        except BaseException:
            self.connection.execute("ROLLBACK")
            raise

    def _migrate(self) -> None:
        version = int(self.connection.execute("PRAGMA user_version").fetchone()[0])
        if version > SCHEMA_VERSION:
            raise RuntimeError("database was created by a newer vlcq")
        try:
            if version == 0:
                self._create_schema()
            elif version == 1:
                self._transactional_schema_change(
                    (
                        "ALTER TABLE media ADD COLUMN resume_position_ms INTEGER",
                        "ALTER TABLE media ADD COLUMN last_played_at TEXT",
                        "ALTER TABLE media ADD COLUMN coverage_initialized_at TEXT",
                        (
                            "CREATE TABLE coverage_ranges("
                            "media_id INTEGER NOT NULL REFERENCES media(id) ON DELETE CASCADE, "
                            "start_ms INTEGER NOT NULL, end_ms INTEGER NOT NULL, "
                            "CHECK(start_ms>=0 AND end_ms>start_ms), "
                            "PRIMARY KEY(media_id,start_ms,end_ms))"
                        ),
                        (
                            "CREATE TABLE subtitle_preferences("
                            "show_key_hash TEXT PRIMARY KEY, descriptor_version INTEGER NOT NULL, "
                            "descriptor_json TEXT NOT NULL, updated_at TEXT NOT NULL, "
                            "CHECK(descriptor_version IN (1,2)), CHECK(length(descriptor_json)<=4096))"
                        ),
                        "INSERT INTO settings(key,value) VALUES('remember_subtitles_by_show','0')",
                        "INSERT INTO settings(key,value) VALUES('prefer_english_subtitles','1')",
                    ),
                    _VOLUME_UUID_SCHEMA_VERSION,
                )
            elif version == 2:
                self._transactional_schema_change(
                    (
                        "ALTER TABLE media ADD COLUMN coverage_initialized_at TEXT",
                        (
                            "CREATE TABLE coverage_ranges("
                            "media_id INTEGER NOT NULL REFERENCES media(id) ON DELETE CASCADE, "
                            "start_ms INTEGER NOT NULL, end_ms INTEGER NOT NULL, "
                            "CHECK(start_ms>=0 AND end_ms>start_ms), "
                            "PRIMARY KEY(media_id,start_ms,end_ms))"
                        ),
                        (
                            "CREATE TABLE subtitle_preferences("
                            "show_key_hash TEXT PRIMARY KEY, descriptor_version INTEGER NOT NULL, "
                            "descriptor_json TEXT NOT NULL, updated_at TEXT NOT NULL, "
                            "CHECK(descriptor_version IN (1,2)), CHECK(length(descriptor_json)<=4096))"
                        ),
                        "INSERT INTO settings(key,value) VALUES('remember_subtitles_by_show','0')",
                        "INSERT INTO settings(key,value) VALUES('prefer_english_subtitles','1')",
                    ),
                    _VOLUME_UUID_SCHEMA_VERSION,
                )
            elif version == 3:
                self._transactional_schema_change(
                    (
                        (
                            "CREATE TABLE subtitle_preferences("
                            "show_key_hash TEXT PRIMARY KEY, descriptor_version INTEGER NOT NULL, "
                            "descriptor_json TEXT NOT NULL, updated_at TEXT NOT NULL, "
                            "CHECK(descriptor_version IN (1,2)), CHECK(length(descriptor_json)<=4096))"
                        ),
                        "INSERT INTO settings(key,value) VALUES('remember_subtitles_by_show','0')",
                        "INSERT INTO settings(key,value) VALUES('prefer_english_subtitles','1')",
                    ),
                    _VOLUME_UUID_SCHEMA_VERSION,
                )
            elif version in (4, 5, SCHEMA_VERSION):
                self._upgrade_subtitle_descriptor_constraint()
                if version == 4:
                    self._transactional_schema_change((), _VOLUME_UUID_SCHEMA_VERSION)
            if 0 < version < SCHEMA_VERSION:
                self._rebuild_media_identity_constraint()
        except Exception as exc:
            raise DatabaseMigrationError(self.path, exc) from exc

    def _rebuild_media_identity_constraint(self) -> None:
        """Replace the device-based UNIQUE constraint with the v6 identity index.

        SQLite cannot drop a table constraint, so the table is rebuilt with
        every row, id, and history column copied verbatim. Foreign keys are
        disabled for the rebuild, as SQLite's documented procedure requires, so
        dropping the old table cannot cascade into coverage ranges; integrity
        is checked before committing.
        """
        self.connection.execute("PRAGMA foreign_keys=OFF")
        try:
            self.connection.execute("BEGIN IMMEDIATE")
            try:
                self.connection.execute(_CREATE_MEDIA_TABLE.format(name="media_v6"))
                self.connection.execute(
                    f"INSERT INTO media_v6({_MEDIA_COLUMNS}) SELECT {_MEDIA_COLUMNS} FROM media"
                )
                self.connection.execute("DROP TABLE media")
                self.connection.execute("ALTER TABLE media_v6 RENAME TO media")
                self.connection.execute(_CREATE_MEDIA_IDENTITY_INDEX)
                if self.connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
                    raise RuntimeError("foreign key check failed while rebuilding media")
                self.connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
                self.connection.execute("COMMIT")
            except BaseException:
                try:
                    self.connection.execute("ROLLBACK")
                except sqlite3.DatabaseError:
                    pass
                raise
        finally:
            self.connection.execute("PRAGMA foreign_keys=ON")

    def _pin_legacy_volumes(self) -> None:
        """Upgrade only exact legacy matches; never guess across device changes."""
        for row in self.connection.execute(
            "SELECT id,path,device,inode,size,mtime_ns FROM media WHERE volume_uuid IS NULL"
        ).fetchall():
            try:
                path = Path(row["path"])
                if path.resolve(strict=True) != path or not path.is_file():
                    continue
                current = file_identity(path)
            except (OSError, RuntimeError):
                continue
            stored = FileIdentity(
                int(row["device"]), int(row["inode"]), int(row["size"]), int(row["mtime_ns"])
            )
            if stored.matches(current) and current.volume_uuid:
                self.connection.execute(
                    "UPDATE media SET volume_uuid=? WHERE id=?", (current.volume_uuid, row["id"])
                )

    def close(self) -> None:
        self._secure_files()
        self.connection.close()
        self._secure_files()

    def run_serialized[Result](self, operation: Callable[[], Result]) -> Result:
        """Run a compound queue operation under the connection lock.

        TUI callers execute this method in a worker thread so filesystem and
        SQLite latency cannot block Textual input. The re-entrant lock keeps
        the operation atomic with respect to ordinary Database method calls.
        """
        return operation()

    def _active_queue_id(self) -> int:
        row = self.connection.execute(
            "SELECT value FROM settings WHERE key='active_queue'"
        ).fetchone()
        if not row:
            raise RuntimeError("open a library root first")
        return int(row[0])

    def active_queue_id(self) -> int:
        return self._active_queue_id()

    def set_root(
        self, root: str | Path, extra_roots: Iterable[str | Path] | None = None
    ) -> Path:
        """Activate the queue for ``root``, optionally with additional roots.

        ``extra_roots=None`` keeps the extra roots already saved for an
        unchanged primary root (and none for a new one); an explicit sequence,
        even an empty one, replaces them.
        """
        value = canonical_root(root)
        extras = (
            None if extra_roots is None else canonical_roots([value, *extra_roots])[1:]
        )
        current = self.get_root()
        if current == value:
            if extras is not None:
                self._store_extra_roots(self._active_queue_id(), extras)
            return value
        now = datetime.now(UTC).isoformat()
        cursor = self.connection.execute(
            "INSERT INTO queues(root,created_at,updated_at) VALUES(?,?,?)",
            (str(value), now, now),
        )
        if cursor.lastrowid is None:
            raise RuntimeError("failed to create queue")
        self.connection.execute(
            "INSERT INTO settings(key,value) VALUES('active_queue',?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (str(cursor.lastrowid),),
        )
        self._store_extra_roots(cursor.lastrowid, extras or ())
        self.set_current(None)
        self.set_selected(None)
        return value

    def get_root(self) -> Path | None:
        row = self.connection.execute(
            "SELECT q.root FROM queues q JOIN settings s ON s.key='active_queue' "
            "AND q.id=CAST(s.value AS INTEGER)"
        ).fetchone()
        return Path(row[0]) if row else None

    @staticmethod
    def _extra_roots_key(queue_id: int) -> str:
        return f"extra_roots:{int(queue_id)}"

    def _store_extra_roots(self, queue_id: int, extras: Iterable[Path]) -> None:
        key = self._extra_roots_key(queue_id)
        values = [str(path) for path in extras]
        if not values:
            self.connection.execute("DELETE FROM settings WHERE key=?", (key,))
            return
        self.connection.execute(
            "INSERT INTO settings(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, json.dumps(values)),
        )

    def get_extra_roots(self) -> tuple[Path, ...]:
        """Saved additional roots of the active queue, as stored (may be missing)."""
        row = self.connection.execute(
            "SELECT value FROM settings WHERE key='active_queue'"
        ).fetchone()
        if row is None:
            return ()
        stored = self.connection.execute(
            "SELECT value FROM settings WHERE key=?", (self._extra_roots_key(int(row[0])),)
        ).fetchone()
        if stored is None:
            return ()
        try:
            values = json.loads(str(stored[0]))
        except json.JSONDecodeError:
            return ()
        if not isinstance(values, list):
            return ()
        return tuple(Path(value) for value in values if isinstance(value, str) and value)

    def get_roots(self) -> tuple[Path, ...]:
        """Primary root first, then saved extra roots; empty before any open."""
        root = self.get_root()
        return () if root is None else (root, *self.get_extra_roots())

    def get_setting_bool(self, key: str, default: bool) -> bool:
        if key not in {SUBTITLE_REMEMBER_SETTING, SUBTITLE_ENGLISH_SETTING}:
            raise ValueError("unknown subtitle setting")
        row = self.connection.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        if row is None:
            return default
        value = row[0]
        if value in {"1", 1}:
            return True
        if value in {"0", 0}:
            return False
        self.last_preference_error = f"invalid value for {key}; using its safe default"
        return default

    def set_setting_bool(self, key: str, value: bool) -> None:
        if key not in {SUBTITLE_REMEMBER_SETTING, SUBTITLE_ENGLISH_SETTING}:
            raise ValueError("unknown subtitle setting")
        self.connection.execute(
            "INSERT INTO settings(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, "1" if value else "0"),
        )

    def remember_subtitles_by_show(self) -> bool:
        return self.get_setting_bool(SUBTITLE_REMEMBER_SETTING, False)

    def set_remember_subtitles_by_show(self, enabled: bool) -> None:
        self.set_setting_bool(SUBTITLE_REMEMBER_SETTING, bool(enabled))

    def prefer_english_subtitles(self) -> bool:
        return self.get_setting_bool(SUBTITLE_ENGLISH_SETTING, True)

    def set_prefer_english_subtitles(self, enabled: bool) -> None:
        self.set_setting_bool(SUBTITLE_ENGLISH_SETTING, bool(enabled))

    # Explicit aliases are convenient at controller and UI call sites.
    get_remember_subtitles_by_show = remember_subtitles_by_show
    get_prefer_english_subtitles = prefer_english_subtitles

    def get_subtitle_preference(self, show_key_hash: str) -> SubtitleDescriptor | None:
        if not re.fullmatch(r"[0-9a-f]{24}:[0-9a-f]{64}", show_key_hash):
            return None
        row = self.connection.execute(
            "SELECT descriptor_version,descriptor_json FROM subtitle_preferences "
            "WHERE show_key_hash=?",
            (show_key_hash,),
        ).fetchone()
        if row is None:
            return None
        try:
            if int(row[0]) not in {1, 2} or len(str(row[1])) > 4096:
                raise SubtitleError("invalid subtitle preference row")
            return SubtitleDescriptor.from_dict(json.loads(str(row[1])))
        except (ValueError, TypeError, json.JSONDecodeError, SubtitleError):
            self.last_preference_error = "ignored malformed subtitle preference"
            return None

    def _subtitle_scope_root(
        self, path: Path, root: Path | str | Sequence[Path] | None
    ) -> Path | None:
        """The root that scopes ``path``'s show key: the one containing it."""
        if root is None:
            return self.get_root()
        if isinstance(root, (str, Path)):
            return Path(root)
        try:
            canonical = path.expanduser().resolve(strict=False)
        except (OSError, RuntimeError):
            return None
        return root_for(canonical, tuple(Path(item).expanduser().resolve(strict=False) for item in root))

    def show_subtitle_preference(
        self, path: Path, root: Path | str | Sequence[Path] | None = None
    ) -> SubtitleDescriptor | None:
        active_root = self._subtitle_scope_root(path, root)
        if active_root is None:
            return None
        key = scoped_show_key(path, active_root)
        return self.get_subtitle_preference(key) if key is not None else None

    def upsert_subtitle_preference(
        self, path: Path, descriptor: SubtitleDescriptor, root: Path | str | Sequence[Path] | None = None
    ) -> bool:
        active_root = self._subtitle_scope_root(path, root)
        if active_root is None or not isinstance(descriptor, SubtitleDescriptor):
            return False
        key = scoped_show_key(path, active_root)
        if key is None:
            return False
        encoded = json.dumps(descriptor.to_dict(), separators=(",", ":"), sort_keys=True)
        if len(encoded) > 4096:
            raise ValueError("subtitle preference is too large")
        self.connection.execute(
            "INSERT INTO subtitle_preferences(show_key_hash,descriptor_version,descriptor_json,updated_at) "
            "VALUES(?,?,?,?) ON CONFLICT(show_key_hash) DO UPDATE SET "
            "descriptor_version=excluded.descriptor_version,descriptor_json=excluded.descriptor_json,"
            "updated_at=excluded.updated_at",
            (key, descriptor.version, encoded, datetime.now(UTC).isoformat()),
        )
        return True

    # Names used by integrations that call the feature a show memory.
    get_show_subtitle_preference = show_subtitle_preference
    save_show_subtitle_preference = upsert_subtitle_preference

    def _entry_belongs_to_active_queue(self, entry_id: int) -> bool:
        try:
            queue_id = self._active_queue_id()
        except RuntimeError:
            return False
        row = self.connection.execute(
            "SELECT 1 FROM queue_entries WHERE id=? AND queue_id=?",
            (entry_id, queue_id),
        ).fetchone()
        return row is not None

    def set_current(self, entry_id: int | None) -> None:
        """Set the legacy pointer directly; open/transition paths validate it."""
        if entry_id is None:
            self.connection.execute("DELETE FROM settings WHERE key='current_entry'")
        else:
            self.connection.execute(
                "INSERT INTO settings(key,value) VALUES('current_entry',?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (str(entry_id),),
            )

    def get_current_id(self) -> int | None:
        row = self.connection.execute(
            "SELECT value FROM settings WHERE key='current_entry'"
        ).fetchone()
        if row is None:
            return None
        try:
            entry_id = int(row[0])
        except (TypeError, ValueError):
            entry_id = None
        if entry_id is None or not self._entry_belongs_to_active_queue(entry_id):
            self.connection.execute("DELETE FROM settings WHERE key='current_entry'")
            return None
        return entry_id

    def set_selected(self, entry_id: int | None) -> None:
        """Persist the highlighted entry only when it belongs to the active queue."""
        if entry_id is None:
            self.connection.execute("DELETE FROM settings WHERE key='selected_entry'")
        else:
            if not self._entry_belongs_to_active_queue(entry_id):
                raise ValueError("selected entry does not belong to the active queue")
            self.connection.execute(
                "INSERT INTO settings(key,value) VALUES('selected_entry',?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (str(entry_id),),
            )

    # Explicit aliases keep the identity semantics clear at call sites.
    set_selected_id = set_selected
    set_selected_entry = set_selected

    def get_selected_id(self) -> int | None:
        row = self.connection.execute(
            "SELECT value FROM settings WHERE key='selected_entry'"
        ).fetchone()
        if row is None:
            return None
        try:
            entry_id = int(row[0])
        except (TypeError, ValueError):
            entry_id = None
        if entry_id is None or not self._entry_belongs_to_active_queue(entry_id):
            self.connection.execute("DELETE FROM settings WHERE key='selected_entry'")
            self._selected_identity_invalidated = True
            return None
        return entry_id

    def consume_selected_identity_invalidated(self) -> bool:
        """Return whether a stale selected identity was repaired since last read."""
        invalidated = self._selected_identity_invalidated
        self._selected_identity_invalidated = False
        return invalidated

    get_selected = get_selected_id
    get_selected_entry_id = get_selected_id

    def transition_current(self, entry_id: int | None, state: str = "playing") -> None:
        """Atomically move current playback and normalize stale transient rows."""
        if state not in _VALID_STATES:
            raise ValueError(f"unknown queue state: {state}")
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            queue_id = self._active_queue_id()
            if entry_id is not None:
                row = self.connection.execute(
                    "SELECT 1 FROM queue_entries WHERE id=? AND queue_id=?",
                    (entry_id, queue_id),
                ).fetchone()
                if row is None:
                    raise ValueError("current entry does not belong to the active queue")
                self.connection.execute(
                    "UPDATE queue_entries SET state='queued' "
                    "WHERE queue_id=? AND id<>? AND state IN ('playing','paused','stopped')",
                    (queue_id, entry_id),
                )
                self.connection.execute(
                    "UPDATE queue_entries SET state=? WHERE id=? AND queue_id=?",
                    (state, entry_id, queue_id),
                )
                self.connection.execute(
                    "INSERT INTO settings(key,value) VALUES('current_entry',?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (str(entry_id),),
                )
            else:
                self.connection.execute(
                    "UPDATE queue_entries SET state='queued' "
                    "WHERE queue_id=? AND state IN ('playing','paused','stopped')",
                    (queue_id,),
                )
                self.connection.execute("DELETE FROM settings WHERE key='current_entry'")
            self.connection.execute("COMMIT")
        except BaseException:
            self.connection.execute("ROLLBACK")
            raise

    def reconcile_successor_transition(
        self,
        current_id: int,
        successor_id: int,
        successor_state: str,
        *,
        progress_path: Path | None = None,
        position_ms: int = 0,
        duration_ms: int = 0,
        completed: bool = False,
        trustworthy: bool = True,
        resume_position_ms: int | None = None,
    ) -> None:
        """Atomically persist history and adopt an observed VLC successor."""
        if successor_state not in {"playing", "paused", "stopped"}:
            raise ValueError("successor state must be transient playback state")
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            queue_id = self._active_queue_id()
            saved_current = self.get_current_id()
            rows = self.connection.execute(
                "SELECT id,state FROM queue_entries WHERE queue_id=? AND id IN (?,?)",
                (queue_id, current_id, successor_id),
            ).fetchall()
            states = {int(row["id"]): str(row["state"]) for row in rows}
            if saved_current != current_id or set(states) != {current_id, successor_id}:
                raise ValueError("observed VLC transition no longer matches the active queue")
            if progress_path is not None:
                self.merge_progress(
                    progress_path,
                    position_ms,
                    duration_ms,
                    completed,
                    trustworthy=trustworthy,
                    resume_position_ms=resume_position_ms,
                )
            if states[current_id] not in {"missing", "failed", "completed", "skipped"}:
                self.connection.execute(
                    "UPDATE queue_entries SET state=? WHERE id=? AND queue_id=?",
                    ("completed" if completed else "skipped", current_id, queue_id),
                )
            self.connection.execute(
                "UPDATE queue_entries SET state='queued' "
                "WHERE queue_id=? AND id NOT IN (?,?) "
                "AND state IN ('playing','paused','stopped')",
                (queue_id, current_id, successor_id),
            )
            self.connection.execute(
                "UPDATE queue_entries SET state=? WHERE id=? AND queue_id=?",
                (successor_state, successor_id, queue_id),
            )
            self.connection.execute(
                "INSERT INTO settings(key,value) VALUES('current_entry',?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (str(successor_id),),
            )
            self.connection.execute("COMMIT")
        except BaseException:
            self.connection.execute("ROLLBACK")
            raise

    def normalize_active_queue(self) -> None:
        """Repair stale identities and transient rows without changing content."""
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            queue_id = self._active_queue_id()
            current_row = self.connection.execute(
                "SELECT value FROM settings WHERE key='current_entry'"
            ).fetchone()
            current_id: int | None = None
            if current_row is not None:
                try:
                    candidate = int(current_row[0])
                except (TypeError, ValueError):
                    candidate = None
                if candidate is not None:
                    valid = self.connection.execute(
                        "SELECT 1 FROM queue_entries WHERE id=? AND queue_id=?",
                        (candidate, queue_id),
                    ).fetchone()
                    if valid is not None:
                        current_id = candidate
                if current_id is None:
                    self.connection.execute("DELETE FROM settings WHERE key='current_entry'")

            selected_row = self.connection.execute(
                "SELECT value FROM settings WHERE key='selected_entry'"
            ).fetchone()
            if selected_row is not None:
                try:
                    selected_id = int(selected_row[0])
                except (TypeError, ValueError):
                    selected_id = None
                valid = (
                    selected_id is not None
                    and self.connection.execute(
                        "SELECT 1 FROM queue_entries WHERE id=? AND queue_id=?",
                        (selected_id, queue_id),
                    ).fetchone()
                    is not None
                )
                if not valid:
                    self.connection.execute("DELETE FROM settings WHERE key='selected_entry'")
                    self._selected_identity_invalidated = True

            if current_id is None:
                self.connection.execute(
                    "UPDATE queue_entries SET state='queued' "
                    "WHERE queue_id=? AND state IN ('playing','paused','stopped')",
                    (queue_id,),
                )
            else:
                self.connection.execute(
                    "UPDATE queue_entries SET state='queued' "
                    "WHERE queue_id=? AND id<>? AND state IN ('playing','paused','stopped')",
                    (queue_id, current_id),
                )
            self.connection.execute("COMMIT")
        except BaseException:
            self.connection.execute("ROLLBACK")
            raise

    @staticmethod
    def _canonical_file(path: Path) -> tuple[Path, os.stat_result]:
        canonical = path.expanduser().resolve(strict=True)
        return canonical, canonical.stat()

    def _mark_history_changed(self, path: Path) -> None:
        self._history_revision += 1
        self._history_changes[path.expanduser().resolve(strict=False)] = self._history_revision

    def history_changes_since(self, revision: int) -> tuple[int, set[Path] | None]:
        """Return the current history revision and paths written after ``revision``.

        ``None`` means changes cannot be attributed to paths (another
        connection committed), so callers must revalidate all history.
        """
        data_version = int(self.connection.execute("PRAGMA data_version").fetchone()[0])
        external = self._history_data_version is not None and data_version != self._history_data_version
        self._history_data_version = data_version
        if external or revision < 0:
            return self._history_revision, None
        return self._history_revision, {
            path for path, changed in self._history_changes.items() if changed > revision
        }

    def ensure_media(self, path: Path) -> int:
        canonical, stat = self._canonical_file(path)
        now = datetime.now(UTC).isoformat()
        identity = file_identity(canonical, stat)
        row = self._matching_media(canonical, identity)
        if row:
            if row["volume_uuid"] is None and identity.volume_uuid is not None:
                self.connection.execute(
                    "UPDATE media SET volume_uuid=? WHERE id=?", (identity.volume_uuid, row["id"])
                )
                self._mark_history_changed(canonical)
            return int(row["id"])
        if identity.volume_uuid is None and self.connection.execute(
            "SELECT 1 FROM media WHERE path=? AND inode=? AND size=? AND mtime_ns=? "
            "AND volume_uuid IS NOT NULL LIMIT 1",
            (str(canonical), identity.inode, identity.size, identity.mtime_ns),
        ).fetchone():
            raise RuntimeError("cannot validate saved media volume UUID; history was preserved")
        if identity.volume_uuid is not None and self.connection.execute(
            "SELECT 1 FROM media WHERE path=? AND inode=? AND size=? AND mtime_ns=? "
            "AND volume_uuid IS NULL AND device<>? LIMIT 1",
            (str(canonical), identity.inode, identity.size, identity.mtime_ns, identity.device),
        ).fetchone():
            # Pre-UUID history whose device number has since changed. Creating
            # a fresh row would hide that history and make it a duplicate that
            # explicit recovery must refuse, so fail closed instead.
            raise RuntimeError(
                "saved history predates volume tracking and the disk was renumbered; "
                "run `vlcq recover-history --root <library>` to keep it"
            )
        adopted = self._adopt_grown_media(canonical, identity)
        if adopted is not None:
            return adopted
        cursor =self.connection.execute(
            "INSERT INTO media(path,device,inode,size,mtime_ns,volume_uuid,first_observed,last_observed) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (str(canonical), *identity, now, now),
        )
        if cursor.lastrowid is None:
            raise RuntimeError("failed to create media record")
        self._mark_history_changed(canonical)
        return int(cursor.lastrowid)

    def add_entry(self, path: Path) -> int:
        media_id = self.ensure_media(path)
        queue_id = self._active_queue_id()
        row = self.connection.execute(
            "SELECT q.id,q.media_id FROM queue_entries q JOIN media m ON m.id=q.media_id "
            "WHERE q.queue_id=? AND m.path=?",
            (queue_id, str(path.resolve())),
        ).fetchone()
        if row:
            if int(row["media_id"]) != media_id:
                self.connection.execute(
                    "UPDATE queue_entries SET media_id=?,state='queued' WHERE id=?",
                    (media_id, row["id"]),
                )
            return int(row["id"])
        position = int(
            self.connection.execute(
                "SELECT COALESCE(MAX(position),-1)+1 FROM queue_entries WHERE queue_id=?",
                (queue_id,),
            ).fetchone()[0]
        )
        cursor = self.connection.execute(
            "INSERT INTO queue_entries(queue_id,position,media_id,state) VALUES(?,?,?,'queued')",
            (queue_id, position, media_id),
        )
        if cursor.lastrowid is None:
            raise RuntimeError("failed to create queue entry")
        return int(cursor.lastrowid)

    def queue_entries(self) -> list[QueueEntry]:
        try:
            queue_id = self._active_queue_id()
        except RuntimeError:
            return []
        rows = self.connection.execute(
            "SELECT q.id,q.position,q.media_id,m.path,q.state FROM queue_entries q "
            "JOIN media m ON m.id=q.media_id WHERE q.queue_id=? ORDER BY q.position",
            (queue_id,),
        ).fetchall()
        return [
            QueueEntry(
                int(r["id"]),
                int(r["position"]),
                int(r["media_id"]),
                Path(r["path"]),
                str(r["state"]),
            )
            for r in rows
        ]

    def set_state(self, entry_id: int, state: str) -> None:
        """Set a row directly for compatibility repair and terminal observations."""
        if state not in _VALID_STATES:
            raise ValueError(f"unknown queue state: {state}")
        self.connection.execute("UPDATE queue_entries SET state=? WHERE id=?", (state, entry_id))

    def _reorder_in_transaction(self, ordered_ids: list[int]) -> None:
        for offset, entry_id in enumerate(ordered_ids):
            self.connection.execute(
                "UPDATE queue_entries SET position=? WHERE id=?", (-offset - 1, entry_id)
            )
        for offset, entry_id in enumerate(ordered_ids):
            self.connection.execute(
                "UPDATE queue_entries SET position=? WHERE id=?", (offset, entry_id)
            )

    def reorder(self, ordered_ids: list[int]) -> None:
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            self._reorder_in_transaction(ordered_ids)
            self.connection.execute("COMMIT")
        except BaseException:
            self.connection.execute("ROLLBACK")
            raise

    def append_entries(self, paths: list[Path]) -> None:
        """Atomically append canonical, already-validated paths.

        Existing canonical paths are left in place, which makes repeated Add
        actions idempotent and preserves the active row and unselected order.
        """
        queue_id = self._active_queue_id()
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            existing = {
                str(row["path"]): row
                for row in self.connection.execute(
                    "SELECT q.id,q.media_id,q.state,m.path FROM queue_entries q "
                    "JOIN media m ON m.id=q.media_id WHERE q.queue_id=?",
                    (queue_id,),
                )
            }
            position = int(
                self.connection.execute(
                    "SELECT COALESCE(MAX(position),-1)+1 FROM queue_entries WHERE queue_id=?",
                    (queue_id,),
                ).fetchone()[0]
            )
            for path in paths:
                media_id = self.ensure_media(path)
                key = str(path.resolve())
                row = existing.get(key)
                if row is not None:
                    if int(row["media_id"]) != media_id and row["state"] not in {
                        "playing",
                        "paused",
                    }:
                        self.connection.execute(
                            "UPDATE queue_entries SET media_id=?,state='queued' WHERE id=?",
                            (media_id, row["id"]),
                        )
                    continue
                cursor = self.connection.execute(
                    "INSERT INTO queue_entries(queue_id,position,media_id,state) VALUES(?,?,?,'queued')",
                    (queue_id, position, media_id),
                )
                if cursor.lastrowid is None:
                    raise RuntimeError("failed to create queue entry")
                position += 1
                # Keep duplicate operands idempotent within the same batch.
                existing[key] = {"id": cursor.lastrowid, "media_id": media_id, "state": "queued"}
            self.connection.execute("COMMIT")
        except BaseException:
            self.connection.execute("ROLLBACK")
            raise

    def play_next_entries(self, paths: list[Path]) -> None:
        """Atomically move selected identities into the Play next block."""
        queue_id = self._active_queue_id()
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            rows = self.connection.execute(
                "SELECT q.id,q.position,q.media_id,m.path,q.state FROM queue_entries q "
                "JOIN media m ON m.id=q.media_id WHERE q.queue_id=? ORDER BY q.position",
                (queue_id,),
            ).fetchall()
            by_path = {str(row["path"]): row for row in rows}
            current_id = self.get_current_id()
            active_id = next(
                (
                    int(row["id"])
                    for row in rows
                    if int(row["id"]) == current_id and str(row["state"]) in {"playing", "paused"}
                ),
                None,
            )
            selected_ids: list[int] = []
            for path in paths:
                media_id = self.ensure_media(path)
                key = str(path.resolve())
                row = by_path.get(key)
                if row is not None:
                    if int(row["id"]) == active_id:
                        continue
                    selected_ids.append(int(row["id"]))
                    if int(row["media_id"]) != media_id and row["state"] not in {
                        "playing",
                        "paused",
                    }:
                        self.connection.execute(
                            "UPDATE queue_entries SET media_id=?,state='queued' WHERE id=?",
                            (media_id, row["id"]),
                        )
                else:
                    cursor = self.connection.execute(
                        "INSERT INTO queue_entries(queue_id,position,media_id,state) VALUES(?,?,?,'queued')",
                        (queue_id, len(rows) + len(selected_ids), media_id),
                    )
                    if cursor.lastrowid is None:
                        raise RuntimeError("failed to create queue entry")
                    selected_ids.append(int(cursor.lastrowid))
            # Paths are naturally ordered by QueueService.  Keep all other
            # entries relative to one another and do not move the active item.
            selected_set = set(selected_ids)
            remaining = [int(row["id"]) for row in rows if int(row["id"]) not in selected_set]
            if active_id is not None and active_id in remaining:
                insertion = remaining.index(active_id) + 1
                ordered = remaining[:insertion] + selected_ids + remaining[insertion:]
            else:
                ordered = selected_ids + remaining
            self._reorder_in_transaction(ordered)
            self.connection.execute("COMMIT")
        except BaseException:
            self.connection.execute("ROLLBACK")
            raise

    def remove(self, entry_id: int) -> None:
        self.remove_entries([entry_id])

    def remove_entries(self, entry_ids: list[int]) -> None:
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            queue_id = self._active_queue_id()
            placeholders = ",".join("?" for _ in entry_ids)
            if entry_ids:
                parameters: tuple[object, ...] = (queue_id, *entry_ids)
                self.connection.execute(
                    f"DELETE FROM queue_entries WHERE queue_id=? AND id IN ({placeholders})",
                    parameters,
                )
                self.connection.execute(
                    f"DELETE FROM settings WHERE key IN ('current_entry','selected_entry') "
                    f"AND CAST(value AS INTEGER) IN ({placeholders})",
                    entry_ids,
                )
            self._reorder_in_transaction([e.id for e in self.queue_entries()])
            self.connection.execute("COMMIT")
        except BaseException:
            self.connection.execute("ROLLBACK")
            raise

    @staticmethod
    def _row_identity(row: sqlite3.Row) -> FileIdentity:
        return FileIdentity(
            int(row["device"]), int(row["inode"]), int(row["size"]), int(row["mtime_ns"]),
            row["volume_uuid"],
        )

    def _matching_media(self, path: Path, identity: FileIdentity) -> sqlite3.Row | None:
        rows = self.connection.execute(
            "SELECT * FROM media WHERE path=? AND inode=? AND size=? AND mtime_ns=?",
            (str(path), identity.inode, identity.size, identity.mtime_ns),
        ).fetchall()
        matches = [row for row in rows if self._row_identity(row).matches(identity)]
        if len(matches) > 1 and identity.volume_uuid is not None:
            # A matching volume UUID is stronger evidence than a legacy
            # device-number match (device numbers are reused across mounts).
            # Older versions could leave both for one file; always resolving
            # to the pinned row keeps the choice stable instead of failing
            # every later write.
            pinned: list[sqlite3.Row] = [
                row for row in matches if row["volume_uuid"] == identity.volume_uuid
            ]
            if len(pinned) == 1:
                return pinned[0]
        # Ambiguous identities must not silently choose or combine histories.
        if len(matches) > 1:
            raise RuntimeError("ambiguous media identity; preserve the database and recover explicitly")
        return matches[0] if matches else None

    # A file written in place (a download in progress, a torrent filling a
    # preallocated file) keeps its path, inode and volume while its size and
    # mtime change. Those rows describe one video, so its history must follow
    # the file rather than restart on every write. A different file at the
    # same path (rename-over, delete+recreate) gets a new inode and still
    # starts fresh, as does an identity that shrank or whose mtime moved
    # backwards (downloads only ever grow or fill preallocated space).
    _SAME_FILE_ROWS = (
        "SELECT * FROM media WHERE path=? AND inode=? AND mtime_ns<=? AND size<=? AND {volume} "
        "ORDER BY mtime_ns DESC, size DESC, id DESC"
    )

    def _same_file_rows(self, path: Path, identity: FileIdentity) -> list[sqlite3.Row]:
        parameter: str | int
        if identity.volume_uuid is not None:
            volume, parameter = "volume_uuid=?", identity.volume_uuid
        else:
            volume, parameter = "volume_uuid IS NULL AND device=?", identity.device
        return self.connection.execute(
            self._SAME_FILE_ROWS.format(volume=volume),
            (str(path), identity.inode, identity.mtime_ns, identity.size, parameter),
        ).fetchall()

    def _adopt_grown_media(self, path: Path, identity: FileIdentity) -> int | None:
        rows = self._same_file_rows(path, identity)
        if not rows:
            return None
        survivor = int(rows[0]["id"])
        self.connection.execute("SAVEPOINT adopt_grown_media")
        try:
            self._merge_media_rows(survivor, [int(row["id"]) for row in rows[1:]])
            self.connection.execute(
                "UPDATE media SET device=?,size=?,mtime_ns=?,volume_uuid=? WHERE id=?",
                (identity.device, identity.size, identity.mtime_ns, identity.volume_uuid, survivor),
            )
            self.connection.execute("RELEASE adopt_grown_media")
        except BaseException:
            self.connection.execute("ROLLBACK TO adopt_grown_media")
            self.connection.execute("RELEASE adopt_grown_media")
            raise
        self._mark_history_changed(path)
        return survivor

    def _merge_media_rows(self, survivor: int, others: list[int]) -> None:
        """Fold history rows of one written-in-place file into ``survivor``.

        Nothing observed is dropped: furthest position, completion and
        coverage are unions; the resume point comes from the most recently
        played row; queue entries are repointed. Callers own the transaction.
        """
        if not others:
            return
        ids = [survivor, *others]
        marks = ",".join("?" for _ in ids)
        rows = self.connection.execute(
            f"SELECT * FROM media WHERE id IN ({marks})", ids
        ).fetchall()
        by_id = {int(row["id"]): row for row in rows}
        kept = by_id[survivor]
        played = [row for row in rows if row["last_played_at"] is not None]
        latest_play = max(played, key=lambda row: row["last_played_at"]) if played else kept
        durations = [int(row["duration_ms"]) for row in rows if int(row["duration_ms"]) > 0]
        duration = int(kept["duration_ms"]) if int(kept["duration_ms"]) > 0 else max(durations, default=0)
        initialized = [row["coverage_initialized_at"] for row in rows if row["coverage_initialized_at"]]
        ranges = merge_intervals(
            (int(row[0]), int(row[1]))
            for row in self.connection.execute(
                f"SELECT start_ms,end_ms FROM coverage_ranges WHERE media_id IN ({marks})", ids
            )
        )
        self.connection.execute(
            "UPDATE media SET position_ms=?,duration_ms=?,completion_observed=?,"
            "first_observed=?,last_observed=?,resume_position_ms=?,last_played_at=?,"
            "coverage_initialized_at=? WHERE id=?",
            (
                max(int(row["position_ms"]) for row in rows),
                duration,
                max(int(row["completion_observed"]) for row in rows),
                min(str(row["first_observed"]) for row in rows),
                max(str(row["last_observed"]) for row in rows),
                latest_play["resume_position_ms"],
                latest_play["last_played_at"],
                min(initialized) if initialized else None,
                survivor,
            ),
        )
        other_marks = ",".join("?" for _ in others)
        self.connection.execute(
            f"UPDATE queue_entries SET media_id=? WHERE media_id IN ({other_marks})",
            (survivor, *others),
        )
        self.connection.execute(f"DELETE FROM coverage_ranges WHERE media_id IN ({marks})", ids)
        self.connection.executemany(
            "INSERT INTO coverage_ranges(media_id,start_ms,end_ms) VALUES(?,?,?)",
            ((survivor, start, end) for start, end in ranges),
        )
        self.connection.execute(f"DELETE FROM media WHERE id IN ({other_marks})", others)

    def _consolidate_grown_media(self) -> None:
        """Repair history split by older versions while files were written."""
        groups = self.connection.execute(
            "SELECT path,inode,COALESCE(volume_uuid,'device:'||device) AS volume FROM media "
            "GROUP BY path,inode,volume HAVING COUNT(*)>1"
        ).fetchall()
        if not groups:
            return
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            for group in groups:
                rows = self.connection.execute(
                    "SELECT id,size FROM media WHERE path=? AND inode=? "
                    "AND COALESCE(volume_uuid,'device:'||device)=? "
                    "ORDER BY mtime_ns DESC, size DESC, id DESC",
                    (group["path"], group["inode"], group["volume"]),
                ).fetchall()
                survivor = rows[0]
                self._merge_media_rows(
                    int(survivor["id"]),
                    [int(row["id"]) for row in rows[1:] if int(row["size"]) <= int(survivor["size"])],
                )
            self.connection.execute("COMMIT")
        except BaseException:
            self.connection.execute("ROLLBACK")
            raise

    def media_fingerprint(self, media_id: int) -> FileIdentity:
        row = self.connection.execute(
            "SELECT device,inode,size,mtime_ns,volume_uuid FROM media WHERE id=?", (media_id,)
        ).fetchone()
        if row is None:
            raise RuntimeError("media record not found")
        return self._row_identity(row)

    def refresh_entry_media(self, entry_id: int) -> QueueEntry:
        """Rebind a queue entry to the current identity of its queued path.

        A queued path can legitimately change identity while it waits: a
        download finishes (size/mtime grow), or the file is re-encoded in
        place.  Playback and progress already follow the path's current
        fingerprint, so a stale binding only made queue actions and undo
        refuse a perfectly valid entry.  The old media row and its history are
        left untouched; only the entry's pointer moves (mirroring
        ``add_entry``).  Raises ``OSError`` when the path is gone.
        """
        queue_id = self._active_queue_id()
        row = self.connection.execute(
            "SELECT q.media_id,m.path FROM queue_entries q JOIN media m ON m.id=q.media_id "
            "WHERE q.queue_id=? AND q.id=?",
            (queue_id, entry_id),
        ).fetchone()
        if row is None:
            raise RuntimeError("queue entry not found")
        path = Path(row["path"])
        media_id = self.ensure_media(path)
        if media_id != int(row["media_id"]):
            self.connection.execute(
                "UPDATE queue_entries SET media_id=? WHERE id=? AND queue_id=?",
                (media_id, entry_id, queue_id),
            )
        entry = next((item for item in self.queue_entries() if item.id == entry_id), None)
        if entry is None:
            raise RuntimeError("queue entry not found")
        return entry

    def restore_entries(self, rows: list[dict[str, int | str]], ordered_ids: list[int]) -> None:
        """Restore a previously removed set in one transaction."""
        queue_id = self._active_queue_id()
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            existing_ids = {
                int(row["id"])
                for row in self.connection.execute(
                    "SELECT id FROM queue_entries WHERE queue_id=?", (queue_id,)
                )
            }
            if existing_ids.intersection(int(row["id"]) for row in rows):
                raise RuntimeError("undo snapshot conflicts with the current queue")
            for row in rows:
                if int(row["queue_id"]) != queue_id:
                    raise RuntimeError("undo snapshot belongs to another library")
                self.connection.execute(
                    "INSERT INTO queue_entries(id,queue_id,position,media_id,state) "
                    "VALUES(?,?,?,?,?)",
                    (
                        int(row["id"]),
                        queue_id,
                        -1000000 - len(ordered_ids) - int(row["id"]),
                        int(row["media_id"]),
                        str(row["state"]),
                    ),
                )
            all_ids = {
                int(row["id"])
                for row in self.connection.execute(
                    "SELECT id FROM queue_entries WHERE queue_id=?", (queue_id,)
                )
            }
            if set(ordered_ids) != all_ids:
                raise RuntimeError("undo snapshot does not describe the current queue")
            self._reorder_in_transaction(ordered_ids)
            self.connection.execute("COMMIT")
        except BaseException:
            self.connection.execute("ROLLBACK")
            raise

    def merge_progress(
        self,
        path: Path,
        position_ms: int,
        duration_ms: int,
        completed: bool = False,
        *,
        resume_position_ms: int | None = None,
        trustworthy: bool = True,
        allow_resume_reset: bool = False,
        played_at: str | None = None,
    ) -> None:
        """Merge an observation without conflating resume and furthest history.

        The default remains compatible with the v1 API: the supplied position
        increases the historical maximum.  A zero observation never erases a
        known resume point unless the caller explicitly authorizes a reset.
        Duration is the latest positive reading, not the maximum: VLC refines
        its length estimate for unindexed media, and a single inflated
        estimate must not permanently depress coverage percentages.
        """
        media_id = self.ensure_media(path)
        now = played_at or datetime.now(UTC).isoformat()
        position = max(0, int(position_ms))
        duration = max(0, int(duration_ms))
        candidate = position if resume_position_ms is None else max(0, int(resume_position_ms))
        row = self.connection.execute(
            "SELECT resume_position_ms FROM media WHERE id=?", (media_id,)
        ).fetchone()
        existing_resume = row[0] if row is not None else None
        resume_update: int | None = None
        update_resume = False
        if trustworthy and (allow_resume_reset or candidate > 0 or existing_resume is None):
            resume_update = candidate
            update_resume = True
        if update_resume:
            self.connection.execute(
                "UPDATE media SET position_ms=MAX(position_ms,?), duration_ms=CASE WHEN ?>0 THEN ? ELSE duration_ms END, "
                "completion_observed=MAX(completion_observed,?), last_observed=?, "
                "resume_position_ms=?, last_played_at=? WHERE id=?",
                (position, duration, duration, int(completed), now, resume_update, now, media_id),
            )
        elif trustworthy:
            self.connection.execute(
                "UPDATE media SET position_ms=MAX(position_ms,?), duration_ms=CASE WHEN ?>0 THEN ? ELSE duration_ms END, "
                "completion_observed=MAX(completion_observed,?), last_observed=?, "
                "last_played_at=? WHERE id=?",
                (position, duration, duration, int(completed), now, now, media_id),
            )
        else:
            self.connection.execute(
                "UPDATE media SET position_ms=MAX(position_ms,?), duration_ms=CASE WHEN ?>0 THEN ? ELSE duration_ms END, "
                "completion_observed=MAX(completion_observed,?), last_observed=? WHERE id=?",
                (position, duration, duration, int(completed), now, media_id),
            )
        self._mark_history_changed(path)

    def set_resume_position(
        self,
        path: Path,
        position_ms: int,
        duration_ms: int = 0,
        *,
        completed: bool = False,
        played_at: str | None = None,
    ) -> None:
        """Record a confirmed resume point, including an intentional zero."""
        self.merge_progress(
            path,
            position_ms,
            duration_ms,
            completed,
            resume_position_ms=position_ms,
            allow_resume_reset=True,
            played_at=played_at,
        )

    def merge_coverage(
        self,
        path: Path,
        ranges: Iterable[tuple[int, int]],
        duration_ms: int = 0,
        *,
        initialized_at: str | None = None,
    ) -> None:
        """Merge confirmed half-open ranges for the path's current fingerprint."""
        additions = merge_intervals(ranges)
        now = initialized_at or datetime.now(UTC).isoformat()
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            media_id = self.ensure_media(path)
            existing = [
                (int(row[0]), int(row[1]))
                for row in self.connection.execute(
                    "SELECT start_ms,end_ms FROM coverage_ranges WHERE media_id=? ORDER BY start_ms",
                    (media_id,),
                )
            ]
            merged = merge_intervals((*existing, *additions))
            self.connection.execute("DELETE FROM coverage_ranges WHERE media_id=?", (media_id,))
            self.connection.executemany(
                "INSERT INTO coverage_ranges(media_id,start_ms,end_ms) VALUES(?,?,?)",
                ((media_id, start, end) for start, end in merged),
            )
            self.connection.execute(
                "UPDATE media SET coverage_initialized_at=COALESCE(coverage_initialized_at,?), "
                "duration_ms=CASE WHEN ?>0 THEN ? ELSE duration_ms END WHERE id=?",
                (now, max(0, int(duration_ms)), max(0, int(duration_ms)), media_id),
            )
            self.connection.execute("COMMIT")
            self._mark_history_changed(path)
        except BaseException:
            self.connection.execute("ROLLBACK")
            raise

    def initialize_coverage(self, path: Path, duration_ms: int = 0) -> None:
        self.merge_coverage(path, (), duration_ms)

    def coverage_ranges_for_media(self, media_id: int) -> tuple[tuple[int, int], ...]:
        return tuple(
            (int(row[0]), int(row[1]))
            for row in self.connection.execute(
                "SELECT start_ms,end_ms FROM coverage_ranges WHERE media_id=? ORDER BY start_ms",
                (media_id,),
            )
        )

    def progress_for(self, path: Path) -> dict[str, Any]:
        media_id = self.ensure_media(path.resolve())
        row = self.connection.execute(
            "SELECT position_ms,duration_ms,completion_observed,last_observed,"
            "resume_position_ms,last_played_at,first_observed,coverage_initialized_at "
            "FROM media WHERE id=?",
            (media_id,),
        ).fetchone()
        if row is None:
            raise RuntimeError("media record disappeared")
        result = dict(row)
        ranges = self.coverage_ranges_for_media(media_id)
        result["coverage_ranges"] = ranges
        result["coverage_ms"] = (
            clipped_coverage_ms(ranges, int(row["duration_ms"]))
            if row["coverage_initialized_at"] is not None
            else None
        )
        return result

    def _projection(self, row: sqlite3.Row, path: Path) -> HistoryProjection:
        return HistoryProjection(
            path=path,
            media_id=int(row["id"]),
            position_ms=int(row["position_ms"]),
            resume_position_ms=(
                None if row["resume_position_ms"] is None else int(row["resume_position_ms"])
            ),
            duration_ms=int(row["duration_ms"]),
            completion_observed=bool(row["completion_observed"]),
            first_observed=str(row["first_observed"]) if row["first_observed"] else None,
            last_observed=str(row["last_observed"]) if row["last_observed"] else None,
            last_played_at=str(row["last_played_at"]) if row["last_played_at"] else None,
            coverage_initialized_at=(
                str(row["coverage_initialized_at"]) if row["coverage_initialized_at"] else None
            ),
            coverage_ranges=(ranges := self.coverage_ranges_for_media(int(row["id"]))),
            coverage_ms=(
                clipped_coverage_ms(ranges, int(row["duration_ms"]))
                if row["coverage_initialized_at"] is not None
                else None
            ),
        )

    def history_for(
        self, path: Path, root: str | Path | Sequence[Path] | None = None
    ) -> HistoryProjection | None:
        """Return history only for the file's current fingerprint.

        This method intentionally never calls ``ensure_media``.  Browsing a
        never-played file therefore cannot create a media row or timestamp.
        """
        projections = self.history_for_paths([path], root=root)
        return projections.get(path.expanduser().resolve(strict=False))

    def history_for_identities(
        self,
        identities: Iterable[tuple[Path, FileIdentity]],
    ) -> dict[Path, HistoryProjection]:
        """Read history for already-validated identities without filesystem I/O.

        Callers that validate files asynchronously can hand the owning SQLite
        thread only canonical paths and fingerprints.  Keeping the SELECT
        separate from validation prevents rendering from doing blocking stat
        calls while also preserving the connection's thread ownership.
        """
        result: dict[Path, HistoryProjection] = {}
        for path, fingerprint in identities:
            row = self._matching_media(path, fingerprint)
            if row is not None:
                result[path] = self._projection(row, path)
        return result

    def history_for_paths(
        self, paths: Iterable[Path], *, root: str | Path | Sequence[Path] | None = None
    ) -> dict[Path, HistoryProjection]:
        """Bulk, read-only history lookup keyed by canonical current paths."""
        base: Path | tuple[Path, ...] | None
        if root is None:
            base = None
        elif isinstance(root, (str, Path)):
            base = canonical_root(root)
        else:
            base = canonical_roots(root)
        identities: list[tuple[Path, FileIdentity]] = []
        for raw_path in paths:
            path = Path(raw_path).expanduser().resolve(strict=False)
            if base is not None and not is_beneath(path, base):
                continue
            try:
                stat = path.stat()
                if path.is_file():
                    identities.append((path, file_identity(path, stat)))
            except (OSError, RuntimeError):
                continue
        return self.history_for_identities(identities)

    # Descriptive alias used by rendering code and external integrations.
    def history_projection(
        self, paths: Iterable[Path], *, root: str | Path | Sequence[Path] | None = None
    ) -> dict[Path, HistoryProjection]:
        return self.history_for_paths(paths, root=root)

    def export_progress(
        self, root: str | Path, watched_percent: int = 80, *, threshold: int | None = None
    ) -> dict[str, dict[str, Any]]:
        """Export the stable version-1 document records for a confined root.

        ``threshold`` is an explicit spelling accepted by integrations; the
        positional ``watched_percent`` keeps the existing API compatible.
        Exporting is read-only and deliberately does not call ``ensure_media``.
        """
        if threshold is not None:
            watched_percent = threshold
        if not 1 <= int(watched_percent) <= 100:
            raise ValueError("watched threshold must be an integer from 1 through 100")
        base = canonical_root(root)
        records: dict[str, dict[str, Any]] = {}
        for row in self.connection.execute(
            "SELECT id,path,device,inode,size,mtime_ns,volume_uuid,position_ms,duration_ms,"
            "completion_observed,last_observed,coverage_initialized_at FROM media "
            "WHERE position_ms>0 OR completion_observed=1 OR coverage_initialized_at IS NOT NULL"
        ):
            path = Path(row["path"])
            try:
                canonical = path.resolve(strict=True)
                stat = canonical.stat()
                fingerprint = file_identity(canonical, stat)
            except (OSError, RuntimeError):
                continue
            if (
                canonical != path or not canonical.is_file() or not is_beneath(canonical, base)
                or not self._row_identity(row).matches(fingerprint)
            ):
                continue
            try:
                # Export the same row every other reader resolves to.
                chosen = self._matching_media(canonical, fingerprint)
            except RuntimeError:
                continue
            if chosen is None or int(chosen["id"]) != int(row["id"]):
                continue
            relative = canonical.relative_to(base).as_posix()
            duration = int(row["duration_ms"])
            position = int(row["position_ms"])
            initialized = row["coverage_initialized_at"] is not None
            ranges = self.coverage_ranges_for_media(int(row["id"])) if initialized else ()
            covered = clipped_coverage_ms(ranges, duration) if initialized else None
            records[relative] = {
                "positionMs": position,
                "durationMs": duration,
                "watchedPercent": min(100, round(position * 100 / duration)) if duration else 0,
                "completionObserved": is_watched(
                    position,
                    duration,
                    completion_observed=bool(row["completion_observed"]),
                    threshold=watched_percent,
                ),
                "observedAt": row["last_observed"],
                "coverageMs": covered,
                "coveragePercent": (
                    coverage_percentage(covered, duration) if covered is not None else None
                ),
                "coverageWatched": (
                    coverage_is_watched(covered, duration, threshold=watched_percent)
                    if covered is not None and duration > 0
                    else None
                ),
            }
        return dict(sorted(records.items()))
