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

import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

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

    @property
    def label(self) -> str:
        parts = [self.description or self.codec]
        if self.language:
            parts.append(self.language.upper())
        if self.kind == "audio" and self.channels:
            parts.append(f"{self.channels}ch")
        if self.forced:
            parts.append("forced")
        if self.title:
            parts.append(self.title)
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
            width=track.width, height=track.height, bit_rate=track.bit_rate,
            selected=track.selected,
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
    for item in job.inputs:
        args += ["-i", item.input_path]
    chapter_input = -1
    if chapter_meta_path and Path(chapter_meta_path).is_file():
        chapter_input = len(job.inputs)
        args += ["-i", chapter_meta_path]

    selected = job.selected_tracks
    for track in selected:
        args += ["-map", f"{track.source}:{track.index}"]

    counters = {"video": 0, "audio": 0, "subtitle": 0, "other": 0}
    for track in selected:
        position = counters.get(track.kind, 0)
        counters[track.kind] = position + 1
        # FFmpeg uses per-type output stream specifiers (s:a:0) for metadata
        # and a separate -disposition:<type>:<n> <value> option for flags.
        spec = f"s:{track.kind}:{position}"
        language = track.out_language or track.language
        if language and language.lower() != "und":
            args += ["-metadata", f"{spec}:language={language}"]
        if track.out_title:
            args += ["-metadata", f"{spec}:title={track.out_title}"]
        default = track.out_default if track.out_default is not None else track.default
        forced = track.out_forced if track.out_forced is not None else track.forced
        flags = []
        if default:
            flags.append("default")
        if forced:
            flags.append("forced")
        # disposition uses short stream type names (v/a/s/d).
        short = {"video": "v", "audio": "a", "subtitle": "s"}.get(track.kind, "d")
        args += [f"-disposition:{short}:{position}", "+".join(flags) if flags else "0"]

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
    args += ["-c", "copy"]
    # MP4/MOV need text subtitles re-wrapped as mov_text; other containers keep
    # the original subtitle codec via plain stream copy.
    if job.container in ("mp4", "mov"):
        if any(t.kind == "subtitle" and t.codec in _TEXT_SUBTITLES for t in selected):
            args += ["-c:s", "mov_text"]
    args += ["-fflags", "+genpts", "-avoid_negative_ts", "make_zero"]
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
