"""Encode options, native x264/x265 pipeline building and media probing.

Encoding pipeline: FFmpeg decodes the source into a Y4M pipe, then the native
x264/x265 executable consumes that pipe and writes a bare elementary stream.
"""

from __future__ import annotations

import os
import shlex
import subprocess
import time
from dataclasses import dataclass, field

# Native executables. Both x264 r3222 and x265 4.3+171 support 8/10-bit.
ENCODERS = {
    "x264 (AVC)": "x264",
    "x265 (HEVC)": "x265",
}
ENCODER_BIN = {"x264": "x264", "x265": "x265"}
VARIANTS = ["8-bit", "10-bit"]
# Default bit depth per encoder (x264 -> 8-bit, x265 -> 10-bit).
ENCODER_DEFAULT_VARIANT = {"x264": "8-bit", "x265": "10-bit"}
# Pixel format FFmpeg must output on the Y4M pipe for each bit depth.
VARIANT_PIX_FMT = {"8-bit": "yuv420p", "10-bit": "yuv420p10le"}
# Elementary stream extension produced by each encoder (both depths share it).
ENCODER_STREAM_EXT = {"x264": ".264", "x265": ".hevc"}
ARCHITECTURES = ["64-bit (x64)", "32-bit (x86)"]
MODES = ["CRF", "2-Pass"]
PRESETS = [
    "ultrafast", "superfast", "veryfast", "faster", "fast", "medium",
    "slow", "slower", "veryslow", "placebo",
]
TUNINGS = [
    "<None>", "film", "animation", "grain", "stillimage", "psnr",
    "ssim", "fastdecode", "zerolatency",
]
# Profiles are driven by BOTH the encoder and the selected bit depth.  Only
# 4:2:0 Y4M input is supported, so each depth has exactly one matching family:
# x264 8-bit -> Baseline/Main/High, x264 10-bit -> High 10,
# x265 8-bit -> Main, x265 10-bit -> Main 10.
PROFILES = {
    "x264 (AVC)": {
        "8-bit": ["<None>", "Baseline", "Main", "High"],
        "10-bit": ["<None>", "High 10"],
    },
    "x265 (HEVC)": {
        "8-bit": ["<None>", "Main"],
        "10-bit": ["<None>", "Main 10"],
    },
}
# UI display value -> native CLI profile value.
PROFILE_CLI = {
    "x264": {"Baseline": "baseline", "Main": "main", "High": "high", "High 10": "high10"},
    "x265": {"Main": "main", "Main 10": "main10"},
}


def profiles_for(encoder: str, variant: str) -> list[str]:
    """Profiles selectable for an encoder + bit-depth combination."""
    by_variant = PROFILES.get(encoder, PROFILES["x264 (AVC)"])
    return list(by_variant.get(variant, by_variant["8-bit"]))


def default_profile(encoder: str, variant: str) -> str:
    """Default profile for an encoder + bit-depth combination (highest tier)."""
    values = profiles_for(encoder, variant)
    for value in reversed(values):
        if value != "<None>":
            return value
    return "<None>"

DEFAULT_OPTIONS = {
    "encoder": "x264 (AVC)",
    "architecture": "64-bit (x64)",
    "variant": "8-bit",
    "mode": "CRF",
    "crf": 18.0,
    "bitrate": 8000,
    "preset": "veryslow",
    "tune": "<None>",
    "profile": "High",
    "custom_params": "",
    "avs2yuv": "",
    "keep_tracks": False,
}


@dataclass
class EncodeStep:
    """One atomically executed process in an encode pass."""

    args: list[str]
    # Either "encode" (x264/x265) or "helper" (ffmpeg decode/mux). Only the
    # encode step's stderr is promoted into the per-job log by default.
    kind: str = "helper"
    # When True this step's stdout is piped into the next step's stdin.
    pipe_stdout: bool = False


@dataclass
class EncodeJob:
    id: int
    input: str
    output: str
    options: dict = field(default_factory=lambda: dict(DEFAULT_OPTIONS))
    status: str = "queued"
    progress: float = 0.0
    speed: str = "-"
    final_speed: str = "-"
    duration: float = 0.0
    total_frames: int = 0
    elapsed: float = 0.0
    command: str = ""
    log: list[str] = field(default_factory=list)
    log_file: str = ""
    error: str = ""
    started_at: float = 0.0
    finished_at: float = 0.0
    paused_seconds: float = 0.0
    paused_at: float = 0.0
    wall_elapsed: float = 0.0

    @property
    def elapsed_seconds(self) -> float:
        """Wall-clock time spent on this job, excluding paused periods."""
        if self.finished_at:
            return max(0.0, self.finished_at - self.started_at - self.paused_seconds)
        if not self.started_at:
            return 0.0
        paused = self.paused_seconds
        if self.paused_at:
            paused += time.time() - self.paused_at
        return max(0.0, time.time() - self.started_at - paused)

    def begin(self) -> None:
        self.started_at = time.time()
        self.finished_at = 0.0
        self.paused_seconds = 0.0
        self.paused_at = 0.0
        self.wall_elapsed = 0.0

    def pause(self) -> None:
        if self.started_at and not self.paused_at and not self.finished_at:
            self.paused_at = time.time()

    def resume(self) -> None:
        if self.paused_at:
            self.paused_seconds += time.time() - self.paused_at
            self.paused_at = 0.0

    def finish(self) -> None:
        self.resume()
        self.finished_at = time.time()
        self.wall_elapsed = self.elapsed_seconds

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "input": self.input,
            "output": self.output,
            "options": dict(self.options),
            "status": self.status,
            "progress": self.progress,
            "speed": self.speed,
            "final_speed": self.final_speed,
            "duration": self.duration,
            "total_frames": self.total_frames,
            "elapsed": self.elapsed,
            "command": self.command,
            "log": list(self.log),
            "log_file": self.log_file,
            "error": self.error,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "paused_seconds": self.paused_seconds,
            "paused_at": self.paused_at,
            "wall_elapsed": self.wall_elapsed,
        }


def job_from_dict(data: dict) -> EncodeJob:
    """Rebuild a job from persisted JSON, tolerating older snapshots."""
    allowed = {
        "id", "input", "output", "options", "status", "progress", "speed", "final_speed",
        "duration", "total_frames", "elapsed", "command", "log", "log_file", "error",
        "started_at", "finished_at", "paused_seconds", "paused_at", "wall_elapsed",
    }
    values = {key: value for key, value in data.items() if key in allowed}
    values["id"] = int(values.get("id") or 0)
    values["input"] = str(values.get("input") or "")
    values["output"] = str(values.get("output") or "")
    try:
        values["total_frames"] = int(values.get("total_frames") or 0)
    except (TypeError, ValueError):
        values["total_frames"] = 0
    options = values.get("options")
    options = dict(options) if isinstance(options, dict) else dict(DEFAULT_OPTIONS)
    # Legacy snapshots created while bit depth was fixed have no variant;
    # restore a sensible default from the encoder so old queues still work.
    if "variant" not in options or options.get("variant") not in VARIANTS:
        enc_key = encoder_key(options)
        options["variant"] = ENCODER_DEFAULT_VARIANT[enc_key]
    values["options"] = options
    log = values.get("log")
    values["log"] = [str(line) for line in log] if isinstance(log, list) else []
    return EncodeJob(**values)


def format_elapsed(seconds: float) -> str:
    """x小时x分钟; omit the hour part when less than one hour."""
    total = max(0, int(seconds))
    hours, remainder = divmod(total, 3600)
    minutes = remainder // 60
    return f"{hours}小时{minutes}分钟" if hours else f"{minutes}分钟"


def _hidden_console_kwargs() -> dict:
    """Keep probe subprocesses from flashing a console window on Windows."""
    if os.name != "nt":
        return {}
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    info = subprocess.STARTUPINFO()
    info.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    info.wShowWindow = 0  # SW_HIDE
    return {"creationflags": flags, "startupinfo": info}


def split_args(text: str) -> list[str]:
    """Split a user supplied option string, tolerating quotes."""
    try:
        return shlex.split(text, posix=False)
    except ValueError:
        return text.split()


def normalize_encoder_params(text: str) -> list[str]:
    """Normalize x264/x265 CLI style params into a list of ``--key value`` args.

    Accepts ``--key value``, ``key=value`` and colon-separated dictionaries.
    Every item is emitted as a native ``--key=value`` argument.  Values that
    legitimately contain colons (e.g. psy-rd) are preserved verbatim.
    """
    raw = str(text or "").strip()
    if not raw:
        return []
    try:
        tokens = shlex.split(raw, posix=False)
    except ValueError:
        tokens = raw.split()
    if not tokens:
        return []

    # Colon separated dictionary style: key=value:key=value -> split on ':',
    # but keep colon-separated values (like "0.8:0.0") attached to their key.
    if len(tokens) == 1 and ":" in tokens[0] and "=" in tokens[0]:
        items: list[str] = []
        for segment in tokens[0].split(":"):
            if "=" in segment:
                items.append(segment)
        if items:
            return ["--" + item for item in items]

    result: list[str] = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token.startswith("--"):
            key = token[2:]
            if "=" in key:
                result.append(f"--{key}")
                index += 1
                continue
            value = None
            if index + 1 < len(tokens) and not tokens[index + 1].startswith("--"):
                index += 1
                value = tokens[index]
            result.append(f"--{key}={value}" if value is not None else f"--{key}")
        elif token.startswith("-") and len(token) > 1:
            # Single-dash short form: keep as-is with its value.
            result.append(token)
            if index + 1 < len(tokens) and not tokens[index + 1].startswith("-"):
                index += 1
                result.append(tokens[index])
        else:
            result.append(token)
        index += 1
    return result


def encoder_key(opts: dict) -> str:
    """Return the native encoder key ('x264'/'x265') from job options."""
    return ENCODERS.get(str(opts.get("encoder")), "x264")


def is_vapoursynth_script(path: str) -> bool:
    """FFmpeg cannot open .vpy files; those sources are decoded by vspipe."""
    return os.path.splitext(str(path or ""))[1].lower() == ".vpy"


def is_avisynth_script(path: str) -> bool:
    """AviSynth scripts (.avs/.avsi) need an explicit FFmpeg demuxer hint."""
    return os.path.splitext(str(path or ""))[1].lower() in {".avs", ".avsi"}


def avisynth_available() -> bool:
    """True when an AviSynth runtime DLL can be loaded in this process."""
    try:
        import ctypes
        ctypes.WinDLL("avisynth.dll")
        return True
    except (OSError, AttributeError):
        return False


def _native_video_args(job: EncodeJob, encoder: str) -> list[str]:
    opts = job.options
    args: list[str] = []
    preset = str(opts.get("preset") or "")
    if preset:
        args += ["--preset", preset]
    tune = str(opts.get("tune") or "")
    if tune and tune != "<None>":
        args += ["--tune", tune]
    profile = str(opts.get("profile") or "")
    variant = str(opts.get("variant") or "8-bit")
    encoder_label = "x265 (HEVC)" if encoder == "x265" else "x264 (AVC)"
    valid_profiles = profiles_for(encoder_label, variant)
    # Profile options come from the encoder + bit depth pair.  Old saved jobs
    # may still carry a value from another depth, so fall back to that pair's
    # compatible default instead of passing an invalid profile to the CLI.
    if profile and profile != "<None>":
        if profile not in valid_profiles:
            profile = default_profile(encoder_label, variant)
        cli_profile = PROFILE_CLI.get(encoder, {}).get(profile)
        if cli_profile:
            args += ["--profile", cli_profile]
    args += normalize_encoder_params(opts.get("custom_params"))
    return args


def _decode_step(
    job: EncodeJob, ffmpeg: str, vspipe: str, encoder: str, two_pass: bool
) -> EncodeStep:
    """Decode the source into a Y4M pipe for the native encoder.

    Regular media files go through FFmpeg. .vpy scripts are handled by
    VapourSynth's vspipe, which writes the script's own Y4M stream to stdout;
    the chosen 8/10-bit depth is applied by the encoder's --output-depth.
    """
    if is_vapoursynth_script(job.input):
        return EncodeStep(
            [vspipe or "vspipe", "-c", "y4m", job.input, "-"],
            kind="helper", pipe_stdout=True,
        )

    args = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y"]
    args += split_args(str(job.options.get("avs2yuv") or ""))
    # AviSynth scripts have no container magic; FFmpeg needs an explicit
    # demuxer or probing fails with "Invalid data found".
    if is_avisynth_script(job.input):
        args += ["-f", "avisynth"]
    args += ["-i", job.input, "-map", "0:v:0", "-an", "-sn", "-dn"]
    # 10-bit Y4M is experimental in FFmpeg and needs -strict -1; keep the
    # decode args identical across passes so 2-Pass analyses the same frames.
    variant = str(job.options.get("variant") or "8-bit")
    pix_fmt = VARIANT_PIX_FMT.get(variant, "yuv420p")
    args += [
        "-f", "yuv4mpegpipe", "-pix_fmt", pix_fmt,
        "-strict", "-1", "-",
    ]
    return EncodeStep(args, kind="helper", pipe_stdout=True)


def _encode_step(
    job: EncodeJob, encoder_bin: str, encoder: str, output: str,
    *, first_pass: bool = False, stats: str = "",
) -> EncodeStep:
    opts = job.options
    args = [encoder_bin]
    variant = str(opts.get("variant") or "8-bit")
    depth = "10" if variant == "10-bit" else "8"
    if encoder == "x265":
        # x265 reads Y4M from stdin via --input -; set the chosen depth.
        args += ["--y4m", "--input", "-", "--output-depth", depth]
    else:
        # Newer x264 auto-detects Y4M only by extension; stdin needs --demuxer.
        args += ["--demuxer", "y4m", "--output-depth", depth]
    args += _native_video_args(job, encoder)

    if str(opts.get("mode")) == "2-Pass":
        bitrate = int(opts.get("bitrate") or 0)
        args += ["--bitrate", str(bitrate)]
        if first_pass:
            args += ["--pass", "1", "--stats", stats, "--slow-firstpass"]
        else:
            args += ["--pass", "2", "--stats", stats]
    else:
        args += ["--crf", str(opts.get("crf", 18.0))]

    if encoder == "x265":
        # x265 reads stdin via --input -, so no trailing positional '-'.
        args += ["-o", output if not first_pass else os.devnull]
    else:
        # x264 uses --demuxer y4m and reads stdin from the trailing '-'.
        if not first_pass:
            args += ["-o", output, "-"]
        else:
            args += ["-o", os.devnull, "-"]
    return EncodeStep(args, kind="encode")


def build_commands(
    job: EncodeJob, ffmpeg: str, x264: str = "", x265: str = "", vspipe: str = ""
) -> list[list[EncodeStep]]:
    """Return a list of passes; each pass is a list of pipeline steps.

    Step 1 decodes to a Y4M pipe (FFmpeg for media files, vspipe for .vpy
    scripts), step 2 is the native encoder writing a bare elementary stream.
    """
    opts = job.options
    encoder = encoder_key(opts)
    encoder_bin = x264 if encoder == "x264" else x265
    two_pass = str(opts.get("mode")) == "2-Pass"
    stream_path = job.output
    stats_path = _stats_path(job, encoder)

    passes: list[list[EncodeStep]] = []
    if two_pass:
        passes.append([
            _decode_step(job, ffmpeg, vspipe, encoder, two_pass=True),
            _encode_step(job, encoder_bin, encoder, stream_path, first_pass=True, stats=stats_path),
        ])
        passes.append([
            _decode_step(job, ffmpeg, vspipe, encoder, two_pass=True),
            _encode_step(job, encoder_bin, encoder, stream_path, stats=stats_path),
        ])
    else:
        passes.append([
            _decode_step(job, ffmpeg, vspipe, encoder, two_pass=False),
            _encode_step(job, encoder_bin, encoder, stream_path),
        ])

    return passes


def build_command(
    job: EncodeJob, ffmpeg: str, x264: str = "", x265: str = "", vspipe: str = ""
) -> list[str]:
    """Backward-compatible helper: return the first pass flattened to args."""
    passes = build_commands(job, ffmpeg, x264, x265, vspipe)
    if not passes:
        return []
    return [arg for step in passes[0] for arg in step.args]


def display_command(args: list[str]) -> str:
    try:
        return subprocess.list2cmdline(args)
    except Exception:
        return " ".join(args)


def display_pipeline(passes: list[list[EncodeStep]]) -> str:
    """Human-readable command display, one line per step with pipe markers."""
    lines: list[str] = []
    for index, steps in enumerate(passes, 1):
        if len(passes) > 1:
            lines.append(f"# Pass {index}")
        parts = []
        for step in steps:
            parts.append(display_command(step.args) + (" |" if step.pipe_stdout else ""))
        lines.append(" ".join(parts))
    return "\n".join(lines)


def _stats_path(job: EncodeJob, encoder: str) -> str:
    from pathlib import Path

    directory = Path(job.output).parent
    return str(directory / f"{encoder}_2pass_{job.id}.log")


def cleanup_2pass_files(job: EncodeJob) -> None:
    """Remove per-job 2-Pass stats files after the job finishes."""
    from pathlib import Path

    encoder = encoder_key(job.options)
    directory = Path(job.output).parent
    if not directory.is_dir():
        return
    for path in directory.glob(f"{encoder}_2pass_{job.id}.log*"):
        try:
            path.unlink()
        except OSError:
            pass


def probe_duration(path: str, ffprobe: str, demuxer: str = "") -> float:
    if not path or not ffprobe:
        return 0.0
    try:
        args = [ffprobe, "-v", "error"]
        if demuxer:
            args += ["-f", demuxer]
        args += [
            "-show_entries", "format=duration",
            "-of", "default=nw=1:nk=1", path,
        ]
        result = subprocess.run(
            args,
            capture_output=True,
            text=True,
            timeout=10,
            **_hidden_console_kwargs(),
        )
        return max(0.0, float(result.stdout.strip().splitlines()[0]))
    except (OSError, ValueError, IndexError, subprocess.TimeoutExpired):
        return 0.0


def probe_frames(path: str, ffprobe: str, duration: float = 0.0, demuxer: str = "") -> int:
    """Estimate the total frame count from nb_frames or duration x fps."""
    if not path or not ffprobe:
        return 0
    try:
        args = [ffprobe, "-v", "error"]
        if demuxer:
            args += ["-f", demuxer]
        args += [
            "-select_streams", "v:0",
            "-show_entries", "stream=nb_frames,avg_frame_rate",
            "-of", "default=nw=1:nk=1", path,
        ]
        result = subprocess.run(
            args,
            capture_output=True,
            text=True,
            timeout=15,
            **_hidden_console_kwargs(),
        )
        lines = result.stdout.strip().splitlines()
        nb_frames = 0
        fps = 0.0
        for line in lines:
            if "/" in line:
                num, _, den = line.partition("/")
                try:
                    rate = float(num) / float(den)
                    if rate > 0:
                        fps = rate
                except (ValueError, ZeroDivisionError):
                    pass
            else:
                try:
                    nb_frames = int(line)
                except ValueError:
                    pass
        if nb_frames > 0:
            return nb_frames
        if duration > 0 and fps > 0:
            return int(duration * fps)
        return 0
    except (OSError, ValueError, IndexError, subprocess.TimeoutExpired):
        return 0


def probe_vspipe(path: str, vspipe: str) -> tuple[float, int]:
    """Read (duration, frames) from ``vspipe --info`` for a .vpy script.

    vspipe evaluates the script without decoding frames, so this is quick even
    for filters that skip a large part of the source.  FPS is reported as a
    fraction (e.g. ``24000/1001``); duration is derived from frames / fps.
    """
    if not path or not vspipe:
        return 0.0, 0
    try:
        result = subprocess.run(
            [vspipe, "--info", path, "-"],
            capture_output=True, text=True, timeout=60,
            **_hidden_console_kwargs(),
        )
        text = result.stdout + "\n" + result.stderr
        frames = 0
        fps = 0.0
        for line in text.splitlines():
            line = line.strip()
            if line.startswith("Frames:"):
                frames = int(line.split(":", 1)[1].strip())
            elif line.startswith("FPS:"):
                value = line.split(":", 1)[1].strip().split()[0]
                num, _, den = value.partition("/")
                try:
                    rate = float(num) / float(den or 1)
                    if rate > 0:
                        fps = rate
                except (ValueError, ZeroDivisionError):
                    pass
        duration = frames / fps if frames > 0 and fps > 0 else 0.0
        return duration, frames
    except (OSError, ValueError, IndexError, subprocess.TimeoutExpired):
        return 0.0, 0


def encoder_tag(encoder: str) -> str:
    """Return the short suffix used in default output names."""
    return "x265" if "265" in str(encoder).lower() else "x264"


def suggested_output(
    input_path: str, output_dir: str, encoder: str = "x264", variant: str = "8-bit"
) -> str:
    """Build <name>_<codec>_<depth>_<YYYYMMDDHHMMSS>.<ext>.

    Both encoders support 8/10-bit; the chosen variant drives the depth tag.
    Stream extensions stay per-codec (.264 / .hevc).
    """
    from datetime import datetime
    from pathlib import Path

    source = Path(input_path)
    tag = encoder_tag(encoder)
    depth = "10bit" if variant == "10-bit" else "8bit"
    stamp = datetime.now().strftime("%Y%m%d%H%M%S")
    base = f"{source.stem}_{tag}_{depth}_{stamp}"
    ext = ENCODER_STREAM_EXT[tag]
    directory = output_dir or str(source.parent)
    return str(Path(directory) / (base + ext))
