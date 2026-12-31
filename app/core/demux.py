"""Stream demuxing: track probing, elementary stream extraction and chapters.

A demux job copies selected streams from a source container into individual
elementary stream files without re-encoding. Two source families are handled:

* Regular media containers (MKV, MP4, MOV, TS, M2TS, AVI, ...) are probed with
  FFprobe and copied with FFmpeg using the stream index.
* Blu-ray playlists (.mpls) are parsed directly to recover clip references,
  stream descriptors and chapter marks. The referenced M2TS clips are then
  used as the FFmpeg input, so seamless-branching playlists are honoured.

Nothing here decodes or re-encodes media: stream copy keeps the original data.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import struct
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

# ---------------------------------------------------------------------------
# Codec -> (muxer, extension, bitstream filters).  The bitstream filter list is
# applied in order when copying from MP4/MKV based containers.
# ---------------------------------------------------------------------------
STREAM_FORMATS = {
    "h264": ("h264", ".264", ("h264_mp4toannexb",)),
    "hevc": ("hevc", ".hevc", ("hevc_mp4toannexb",)),
    "av1": ("obu", ".obu", ()),
    "mpeg2video": ("mpeg2video", ".m2v", ()),
    "mpeg4": ("mpeg4", ".m4v", ()),
    "aac": ("adts", ".aac", ()),
    "ac3": ("ac3", ".ac3", ()),
    "eac3": ("eac3", ".eac3", ()),
    "truehd": ("truehd", ".thd", ()),
    "dts": ("dts", ".dts", ()),
    "dts_hd": ("dtshd", ".dts", ()),
    "flac": ("flac", ".flac", ()),
    "mp3": ("mp3", ".mp3", ()),
    "opus": ("opus", ".opus", ()),
    "vorbis": ("ogg", ".ogg", ()),
    "pcm_s16le": ("s16le", ".pcm", ()),
    "pcm_s24le": ("s24le", ".pcm", ()),
    "pcm_s32le": ("s32le", ".pcm", ()),
    "hdmv_pgs_subtitle": ("sup", ".sup", ()),
    "dvd_subtitle": ("dvdsub", ".idx", ()),
    "subrip": ("srt", ".srt", ()),
    "ass": ("ass", ".ass", ()),
    "ssa": ("ass", ".ass", ()),
    "mov_text": ("srt", ".srt", ()),
    "webvtt": ("webvtt", ".vtt", ()),
    # Still-image codecs (used by MKV cover-art attachments).  image2 with
    # stream copy writes the embedded picture straight out; without these
    # entries a cover stream falls back to the generic ".bin"/"data" muxer.
    "mjpeg": ("image2", ".jpg", ()),
    "jpeg": ("image2", ".jpg", ()),
    "png": ("image2", ".png", ()),
    "bmp": ("image2", ".bmp", ()),
    "webp": ("image2", ".webp", ()),
    "gif": ("image2", ".gif", ()),
    "tiff": ("image2", ".tiff", ()),
}
GENERIC_EXT = ".bin"

TRACK_KINDS = ("video", "audio", "subtitle")

# Blu-ray stream coding type (STN table) -> description used for display.
BD_CODING_NAMES = {
    0x01: "MPEG-1 Video", 0x02: "MPEG-2 Video", 0x03: "MPEG-4 ASP",
    0x1B: "H.264 / AVC", 0x20: "MPEG-4 MVC", 0x21: "MPEG-4 MVC",
    0x24: "H.265 / HEVC", 0x80: "LPCM", 0x81: "AC-3", 0x82: "DTS",
    0x83: "TrueHD", 0x84: "E-AC-3", 0x85: "DTS-HD", 0x86: "DTS-HD MA",
    0x90: "PGS Subtitle", 0x91: "PGS Subtitle",
}
BD_LANGUAGE = re.compile(r"^[a-z]{3}$")


def _hidden_console_kwargs() -> dict:
    """Hide the console window for probe subprocesses on Windows."""
    if os.name != "nt":
        return {}
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    return {"creationflags": flags}


# Container-less elementary stream format names reported by FFprobe. Such
# video streams carry no packet timestamps, so a stream-copy remux must
# synthesise them with the setts bitstream filter before muxing.
_RAW_VIDEO_FORMATS = {
    "h264", "hevc", "h265", "mpeg2video", "mpeg4", "mpeg1video",
    "rawvideo", "mjpeg", "h261", "h263", "vp8", "vp9", "av1",
}


def _frame_rate(value) -> float:
    """Parse an FFprobe ``num/den`` rational into frames per second.

    FFprobe reports ``0/0`` for streams without a clock (audio, subtitles and
    attached-picture video tracks such as cover art).  A non-empty denominator
    string ``"0"`` must not be treated as "no denominator" -- dividing by it
    raises ZeroDivisionError and used to abort probing the whole file.
    """
    try:
        num, _, den = str(value).partition("/")
        denominator = float(den)
        result = float(num) / denominator if denominator else float(num)
        return result if result > 0 else 0.0
    except (TypeError, ValueError, ZeroDivisionError):
        return 0.0


@dataclass
class Track:
    """One selectable stream inside the source."""

    index: int                      # FFmpeg stream index in the resolved input
    kind: str                       # video / audio / subtitle / other
    codec: str                      # FFmpeg codec name
    description: str = ""           # human readable codec label
    language: str = ""              # ISO 639-2/3 code
    title: str = ""
    pid: str = ""                   # transport stream PID when available
    forced: bool = False
    default: bool = False
    channels: int = 0
    sample_rate: int = 0
    width: int = 0
    height: int = 0
    bit_rate: int = 0
    selected: bool = False
    fps: float = 0.0                        # average frame rate (video only)
    raw: bool = False                       # container-less elementary stream
    attached_pic: bool = False              # FFprobe disposition: cover art, not a playable track
    attachment_name: str = ""               # FFprobe tags.filename for cover art (e.g. cover.jpg)

    @property
    def muxer(self) -> str:
        return STREAM_FORMATS.get(self.codec, ("data", GENERIC_EXT, ()))[0]

    @property
    def extension(self) -> str:
        return STREAM_FORMATS.get(self.codec, ("data", GENERIC_EXT, ()))[1]

    @property
    def filters(self) -> tuple:
        return STREAM_FORMATS.get(self.codec, ("data", GENERIC_EXT, ()))[2]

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
            "index": self.index, "kind": self.kind, "codec": self.codec,
            "description": self.description, "language": self.language,
            "title": self.title, "pid": self.pid, "forced": self.forced,
            "default": self.default, "channels": self.channels,
            "sample_rate": self.sample_rate, "width": self.width,
            "height": self.height, "bit_rate": self.bit_rate,
            "selected": self.selected, "fps": self.fps, "raw": self.raw,
            "attached_pic": self.attached_pic, "attachment_name": self.attachment_name,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Track":
        return cls(**{k: data[k] for k in cls.__dataclass_fields__ if k in data})


@dataclass
class Chapter:
    time: float
    title: str


@dataclass
class Playlist:
    """Parsed playlist (play items, streams and chapter marks)."""

    clips: list[str] = field(default_factory=list)   # m2ts file names
    in_times: list[float] = field(default_factory=list)
    out_times: list[float] = field(default_factory=list)
    pids: list[str] = field(default_factory=list)
    coding: dict[str, str] = field(default_factory=dict)
    languages: dict[str, str] = field(default_factory=dict)
    chapters: list[Chapter] = field(default_factory=list)


@dataclass
class PlaylistInfo:
    """A playlist discovered inside a Blu-ray BDMV folder."""

    path: str
    name: str
    duration: float
    size: int
    clips: list[str] = field(default_factory=list)
    chapters: int = 0


@dataclass
class DemuxJob:
    id: int
    input: str
    output_dir: str
    tracks: list[Track] = field(default_factory=list)
    export_chapters: bool = True
    chapters: list[Chapter] = field(default_factory=list)
    duration: float = 0.0
    forced_only: bool = False
    split_truehd: bool = False
    angle: int = 1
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
    paused_at: float = 0.0  # wall-clock moment the current pause began

    @property
    def elapsed_seconds(self) -> float:
        if self.started_at <= 0:
            return self.elapsed
        # While paused, freeze elapsed at the pause moment instead of letting
        # wall-clock time keep moving; resumed jobs subtract the pause span.
        if self.status == "paused" and self.paused_at > 0:
            end = self.paused_at
        else:
            end = self.finished_at or 0.0
        return max(0.0, (end or __import__("time").time()) - self.started_at - self.paused_seconds)

    def pause(self) -> None:
        if self.status == "running":
            self.status = "paused"
            self.paused_at = __import__("time").time()

    def finish(self) -> None:
        import time
        self.finished_at = time.time()
        self.elapsed = self.elapsed_seconds

    def to_dict(self) -> dict:
        return {
            "id": self.id, "input": self.input, "output_dir": self.output_dir,
            "tracks": [t.to_dict() for t in self.tracks],
            "export_chapters": self.export_chapters, "forced_only": self.forced_only,
            "chapters": [{"time": c.time, "title": c.title} for c in self.chapters],
            "duration": self.duration,
            "split_truehd": self.split_truehd, "angle": self.angle,
            "status": "finished" if self.status in ("finished", "aborted") else "queued",
            "progress": self.progress, "elapsed": self.elapsed,
            "command": self.command, "log_file": self.log_file,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "DemuxJob":
        return cls(
            id=int(data.get("id", 0)),
            input=str(data.get("input", "")),
            output_dir=str(data.get("output_dir", "")),
            tracks=[Track.from_dict(t) for t in data.get("tracks", []) if isinstance(t, dict)],
            export_chapters=bool(data.get("export_chapters", True)),
            chapters=[
                Chapter(time=float(c.get("time", 0.0) or 0.0), title=str(c.get("title", "")))
                for c in (data.get("chapters") or []) if isinstance(c, dict)
            ],
            duration=float(data.get("duration", 0.0) or 0.0),
            forced_only=bool(data.get("forced_only", False)),
            split_truehd=bool(data.get("split_truehd", False)),
            angle=int(data.get("angle", 1) or 1),
            status=data.get("status", "queued"),
            progress=float(data.get("progress", 0.0) or 0.0),
            elapsed=float(data.get("elapsed", 0.0) or 0.0),
            command=str(data.get("command", "")),
            log_file=str(data.get("log_file", "")),
        )


# ---------------------------------------------------------------------------
# Playlist parsing
# ---------------------------------------------------------------------------
def _u16(data: bytes, pos: int) -> int:
    return struct.unpack_from(">H", data, pos)[0] if pos + 2 <= len(data) else 0


def _u32(data: bytes, pos: int) -> int:
    return struct.unpack_from(">I", data, pos)[0] if pos + 4 <= len(data) else 0


def ticks_to_seconds(ticks: int) -> float:
    """Convert 45 kHz playlist timestamps to seconds."""
    return ticks / 45000.0 if ticks >= 0 else 0.0


def _stream_language(coding: int, attr: bytes) -> str:
    """Recover the three-letter language code from a stream attribute block."""
    candidates: list[bytes] = []
    if 0x80 <= coding <= 0x86:
        candidates.append(attr[2:5])
    elif coding in (0x90, 0x91, 0x92):
        candidates.append(attr[1:4])
    else:
        candidates.extend((attr[1:4], attr[2:5]))
    for candidate in candidates:
        text = candidate.decode("ascii", "replace")
        if BD_LANGUAGE.match(text):
            return text
    return ""


def _parse_stn_table(item: bytes, result: Playlist) -> None:
    """Read PID, codec and language information from a play item's STN table."""
    if len(item) < 36:
        return
    stn_len = _u16(item, 32)
    if stn_len < 8 or 34 + stn_len > len(item):
        return
    stn = item[34:34 + stn_len]
    counts = stn[2:10]
    pos = 14
    categories = (
        (counts[0], 0x01), (counts[1], 0x02), (counts[2], 0x03),
        (counts[3], 0x04), (counts[4], 0x05), (counts[5], 0x06),
        (counts[6], 0x07), (counts[7], 0x08),
    )
    for amount, _category in categories:
        for _ in range(min(amount, 64)):
            if pos >= len(stn):
                return
            entry_len = stn[pos]
            if entry_len < 4 or pos + 1 + entry_len > len(stn):
                return
            entry = stn[pos + 1:pos + 1 + entry_len]
            pos += 1 + entry_len
            stype = entry[0] if entry else 0

            pid = 0
            if stype == 0x01 and len(entry) >= 3:
                pid = _u16(entry, 1)
            elif stype in (0x02, 0x03, 0x04) and len(entry) >= 5:
                pid = _u16(entry, 3)

            if pos >= len(stn):
                return
            attr_len = stn[pos]
            if attr_len < 1 or pos + 1 + attr_len > len(stn):
                return
            attr = stn[pos + 1:pos + 1 + attr_len]
            pos += 1 + attr_len
            coding = attr[0] if attr else 0
            if not (0x100 <= pid <= 0x1FFF):
                continue
            pid_hex = f"{pid:04X}"
            if pid_hex not in result.pids:
                result.pids.append(pid_hex)
            name = BD_CODING_NAMES.get(coding)
            if name:
                result.coding[pid_hex] = name
            language = _stream_language(coding, attr)
            if language:
                result.languages[pid_hex] = language


def parse_playlist(path: str) -> Playlist:
    """Parse a binary playlist file into clip, stream and chapter information.

    The section offsets in the MPLS header are authoritative. Files that carry
    explicit PLST/PLMK markers are accepted as well; skipping the marker yields
    the same layout (length, reserved bytes, counts, entries).
    """
    result = Playlist()
    try:
        data = Path(path).read_bytes()
    except OSError:
        return result
    if len(data) < 32 or data[:4] != b"MPLS":
        return result

    pl_start = _u32(data, 8)
    mark_start = _u32(data, 12)
    if not (0 < pl_start < len(data)):
        found = data.find(b"PLST")
        pl_start = found + 4 if found >= 0 else 0
    elif data[pl_start:pl_start + 4] == b"PLST":
        pl_start += 4
    if not (0 < mark_start < len(data)):
        found = data.find(b"PLMK")
        mark_start = found + 4 if found >= 0 else 0
    elif data[mark_start:mark_start + 4] == b"PLMK":
        mark_start += 4

    # ---- play items -------------------------------------------------------
    section_len = _u32(data, pl_start)
    limit = min(pl_start + 4 + section_len, len(data)) if section_len else len(data)
    pos = pl_start + 6
    num_items = _u16(data, pos)
    pos += 4                      # item count + sub-path count
    for _ in range(min(num_items, 256)):
        item_len = _u16(data, pos)
        pos += 2
        if item_len < 36 or pos + item_len > limit:
            break
        item = data[pos:pos + item_len]
        pos += item_len

        raw_name = item[:10].decode("ascii", "replace")
        match = re.match(r"^[pP]?(\d{5})(?:M2TS|MTS|TS)?", raw_name)
        clip_id = match.group(1) if match else raw_name[:5].strip("\x00")
        if not clip_id:
            continue
        if clip_id not in result.clips:
            result.clips.append(clip_id)
        result.in_times.append(ticks_to_seconds(_u32(item, 12)))
        result.out_times.append(ticks_to_seconds(_u32(item, 16)))
        if len(result.pids) == 0:
            _parse_stn_table(item, result)

    # ---- chapter marks ----------------------------------------------------
    # Each mark is 14 bytes: play item ref(2), reserved(2), timestamp(4),
    # marker(2) and reserved(4).
    if 0 < mark_start < len(data):
        num_marks = _u16(data, mark_start + 4)
        pos = mark_start + 6
        chapter_times: list[float] = []
        for _ in range(min(num_marks, 999)):
            if pos + 14 > len(data):
                break
            timestamp = _u32(data, pos + 4)
            pos += 14
            if 0 < timestamp < 0x40000000:
                seconds = ticks_to_seconds(timestamp)
                if not chapter_times or seconds > chapter_times[-1] + 0.05:
                    chapter_times.append(seconds)
        result.chapters = [Chapter(value, f"Chapter {index}")
                           for index, value in enumerate(chapter_times, 1)]
    return result


def resolve_clips(mpls_path: str, playlist: Playlist) -> list[str]:
    """Resolve playlist clip ids to existing M2TS files on disk."""
    base = Path(mpls_path).resolve()
    candidates = [
        base.parent.parent / "STREAM",
        base.parent / "STREAM",
        base.parent,
        base.parent.parent,
    ]
    found = []
    for clip in playlist.clips:
        name = clip if clip.lower().endswith((".m2ts", ".ts")) else clip + ".m2ts"
        for folder in candidates:
            path = folder / name
            if path.is_file():
                found.append(str(path))
                break
    return found


def disc_root(path: str) -> str | None:
    """Locate the BDMV folder for a disc root, BDMV path or any file inside it."""
    if not path:
        return None
    candidate = Path(path)
    if candidate.is_file():
        candidate = candidate.parent
    candidate = candidate.resolve()
    for folder in (candidate, *candidate.parents):
        if folder.name.upper() == "BDMV" and (folder / "PLAYLIST").is_dir():
            return str(folder)
        bdmv = folder / "BDMV"
        if (bdmv / "PLAYLIST").is_dir():
            return str(bdmv)
    return None


def discover_playlists(path: str) -> list[PlaylistInfo]:
    """List playlists in a Blu-ray folder, largest clip first.

    The largest clip is almost always the feature presentation; the UI uses
    this ordering as the default while still letting the user pick any entry.
    """
    root = disc_root(path)
    if not root:
        return []
    result: list[PlaylistInfo] = []
    for mpls in sorted(Path(root).glob("PLAYLIST/*.mpls"))[:64]:
        playlist = parse_playlist(str(mpls))
        if not playlist.clips:
            continue
        clips = resolve_clips(str(mpls), playlist)
        if not clips:
            continue
        ranges: dict[str, tuple[float, float]] = {}
        for clip, start, out in zip(playlist.clips, playlist.in_times, playlist.out_times):
            low, high = ranges.get(clip, (start, out))
            ranges[clip] = (min(low, start), max(high, out))
        duration = sum(max(0.0, high - low) for low, high in ranges.values())
        size = 0
        for clip in clips:
            try:
                size += Path(clip).stat().st_size
            except OSError:
                pass
        result.append(PlaylistInfo(
            path=str(mpls), name=mpls.stem, duration=duration,
            size=size, clips=clips, chapters=len(playlist.chapters),
        ))
    result.sort(key=lambda item: (item.size, item.duration), reverse=True)
    return result


# ---------------------------------------------------------------------------
# Probing
# ---------------------------------------------------------------------------
def probe_tracks(path: str, ffprobe: str) -> tuple[list[Track], list[Chapter], float, str]:
    """Probe a media file. Returns (tracks, chapters, duration, error)."""
    if not path or not ffprobe:
        return [], [], 0.0, "Input or FFprobe missing"
    if not os.path.isfile(ffprobe) and not shutil.which(ffprobe):
        return [], [], 0.0, "FFprobe executable not found"
    args = [
        ffprobe, "-v", "error", "-show_streams", "-show_chapters",
        "-show_entries", "format=duration,format_name", "-of", "json", path,
    ]
    try:
        result = subprocess.run(
            args, capture_output=True, text=True, timeout=30,
            encoding="utf-8", errors="replace",
            **_hidden_console_kwargs(),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return [], [], 0.0, str(exc)
    if result.returncode != 0:
        detail = (result.stderr or "").strip().splitlines()
        return [], [], 0.0, detail[-1] if detail else "Probe failed"
    # Guard against a missing/None stdout.  In a windowed frozen build a
    # subprocess can occasionally return without captured output; feeding that
    # to json.loads raises TypeError ("... not NoneType") and used to escape
    # the probe as an unhandled exception.  Treat it as a clean probe error.
    stdout = result.stdout
    if not isinstance(stdout, str) or not stdout.strip():
        return [], [], 0.0, "FFprobe returned no output"
    try:
        data = json.loads(stdout)
    except (json.JSONDecodeError, TypeError) as exc:
        return [], [], 0.0, str(exc)

    format_name = str((data.get("format") or {}).get("format_name", "") or "")
    raw_stream = format_name.split(",")[0].strip().lower() in _RAW_VIDEO_FORMATS
    tracks: list[Track] = []
    for stream in data.get("streams", []):
        kind = stream.get("codec_type", "other")
        codec = stream.get("codec_name", "")
        disp = stream.get("disposition", {}) or {}
        tags = stream.get("tags", {}) or {}
        if kind not in TRACK_KINDS:
            continue
        title = str(tags.get("title", "") or "")
        language = str(tags.get("language", "") or "")
        description = STREAM_FORMATS.get(codec, (codec.upper(), "", ()))[0].upper()
        tracks.append(Track(
            index=int(stream.get("index", len(tracks))),
            kind=kind, codec=codec,
            description=description,
            language=language if BD_LANGUAGE.match(language) else "",
            title=title,
            pid=str(stream.get("id", "") or ""),
            forced=bool(disp.get("forced", 0)),
            default=bool(disp.get("default", 0)),
            channels=int(stream.get("channels", 0) or 0),
            sample_rate=int(stream.get("sample_rate", 0) or 0),
            width=int(stream.get("width", 0) or 0),
            height=int(stream.get("height", 0) or 0),
            bit_rate=int(stream.get("bit_rate", 0) or 0),
            selected=kind == "video" or bool(disp.get("default", 0)),
            fps=_frame_rate(stream.get("avg_frame_rate")) if kind == "video" else 0.0,
            raw=raw_stream and kind == "video",
            attached_pic=bool(disp.get("attached_pic", 0)),
            attachment_name=str(tags.get("filename", "") or "")
                if disp.get("attached_pic", 0) else "",
        ))

    chapters = []
    for chapter in data.get("chapters", []):
        start = float(chapter.get("start_time", 0) or 0)
        tags = chapter.get("tags", {}) or {}
        chapters.append(Chapter(start, str(tags.get("title", "") or "")))

    duration = 0.0
    try:
        duration = max(0.0, float(data.get("format", {}).get("duration", 0) or 0))
    except (TypeError, ValueError):
        pass
    return tracks, chapters, duration, ""


def probe_source(path: str, ffprobe: str,
                 playlist_path: str | None = None) -> tuple[list[Track], list[Chapter], float, str, str]:
    """Probe a media file, playlist, index.bdmv or Blu-ray folder.

    Returns tracks, chapters, duration, error and the concrete M2TS input that
    FFmpeg can read. ``playlist_path`` lets the caller choose a specific MPLS
    from a disc instead of the largest one.
    """
    suffix = Path(path).suffix.lower()
    selected = playlist_path if playlist_path and Path(playlist_path).is_file() else ""
    if selected:
        playlist_file = selected
    elif os.path.isdir(path) or suffix == ".bdmv":
        infos = discover_playlists(path)
        if not infos:
            return [], [], 0.0, "No playlists were found in this Blu-ray folder", path
        playlist_file = infos[0].path
    elif suffix in (".mpls", ".mpl"):
        playlist_file = path
    else:
        return probe_tracks(path, ffprobe) + (path,)

    playlist = parse_playlist(playlist_file)
    clips = resolve_clips(playlist_file, playlist)
    if not clips:
        infos = discover_playlists(playlist_file)
        if infos:
            playlist_file = infos[0].path
            playlist = parse_playlist(playlist_file)
            clips = resolve_clips(playlist_file, playlist)
    if not clips:
        return [], [], 0.0, "No M2TS clips were found for this playlist", playlist_file
    tracks, chapters, duration, error = probe_tracks(clips[0], ffprobe)
    if error:
        return [], [], 0.0, error, clips[0]
    for track in tracks:
        pid = track.pid.upper().removeprefix("0X")
        if pid in playlist.languages:
            track.language = playlist.languages[pid]
    chapters = playlist.chapters or chapters
    return tracks, chapters, duration, "", clips[0]


# ---------------------------------------------------------------------------
# Naming and commands
# ---------------------------------------------------------------------------
def safe_stem(value: str) -> str:
    return re.sub(r'[^\w\-]+', "_", Path(value).stem).strip("_") or "stream"


def output_path_for(job: DemuxJob, track: Track, suffix: str = "") -> str:
    # Cover-art attachments carry their own file name in FFprobe's
    # ``tags.filename`` (e.g. cover.jpg).  Preserve that name instead of
    # inventing "<input>_NN_video.jpg", and never trust an incoming path --
    # take the basename only.  A missing/odd name falls back to the track
    # scheme with the correct image extension from STREAM_FORMATS.
    if track.attached_pic and track.attachment_name:
        name = Path(str(track.attachment_name).replace("\\", "/")).name
        if not name:
            name = f"cover{track.extension}"
    else:
        stem = safe_stem(Path(job.input).stem)
        label = re.sub(r'[^\w\-]+', "_", f"{track.kind}{suffix}").strip("_")
        name = f"{stem}_{track.index:02d}_{label}{track.extension}"
    return str(Path(job.output_dir) / name)


def chapter_path_for(job: DemuxJob) -> str:
    return str(Path(job.output_dir) / f"{safe_stem(Path(job.input).stem)}_chapters.txt")


def build_step_args(job: DemuxJob, track: Track, ffmpeg: str, output: str, core: bool = False) -> list[str]:
    """Build one FFmpeg stream-copy command.

    FFmpeg invocation convention (shared with the re-encode page): the binary
    comes from ``settings.ffmpeg`` (bundled first, PATH fallback), and every
    call starts with ``-hide_banner -loglevel error -y``. ``-loglevel error``
    keeps FFmpeg's per-frame progress off stderr; progress is read separately
    from ``-progress pipe:1`` on stdout, so the saved log never fills with
    progress noise. Future FFmpeg call sites must follow the same convention.
    """
    # BDMV/M2TS streams frequently carry non-monotonic DTS (normal B-frame
    # reordering). Stream-copying such a stream to a raw elementary stream
    # makes FFmpeg print tens of thousands of harmless
    # "non monotonically increasing dts to muxer" lines into the job log
    # (6.8 MB / 50k lines on one 41 GB disc). +igndts tells the demuxer to
    # derive DTS from PTS instead; verified that the copied bytes and the
    # -progress out_time are byte-for-byte identical with and without it.
    args = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
            "-fflags", "+igndts", "-i", job.input,
            "-map", f"0:{track.index}"]
    if track.kind == "video":
        args += ["-c:v", "copy", "-f", track.muxer]
        for bsf in track.filters:
            args += ["-bsf:v", bsf]
    elif track.kind == "audio":
        args += ["-c:a", "copy"]
        if core and track.codec == "truehd":
            args += ["-bsf:a", "truehd_core"]
            args += ["-f", "ac3"]
        else:
            args += ["-f", track.muxer]
            for bsf in track.filters:
                args += ["-bsf:a", bsf]
    else:
        args += ["-c:s", "copy", "-f", track.muxer]
    args += ["-progress", "pipe:1", output]
    return args


def format_command(args: list[str]) -> str:
    def quote(value: str) -> str:
        return value if re.fullmatch(r"[A-Za-z0-9_./:\\-]+", value) else f'"{value}"'
    return " ".join(quote(str(a)) for a in args)


def chapters_to_ogm(chapters: list[Chapter]) -> str:
    lines = ["# OGM chapter file", ""]
    for index, chapter in enumerate(chapters, 1):
        total = max(0, int(chapter.time))
        hours, rem = divmod(total, 3600)
        minutes, seconds = divmod(rem, 60)
        title = chapter.title or f"Chapter {index}"
        lines.append(f"{hours:02d}:{minutes:02d}:{seconds:02d}.000 {title}")
    return "\n".join(lines) + "\n"


def write_chapters(job: DemuxJob, chapters: list[Chapter]) -> str:
    path = chapter_path_for(job)
    try:
        Path(job.output_dir).mkdir(parents=True, exist_ok=True)
        Path(path).write_text(chapters_to_ogm(chapters), encoding="utf-8")
        return path
    except OSError:
        return ""


def selected_tracks(tracks: list[Track], forced_only: bool = False) -> list[Track]:
    chosen = [t for t in tracks if t.selected]
    if forced_only:
        subtitles = [t for t in chosen if t.kind == "subtitle"]
        if subtitles:
            forced = [t for t in subtitles if t.forced]
            if forced:
                chosen = [t for t in chosen if t.kind != "subtitle"] + forced
    return chosen


def load_queue(path: str) -> list[DemuxJob]:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    if not isinstance(data, list):
        return []
    return [DemuxJob.from_dict(item) for item in data if isinstance(item, dict)]


def save_queue(path: str, jobs: list[DemuxJob]) -> None:
    try:
        Path(path).write_text(
            json.dumps([job.to_dict() for job in jobs], ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except OSError:
        pass
