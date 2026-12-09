from __future__ import annotations

import argparse
import asyncio
import inspect
import json
import sqlite3
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

from .config import database_path, ffprobe_diagnostic, resolve_watched_percent
from .database import Database, DatabaseMigrationError
from .downloads import QBittorrentDownloads, downloads_enabled
from .finder import resolve_handoff
from .ipc import ControllerBusy, ControllerLock
from .paths import PathError, canonical_root, canonical_roots, common_root, validate_video
from .queue import QueueService
from .recovery import recover_history
from .subtitles import SubtitleDiscovery
from .tui import VLCQApp


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(
        prog="vlcq",
        description="Folder-first deterministic VLC queue",
        epilog=(
            "Historical watched coverage uses VLCQ_WATCHED_PERCENT "
            "(whole 1-100, default 80)."
        ),
    )
    result.add_argument("--database", type=Path, default=None, help=argparse.SUPPRESS)
    sub = result.add_subparsers(dest="command")
    for command in ("play", "add"):
        item = sub.add_parser(
            command,
            help=f"{command} one or more library folders, or explicit videos",
            description=(
                "Several folders open together as one library (for example, TV and "
                "movies); the first one names the queue. The library is remembered "
                "for later commandless runs."
            ) if command == "play" else None,
        )
        item.add_argument("paths", nargs="+", type=Path)
        item.add_argument(
            "--no-vlc", action="store_true", help="do not launch VLC (testing/offline browsing)"
        )
    sub.add_parser("resume", help="resume the most recent queue").add_argument(
        "--no-vlc", action="store_true"
    )
    doctor = sub.add_parser("doctor", help="diagnose local vlcq dependencies")
    doctor.add_argument("--json", action="store_true", help="print a machine-readable diagnostic")
    inspect_subtitles = sub.add_parser(
        "inspect-subtitles", aliases=["inspect"], help="inspect local subtitles without starting VLC"
    )
    inspect_subtitles.add_argument("path", type=Path)
    inspect_subtitles.add_argument("--root", required=True, type=Path)
    inspect_subtitles.add_argument("--json", action="store_true", help="print a machine-readable document")
    progress = sub.add_parser("progress", help="export playback progress")
    progress.add_argument("--root", required=True, type=Path)
    progress.add_argument("--json", action="store_true", required=True)
    recovery = sub.add_parser(
        "recover-history", help="preview legacy history recovery after filesystem device renumbering"
    )
    recovery.add_argument("--root", required=True, type=Path)
    recovery.add_argument(
        "--apply", action="store_true",
        help="back up the database and explicitly trust unique path/inode/size/mtime matches",
    )
    finder = sub.add_parser(
        "finder-handoff", help="accept Finder/Automator folder or file selections"
    )
    finder.add_argument("paths", nargs="+")
    finder.add_argument("--no-vlc", action="store_true")
    return result


def _resolve_paths(
    values: list[Path],
    existing_root: Path | None = None,
    existing_extra_roots: Sequence[Path] = (),
) -> tuple[Path, tuple[Path, ...] | None, list[Path]]:
    """Resolve command operands without allowing files to escape an open library.

    Directory operands are an intentional library change: one or more
    folders become the library's roots, the first being the primary one.
    Explicit files are different: once a library exists they must be
    validated beneath one of its roots, rather than allowing their nearest
    common parent to silently replace the active queue.

    Returns the primary root, the extra roots to save (``None`` keeps the
    saved ones) and the validated explicit files.
    """
    if values and all(value.is_dir() for value in values):
        roots = canonical_roots(values)
        return roots[0], roots[1:], []
    if any(value.is_dir() for value in values):
        raise PathError("open folders separately from explicit video files")
    if existing_root is not None:
        roots = (canonical_root(existing_root), *existing_extra_roots)
        return roots[0], None, [validate_video(value, roots) for value in values]
    root = common_root(values)
    return root, (), [validate_video(value, root) for value in values]


def _available_extra_roots(database: Database, root: Path) -> tuple[Path, ...]:
    """Saved extra roots that still exist and do not overlap the primary root."""
    result: list[Path] = []
    for extra in database.get_extra_roots():
        try:
            result.append(canonical_roots([root, *result, extra])[-1])
        except PathError:
            continue
    return tuple(result)


def _choose_root() -> Path | None:
    """Open the native macOS folder chooser for a commandless first run."""
    script = 'POSIX path of (choose folder with prompt "Choose the vlcq library folder")'
    try:
        result = subprocess.run(
            ["/usr/bin/osascript", "-e", script],
            check=False,
            capture_output=True,
            text=True,
            timeout=120,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0 or not result.stdout.strip():
        return None
    return Path(result.stdout.strip())


def main(argv: Sequence[str] | None = None) -> int:
    args = parser().parse_args(argv)
    db_path: Path = args.database if args.database is not None else database_path()
    try:
        # Resolve policy before opening the database so a bad environment
        # setting cannot mutate queue, history, or media state.
        watched_percent = resolve_watched_percent()
        if args.command == "doctor":
            ready, message = ffprobe_diagnostic()
            # Download progress is optional: report it without affecting the exit code.
            downloads_ready, downloads_message = QBittorrentDownloads().describe()
            if args.json:
                print(json.dumps(
                    {
                        "ffprobe": ready,
                        "message": message,
                        "downloads": downloads_ready,
                        "downloads_message": downloads_message,
                    },
                    sort_keys=True,
                ))
            else:
                print(message)
                print(downloads_message)
            return 0 if ready else 2
        if args.command in {"inspect-subtitles", "inspect"}:
            inspect_root = canonical_root(args.root)
            path = validate_video(args.path, inspect_root)
            candidates = asyncio.run(SubtitleDiscovery(root=inspect_root).discover(path))
            inspect_document: list[dict[str, object]] = [
                {
                    "source": candidate.source,
                    "language": candidate.language,
                    "title": candidate.title,
                    "variant": candidate.sidecar_variant,
                    "characteristics": list(candidate.characteristics),
                }
                for candidate in candidates
            ]
            if args.json:
                print(json.dumps(inspect_document, sort_keys=True))
            else:
                for item in inspect_document:
                    raw_traits = item["characteristics"]
                    traits = raw_traits if isinstance(raw_traits, list) else []
                    label = " · ".join(
                        str(value)
                        for value in (
                            item["source"],
                            item["language"] or "unknown language",
                            item["variant"] or item["title"] or "unnamed",
                            ", ".join(value for value in traits if isinstance(value, str)),
                        )
                        if value
                    )
                    print(label)
            return 0
        if args.command == "recover-history":
            print(json.dumps(recover_history(db_path, args.root, apply=args.apply), indent=2))
            return 0
        if args.command == "progress":
            progress_root = canonical_root(args.root)
            database = Database(db_path)
            try:
                document = {
                    "version": 1,
                    "root": str(progress_root),
                    "records": database.export_progress(progress_root, watched_percent),
                }
                print(json.dumps(document, indent=2, sort_keys=True))
            finally:
                database.close()
            return 0

        lock_path = db_path.with_suffix(".lock")
        with ControllerLock(lock_path):
            database = Database(db_path)
            try:
                root: Path
                extra_roots: tuple[Path, ...] | None = None
                selected: list[Path]
                saved_root = database.get_root()
                active_saved_root = (
                    saved_root.resolve() if saved_root is not None and saved_root.is_dir() else None
                )
                saved_extra_roots = (
                    _available_extra_roots(database, active_saved_root)
                    if active_saved_root is not None
                    else ()
                )
                if args.command is None:
                    if active_saved_root is not None:
                        root = active_saved_root
                    else:
                        chosen_root = _choose_root()
                        if chosen_root is None:
                            raise PathError("no library folder was selected")
                        root = canonical_root(chosen_root)
                    selected = []
                elif args.command == "resume":
                    saved_root = database.get_root()
                    if saved_root is None or not saved_root.is_dir():
                        raise PathError("there is no resumable library root")
                    root = saved_root
                    selected = []
                elif args.command == "finder-handoff":
                    root, selected = resolve_handoff(args.paths)
                    # Finder folders intentionally change the root, but an
                    # explicit file selection must stay inside an existing
                    # library.  Validate before queue.open so a rejected
                    # selection cannot replace the active root.
                    if selected and active_saved_root is not None:
                        root = active_saved_root
                        selected = [
                            validate_video(path, (root, *saved_extra_roots)) for path in selected
                        ]
                    elif not selected:
                        extra_roots = ()
                else:
                    root, extra_roots, selected = _resolve_paths(
                        args.paths, active_saved_root, saved_extra_roots
                    )
                queue = QueueService(database, watched_percent)
                queue.open(root, extra_roots)
                if selected:
                    queue.add(selected)
                app_kwargs: dict[str, object] = {
                    "root": root,
                    "database": database,
                    "no_vlc": getattr(args, "no_vlc", False),
                    "autoplay": args.command == "play" and bool(selected),
                }
                # Keep compatibility with small injected app doubles used by
                # integrations while passing the resolved policy to vlcq's
                # actual TUI constructor.
                if "watched_percent" in inspect.signature(VLCQApp).parameters:
                    app_kwargs["watched_percent"] = watched_percent
                if downloads_enabled() and "downloads" in inspect.signature(VLCQApp).parameters:
                    app_kwargs["downloads"] = QBittorrentDownloads()
                app = VLCQApp(**app_kwargs)  # type: ignore[arg-type]
                # Preserve the identity of explicit CLI operands so startup
                # autoplay cannot accidentally target an older queue index.
                app.autoplay_target_paths = list(selected)
                if args.command == "resume":
                    # Keep the constructor compatible with integrations that
                    # provide their own app class while still making the
                    # command's interactive resume policy explicit.
                    app.resume_command = True
                app.run()
            finally:
                database.close()
        return 0
    except DatabaseMigrationError as exc:
        print(f"vlcq: {exc}", file=sys.stderr)
        return 2
    except (
        PathError,
        ControllerBusy,
        OSError,
        ValueError,
        RuntimeError,
        sqlite3.DatabaseError,
    ) as exc:
        print(f"vlcq: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
