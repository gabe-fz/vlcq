from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Callable
from pathlib import Path

from .models import HistoryProjection, QueueEntry, VLCStatus
from .paths import VIDEO_EXTENSIONS, is_beneath
from .progress import (
    COVERAGE_MAX_GAP_SECONDS,
    PlaybackCoverageAccumulator,
    PlaybackObservation,
)
from .queue import QueueService
from .subtitles import (
    SubtitleCandidate,
    SubtitleChoice,
    SubtitleDescriptor,
    SubtitleDiscovery,
    SubtitleDiscoveryError,
    SubtitleSnapshot,
    SubtitleTarget,
    SubtitleTrack,
    associate_sidecars,
    choose_english_candidate,
    choose_english_track,
    match_remembered_candidate,
    match_remembered_track,
)
from .vlc import VLCClient, VLCError, VLCPlaylistItem, VLCProcess

NATURAL_END_WINDOW_MS = 3_000
NATURAL_TRANSITION_TIMING_TOLERANCE_SECONDS = 1.5


class ResumeChoiceRequired(VLCError):
    def __init__(self, offer: ResumeOffer) -> None:
        self.offer = offer
        label = "furthest recorded progress" if offer.legacy_fallback else "last position"
        super().__init__(f"choose Resume from {label}, Start over, or Cancel")


class ResumeOffer:
    def __init__(self, history: HistoryProjection | None, watched_percent: int = 80) -> None:
        if not 1 <= int(watched_percent) <= 100:
            raise ValueError("watched threshold must be an integer from 1 through 100")
        self.history = history
        self.watched_percent = int(watched_percent)
        self.legacy_fallback = (
            history is not None and history.fallback_resume_position_ms is not None
        )
        if history is None:
            self.position_ms = 0
            self.duration_ms = 0
            self.completed = False
        else:
            self.position_ms = (
                history.resume_position_ms
                if history.resume_position_ms is not None
                else history.fallback_resume_position_ms or 0
            )
            self.duration_ms = history.duration_ms
            self.completed = history.coverage_watched(self.watched_percent)
            if (
                history.completion_observed
                and self.duration_ms > 0
                and self.position_ms >= self.duration_ms - NATURAL_END_WINDOW_MS
            ):
                # A natural end keeps the last pre-end poll as the stored
                # position (the Queue bar shows it); offering to resume there
                # would finish the video immediately, so start from zero.
                self.position_ms = 0

    @property
    def usable_resume(self) -> bool:
        return (
            self.history is not None
            and self.history.resume_position_ms is not None
            and self.position_ms > 0
        )


class PlaybackController:
    """Own the ordering boundary between VLC observations and queue state."""

    def __init__(
        self,
        queue: QueueService,
        process: VLCProcess | None = None,
        watched_percent: int | None = None,
        subtitle_discovery: SubtitleDiscovery | None = None,
    ) -> None:
        self.queue = queue
        self.watched_percent = (
            queue.watched_percent if watched_percent is None else int(watched_percent)
        )
        if not 1 <= self.watched_percent <= 100:
            raise ValueError("watched threshold must be an integer from 1 through 100")
        self.process = process or VLCProcess()
        # Keep this injectable so offline probing is testable and so legacy
        # controller integrations can continue to provide VLC-only behavior.
        self.subtitle_discovery = subtitle_discovery
        self.client: VLCClient | None = None
        self.status = VLCStatus("unavailable")
        self._poll_task: asyncio.Task[None] | None = None
        self._running = False
        self._near_end_seen = False
        self._generation = 0
        self._coverage = PlaybackCoverageAccumulator()
        self._transition_lock = asyncio.Lock()
        self._last_valid_status: VLCStatus | None = None
        self.active_vlc_id: str | None = None
        self.staged_vlc_id: str | None = None
        self.staged_queue_id: int | None = None
        self.staged_path: Path | None = None
        self._active_queue_id: int | None = None
        self._window_signature: tuple[int | None, int | None] | None = None
        self._playlist_sync_invalidated = True
        self.last_error: str | None = None
        self.subtitle_error: str | None = None
        self._subtitle_generation = -1
        self._subtitle_attempts = 0
        self._subtitle_automatic_done = False
        self._subtitle_explicit_done = False
        self._subtitle_explicit_requested = False
        self._subtitle_choice: SubtitleChoice | None = None
        self._subtitle_attached_paths: set[Path] = set()
        self._subtitle_sidecar_track_ids: dict[Path, str] = {}
        self._subtitle_sidecar_baselines: dict[Path, set[str]] = {}
        self._subtitle_legacy_fallback_paths: set[Path] = set()
        self.subtitle_retry_limit = 3
        self.observation_timeout = 0.75
        self.readiness_timeout = 3.0
        # A live, owned VLC can miss a status reply while it opens media or is
        # briefly busy; only consecutive failures retire the connection.
        self.poll_timeout = 2.0
        self.poll_failure_limit = 3
        self.poll_retry_delay = 0.5
        # Non-VLC failures while recording an observation (for example a
        # briefly locked database) are reported without dropping VLC.
        self.observation_error: str | None = None
        # The most recent history-save failure during the current poll tick.
        self._history_failure: str | None = None
        # Set while VLC plays something outside the vlcq window (for example
        # a file the user opened in VLC). The connection is kept; tracking,
        # history and auto-advance pause until a queue item plays again.
        self.foreign_media = False
        self.foreign_notice: str | None = None

    @property
    def playback_generation(self) -> int:
        return self._generation

    @property
    def current_subtitle_choice(self) -> SubtitleChoice | None:
        return self._subtitle_choice

    def _ensure_subtitle_generation_state(self) -> None:
        if self._subtitle_generation == self._generation:
            return
        self._subtitle_generation = self._generation
        self._subtitle_attempts = 0
        self._subtitle_automatic_done = False
        self._subtitle_explicit_done = False
        self._subtitle_explicit_requested = False
        self._subtitle_choice = None
        self._subtitle_attached_paths.clear()
        self._subtitle_sidecar_track_ids.clear()
        self._subtitle_sidecar_baselines.clear()
        self._subtitle_legacy_fallback_paths.clear()
        self.subtitle_error = None

    def reset_subtitle_policy(self) -> None:
        """Allow a preference toggle to request one fresh automatic attempt."""
        self._ensure_subtitle_generation_state()
        if not self._subtitle_explicit_done:
            self._subtitle_attempts = 0
            self._subtitle_automatic_done = False
            self.subtitle_error = None

    async def _run_database_operation[Result](self, operation: Callable[[], Result]) -> Result:
        return await asyncio.to_thread(self.queue.database.run_serialized, operation)

    async def _record_history(self, operation: Callable[[], object], path: Path) -> bool:
        """Persist playback history; report failure without treating it as VLC loss.

        A file that is genuinely gone still raises ``FileNotFoundError`` so the
        caller can mark the entry missing. Anything else (including a
        transient ESTALE while the file is being written) is recorded as a
        history failure and playback tracking continues on the next poll.
        """
        try:
            await self._run_database_operation(operation)
        except FileNotFoundError:
            if not path.is_file():
                raise
            self._history_failure = "Playback history not saved: file changed while saving"
            return False
        except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
            self._history_failure = f"Playback history not saved: {exc}"
            return False
        return True

    async def start(self) -> None:
        """Connect exactly once and own exactly one polling task."""
        async with self._transition_lock:
            await self._connect_locked()

    async def _connect_locked(self, *, restart: bool = False) -> None:
        if restart:
            await self.process.stop()
        client = await self.process.start()
        if client is not self.client:
            self.client = client
            self.status = VLCStatus("unavailable")
            self._last_valid_status = None
            self._invalidate_playlist_window()
            self._generation += 1
        self.last_error = None
        self._running = True
        if self._poll_task is None or self._poll_task.done():
            self._poll_task = asyncio.create_task(self._poll())

    def _owned_process_alive(self) -> bool:
        """Whether the supervised VLC process is known to still be running."""
        process = getattr(self.process, "process", None)
        return process is not None and getattr(process, "returncode", 0) is None

    async def _current_is_loaded_locked(self, entry: QueueEntry) -> bool:
        """Persisted playing/paused state alone does not prove VLC is still alive."""
        client = self.client
        if client is None:
            return False
        method = getattr(client, "status", None)
        if not callable(method):
            return self.status.state in {"playing", "paused"}
        try:
            status = await asyncio.wait_for(method(), self.observation_timeout)
        except TimeoutError:
            # A slow reply from a live player is not proof the media is gone;
            # concluding so would reload (and visibly restart) the video.
            if not self._owned_process_alive():
                return False
            try:
                status = await asyncio.wait_for(method(), self.readiness_timeout)
            except (VLCError, OSError, RuntimeError):
                return False
        except (VLCError, OSError, RuntimeError):
            return False
        if status.state not in {"playing", "paused"} or not self._same_path(status.path, entry.path):
            return False
        self.status = status
        await self._sync_queue_state(status, entry.path)
        return True

    async def reconnect(self) -> None:
        # ``start`` is the idempotent lifecycle boundary and deliberately does
        # not select or autoplay any queue item.
        await self.start()

    def _same_path(self, left: Path | None, right: Path | None) -> bool:
        if left is None or right is None:
            return left is right
        try:
            return left.resolve() == right.resolve()
        except (OSError, RuntimeError):
            return False

    def _current_expected_path(self) -> Path | None:
        current = self.queue.current()
        return current.path if current is not None else None

    def _reset_playback_evidence(self) -> None:
        self._coverage.reset()
        self._near_end_seen = False

    def _invalidate_playlist_window(self) -> None:
        """Forget ephemeral VLC identities after reconnects and failures."""
        self._reset_playback_evidence()
        self.active_vlc_id = None
        self.staged_vlc_id = None
        self.staged_queue_id = None
        self.staged_path = None
        self._active_queue_id = None
        self._window_signature = None
        self._playlist_sync_invalidated = True

    def _next_eligible_entry(self) -> QueueEntry | None:
        """Return the first safe, existing successor without adopting bad rows."""
        current = self.queue.current()
        if current is None or self.queue.root is None:
            return None
        entries = self.queue.entries()
        try:
            start = next(index for index, entry in enumerate(entries) if entry.id == current.id)
        except StopIteration:
            return None
        root = self.queue.roots
        for entry in entries[start + 1 :]:
            try:
                canonical = entry.path.expanduser().resolve(strict=False)
            except (OSError, RuntimeError):
                continue
            if not is_beneath(canonical, root):
                # Keep an unsafe database row visible and untouched.
                continue
            if not canonical.is_file():
                if entry.state != "missing":
                    self.queue.database.set_state(entry.id, "missing")
                continue
            if canonical.suffix.casefold() not in VIDEO_EXTENSIONS:
                continue
            return entry
        return None

    async def _playlist_items(self) -> list[VLCPlaylistItem] | None:
        client = self.client
        if client is None:
            raise VLCError("VLC is not connected")
        method = getattr(client, "playlist", None)
        if not callable(method):
            # Older injected fakes expose only play/command. They cannot
            # provide native Next, but remain usable for the legacy controller
            # behavior and unit tests that do not model VLC's playlist.
            return None
        items = await method()
        if not isinstance(items, list) or not all(
            isinstance(item, VLCPlaylistItem) for item in items
        ):
            raise VLCError("VLC returned malformed playlist identities")
        return items

    async def _synchronize_playlist_window_locked(self, *, force: bool = False) -> None:
        """Make VLC contain exactly the current item and one safe successor."""
        current = self.queue.current()
        successor = self._next_eligible_entry()
        signature = (
            current.id if current is not None else None,
            successor.id if successor else None,
        )
        if (
            not force
            and not self._playlist_sync_invalidated
            and signature == self._window_signature
        ):
            return
        client = self.client
        if client is None:
            raise VLCError("VLC is not connected")
        if current is None:
            clear_playlist = getattr(client, "clear_playlist", None)
            if callable(clear_playlist):
                cleared = await clear_playlist()
            else:
                command = getattr(client, "command", None)
                if callable(command):
                    cleared = await command("pl_empty")
                else:
                    items = await self._playlist_items()
                    remove = getattr(client, "remove", None)
                    if items is None or not callable(remove):
                        raise VLCError("VLC playlist controls are unavailable")
                    for item in items:
                        await remove(item.playlist_id)
                    cleared = None
            self._invalidate_playlist_window()
            if isinstance(cleared, VLCStatus):
                self.status = VLCStatus(
                    "stopped", cleared.position_ms, cleared.duration_ms
                )
            else:
                self.status = VLCStatus("stopped")
            self._last_valid_status = self.status
            self._window_signature = signature
            self._playlist_sync_invalidated = False
            self.last_error = None
            return

        items = await self._playlist_items()
        if items is None:
            self._window_signature = signature
            self._playlist_sync_invalidated = False
            self.last_error = None
            self.active_vlc_id = self.status.playlist_id
            self._active_queue_id = current.id
            self.staged_queue_id = successor.id if successor is not None else None
            self.staged_path = successor.path if successor is not None else None
            self.staged_vlc_id = None
            return

        if (
            not items
            and self.status.state == "stopped"
            and self.status.path is None
            and self.status.playlist_id is None
        ):
            # A newly connected VLC instance (or one whose playlist the user
            # cleared) is intentionally idle even when the database retains a
            # current queue identity. Reconnect must not load or autoplay that
            # item; an explicit play action will replace the empty playlist and
            # establish fresh ephemeral identities.
            self.active_vlc_id = None
            self.staged_vlc_id = None
            self.staged_queue_id = None
            self.staged_path = None
            self._active_queue_id = None
            self._window_signature = signature
            self._playlist_sync_invalidated = False
            self.last_error = None
            return
        remove = getattr(client, "remove", None)
        enqueue = getattr(client, "enqueue", None)
        if not callable(remove) or not callable(enqueue):
            raise VLCError("VLC playlist controls are unavailable")
        if current is None:
            for item in items:
                await remove(item.playlist_id)
            self._invalidate_playlist_window()
            self._window_signature = signature
            self._playlist_sync_invalidated = False
            self.last_error = None
            return

        current_matches = [item for item in items if self._same_path(item.path, current.path)]
        if self.status.path is not None and not self._same_path(self.status.path, current.path):
            raise VLCError("VLC is playing unexpected media")
        if self.status.playlist_id is not None:
            identified = [item for item in items if item.playlist_id == self.status.playlist_id]
            if identified and not self._same_path(identified[0].path, current.path):
                raise VLCError("VLC is playing unexpected media")
        if len(current_matches) != 1:
            raise VLCError("VLC active playlist identity is unavailable")
        active = current_matches[0]
        staged = next(
            (
                item
                for item in items
                if successor is not None and self._same_path(item.path, successor.path)
            ),
            None,
        )
        if staged is not None and staged.playlist_id == active.playlist_id:
            raise VLCError("VLC playlist identities are ambiguous")
        for item in items:
            if item.playlist_id not in {active.playlist_id, staged.playlist_id if staged else None}:
                await remove(item.playlist_id)
        if successor is not None and staged is None:
            await enqueue(successor.path)
            refreshed = await self._playlist_items()
            if refreshed is None:
                raise VLCError("VLC playlist inspection is unavailable")
            staged_matches = [
                item for item in refreshed if self._same_path(item.path, successor.path)
            ]
            active_matches = [
                item for item in refreshed if self._same_path(item.path, current.path)
            ]
            if len(staged_matches) != 1 or len(active_matches) != 1:
                raise VLCError("VLC playlist window could not be verified")
            active, staged = active_matches[0], staged_matches[0]
        elif staged is not None:
            refreshed = await self._playlist_items()
            if refreshed is None:
                raise VLCError("VLC playlist inspection is unavailable")
            active_matches = [item for item in refreshed if item.playlist_id == active.playlist_id]
            staged_matches = [item for item in refreshed if item.playlist_id == staged.playlist_id]
            if len(active_matches) != 1 or len(staged_matches) != 1:
                raise VLCError("VLC playlist window could not be verified")
            active, staged = active_matches[0], staged_matches[0]
        self.active_vlc_id = active.playlist_id
        self._active_queue_id = current.id
        self.staged_queue_id = successor.id if successor is not None else None
        self.staged_vlc_id = staged.playlist_id if staged is not None else None
        self.staged_path = successor.path if successor is not None else None
        self._window_signature = signature
        self._playlist_sync_invalidated = False
        self.last_error = None

    async def synchronize_playlist(self, *, force: bool = False) -> None:
        async with self._transition_lock:
            if self.foreign_media:
                # Never remove the user's own VLC item; the window is rebuilt
                # when a queue item plays again.
                self._playlist_sync_invalidated = True
                return
            await self._synchronize_playlist_window_locked(force=force)

    # Names used by integrations and mutation boundaries.
    sync_playlist_window = synchronize_playlist
    synchronize = synchronize_playlist

    @staticmethod
    def _subtitle_file_identity(path: Path) -> tuple[int, int, int, int] | None:
        try:
            stat = path.resolve(strict=True).stat()
        except (OSError, RuntimeError):
            return None
        return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns

    def _current_subtitle_target_locked(self) -> SubtitleTarget | None:
        self._ensure_subtitle_generation_state()
        current = self.queue.current()
        if current is None or self.client is None or self.status.state == "unavailable":
            return None
        if self.status.path is not None and not self._same_path(self.status.path, current.path):
            return None
        if (
            self.status.playlist_id is not None
            and self.active_vlc_id is not None
            and self.status.playlist_id != self.active_vlc_id
        ):
            return None
        playlist_id = self.active_vlc_id or self.status.playlist_id
        if playlist_id is None and self.status.path is None:
            return None
        canonical = current.path.resolve()
        return SubtitleTarget(
            self._generation,
            current.id,
            canonical,
            playlist_id,
            media_identity=self._subtitle_file_identity(canonical),
            active=True,
        )

    def current_subtitle_target_for_path(self, path: Path) -> SubtitleTarget | None:
        target = self._current_subtitle_target_locked()
        if target is None or not self._same_path(target.path, path):
            return None
        return target

    def _validate_subtitle_target_locked(self, target: SubtitleTarget) -> QueueEntry:
        current_target = self._current_subtitle_target_locked()
        current = self.queue.current()
        if (
            current is None
            or current_target is None
            or target.generation != self._generation
            or target.queue_entry_id != current.id
            or not self._same_path(target.path, current.path)
            or (
                target.media_identity is not None
                and target.media_identity != self._subtitle_file_identity(current.path)
            )
            or (
                target.playlist_id is not None
                and current_target.playlist_id is not None
                and target.playlist_id != current_target.playlist_id
            )
        ):
            raise VLCError("subtitle action expired because playback changed")
        return current

    @staticmethod
    def _validate_subtitle_tracks(value: object) -> tuple[SubtitleTrack, ...]:
        if not isinstance(value, (tuple, list)) or not all(
            isinstance(track, SubtitleTrack) for track in value
        ):
            raise VLCError("VLC returned malformed subtitle tracks")
        return tuple(value)

    async def _subtitle_tracks_locked(self, target: SubtitleTarget) -> SubtitleSnapshot:
        self._validate_subtitle_target_locked(target)
        client = self.client
        if client is None:
            raise VLCError("VLC is not connected")
        method = getattr(client, "subtitle_tracks", None)
        if not callable(method):
            raise VLCError("VLC subtitle controls are unavailable")
        tracks = self._validate_subtitle_tracks(await method())
        status_method = getattr(client, "status", None)
        if callable(status_method):
            fresh_status = await status_method()
            if not isinstance(fresh_status, VLCStatus) or fresh_status.state == "unavailable":
                raise VLCError("VLC media changed while discovering subtitles")
            if fresh_status.path is not None and not self._same_path(fresh_status.path, target.path):
                raise VLCError("VLC media changed while discovering subtitles")
            if (
                fresh_status.playlist_id is not None
                and target.playlist_id is not None
                and fresh_status.playlist_id != target.playlist_id
            ):
                raise VLCError("VLC playlist changed while discovering subtitles")
            if fresh_status.path is None and fresh_status.playlist_id is None:
                raise VLCError("VLC media identity disappeared while discovering subtitles")
        self._validate_subtitle_target_locked(target)
        return SubtitleSnapshot(target, tracks)

    def _planned_offline_choice_locked(
        self, path: Path, candidates: tuple[SubtitleCandidate, ...]
    ) -> tuple[SubtitleChoice | None, SubtitleCandidate | None]:
        database = self.queue.database
        if database.remember_subtitles_by_show():
            remembered = database.show_subtitle_preference(path, root=self.queue.roots)
            if remembered is not None:
                if remembered.mode == "off":
                    return SubtitleChoice.off(), None
                match = match_remembered_candidate(remembered, candidates)
                return (
                    SubtitleChoice.candidate_choice(match) if match is not None else None,
                    match,
                )
        if not database.prefer_english_subtitles():
            return None, None
        english = choose_english_candidate(candidates)
        return (
            SubtitleChoice.candidate_choice(english) if english is not None else None,
            english,
        )

    def _offline_target_locked(
        self, path: Path, *, root_generation: int = 0
    ) -> SubtitleTarget:
        canonical = path.expanduser().resolve(strict=True)
        current = self.queue.current()
        entry_id = 0
        if current is not None and self._same_path(current.path, canonical):
            entry_id = current.id
        else:
            entry_id = next(
                (entry.id for entry in self.queue.entries() if self._same_path(entry.path, canonical)),
                0,
            )
        return SubtitleTarget(
            self._generation,
            entry_id,
            canonical,
            None,
            root_generation,
            self._subtitle_file_identity(canonical),
        )

    async def _offline_candidates_locked(self, target: SubtitleTarget) -> tuple[SubtitleCandidate, ...]:
        if self.subtitle_discovery is None:
            return ()
        if self.queue.root is None:
            raise VLCError("subtitle discovery requires an active library root")
        try:
            canonical_target = target.path.expanduser().resolve(strict=False)
        except (OSError, RuntimeError) as exc:
            raise VLCError("subtitle target is unavailable") from exc
        root = self.queue.root_for(canonical_target)
        if root is None:
            raise VLCError("subtitle target is outside the active library root")
        try:
            candidates = await self.subtitle_discovery.discover(target.path, root)
        except SubtitleDiscoveryError as exc:
            raise VLCError(str(exc)) from exc
        if target.media_identity is not None and target.media_identity != self._subtitle_file_identity(target.path):
            raise VLCError("subtitle discovery expired because the media file changed")
        return candidates

    async def discover_subtitles_for_path(
        self,
        path: Path,
        *,
        root_generation: int = 0,
        target: SubtitleTarget | None = None,
    ) -> SubtitleSnapshot:
        """Inspect an inactive or current row without changing playback."""
        async with self._transition_lock:
            actual = target or self._offline_target_locked(path, root_generation=root_generation)
            current_target = self._current_subtitle_target_locked()
            tracks: tuple[SubtitleTrack, ...] = ()
            if current_target is not None and self._same_path(current_target.path, actual.path):
                actual = SubtitleTarget(
                    actual.generation,
                    actual.queue_entry_id,
                    actual.path,
                    current_target.playlist_id,
                    actual.root_generation,
                    actual.media_identity,
                    True,
                )
                current_snapshot = await self._subtitle_tracks_locked(current_target)
                tracks = current_snapshot.tracks
            candidates = await self._offline_candidates_locked(actual)
            planned_choice, planned = self._planned_offline_choice_locked(actual.path, candidates)
            return SubtitleSnapshot(actual, tracks, candidates, planned, None, planned_choice)

    async def discover_subtitles(self, target: SubtitleTarget | None = None) -> SubtitleSnapshot:
        async with self._transition_lock:
            actual = target or self._current_subtitle_target_locked()
            if actual is None:
                raise VLCError("subtitle selection requires the validated current media")
            current = await self._subtitle_tracks_locked(actual)
            if self.subtitle_discovery is None:
                return current
            candidates = await self._offline_candidates_locked(actual)
            planned_choice, planned = self._planned_offline_choice_locked(actual.path, candidates)
            return SubtitleSnapshot(actual, current.tracks, candidates, planned, None, planned_choice)

    async def _issue_subtitle_locked(
        self, target: SubtitleTarget, track_id: str | None
    ) -> VLCStatus:
        self._validate_subtitle_target_locked(target)
        client = self.client
        if client is None:
            raise VLCError("VLC is not connected")
        method = getattr(client, "select_subtitle", None)
        if not callable(method):
            raise VLCError("VLC subtitle controls are unavailable")
        response = await method(track_id)
        if not isinstance(response, VLCStatus):
            raise VLCError("VLC returned malformed subtitle selection status")
        if response.state == "unavailable":
            raise VLCError("VLC rejected the subtitle selection")
        self._validate_subtitle_target_locked(target)
        if response.path is not None and not self._same_path(response.path, target.path):
            raise VLCError("VLC changed media while selecting subtitles")
        if (
            response.playlist_id is not None
            and target.playlist_id is not None
            and response.playlist_id != target.playlist_id
        ):
            raise VLCError("VLC changed playlist identity while selecting subtitles")
        await self._confirm_subtitle_choice_locked(target, track_id)
        return response

    async def _confirm_subtitle_choice_locked(
        self, target: SubtitleTarget, track_id: str | None
    ) -> None:
        """Validate selection when this VLC payload variant reports active flags.

        The supported VLC 3 macOS status payload does not report the selected
        subtitle stream. Its authenticated successful command response remains
        the confirmation boundary there. Variants that do expose active flags
        must agree with the requested track or Off rather than being trusted
        inconsistently.
        """
        snapshot = await self._subtitle_tracks_locked(target)
        if not any(track.active is not None for track in snapshot.tracks):
            return
        active_ids = [track.track_id for track in snapshot.tracks if track.active is True]
        if track_id is None:
            if active_ids:
                raise VLCError("VLC reported inconsistent active subtitle metadata")
            return
        if active_ids != [track_id]:
            raise VLCError("VLC reported inconsistent active subtitle metadata")

    async def select_inactive_subtitle(
        self, target: SubtitleTarget, choice: SubtitleChoice
    ) -> SubtitleChoice:
        """Remember an offline choice without launching VLC or changing queue state."""
        async with self._transition_lock:
            if target.root_generation < 0:
                raise VLCError("subtitle action expired after the library root changed")
            if target.media_identity is not None and target.media_identity != self._subtitle_file_identity(target.path):
                raise VLCError("subtitle action expired because the media file changed")
            if self.queue.root is None:
                raise VLCError("subtitle preference requires an active library root")
            try:
                media = target.path.expanduser().resolve(strict=True)
            except (OSError, RuntimeError) as exc:
                raise VLCError("subtitle target is unavailable") from exc
            root = self.queue.root_for(media)
            if not media.is_file() or root is None:
                raise VLCError("subtitle target is outside the active library root")
            if (
                target.media_identity is not None
                and target.media_identity != self._subtitle_file_identity(media)
            ):
                raise VLCError("subtitle action expired because the media file changed")
            if choice.candidate is not None:
                candidate = choice.candidate
                if candidate.media_identity is not None and candidate.media_identity != target.media_identity:
                    raise VLCError("subtitle choice belongs to a different media file")
                if candidate.source == "sidecar":
                    if candidate.path is None or candidate.sidecar_identity is None:
                        raise VLCError("subtitle sidecar identity is unavailable")
                    sidecar = candidate.path.expanduser().resolve(strict=True)
                    if (
                        candidate.sidecar_identity != self._subtitle_file_identity(sidecar)
                        or sidecar not in associate_sidecars(media, root)
                    ):
                        raise VLCError("subtitle sidecar changed or is no longer associated")
            if not self.queue.database.remember_subtitles_by_show():
                raise VLCError("enable Remember subtitles by show to save an inactive choice")
            saved = await self._run_database_operation(
                lambda: self.queue.database.upsert_subtitle_preference(
                    target.path, choice.descriptor(), root=root
                )
            )
            if not saved:
                raise VLCError("show identity is uncertain; inactive choice was not saved")
            return choice

    async def _attach_sidecar_locked(
        self,
        target: SubtitleTarget,
        candidate: SubtitleCandidate,
        previous_ids: set[str] | None = None,
    ) -> None:
        if candidate.source != "sidecar" or candidate.path is None:
            raise VLCError("subtitle sidecar identity is unavailable")
        if self.queue.root is None:
            raise VLCError("subtitle sidecar requires an active library root")
        try:
            sidecar = candidate.path.expanduser().resolve(strict=True)
            video = target.path.expanduser().resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise VLCError("subtitle sidecar is no longer available") from exc
        root = self.queue.root_for(video)
        if root is None or not sidecar.is_file() or not is_beneath(sidecar, root):
            raise VLCError("subtitle sidecar is outside the active library root")
        if (
            candidate.sidecar_identity is not None
            and candidate.sidecar_identity != self._subtitle_file_identity(sidecar)
        ):
            raise VLCError("subtitle sidecar changed or is no longer associated")
        if sidecar.suffix.casefold() not in {".srt", ".ass", ".ssa", ".vtt", ".sub", ".idx", ".sup"}:
            raise VLCError("subtitle sidecar format is not supported")
        try:
            siblings = associate_sidecars(video, root)
        except (SubtitleDiscoveryError, OSError, RuntimeError) as exc:
            raise VLCError("subtitle sidecar could not be revalidated") from exc
        if sidecar not in siblings:
            raise VLCError("subtitle sidecar changed or is no longer associated")
        if sidecar in self._subtitle_attached_paths:
            return
        client = self.client
        if client is None:
            raise VLCError("VLC is not connected")
        method = getattr(client, "add_subtitle", None)
        if not callable(method):
            raise VLCError("VLC sidecar subtitle controls are unavailable")
        if previous_ids is not None:
            self._subtitle_sidecar_baselines[sidecar] = set(previous_ids)
        response = await method(sidecar)
        if not isinstance(response, VLCStatus) or response.state == "unavailable":
            raise VLCError("VLC rejected the subtitle sidecar")
        self._validate_subtitle_target_locked(target)
        self._subtitle_attached_paths.add(sidecar)

    async def _fallback_sidecar_path_locked(
        self, target: SubtitleTarget, candidate: SubtitleCandidate
    ) -> None:
        if candidate.path is None or candidate.path in self._subtitle_legacy_fallback_paths:
            return
        client = self.client
        method = getattr(client, "add_subtitle_path", None) if client is not None else None
        if not callable(method):
            return
        self._subtitle_legacy_fallback_paths.add(candidate.path)
        response = await method(candidate.path)
        if not isinstance(response, VLCStatus) or response.state == "unavailable":
            raise VLCError("VLC rejected the subtitle sidecar fallback")
        self._validate_subtitle_target_locked(target)

    @staticmethod
    def _existing_sidecar_track(
        candidate: SubtitleCandidate, tracks: tuple[SubtitleTrack, ...]
    ) -> SubtitleTrack | None:
        if candidate.source != "sidecar":
            return None
        variant = candidate.sidecar_variant.casefold() if candidate.sidecar_variant else None
        for track in tracks:
            if track.source == "sidecar":
                return track
            if variant is not None and track.title is not None and variant in track.title.casefold():
                return track
        return None

    def _match_candidate_to_track(
        self,
        candidate: SubtitleCandidate,
        tracks: tuple[SubtitleTrack, ...],
        previous_ids: set[str] | None = None,
    ) -> SubtitleTrack | None:
        descriptor = candidate.descriptor()
        if candidate.source == "sidecar":
            # VLC reports a newly attached sidecar as an ordinary current track;
            # its source/path is not a portable VLC identifier.
            descriptor = SubtitleDescriptor(
                "track",
                candidate.language,
                candidate.full_dialogue,
                candidate.signs_songs,
                candidate.forced,
                candidate.sdh,
                2,
                None,
                None,
            )
        if candidate.source == "sidecar":
            known_id = self._subtitle_sidecar_track_ids.get(candidate.path) if candidate.path else None
            if known_id is not None:
                known = next((track for track in tracks if track.track_id == known_id), None)
                if known is not None:
                    return known
            baseline = self._subtitle_sidecar_baselines.get(candidate.path) if candidate.path else None
            if baseline is None:
                baseline = previous_ids
            if baseline is not None:
                added = [track for track in tracks if track.track_id not in baseline]
                if len(added) == 1:
                    return added[0]
                unknown = [
                    track
                    for track in tracks
                    if track.language is None
                    and track.title is None
                    and all(value is None for value in (
                        track.full_dialogue,
                        track.signs_songs,
                        track.forced,
                        track.sdh,
                    ))
                ]
                if len(unknown) == 1:
                    return unknown[0]
            if candidate.path in self._subtitle_attached_paths:
                return None
        return match_remembered_track(descriptor, tracks)

    async def select_subtitle(
        self, target: SubtitleTarget, choice: SubtitleChoice
    ) -> SubtitleChoice:
        """Apply one explicit choice without touching queue or playback state."""
        # Set intent before waiting for the transition lock. If automatic
        # discovery is awaiting VLC, a queued manual action still wins the
        # race and cannot be overwritten by the delayed automatic command.
        self._ensure_subtitle_generation_state()
        self._subtitle_explicit_requested = True
        async with self._transition_lock:
            self._ensure_subtitle_generation_state()
            try:
                snapshot = await self._subtitle_tracks_locked(target)
                persist_choice = choice
                selected = choice
                if choice.mode == "track":
                    if choice.candidate is not None:
                        candidate = choice.candidate
                        previous_ids = {track.track_id for track in snapshot.tracks}
                        existing_sidecar = self._existing_sidecar_track(candidate, snapshot.tracks)
                        fresh = existing_sidecar
                        if candidate.source == "sidecar" and existing_sidecar is None:
                            await self._attach_sidecar_locked(target, candidate, previous_ids)
                            for attempt in range(self.subtitle_retry_limit):
                                snapshot = await self._subtitle_tracks_locked(target)
                                fresh = self._match_candidate_to_track(
                                    candidate, snapshot.tracks, previous_ids
                                )
                                if (
                                    fresh is None
                                    and attempt == 0
                                    and candidate.source == "sidecar"
                                ):
                                    await self._fallback_sidecar_path_locked(target, candidate)
                                    snapshot = await self._subtitle_tracks_locked(target)
                                    fresh = self._match_candidate_to_track(
                                        candidate, snapshot.tracks, previous_ids
                                    )
                                if fresh is not None or attempt + 1 >= self.subtitle_retry_limit:
                                    break
                                await asyncio.sleep(0.1 * (attempt + 1))
                        elif fresh is None:
                            fresh = self._match_candidate_to_track(
                                candidate, snapshot.tracks, previous_ids
                            )
                        if fresh is None:
                            raise VLCError("subtitle choice is no longer available in VLC")
                        selected = SubtitleChoice.track_choice(fresh)
                        if candidate.source == "sidecar" and candidate.path is not None:
                            self._subtitle_sidecar_track_ids[candidate.path] = fresh.track_id
                        track_id = fresh.track_id
                    else:
                        assert choice.track is not None
                        fresh = next(
                            (track for track in snapshot.tracks if track.track_id == choice.track.track_id),
                            None,
                        )
                        if fresh is None:
                            raise VLCError("subtitle choice is no longer available")
                        selected = SubtitleChoice.track_choice(fresh)
                        track_id = fresh.track_id
                else:
                    track_id = None
                await self._issue_subtitle_locked(target, track_id)
            except (VLCError, OSError, RuntimeError) as exc:
                self._subtitle_explicit_requested = False
                self.subtitle_error = f"Subtitle selection failed; playback continues: {exc}"
                raise
            self._subtitle_explicit_done = True
            self._subtitle_automatic_done = True
            self._subtitle_choice = selected
            self.subtitle_error = None
            if self.queue.database.remember_subtitles_by_show():
                await self._run_database_operation(
                    lambda: self.queue.database.upsert_subtitle_preference(
                        target.path, persist_choice.descriptor(), root=self.queue.roots
                    )
                )
            return selected

    def _automatic_choice_locked(
        self, path: Path, tracks: tuple[SubtitleTrack, ...]
    ) -> SubtitleChoice | None:
        database = self.queue.database
        if database.remember_subtitles_by_show():
            remembered = database.show_subtitle_preference(path, root=self.queue.roots)
            if remembered is not None:
                if remembered.mode == "off":
                    return SubtitleChoice.off()
                match = match_remembered_track(remembered, tracks)
                if match is not None:
                    return SubtitleChoice.track_choice(match)
        if not database.prefer_english_subtitles():
            return None
        english = choose_english_track(tracks)
        return SubtitleChoice.track_choice(english) if english is not None else None

    async def _apply_automatic_subtitles_locked(self) -> SubtitleChoice | None:
        self._ensure_subtitle_generation_state()
        if (
            self._subtitle_automatic_done
            or self._subtitle_explicit_done
            or self._subtitle_explicit_requested
        ):
            return None
        target = self._current_subtitle_target_locked()
        if target is None or self.client is None:
            return None
        if self._subtitle_attempts >= self.subtitle_retry_limit:
            self._subtitle_automatic_done = True
            return None
        self._subtitle_attempts += 1
        try:
            snapshot = await self._subtitle_tracks_locked(target)
            if self._subtitle_explicit_requested:
                return None
            if not snapshot.tracks and self.subtitle_discovery is None:
                if self._subtitle_attempts >= self.subtitle_retry_limit:
                    self._subtitle_automatic_done = True
                return None
            if self.subtitle_discovery is not None:
                candidates = await self._offline_candidates_locked(target)
                choice, candidate = self._planned_offline_choice_locked(target.path, candidates)
            else:
                choice = self._automatic_choice_locked(target.path, snapshot.tracks)
                candidate = None
            if choice is None:
                self._subtitle_automatic_done = True
                self.subtitle_error = None
                return None
            if choice.mode == "track" and candidate is not None:
                previous_ids = {track.track_id for track in snapshot.tracks}
                existing_sidecar = self._existing_sidecar_track(candidate, snapshot.tracks)
                if candidate.source == "sidecar" and existing_sidecar is None:
                    await self._attach_sidecar_locked(target, candidate, previous_ids)
                    snapshot = await self._subtitle_tracks_locked(target)
                matched = existing_sidecar or self._match_candidate_to_track(
                    candidate, snapshot.tracks, previous_ids
                )
                if matched is None and candidate.source == "sidecar":
                    await self._fallback_sidecar_path_locked(target, candidate)
                    snapshot = await self._subtitle_tracks_locked(target)
                    matched = self._match_candidate_to_track(
                        candidate, snapshot.tracks, previous_ids
                    )
                if matched is None:
                    if self._subtitle_attempts >= self.subtitle_retry_limit:
                        self._subtitle_automatic_done = True
                    return None
                choice = SubtitleChoice.track_choice(matched)
                if candidate.source == "sidecar" and candidate.path is not None:
                    self._subtitle_sidecar_track_ids[candidate.path] = matched.track_id
            await self._issue_subtitle_locked(
                target, None if choice.mode == "off" else choice.track.track_id  # type: ignore[union-attr]
            )
        except (VLCError, OSError, RuntimeError, AttributeError, TypeError) as exc:
            if self._subtitle_attempts >= self.subtitle_retry_limit:
                self._subtitle_automatic_done = True
                self.subtitle_error = (
                    f"Automatic subtitle selection stopped after {self.subtitle_retry_limit} attempts; "
                    f"playback continues: {exc}"
                )
            return None
        self._subtitle_automatic_done = True
        self._subtitle_choice = choice
        self.subtitle_error = None
        return choice

    async def apply_automatic_subtitles(self) -> SubtitleChoice | None:
        """Try the bounded per-generation subtitle policy under the transition lock."""
        async with self._transition_lock:
            return await self._apply_automatic_subtitles_locked()

    async def _capture_final_observation_locked(self) -> bool:
        """Capture a bounded matching status, retaining the last valid value."""
        client = self.client
        current = self.queue.current()
        if client is None or current is None:
            return True
        generation = self._generation
        expected = current.path
        try:
            status = await asyncio.wait_for(client.status(), self.observation_timeout)
        except (TimeoutError, VLCError, OSError, RuntimeError, AttributeError):
            return False
        if generation != self._generation:
            return False
        if status.state == "unavailable":
            return False
        if status.path is not None and not self._same_path(status.path, expected):
            return False
        await self._observe_locked(
            status, generation=generation, expected_path=expected, allow_advance=False
        )
        return True

    async def _wait_for_expected_media(
        self, initial: VLCStatus, expected: Path, generation: int
    ) -> VLCStatus:
        """Do not seek or sync queue state until VLC names the expected file."""
        if initial.state == "playing" and self._same_path(initial.path, expected):
            return initial
        client = self.client
        if client is None:
            raise VLCError("VLC is not connected")
        deadline = asyncio.get_running_loop().time() + self.readiness_timeout
        latest = initial
        while asyncio.get_running_loop().time() < deadline:
            if generation != self._generation:
                raise VLCError("playback operation was superseded")
            remaining = max(0.01, deadline - asyncio.get_running_loop().time())
            try:
                latest = await asyncio.wait_for(client.status(), min(0.25, remaining))
            except TimeoutError:
                continue
            if latest.state == "playing" and self._same_path(latest.path, expected):
                return latest
            await asyncio.sleep(0)
        raise VLCError("VLC did not become ready for the expected media")

    async def _seek_absolute_locked(
        self, position_ms: int, duration_ms: int, expected: Path
    ) -> None:
        if duration_ms <= 0:
            raise VLCError("cannot seek without a known duration")
        target = max(0, min(int(position_ms), int(duration_ms)))
        client = self.client
        if client is None:
            raise VLCError("VLC is not connected")
        self._reset_playback_evidence()
        # VLC's HTTP interface accepts an absolute seek when type=absolute;
        # clamp before sending so malformed or stale history cannot seek out of
        # range.  Whole seconds match VLC's command precision.
        await client.command("seek", val=str(target // 1000), type="absolute")
        self.status = VLCStatus("playing", target, duration_ms, expected, self.status.playlist_id)
        self._last_valid_status = self.status

    async def _play_entry_locked(
        self,
        entry_index: int,
        *,
        resume_position_ms: int | None = None,
        duration_ms: int = 0,
        start_over: bool = False,
        force_reload: bool = False,
    ) -> None:
        # Validate before launching VLC or retrying. Missing/unsafe files are
        # not availability failures and must never trigger process churn.
        entries = self.queue.entries()
        if not 0 <= entry_index < len(entries):
            raise IndexError("queue index out of range")
        entry = entries[entry_index]
        try:
            canonical = entry.path.expanduser().resolve(strict=False)
        except (OSError, RuntimeError) as exc:
            raise VLCError("refusing unsafe queue media") from exc
        if not is_beneath(canonical, self.queue.roots):
            raise VLCError("refusing unsafe queue media")
        if not canonical.is_file():
            self.queue.database.set_state(entry.id, "missing")
            raise FileNotFoundError("video is missing")
        try:
            # Keep the entry bound to the identity progress will be recorded
            # against (the file may have finished downloading since queued).
            await self._run_database_operation(
                lambda: self.queue.database.refresh_entry_media(entry.id)
            )
        except (OSError, RuntimeError):
            pass
        for attempt in range(3):
            try:
                if self.client is None or attempt:
                    await self._connect_locked(restart=attempt == 2)
                await self._play_entry_once_locked(
                    entry_index,
                    resume_position_ms=resume_position_ms,
                    duration_ms=duration_ms,
                    start_over=start_over,
                    force_reload=force_reload or attempt > 0,
                )
                self.last_error = None
                self.foreign_media = False
                self.foreign_notice = None
                return
            except (VLCError, OSError, TimeoutError):
                self._generation += 1
                self._invalidate_playlist_window()
                self.status = VLCStatus("unavailable", path=entry.path)
                if attempt == 2:
                    await self._run_database_operation(
                        lambda: self.queue.database.set_state(entry.id, "failed")
                    )
                    self.last_error = "VLC playback failed after 3 attempts — play again to retry"
                    raise
                await asyncio.sleep(0.1 * (attempt + 1))

    async def _play_entry_once_locked(
        self,
        entry_index: int,
        *,
        resume_position_ms: int | None = None,
        duration_ms: int = 0,
        start_over: bool = False,
        force_reload: bool = False,
    ) -> None:
        if self.client is None:
            raise VLCError("VLC is not connected")
        entries = self.queue.entries()
        if not 0 <= entry_index < len(entries):
            raise IndexError("queue index out of range")
        entry = entries[entry_index]
        try:
            canonical = entry.path.expanduser().resolve(strict=False)
        except (OSError, RuntimeError) as exc:
            raise VLCError("refusing unsafe queue media") from exc
        if not is_beneath(canonical, self.queue.roots):
            raise VLCError("refusing unsafe queue media")
        if not canonical.is_file():
            self.queue.database.set_state(entry.id, "missing")
            raise FileNotFoundError("video is missing")

        current = self.queue.current()
        if (
            current is not None
            and current.id == entry.id
            and current.state in {"playing", "paused"}
            and not force_reload
            and await self._current_is_loaded_locked(current)
        ):
            # Activating the current item is not a reload.  A paused item may
            # be resumed, but its media identity and position stay intact.
            if start_over:
                self._generation += 1
                self._reset_playback_evidence()
                await self.client.command("seek", val="0", type="absolute")
                await self._run_database_operation(
                    lambda: self.queue.update_progress(
                        entry.path, 0, duration_ms or self.status.duration_ms,
                        trustworthy=True, resume_position_ms=0, allow_resume_reset=True,
                    )
                )
                self.status = VLCStatus(
                    self.status.state, 0, duration_ms or self.status.duration_ms,
                    entry.path, self.status.playlist_id,
                )
                self._last_valid_status = self.status
            if self.status.state == "paused":
                self._reset_playback_evidence()
                self._generation += 1
                self.status = await self.client.command("pl_pause")
                await self._sync_queue_state(self.status, entry.path)
            await self._synchronize_playlist_window_locked()
            return

        await self._capture_final_observation_locked()
        self._generation += 1
        generation = self._generation
        self._reset_playback_evidence()
        await self._run_database_operation(lambda: self.queue.play_now(entry_index))
        replace = getattr(self.client, "replace_playlist", None)
        response = (
            await replace(entry.path)
            if callable(replace)
            else await self.client.play(entry.path)
        )
        ready = await self._wait_for_expected_media(response, entry.path, generation)
        self.status = ready
        self._last_valid_status = ready
        await self._sync_queue_state(ready, entry.path)
        await self._synchronize_playlist_window_locked(force=True)
        if start_over:
            await self._run_database_operation(
                lambda: self.queue.update_progress(
                    entry.path,
                    0,
                    duration_ms or ready.duration_ms,
                    trustworthy=True,
                    resume_position_ms=0,
                    allow_resume_reset=True,
                )
            )
        if resume_position_ms is not None:
            seek_duration = duration_ms or ready.duration_ms
            if seek_duration <= 0:
                raise VLCError("cannot seek without a known duration")
            await self._seek_absolute_locked(resume_position_ms, seek_duration, entry.path)
            await self._run_database_operation(
                lambda: self.queue.update_progress(
                    entry.path,
                    resume_position_ms,
                    seek_duration,
                    trustworthy=True,
                    resume_position_ms=resume_position_ms,
                    allow_resume_reset=True,
                )
            )
        await self._apply_automatic_subtitles_locked()

    def resume_offer(self, index: int) -> ResumeOffer:
        entries = self.queue.entries()
        if not 0 <= index < len(entries):
            raise IndexError("queue index out of range")
        return ResumeOffer(
            self.queue.database.history_for(entries[index].path, root=self.queue.roots),
            self.watched_percent,
        )

    async def _play_with_policy_locked(
        self,
        index: int,
        *,
        choice: str | None = None,
        automatic: bool = False,
    ) -> bool:
        """Apply the one playback policy while holding the transition lock."""
        entries = self.queue.entries()
        if not 0 <= index < len(entries):
            raise IndexError("queue index out of range")
        if choice == "cancel":
            return False
        current = self.queue.current()
        offer = self.resume_offer(index)
        if (
            current is not None
            and current.id == entries[index].id
            and current.state in {"playing", "paused"}
            and await self._current_is_loaded_locked(current)
        ):
            await self._play_entry_locked(
                index, start_over=choice == "start_over", duration_ms=offer.duration_ms
            )
            return True
        if offer.completed:
            await self._play_entry_locked(
                index,
                resume_position_ms=0 if offer.duration_ms > 0 else None,
                duration_ms=offer.duration_ms,
                start_over=True,
            )
            return True
        if offer.usable_resume or offer.legacy_fallback:
            if offer.legacy_fallback and automatic and not offer.usable_resume:
                # A legacy maximum is not a trustworthy last position.  It is
                # safe for automatic advancement to start from zero instead.
                await self._play_entry_locked(index)
                return True
            if choice is None and not automatic:
                raise ResumeChoiceRequired(offer)
            if choice == "cancel":
                return False
            if choice not in {None, "resume", "start_over"}:
                raise ValueError("unknown resume choice")
            if choice == "start_over":
                await self._play_entry_locked(
                    index,
                    resume_position_ms=0 if offer.duration_ms > 0 else None,
                    duration_ms=offer.duration_ms,
                    start_over=True,
                )
            else:
                await self._play_entry_locked(
                    index,
                    resume_position_ms=offer.position_ms,
                    duration_ms=offer.duration_ms,
                )
            return True
        # No usable resume point: explicit and automatic playback both start at
        # zero, without presenting a misleading choice.
        await self._play_entry_locked(index)
        return True

    async def play_with_policy(
        self,
        index: int,
        *,
        choice: str | None = None,
        automatic: bool = False,
    ) -> bool:
        """Apply the single playback policy used by UI, CLI, and autoplay."""
        async with self._transition_lock:
            return await self._play_with_policy_locked(index, choice=choice, automatic=automatic)

    async def play_index(
        self,
        index: int,
        *,
        resume_position_ms: int | None = None,
        duration_ms: int = 0,
        start_over: bool = False,
    ) -> None:
        async with self._transition_lock:
            await self._play_entry_locked(
                index,
                resume_position_ms=resume_position_ms,
                duration_ms=duration_ms,
                start_over=start_over,
            )

    async def _sync_queue_state(self, status: VLCStatus, expected_path: Path | None = None) -> None:
        """Reflect an observed controller state on the active queue row."""
        current = self.queue.current()
        if current is None:
            return
        observed_path = status.path if status.path is not None else expected_path
        if observed_path is not None and not self._same_path(observed_path, current.path):
            return
        if not current.path.is_file():
            await self._run_database_operation(
                lambda: self.queue.set_current_state(current.id, "missing")
            )
            return
        if status.state in {"playing", "paused", "stopped"}:
            await self._run_database_operation(
                lambda: self.queue.set_current_state(current.id, status.state)
            )

    async def toggle_pause(self) -> None:
        async with self._transition_lock:
            current = self.queue.current()
            if current is not None and not await self._current_is_loaded_locked(current):
                await self._play_automatic_entry_locked(current)
                return
            if self.status.state == "playing":
                # Preserve the last observed portion of a qualified run before
                # the pause command invalidates continuity. A failed or stale
                # final poll remains conservative and awards nothing.
                await self._capture_final_observation_locked()
            self._reset_playback_evidence()
            self._generation += 1
            if self.client:
                self.status = await self.client.command("pl_pause")
                self._last_valid_status = self.status
                await self._sync_queue_state(self.status)

    async def seek(self, seconds: int) -> None:
        async with self._transition_lock:
            self._reset_playback_evidence()
            self._generation += 1
            if self.client:
                status = await self.client.command("seek", val=f"{seconds:+d}")
                if status.state != "unavailable":
                    self.status = status
                    self._last_valid_status = status
                    await self._sync_queue_state(status)

    async def seek_absolute(self, position_ms: int, duration_ms: int | None = None) -> None:
        async with self._transition_lock:
            current = self.queue.current()
            if self.client is None or current is None:
                raise VLCError("absolute seek is unavailable while disconnected")
            status = self.status
            duration = duration_ms or status.duration_ms
            if (
                duration <= 0
                or status.path is None
                or not self._same_path(status.path, current.path)
                or status.state == "unavailable"
            ):
                raise VLCError("absolute seek requires a matching item with known duration")
            self._reset_playback_evidence()
            self._generation += 1
            await self._seek_absolute_locked(position_ms, duration, current.path)
            await self._run_database_operation(
                lambda: self.queue.update_progress(
                    current.path,
                    max(0, min(position_ms, duration)),
                    duration,
                    trustworthy=True,
                    resume_position_ms=max(0, min(position_ms, duration)),
                    allow_resume_reset=True,
                )
            )

    async def _play_automatic_entry_locked(self, entry: QueueEntry) -> None:
        offer = ResumeOffer(
            self.queue.database.history_for(entry.path, root=self.queue.roots), self.watched_percent
        )
        index = next(i for i, candidate in enumerate(self.queue.entries()) if candidate.id == entry.id)
        await self._play_entry_locked(
            index,
            resume_position_ms=(offer.position_ms if offer.usable_resume and not offer.completed else None),
            duration_ms=offer.duration_ms,
            start_over=offer.completed,
            force_reload=True,
        )

    async def _next_locked(self, completed: bool = False) -> None:
        await self._capture_final_observation_locked()
        self._reset_playback_evidence()
        self._generation += 1
        entry = await self._run_database_operation(lambda: self.queue.next(completed))
        if entry:
            await self._play_automatic_entry_locked(entry)
        elif self.client:
            await self._synchronize_playlist_window_locked(force=True)

    async def next(self, completed: bool = False) -> None:
        async with self._transition_lock:
            await self._next_locked(completed)

    async def previous(self) -> None:
        async with self._transition_lock:
            await self._capture_final_observation_locked()
            self._reset_playback_evidence()
            self._generation += 1
            entry = await self._run_database_operation(self.queue.previous)
            if entry:
                await self._play_automatic_entry_locked(entry)
            elif self.client:
                await self._synchronize_playlist_window_locked(force=True)

    def _status_matches_staged(self, status: VLCStatus) -> bool:
        path_matches = (
            status.path is not None
            and self.staged_path is not None
            and self._same_path(status.path, self.staged_path)
        )
        id_matches = (
            status.playlist_id is not None
            and self.staged_vlc_id is not None
            and status.playlist_id == self.staged_vlc_id
        )
        return (
            (path_matches or id_matches)
            and (status.path is None or path_matches)
            and (status.playlist_id is None or id_matches)
        )

    def _supports_natural_transition(
        self, previous: VLCStatus | None, successor: VLCStatus
    ) -> bool:
        if not self._near_end_seen or previous is None:
            return False
        if (
            previous.duration_ms <= 0
            or previous.position_ms < previous.duration_ms - NATURAL_END_WINDOW_MS
            or previous.rate is None
            or previous.request_started is None
            or previous.response_received is None
            or successor.request_started is None
            or successor.response_received is None
        ):
            return False
        old_time = (previous.request_started + previous.response_received) / 2
        new_time = (successor.request_started + successor.response_received) / 2
        elapsed = new_time - old_time
        if elapsed <= 0 or elapsed > COVERAGE_MAX_GAP_SECONDS:
            return False
        remaining = max(0, previous.duration_ms - previous.position_ms) / (
            previous.rate * 1000
        )
        successor_elapsed = (
            successor.position_ms / (successor.rate * 1000)
            if successor.rate is not None and successor.rate > 0
            else 0.0
        )
        return (
            abs(elapsed - remaining - successor_elapsed)
            <= NATURAL_TRANSITION_TIMING_TOLERANCE_SECONDS
        )

    async def _reconcile_staged_successor_locked(
        self, status: VLCStatus, generation: int | None
    ) -> None:
        """Adopt a VLC-started successor while holding the transition lock."""
        if generation is not None and generation != self._generation:
            return
        if not self._status_matches_staged(status):
            self.last_error = (
                "VLC reported media outside the vlcq playback window; press r to retry"
            )
            self._invalidate_playlist_window()
            return
        current = self.queue.current()
        successor = self._next_eligible_entry()
        staged_id = self.staged_queue_id
        if (
            current is None
            or successor is None
            or staged_id is None
            or successor.id != staged_id
            or self.staged_path is None
            or not self._same_path(successor.path, self.staged_path)
            or not successor.path.is_file()
        ):
            self.last_error = "VLC successor is no longer staged; press r to reconnect"
            self._invalidate_playlist_window()
            return
        old_status = self._last_valid_status
        if (
            old_status is None
            or old_status.path is None
            or not self._same_path(old_status.path, current.path)
        ):
            old_status = self.status if self._same_path(self.status.path, current.path) else None
        near_end = self._supports_natural_transition(old_status, status)
        observed = VLCStatus(
            status.state,
            status.position_ms,
            status.duration_ms,
            successor.path,
            status.playlist_id or self.staged_vlc_id,
            status.rate,
            status.request_started,
            status.response_received,
        )

        successor_state = (
            observed.state if observed.state in {"playing", "paused", "stopped"} else "playing"
        )

        def transition() -> QueueEntry:
            trustworthy = old_status is not None and not (
                old_status.state == "stopped" and old_status.position_ms == 0
            )
            return self.queue.reconcile_successor(
                current.id,
                successor.id,
                successor_state,
                progress_path=current.path if old_status is not None else None,
                position_ms=old_status.position_ms if old_status is not None else 0,
                duration_ms=old_status.duration_ms if old_status is not None else 0,
                completed=near_end,
                trustworthy=trustworthy or near_end,
                resume_position_ms=(old_status.position_ms if old_status is not None else None),
            )

        try:
            adopted = await self._run_database_operation(transition)
        except (OSError, RuntimeError, ValueError, sqlite3.Error):
            self.last_error = "VLC successor transition could not be recorded; press r to retry"
            self._invalidate_playlist_window()
            return
        if adopted is None or adopted.id != successor.id:
            self.last_error = "VLC successor transition did not match the queue; press r to retry"
            self._invalidate_playlist_window()
            return
        self._generation += 1
        self._reset_playback_evidence()
        self.status = observed
        self._last_valid_status = observed
        self.active_vlc_id = observed.playlist_id
        self._active_queue_id = adopted.id
        self.staged_vlc_id = None
        self.staged_queue_id = None
        self.staged_path = None
        self._window_signature = None
        self._playlist_sync_invalidated = True
        await self._synchronize_playlist_window_locked(force=True)
        await self._apply_automatic_subtitles_locked()

    async def _record_coverage_evidence(
        self,
        status: VLCStatus,
        path: Path,
        generation: int,
    ) -> bool:
        if status.request_started is None or status.response_received is None:
            self._coverage.reset()
            if status.state != "stopped":
                self._near_end_seen = False
            return False
        evidence = self._coverage.add(
            PlaybackObservation(
                generation=generation,
                path=path.resolve(),
                playlist_id=status.playlist_id or self.active_vlc_id,
                state=status.state,
                position_ms=status.position_ms,
                duration_ms=status.duration_ms,
                rate=status.rate,
                request_started=status.request_started,
                response_received=status.response_received,
            )
        )
        if not self._coverage.recent_qualified_continuity and status.state != "stopped":
            self._near_end_seen = False
        if evidence.initialized:
            saved = await self._record_history(
                lambda: self.queue.database.merge_coverage(
                    path, evidence.ranges, status.duration_ms
                ),
                path,
            )
            if not saved:
                # Unsaved ranges are dropped; continuity restarts so later
                # evidence is never credited without its qualifying run.
                self._coverage.reset()
                return False
        return evidence.qualified

    def _leave_foreign_media(self) -> None:
        if self.foreign_media:
            self.foreign_media = False
            self.foreign_notice = None
            # Restore the current-plus-successor window on the next sync.
            self._playlist_sync_invalidated = True

    async def _enter_foreign_media_locked(self, status: VLCStatus, current: QueueEntry) -> None:
        """Pause tracking for media vlcq does not own, without dropping VLC.

        Nothing about the foreign media is adopted or written to history, and
        the user's VLC playlist item is left alone. VLC playlist identities are
        kept so returning to the owned item in VLC resumes tracking.
        """
        self._reset_playback_evidence()
        self._last_valid_status = None
        self.status = VLCStatus(
            status.state,
            status.position_ms,
            status.duration_ms,
            None,
            status.playlist_id,
            status.rate,
            status.request_started,
            status.response_received,
        )
        if not self.foreign_media:
            self.foreign_media = True
            self.foreign_notice = (
                "VLC is playing something outside the queue — tracking paused; "
                "play a queue item (or Space) to resume"
            )
        if current.state in {"playing", "paused"}:
            await self._run_database_operation(
                lambda: self.queue.set_current_state(current.id, "stopped")
            )

    async def _observe_locked(
        self,
        status: VLCStatus,
        *,
        generation: int | None = None,
        expected_path: Path | None = None,
        allow_advance: bool = True,
    ) -> None:
        # A response obtained before a transition belongs to the old media and
        # must not update the new media or trigger natural advancement.
        if generation is not None and generation != self._generation:
            return
        if status.state == "unavailable":
            return
        if self._status_matches_staged(status):
            self._leave_foreign_media()
            if allow_advance:
                await self._reconcile_staged_successor_locked(status, generation)
            return
        current = self.queue.current()
        if current is None:
            return
        if (
            status.state == "stopped"
            and status.path is None
            and status.playlist_id is None
            and self.active_vlc_id is None
            and self.last_error is None
        ):
            # Freshly launched VLC reports an identity-free stopped state. It
            # is not unexpected media, and reconnect is required to remain
            # idle until the user explicitly chooses what to play.
            self.status = status
            self._last_valid_status = None
            if current.state in {"playing", "paused"}:
                await self._run_database_operation(
                    lambda: self.queue.set_current_state(current.id, "stopped")
                )
            return
        if status.state == "stopped" and status.path is None and status.playlist_id is None:
            await self._observe_identity_free_stop_locked(
                status, current, generation=generation, allow_advance=allow_advance
            )
            return
        path_matches = status.path is not None and self._same_path(status.path, current.path)
        identity_matches = (
            status.playlist_id is not None
            and self.active_vlc_id is not None
            and status.playlist_id == self.active_vlc_id
        )
        path_conflicts = status.path is not None and not path_matches
        identity_conflicts = (
            status.playlist_id is not None
            and self.active_vlc_id is not None
            and not identity_matches
        )
        if not (path_matches or identity_matches) or path_conflicts or identity_conflicts:
            await self._enter_foreign_media_locked(status, current)
            return
        observed_path = status.path or expected_path or current.path
        if not self._same_path(observed_path, current.path):
            await self._enter_foreign_media_locked(status, current)
            return
        if self.foreign_media:
            # Back on the owned item: continuity restarts from here.
            self._leave_foreign_media()
            self._reset_playback_evidence()
        if not current.path.is_file():
            await self._run_database_operation(
                lambda: self.queue.set_current_state(current.id, "missing")
            )
            return
        previous_status = self._last_valid_status
        self.status = status
        self._last_valid_status = status
        await self._sync_queue_state(status, observed_path)
        try:
            trustworthy = not (status.state == "stopped" and status.position_ms == 0)
            await self._record_history(
                lambda: self.queue.update_progress(
                    observed_path,
                    status.position_ms,
                    status.duration_ms,
                    trustworthy=trustworthy,
                    resume_position_ms=status.position_ms,
                ),
                observed_path,
            )
        except FileNotFoundError:
            await self._run_database_operation(
                lambda: self.queue.set_current_state(current.id, "missing")
            )
            return
        evidence_qualified = await self._record_coverage_evidence(
            status, observed_path, self._generation if generation is None else generation
        )
        if (
            evidence_qualified
            and status.state == "playing"
            and status.duration_ms > 0
            and status.position_ms >= max(0, status.duration_ms - NATURAL_END_WINDOW_MS)
        ):
            self._near_end_seen = True
        if status.state == "stopped" and self._supports_natural_transition(
            previous_status, status
        ):
            self._near_end_seen = False
            # A failed history save must not stall the queue at a natural end.
            try:
                await self._record_history(
                    lambda: self.queue.update_progress(
                        observed_path,
                        status.position_ms,
                        status.duration_ms,
                        completed=True,
                        trustworthy=status.position_ms != 0,
                        resume_position_ms=(
                            status.position_ms if status.position_ms > 0 else None
                        ),
                    ),
                    observed_path,
                )
            except FileNotFoundError:
                pass  # the advance below records the missing file
            if allow_advance and (generation is None or generation == self._generation):
                await self._next_locked(completed=True)

    async def _observe_identity_free_stop_locked(
        self,
        status: VLCStatus,
        current: QueueEntry,
        *,
        generation: int | None,
        allow_advance: bool,
    ) -> None:
        """VLC stopped with nothing selected: Stop pressed, playlist cleared, or end.

        This is not unexpected media. A stop that matches the natural end of
        the observed item still completes it and advances; otherwise the item
        simply becomes stopped and its resume point is kept.
        """
        self._leave_foreign_media()
        previous_status = self._last_valid_status
        if self._supports_natural_transition(previous_status, status):
            assert previous_status is not None
            self._near_end_seen = False
            self._last_valid_status = None
            try:
                await self._record_history(
                    lambda: self.queue.update_progress(
                        current.path,
                        previous_status.position_ms,
                        previous_status.duration_ms,
                        completed=True,
                        trustworthy=False,
                    ),
                    current.path,
                )
            except FileNotFoundError:
                pass  # the advance below records the missing file
            if allow_advance and (generation is None or generation == self._generation):
                await self._next_locked(completed=True)
            return
        self._reset_playback_evidence()
        self._last_valid_status = None
        self.status = status
        if current.state in {"playing", "paused"}:
            await self._run_database_operation(
                lambda: self.queue.set_current_state(current.id, "stopped")
            )

    async def _observe(
        self,
        status: VLCStatus,
        *,
        generation: int | None = None,
        expected_path: Path | None = None,
        allow_advance: bool = True,
    ) -> None:
        async with self._transition_lock:
            await self._observe_locked(
                status,
                generation=generation,
                expected_path=expected_path,
                allow_advance=allow_advance,
            )

    async def _poll(self) -> None:
        delay = 1.0
        failures = 0
        while self._running and self.client:
            client = self.client
            try:
                # Status collection and interpretation belong to the same
                # serialized transition boundary as play/replay. Otherwise a
                # poll can observe the old VLC item after the queue has already
                # switched to a completed item being replayed and falsely
                # retire a healthy connection as unexpected media.
                async with self._transition_lock:
                    if self.client is not client:
                        continue
                    generation = self._generation
                    expected_path = self._current_expected_path()
                    self._history_failure = None
                    status = await asyncio.wait_for(client.status(), self.poll_timeout)
                    await self._observe_locked(
                        status, generation=generation, expected_path=expected_path
                    )
                    if self.client is client and self.last_error is None and not self.foreign_media:
                        await self._synchronize_playlist_window_locked()
                        if self.client is client and self.last_error is None:
                            await self._apply_automatic_subtitles_locked()
                    elif self.client is client and self.last_error is not None:
                        # Do not repair or delete an unexpected VLC item. Retire
                        # this connection and let an explicit reconnect establish
                        # a fresh owned playlist window.
                        self.client = None
                        await client.close()
                        break
                failures = 0
                # Surface a history-save failure for as long as it persists.
                self.observation_error = self._history_failure
                delay = (
                    1.0
                    if status.state == "playing"
                    else 2.0
                    if status.state == "paused"
                    else min(5.0, delay * 1.5)
                )
            except (VLCError, OSError, RuntimeError, AttributeError):
                failures += 1
                if failures < self.poll_failure_limit and self._owned_process_alive():
                    # Transient: keep the connection and try again shortly.
                    await asyncio.sleep(self.poll_retry_delay)
                    continue
                async with self._transition_lock:
                    # A play/reconnect may have recovered while this failed
                    # poll was waiting to reacquire the transition lock.
                    if self.client is not client or generation != self._generation:
                        continue
                    self.client = None
                    self._generation += 1
                    self._invalidate_playlist_window()
                    self.last_error = "VLC is unavailable — play again to restart, or press r"
                    self.status = VLCStatus("unavailable")
                    try:
                        await client.close()
                    except (VLCError, OSError, RuntimeError):
                        pass
                break
            except Exception as exc:  # noqa: BLE001 - the poll task must survive
                # Anything else (database contention, an unexpected value) is
                # not a VLC failure. Losing the poll task here would silently
                # stop progress tracking and auto-advance, so report and retry.
                self.observation_error = (
                    f"Playback tracking hiccup ({type(exc).__name__}); retrying"
                )
                delay = min(5.0, max(delay, 1.0) * 1.5)
            await asyncio.sleep(delay)

    async def stop_playback(self) -> bool:
        """Stop owned playback and require a matching stopped observation."""
        async with self._transition_lock:
            client = self.client
            if client is None:
                return False
            await self._capture_final_observation_locked()
            self._reset_playback_evidence()
            self._generation += 1
            current = self.queue.current()
            expected = current.path if current else None
            try:
                response = await client.command("pl_stop")
                if response.state != "stopped":
                    return False
                if (
                    expected is not None
                    and response.path is not None
                    and not self._same_path(response.path, expected)
                ):
                    return False
                if current is not None:
                    await self._run_database_operation(
                        lambda: self.queue.set_current_state(current.id, "stopped")
                    )
                self.status = VLCStatus(
                    "stopped", response.position_ms, response.duration_ms, expected
                )
                self._last_valid_status = self.status
                return True
            except (VLCError, OSError, RuntimeError):
                return False

    async def stop(self, stop_vlc: bool = True) -> None:
        async with self._transition_lock:
            self._running = False
            if self._poll_task:
                current_task = asyncio.current_task()
                if self._poll_task is not current_task:
                    self._poll_task.cancel()
                    try:
                        await self._poll_task
                    except asyncio.CancelledError:
                        pass
                self._poll_task = None
            await self._capture_final_observation_locked()
            self._reset_playback_evidence()
            self._generation += 1
            if stop_vlc:
                await self.process.stop()
            elif self.client:
                await self.client.close()
            self.client = None
            self._invalidate_playlist_window()
            self.foreign_media = False
            self.foreign_notice = None
            self.queue.invalidate_undo()
            current = self.queue.current()
            if current is not None and current.state in {"playing", "paused"}:
                await self._run_database_operation(
                    lambda: self.queue.set_current_state(current.id, "stopped")
                )
            self.status = VLCStatus("unavailable")
