from __future__ import annotations

import asyncio
import sqlite3
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from stat import S_ISREG
from typing import Any, ClassVar, Literal

from rich.text import Text
from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.css.query import NoMatches
from textual.screen import ModalScreen
from textual.widget import Widget
from textual.widgets import Button, Input, Label, ListItem, ListView, Static

from .config import resolve_watched_percent
from .controller import PlaybackController, ResumeChoiceRequired, ResumeOffer
from .database import Database
from .downloads import DownloadSnapshot, DownloadStatus, QBittorrentDownloads, aggregate, format_eta
from .identity import FileIdentity, file_identity
from .models import BrowserEntry, HistoryProjection, QueueEntry, TreeEntry
from .paths import VIDEO_EXTENSIONS, PathError, is_beneath, list_folder, natural_key, root_for
from .queue import QueueService
from .subtitles import (
    SubtitleChoice,
    SubtitleDiscovery,
    SubtitleSnapshot,
    SubtitleTarget,
    choose_english_candidate,
    match_remembered_candidate,
)
from .vlc import VLCError


def _update_if_changed(widget: Static, content: str | Text) -> None:
    """Static.update always invalidates layout, even for identical content.

    Rich Text equality alone ignores its base style and layout attributes, so
    compare those too: a watched/style-only transition must still be painted.
    """
    previous = widget.renderable
    if isinstance(previous, Text) and isinstance(content, Text):
        if previous == content and all(
            getattr(previous, name) == getattr(content, name)
            for name in ("style", "justify", "overflow", "no_wrap", "end", "tab_size")
        ):
            return
    elif isinstance(previous, str) and isinstance(content, str) and previous == content:
        return
    widget.update(content)


# Errors a playback key can surface. Reporting them keeps the TUI (and the VLC
# it supervises) alive; VLCError and PathError are Runtime/ValueError subclasses.
_TRANSPORT_ERRORS: tuple[type[BaseException], ...] = (
    OSError,
    RuntimeError,
    IndexError,
    ValueError,
    sqlite3.Error,
)


def _file_identities(
    paths: list[Path], root: Path | Sequence[Path]
) -> list[tuple[Path, FileIdentity | None]]:
    """Canonicalize and validate a batch of paths in one worker-thread hop."""
    results: list[tuple[Path, FileIdentity | None]] = []
    for raw in paths:
        try:
            canonical = raw.expanduser().resolve(strict=False)
        except (OSError, RuntimeError):
            results.append((raw, None))
            continue
        fingerprint: FileIdentity | None = None
        try:
            if is_beneath(canonical, root):
                stat = canonical.stat()
                if S_ISREG(stat.st_mode):
                    fingerprint = file_identity(canonical, stat)
        except (OSError, RuntimeError):
            fingerprint = None
        results.append((canonical, fingerprint))
    return results


_QUEUE_ONLY_ACTIONS = frozenset({"move-up", "move-down", "remove-queue", "details-queue"})


def _file_identity(
    raw_path: Path, root: Path | Sequence[Path]
) -> tuple[Path, FileIdentity] | None:
    """Resolve and stat one browser path away from the Textual event loop."""
    try:
        path = raw_path.expanduser().resolve(strict=False)
        if not is_beneath(path, root) or not path.is_file():
            return None
        stat = path.stat()
        return path, file_identity(path, stat)
    except (OSError, RuntimeError):
        return None


@dataclass(frozen=True)
class FileTarget:
    path: Path
    root_generation: int
    selected_paths: tuple[Path, ...] = ()
    playback_generation: int | None = None


@dataclass(frozen=True)
class QueueTarget:
    entry_id: int
    root_generation: int
    playback_generation: int | None = None


@dataclass(frozen=True)
class SectionTarget:
    section: Literal["files", "queue"]
    root_generation: int


type ContextTarget = FileTarget | QueueTarget | SectionTarget


@dataclass(frozen=True)
class ContextAction:
    key: str
    label: str
    target: ContextTarget
    enabled: bool = True


class CompactButton(Button):
    """A one-cell-friendly button without a delay between fast mouse clicks."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.active_effect_duration = 0


def render_filename(name: str, *, folder: bool = False, depth: int = 0, expanded: bool = False) -> Text:
    """Render literal filename syntax as semantic Rich spans.

    No filename is parsed for episode/show meaning: the returned text is the
    original name with only presentation styles attached to its spans.
    """
    text = Text(no_wrap=True, overflow="ellipsis")
    prefix = "  " * max(0, depth)
    if folder:
        text.append(prefix + ("▾ " if expanded else "▸ "), style="bold cyan")
        suffix = ""
    else:
        text.append(prefix)
        suffix = Path(name).suffix
    stem = name[: -len(suffix)] if suffix else name
    index = 0
    bracket = False
    while index < len(stem):
        character = stem[index]
        if character == "[":
            bracket = True
            text.append(character, style="bold magenta")
        elif character == "]" and bracket:
            bracket = False
            text.append(character, style="bold magenta")
        elif bracket:
            text.append(character, style="magenta")
        elif character.isdigit():
            end = index + 1
            while end < len(stem) and stem[end].isdigit():
                end += 1
            text.append(stem[index:end], style="bold yellow")
            index = end - 1
        elif not character.isalnum() and character != "_":
            text.append(character, style="bright_black")
        else:
            text.append(character, style="white")
        index += 1
    if suffix:
        text.append(suffix, style="bold green")
    return text


class HistoricalCoverage(Static):
    """Compact read-only unique played coverage value."""

    def __init__(self, percentage: int | None, *, watched: bool = False) -> None:
        super().__init__(classes="history-value")
        self.percentage = percentage
        self.set_percentage(percentage, watched=watched)

    def set_percentage(self, percentage: int | None, *, watched: bool = False) -> None:
        self.percentage = percentage
        value = "—" if percentage is None else f"{percentage}%"
        style = "bright_black" if percentage is None else ("bold green" if watched else "yellow")
        text = Text("hist ", style="bright_black", no_wrap=True)
        text.append(f"{value:>4}", style=style)
        _update_if_changed(self, text)


class ItemProgress(Static):
    """Read-only current/latest-view position for a Queue row."""

    BAR_WIDTH = 8

    def __init__(self, position_ms: int | None, duration_ms: int | None) -> None:
        super().__init__(classes="current-progress")
        self.set_position(position_ms, duration_ms)

    def set_position(self, position_ms: int | None, duration_ms: int | None) -> None:
        if position_ms is None:
            _update_if_changed(self, Text("[????????] --% --:--/--:--", style="bright_black", no_wrap=True))
            return
        duration = duration_ms if duration_ms is not None and duration_ms > 0 else None
        percent = min(100, max(0, position_ms) * 100 // duration) if duration else None
        filled = round(self.BAR_WIDTH * percent / 100) if percent is not None else 0
        current = VLCQApp._format_time(position_ms)
        total = VLCQApp._format_time(duration) if duration else "--:--"
        value = f"{percent}%" if percent is not None else "--%"
        if percent is None:
            progress_style = "bright_black"
        elif percent < 34:
            progress_style = "bold red"
        elif percent < 67:
            progress_style = "bold yellow"
        else:
            progress_style = "bold green"
        text = Text("[", style="bright_black", no_wrap=True)
        text.append("█" * filled, style=progress_style)
        text.append("░" * (self.BAR_WIDTH - filled) + "] ", style="bright_black")
        text.append(f"{value:>4} {current}", style=progress_style)
        text.append(f"/{total}", style="bright_black")
        _update_if_changed(self, text)


class DownloadBadge(Static):
    """qBittorrent progress for a file (or a folder's contents) still downloading.

    Hidden entirely when nothing beneath the row is downloading, so ordinary
    rows keep their existing layout.
    """

    def __init__(self, status: DownloadStatus | None = None) -> None:
        super().__init__(classes="download-badge", markup=False)
        self.status: DownloadStatus | None = None
        self.display = False
        self.set_status(status)

    def set_status(self, status: DownloadStatus | None) -> None:
        if status == self.status:
            return
        self.status = status
        if status is None:
            self.display = False
            return
        style = {
            "downloading": "bold cyan",
            "stalled": "yellow",
        }.get(status.state, "bright_black")
        text = Text(f"↓{status.percent:>2}%", style=style, no_wrap=True)
        if status.state == "downloading":
            if eta := format_eta(status.eta_seconds):
                text.append(f" {eta}", style="cyan")
        else:
            text.append(f" {status.state}", style=style)
        _update_if_changed(self, text)
        self.display = True


class SubtitleSubitem(Static):
    """An always-visible, focusable subtitle child row."""

    can_focus = True

    def __init__(self, path: Path, renderable: Text) -> None:
        self.path = path
        super().__init__(renderable, classes="subtitle-subitem", markup=False)


class BrowserListItem(ListItem):
    path: Path
    is_dir: bool
    depth: int

    def __init__(
        self,
        entry: BrowserEntry,
        renderable: Text,
        selected: bool = False,
        *,
        depth: int = 0,
        history_percentage: int | None = None,
        history_watched: bool = False,
        history_visible: bool = False,
        subtitle_renderable: Text | None = None,
        download_status: DownloadStatus | None = None,
    ) -> None:
        self.path = entry.path
        self.is_dir = entry.is_dir
        self.depth = depth
        classes = "folder-entry" if entry.is_dir else "video-entry"
        if selected:
            classes += " selected-video"
        if entry.is_dir:
            super().__init__(
                Horizontal(
                    Label(renderable, classes="row-label folder-label", markup=False),
                    DownloadBadge(download_status),
                    classes="browser-row",
                ),
                classes=classes,
            )
        else:
            marker = "☑" if selected else "☐"
            subtitle = subtitle_renderable or Text("Inspecting…", no_wrap=True)
            super().__init__(
                Horizontal(
                    CompactButton(
                        marker,
                        classes="browser-check",
                        tooltip="Deselect video" if selected else "Select video",
                    ),
                    Label(renderable, classes="row-label", markup=False),
                    DownloadBadge(download_status),
                    SubtitleSubitem(entry.path, subtitle),
                    HistoricalCoverage(history_percentage, watched=history_watched),
                    classes="browser-row",
                ),
                classes=classes,
            )


class QueueListItem(ListItem):
    """A queue row carrying its database identity independently of its label."""

    entry_id: int

    def __init__(
        self,
        entry: QueueEntry,
        current_id: int | None,
        selected_id: int | None,
        renderable: Text,
        *,
        history_percentage: int | None = None,
        history_watched: bool = False,
        history_visible: bool = False,
        current_position_ms: int | None = 0,
        current_duration_ms: int | None = None,
        subtitle_renderable: Text | None = None,
        download_status: DownloadStatus | None = None,
    ) -> None:
        del history_visible
        self.entry_id = entry.id
        subtitle = subtitle_renderable or Text("Inspecting…", no_wrap=True)
        super().__init__(
            Horizontal(
                Label(renderable, classes="row-label", markup=False),
                DownloadBadge(download_status),
                SubtitleSubitem(entry.path, subtitle),
                ItemProgress(current_position_ms, current_duration_ms),
                HistoricalCoverage(history_percentage, watched=history_watched),
                classes="queue-row",
            )
        )
        del current_id
        self.set_class(selected_id == entry.id, "queue-selected")


class RootPrompt(ModalScreen[str | None]):
    BINDINGS: ClassVar = [Binding("escape", "cancel", "Cancel")]

    def compose(self) -> ComposeResult:
        yield Static("Open library folder", classes="dialog-title")
        yield Input(placeholder="/path/to/folder", id="root-input")
        with Horizontal(classes="dialog-actions"):
            yield Button("Open", id="root-open", variant="primary")
            yield Button("Cancel", id="root-cancel")

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.dismiss(event.value)

    def action_cancel(self) -> None:
        self.dismiss(None)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "root-open":
            self.dismiss(self.query_one("#root-input", Input).value)
        elif event.button.id == "root-cancel":
            self.dismiss(None)


class SearchFilterPrompt(ModalScreen[tuple[str, str] | None]):
    BINDINGS: ClassVar = [Binding("escape", "cancel", "Cancel")]

    def __init__(self, query: str, history_filter: str) -> None:
        super().__init__()
        self.initial_query = query
        self.history_filter = history_filter

    def compose(self) -> ComposeResult:
        yield Static("Search and filter Files", classes="dialog-title")
        yield Input(value=self.initial_query, placeholder="filename contains…", id="search-input")
        with Horizontal(classes="dialog-actions search-filters"):
            yield Button("All", id="search-filter-all")
            yield Button("In progress", id="search-filter-progress")
            yield Button("Not watched", id="search-filter-not-completed")
        with Horizontal(classes="dialog-actions"):
            yield Button("Apply", id="search-apply", variant="primary")
            yield Button("Clear", id="search-clear")
            yield Button("Cancel", id="search-cancel")

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.dismiss((event.value, self.history_filter))

    def action_cancel(self) -> None:
        self.dismiss(None)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        button_id = event.button.id
        if button_id in {"search-filter-all", "search-filter-progress", "search-filter-not-completed"}:
            self.history_filter = {
                "search-filter-all": "all",
                "search-filter-progress": "progress",
                "search-filter-not-completed": "not-completed",
            }[button_id]
        elif button_id == "search-apply":
            self.dismiss((self.query_one("#search-input", Input).value, self.history_filter))
        elif button_id == "search-clear":
            self.dismiss(("", "all"))
        elif button_id == "search-cancel":
            self.dismiss(None)


class ResumePrompt(ModalScreen[str | None]):
    BINDINGS: ClassVar = [
        Binding("escape", "cancel", "Cancel"),
        Binding("r", "resume", "Resume"),
        Binding("s", "start_over", "Start over"),
    ]

    def __init__(self, offer: ResumeOffer) -> None:
        super().__init__()
        self.offer = offer

    def compose(self) -> ComposeResult:
        label = "Resume from furthest recorded progress" if self.offer.legacy_fallback else "Resume"
        yield Static(f"{label}? Start over preserves history.", classes="dialog-title")
        with Horizontal(classes="dialog-actions"):
            yield Button(label, id="resume-choice", variant="primary")
            yield Button("Start over", id="start-over-choice")
            yield Button("Cancel", id="resume-cancel")

    def action_resume(self) -> None:
        self.dismiss("resume")

    def action_start_over(self) -> None:
        self.dismiss("start_over")

    def action_cancel(self) -> None:
        self.dismiss(None)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        choices: dict[str, str | None] = {
            "resume-choice": "resume",
            "start-over-choice": "start_over",
            "resume-cancel": None,
        }
        if event.button.id in choices:
            self.dismiss(choices[event.button.id])


class DetailsPrompt(ModalScreen[str | None]):
    BINDINGS: ClassVar = [Binding("escape", "cancel", "Close")]

    def __init__(self, text: str, can_resume: bool, can_start_over: bool) -> None:
        super().__init__()
        self.details_text = text
        self.can_resume = can_resume
        self.can_start_over = can_start_over

    def compose(self) -> ComposeResult:
        yield Static(self.details_text, id="details-content", classes="details-content", markup=False)
        with Horizontal(classes="dialog-actions"):
            yield Button("Resume", id="details-resume", variant="primary", disabled=not self.can_resume)
            yield Button("Start over", id="details-start-over", disabled=not self.can_start_over)
            yield Button("Close", id="details-close")

    def action_cancel(self) -> None:
        self.dismiss(None)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "details-resume" and self.can_resume:
            self.dismiss("resume")
        elif event.button.id == "details-start-over" and self.can_start_over:
            self.dismiss("start_over")
        elif event.button.id == "details-close":
            self.dismiss(None)


class SubtitleLoading(ModalScreen[None]):
    """Cancelable placeholder shown while ffprobe runs off the UI path."""

    BINDINGS: ClassVar = [Binding("escape", "cancel", "Cancel")]

    def compose(self) -> ComposeResult:
        yield Static("Inspecting subtitles…", classes="dialog-title")
        yield Button("Cancel", id="subtitle-loading-cancel")

    def action_cancel(self) -> None:
        self.dismiss(None)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "subtitle-loading-cancel":
            self.dismiss(None)


class SubtitlePicker(ModalScreen[SubtitleChoice | None]):
    """A bounded picker for offline candidates and generation-local VLC tracks."""

    BINDINGS: ClassVar = [Binding("escape", "cancel", "Cancel")]

    def __init__(self, snapshot: SubtitleSnapshot, active: SubtitleChoice | None = None) -> None:
        super().__init__()
        self.snapshot = snapshot
        self.active = active
        self.choices = [
            SubtitleChoice.off(),
            *(
                SubtitleChoice.candidate_choice(candidate)
                for candidate in snapshot.candidates
            ),
            *(SubtitleChoice.track_choice(track) for track in snapshot.tracks),
        ]

    def compose(self) -> ComposeResult:
        yield Static("Subtitles", classes="dialog-title")
        with VerticalScroll(id="subtitle-picker-list"):
            if self.snapshot.planned_choice is not None:
                planned_label = self._choice_label(self.snapshot.planned_choice)
                yield Static(
                    f"★ Planned: {planned_label} (not active in VLC)",
                    id="subtitle-planned",
                    classes="subtitle-choice",
                )
            if not self._active_choice_is_identifiable() and not self.snapshot.candidates:
                yield Static(
                    "● VLC current/default · exact track not reported",
                    id="subtitle-active-unknown",
                    classes="subtitle-choice",
                )
            for index, choice in enumerate(self.choices):
                label = self._choice_label(choice)
                is_active = self._is_active(choice)
                planned = self._is_planned(choice)
                yield Button(
                    ("★ " if planned else "● " if is_active else "○ ") + label,
                    id=f"subtitle-choice-{index}",
                    classes="subtitle-choice",
                )
        yield Button("Cancel", id="subtitle-cancel")

    @staticmethod
    def _choice_label(choice: SubtitleChoice) -> str:
        if choice.mode == "off":
            return "Off"
        if choice.candidate is not None:
            return choice.candidate.label
        assert choice.track is not None
        return choice.track.label

    def _is_planned(self, choice: SubtitleChoice) -> bool:
        planned = self.snapshot.planned_choice
        if planned is None or planned.mode != choice.mode:
            return False
        if planned.mode == "off":
            return True
        if planned.candidate is not None and choice.candidate is not None:
            return planned.candidate.identity == choice.candidate.identity
        return False

    def _active_choice_is_identifiable(self) -> bool:
        if self.active is not None:
            if self.active.mode == "off":
                return True
            if self.active.track is not None:
                return any(
                    track.track_id == self.active.track.track_id for track in self.snapshot.tracks
                )
            return False
        return not self.snapshot.tracks or any(
            track.active is not None for track in self.snapshot.tracks
        )

    def _is_active(self, choice: SubtitleChoice) -> bool:
        if self.active is not None:
            if self.active.mode != choice.mode:
                return False
            if choice.mode == "off":
                return True
            if self.active.track is not None and choice.track is not None:
                return self.active.track.track_id == choice.track.track_id
            return False
        if choice.candidate is not None:
            return False
        if choice.mode == "track" and choice.track is not None:
            return choice.track.active is True
        if choice.mode == "off":
            return not self.snapshot.tracks or (
                any(track.active is not None for track in self.snapshot.tracks)
                and not any(track.active is True for track in self.snapshot.tracks)
            )
        return False

    def on_mount(self) -> None:
        first = next(iter(self.query(Button)), None)
        if first is not None:
            first.focus()

    def action_cancel(self) -> None:
        self.dismiss(None)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        button_id = event.button.id
        if button_id == "subtitle-cancel":
            self.dismiss(None)
            return
        if button_id is None or not button_id.startswith("subtitle-choice-"):
            return
        try:
            index = int(button_id.rsplit("-", 1)[1])
            self.dismiss(self.choices[index])
        except (IndexError, ValueError):
            self.dismiss(None)


class ActionMenu(ModalScreen[ContextAction | None]):
    BINDINGS: ClassVar = [Binding("escape", "cancel", "Close")]

    def __init__(self, actions: list[ContextAction], source: Widget | None, x: int, y: int) -> None:
        super().__init__()
        self.actions = actions
        self.source = source
        self.menu_x = x
        self.menu_y = y

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="context-menu"):
            for index, action in enumerate(self.actions):
                yield Button(
                    action.label,
                    id=f"context-action-{index}",
                    disabled=not action.enabled,
                    classes="context-action",
                )

    def on_mount(self) -> None:
        menu = self.query_one("#context-menu")
        menu_width = min(40, max(24, self.app.size.width - 2))
        menu_height = min(max(4, len(self.actions) + 2), max(5, self.app.size.height - 2))
        menu.styles.width = menu_width
        menu.styles.height = menu_height
        menu.styles.offset = (
            max(0, min(self.menu_x, self.app.size.width - menu_width)),
            max(0, min(self.menu_y, self.app.size.height - menu_height)),
        )
        first = next((button for button, action in zip(menu.query(Button), self.actions) if action.enabled), None)
        if first is not None:
            first.focus()

    def on_click(self, event: events.Click) -> None:
        if (
            self.source is not None
            and event.screen_x is not None
            and event.screen_y is not None
            and self.source.region.contains(event.screen_x, event.screen_y)
        ):
            return
        menu = self.query_one("#context-menu")
        if event.widget is None or menu not in event.widget.ancestors_with_self:
            self.dismiss(None)

    def action_cancel(self) -> None:
        self.dismiss(None)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.disabled or event.button.id is None:
            return
        try:
            index = int(event.button.id.rsplit("-", 1)[1])
            self.dismiss(self.actions[index])
        except (IndexError, ValueError):
            self.dismiss(None)


class ConfirmDeleteWatched(ModalScreen[bool]):
    BINDINGS: ClassVar = [Binding("escape", "cancel", "Cancel")]
    DEFAULT_CSS = """
    ConfirmDeleteWatched { align: center middle; }
    #delete-watched-dialog { width: 90%; height: 80%; padding: 1; background: $surface; border: solid $error; }
    #delete-watched-list { height: 1fr; }
    #delete-watched-list > Vertical { height: auto; margin-bottom: 1; }
    #delete-watched-list .delete-preview-row { width: auto; min-width: 100%; height: 1; }
    #delete-watched-list .delete-path { height: auto; color: $text-muted; }
    #delete-watched-list { overflow-x: auto; }
    """

    def __init__(self, paths: tuple[Path, ...]) -> None:
        super().__init__()
        self.paths = paths

    def compose(self) -> ComposeResult:
        with Vertical(id="delete-watched-dialog"):
            yield Static(f"Permanently delete {len(self.paths)} watched video files? This cannot be undone.")
            yield Static("Entire current library, including subfolders. Subtitles and current playback are excluded.")
            with VerticalScroll(id="delete-watched-list"):
                for path in self.paths:
                    app = self.app
                    assert isinstance(app, VLCQApp)
                    history = app.database.history_for(path, root=app.roots)
                    with Vertical():
                        with Horizontal(classes="delete-preview-row"):
                            yield Label(render_filename(path.name), classes="row-label", markup=False)
                            yield Static(app._subtitle_renderable(path), classes="subtitle-subitem", markup=False)
                            yield HistoricalCoverage(
                                history.coverage_percentage() if history else None,
                                watched=history is not None and history.coverage_watched(app.watched_percent),
                            )
                        yield Static(str(path), classes="delete-path", markup=False)
            with Horizontal(classes="dialog-actions"):
                yield Button("Cancel", id="delete-watched-cancel")
                yield Button("Delete files", id="delete-watched-confirm", variant="error")

    def on_mount(self) -> None:
        self.query_one("#delete-watched-cancel", Button).focus()

    def action_cancel(self) -> None:
        self.dismiss(False)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        self.dismiss(event.button.id == "delete-watched-confirm")


class ConfirmClear(ModalScreen[bool]):
    BINDINGS: ClassVar = [
        Binding("y", "confirm", "Yes"),
        Binding("n,escape", "cancel", "No"),
    ]

    def compose(self) -> ComposeResult:
        yield Static("Clear watched/completed queue entries? Media files will not be changed.", classes="dialog-title")
        with Horizontal(classes="dialog-actions"):
            yield Button("Clear", id="clear-confirm", variant="error")
            yield Button("Cancel", id="clear-cancel")

    def action_confirm(self) -> None:
        self.dismiss(True)

    def action_cancel(self) -> None:
        self.dismiss(False)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "clear-confirm":
            self.dismiss(True)
        elif event.button.id == "clear-cancel":
            self.dismiss(False)


class ConfirmClearAll(ModalScreen[bool]):
    BINDINGS: ClassVar = [
        Binding("y", "confirm", "Yes"),
        Binding("n,escape", "cancel", "No"),
    ]

    def compose(self) -> ComposeResult:
        yield Static("Clear every queue entry? Media files will not be changed.", classes="dialog-title")
        with Horizontal(classes="dialog-actions"):
            yield Button("Clear all", id="clear-all-confirm", variant="error")
            yield Button("Cancel", id="clear-all-cancel")

    def action_confirm(self) -> None:
        self.dismiss(True)

    def action_cancel(self) -> None:
        self.dismiss(False)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "clear-all-confirm":
            self.dismiss(True)
        elif event.button.id == "clear-all-cancel":
            self.dismiss(False)


class QuitPrompt(ModalScreen[bool | None]):
    BINDINGS: ClassVar = [
        Binding("s", "stop", "Quit and stop VLC"),
        Binding("escape", "cancel", "Cancel"),
    ]

    def compose(self) -> ComposeResult:
        yield Static("Quit vlcq and stop its VLC instance?", classes="dialog-title")
        with Horizontal(classes="dialog-actions"):
            yield Button("Quit and stop VLC", id="quit-stop", variant="warning")
            yield Button("Cancel", id="quit-cancel")

    def action_stop(self) -> None:
        self.dismiss(True)

    def action_cancel(self) -> None:
        self.dismiss(None)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        choices: dict[str, bool | None] = {
            "quit-stop": True,
            "quit-cancel": None,
        }
        if event.button.id in choices:
            self.dismiss(choices[event.button.id])


class NoticeDetailsPrompt(ModalScreen[None]):
    BINDINGS: ClassVar = [Binding("escape", "cancel", "Close")]

    def __init__(self, message: str) -> None:
        super().__init__()
        self.message = message

    def compose(self) -> ComposeResult:
        yield Static(self.message, classes="details-content", markup=False)
        yield Button("Close", id="notice-details-close")

    def action_cancel(self) -> None:
        self.dismiss(None)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "notice-details-close":
            self.dismiss(None)


HELP_TEXT = """\
Browse   o open folder · ←/→ or Backspace collapse/expand · Enter play/open
         / search & filter · F5 refresh files
Select   v toggle · Cmd/Ctrl-click toggle · Shift-click range · Esc clear selection
Queue    a add · A add & play · d remove · J/K move · u undo · r retry · c clear watched
Play     Space pause · n/p next/previous · [ ] seek 10s · R resume · S start over
Other    Shift+F10 actions menu · ? help · q or Ctrl+C quit

VLC's own controls also work. Native Next is supported; native Previous and \
arbitrary VLC playlist navigation are not.
Click a row's subtitle badge to inspect or pick subtitles. Queue … holds \
Reconnect, Help, Quit, and the Remember subtitles / Prefer English toggles."""


class HelpPrompt(ModalScreen[None]):
    BINDINGS: ClassVar = [Binding("escape", "cancel", "Close")]

    def compose(self) -> ComposeResult:
        yield Static(
            HELP_TEXT,
            classes="help-content",
            markup=False,
        )
        yield Button("Close", id="help-close")

    def action_cancel(self) -> None:
        self.dismiss(None)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "help-close":
            self.dismiss(None)


# Replace Textual's default Ctrl+Q quit and Ctrl+C help bindings with the
# application's confirmation flow below.
class VLCQApp(App[None], inherit_bindings=False):
    TITLE = "vlcq"
    CSS = """
    #sections { height: 1fr; width: 1fr; }
    .section { height: 1fr; min-height: 1; background: $surface; }
    #queue-section { background: $surface-darken-1; }
    .section.collapsed { height: 1; min-height: 1; }
    .section.focused { background: $primary-background; }
    #queue-section.focused { background: $secondary-background; }
    .section-header { height: 1; min-height: 1; width: 1fr; }
    .section-header Button {
        width: auto; min-width: 3; height: 1; min-height: 1; margin: 0; padding: 0 1;
        border: none; content-align: center middle;
    }
    #files-toggle, #queue-toggle, #files-actions, #queue-actions { width: 3; min-width: 3; padding: 0; }
    #files-open, #files-search, #files-refresh, #files-add, #files-up, #files-sort,
    #files-clear-selection, #queue-remove, #queue-up, #queue-down,
    #queue-clear, #queue-sort, #queue-undo, #queue-clear-all { min-width: 5; }
    .responsive-action { display: none; }
    .section-name { width: auto; min-width: 7; height: 1; text-style: bold; }
    .section-title { width: auto; max-width: 30%; height: 1; padding: 0 1; color: $text-muted; overflow-x: hidden; }
    .section-body { height: 1fr; min-height: 1; }
    .section.collapsed .section-body { display: none; }
    #browser, #queue { height: 1fr; min-height: 1; overflow-x: auto; overflow-y: auto; }
    #browser > ListItem, #queue > ListItem { width: auto; min-width: 100%; height: 1; min-height: 1; }
    .browser-row, .queue-row { width: 1fr; height: 1; min-height: 1; }
    .browser-check { width: 3; min-width: 3; height: 1; min-height: 1; margin: 0; padding: 0; border: none; }
    .subtitle-subitem {
        width: auto; height: 1; min-height: 1; margin: 0 0 0 1; padding: 0 1;
        content-align: left middle; text-align: left; color: white; background: $boost;
        overflow-x: hidden;
    }
    .subtitle-subitem:hover, .subtitle-subitem:focus { color: white; background: $surface-lighten-2; }
    .row-label { width: auto; height: 1; min-height: 1; overflow-x: hidden; }
    .folder-label { width: auto; padding: 0 1; background: #0b1f3a; }
    .current-progress { width: auto; min-width: 20; height: 1; min-height: 1; margin-left: 1; padding: 0; content-align: left middle; overflow-x: hidden; }
    .download-badge { width: auto; height: 1; min-height: 1; margin-left: 1; padding: 0; content-align: left middle; }
    .history-value { width: auto; min-width: 8; height: 1; min-height: 1; margin-left: 1; padding: 0; content-align: left middle; }
    .folder-entry { background: transparent; }
    .video-entry { color: $text; }
    .selected-video { color: $warning; text-style: bold; }
    .queue-selected { background: $boost; text-style: bold; }
    #notice { display: none; height: 1; min-height: 1; padding: 0 1; color: $text; background: $boost; overflow-x: hidden; }
    #context-menu { position: absolute; background: $surface; border: round $accent; padding: 0; overflow-y: auto; }
    .context-action { width: 1fr; min-width: 20; height: 1; min-height: 1; margin: 0; padding: 0 1; border: none; content-align: left middle; }
    .dialog-actions { height: 1; min-height: 1; align-horizontal: center; }
    .dialog-actions Button {
        height: 1; min-height: 1; min-width: 10; margin: 0 1; padding: 0 1;
        border: none; content-align: center middle;
    }
    .dialog-title, .details-content, .help-content { width: 80%; max-height: 12; padding: 1; background: $surface; border: solid $accent; }
    .details-content, .help-content { height: auto; overflow-y: auto; }
    .help-content { max-height: 80%; }
    #subtitle-picker-list { width: 80%; max-height: 12; padding: 0; background: $surface; border: solid $accent; overflow-y: auto; }
    .subtitle-choice { width: 1fr; min-width: 20; height: 1; min-height: 1; margin: 0; padding: 0 1; border: none; content-align: left middle; }
    SubtitlePicker, SubtitleLoading { align: center middle; }
    RootPrompt, SearchFilterPrompt, ResumePrompt, DetailsPrompt, ConfirmClear, ConfirmClearAll, QuitPrompt, HelpPrompt, NoticeDetailsPrompt { align: center middle; }
    RootPrompt > Input, SearchFilterPrompt > Input { width: 80%; background: $surface; }
    """
    BINDINGS: ClassVar = [
        Binding("o", "open_root", "Open folder"),
        Binding("backspace", "parent", "Parent"),
        Binding("enter", "activate", "Open/play", priority=True),
        Binding("v", "select", "Select"),
        Binding("a", "add_selected", "Add"),
        Binding("A", "add_and_play", "Add & play"),
        Binding("u", "undo", "Undo"),
        Binding("space", "pause", "Play/pause"),
        Binding("d,delete", "remove", "Remove"),
        Binding("J", "move_down", "Move down"),
        Binding("K", "move_up", "Move up"),
        Binding("n", "next", "Next"),
        Binding("p", "previous", "Previous"),
        Binding("left", "left", "Up/back", priority=True),
        Binding("right", "right", "Open/forward", priority=True),
        Binding("[", "seek(-10)", "Back 10s", show=False),
        Binding("]", "seek(10)", "Forward 10s", show=False),
        Binding("r", "retry", "Retry"),
        Binding("R", "resume_highlighted", "Resume", show=False),
        Binding("S", "start_over_highlighted", "Start over", show=False),
        Binding("c", "clear_completed", "Clear watched"),
        Binding("shift+f10", "context_menu", "Actions"),
        Binding("slash", "search_filter", "Search", show=False),
        Binding("f5", "refresh_files", "Refresh", show=False),
        Binding("escape", "escape", "Clear selection", show=False),
        Binding("?", "help", "Help"),
        Binding("ctrl+c", "quit_app", "Quit"),
        Binding("q", "quit_app", "Quit"),
    ]

    def __init__(
        self,
        *,
        root: Path,
        database: Database,
        extra_roots: Sequence[Path] | None = None,
        no_vlc: bool = False,
        autoplay: bool = False,
        watched_percent: int | None = None,
        downloads: QBittorrentDownloads | None = None,
    ) -> None:
        super().__init__()
        # Optional read-only qBittorrent (torq) progress source; None in tests
        # and whenever the integration is disabled.
        self.downloads = downloads
        self.download_status: DownloadSnapshot = {}
        self._download_folder_memo: dict[Path, DownloadStatus | None] = {}
        self._download_task: asyncio.Task[None] | None = None
        self.watched_percent = resolve_watched_percent(watched_percent)
        self.database = database
        self.queue = QueueService(database, self.watched_percent)
        self.root = self.queue.open(root, extra_roots)
        # Every library root, primary first.  With more than one, each root is
        # shown as a top-level folder in Files.
        self.roots: tuple[Path, ...] = self.queue.roots
        # Keep the one-shot repair signal so initial rendering does not turn
        # an invalid persisted identity into a new, unrelated highlight.
        self._queue_selection_invalidated = self.database.consume_selected_identity_invalidated()
        # ``browser_path`` remains as a compatibility/navigation anchor for
        # integrations, while the visible model is always rooted at ``root``.
        self.browser_path = self.root
        self.browser_entries: list[BrowserEntry] = []
        self._browser_source_entries: list[BrowserEntry] = []
        self._tree_children: dict[Path, list[BrowserEntry]] = {}
        self._tree_loaded: set[Path] = set()
        # A multi-root library starts with each root's folder row expanded.
        self.expanded_paths: set[Path] = set(self.roots) if len(self.roots) > 1 else set()
        self._tree_tasks: dict[Path, asyncio.Task[None]] = {}
        self._tree_generation = 0
        self._search_generation = 0
        self._recursive_entries: list[BrowserEntry] = []
        self._recursive_task: asyncio.Task[None] | None = None
        self._recursive_cancel: threading.Event | None = None
        self._search_loading = False
        self.selected_paths: set[Path] = set()
        self._browser_selection_anchor: Path | None = None
        self._browser_highlight_path: Path | None = None
        self.history: dict[Path, HistoryProjection] = {}
        self._history_cache: dict[
            Path, tuple[FileIdentity | None, HistoryProjection | None]
        ] = {}
        self._history_tasks: dict[str, asyncio.Task[None]] = {}
        self._history_revision = -1
        # ``_history_epoch`` advances whenever ``self.history`` changes, from
        # any loader; each target re-renders only when it has not yet applied
        # the latest epoch (or, for Files, when queue membership changed).
        self._history_epoch = 0
        self._history_applied: dict[str, tuple[int, frozenset[Path] | None]] = {}
        self._canonical_memo: dict[Path, Path] = {}
        self._browser_mount_task: asyncio.Task[None] | None = None
        self._browser_rows_by_path: dict[Path, BrowserListItem] = {}
        self._browser_scroll_anchor = 0.0
        self._browser_refresh_token = 0
        self._root_generation = 0
        self.search_query = ""
        self.history_filter = "all"
        self.browser_reverse = False
        self.subtitle_discovery = SubtitleDiscovery(root=self.root)
        self.controller = PlaybackController(
            self.queue,
            watched_percent=self.watched_percent,
            subtitle_discovery=self.subtitle_discovery,
        )
        self.no_vlc = no_vlc
        self.autoplay = autoplay
        self.autoplay_target_paths: list[Path] = []
        self.resume_command = False
        self._last_pane = "browser"
        self._notice = ""
        self._notice_timer: Any | None = None
        self._source_focus: Widget | None = None
        self._restoring_queue_selection = False
        self._subtitle_loading_task: asyncio.Task[None] | None = None
        self._subtitle_snapshots: dict[Path, SubtitleSnapshot] = {}
        self._subtitle_row_choices: dict[Path, SubtitleChoice] = {}
        self._subtitle_summary_tasks: dict[Path, asyncio.Task[None]] = {}
        self._subtitle_summary_failures: set[Path] = set()

    def compose(self) -> ComposeResult:
        with Vertical(id="sections"):
            with Vertical(id="files-section", classes="section"):
                with Horizontal(id="files-header", classes="section-header"):
                    yield CompactButton("▾", id="files-toggle", tooltip="Collapse Files")
                    yield Static("Files", classes="section-name")
                    yield Static(self._library_name(), id="files-title", classes="section-title")
                    yield CompactButton("Open", id="files-open", variant="primary", tooltip="Open or change library root")
                    yield CompactButton("Search", id="files-search", variant="success", tooltip="Search and filter files")
                    yield CompactButton("Refresh", id="files-refresh", tooltip="Refresh files from disk")
                    yield CompactButton("Add", id="files-add", variant="warning", tooltip="Add highlighted or selected files")
                    yield CompactButton("Up", id="files-up", classes="responsive-action responsive-medium", tooltip="Move browsing focus to the parent folder")
                    yield CompactButton("Sort", id="files-sort", classes="responsive-action responsive-medium", tooltip="Reverse filename order")
                    yield CompactButton("Clear", id="files-clear-selection", classes="responsive-action responsive-wide", tooltip="Clear file selection")
                    yield CompactButton("Delete watched", id="files-delete-watched", variant="error", tooltip="Permanently delete watched videos in this library after confirmation")
                    yield CompactButton("…", id="files-actions", tooltip="More Files actions")
                with Vertical(id="files-body", classes="section-body"):
                    yield Static("No folders or playable videos here — use Files actions to open a root.", id="files-empty")
                    yield ListView(id="browser")
            with Vertical(id="queue-section", classes="section"):
                with Horizontal(id="queue-header", classes="section-header"):
                    yield CompactButton("▾", id="queue-toggle", tooltip="Collapse Queue")
                    yield Static("Queue", classes="section-name")
                    yield Static("0 entries", id="queue-title", classes="section-title")
                    yield CompactButton("Remove", id="queue-remove", variant="error", tooltip="Remove highlighted queue item")
                    yield CompactButton("↑", id="queue-up", variant="primary", tooltip="Move highlighted queue item up")
                    yield CompactButton("↓", id="queue-down", variant="primary", tooltip="Move highlighted queue item down")
                    yield CompactButton("Clear watched", id="queue-clear", variant="warning", tooltip=f"Clear entries with at least {self.watched_percent}% watched coverage, or completed entries; keep media files")
                    yield CompactButton("Sort", id="queue-sort", classes="responsive-action responsive-medium", tooltip="Sort queue naturally")
                    yield CompactButton("Undo", id="queue-undo", classes="responsive-action responsive-medium", tooltip="Undo latest queue removal")
                    yield CompactButton("Clear all", id="queue-clear-all", classes="responsive-action responsive-wide", variant="error", tooltip="Clear every queue entry")
                    for key, label in (("toggle-remember", "Remember subtitles"), ("toggle-prefer-english", "Prefer English"), ("reconnect", "Reconnect"), ("help", "Help"), ("quit", "Quit")):
                        yield CompactButton(label, id=f"queue-extra-{key}")
                    yield CompactButton("…", id="queue-actions", tooltip="More Queue actions")
                with Vertical(id="queue-body", classes="section-body"):
                    yield Static("Queue is empty — use Files actions to add a video.", id="queue-empty")
                    yield ListView(id="queue")
        yield Static("", id="notice", markup=False)

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        del action, parameters
        # Text input owns ordinary typing and shortcut characters, including
        # Enter submission.  Modal buttons and Input.Submitted remain active.
        return not isinstance(self.focused, Input)

    async def on_mount(self) -> None:
        self._refresh_responsive_controls()
        await self.refresh_browser()
        self.query_one("#browser", ListView).focus()
        self.refresh_queue()
        self.dismiss_notice()
        if not self.no_vlc:
            try:
                await self.controller.start()
            except (VLCError, OSError) as exc:
                message = (
                    str(exc)
                    if "another vlcq-owned" in str(exc)
                    else "VLC unavailable — press r to retry"
                )
                self.update_status(message)
        if self.autoplay or self.resume_command:
            target = self._startup_target_index()
            if target is not None:
                try:
                    if self.no_vlc or self.controller.client is not None:
                        await self._play_queue_index(target, automatic=self.autoplay and not self.resume_command)
                except (IndexError, OSError, VLCError):
                    self.update_status("Automatic resume failed")
                self.refresh_queue()
        self.call_after_refresh(self._schedule_visible_subtitle_inspections)
        self.set_interval(1, self.refresh_playback)
        if self.downloads is not None:
            self._schedule_download_poll()
            self.set_interval(2, self._schedule_download_poll)

    def _schedule_download_poll(self) -> None:
        if self.downloads is None:
            return
        if self._download_task is not None and not self._download_task.done():
            return
        self._download_task = asyncio.create_task(self._poll_downloads())

    async def _poll_downloads(self) -> None:
        source = self.downloads
        if source is None:
            return
        snapshot = await asyncio.to_thread(source.poll)
        if snapshot == self.download_status:
            return
        self.download_status = snapshot
        self._download_folder_memo.clear()
        self._apply_download_badges()

    def _download_status_for(self, path: Path, *, is_dir: bool = False) -> DownloadStatus | None:
        if not self.download_status:
            return None
        if not is_dir:
            return self.download_status.get(path)
        if path not in self._download_folder_memo:
            self._download_folder_memo[path] = aggregate(
                [status for file, status in self.download_status.items() if is_beneath(file, path)]
            )
        return self._download_folder_memo[path]

    def _apply_download_badges(self) -> None:
        """Repaint only the download badges; rows are not rebuilt."""
        try:
            browser = self.query_one("#browser", ListView)
            queue = self.query_one("#queue", ListView)
        except NoMatches:
            return
        for row in browser.children:
            if isinstance(row, BrowserListItem):
                self._update_download_badge(row, row.path, is_dir=row.is_dir)
        entries = {entry.id: entry for entry in self.queue.entries()}
        for row in queue.children:
            if isinstance(row, QueueListItem) and (entry := entries.get(row.entry_id)) is not None:
                self._update_download_badge(row, entry.path)

    def _update_download_badge(self, row: Widget, path: Path, *, is_dir: bool = False) -> None:
        try:
            row.query_one(DownloadBadge).set_status(self._download_status_for(path, is_dir=is_dir))
        except NoMatches:
            pass

    async def on_unmount(self) -> None:
        if self._download_task is not None:
            self._download_task.cancel()
        if self.downloads is not None:
            await asyncio.to_thread(self.downloads.close)
        for task in self._history_tasks.values():
            task.cancel()
        self._history_tasks.clear()
        for task in self._subtitle_summary_tasks.values():
            task.cancel()
        self._subtitle_summary_tasks.clear()
        if self._browser_mount_task is not None:
            self._browser_mount_task.cancel()
        if self._recursive_cancel is not None:
            self._recursive_cancel.set()
        if self._recursive_task is not None:
            self._recursive_task.cancel()
        for folder in list(self._tree_tasks):
            self._cancel_tree_task(folder)
        if not self.no_vlc:
            # The VLC process belongs to this app and must not outlive it.
            await self.controller.stop()

    def on_resize(self, event: events.Resize) -> None:
        del event
        # Section CSS allocates all available space on every resize.  No
        # rebuild is performed, so list identity, selection and scroll remain.
        self._refresh_responsive_controls()
        self._refresh_headers()

    def _refresh_responsive_controls(self) -> None:
        """Pack useful actions by their actual cell widths, reserving overflow."""
        from rich.cells import cell_len

        for section in ("files", "queue"):
            try:
                header = self.query_one(f"#{section}-header")
                title = self.query_one(f"#{section}-title", Static)
                available = self.size.width - 3 - 7 - min(
                    cell_len(str(title.renderable)) + 2, int(self.size.width * .3)
                ) - 3
                hidden = False
                for button in header.query(Button):
                    if button.id in {f"{section}-toggle", f"{section}-actions"}:
                        continue
                    useful = not button.disabled or button.id in {
                        "files-add", "queue-remove", "queue-up", "queue-down"
                    }
                    width = max(5, cell_len(str(button.label)) + 4)
                    visible = useful and width <= available
                    button.display = visible
                    if visible:
                        available -= width
                    elif useful:
                        hidden = True
                self.query_one(f"#{section}-actions", Button).display = hidden or section == "queue"
            except NoMatches:
                pass

    @staticmethod
    def _subtitle_ancestor(widget: Widget | None) -> SubtitleSubitem | None:
        if widget is None:
            return None
        return next(
            (
                item
                for item in widget.ancestors_with_self
                if isinstance(item, SubtitleSubitem)
            ),
            None,
        )

    def _row_ancestor(self, widget: Widget | None) -> BrowserListItem | QueueListItem | None:
        if widget is None:
            return None
        return next(
            (
                item
                for item in widget.ancestors_with_self
                if isinstance(item, (BrowserListItem, QueueListItem))
            ),
            None,
        )

    def on_click(self, event: events.Click) -> None:
        widget = event.widget
        if widget is None:
            return
        subtitle = self._subtitle_ancestor(widget)
        if subtitle is not None:
            if event.button in {1, 3}:
                event.stop()
                subtitle.focus()
                self._open_subtitle_subitem(subtitle)
            return
        row = self._row_ancestor(widget)
        if row is not None:
            if isinstance(row, BrowserListItem):
                try:
                    browser = self.query_one("#browser", ListView)
                except NoMatches:
                    return
                if row in browser.children:
                    browser.index = list(browser.children).index(row)
                if (
                    event.button == 1
                    and not row.is_dir
                    and not (isinstance(widget, Button) and widget.has_class("browser-check"))
                    and (event.shift or event.ctrl or event.meta)
                ):
                    event.stop()
                    if event.shift:
                        self._select_browser_range(row.path)
                    else:
                        self._toggle_browser_selection(row.path)
                    return
                if event.button == 1 and not row.is_dir:
                    # A plain click remains highlight-only but establishes the
                    # anchor used by a subsequent Shift-click range selection.
                    self._browser_selection_anchor = row.path
                if event.button == 3:
                    event.stop()
                    self._open_row_menu(row, event.screen_x, event.screen_y)
                elif event.button == 1 and row.is_dir:
                    self.run_worker(self._open_browser_folder(row.path), exclusive=True)
            else:
                try:
                    queue = self.query_one("#queue", ListView)
                except NoMatches:
                    return
                if row in queue.children:
                    queue.index = list(queue.children).index(row)
                    try:
                        self.database.set_selected(row.entry_id)
                        self._apply_queue_selection(row.entry_id)
                    except ValueError:
                        self.database.set_selected(None)
                        self._apply_queue_selection(None)
                if event.button == 3:
                    event.stop()
                    self._open_row_menu(row, event.screen_x, event.screen_y)
            return
        if event.button == 3:
            event.stop()
            return
        if widget.id == "notice" or any(item.id == "notice" for item in widget.ancestors):
            self.dismiss_notice()

    def on_descendant_focus(self, event: events.DescendantFocus) -> None:
        try:
            files_section = self.query_one("#files-section")
            queue_section = self.query_one("#queue-section")
        except NoMatches:
            return
        ancestors = event.widget.ancestors_with_self
        in_files = files_section in ancestors
        in_queue = queue_section in ancestors
        files_section.set_class(in_files, "focused")
        queue_section.set_class(in_queue, "focused")
        if in_files:
            self._last_pane = "browser"
        elif in_queue:
            self._last_pane = "queue"

    def on_list_view_highlighted(self, event: ListView.Highlighted) -> None:
        if event.list_view.id == "browser":
            self._last_pane = "browser"
            index = event.list_view.index
            if index is not None and 0 <= index < len(self.browser_entries):
                self._browser_highlight_path = self.browser_entries[index].path
        else:
            self._last_pane = "queue"
            if not self._restoring_queue_selection:
                index = event.list_view.index
                row = (
                    event.list_view.children[index]
                    if index is not None and 0 <= index < len(event.list_view.children)
                    else None
                )
                try:
                    if isinstance(row, QueueListItem):
                        if self.database.get_selected_id() != row.entry_id:
                            self.database.set_selected(row.entry_id)
                        self._apply_queue_selection(row.entry_id)
                    elif self.database.get_selected_id() is not None:
                        self.database.set_selected(None)
                        self._apply_queue_selection(None)
                except ValueError:
                    # A stale highlight can race a root/queue replacement; it
                    # must never retarget a newly reused list position.
                    self.database.set_selected(None)
        self._refresh_headers()

    def _render_headers(self, queue_entries: list[QueueEntry] | None = None) -> None:
        if queue_entries is None:
            queue_entries = self.queue.entries()
        visible_selected = sum(1 for entry in self.browser_entries if entry.path in self.selected_paths)
        hidden_selected = len(self.selected_paths) - visible_selected
        selection = ""
        if self.selected_paths:
            selection = f" · {len(self.selected_paths)} selected"
            if hidden_selected:
                selection += f" ({hidden_selected} hidden)"
        discovery = []
        if self.search_query:
            discovery.append(f"search:{self.search_query}")
        if self.history_filter != "all":
            discovery.append(self.history_filter.replace("not-completed", "not watched"))
        if discovery:
            selection += " · " + ", ".join(discovery)
        # Keep the browsing focus in the tree rather than spending scarce
        # header width repeating it. The root and selection/filter metadata
        # follow the Files controls, where they can yield space first.
        title = f"{self._library_name()}{selection}"
        queue_count = len(queue_entries)
        queue_title = f"{queue_count} entr{'y' if queue_count == 1 else 'ies'}"
        try:
            _update_if_changed(self.query_one("#files-title", Static), title)
            _update_if_changed(self.query_one("#queue-title", Static), queue_title)
            self._refresh_action_buttons(queue_entries)
        except NoMatches:
            pass

    def _refresh_action_buttons(self, queue_entries: list[QueueEntry] | None = None) -> None:
        """Keep direct controls aligned with the same targeting predicates."""
        try:
            files_add = self.query_one("#files-add", Button)
            files_up = self.query_one("#files-up", Button)
            files_clear_selection = self.query_one("#files-clear-selection", Button)
            queue_remove = self.query_one("#queue-remove", Button)
            queue_up = self.query_one("#queue-up", Button)
            queue_down = self.query_one("#queue-down", Button)
            queue_clear = self.query_one("#queue-clear", Button)
            queue_sort = self.query_one("#queue-sort", Button)
            queue_undo = self.query_one("#queue-undo", Button)
            queue_clear_all = self.query_one("#queue-clear-all", Button)
        except NoMatches:
            return
        entries = self.queue.entries() if queue_entries is None else queue_entries
        clearable = any(
            entry.state == "completed"
            or (
                (history := self.history.get(entry.path)) is not None
                and history.coverage_watched(self.watched_percent)
            )
            for entry in entries
        )
        files_add.disabled = not bool(self._paths_for_add())
        files_up.disabled = self.browser_path in self.roots
        files_clear_selection.disabled = not self.selected_paths
        selected_index = self._queue_index(entries)
        queue_remove.disabled = selected_index is None
        queue_up.disabled = selected_index is None or selected_index == 0
        queue_down.disabled = selected_index is None or selected_index >= len(entries) - 1
        queue_clear.disabled = not clearable
        queue_sort.disabled = len(entries) < 2
        queue_undo.disabled = not self.queue.undo_available
        queue_clear_all.disabled = not entries
        self.query_one("#queue-extra-reconnect", Button).disabled = self.no_vlc
        self.query_one("#queue-extra-toggle-remember", Button).label = (
            "☑ " if self.database.remember_subtitles_by_show() else "☐ "
        ) + "Remember subtitles"
        self.query_one("#queue-extra-toggle-prefer-english", Button).label = (
            "☑ " if self.database.prefer_english_subtitles() else "☐ "
        ) + "Prefer English"
        self._refresh_responsive_controls()

    def _refresh_headers(self) -> None:
        self._render_headers()

    def dismiss_notice(self) -> None:
        try:
            notice = self.query_one("#notice", Static)
            notice.display = False
            notice.update("")
        except NoMatches:
            pass

    def update_status(self, message: str) -> None:
        if self.queue.undo_expired:
            self.queue.consume_undo_expired()
            message = f"Undo expired after queue mutation · {message}"
        self._notice = message
        try:
            notice = self.query_one("#notice", Static)
            text = Text(no_wrap=True, overflow="ellipsis")
            text.append("NOTICE  ", style="bold magenta")
            text.append(message, style="white")
            text.append("  ×", style="bold cyan")
            notice.update(text)
            notice.display = True
            if self._notice_timer is not None:
                self._notice_timer.stop()
            self._notice_timer = self.set_timer(5, self.dismiss_notice)
        except NoMatches:
            pass

    @staticmethod
    def _format_time(value_ms: int | None) -> str:
        if value_ms is None or value_ms < 0:
            return "?"
        total = value_ms // 1000
        seconds = total % 60
        minutes = (total // 60) % 60
        hours = total // 3600
        return f"{hours}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes}:{seconds:02d}"

    async def _run_database_operation[Result](
        self, operation: Callable[[], Result]
    ) -> Result:
        """Run one compound queue/database operation without blocking Textual input."""
        return await asyncio.to_thread(self.database.run_serialized, operation)

    def _history_for(self, paths: list[Path]) -> dict[Path, HistoryProjection]:
        return {
            path.expanduser().resolve(strict=False): projection
            for path in paths
            if (projection := self.history.get(path.expanduser().resolve(strict=False))) is not None
        }

    async def _load_history(
        self, paths: list[Path], *, force: bool = False
    ) -> dict[Path, HistoryProjection]:
        result, _changed = await self._load_history_changes(paths, force=force)
        return result

    async def _load_history_changes(
        self, paths: list[Path], *, force: bool = False
    ) -> tuple[dict[Path, HistoryProjection], bool]:
        """Load history for ``paths``; also report whether visible history changed."""
        unique = list(dict.fromkeys(paths))
        if not unique:
            return {}, False
        root = self.root
        roots = self.roots
        self._sync_history_changes()
        # Canonicalization and stat both touch the filesystem, so they run off
        # the event loop in batches rather than one thread hop per file.
        identities: list[tuple[Path, FileIdentity | None]] = []
        for start in range(0, len(unique), 200):
            identities.extend(
                await asyncio.to_thread(_file_identities, unique[start : start + 200], roots)
            )
        normalized = list(dict.fromkeys(path for path, _identity in identities))
        previous = {path: self.history.get(path) for path in normalized}
        uncached: list[tuple[Path, FileIdentity]] = []
        result: dict[Path, HistoryProjection] = {}
        for canonical, fingerprint in identities:
            if fingerprint is None:
                self._history_cache[canonical] = (None, None)
                self.history.pop(canonical, None)
                continue
            cached = self._history_cache.get(canonical)
            if not force and cached is not None and cached[0] == fingerprint:
                if cached[1] is not None:
                    result[canonical] = cached[1]
            else:
                uncached.append((canonical, fingerprint))
        for start in range(0, len(uncached), 100):
            batch = uncached[start : start + 100]
            try:
                loaded = self.database.history_for_identities(batch)
            except (OSError, PathError, RuntimeError):
                loaded = {}
            for path, fingerprint in batch:
                projection = loaded.get(path)
                self._history_cache[path] = (fingerprint, projection)
                if projection is not None:
                    result[path] = projection
            await asyncio.sleep(0)
        if root != self.root or roots != self.roots:
            return result, False
        for path in normalized:
            self.history.pop(path, None)
        self.history.update(result)
        changed = any(previous[path] != result.get(path) for path in normalized)
        if changed:
            self._history_epoch += 1
        return result, changed

    def _sync_history_changes(self) -> None:
        """Drop cached history for paths whose database rows changed.

        File fingerprints are still revalidated on every load, so the cache can
        never conceal a replaced file; this only avoids re-reading unchanged
        SQLite rows once per second.
        """
        try:
            revision, changed = self.database.history_changes_since(self._history_revision)
        except (OSError, RuntimeError, sqlite3.Error):
            revision, changed = -1, None
        if changed is None:
            self._history_cache.clear()
        else:
            for path in changed:
                self._history_cache.pop(path, None)
        self._history_revision = revision

    def _cancel_history_task(self, target: str) -> None:
        task = self._history_tasks.pop(target, None)
        if task is not None and not task.done():
            task.cancel()

    def _schedule_history_refresh(
        self,
        paths: list[Path],
        *,
        target: str,
        expected_browser_path: Path | None = None,
        expected_queue_ids: tuple[int, ...] | None = None,
        force: bool = False,
    ) -> None:
        if not paths:
            return
        pending = self._history_tasks.get(target)
        if pending is not None and not pending.done():
            return
        generation = self._root_generation

        async def refresh() -> None:
            try:
                await self._load_history(paths, force=force)
                if generation != self._root_generation:
                    return
                if target == "browser":
                    if expected_browser_path != self.browser_path:
                        return
                    applied = (
                        self._history_epoch,
                        frozenset(entry.path for entry in self.queue.entries()),
                    )
                    if self._history_applied.get(target) == applied:
                        # Nothing visible changed: selection, folder and
                        # subtitle changes re-render rows on their own paths.
                        return
                    self._history_applied[target] = applied
                    if self.search_query or self.history_filter != "all":
                        self._render_browser_rows()
                    else:
                        self._apply_browser_history_rows()
                elif target == "queue":
                    # refresh_queue() already re-renders every queue row each
                    # tick; only a history change needs an extra pass.
                    if self._history_applied.get(target) == (self._history_epoch, None):
                        return
                    current_ids = tuple(entry.id for entry in self.queue.entries())
                    if expected_queue_ids != current_ids:
                        return
                    self._history_applied[target] = (self._history_epoch, None)
                    self._apply_queue_history_rows()
            except asyncio.CancelledError:
                raise
            except (OSError, PathError, RuntimeError):
                return
            finally:
                task = self._history_tasks.get(target)
                if task is asyncio.current_task():
                    self._history_tasks.pop(target, None)

        self._history_tasks[target] = asyncio.create_task(refresh())

    def _history_get(self, path: Path) -> HistoryProjection | None:
        """Look up history by canonical path, resolving at most once per tick."""
        history = self.history.get(path)
        if history is not None:
            return history
        canonical = self._canonical_memo.get(path)
        if canonical is None:
            canonical = path.expanduser().resolve(strict=False)
            self._canonical_memo[path] = canonical
        return self.history.get(canonical)

    def _history_watched(self, path: Path) -> bool:
        history = self._history_get(path)
        return history is not None and history.coverage_watched(self.watched_percent)

    def _history_percentage(self, path: Path) -> int | None:
        history = self._history_get(path)
        return history.coverage_percentage() if history is not None else None

    def _history_visible(self, path: Path) -> bool:
        return True

    def _queue_current_position(
        self, entry: QueueEntry, current_id: int | None
    ) -> tuple[int | None, int | None]:
        status = self.controller.status
        if (
            current_id == entry.id
            and status.state != "unavailable"
            and status.path is not None
            and self.controller._same_path(status.path, entry.path)
        ):
            return status.position_ms, status.duration_ms if status.duration_ms > 0 else None
        history = self.history.get(entry.path)
        if history is None:
            return 0, None
        if history.resume_position_ms is not None:
            return history.resume_position_ms, history.duration_ms if history.duration_ms > 0 else None
        if history.position_ms > 0 or history.completion_observed:
            return None, history.duration_ms if history.duration_ms > 0 else None
        return 0, history.duration_ms if history.duration_ms > 0 else None

    def _browser_renderable(self, entry: BrowserEntry, selected: bool, queued: bool) -> Text:
        text = render_filename(
            entry.name,
            folder=entry.is_dir,
            depth=self._entry_depth(entry.path),
            expanded=entry.path in self.expanded_paths,
        )
        if entry.is_dir:
            return text
        if queued:
            text.append("  +", style="magenta")
        return text

    def _queue_renderable(
        self, entry: QueueEntry, current_id: int | None, selected_id: int | None
    ) -> Text:
        text = Text(no_wrap=True, overflow="ellipsis")
        text.append("›" if selected_id == entry.id else " ", style="bold cyan")
        if current_id == entry.id:
            text.append("◆ ", style="bold yellow")
        else:
            text.append("  ")
        text.append(render_filename(entry.path.name))
        if entry.state == "missing":
            text.append("  !", style="bold red")
        elif entry.state == "failed":
            text.append("  ×", style="bold red")
        return text

    @staticmethod
    def _subtitle_choice_name(choice: SubtitleChoice) -> str:
        if choice.mode == "off":
            return "Off"
        if choice.candidate is not None:
            candidate = choice.candidate
            if candidate.title is not None:
                return candidate.title
            if candidate.path is not None:
                return candidate.path.name
            if candidate.language is not None:
                return "English" if candidate.language == "en" else candidate.language
            return "Unnamed subtitle"
        assert choice.track is not None
        if choice.track.title is not None:
            return choice.track.title
        if choice.track.language is not None:
            return "English" if choice.track.language == "en" else choice.track.language
        return f"Track {choice.track.track_id}"

    def _subtitle_renderable(self, path: Path, *, depth: int = 0) -> Text:
        del depth
        canonical = path.expanduser().resolve(strict=False)
        text = Text(style="white", no_wrap=True, overflow="ellipsis")
        snapshot = self._subtitle_snapshots.get(canonical)
        current = self.controller.status.path is not None and self.controller._same_path(
            self.controller.status.path, canonical
        )
        choice = self.controller.current_subtitle_choice if current else None
        if choice is None and current:
            choice = self._subtitle_row_choices.get(canonical)
        if choice is not None and current:
            text.append(self._subtitle_choice_name(choice))
            return text
        if current and snapshot is not None:
            active_track = next((track for track in snapshot.tracks if track.active is True), None)
            if active_track is not None:
                text.append(self._subtitle_choice_name(SubtitleChoice.track_choice(active_track)))
                return text
            if snapshot.tracks and any(track.active is not None for track in snapshot.tracks):
                text.append("Off")
                return text
        if current:
            text.append("Current/default")
            return text
        planned = self._subtitle_row_choices.get(canonical)
        if planned is None and snapshot is not None:
            planned = snapshot.planned_choice
        if planned is not None:
            text.append(self._subtitle_choice_name(planned))
            return text
        if self.database.remember_subtitles_by_show():
            descriptor = self.database.show_subtitle_preference(canonical, root=self.roots)
            if descriptor is not None:
                text.append("Off" if descriptor.mode == "off" else "Resolving…")
                return text
        if snapshot is not None:
            text.append("None selected" if snapshot.candidates else "No subtitles")
        elif canonical in self._subtitle_summary_failures:
            text.append("Unavailable")
        else:
            text.append("Inspecting…")
        return text

    def _update_subtitle_row(self, row: BrowserListItem | QueueListItem, path: Path) -> None:
        try:
            depth = row.depth if isinstance(row, BrowserListItem) else 0
            _update_if_changed(row.query_one(SubtitleSubitem), self._subtitle_renderable(path, depth=depth))
        except NoMatches:
            pass

    def _refresh_subtitle_rows(self, path: Path | None = None) -> None:
        canonical = path.expanduser().resolve(strict=False) if path is not None else None
        entries_by_id = {entry.id: entry for entry in self.queue.entries()}
        for selector in ("#browser", "#queue"):
            try:
                view = self.query_one(selector, ListView)
            except NoMatches:
                continue
            for row in view.children:
                row_path: Path | None
                if isinstance(row, BrowserListItem):
                    if row.is_dir:
                        continue
                    row_path = row.path
                elif isinstance(row, QueueListItem):
                    entry = entries_by_id.get(row.entry_id)
                    row_path = entry.path if entry is not None else None
                else:
                    continue
                if row_path is not None and (canonical is None or row_path == canonical):
                    self._update_subtitle_row(row, row_path)

    async def _inspect_subtitle_summary(self, path: Path, root_generation: int) -> None:
        canonical = path.expanduser().resolve(strict=False)
        before = await asyncio.to_thread(_file_identity, canonical, self.roots)
        subtitle_root = root_for(canonical, self.roots)
        if before is None or subtitle_root is None:
            self._subtitle_summary_failures.add(canonical)
            self._refresh_subtitle_rows(canonical)
            return
        try:
            candidates = await self.subtitle_discovery.discover(canonical, subtitle_root)
        except (OSError, RuntimeError, ValueError):
            if root_generation == self._root_generation:
                self._subtitle_summary_failures.add(canonical)
                self._refresh_subtitle_rows(canonical)
            return
        after = await asyncio.to_thread(_file_identity, canonical, self.roots)
        if (
            root_generation != self._root_generation
            or after is None
            or after != before
        ):
            return
        planned_choice: SubtitleChoice | None = None
        planned_candidate = None
        remembered_applies = False
        if self.database.remember_subtitles_by_show():
            remembered = self.database.show_subtitle_preference(canonical, root=self.roots)
            if remembered is not None:
                remembered_applies = True
                if remembered.mode == "off":
                    planned_choice = SubtitleChoice.off()
                else:
                    planned_candidate = match_remembered_candidate(remembered, candidates)
                    if planned_candidate is not None:
                        planned_choice = SubtitleChoice.candidate_choice(planned_candidate)
        if (
            not remembered_applies
            and planned_choice is None
            and self.database.prefer_english_subtitles()
        ):
            planned_candidate = choose_english_candidate(candidates)
            if planned_candidate is not None:
                planned_choice = SubtitleChoice.candidate_choice(planned_candidate)
        queue_entry_id = next(
            (entry.id for entry in self.queue.entries() if entry.path == canonical),
            0,
        )
        target = SubtitleTarget(
            self.controller.playback_generation,
            queue_entry_id,
            canonical,
            None,
            root_generation,
            before[1][:4],
        )
        self._subtitle_snapshots[canonical] = SubtitleSnapshot(
            target,
            (),
            candidates,
            planned_candidate,
            None,
            planned_choice,
        )
        self._subtitle_summary_failures.discard(canonical)
        self._refresh_subtitle_rows(canonical)

    def _schedule_visible_subtitle_inspections(self) -> None:
        paths: set[Path] = set()
        entries_by_id = {entry.id: entry for entry in self.queue.entries()}
        for selector in ("#browser", "#queue"):
            try:
                view = self.query_one(selector, ListView)
            except NoMatches:
                continue
            for row in view.displayed_children:
                if isinstance(row, BrowserListItem) and not row.is_dir:
                    paths.add(row.path)
                elif isinstance(row, QueueListItem):
                    entry = entries_by_id.get(row.entry_id)
                    if entry is not None:
                        paths.add(entry.path)
        for path in paths:
            canonical = path.expanduser().resolve(strict=False)
            if (
                canonical in self._subtitle_snapshots
                or canonical in self._subtitle_summary_failures
                or canonical in self._subtitle_summary_tasks
            ):
                continue
            task = asyncio.create_task(
                self._inspect_subtitle_summary(canonical, self._root_generation)
            )
            self._subtitle_summary_tasks[canonical] = task

            def finished(done: asyncio.Task[None], *, key: Path = canonical) -> None:
                if self._subtitle_summary_tasks.get(key) is done:
                    self._subtitle_summary_tasks.pop(key, None)
                if not done.cancelled():
                    done.exception()

            task.add_done_callback(finished)

    def _apply_browser_history_rows(self) -> None:
        try:
            view = self.query_one("#browser", ListView)
        except NoMatches:
            return
        if not view.is_attached:
            return
        queue_entries = self.queue.entries()
        queued_paths = {entry.path for entry in queue_entries}
        visible = {entry.path: entry for entry in self.browser_entries}
        for row in view.children:
            if not isinstance(row, BrowserListItem) or row.is_dir:
                continue
            entry = visible.get(row.path)
            if entry is None:
                continue
            try:
                _update_if_changed(
                    row.query_one(".row-label", Label),
                    self._browser_renderable(entry, entry.path in self.selected_paths, entry.path in queued_paths),
                )
                row.query_one(HistoricalCoverage).set_percentage(
                    self._history_percentage(entry.path),
                    watched=self._history_watched(entry.path),
                )
                self._update_subtitle_row(row, entry.path)
            except NoMatches:
                continue
        self._render_headers(queue_entries)

    def _apply_queue_history_rows(self) -> None:
        try:
            view = self.query_one("#queue", ListView)
        except NoMatches:
            return
        if not view.is_attached:
            return
        entries_list = self.queue.entries()
        entries = {entry.id: entry for entry in entries_list}
        current_id = self.database.get_current_id()
        if current_id not in entries:
            current_id = None
        selected_id = self.database.get_selected_id()
        for row in view.children:
            if not isinstance(row, QueueListItem):
                continue
            entry = entries.get(row.entry_id)
            if entry is None:
                continue
            try:
                _update_if_changed(
                    row.query_one(".row-label", Label),
                    self._queue_renderable(entry, current_id, selected_id),
                )
                position, duration = self._queue_current_position(entry, current_id)
                row.query_one(ItemProgress).set_position(position, duration)
                row.query_one(HistoricalCoverage).set_percentage(
                    self._history_percentage(entry.path),
                    watched=self._history_watched(entry.path),
                )
                self._update_subtitle_row(row, entry.path)
            except NoMatches:
                continue
        self._render_headers(entries_list)

    def _refresh_browser_history(self) -> None:
        paths = [entry.path for entry in self.browser_entries if entry.supported]
        self._schedule_history_refresh(
            paths,
            target="browser",
            expected_browser_path=self.browser_path,
            force=False,
        )

    def _library_name(self) -> str:
        return " + ".join(root.name for root in self.roots) or self.root.name

    @property
    def _multi_root(self) -> bool:
        return len(self.roots) > 1

    def _root_entries(self) -> list[BrowserEntry]:
        """Top-level folder rows standing for each root of a multi-root library."""
        return [
            BrowserEntry(
                root,
                root.name,
                True,
                False,
                depth=0,
                parent=None,
                expanded=root in self.expanded_paths,
                loading=root in self._tree_tasks,
            )
            for root in self.roots
        ]

    def _entry_depth(self, path: Path) -> int:
        root = root_for(path, self.roots)
        if root is None:
            return 0
        # In a multi-root library the roots themselves are depth-0 rows.
        return len(path.relative_to(root).parts) - (0 if self._multi_root else 1)

    def _ordered_children(self, folder: Path) -> list[BrowserEntry]:
        entries = list(self._tree_children.get(folder, ()))
        if not self.browser_reverse:
            return entries
        folders = sorted(
            (entry for entry in entries if entry.is_dir),
            key=lambda entry: natural_key(entry.name),
            reverse=True,
        )
        files = sorted(
            (entry for entry in entries if not entry.is_dir),
            key=lambda entry: natural_key(entry.name),
            reverse=True,
        )
        return [*folders, *files]

    def _visible_tree_entries(self) -> list[BrowserEntry]:
        result: list[BrowserEntry] = []

        def flatten(folder: Path) -> None:
            for entry in self._ordered_children(folder):
                result.append(entry)
                if entry.is_dir and entry.path in self.expanded_paths and entry.path in self._tree_loaded:
                    flatten(entry.path)

        if not self._multi_root:
            flatten(self.root)
            return result
        for entry in self._root_entries():
            result.append(entry)
            if entry.path in self.expanded_paths and entry.path in self._tree_loaded:
                flatten(entry.path)
        return result

    def _filtered_browser_entries(self) -> list[BrowserEntry]:
        """Return visible rows, retaining ancestors for active filters."""
        if not self.search_query and self.history_filter == "all":
            return self._visible_tree_entries()
        source = self._recursive_entries
        if not source:
            return []
        matching_files: set[Path] = set()
        for entry in source:
            if entry.is_dir:
                continue
            if self.search_query and self.search_query not in entry.name.casefold():
                continue
            history = self.history.get(entry.path)
            watched = history is not None and history.coverage_watched(self.watched_percent)
            if self.history_filter == "progress" and not (
                history is not None
                and history.coverage_ms is not None
                and history.coverage_ms > 0
                and not watched
            ):
                continue
            if self.history_filter == "not-completed" and watched:
                continue
            matching_files.add(entry.path)
        included = set(matching_files)
        by_path = {entry.path: entry for entry in source}
        for path in tuple(matching_files):
            parent = by_path.get(path)
            while parent is not None and parent.parent is not None:
                included.add(parent.parent)
                parent = by_path.get(parent.parent)
        return [entry for entry in source if entry.path in included]

    def _update_browser_row(
        self, row: BrowserListItem, entry: BrowserEntry, queued_paths: set[Path]
    ) -> None:
        try:
            row.query_one(".row-label", Label).update(
                self._browser_renderable(entry, entry.path in self.selected_paths, entry.path in queued_paths)
            )
            self._update_download_badge(row, entry.path, is_dir=entry.is_dir)
            if not entry.is_dir:
                row.query_one(HistoricalCoverage).set_percentage(
                    self._history_percentage(entry.path),
                    watched=self._history_watched(entry.path),
                )
                self._update_subtitle_row(row, entry.path)
        except NoMatches:
            pass

    async def _mount_browser_rows(
        self,
        browser: ListView,
        rows: list[BrowserListItem],
        highlighted_path: Path | None,
        old_scroll_y: float,
    ) -> None:
        """Reconcile DOM order while preserving still-visible row widgets."""
        desired = set(rows)
        obsolete = [row for row in browser.children if row not in desired]
        if obsolete:
            await browser.remove_children(obsolete)
        attached = set(browser.children)
        new_rows = [row for row in rows if row not in attached]
        if new_rows:
            await browser.mount(*new_rows)
        order: dict[Widget, int] = {row: index for index, row in enumerate(rows)}
        browser.sort_children(key=lambda row: order[row])
        if highlighted_path is not None:
            restored = next(
                (index for index, entry in enumerate(self.browser_entries) if entry.path == highlighted_path),
                None,
            )
            browser.index = restored
        elif self.browser_entries and self._browser_highlight_path is None:
            browser.index = 0
        if self.browser_entries:
            browser.scroll_y = old_scroll_y

    def _schedule_browser_mount(
        self,
        browser: ListView,
        rows: list[BrowserListItem],
        highlighted_path: Path | None,
        old_scroll_y: float,
    ) -> None:
        if self._browser_mount_task is not None and not self._browser_mount_task.done():
            self._browser_mount_task.cancel()
        task = asyncio.create_task(
            self._mount_browser_rows(browser, rows, highlighted_path, old_scroll_y)
        )
        self._browser_mount_task = task

        def finished(done: asyncio.Task[None]) -> None:
            if self._browser_mount_task is done:
                self._browser_mount_task = None

        task.add_done_callback(finished)

    def _render_browser_rows(self) -> None:
        try:
            browser = self.query_one("#browser", ListView)
        except NoMatches:
            return
        highlighted_path: Path | None = self._browser_highlight_path
        old_scroll_y = browser.scroll_y
        if old_scroll_y > 0:
            self._browser_scroll_anchor = old_scroll_y
        if browser.index is not None and 0 <= browser.index < len(self.browser_entries):
            highlighted_path = self.browser_entries[browser.index].path
        if highlighted_path is not None:
            self._browser_highlight_path = highlighted_path
        self.browser_entries = self._filtered_browser_entries()
        self._browser_source_entries = list(self.browser_entries)
        empty = self.query_one("#files-empty", Static)
        empty.display = not bool(self.browser_entries)
        if not self.browser_entries:
            empty.update(
                "No folders or playable videos match the current view — use Files actions to adjust it."
                if self.search_query or self.history_filter != "all"
                else "No folders or playable videos here — use Open or Add to choose a library."
            )
        queued_paths = {entry.path for entry in self.queue.entries()}
        old_rows = list(browser.children)
        for old_row in old_rows:
            if isinstance(old_row, BrowserListItem):
                self._browser_rows_by_path[old_row.path] = old_row
        same_shape = len(old_rows) == len(self.browser_entries) and all(
            isinstance(row, BrowserListItem)
            and row.path == entry.path
            and row.is_dir == entry.is_dir
            for row, entry in zip(old_rows, self.browser_entries)
        )
        mounted_now = same_shape
        if same_shape:
            for row, entry in zip(old_rows, self.browser_entries, strict=True):
                assert isinstance(row, BrowserListItem)
                self._update_browser_row(row, entry, queued_paths)
                row.set_class(entry.path in self.selected_paths, "selected-video")
        else:
            old_by_path: dict[Path, BrowserListItem] = {}
            for old_row in old_rows:
                if isinstance(old_row, BrowserListItem):
                    old_by_path[old_row.path] = old_row
            new_rows: list[BrowserListItem] = []
            for entry in self.browser_entries:
                # Textual dismantles descendants when a row is removed. Reuse
                # only rows still in the current list; cached detached rows no
                # longer contain their label/progress children.
                reusable_row = old_by_path.get(entry.path)
                if reusable_row is not None and reusable_row.is_dir == entry.is_dir:
                    self._update_browser_row(reusable_row, entry, queued_paths)
                    reusable_row.set_class(entry.path in self.selected_paths, "selected-video")
                    new_rows.append(reusable_row)
                else:
                    new_rows.append(
                        BrowserListItem(
                            entry,
                            self._browser_renderable(
                                entry,
                                entry.path in self.selected_paths,
                                entry.path in queued_paths,
                            ),
                            selected=entry.path in self.selected_paths,
                            depth=self._entry_depth(entry.path),
                            history_percentage=self._history_percentage(entry.path),
                            history_watched=self._history_watched(entry.path),
                            history_visible=self._history_visible(entry.path),
                            subtitle_renderable=(
                                self._subtitle_renderable(
                                    entry.path, depth=self._entry_depth(entry.path)
                                )
                                if not entry.is_dir
                                else None
                            ),
                            download_status=self._download_status_for(
                                entry.path, is_dir=entry.is_dir
                            ),
                        )
                    )
                    self._browser_rows_by_path[entry.path] = new_rows[-1]
            mounted_now = False
            self._schedule_browser_mount(
                browser,
                new_rows,
                highlighted_path,
                max(old_scroll_y, self._browser_scroll_anchor),
            )
        if mounted_now and highlighted_path is not None:
            restored = next(
                (index for index, entry in enumerate(self.browser_entries) if entry.path == highlighted_path),
                None,
            )
            browser.index = restored if restored is not None else None
        elif mounted_now and self.browser_entries and browser.index is None and self._browser_highlight_path is None:
            browser.index = 0
        if mounted_now and self.browser_entries:
            browser.scroll_y = old_scroll_y
        self._render_headers()

    async def _load_tree_branch(self, folder: Path, generation: int) -> None:
        try:
            folder_root = root_for(folder, self.roots)
            if folder_root is None:
                raise PathError("folder is outside the library root")
            entries = await asyncio.to_thread(list_folder, folder, folder_root)
        except (OSError, PathError) as exc:
            if generation == self._tree_generation and folder in self.roots:
                self.update_status(f"Browse failed: {exc}")
            return
        if generation != self._tree_generation:
            return
        if folder not in self.roots and folder not in self.expanded_paths:
            return
        entries = [
            BrowserEntry(
                entry.path,
                entry.name,
                entry.is_dir,
                entry.supported,
                depth=self._entry_depth(entry.path),
                parent=folder,
                expanded=entry.path in self.expanded_paths,
                loading=entry.path in self._tree_tasks,
            )
            for entry in entries
        ]
        self._tree_children[folder] = entries
        self._tree_loaded.add(folder)
        self._render_browser_rows()
        self._schedule_history_refresh(
            [entry.path for entry in self.browser_entries if entry.supported],
            target="browser",
            expected_browser_path=self.browser_path,
            force=False,
        )

    def _start_tree_branch_load(self, folder: Path) -> None:
        self._cancel_tree_task(folder)
        generation = self._tree_generation
        task = asyncio.create_task(self._load_tree_branch(folder, generation))
        self._tree_tasks[folder] = task

        def finished(done: asyncio.Task[None]) -> None:
            if self._tree_tasks.get(folder) is done:
                self._tree_tasks.pop(folder, None)

        task.add_done_callback(finished)

    def _cancel_tree_task(self, folder: Path) -> None:
        task = self._tree_tasks.pop(folder, None)
        if task is not None and not task.done():
            task.cancel()

    async def _refresh_recursive_discovery(self, generation: int | None = None) -> None:
        """Discover the whole root only for search/history filters."""
        current_task = asyncio.current_task()
        previous_task = self._recursive_task
        if previous_task is not None and previous_task is not current_task and not previous_task.done():
            if self._recursive_cancel is not None:
                self._recursive_cancel.set()
            previous_task.cancel()
        self._recursive_task = current_task
        cancel_event = threading.Event()
        self._recursive_cancel = cancel_event
        self._search_generation += 1
        search_generation = self._search_generation
        self._search_loading = True
        from .paths import discover_tree

        try:
            discovered: list[TreeEntry] = []
            for library_root in self.roots:
                found = await asyncio.to_thread(
                    discover_tree,
                    library_root,
                    cancel=cancel_event.is_set,
                )
                if self._multi_root:
                    # Nest each root's results under its own top-level row.
                    discovered.append(
                        TreeEntry(library_root, library_root.name, True, False, depth=0, parent=None)
                    )
                    found = [replace(item, depth=item.depth + 1) for item in found]
                discovered.extend(found)
            if generation is not None and generation != self._tree_generation:
                return
            if search_generation != self._search_generation:
                return
            self._recursive_entries = [
                BrowserEntry(
                    item.path,
                    item.name,
                    item.is_dir,
                    item.supported,
                    depth=item.depth,
                    parent=item.parent,
                    expanded=item.path in self.expanded_paths,
                    loading=item.path in self._tree_tasks,
                )
                for item in discovered
            ]
            await self._load_history(
                [entry.path for entry in self._recursive_entries if entry.supported], force=False
            )
            if generation is None or generation == self._tree_generation:
                self._render_browser_rows()
        except (OSError, PathError):
            if generation is None or generation == self._tree_generation:
                self._recursive_entries = []
        finally:
            if self._recursive_task is current_task:
                self._recursive_task = None
                self._recursive_cancel = None
                self._search_loading = False

    async def action_refresh_files(self) -> None:
        """Reload the file tree and transient subtitle metadata from disk."""
        self.subtitle_discovery.invalidate()
        for task in self._subtitle_summary_tasks.values():
            task.cancel()
        self._subtitle_summary_tasks.clear()
        self._subtitle_snapshots.clear()
        self._subtitle_summary_failures.clear()
        self._refresh_subtitle_rows()

        self._tree_children.clear()
        self._tree_loaded.clear()
        self._recursive_entries.clear()
        await self.refresh_browser()

        # Refresh branches that the user left expanded, in ancestor order, so
        # newly added or removed descendants appear without collapsing the tree.
        generation = self._tree_generation
        for folder in sorted(self.expanded_paths, key=lambda path: len(path.parts)):
            if generation != self._tree_generation:
                return
            if folder in self.roots:
                continue  # refresh_browser has just reloaded every root
            await self._load_tree_branch(folder, generation)
        self.call_after_refresh(self._schedule_visible_subtitle_inspections)
        self.update_status("Files refreshed")

    async def refresh_browser(self) -> None:
        self._browser_refresh_token += 1
        self._tree_generation += 1
        generation = self._tree_generation
        self._cancel_history_task("browser")
        for folder in list(self._tree_tasks):
            self._cancel_tree_task(folder)
        try:
            self.search_query = self.search_query.casefold()
        except AttributeError:
            self.search_query = ""
        pending_roots = [root for root in self.roots if root not in self._tree_loaded]
        if pending_roots:
            for root in pending_roots:
                self._start_tree_branch_load(root)
            for root in pending_roots:
                task = self._tree_tasks.get(root)
                if task is not None:
                    await task
        else:
            self._render_browser_rows()
        if self.search_query or self.history_filter != "all":
            await self._refresh_recursive_discovery(generation)
        else:
            self._refresh_browser_history()

    def _update_queue_row(
        self,
        row: QueueListItem,
        entry: QueueEntry,
        current_id: int | None,
        selected_id: int | None,
    ) -> None:
        # ``set_class`` is a no-op when nothing changed, and unlike
        # ``set_classes`` it preserves ListView's own ``-highlight`` class.
        row.set_class(selected_id == entry.id, "queue-selected")
        try:
            _update_if_changed(
                row.query_one(".row-label", Label),
                self._queue_renderable(entry, current_id, selected_id),
            )
            position, duration = self._queue_current_position(entry, current_id)
            row.query_one(ItemProgress).set_position(position, duration)
            self._update_download_badge(row, entry.path)
            row.query_one(HistoricalCoverage).set_percentage(
                self._history_percentage(entry.path),
                watched=self._history_watched(entry.path),
            )
            self._update_subtitle_row(row, entry.path)
        except NoMatches:
            pass

    def _apply_queue_selection(
        self,
        selected_id: int | None,
        entries_list: list[QueueEntry] | None = None,
        current_id: int | None = None,
    ) -> None:
        """Keep the durable queue highlight visible even while Files has focus."""
        try:
            view = self.query_one("#queue", ListView)
        except NoMatches:
            return
        if entries_list is None:
            entries_list = self.queue.entries()
            current_id = self.database.get_current_id()
        entries = {entry.id: entry for entry in entries_list}
        for row in view.children:
            if isinstance(row, QueueListItem) and (entry := entries.get(row.entry_id)) is not None:
                self._update_queue_row(row, entry, current_id, selected_id)

    def refresh_queue(
        self,
        selected_path: Path | None = None,
        *,
        selection_captured: bool = False,
        selected_entry_id: int | None = None,
    ) -> None:
        try:
            view = self.query_one("#queue", ListView)
        except NoMatches:
            return

        old_rows = list(view.children)
        old_view_id: int | None = None
        if view.index is not None and 0 <= view.index < len(old_rows):
            old_row = old_rows[view.index]
            if isinstance(old_row, QueueListItem):
                old_view_id = old_row.entry_id
        old_persisted_id = self.database.get_selected_id()
        selection_invalidated = (
            self._queue_selection_invalidated
            or self.database.consume_selected_identity_invalidated()
        )
        entries = self.queue.entries()
        if selected_entry_id is None and selected_path is not None:
            selected_entry_id = next(
                (entry.id for entry in entries if entry.path == selected_path), None
            )
        target_id = selected_entry_id if selected_entry_id is not None else old_persisted_id
        if target_id is None and old_view_id is not None:
            # This preserves an in-memory highlight for callers/tests that set
            # ListView.index directly, but only by entry identity.
            target_id = old_view_id
        entry_ids = {entry.id for entry in entries}
        target_present = target_id in entry_ids if target_id is not None else False
        had_identity = (
            old_view_id is not None
            or old_persisted_id is not None
            or selection_captured
            or selection_invalidated
        )

        queue_paths = [entry.path for entry in entries]
        self._schedule_history_refresh(
            queue_paths,
            target="queue",
            expected_queue_ids=tuple(entry.id for entry in entries),
            force=False,
        )
        current_id = self.database.get_current_id()
        if current_id not in entry_ids:
            current_id = None
        empty = self.query_one("#queue-empty", Static)
        empty.display = not bool(entries)
        if not entries:
            _update_if_changed(empty, "Queue is empty — use Files actions to add a video.")

        rows = list(view.children)
        reuse_rows = len(rows) == len(entries) and all(
            isinstance(row, QueueListItem) and row.entry_id == entry.id
            for row, entry in zip(rows, entries)
        )
        self._restoring_queue_selection = True
        try:
            # Reused rows are refreshed once below, after the final selection
            # identity is known.
            if not reuse_rows:
                view.clear()
                for entry in entries:
                    position_ms, duration_ms = self._queue_current_position(entry, current_id)
                    view.append(
                        QueueListItem(
                            entry,
                            current_id,
                            target_id if target_present else None,
                            self._queue_renderable(
                                entry, current_id, target_id if target_present else None
                            ),
                            history_percentage=self._history_percentage(entry.path),
                            history_watched=self._history_watched(entry.path),
                            history_visible=self._history_visible(entry.path),
                            current_position_ms=position_ms,
                            current_duration_ms=duration_ms,
                            subtitle_renderable=self._subtitle_renderable(entry.path),
                            download_status=self._download_status_for(entry.path),
                        )
                    )
            if target_present:
                restored = next(index for index, entry in enumerate(entries) if entry.id == target_id)
                view.index = restored
                if self.database.get_selected_id() != target_id:
                    self.database.set_selected(target_id)
            elif entries and not had_identity:
                view.index = 0
                self.database.set_selected(entries[0].id)
            else:
                # Do not let a removed identity silently select a new row at
                # the same position.
                view.index = None
                if self.database.get_selected_id() is not None:
                    self.database.set_selected(None)
        finally:
            self._restoring_queue_selection = False
            self._queue_selection_invalidated = False
        self._apply_queue_selection(self.database.get_selected_id(), entries, current_id)
        self._render_headers(entries)

    def refresh_playback(self) -> None:
        # Symlinks can change between ticks; never reuse a resolution longer.
        self._canonical_memo.clear()
        self._schedule_visible_subtitle_inspections()
        notice = (
            self.controller.last_error
            or self.controller.foreign_notice
            or self.controller.observation_error
            or self.controller.subtitle_error
        )
        if notice is not None and self._notice != notice:
            self.update_status(notice)
        self._refresh_browser_history()
        self.refresh_queue()

    def _browser_entry(self) -> BrowserEntry | None:
        try:
            view = self.query_one("#browser", ListView)
        except NoMatches:
            return None
        if view.index is None or not 0 <= view.index < len(self.browser_entries):
            return None
        return self.browser_entries[view.index]

    def _queue_index(self, entries: list[QueueEntry] | None = None) -> int | None:
        try:
            view = self.query_one("#queue", ListView)
        except NoMatches:
            return None
        if entries is None:
            entries = self.queue.entries()
        if view.index is None or not 0 <= view.index < len(entries):
            return None
        return view.index

    def _queue_selected_id(self) -> int | None:
        index = self._queue_index()
        if index is None:
            return None
        return self.queue.entries()[index].id

    def _queue_selected_path(self) -> Path | None:
        index = self._queue_index()
        if index is None:
            return None
        return self.queue.entries()[index].path

    def _browser_has_focus(self) -> bool:
        try:
            section = self.query_one("#files-section")
        except NoMatches:
            return False
        return self.focused is not None and section in self.focused.ancestors_with_self

    def _queue_has_focus(self) -> bool:
        try:
            section = self.query_one("#queue-section")
        except NoMatches:
            return False
        return self.focused is not None and section in self.focused.ancestors_with_self

    def _section_collapsed(self, section: str) -> bool:
        return self.query_one(f"#{section}-section").has_class("collapsed")

    def _toggle_section(self, section: Literal["files", "queue"]) -> None:
        container = self.query_one(f"#{section}-section")
        collapsed = not container.has_class("collapsed")
        container.set_class(collapsed, "collapsed")
        if collapsed:
            self.query_one(f"#{section}-toggle", Button).label = "▸"
            self.query_one(f"#{section}-toggle", Button).tooltip = f"Expand {section.title()}"
            focused = self.focused
            body = self.query_one(f"#{section}-body")
            if focused is not None and body in focused.ancestors_with_self:
                self.query_one(f"#{section}-toggle", Button).focus()
        else:
            self.query_one(f"#{section}-toggle", Button).label = "▾"
            self.query_one(f"#{section}-toggle", Button).tooltip = f"Collapse {section.title()}"
        self._refresh_headers()

    def _paths_for_add(self) -> list[Path]:
        if self.selected_paths:
            return sorted(self.selected_paths, key=lambda path: natural_key(str(path)))
        entry = self._browser_entry()
        if entry is not None and entry.supported:
            return [entry.path]
        return []

    def _queue_path_index(self, path: Path) -> int | None:
        return next((index for index, entry in enumerate(self.queue.entries()) if entry.path == path), None)

    def _startup_target_index(self) -> int | None:
        entries = self.queue.entries()
        if not entries:
            return None
        if self.resume_command:
            return self.queue.resume_target_index()
        for path in self.autoplay_target_paths:
            canonical = path.expanduser().resolve(strict=False)
            for index, entry in enumerate(entries):
                if entry.path == canonical:
                    return index
        return 0

    async def _notify_queue_mutation(self) -> bool:
        """Repair the owned VLC successor after a queue identity mutation."""
        if self.no_vlc or self.controller.client is None:
            return True
        try:
            await self.controller.synchronize_playlist()
        except (OSError, RuntimeError, VLCError):
            self.update_status("VLC playlist synchronization paused — press r to retry")
            return False
        return True

    def _resume_offer_for_path(self, path: Path) -> ResumeOffer:
        return ResumeOffer(self.database.history_for(path, root=self.roots), self.watched_percent)

    @staticmethod
    def _offer_requires_choice(offer: ResumeOffer) -> bool:
        return not offer.completed and (offer.usable_resume or offer.legacy_fallback)

    async def _play_queue_offline(
        self, index: int, *, choice: str | None = None, automatic: bool = False
    ) -> bool:
        entries = self.queue.entries()
        if not 0 <= index < len(entries):
            raise IndexError("queue index out of range")
        entry = entries[index]
        current = self.queue.current()
        if current is not None and current.id == entry.id and current.state in {"playing", "paused"}:
            if choice == "start_over":
                history = self.queue.database.history_for(entry.path, root=self.roots)
                await self._run_database_operation(
                    lambda: self.queue.update_progress(
                        entry.path,
                        0,
                        history.duration_ms if history is not None else 0,
                        trustworthy=True,
                        resume_position_ms=0,
                        allow_resume_reset=True,
                    )
                )
            if current.state == "paused":
                await self._run_database_operation(
                    lambda: self.queue.set_current_state(current.id, "playing")
                )
            return True
        offer = ResumeOffer(
            self.queue.database.history_for(entry.path, root=self.roots), self.watched_percent
        )
        if offer.completed:
            await self._run_database_operation(lambda: self.queue.play_now(index))
            await self._run_database_operation(
                lambda: self.queue.update_progress(
                    entry.path,
                    0,
                    offer.duration_ms,
                    trustworthy=True,
                    resume_position_ms=0,
                    allow_resume_reset=True,
                )
            )
            return True
        if self._offer_requires_choice(offer):
            if choice is None and not automatic:
                raise ResumeChoiceRequired(offer)
            if choice == "cancel":
                return False
            if choice not in {None, "resume", "start_over"}:
                raise ValueError("unknown resume choice")
        await self._run_database_operation(lambda: self.queue.play_now(index))
        if choice == "start_over":
            await self._run_database_operation(
                lambda: self.queue.update_progress(
                    entry.path,
                    0,
                    offer.duration_ms,
                    trustworthy=True,
                    resume_position_ms=0,
                    allow_resume_reset=True,
                )
            )
        return True

    async def _play_queue_index(
        self, index: int, choice: str | None = None, *, automatic: bool = False
    ) -> bool:
        entries = self.queue.entries()
        if not 0 <= index < len(entries):
            raise IndexError("queue index out of range")
        entry_id = entries[index].id
        try:
            if self.no_vlc:
                return await self._play_queue_offline(index, choice=choice, automatic=automatic)
            return await self.controller.play_with_policy(index, choice=choice, automatic=automatic)
        except ResumeChoiceRequired as exc:
            def chosen(value: str | None) -> None:
                if value is None:
                    return
                current_index = next(
                    (position for position, entry in enumerate(self.queue.entries()) if entry.id == entry_id),
                    None,
                )
                if current_index is not None:
                    self.run_worker(self._play_queue_index(current_index, choice=value), exclusive=True)

            self.push_screen(ResumePrompt(exc.offer), chosen)
            return False

    async def _activate_browser_video(self, entry: BrowserEntry, choice: str | None = None) -> None:
        offer = self._resume_offer_for_path(entry.path)
        if choice is None and self._offer_requires_choice(offer):
            def chosen(value: str | None) -> None:
                if value is not None:
                    self.run_worker(self._activate_browser_video(entry, choice=value), exclusive=True)

            self.push_screen(ResumePrompt(offer), chosen)
            return
        try:
            await self._run_database_operation(lambda: self.queue.add([entry.path]))
            index = self._queue_path_index(entry.path)
            if index is None:
                raise RuntimeError("video was not added to the queue")
            played = await self._play_queue_index(index, choice=choice)
        except (IndexError, OSError, PathError, RuntimeError, VLCError) as exc:
            self.update_status(f"Play failed: {exc}")
            self.refresh_queue()
            return
        if not played:
            self.refresh_queue()
            return
        self.selected_paths.discard(entry.path)
        await self.refresh_browser()
        self.update_status(f"Playing {entry.path.name}")
        self.refresh_queue()

    async def _play_details_target(self, choice: str) -> None:
        entry = self._details_target()
        if entry is None or entry.is_dir:
            self.update_status("Nothing playable is highlighted")
            return
        offer = ResumeOffer(self.history.get(entry.path), self.watched_percent)
        if choice == "resume" and not self._offer_requires_choice(offer):
            self.update_status("No trustworthy resume point is recorded for this video")
            return
        try:
            if self._last_pane == "queue":
                index = self._queue_path_index(entry.path)
                if index is None:
                    self.update_status("Queue item is no longer available")
                    return
                played = await self._play_queue_index(index, choice=choice)
            else:
                await self._activate_browser_video(entry, choice=choice)
                return
        except (IndexError, OSError, PathError, RuntimeError, VLCError) as exc:
            self.update_status(f"Play failed: {exc}")
            return
        if played:
            self.update_status(f"{'Resuming' if choice == 'resume' else 'Starting over'} {entry.path.name}")
            self.refresh_queue()

    async def action_resume_highlighted(self) -> None:
        await self._play_details_target("resume")

    async def action_start_over_highlighted(self) -> None:
        await self._play_details_target("start_over")

    async def _open_browser_folder(self, path: Path) -> None:
        try:
            canonical = path.expanduser().resolve(strict=True)
        except (OSError, RuntimeError):
            self.update_status("Folder is no longer available inside the library root")
            return
        if not is_beneath(canonical, self.roots) or not canonical.is_dir():
            self.update_status("Folder is no longer available inside the library root")
            return
        self.browser_path = canonical
        if canonical in self.expanded_paths:
            self.expanded_paths.remove(canonical)
            self._cancel_tree_task(canonical)
            self._render_browser_rows()
            self.update_status("Folder collapsed")
            return
        self.expanded_paths.add(canonical)
        self._render_browser_rows()
        if canonical not in self._tree_loaded:
            self._start_tree_branch_load(canonical)
            self.update_status("Loading folder…")
        else:
            self.update_status("Folder expanded")

    async def action_activate(self) -> None:
        if isinstance(self.screen, QuitPrompt):
            focused = self.focused
            if not isinstance(focused, Button):
                focused = self.screen.focus_next(Button)
            if isinstance(focused, Button):
                focused.press()
            return
        entry = self._browser_entry()
        if self._queue_has_focus():
            index = self._queue_index()
            if index is None:
                self.update_status("Nothing is highlighted in the queue")
                return
            try:
                played = await self._play_queue_index(index)
            except (IndexError, VLCError, OSError) as exc:
                self.update_status(f"Play failed: {exc}")
            else:
                if played:
                    self.update_status("Playing highlighted queue item")
            self.refresh_queue()
            return
        if entry is None:
            self.update_status("Nothing is highlighted — open a folder or highlight a video")
        elif entry.is_dir:
            await self._open_browser_folder(entry.path)
        else:
            await self._activate_browser_video(entry)

    async def action_parent(self) -> None:
        if not self._browser_has_focus():
            self.update_status("Parent navigation is available in the Files section")
            return
        if self.browser_path not in self.roots:
            current = self.browser_path
            self.expanded_paths.discard(current)
            self._cancel_tree_task(current)
            self.browser_path = current.parent
            self._render_browser_rows()
        else:
            self.update_status("At root")
            return
        self.update_status("At root" if self.browser_path in self.roots else "Browsing")

    def _toggle_browser_selection(self, path: Path) -> None:
        """Toggle one visible video and make it the next mouse-range anchor."""
        self._browser_selection_anchor = path
        if path in self.selected_paths:
            self.selected_paths.remove(path)
            self.update_status(f"Deselected {path.name}")
        else:
            self.selected_paths.add(path)
            self.update_status(f"Selected {path.name} ({len(self.selected_paths)} total)")
        self._render_browser_rows()

    def _select_browser_range(self, path: Path) -> None:
        """Add the visible video rows between the selection anchor and target."""
        visible_paths = [
            entry.path
            for entry in self.browser_entries
            if entry.supported and not entry.is_dir
        ]
        anchor = self._browser_selection_anchor
        if anchor not in visible_paths or path not in visible_paths:
            self._browser_selection_anchor = path
            self.selected_paths.add(path)
            self._render_browser_rows()
            self.update_status(f"Selected {path.name} ({len(self.selected_paths)} total)")
            return
        first, last = sorted((visible_paths.index(anchor), visible_paths.index(path)))
        self.selected_paths.update(visible_paths[first : last + 1])
        self._render_browser_rows()
        self.update_status(f"Selected range ({len(self.selected_paths)} total)")

    async def action_select(self) -> None:
        if not self._browser_has_focus():
            self.update_status("Select is available in the Files section")
            return
        entry = self._browser_entry()
        if entry is None:
            self.update_status("Nothing is highlighted to select")
        elif entry.supported:
            self._browser_selection_anchor = entry.path
            if entry.path in self.selected_paths:
                self.selected_paths.remove(entry.path)
                self.update_status(f"Deselected {entry.path.name}")
            else:
                self.selected_paths.add(entry.path)
                self.update_status(f"Selected {entry.path.name} ({len(self.selected_paths)} total)")
            self._render_browser_rows()
        elif entry.is_dir:
            # In a flattened tree, retain folder navigation semantics while
            # keeping the legacy v-then-a workflow useful: toggle the first
            # visible playable child, never the directory itself.
            child = next(
                (
                    candidate
                    for candidate in self.browser_entries
                    if candidate.supported and candidate.parent == entry.path
                ),
                None,
            )
            if child is not None:
                self._browser_selection_anchor = child.path
                if child.path in self.selected_paths:
                    self.selected_paths.remove(child.path)
                    self.update_status(f"Deselected {child.name}")
                else:
                    self.selected_paths.add(child.path)
                    self.update_status(f"Selected {child.name} ({len(self.selected_paths)} total)")
                self._render_browser_rows()
            else:
                self.update_status("Folders cannot be selected; highlight a playable video")
        else:
            self.update_status("Folders cannot be selected; highlight a playable video")

    async def action_add_selected(self) -> None:
        paths = self._paths_for_add()
        if not paths:
            self.update_status("Nothing to add — highlight a playable video or select one")
            return
        try:
            await self._run_database_operation(lambda: self.queue.add(paths))
        except (OSError, PathError, RuntimeError, ValueError) as exc:
            self.update_status(f"Add failed: {exc}")
            return
        await self._notify_queue_mutation()
        self.selected_paths.clear()
        self._browser_selection_anchor = None
        await self.refresh_browser()
        self.refresh_queue()
        self.update_status(f"Added {len(paths)} video{'s' if len(paths) != 1 else ''} to queue")

    async def action_play_next_selected(self) -> None:
        paths = self._paths_for_add()
        if not paths:
            self.update_status("Nothing to place next — select or highlight a video")
            return
        try:
            await self._run_database_operation(lambda: self.queue.play_next(paths))
        except (OSError, PathError, RuntimeError, ValueError) as exc:
            self.update_status(f"Play next failed: {exc}")
            return
        await self._notify_queue_mutation()
        self.selected_paths.clear()
        self._browser_selection_anchor = None
        await self.refresh_browser()
        self.refresh_queue()
        self.update_status(f"Placed {len(paths)} video{'s' if len(paths) != 1 else ''} next")

    async def action_clear_selection(self) -> None:
        self.selected_paths.clear()
        self._browser_selection_anchor = None
        self._render_browser_rows()
        self.update_status("Selection cleared")

    async def action_escape(self) -> None:
        """Esc clears a file selection first, then dismisses any notice."""
        if self.selected_paths:
            await self.action_clear_selection()
        else:
            self.dismiss_notice()

    async def action_undo(self) -> None:
        try:
            restored = await self._run_database_operation(self.queue.undo)
        except (OSError, RuntimeError, ValueError) as exc:
            self.update_status(f"Undo refused: {exc}")
        else:
            if restored:
                await self._notify_queue_mutation()
            self.update_status("Removal undone" if restored else "Undo expired")
        self.refresh_queue()

    async def _finish_add_and_play(self, paths: list[Path], choice: str | None = None) -> None:
        target = paths[0]
        try:
            await self._run_database_operation(lambda: self.queue.add(paths))
            index = self._queue_path_index(target)
            if index is None:
                raise RuntimeError("video was not added to the queue")
            played = await self._play_queue_index(index, choice=choice)
        except (IndexError, OSError, PathError, RuntimeError, VLCError) as exc:
            self.update_status(f"Add and play failed: {exc}")
            self.refresh_queue()
            return
        if not played:
            self.refresh_queue()
            return
        self.selected_paths.clear()
        self._browser_selection_anchor = None
        await self.refresh_browser()
        self.refresh_queue()
        self.update_status(f"Playing {target.name}")

    async def action_add_and_play(self) -> None:
        paths = self._paths_for_add()
        if not paths:
            self.update_status("Nothing to play — highlight a playable video or select one")
            return
        offer = self._resume_offer_for_path(paths[0])
        if self._offer_requires_choice(offer):
            def chosen(value: str | None) -> None:
                if value is not None:
                    self.run_worker(self._finish_add_and_play(paths, choice=value), exclusive=True)

            self.push_screen(ResumePrompt(offer), chosen)
            return
        await self._finish_add_and_play(paths)

    async def _change_root(self, value: str) -> None:
        try:
            self.root = await self._run_database_operation(lambda: self.queue.open(value, ()))
        except (OSError, PathError) as exc:
            self.update_status(str(exc))
            return
        self.roots = self.queue.roots
        await self._notify_queue_mutation()
        self._cancel_subtitle_loading()
        self.browser_path = self.root
        self._root_generation += 1
        self.subtitle_discovery.set_root(self.root)
        self._subtitle_snapshots.clear()
        self._subtitle_row_choices.clear()
        self._subtitle_summary_failures.clear()
        for task in self._subtitle_summary_tasks.values():
            task.cancel()
        self._subtitle_summary_tasks.clear()
        self._tree_generation += 1
        self.expanded_paths.clear()
        if self._multi_root:
            self.expanded_paths.update(self.roots)
        self._tree_children.clear()
        self._tree_loaded.clear()
        self._browser_rows_by_path.clear()
        self._browser_scroll_anchor = 0.0
        self._recursive_entries.clear()
        self._search_generation += 1
        if self._recursive_task is not None and not self._recursive_task.done():
            if self._recursive_cancel is not None:
                self._recursive_cancel.set()
            self._recursive_task.cancel()
        self.selected_paths.clear()
        self._browser_selection_anchor = None
        self._browser_highlight_path = None
        try:
            self.query_one("#browser", ListView).index = None
        except NoMatches:
            pass
        self._history_cache.clear()
        self.history.clear()
        self._history_epoch += 1
        await self.refresh_browser()
        self.refresh_queue()

    def action_open_root(self) -> None:
        def opened(value: str | None) -> None:
            if value:
                self.run_worker(self._change_root(value), exclusive=True)

        self.push_screen(RootPrompt(), opened)

    async def action_pause(self) -> None:
        current = self.queue.current()
        if current is None:
            self.update_status("Nothing is playing")
            return
        try:
            if self.no_vlc:
                state = "paused" if current.state == "playing" else "playing"
                await self._run_database_operation(
                    lambda: self.queue.set_current_state(current.id, state)
                )
            else:
                await self.controller.toggle_pause()
                state = self.controller.status.state
        except _TRANSPORT_ERRORS as exc:
            self.update_status(f"Pause/resume failed: {exc}")
        else:
            self.update_status("Paused" if state == "paused" else "Playing")
        self.refresh_queue()

    async def action_next(self) -> None:
        try:
            if self.no_vlc:
                entry = await self._run_database_operation(self.queue.next)
            else:
                await self.controller.next()
                entry = self.queue.current()
        except _TRANSPORT_ERRORS as exc:
            self.update_status(f"Next failed: {exc}")
        else:
            self.update_status(f"Playing {entry.path.name}" if entry else "No next queue item")
        self.refresh_queue()

    async def action_previous(self) -> None:
        try:
            if self.no_vlc:
                entry = await self._run_database_operation(self.queue.previous)
            else:
                await self.controller.previous()
                entry = self.queue.current()
        except _TRANSPORT_ERRORS as exc:
            self.update_status(f"Previous failed: {exc}")
        else:
            self.update_status(f"Playing {entry.path.name}" if entry else "Queue is empty")
        self.refresh_queue()

    async def action_left(self) -> None:
        if isinstance(self.screen, QuitPrompt):
            self.screen.focus_previous(Button)
            return
        if self._browser_has_focus():
            await self.action_parent()
        else:
            await self.action_seek(-10)

    async def action_right(self) -> None:
        if isinstance(self.screen, QuitPrompt):
            self.screen.focus_next(Button)
            return
        entry = self._browser_entry()
        if self._browser_has_focus() and entry is not None and entry.is_dir:
            await self.action_activate()
        else:
            await self.action_seek(10)

    async def action_seek(self, seconds: int) -> None:
        if self.no_vlc:
            self.update_status("Seek unavailable in offline mode")
            return
        if self.controller.client is None:
            self.update_status("VLC unavailable — press r to retry")
            return
        try:
            await self.controller.seek(seconds)
        except _TRANSPORT_ERRORS as exc:
            self.update_status(f"Seek failed: {exc}")

    async def action_remove(self) -> None:
        if not self._queue_has_focus():
            self.update_status("Remove is available in the Queue section")
            return
        index = self._queue_index()
        if index is None:
            self.update_status("Nothing is highlighted in the queue")
            return
        try:
            entry = self.queue.entries()[index]
            if (
                not self.no_vlc
                and entry.state in {"playing", "paused"}
                and not await self.controller.stop_playback()
            ):
                self.update_status("Remove blocked: VLC stop could not be confirmed")
                return
            await self._run_database_operation(
                lambda: self.queue.remove(
                    index,
                    stop_confirmed=self.no_vlc or entry.state in {"playing", "paused"},
                )
            )
            await self._notify_queue_mutation()
        except (IndexError, OSError, RuntimeError, ValueError) as exc:
            self.update_status(f"Remove failed: {exc}")
        else:
            self.update_status(f"Removed {entry.path.name}; media was not changed · Undo available")
        self.refresh_queue()

    async def action_move_down(self) -> None:
        if not self._queue_has_focus():
            self.update_status("Move is available in the Queue section")
            return
        index = self._queue_index()
        if index is None:
            self.update_status("Nothing is highlighted in the queue")
            return
        selected_entry_id = self._queue_selected_id()
        try:
            await self._run_database_operation(lambda: self.queue.move(index, 1))
            await self._notify_queue_mutation()
        except (IndexError, OSError, RuntimeError) as exc:
            self.update_status(f"Move failed: {exc}")
        else:
            self.update_status("Moved queue item down")
        self.refresh_queue(selected_entry_id=selected_entry_id, selection_captured=True)

    async def action_move_up(self) -> None:
        if not self._queue_has_focus():
            self.update_status("Move is available in the Queue section")
            return
        index = self._queue_index()
        if index is None:
            self.update_status("Nothing is highlighted in the queue")
            return
        selected_entry_id = self._queue_selected_id()
        try:
            await self._run_database_operation(lambda: self.queue.move(index, -1))
            await self._notify_queue_mutation()
        except (IndexError, OSError, RuntimeError) as exc:
            self.update_status(f"Move failed: {exc}")
        else:
            self.update_status("Moved queue item up")
        self.refresh_queue(selected_entry_id=selected_entry_id, selection_captured=True)

    async def action_retry(self) -> None:
        if not self._queue_has_focus():
            self.update_status("Retry is available in the Queue section")
            return
        index = self._queue_index()
        if index is None:
            self.update_status("Nothing is highlighted in the queue")
            return
        try:
            if not self.no_vlc and self.controller.client is None:
                await self.controller.start()
            entry = await self._run_database_operation(lambda: self.queue.retry(index))
            if not self.no_vlc:
                await self.controller.play_index(index)
        except FileNotFoundError:
            self.update_status("Video is missing — restore the file, then press r")
        except (IndexError, OSError, RuntimeError, VLCError) as exc:
            self.update_status(f"Retry failed: {exc}")
        else:
            self.update_status(f"Retrying {entry.path.name}")
        self.refresh_queue()

    async def _perform_clear_all(self) -> None:
        try:
            current = self.queue.current()
            if (
                current is not None
                and current.state in {"playing", "paused"}
                and not self.no_vlc
                and not await self.controller.stop_playback()
            ):
                self.update_status("Clear blocked: VLC stop could not be confirmed")
                return
            await self._run_database_operation(lambda: self.queue.clear_all(stop_confirmed=True))
            synchronized = await self._notify_queue_mutation()
        except (OSError, RuntimeError, ValueError) as exc:
            self.update_status(f"Clear failed: {exc}")
            return
        self.refresh_queue()
        if synchronized:
            self.update_status("Queue cleared; media files were not changed · Undo available")
        else:
            self.update_status(
                "Queue cleared, but VLC could not clear its playlist — press r to retry"
            )

    def action_clear_all(self) -> None:
        if not self.queue.entries():
            self.update_status("Queue is already empty")
            return

        def confirmed(value: bool | None) -> None:
            if not value:
                self.update_status("Clear cancelled")
                return
            self.run_worker(self._perform_clear_all(), exclusive=True)

        self.push_screen(ConfirmClearAll(), confirmed)

    def _details_target(self) -> BrowserEntry | None:
        if self._last_pane == "queue":
            index = self._queue_index()
            if index is None:
                return None
            entry = self.queue.entries()[index]
            return BrowserEntry(entry.path, entry.path.name, False, True)
        return self._browser_entry()

    def _details_text(self, entry: BrowserEntry, history: HistoryProjection | None) -> str:
        queued = any(item.path == entry.path for item in self.queue.entries())
        queue_label = "queued" if queued else "not queued"
        if history is None:
            return (
                f"{entry.name}\nFull path: {entry.path}\n{queue_label}\n"
                "History: absent\nCurrent/resume position: unknown\nHistorical coverage: —\n"
                f"Duration: unknown\nCoverage threshold: {self.watched_percent}%\n"
                "Coverage classification: Not watched\nLast trustworthy playback: unknown\n"
                "Legacy maximum: absent\nLegacy completion: absent"
            )
        if history.resume_position_ms is not None:
            resume = self._format_time(history.resume_position_ms)
        elif history.fallback_resume_position_ms is not None:
            resume = f"unknown (legacy maximum {self._format_time(history.fallback_resume_position_ms)} is a fallback only)"
        else:
            resume = "unknown"
        if history.coverage_ms is None:
            coverage = "— (tracking not initialized; legacy history was not converted)"
        else:
            covered = self._format_time(history.coverage_ms)
            percentage = history.coverage_percentage()
            coverage = f"{covered} ({percentage}%)" if percentage is not None else f"{covered} (percent unknown)"
        classification = (
            "Watched" if history.coverage_watched(self.watched_percent) else "Not watched"
        )
        return (
            f"{entry.name}\nFull path: {entry.path}\n{queue_label}\n"
            f"Current/resume position: {resume}\nHistorical coverage: {coverage}\n"
            f"Duration: {self._format_time(history.duration_ms) if history.duration_ms else 'unknown'}\n"
            f"Coverage threshold: {self.watched_percent}%\n"
            f"Coverage classification: {classification}\n"
            f"Last trustworthy playback: {history.last_played_at or 'unknown'}\n"
            f"Legacy maximum: {self._format_time(history.position_ms)}\n"
            f"Legacy completion: {'yes' if history.completion_observed else 'no'}"
        )

    async def _open_details(
        self, entry: BrowserEntry | None = None, *, pane: Literal["browser", "queue"] | None = None
    ) -> None:
        target = entry or self._details_target()
        if pane is not None:
            details_pane: Literal["browser", "queue"] = pane
        elif self._last_pane == "queue":
            details_pane = "queue"
        else:
            details_pane = "browser"
        if target is None or target.is_dir:
            self.update_status("Nothing playable is highlighted")
            return
        await self._load_history([target.path], force=True)
        history = self.history.get(target.path.resolve(strict=False))
        offer = ResumeOffer(history, self.watched_percent)

        def chosen(value: str | None) -> None:
            if value is not None:
                self.run_worker(self._dispatch_details_choice(target, value, details_pane), exclusive=True)

        self.push_screen(
            DetailsPrompt(
                self._details_text(target, history),
                can_resume=self._offer_requires_choice(offer),
                can_start_over=True,
            ),
            chosen,
        )

    async def _dispatch_details_choice(
        self, entry: BrowserEntry, choice: str, pane: Literal["browser", "queue"]
    ) -> None:
        if pane == "queue":
            index = self._queue_path_index(entry.path)
            if index is None:
                self.update_status("Queue item is no longer available")
                return
            await self._play_queue_index(index, choice=choice)
            self.refresh_queue()
        else:
            self._last_pane = "browser"
            await self._activate_browser_video(entry, choice=choice)

    def _context_library_target(self, entry: BrowserEntry | None = None) -> FileTarget | None:
        highlighted = entry or self._browser_entry()
        if highlighted is None:
            return None
        selected = tuple(sorted(self.selected_paths, key=lambda path: natural_key(str(path))))
        return FileTarget(highlighted.path, self._root_generation, selected)

    def _subtitle_action_enabled(self, path: Path) -> bool:
        try:
            canonical = path.expanduser().resolve(strict=False)
        except (OSError, RuntimeError):
            return False
        return (
            canonical.is_file()
            and is_beneath(canonical, self.roots)
            and canonical.suffix.casefold() in VIDEO_EXTENSIONS
        )

    def _target_batch_label(self, target: FileTarget, verb: str) -> str:
        paths = target.selected_paths or (target.path,)
        if len(paths) == 1 and not target.selected_paths:
            return verb
        hidden = len(paths) - sum(path in {entry.path for entry in self.browser_entries} for path in paths)
        suffix = f" ({len(paths)} selected"
        if hidden:
            suffix += f", {hidden} hidden"
        return verb + suffix + ")"

    def _context_actions_for_file(self, target: FileTarget) -> list[ContextAction]:
        entry = next((item for item in self._browser_source_entries if item.path == target.path), None)
        if entry is None:
            entry = BrowserEntry(target.path, target.path.name, target.path.is_dir(), target.path.is_file())
        actions: list[ContextAction] = []
        if entry.is_dir:
            actions.append(ContextAction("open-folder", "Open folder", target))
        else:
            offer = self._resume_offer_for_path(entry.path)
            actions.extend(
                [
                    ContextAction("play-now-file", f"Play now · {entry.name}", target),
                    ContextAction("resume-file", "Resume", target, self._offer_requires_choice(offer)),
                    ContextAction("start-over-file", "Start over", target),
                    ContextAction("select-file", "Deselect" if entry.path in self.selected_paths else "Select", target),
                    ContextAction("add-end-file", self._target_batch_label(target, "Add to end"), target),
                    ContextAction("play-next-file", self._target_batch_label(target, "Play next"), target),
                    ContextAction("add-play-file", self._target_batch_label(target, "Add & play"), target),
                    ContextAction("details-file", "Details", target),
                ]
            )
        return actions

    def _context_actions_for_files_section(self, target: SectionTarget) -> list[ContextAction]:
        """Return only useful Files actions that are not already visible."""
        actions: list[ContextAction] = []
        for button_id, key, label in (
            ("files-open", "open-root", "Open"),
            ("files-search", "search-filter", "Search"),
            ("files-refresh", "refresh-files", "Refresh"),
            ("files-add", "add", "Add"),
            ("files-up", "parent", "Up"),
            ("files-sort", "sort-files", "Reverse filename order"),
            ("files-clear-selection", "clear-selection", "Clear selection"),
            ("files-delete-watched", "delete-watched", "Delete watched"),
        ):
            button = self.query_one(f"#{button_id}", Button)
            if not button.display and not button.disabled:
                actions.append(ContextAction(key, label, target))
        return actions

    def _batch_label(self, verb: str) -> str:
        paths = self._paths_for_add()
        if not paths:
            return verb
        hidden = len(self.selected_paths) - sum(path in {entry.path for entry in self.browser_entries} for path in self.selected_paths)
        suffix = f" ({len(paths)} selected"
        if hidden:
            suffix += f", {hidden} hidden"
        return verb + suffix + ")"

    def _queue_has_clearable(self) -> bool:
        return bool(self.queue.clearable_entries())

    def _context_actions_for_queue_section(self, target: SectionTarget) -> list[ContextAction]:
        """Return queue overflow plus selection-independent application actions."""
        actions: list[ContextAction] = []
        selected = self._context_queue_target()
        if selected is not None:
            actions.append(ContextAction("details-queue", "Details", selected))
        if not self.query_one("#queue-clear", Button).display and self._queue_has_clearable():
            actions.append(ContextAction("clear-completed", "Clear watched", target))
        if not self.query_one("#queue-sort", Button).display and len(self.queue.entries()) > 1:
            actions.append(ContextAction("sort-queue", "Sort naturally", target))
        if not self.query_one("#queue-undo", Button).display and self.queue.undo_available:
            actions.append(ContextAction("undo", "Undo latest removal", target))
        if not self.query_one("#queue-clear-all", Button).display and self.queue.entries():
            actions.append(ContextAction("clear-all", "Clear queue", target))
        remember = self.database.remember_subtitles_by_show()
        english = self.database.prefer_english_subtitles()
        actions.extend(
            [
                ContextAction(
                    "toggle-remember",
                    ("☑ " if remember else "☐ ") + "Remember subtitles by show",
                    target,
                ),
                ContextAction(
                    "toggle-prefer-english",
                    ("☑ " if english else "☐ ") + "Prefer English subtitles",
                    target,
                ),
                ContextAction("reconnect", "Reconnect", target, not self.no_vlc),
                ContextAction("help", "Help", target),
                ContextAction("quit", "Quit", target),
            ]
        )
        if self._notice:
            actions.append(ContextAction("notice-details", "Last notice details", target))
        return [action for action in actions if not (
            (buttons := list(self.query(f"#queue-extra-{action.key}"))) and buttons[0].display
        )]

    def _context_queue_target(self) -> QueueTarget | None:
        index = self._queue_index()
        if index is None:
            return None
        return QueueTarget(self.queue.entries()[index].id, self._root_generation)

    def _context_actions_for_queue(self, target: QueueTarget) -> list[ContextAction]:
        entry = next((item for item in self.queue.entries() if item.id == target.entry_id), None)
        if entry is None:
            return []
        offer = ResumeOffer(
            self.database.history_for(entry.path, root=self.roots), self.watched_percent
        )
        return [
            ContextAction("play-now-queue", f"Play now · {entry.path.name}", target),
            ContextAction("resume-queue", "Resume", target, self._offer_requires_choice(offer)),
            ContextAction("start-over-queue", "Start over", target),
            ContextAction("play-next-queue", "Play next", target),
            ContextAction("move-up", "Move up", target),
            ContextAction("move-down", "Move down", target),
            ContextAction("remove-queue", "Remove from queue", target),
            ContextAction("details-queue", "Details", target),
        ]

    def _open_context_menu(
        self, actions: list[ContextAction], source: Widget | None, x: int | None, y: int | None
    ) -> None:
        if not actions:
            self.update_status("No actions are available here")
            return
        self._source_focus = source
        self.push_screen(
            ActionMenu(actions, source, x or 1, y or 1),
            self._context_menu_result,
        )

    def _open_subtitle_subitem(self, subtitle: SubtitleSubitem) -> None:
        self._subtitle_summary_failures.discard(
            subtitle.path.expanduser().resolve(strict=False)
        )
        if not self._subtitle_action_enabled(subtitle.path):
            self.update_status("Subtitle inspection is unavailable for this video")
            return
        row = self._row_ancestor(subtitle)
        if isinstance(row, BrowserListItem):
            try:
                browser = self.query_one("#browser", ListView)
                browser.index = list(browser.children).index(row)
            except (NoMatches, ValueError):
                return
        elif isinstance(row, QueueListItem):
            try:
                queue = self.query_one("#queue", ListView)
                queue.index = list(queue.children).index(row)
                self.database.set_selected(row.entry_id)
                self._apply_queue_selection(row.entry_id)
            except (NoMatches, ValueError):
                return
        self.run_worker(self._open_subtitles_for_path(subtitle.path), exclusive=True)

    def _open_row_menu(self, row: BrowserListItem | QueueListItem, x: int | None, y: int | None) -> None:
        if isinstance(row, BrowserListItem):
            file_target = self._context_library_target(
                next((entry for entry in self._browser_source_entries if entry.path == row.path), None)
            )
            actions = self._context_actions_for_file(file_target) if file_target is not None else []
        else:
            queue_target = QueueTarget(row.entry_id, self._root_generation)
            actions = self._context_actions_for_queue(queue_target)
        self._open_context_menu(actions, row, x, y)

    def _open_section_menu(self, section: Literal["files", "queue"], source: Widget | None, x: int, y: int) -> None:
        target = SectionTarget(section, self._root_generation)
        actions = (
            self._context_actions_for_files_section(target)
            if section == "files"
            else self._context_actions_for_queue_section(target)
        )
        self._open_context_menu(actions, source, x, y)

    def _context_menu_result(self, result: ContextAction | None) -> None:
        source = self._source_focus
        self._source_focus = None
        if source is not None and source.is_attached:
            source.focus()
        if result is not None:
            self.run_worker(self._dispatch_context_action(result), exclusive=True)

    def _valid_file_target(self, target: FileTarget) -> bool:
        if target.root_generation != self._root_generation:
            self.update_status("Action expired after the library root changed")
            return False
        try:
            path = target.path.resolve(strict=False)
        except RuntimeError:
            self.update_status("Action target is no longer valid")
            return False
        if not is_beneath(path, self.roots):
            self.update_status("Action refused a path outside the library root")
            return False
        if not path.exists():
            self.update_status("Action target is no longer available")
            return False
        if not path.is_file() and not path.is_dir():
            self.update_status("Action target is not a regular file or folder")
            return False
        if path.is_file() and path.suffix.casefold() not in VIDEO_EXTENSIONS:
            self.update_status("Action target is not a supported video")
            return False
        return True

    def _valid_queue_target(
        self, target: QueueTarget, *, require_media: bool = True
    ) -> QueueEntry | None:
        if target.root_generation != self._root_generation:
            self.update_status("Action expired after the library root changed")
            return None
        entry = next((item for item in self.queue.entries() if item.id == target.entry_id), None)
        if entry is None:
            self.update_status("Queue action expired because that entry was removed")
            return None
        try:
            outside = not is_beneath(entry.path.resolve(strict=False), self.roots)
        except (OSError, RuntimeError):
            outside = True
        if outside:
            if require_media:
                self.update_status("Action refused a path outside the library root")
                return None
            return entry
        try:
            # The queued path may have changed identity since it was queued
            # (e.g. a download finished); follow it like playback does.
            return self.database.refresh_entry_media(entry.id)
        except OSError:
            self.database.set_state(entry.id, "missing")
            if require_media:
                self.update_status("Queue action refused missing media")
                return None
        except RuntimeError as exc:
            if require_media:
                self.update_status(f"Queue action refused: {exc}")
                return None
        # Queue-only actions (remove, reorder, details) never touch media, so
        # they stay available for missing or unverifiable entries.
        return entry

    async def _finish_subtitle_choice(
        self, target: SubtitleTarget, choice: SubtitleChoice
    ) -> None:
        try:
            if not target.active:
                selected = await self.controller.select_inactive_subtitle(target, choice)
            else:
                selected = await self.controller.select_subtitle(target, choice)
        except (VLCError, OSError, RuntimeError) as exc:
            self.update_status(f"Subtitle selection failed; playback continues: {exc}")
            return
        if selected.mode == "off":
            label = "Off"
        elif selected.candidate is not None:
            label = selected.candidate.label
        else:
            assert selected.track is not None
            label = selected.track.label
        canonical = target.path.expanduser().resolve(strict=False)
        self._subtitle_row_choices[canonical] = selected
        self._refresh_subtitle_rows(canonical)
        self.update_status(f"Subtitles selected: {label}")

    def _cancel_subtitle_loading(self) -> None:
        task = self._subtitle_loading_task
        if task is not None and not task.done():
            task.cancel()

    async def _open_subtitles_for_path(self, path: Path) -> None:
        target = self.controller.current_subtitle_target_for_path(path)
        self._subtitle_loading_task = asyncio.current_task()
        self.push_screen(SubtitleLoading(), lambda _result: self._cancel_subtitle_loading())
        try:
            if target is None:
                snapshot = await self.controller.discover_subtitles_for_path(
                    path, root_generation=self._root_generation
                )
            else:
                target = SubtitleTarget(
                    target.generation,
                    target.queue_entry_id,
                    target.path,
                    target.playlist_id,
                    self._root_generation,
                    target.media_identity,
                    True,
                )
                snapshot = await self.controller.discover_subtitles(target)
        except asyncio.CancelledError:
            return
        except (VLCError, OSError, RuntimeError) as exc:
            self.update_status(f"Subtitle discovery failed; playback continues: {exc}")
            return
        finally:
            self._subtitle_loading_task = None
            if isinstance(self.screen, SubtitleLoading):
                self.pop_screen()
        if snapshot.target.root_generation != self._root_generation:
            self.update_status("Subtitle discovery expired after the library root changed")
            return
        canonical = path.expanduser().resolve(strict=False)
        self._subtitle_snapshots[canonical] = snapshot
        self._refresh_subtitle_rows(canonical)
        try:
            current = self.controller.current_subtitle_target_for_path(path)
            active = self.controller.current_subtitle_choice if current is not None else None
        except (VLCError, OSError, RuntimeError):
            active = None

        def chosen(choice: SubtitleChoice | None) -> None:
            if choice is not None:
                self.run_worker(self._finish_subtitle_choice(snapshot.target, choice), exclusive=True)

        self.push_screen(SubtitlePicker(snapshot, active), chosen)

    async def _dispatch_context_action(self, action: ContextAction) -> None:
        target = action.target
        if isinstance(target, FileTarget) and not self._valid_file_target(target):
            return
        queue_entry: QueueEntry | None = None
        if isinstance(target, QueueTarget):
            queue_entry = self._valid_queue_target(
                target, require_media=action.key not in _QUEUE_ONLY_ACTIONS
            )
            if queue_entry is None:
                return
        if isinstance(target, SectionTarget) and target.root_generation != self._root_generation:
            self.update_status("Action expired after the library root changed")
            return
        key = action.key
        if key in {"subtitle-file", "subtitle-queue"}:
            captured_generation = (
                target.playback_generation
                if isinstance(target, (FileTarget, QueueTarget))
                else None
            )
            if (
                captured_generation is not None
                and captured_generation != self.controller.playback_generation
            ):
                self.update_status("Subtitle action expired after playback changed")
                return
        if key == "files-toggle":
            self._toggle_section("files")
        elif key == "queue-toggle":
            self._toggle_section("queue")
        elif key == "open-root":
            self.action_open_root()
        elif key == "delete-watched":
            self.action_delete_watched()
        elif key == "refresh-files":
            await self.action_refresh_files()
        elif key == "add":
            await self.action_add_selected()
        elif key == "parent":
            await self.action_parent()
        elif key == "search-filter":
            self.action_search_filter()
        elif key == "sort-files":
            self.browser_reverse = not self.browser_reverse
            await self.refresh_browser()
        elif key in {"add-selection", "add-end-file"}:
            paths = list(target.selected_paths) if isinstance(target, FileTarget) and target.selected_paths else [target.path] if isinstance(target, FileTarget) else []
            await self._add_paths(paths)
        elif key in {"next-selection", "play-next-file", "play-next-queue"}:
            if isinstance(target, QueueTarget):
                assert queue_entry is not None
                paths = [queue_entry.path]
            elif isinstance(target, FileTarget):
                paths = list(target.selected_paths) if target.selected_paths else [target.path]
            else:
                paths = []
            await self._play_next_paths(paths)
        elif key in {"add-play-selection", "add-play-file"}:
            paths = list(target.selected_paths) if isinstance(target, FileTarget) and target.selected_paths else [target.path] if isinstance(target, FileTarget) else []
            await self._add_and_play_paths(paths)
        elif key == "open-folder" and isinstance(target, FileTarget):
            await self._open_browser_folder(target.path)
        elif key in {"play-now-file", "resume-file", "start-over-file"} and isinstance(target, FileTarget):
            browser_entry = BrowserEntry(target.path, target.path.name, False, True)
            choice = {"resume-file": "resume", "start-over-file": "start_over"}.get(key)
            if choice == "resume" and not self._offer_requires_choice(self._resume_offer_for_path(browser_entry.path)):
                self.update_status("No trustworthy resume point is recorded for this video")
            elif key == "play-now-file":
                await self._activate_browser_video(browser_entry)
            else:
                await self._activate_browser_video(browser_entry, choice=choice)
        elif key == "select-file" and isinstance(target, FileTarget):
            self._toggle_browser_selection(target.path)
        elif key == "clear-selection":
            await self.action_clear_selection()
        elif key == "subtitle-file" and isinstance(target, FileTarget):
            await self._open_subtitles_for_path(target.path)
        elif key == "details-file" and isinstance(target, FileTarget):
            await self._open_details(BrowserEntry(target.path, target.path.name, False, True), pane="browser")
        elif key == "sort-queue":
            selected_entry_id = self._queue_selected_id()
            await self._run_database_operation(self.queue.sort_natural)
            await self._notify_queue_mutation()
            self.refresh_queue(selected_entry_id=selected_entry_id, selection_captured=True)
            self.update_status("Queue sorted naturally")
        elif key == "clear-completed":
            self.action_clear_completed()
        elif key == "clear-all":
            self.action_clear_all()
        elif key == "undo":
            await self.action_undo()
        elif key in {"play-now-queue", "resume-queue", "start-over-queue"} and isinstance(target, QueueTarget):
            index = next((i for i, item in enumerate(self.queue.entries()) if item.id == target.entry_id), None)
            if index is None:
                return
            choice = {"resume-queue": "resume", "start-over-queue": "start_over"}.get(key)
            await self._play_queue_index(index, choice=choice)
            self.refresh_queue()
        elif key == "move-up":
            await self.action_move_up()
        elif key == "move-down":
            await self.action_move_down()
        elif key == "remove-queue":
            await self.action_remove_target(target)
        elif key == "subtitle-queue" and isinstance(target, QueueTarget):
            assert queue_entry is not None
            await self._open_subtitles_for_path(queue_entry.path)
        elif key == "details-queue" and isinstance(target, QueueTarget):
            assert queue_entry is not None
            await self._open_details(
                BrowserEntry(queue_entry.path, queue_entry.path.name, False, True),
                pane="queue",
            )
        elif key == "toggle-remember" and isinstance(target, SectionTarget):
            enabled = not self.database.remember_subtitles_by_show()
            await self._run_database_operation(
                lambda: self.database.set_remember_subtitles_by_show(enabled)
            )
            self.controller.reset_subtitle_policy()
            self.update_status(
                "Remember subtitles by show " + ("enabled" if enabled else "disabled; saved choices retained")
            )
            self._refresh_subtitle_rows()
            if enabled and not self.no_vlc:
                await self.controller.apply_automatic_subtitles()
        elif key == "toggle-prefer-english" and isinstance(target, SectionTarget):
            enabled = not self.database.prefer_english_subtitles()
            await self._run_database_operation(
                lambda: self.database.set_prefer_english_subtitles(enabled)
            )
            self.controller.reset_subtitle_policy()
            self.update_status("Prefer English subtitles " + ("enabled" if enabled else "disabled"))
            self._refresh_subtitle_rows()
            if enabled and not self.no_vlc:
                await self.controller.apply_automatic_subtitles()
        elif key == "reconnect":
            await self.action_reconnect()
        elif key == "notice-details":
            self.push_screen(NoticeDetailsPrompt(self._notice))
        elif key == "help":
            self.action_help()
        elif key == "quit":
            self.action_quit_app()

    async def _add_paths(self, paths: list[Path]) -> None:
        if not paths:
            self.update_status("Nothing to add")
            return
        try:
            await self._run_database_operation(lambda: self.queue.add(paths))
        except (OSError, PathError, RuntimeError, ValueError) as exc:
            self.update_status(f"Add failed: {exc}")
            return
        await self._notify_queue_mutation()
        self.selected_paths.difference_update(paths)
        await self.refresh_browser()
        self.refresh_queue()
        self.update_status(f"Added {len(paths)} video{'s' if len(paths) != 1 else ''} to queue")

    async def _play_next_paths(self, paths: list[Path]) -> None:
        if not paths:
            self.update_status("Nothing to place next")
            return
        try:
            await self._run_database_operation(lambda: self.queue.play_next(paths))
        except (OSError, PathError, RuntimeError, ValueError) as exc:
            self.update_status(f"Play next failed: {exc}")
            return
        await self._notify_queue_mutation()
        self.selected_paths.difference_update(paths)
        await self.refresh_browser()
        self.refresh_queue()
        self.update_status(f"Placed {len(paths)} video{'s' if len(paths) != 1 else ''} next")

    async def _add_and_play_paths(self, paths: list[Path]) -> None:
        if not paths:
            self.update_status("Nothing to play")
            return
        offer = self._resume_offer_for_path(paths[0])
        if self._offer_requires_choice(offer):
            def chosen(value: str | None) -> None:
                if value is not None:
                    self.run_worker(self._finish_add_and_play(paths, choice=value), exclusive=True)

            self.push_screen(ResumePrompt(offer), chosen)
            return
        await self._finish_add_and_play(paths)

    def action_search_filter(self) -> None:
        def chosen(value: tuple[str, str] | None) -> None:
            if value is None:
                return
            self.search_query, self.history_filter = value[0].casefold(), value[1]
            self.run_worker(self.refresh_browser(), exclusive=True)

        self.push_screen(SearchFilterPrompt(self.search_query, self.history_filter), chosen)

    async def action_remove_target(self, target: ContextTarget) -> None:
        if not isinstance(target, QueueTarget):
            return
        entries = self.queue.entries()
        index = next((i for i, item in enumerate(entries) if item.id == target.entry_id), None)
        if index is None:
            self.update_status("Queue action expired because that entry was removed")
            return
        queue = self.query_one("#queue", ListView)
        queue.index = index
        await self.action_remove()

    async def action_reconnect(self) -> None:
        if self.no_vlc:
            self.update_status("VLC controls are disabled in offline mode")
            return
        try:
            await self.controller.reconnect()
        except (OSError, VLCError) as exc:
            self.update_status(f"Reconnect failed: {exc}")
        else:
            self.update_status("VLC reconnected; playback was not restarted")

    def action_context_menu(self) -> None:
        subtitle = self._subtitle_ancestor(self.focused)
        if subtitle is not None:
            self._open_subtitle_subitem(subtitle)
            return
        if self._browser_has_focus():
            source = self.focused
            entry = self._browser_entry()
            if entry is not None and not entry.is_dir:
                row = next(
                    (
                        row for row in self.query_one("#browser", ListView).children
                        if isinstance(row, BrowserListItem) and row.path == entry.path
                    ),
                    None,
                )
                if isinstance(row, BrowserListItem):
                    self._open_row_menu(
                        row,
                        source.region.x if source else 1,
                        source.region.y if source else 1,
                    )
            else:
                self._open_section_menu("files", source, source.region.x if source else 1, source.region.y if source else 1)
        elif self._queue_has_focus():
            source = self.focused
            index = self._queue_index()
            if index is not None:
                queue_row = self.query_one("#queue", ListView).children[index]
                if isinstance(queue_row, QueueListItem):
                    self._open_row_menu(
                        queue_row,
                        source.region.x if source else 1,
                        source.region.y if source else 1,
                    )
            else:
                self._open_section_menu("queue", source, source.region.x if source else 1, source.region.y if source else 1)
        else:
            source = self.query_one("#queue-actions", Button)
            self._open_section_menu("queue", source, source.region.x, source.region.y)

    def action_toggle_files(self) -> None:
        self._toggle_section("files")

    def action_toggle_queue(self) -> None:
        self._toggle_section("queue")

    def action_help(self) -> None:
        self.push_screen(HelpPrompt())

    def action_quit_app(self) -> None:
        def chosen(should_quit: bool | None) -> None:
            if should_quit:
                self.exit()

        self.push_screen(QuitPrompt(), chosen)

    def action_delete_watched(self) -> None:
        root = self.roots
        generation = self._root_generation
        current = self.queue.current()
        excluded = current.path.resolve() if current else None
        targets: dict[Path, FileIdentity] = {}
        try:
            candidates = sorted(
                candidate for library_root in root for candidate in library_root.rglob("*")
            )
            for candidate in candidates:
                if candidate.is_symlink() or candidate.suffix.lower() not in VIDEO_EXTENSIONS:
                    continue
                identified = _file_identity(candidate, root)
                if identified is None:
                    continue
                path, identity = identified
                if path == excluded:
                    continue
                history = self.database.history_for(path, root=root)
                if history is not None and history.coverage_watched(self.watched_percent):
                    targets[path] = identity
        except OSError as exc:
            self.update_status(f"Cannot list watched files: {exc}")
            return
        if not targets:
            self.update_status("No watched video files to delete (current playback excluded)")
            return

        async def confirmed(value: bool | None) -> None:
            if not value or generation != self._root_generation:
                return
            deleted = 0
            failures: list[str] = []
            for path, identity in targets.items():
                current = self.queue.current()
                if current and current.path.resolve() == path:
                    failures.append(f"{path}: current playback")
                    continue
                if path.is_symlink() or _file_identity(path, root) != (path, identity):
                    failures.append(f"{path}: missing or changed since confirmation")
                    continue
                try:
                    path.unlink()
                    deleted += 1
                except OSError as exc:
                    failures.append(f"{path}: {exc}")
            # The tree caches directory listings, so a plain re-render would
            # keep showing the files that were just removed from disk.
            await self.action_refresh_files()
            self.refresh_queue()
            self.update_status(f"Deleted {deleted} watched files; {len(failures)} skipped or failed")
            if failures:
                self.push_screen(NoticeDetailsPrompt("Files not deleted:\n" + "\n".join(failures)))

        self.push_screen(ConfirmDeleteWatched(tuple(targets)), confirmed)

    def action_clear_completed(self) -> None:
        if not self._queue_has_clearable():
            self.update_status("No watched/completed queue entries to clear")
            return

        def confirmed(value: bool | None) -> None:
            if not value:
                self.update_status("Clear cancelled")
                return

            async def clear() -> None:
                try:
                    current = self.queue.current()
                    clearable_ids = {entry.id for entry in self.queue.clearable_entries()}
                    if (
                        current is not None
                        and current.id in clearable_ids
                        and current.state in {"playing", "paused"}
                        and not self.no_vlc
                        and not await self.controller.stop_playback()
                    ):
                        self.update_status("Clear blocked: VLC stop could not be confirmed")
                        return
                    await self._run_database_operation(
                        lambda: self.queue.clear_completed(stop_confirmed=True)
                    )
                except (OSError, RuntimeError, ValueError) as exc:
                    self.update_status(f"Clear failed: {exc}")
                    return
                synchronized = await self._notify_queue_mutation()
                self.refresh_queue()
                if synchronized:
                    self.update_status("Watched/completed queue entries cleared · Undo available")
                else:
                    self.update_status(
                        "Watched/completed entries cleared, but VLC playlist synchronization failed — press r to retry"
                    )

            self.run_worker(clear(), exclusive=True)

        self.push_screen(ConfirmClear(), confirmed)

    async def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        button = event.button
        button_id = button.id
        if button_id and button_id.startswith("queue-extra-"):
            await self._dispatch_context_action(ContextAction(
                button_id.removeprefix("queue-extra-"), str(button.label),
                SectionTarget("queue", self._root_generation),
            ))
            return
        if button.has_class("browser-check"):
            row = self._row_ancestor(button)
            if isinstance(row, BrowserListItem):
                view = self.query_one("#browser", ListView)
                view.index = list(view.children).index(row)
                await self.action_select()
            return
        if button_id == "files-toggle":
            self.action_toggle_files()
        elif button_id == "queue-toggle":
            self.action_toggle_queue()
        elif button_id == "files-open":
            self.action_open_root()
        elif button_id == "files-search":
            self.action_search_filter()
        elif button_id == "files-delete-watched":
            self.action_delete_watched()
        elif button_id == "files-refresh":
            await self.action_refresh_files()
        elif button_id == "files-add":
            await self.action_add_selected()
        elif button_id == "files-up":
            await self.action_parent()
        elif button_id == "files-sort":
            self.browser_reverse = not self.browser_reverse
            await self.refresh_browser()
            self.update_status("Reversed filename order")
        elif button_id == "files-clear-selection":
            await self.action_clear_selection()
        elif button_id == "queue-remove":
            await self.action_remove()
        elif button_id == "queue-up":
            await self.action_move_up()
        elif button_id == "queue-down":
            await self.action_move_down()
        elif button_id == "queue-clear":
            self.action_clear_completed()
        elif button_id == "queue-sort":
            selected_entry_id = self._queue_selected_id()
            await self._run_database_operation(self.queue.sort_natural)
            await self._notify_queue_mutation()
            self.refresh_queue(selected_entry_id=selected_entry_id, selection_captured=True)
            self.update_status("Queue sorted naturally")
        elif button_id == "queue-undo":
            await self.action_undo()
        elif button_id == "queue-clear-all":
            self.action_clear_all()
        elif button_id == "files-actions":
            self._open_section_menu("files", button, button.region.x, button.region.y)
        elif button_id == "queue-actions":
            self._open_section_menu("queue", button, button.region.x, button.region.y)

    async def action_open_root_from_menu(self) -> None:
        self.action_open_root()
