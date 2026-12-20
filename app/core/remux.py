"""Video remuxing: repackage streams from several sources into one container.

A remux job copies selected video/audio/subtitle streams from one or more
source files into a single destination container (MKV, MP4, MOV, TS, M2TS)
with FFmpeg stream copy. Nothing is decoded or re-encoded, so quality is
identical to the source. Unlike demux (one file per track), a remux produces
one file with a freely chosen stream lineup and per-stream metadata.

Each input is probed independently. Every stream keeps its source input index
and stream index, so the command can map ``<input>:<stream>`` precisely and
then apply per-output-stream language, title, default and forced flags.
Sources follow the same two families as demux: normal media containers are
probed with FFprobe, while Blu-ray folders / index.bdmv / MPLS playlists are
resolved to their M2TS clips. The probing helpers are shared with
:mod:`app.core.demux`.
"""

from __future__ import annotations

import copy
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .demux import (
    Chapter,
    PlaylistInfo,
    Track,
    discover_playlists,
    format_command,
    probe_source,
    safe_stem,
)

# Container key -> (FFmpeg muxer, file extension).
# The muxer is passed explicitly so the output name never decides the format.
CONTAINERS = {
    "mkv": ("matroska", ".mkv"),
    "mp4": ("mp4", ".mp4"),
    "mov": ("mov", ".mov"),
    "ts": ("mpegts", ".ts"),
    "m2ts": ("mpegts", ".m2ts"),
}
DEFAULT_CONTAINER = "mkv"

# Cover-art support, single source of truth shared by the remux command builder
# and the UI.  MKV stores the image as a generic attachment (``-attach``);
# MP4 accepts the standard attached-picture stream (MJPEG).  MOV's muxer drops
# the attached_pic stream on write (FFmpeg reports it but ffprobe reads it
# back missing), and MPEG-TS / M2TS have no cover mechanism at all -- asking
# them to attach a stream fails the whole mux.  All three are excluded here.
COVER_CONTAINERS = {
    "mkv": "attach",
    "mp4": "attached_pic",
}


def cover_mode_for(container: str) -> str:
    """Return the cover mechanism for ``container`` or "" when unsupported."""
    return COVER_CONTAINERS.get(container, "")


# Chapter name formats. ``<NUM:2>`` is replaced by a zero-padded chapter index.
CHAPTER_FORMATS = {
    "chapter": "Chapter {num:02d}",
    "zh": "第 {num:02d} 章",
    "keep": "",  # keep the title found in the source / chapter file
}
DEFAULT_CHAPTER_FORMAT = "chapter"

# Languages offered in the track editor (ISO 639-2 codes used by FFmpeg).
LANGUAGES = [
    ("und", "und"), ("chi", "zh - Chinese"), ("eng", "en - English"),
    ("jpn", "ja - Japanese"), ("kor", "ko - Korean"), ("fre", "fr - French"),
    ("ger", "de - German"), ("spa", "es - Spanish"), ("ita", "it - Italian"),
    ("rus", "ru - Russian"), ("por", "pt - Portuguese"), ("tha", "th - Thai"),
]

_TEXT_SUBTITLES = {"subrip", "ass", "ssa", "mov_text", "webvtt"}
_MP4_UNSUPPORTED = {"truehd", "dts_hd", "flac", "hdmv_pgs_subtitle", "dvd_subtitle",
                    "vorbis", "pcm_s24le", "pcm_s32le"}
_TS_UNSUPPORTED = {"hdmv_pgs_subtitle", "dvd_subtitle", "subrip", "ass", "ssa",
                   "mov_text", "webvtt", "truehd", "flac", "vorbis"}


@dataclass
class RemuxTrack:
    """One selectable stream from one input, with editable output metadata."""

    source: int                     # index into RemuxJob.inputs
    index: int                      # stream index inside that source
    kind: str                       # video / audio / subtitle / other
    codec: str = ""
    description: str = ""
    language: str = ""              # language read from the source
    title: str = ""                 # track name read from the source
    pid: str = ""
    forced: bool = False            # source flag (shown in the table)
    default: bool = False           # source flag (shown in the table)
    channels: int = 0
    sample_rate: int = 0
    width: int = 0
    height: int = 0
    bit_rate: int = 0
    selected: bool = False
    out_language: str = ""          # editable output language (empty = keep source)
    out_title: str = ""             # editable output track name
    out_default: bool | None = None  # None = keep source, else set flag
    out_forced: bool | None = None   # None = keep source, else set flag
    fps: float = 0.0                 # average frame rate (video only)
    raw: bool = False                # container-less elementary stream

    @property
    def label(self) -> str:
        """Description shown in the track table.

        The source title has its own column, so it is deliberately left out
        here; appending it made the description column overflow for streams
        with long titles.
        """
        parts = [self.description or self.codec]
        if self.language:
            parts.append(self.language.upper())
        if self.kind == "audio" and self.channels:
            parts.append(f"{self.channels}ch")
        if self.forced:
            parts.append("forced")
        return " | ".join(parts)

    def to_dict(self) -> dict:
        return {
            "source": self.source, "index": self.index, "kind": self.kind,
            "codec": self.codec, "description": self.description,
            "language": self.language, "title": self.title, "pid": self.pid,
            "forced": self.forced, "default": self.default,
            "channels": self.channels, "sample_rate": self.sample_rate,
            "width": self.width, "height": self.height, "bit_rate": self.bit_rate,
            "selected": self.selected,
            "out_language": self.out_language, "out_title": self.out_title,
            "out_default": self.out_default, "out_forced": self.out_forced,
            "fps": self.fps, "raw": self.raw,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "RemuxTrack":
        return cls(**{k: data[k] for k in cls.__dataclass_fields__ if k in data})

    @classmethod
    def from_track(cls, source: int, track: Track) -> "RemuxTrack":
        return cls(
            source=source, index=track.index, kind=track.kind, codec=track.codec,
            description=track.description, language=track.language, title=track.title,
            pid=track.pid, forced=track.forced, default=track.default,
            channels=track.channels, sample_rate=track.sample_rate,
            width=track.width, height=track.height,             bit_rate=track.bit_rate,
            selected=track.selected,
            fps=track.fps, raw=track.raw,
        )


@dataclass
class RemuxInput:
    """A source file (or resolved disc clip) and the tracks probed from it."""

    path: str                       # path shown / stored
    resolved: str = ""              # concrete file FFmpeg reads (M2TS for discs)
    tracks: list[RemuxTrack] = field(default_factory=list)
    chapters: list[Chapter] = field(default_factory=list)
    duration: float = 0.0
    error: str = ""

    @property
    def input_path(self) -> str:
        return self.resolved or self.path

    def to_dict(self) -> dict:
        return {
            "path": self.path, "resolved": self.resolved,
            "tracks": [t.to_dict() for t in self.tracks],
            "chapters": [{"time": c.time, "title": c.title} for c in self.chapters],
            "duration": self.duration, "error": self.error,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "RemuxInput":
        return cls(
            path=str(data.get("path", "")),
            resolved=str(data.get("resolved", "")),
            tracks=[RemuxTrack.from_dict(t) for t in data.get("tracks", []) if isinstance(t, dict)],
            chapters=[Chapter(float(c.get("time", 0) or 0), str(c.get("title", "") or ""))
                      for c in data.get("chapters", []) if isinstance(c, dict)],
            duration=float(data.get("duration", 0.0) or 0.0),
            error=str(data.get("error", "")),
        )


@dataclass
class RemuxJob:
    id: int
    inputs: list[RemuxInput] = field(default_factory=list)
    output_dir: str = ""
    output: str = ""                 # full destination file path
    output_title: str = ""           # container-level title metadata
    cover_path: str = ""             # cover image embedded as an attachment
    container: str = DEFAULT_CONTAINER
    export_chapters: bool = True
    # Chapter source: "input" = chapters probed from a selected input,
    # "file" = chapters read from an uploaded chapter file.
    chapter_source: str = "input"
    chapter_input: int = 0           # which input supplies chapters in "input" mode
    chapter_file: str = ""           # chapter file path in "file" mode
    chapter_format: str = DEFAULT_CHAPTER_FORMAT
    status: str = "queued"
    progress: float = 0.0
    stage: str = ""                  # "preparing" during timestamp rebuild, else ""
    # Runtime-only progress baseline in seconds. Raw elementary streams have
    # no container duration (ffprobe reports N/A), so after mkvmerge rebuilds
    # them we probe the temporary MKV and store its duration here. Not part of
    # to_dict (a fresh run re-probes).
    progress_duration: float = 0.0
    speed: str = "-"
    elapsed: float = 0.0
    command: str = ""
    log: list[str] = field(default_factory=list)
    log_file: str = ""
    error: str = ""
    started_at: float = 0.0
    finished_at: float = 0.0
    paused_seconds: float = 0.0
    paused_at: float = 0.0

    @property
    def selected_tracks(self) -> list[RemuxTrack]:
        return [t for t in all_tracks(self) if t.selected]

    @property
    def duration(self) -> float:
        return max((item.duration for item in self.inputs), default=0.0)

    @property
    def elapsed_seconds(self) -> float:
        if self.started_at <= 0:
            return self.elapsed
        if self.status == "paused" and self.paused_at > 0:
            end = self.paused_at
        else:
            end = self.finished_at or 0.0
        return max(0.0, (end or time.time()) - self.started_at - self.paused_seconds)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "inputs": [item.to_dict() for item in self.inputs],
            "output_dir": self.output_dir, "output": self.output,
            "output_title": self.output_title, "cover_path": self.cover_path,
            "container": self.container,
            "export_chapters": self.export_chapters,
            "chapter_source": self.chapter_source,
            "chapter_input": self.chapter_input,
            "chapter_file": self.chapter_file,
            "chapter_format": self.chapter_format,
            "status": "finished" if self.status in ("finished", "aborted") else "queued",
            "progress": self.progress, "elapsed": self.elapsed,
            "command": self.command, "log_file": self.log_file,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "RemuxJob":
        container = str(data.get("container", DEFAULT_CONTAINER))
        if container not in CONTAINERS:
            container = DEFAULT_CONTAINER
        return cls(
            id=int(data.get("id", 0)),
            inputs=[RemuxInput.from_dict(i) for i in data.get("inputs", []) if isinstance(i, dict)],
            output_dir=str(data.get("output_dir", "")),
            output=str(data.get("output", "")),
            output_title=str(data.get("output_title", "") or ""),
            cover_path=str(data.get("cover_path", "") or ""),
            container=container,
            export_chapters=bool(data.get("export_chapters", True)),
            chapter_source=str(data.get("chapter_source", "input")),
            chapter_input=int(data.get("chapter_input", 0) or 0),
            chapter_file=str(data.get("chapter_file", "")),
            chapter_format=str(data.get("chapter_format", DEFAULT_CHAPTER_FORMAT)),
            status=str(data.get("status", "queued")),
            progress=float(data.get("progress", 0.0) or 0.0),
            elapsed=float(data.get("elapsed", 0.0) or 0.0),
            command=str(data.get("command", "")),
            log_file=str(data.get("log_file", "")),
        )


def all_tracks(job: RemuxJob) -> list[RemuxTrack]:
    return [track for item in job.inputs for track in item.tracks]


_TIME_LINE_RE = re.compile(
    r"^\s*(\d{1,3}):(\d{2}):(\d{2})(?:[.,](\d{1,3}))?\s*(.*)$"
)


def parse_chapter_file(path: str) -> tuple[list[Chapter], str]:
    """Read chapter marks from a plain-text chapter file.

    Two formats are accepted: the OGM-style simple list written by the demux
    page (``HH:MM:SS.mmm Title``) and FFmpeg ffmetadata (``[CHAPTER]`` blocks
    with START/END in milliseconds). Returns (chapters, error).
    """
    if not path or not Path(path).is_file():
        return [], "Chapter file not found"
    try:
        text = Path(path).read_text(encoding="utf-8-sig", errors="replace")
    except OSError as exc:
        return [], str(exc)

    # ffmetadata format: [CHAPTER] blocks with START milliseconds.
    if ";FFMETADATA1" in text or "[CHAPTER]" in text:
        chapters: list[Chapter] = []
        current: dict[str, str] | None = None
        blocks: list[dict[str, str]] = []
        for raw in text.splitlines():
            line = raw.strip()
            if line == "[CHAPTER]":
                if current is not None:
                    blocks.append(current)
                current = {}
            elif current is not None and "=" in line:
                key, value = line.split("=", 1)
                current[key.strip()] = value
        if current is not None:
            blocks.append(current)
        for block in blocks:
            try:
                time_s = float(block.get("START", "0")) / 1000.0
            except ValueError:
                continue
            chapters.append(Chapter(max(0.0, time_s), block.get("title", "")))
        if chapters:
            chapters.sort(key=lambda c: c.time)
            return chapters, ""

    # OGM simple list: HH:MM:SS.mmm Title
    chapters = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith(";"):
            continue
        match = _TIME_LINE_RE.match(line)
        if not match:
            continue
        hours, minutes, seconds = (int(match.group(i) or 0) for i in (1, 2, 3))
        fraction = match.group(4)
        millis = int(fraction.ljust(3, "0")[:3]) if fraction else 0
        time_s = hours * 3600 + minutes * 60 + seconds + millis / 1000.0
        chapters.append(Chapter(time_s, match.group(5).strip()))
    if not chapters:
        return [], "No chapter marks found in the file"
    chapters.sort(key=lambda c: c.time)
    return chapters, ""


def chapter_title(index: int, fmt: str, source: str = "") -> str:
    """Return the output name for a chapter (1-based index)."""
    template = CHAPTER_FORMATS.get(fmt, CHAPTER_FORMATS[DEFAULT_CHAPTER_FORMAT])
    if not template:
        return source.strip()
    return template.format(num=index)


def chapters_to_ffmetadata(chapters: list[Chapter], duration: float,
                           fmt: str) -> str:
    """Render chapters as an ffmetadata file for FFmpeg to mux."""
    lines = [";FFMETADATA1"]
    for index, chapter in enumerate(chapters, 1):
        start_ms = max(0, int(round(chapter.time * 1000)))
        if index < len(chapters):
            end_ms = max(start_ms, int(round(chapters[index].time * 1000)))
        else:
            end_ms = max(start_ms + 1000, int(round(duration * 1000)))
        lines += [
            "[CHAPTER]",
            "TIMEBASE=1/1000",
            f"START={start_ms}",
            f"END={end_ms}",
            f"title={chapter_title(index, fmt, chapter.title)}",
        ]
    return "\n".join(lines) + "\n"


def job_chapters(job: RemuxJob) -> tuple[list[Chapter], float, str]:
    """Resolve the chapters to write, plus the duration used for end times."""
    if not job.export_chapters:
        return [], 0.0, ""
    if job.chapter_source == "file":
        if not job.chapter_file:
            return [], 0.0, "No chapter file selected"
        chapters, error = parse_chapter_file(job.chapter_file)
        if error:
            return [], 0.0, error
        return chapters, job.duration, ""
    index = job.chapter_input
    if not 0 <= index < len(job.inputs):
        return [], 0.0, "Chapter source input is missing"
    item = job.inputs[index]
    return list(item.chapters), item.duration, ""


def container_ext(container: str) -> str:
    return CONTAINERS.get(container, CONTAINERS[DEFAULT_CONTAINER])[1]


def output_path_for(job: RemuxJob) -> str:
    """Build the destination file path for a job."""
    if job.output:
        return job.output
    if job.inputs:
        stem = safe_stem(Path(job.inputs[0].path).stem)
    else:
        stem = "remux"
    return str(Path(job.output_dir) / f"{stem}_remux{container_ext(job.container)}")


def incompatibilities(job: RemuxJob) -> list[str]:
    """Codecs the chosen container cannot stream-copy, for the job log."""
    unsupported = (_MP4_UNSUPPORTED if job.container in ("mp4", "mov")
                   else _TS_UNSUPPORTED if job.container in ("ts", "m2ts")
                   else set())
    return [f"input {track.source + 1} {track.kind} #{track.index + 1} ({track.codec})"
            for track in job.selected_tracks if track.codec in unsupported]


def needs_timestamp_rebuild(job: RemuxJob) -> bool:
    """True when a selected video track is a container-less elementary stream."""
    return any(track.selected and track.kind == "video" and track.raw
               for track in all_tracks(job))


def _hidden_console_kwargs() -> dict:
    """Hide the helper process console window on Windows.

    mkvmerge is a console program.  When the app runs as a windowed (no
    console) executable, ``subprocess.run`` would otherwise allocate a new
    console window for it and flash a black box on every remux start.  The
    other runners already do the same for FFprobe/FFmpeg.
    """
    if os.name != "nt":
        return {}
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    info = subprocess.STARTUPINFO()
    info.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    info.wShowWindow = 0  # SW_HIDE
    return {"creationflags": flags, "startupinfo": info}


def _run_mkvmerge(args: list[str], progress: Callable[[int], None] | None,
                  is_cancelled: Callable[[], bool] | None) -> tuple[int, str]:
    """Run mkvmerge with live ``Progress: N%`` reporting and cooperative abort.

    Returns ``(returncode, combined_output)``.  ``is_cancelled`` is polled while
    reading; when it turns true the child is killed immediately so aborting a
    multi-gigabyte rebuild does not leave an orphan process writing to disk.
    """
    proc = subprocess.Popen(
        args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace", bufsize=1,
        **_hidden_console_kwargs(),
    )
    chunks: list[str] = []
    assert proc.stdout is not None
    # mkvmerge writes progress with \r (carriage return) without newline.
    # Read one char at a time so both \r and \n delimit a progress update.
    for ch in iter(lambda: proc.stdout.read(1), ""):  # type: ignore[union-attr]
        chunks.append(ch)
        if ch in ("\r", "\n"):
            line = "".join(chunks).strip()
            match = re.search(r"Progress:\s*(\d+)%", line)
            if match and progress is not None:
                try:
                    progress(int(match.group(1)))
                except Exception:
                    pass
            chunks = []
        if is_cancelled is not None and is_cancelled():
            proc.kill()
            proc.wait()
            return proc.returncode, "".join(chunks)
    tail = "".join(chunks)
    proc.wait()
    return proc.returncode, tail


def _probe_duration(path: str, ffprobe: str) -> float:
    """Return container duration in seconds, or 0.0 when unavailable."""
    if not ffprobe or not os.path.isfile(ffprobe) or not os.path.isfile(path):
        return 0.0
    try:
        result = subprocess.run(
            [ffprobe, "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", path],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=20, **_hidden_console_kwargs(),
        )
        value = float((result.stdout or "").strip().splitlines()[0])
        return value if value > 0 else 0.0
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return 0.0


def prepare_timestamps(job: RemuxJob, mkvmerge: str, temp_dir: str = "",
                       progress: Callable[[int], None] | None = None,
                       is_cancelled: Callable[[], bool] | None = None,
                       ffprobe: str = "",
                       ) -> tuple[RemuxJob, str, list[str], str]:
    """Wrap raw video inputs into temporary MKVs with valid PTS/DTS.

    A bare H.264 elementary stream carries no container timestamps.  Frames are
    stored in decode order (I/P/B) and their display order is only described by
    the picture order count (POC) inside the bitstream.  FFmpeg's stream-copy
    path never decodes the bitstream, so the ``setts`` bsf can only synthesise
    monotonically increasing PTS and the B-frame display order is destroyed.
    Players such as PotPlayer then treat the video as corrupt and fail to
    initialise audio, so the remuxed file plays silent.

    MKVToolNix's ``mkvmerge`` reads the elementary stream and writes the same
    compressed frames into a temporary Matroska file with correct presentation
    timestamps.  The returned job is a deep copy whose raw video inputs point
    at those temporary files with ``raw=False``, so :func:`build_args` emits a
    plain stream-copy command with no ``setts``.  Other streams, metadata,
    chapters and dispositions stay untouched.

    Returns ``(prepared_job, temp_dir, log_lines, error)``.  On error the
    original job is returned unchanged so the caller can fall back to the
    legacy setts path.  The caller owns ``temp_dir`` and must remove it when
    the job finishes.
    """
    if not needs_timestamp_rebuild(job):
        return job, temp_dir, [], ""
    if not mkvmerge or not os.path.isfile(mkvmerge):
        return job, temp_dir, [], "mkvmerge executable not found"

    created_dir = not temp_dir
    if created_dir:
        # Keep the multi-GB rebuild next to the final output: same disk (no
        # slow cross-volume copy), visible to the user, and removed by the
        # caller when the job finishes. Fall back to the system temp dir only
        # if no usable output location is known.
        base = Path(job.output).parent if job.output else Path(job.output_dir)
        if base and str(base):
            try:
                base.mkdir(parents=True, exist_ok=True)
                temp_dir = tempfile.mkdtemp(prefix="riptoolkits-remux-", dir=str(base))
            except OSError:
                temp_dir = tempfile.mkdtemp(prefix="riptoolkits-remux-")
        else:
            temp_dir = tempfile.mkdtemp(prefix="riptoolkits-remux-")
    try:
        prepared = copy.deepcopy(job)
        lines = ["Raw video detected: rebuilding timestamps with mkvmerge "
                 "(B-frame display order)"]
        rebuilt_durations: list[float] = []
        for index, item in enumerate(prepared.inputs):
            raw_video = [t for t in item.tracks
                         if t.selected and t.kind == "video" and t.raw]
            if not raw_video:
                continue
            source = item.input_path
            if not source or not os.path.isfile(source):
                raise FileNotFoundError(source or "raw video input")
            target = str(Path(temp_dir) / f"input_{index}_timestamped.mkv")
            args = [mkvmerge, "-o", target, source]
            returncode, output = _run_mkvmerge(args, progress, is_cancelled)
            if is_cancelled is not None and is_cancelled():
                raise InterruptedError("cancelled by user")
            if returncode != 0:
                raise RuntimeError(output.strip() or f"mkvmerge exit code {returncode}")
            item.path = target
            item.resolved = ""
            for track in item.tracks:
                track.raw = False
            # The raw stream has no container duration, but the rebuilt MKV
            # does. Probe it so the FFmpeg remux phase can show real progress
            # instead of jumping straight to 100% (job.duration == 0).
            rebuilt = _probe_duration(target, ffprobe)
            if rebuilt > 0:
                rebuilt_durations.append(rebuilt)
            lines.append(f"Input {index + 1}: rebuilt timestamps -> {target}")
        if rebuilt_durations:
            prepared.progress_duration = max(rebuilt_durations)
        return prepared, temp_dir, lines, ""
    except Exception as exc:
        message = f"Timestamp rebuild failed: {exc}"
        # Always hand temp_dir back so the caller can remove any partial
        # output. Returning "" here leaked multi-GB temp files on failure.
        return job, temp_dir, [], message


def build_args(job: RemuxJob, ffmpeg: str, output: str,
               chapter_meta_path: str = "") -> list[str]:
    """Build one FFmpeg remux command using stream copy.

    FFmpeg conventions match the rest of the app: bundled binary first, then
    ``-hide_banner -loglevel error -y``; progress is read from ``-progress
    pipe:1`` on stdout so it never pollutes the saved log. Each source is a
    separate ``-i`` entry, mapped as ``<input>:<stream>``. Metadata is applied
    with output stream specifiers (``s:a:0`` etc.), numbered per stream type.

    When ``chapter_meta_path`` points to an ffmetadata file it is added as a
    final input and its chapters are mapped into the output. Without it, the
    legacy behaviour copies chapters from the first input that has them.
    """
    muxer, _ = CONTAINERS.get(job.container, CONTAINERS[DEFAULT_CONTAINER])
    args = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y"]
    # Keep each input's original timestamps. Without this FFmpeg normalises
    # every stream to start at 0, which silently shifts bare subtitle streams
    # (e.g. a .SUP whose first cue is at 157.667s) forward by their start
    # offset -- subtitles then appear ~2.5 min early relative to the video.
    # Stream copy should preserve presentation timestamps verbatim; verified
    # that this does not disturb B-frame DTS on mkvmerge-rebuilt raw video.
    args += ["-copyts"]
    for item in job.inputs:
        args += ["-i", item.input_path]
    chapter_input = -1
    if chapter_meta_path and Path(chapter_meta_path).is_file():
        chapter_input = len(job.inputs)
        args += ["-i", chapter_meta_path]

    # MP4 cover art is a real attached-picture video stream, so the image
    # must be added as an extra input and mapped.  MKV attachments stay out of
    # the stream list (-attach is an output option).
    cover_mode = cover_mode_for(job.container)
    cover_input = -1
    if (cover_mode == "attached_pic" and job.cover_path
            and Path(job.cover_path).is_file()):
        cover_input = len(job.inputs) + (1 if chapter_input >= 0 else 0)
        args += ["-i", job.cover_path]

    selected = job.selected_tracks
    # Container-less elementary streams (demux output) have no disposition
    # flags at all, so every track reports default=False. Without any default
    # audio track, most players stay silent. When the whole job has no default
    # flag, promote the first video and the first audio stream so playback
    # picks a track automatically. This never overrides normal container
    # metadata or an explicit per-track choice in the table.
    has_default = any(
        (t.out_default if t.out_default is not None else t.default) for t in selected)
    promoted: set[int] = set()
    if not has_default:
        for kind in ("video", "audio"):
            for track in selected:
                if track.kind == kind and track.out_default is None:
                    promoted.add(id(track))
                    break

    for track in selected:
        args += ["-map", f"{track.source}:{track.index}"]

    # MP4/MOV cover: map the image as a video stream, then flag it as an
    # attached picture below.  It is appended after all real tracks so it does
    # not disturb per-stream metadata indices.
    cover_v_index = -1
    if cover_input >= 0:
        cover_v_index = len([t for t in selected if t.kind == "video"])
        args += ["-map", f"{cover_input}:v:0"]

    counters = {"video": 0, "audio": 0, "subtitle": 0, "other": 0}
    # Container-less elementary streams (e.g. .264 / .h264 exported by the
    # demux page) carry no packet timestamps. -fflags +genpts cannot help
    # because there is no DTS to derive from, so use the setts bitstream
    # filter to synthesise PTS/DTS from the packet index at the source fps.
    raw_timestamps: list[str] = []
    for track in selected:
        position = counters.get(track.kind, 0)
        counters[track.kind] = position + 1
        if track.kind == "video" and track.raw and track.fps > 0:
            rate = f"{track.fps:.6f}".rstrip("0").rstrip(".")
            expr = f"ts=N/TB/{rate}:duration=1/TB/{rate}"
            raw_timestamps += [f"-bsf:v:{position}", f"setts={expr}"]
        # FFmpeg metadata uses the SHORT stream type in the specifier and a
        # separate key=value argument: -metadata:s:a:0 language=chi.
        # The old form "-metadata s:audio:0:language=chi" was silently ignored
        # by FFmpeg, so user-set languages never reached the output file.
        spec = {"video": "v", "audio": "a", "subtitle": "s"}.get(track.kind, "d")
        meta_spec = f"-metadata:s:{spec}:{position}"
        language = track.out_language or track.language
        if language and language.lower() != "und":
            args += [meta_spec, f"language={language}"]
        if track.out_title:
            args += [meta_spec, f"title={track.out_title}"]
        default = (id(track) in promoted or
                   (track.out_default if track.out_default is not None else track.default))
        forced = track.out_forced if track.out_forced is not None else track.forced
        flags = []
        if default:
            flags.append("default")
        if forced:
            flags.append("forced")
        # disposition uses short stream type names (v/a/s/d).
        short = {"video": "v", "audio": "a", "subtitle": "s"}.get(track.kind, "d")
        args += [f"-disposition:{short}:{position}", "+".join(flags) if flags else "0"]

    args += raw_timestamps

    if chapter_input >= 0:
        # Explicit chapters (from a selected input or an uploaded file) are
        # written via the generated ffmetadata input. Source metadata still
        # comes from the first media input.
        args += ["-map_metadata", "0", "-map_chapters", str(chapter_input)]
    elif job.export_chapters:
        # Legacy fallback: copy chapters straight from the first input that
        # actually carries them.
        chapter_source = next((i for i, item in enumerate(job.inputs) if item.chapters), 0)
        args += ["-map_chapters", str(chapter_source), "-map_metadata", "0"]
    # Container-level title. -map_metadata 0 copies the source title first,
    # so the explicit -metadata title must come after it to win.
    if job.output_title:
        args += ["-metadata", f"title={job.output_title}"]

    args += ["-c", "copy"]
    # MP4/MOV need text subtitles re-wrapped as mov_text; other containers keep
    # the original subtitle codec via plain stream copy.
    if job.container in ("mp4", "mov"):
        if any(t.kind == "subtitle" and t.codec in _TEXT_SUBTITLES for t in selected):
            args += ["-c:s", "mov_text"]

    # Cover art, mechanism chosen by container (see COVER_CONTAINERS):
    #  * MKV: a generic attachment (-attach, output option).
    #  * MP4/MOV: an MJPEG video stream flagged attached_pic.  Stream copy
    #    cannot re-wrap a PNG/JPEG still into the mjpeg codec MP4 expects, so
    #    that one stream is transcoded while everything else stays copied.
    #  * MPEG-TS/M2TS: no cover mechanism -- excluded by cover_mode_for().
    if cover_mode == "attach" and job.cover_path and Path(job.cover_path).is_file():
        mime = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                ".webp": "image/webp", ".bmp": "image/bmp"}.get(
                    Path(job.cover_path).suffix.lower(), "image/jpeg")
        # FFmpeg's -attach uses the raw argument as the attachment filename.
        # On Windows normalise_path() yields backslash paths ("C:\...\cover.png")
        # which FFmpeg does NOT treat as a path separator, so the whole string
        # ends up as the filename shown by MediaInfo (full path).  Pin it to the
        # basename explicitly so the embedded attachment is just "cover.png".
        cover_name = Path(job.cover_path).name
        args += ["-attach", job.cover_path,
                 "-metadata:s:t:0", f"mimetype={mime}",
                 "-metadata:s:t:0", f"filename={cover_name}"]
    elif cover_input >= 0 and cover_v_index >= 0:
        args += [f"-c:v:{cover_v_index}", "mjpeg",
                 f"-disposition:v:{cover_v_index}", "attached_pic"]
    # Do NOT add -avoid_negative_ts make_zero here.  Rebuilt raw video starts
    # with a negative DTS (B-frame reordering) but PTS=0; make_zero shifts every
    # stream forward to PTS=0.08, inflating a 21:38 clip to 21:39.  MKV/TS/MP4
    # muxers handle the initial negative DTS themselves, so plain stream copy
    # keeps the exact presentation timestamps from the source / mkvmerge.
    args += ["-fflags", "+genpts"]
    args += ["-f", muxer, "-progress", "pipe:1", output]
    return args


def load_queue(path: str) -> list[RemuxJob]:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    if not isinstance(data, list):
        return []
    return [RemuxJob.from_dict(item) for item in data if isinstance(item, dict)]


def save_queue(path: str, jobs: list[RemuxJob]) -> None:
    try:
        Path(path).write_text(
            json.dumps([job.to_dict() for job in jobs], ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except OSError:
        pass
