# vlcq

`vlcq` is a macOS Textual wrapper around a deterministic, persistent queue for a
dedicated VLC 3 process. It browses a root-confined library without modifying media,
keeps VLC's ephemeral playlist to the current item plus at most one authorized
successor, and stores private queue and playback state in SQLite.

VLC runs under a private lifetime supervisor. If vlcq crashes or is forcibly
terminated, the supervisor stops its own VLC child (forcefully after one second
if necessary). Startup allows two seconds for this cleanup to release the
instance lock. Unrelated VLC players are never targeted. This protection applies
to newly launched players; it cannot recover an orphan from an older installation
or a supervisor that was itself forcibly killed. Do not delete a held lock file.

## Install and run

Requires Python 3.12+, FFmpeg `ffprobe`, and VLC 3 at `/Applications/VLC.app` or as `vlc` on `PATH`.
Install FFmpeg on macOS with `brew install ffmpeg`; `vlcq doctor` reports whether the
local inspector is ready.

```sh
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'
.venv/bin/vlcq
```

A commandless run reopens the last library (or presents the macOS folder chooser on
first use). Other entry points are:

```sh
vlcq play ~/Videos/Show
vlcq play ~/plex-tv ~/plex-movies
vlcq play ~/Videos/Show/e01.mkv ~/Videos/Show/e02.mkv
vlcq add ~/Videos/Show/e03.mkv
vlcq resume
vlcq doctor
vlcq inspect-subtitles --root ~/Videos ~/Videos/Show/e01.mkv --json
vlcq progress --root ~/Videos --json
```

Opening a folder establishes the library root but does not enqueue its contents.
Explicit files must remain under the active canonical root.

Several folders can be opened together as one library, for example TV and movies:
`vlcq play ~/plex-tv ~/plex-movies`. The first folder is the primary root and keeps
its queue and history; the others are remembered with it, so a later commandless
`vlcq` reopens all of them. Files then shows each root as a top-level folder,
expanded at start. Search, filters, Add, playback, and deletion of watched files
cover every root, and confinement accepts a path under any of them. Roots may not
contain one another. A saved extra root that is temporarily unavailable is skipped
until it returns. Opening a single folder (CLI, Finder, or **Open**) replaces the
whole set with that one folder.

## Two-pane workflow

The main screen contains only full-width **Files** above **Queue**. Both start expanded
and split available list space equally. Each can be collapsed independently without
losing tree expansion, selection, highlight, or scroll position; if both are collapsed,
their one-line headers and Queue application menu remain reachable.

The Files header provides **Open**, **Search/filter**, **Refresh**, **Add**, and an overflow
menu. Refresh reloads the root and expanded folders from disk without collapsing the tree.
Queue header provides removal, reorder, clear actions, and an overflow menu. Right-click
opens row-specific actions; `Shift+F10` is the keyboard menu fallback. Every supported
Files and Queue video shows a compact **subtitle name** beside its filename. Left-click,
right-click, or focus that name and press `Shift+F10` to inspect/select subtitles; the video's
general menu does not duplicate that action. Inactive inspection is bounded and does not
load, enqueue, or play media. Queue overflow always provides **Reconnect**,
**Help**, **Quit**, **Remember subtitles by show**, and **Prefer English subtitles**, even
with an empty queue or no selected row. Queue **Details** is available on demand and is
not a persistent player panel.

Files are shown in one lazy inline tree. Multiple branches can remain expanded. Search
is case-insensitive, recursive, asynchronous, and root-confined. **All**, **In progress**,
and **Not watched** use historical coverage. Explicit selections survive filtering and
collapsing; the Files header reports selected and hidden-selected counts. Enter/Play
always targets the highlighted item rather than an unrelated selected batch.

All rows remain one line. Filenames remain literal while folders, stem text, bracketed
spans, numbers, punctuation, and extensions use semantic colors. Compact markers convey
selection, queued membership, and the current item without relying on color. Beside each
video filename, the chosen subtitle's literal title or filename appears as white text on
a gray badge. Folder names use the same semantic filename coloring on a text-width
deep-blue badge, leaving row hover/highlight visually distinct. The Open control keeps
its theme's primary color. Missing and
failed queue entries retain `!`/`×` indicators. Ordinary queued, playing, paused,
stopped, skipped, completed, and watched labels are intentionally not repeated in rows;
queue outcomes remain available in Details.

### Current view versus historical coverage

Files rows show the filename and `hist N%` only—never a progress bar. Queue rows show:

```text
◆ episode.mkv  Full  [████░░░░] 40% 12:00/30:00  hist 85%
```

The Queue bar, percentage, and time are the current/latest viewing position. For the
active item they use matching live VLC state; inactive rows use the last trustworthy
resume position. New entries begin at zero. Legacy-only rows with no trustworthy resume
position show unknown rather than substituting their old maximum. **Start over** writes a
zero resume position immediately but never clears coverage or legacy history.

`hist` is the union of unique confirmed played ranges across all viewings, not the
furthest reached position and not elapsed wall time. Replaying an overlap adds no credit,
and disjoint playback never fills the gap. Percentages use floor rounding, so incomplete
99.x% evidence never displays as 100%. `—` means coverage is absent/uninitialized;
initialized tracking with known duration but no qualified ranges displays 0%. Unknown or
nonpositive duration produces an unknown percentage. The stored duration is VLC's latest
positive length reading, so an early overestimate for unindexed media does not linger.
A video that ended naturally is never offered for resume at its last seconds; playing it
again starts from the beginning.

Coverage requires at least five seconds of coherent, advancing `playing` observations
for the same validated media/generation/playlist identity at a finite positive VLC rate.
Request timing, a five-second maximum observation gap, and one media-second of VLC 3
integer-timestamp tolerance bound accepted intervals. Seeks, rate changes, stalls,
pauses, previews shorter than five seconds, stale or slow polls, reconnects, failures,
scrubbing, and item transitions reset pending evidence. Ambiguous evidence is
intentionally undercounted. End inference and Next never fill an unseen tail or force
100%; only actually qualified ranges are stored. This measures conservative observed
playback, not human attention and not every tiny native seek.

The watched threshold defaults to 80% unique coverage and can be changed with a whole
`VLCQ_WATCHED_PERCENT=1..100`. Invalid values fail before queue/history mutation. The
same raw threshold drives replay choices and Files filters. Reaching it does not stop,
advance, or rewrite queue outcome state. Explicit completed queue outcomes remain
eligible for finished-entry navigation and Clear watched independently.
The Queue header's **Clear watched** button removes entries at or above the watched
threshold (80% by default), plus completed entries, after confirmation. Green
historical coverage uses the same threshold. Media files and watch history are kept.

## Playback controls

Visible pause, seek, Previous, and Next controls belong to the owned VLC window. `vlcq`
keeps its keyboard transport shortcuts and contextual **Play**, **Resume**, and **Start
over** actions, but has no toolbar, persistent status/player pane, transport menu entries,
or clickable seek track. Queue progress is read-only.

VLC's native **Next** is supported because vlcq stages and validates one authorized
successor. Native Previous and arbitrary VLC playlist navigation are not supported;
unexpected media fails closed instead of inheriting history: if VLC plays something
outside the queue (a file or stream opened in VLC itself), vlcq keeps its connection,
marks the queue item stopped, and pauses tracking and auto-advance without recording
that media or removing it from VLC. Tracking resumes automatically when VLC returns to
the queue item, or when you play a queue item from vlcq (Space resumes it at its saved
position). Pressing Stop or clearing the playlist in VLC is an ordinary stop, not
unexpected media; a stop at the natural end still completes the item and advances. Reconnect creates no
duplicate process/poll loop and never selects, loads, or autoplays media. Only one
vlcq-owned VLC instance can run per macOS user at a time, even with separate database
paths or `VLCQ_HOME` overrides. Healthy instances are reused, and replacement waits
for the previous owned process to exit. Play automatically starts VLC when disconnected
and makes up to three attempts on failure, checking the connection before retrying and
restarting the owned process for the final attempt. Resume/start-over choices and the
validated successor window are retained across retries. Quitting VLC manually leaves it
closed until another playback action or Reconnect; playing again relaunches it without
requiring Reconnect first. While the owned VLC process is still running, background
status polling tolerates up to two consecutive missed replies (each bounded to two
seconds), so a briefly busy or just-woken player is not dropped; if the process has
exited, the loss is reported on the next poll. Errors unrelated to VLC while recording
progress are shown as a notice and polling continues. A slow reply when pressing Space
no longer reloads the current video. Unrelated VLC instances are never stopped. Quitting vlcq
always stops its owned instance and never leaves it running.

### Subtitle selection and preferences

The inline subtitle status inspects visible videos in the background and shows only the
literal subtitle title (or sidecar filename) as a white-on-gray badge.
Language, embedded/sidecar source, characteristics, and all alternatives remain in its
picker. The picker lists `Off`, embedded streams
discovered by local `ffprobe`, and immediate same-stem sidecars (`.srt`, `.ass`, `.ssa`,
`.vtt`, `.sub/.idx`, `.sup`). Sidecars such as
`Episode.en.whisper.srt` are associated only with the sibling video; hidden, unrelated,
missing, non-regular, and root-escaping files are ignored. Choices made before playback
are whole-show preferences when remembering is enabled and planned choices are marked
separately from VLC-confirmed active choices. Track IDs are used only for that immediate
command; remembered choices store language, source, sidecar variant, and recognized
full-dialogue, signs/songs, forced, and SDH characteristics so IDs, paths, and per-episode
titles can change. The supported VLC 3 macOS
status response does not identify its initially selected subtitle stream, so the picker
truthfully marks **VLC current/default · exact track not reported** as active until vlcq
successfully applies a generation-local track or Off choice. VLC payload variants that
do report active flags are validated after selection. If **Remember subtitles by show**
is enabled, a successful vlcq choice (including **Off**) for a confidently inferred
show wins over all automation. Otherwise, enabled **Prefer English subtitles**
tries confidently identified English full-dialogue first, then other English tracks;
within a class it prefers non-forced and non-SDH tracks. If metadata is missing or no
English track is identifiable, VLC's existing/default choice is preserved.

Show inference is deliberately conservative: season folders or explicit `S01E02`,
`1x02`, and `Episode 02` filename evidence are accepted, while generic names, unsafe
paths, and ambiguous root-level files are not. Preferences are scoped by a hash of the
canonical library root and show identity; absolute media paths are not stored in the
subtitle preference table. Offline inspection passes only the canonical local media path as the
argument following `ffprobe -i`, uses no shell, remains bounded, and reads no subtitle contents. Discovery and selection use only the authenticated
127.0.0.1 VLC HTTP endpoint. Delayed tracks, stale menus, rejected commands, and
reconnects fail with bounded notices while playback continues.

Relevant connection transitions, errors, and action feedback use a dismissible one-line
notice that reserves no space while hidden. Its complete last text is available from
Queue overflow. Healthy/idle state and duplicate active-file metadata are not displayed
below the lists.

## Keys

| Key | Action |
| --- | --- |
| `o` | Open/change library root |
| Up/Down | Move highlight |
| Right / Enter | Expand folder or play highlighted video |
| Left / Backspace | Collapse/go to parent; Left seeks backward outside Files |
| `v` | Toggle explicit video selection |
| `Esc` | Clear the explicit selection (otherwise dismiss the notice) |
| `/` | Search/filter Files |
| `F5` | Refresh Files from disk |
| `u` | Undo the last queue removal |
| `R` / `S` | Resume / start over the highlighted video |
| `a` / `A` | Add / add and play highlighted or explicitly selected videos |
| `Space` | Play/pause |
| `n` / `p` | Next/previous |
| `[` / `]` | Seek backward/forward 10 seconds |
| `d` / Delete | Remove queue entry only |
| `J` / `K` | Move queue entry down/up |
| `r` | Retry/reconnect as applicable |
| `c` | Confirm and clear watched/completed entries |
| `Shift+F10` | Open contextual actions |
| `?` | Help |
| `Ctrl+C` / `q` | Quit and stop the VLC instance owned by vlcq |

Text inputs own ordinary typing, so shortcut letters do not trigger application actions.
Clear operations require confirmation and never delete media. One in-memory undo follows
a successful removal/clear until another queue mutation, advancement, root change, or
shutdown.

## Progress export compatibility

`vlcq progress --root PATH --json` remains a version-1, canonical root-relative document.
Existing fields retain their historical meanings:

- `positionMs`: legacy furthest position
- `durationMs`: stored known duration
- `watchedPercent`: legacy furthest-position percentage
- `completionObserved`: legacy completion/threshold classification
- `observedAt`: legacy observation timestamp

The command adds separately named `coverageMs`, `coveragePercent`, and
`coverageWatched`. Uninitialized coverage is `null`; initialized coverage without a
qualified range is zero milliseconds. Unknown duration makes coverage percentage and
classification `null`. Legacy classification can therefore differ from the coverage-based
UI and policy. Consumers should use this command rather than SQLite internals.
Replaced, missing, symlink-escaped, and out-of-root identities are not exported.

## Download progress (torq / qBittorrent)

If [torq](../torq) is set up, vlcq shows live qBittorrent progress beside any file
that is still downloading, for example `↓42% 12m`. The badge is cyan while
downloading, yellow when stalled, and gray when queued or stopped. Folder rows show
the size-weighted progress of every downloading file beneath them, and Queue rows
show the same badge. Finished files, skipped files, and torrents with missing files
have no badge, so ordinary rows look the same as before.

vlcq polls every two seconds and only reads data: it reads torq's
`~/.config/torq/config.toml` (or `$TORQ_CONFIG_DIR`) for the host, port and
username, takes the Web API password from the `torq-qbittorrent` Keychain item (or
`$TORQ_PASSWORD`), and calls `torrents/info` and `torrents/files`. It never adds,
starts, stops or removes torrents. If qBittorrent is not running, no badges are shown.
`vlcq doctor` reports whether the integration works (this does not change its exit
code). Set `VLCQ_DOWNLOADS=off` to turn it off.

## Finder handoff

The Finder/Automator boundary is:

```sh
vlcq finder-handoff "$@"
```

A folder intentionally changes root. Explicit files stay under an existing active root;
mixed folder/file and unsafe selections are rejected.

## Storage, privacy, migration, and rollback

State defaults to `~/Library/Application Support/vlcq/vlcq.sqlite3`; its directory is
mode 0700 and database/WAL files are mode 0600. Coverage ranges are compact merged
half-open millisecond intervals tied to the existing canonical file fingerprint. No raw
poll event log, attention tracking, telemetry, remote request, VLC credential, raw status
payload, or unrelated media path is recorded.

Schema version 5 adds a persistent filesystem volume UUID to media identities on macOS.
Device numbers can change after a restart or remount; a matching volume UUID, canonical
path, inode, size, and modification time keeps the same watch history across those changes.
Different volumes or changed file metadata still cannot inherit history. Renaming/moving
files is not supported. On filesystems without UUID support, the old strict device-based
identity remains; previously UUID-pinned records fail closed if UUID discovery fails.
No sidecars or media metadata are written.

Schema version 6 makes media uniqueness follow the same rule, so a different volume that
reuses a device number with identical file metadata gets its own history instead of an
error. If an older database holds both a legacy device-only record and a UUID-pinned
record for one file, the UUID-pinned record is used consistently.

Migration pins existing records only when their complete old identity still matches.
A device change that already happened before upgrading needs explicit recovery (below);
until then vlcq refuses to record new history for that file (and reports
`vlcq recover-history`) rather than starting a fresh record that would hide the old one
and block recovery.
Version 1/2/3/4 queue order, current/selected identities, resume position, legacy maximum,
completion, fingerprints, timestamps, and coverage ranges are retained. Subtitle toggles
and show preferences are unchanged; English defaults on and show remembering defaults off. Migration deliberately
infers no coverage from old maximum/completion evidence. A migration failure rolls back
and reports recovery guidance without replacing the database.

Before upgrading an important database, close vlcq and take a private SQLite backup that
includes WAL state:

```sh
.venv/bin/python - <<'PY'
import sqlite3
from pathlib import Path
source = Path.home() / "Library/Application Support/vlcq/vlcq.sqlite3"
backup = source.with_name("vlcq.sqlite3.before-v5")
with sqlite3.connect(source) as src, sqlite3.connect(backup) as dst:
    src.backup(dst)
PY
```

Older binaries reject schema 5. Rollback means closing vlcq and restoring the backup—not
decrementing `PRAGMA user_version` or deleting tables. Progress after the backup will be
lost.

### Recovering pre-upgrade history after a restart

Close vlcq, then preview candidates without changing or migrating the database:

```sh
vlcq recover-history --root ~/Videos
```

Only unique records with the same canonical path, inode, size, and modification time,
but a different device number and no saved volume UUID, are eligible. Missing, moved,
replaced, root-escaping, and ambiguous records are left alone. Old records cannot prove
the original volume UUID: review the candidates and apply only if this was a restart or
remount of the same filesystem, not a replacement disk or cloned filesystem:

```sh
vlcq recover-history --root ~/Videos --apply
```

Apply acquires the controller lock, makes a private SQLite backup (including committed WAL
state), revalidates candidates, and saves the current volume UUID. It does not fabricate
coverage, rewrite playback timestamps, or modify media. The JSON result includes the backup
path. Subsequent restarts use UUID matching automatically; no repeated recovery is needed.
History for absent files remains in the database but is not displayed or exported.

VLC is launched with its visible macOS interface plus an authenticated loopback-only HTTP
interface and with repeat/loop/random disabled. `vlcq` performs no non-loopback network
requests and never deletes, moves, copies, or edits media.

## Development and verification

Requirements and delivery plans live in [docs/planning/](docs/planning/README.md).
Edit these Markdown documents directly; preserve unchecked tasks and verification evidence.

```sh
.venv/bin/pytest
.venv/bin/ruff check .
.venv/bin/mypy src
VLCQ_REAL_VLC=1 .venv/bin/pytest tests/test_integration_real_vlc.py
```

The normal suite uses mock VLC and Textual's headless Pilot. Real-VLC tests generate only
temporary media and state, verify VLC 3 timing/rate assumptions, subtitle discovery/attachment,
and native transitions,
and cleanly stop the owned process. An environment-dependent skip is not release evidence.
