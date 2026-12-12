# RipToolkits

English · [简体中文](README.zh-CN.md)

A video encoding toolkit built with Python and PySide6.

## Feature Overview

### Video Re-encoding (Implemented)

- Accepts media files, AviSynth scripts, and VapourSynth scripts. Sources are decoded into a Y4M pipe and then encoded by native x264 / x265; input files can also be dragged into the window.
  - VapourSynth (`.vpy`): decoded by `vspipe` from the system PATH.
  - AviSynth (`.avs` / `.avsi`): decoded by the built-in FFmpeg `avisynth` demuxer. A system-wide **64-bit AviSynth+** installation is required (32-bit AviSynth cannot be used with 64-bit FFmpeg).
- **Both x264 and x265 support 8-bit and 10-bit** (x264 defaults to 8-bit and x265 to 10-bit; switching encoders automatically applies the respective default). Output extensions: x264 → `.264`, x265 → `.hevc`.
- Only video elementary streams are written (`.264` / `.hevc`); audio, subtitle, and data streams are not kept.
- Rate control: CRF / 2-Pass (the bitrate field is disabled in CRF mode; the CRF field is disabled in 2-Pass mode).
- Preset (default `veryslow`) / Tuning / Profile, custom encoder parameters (native `--key value` syntax), and extra decoder input parameters.
- Templates can be added, renamed, and deleted from the current settings, and are stored in `template/templates.json` next to the executable.
- The re-encoding page shows the task queue and task details directly. Click **New Encode Task** in the queue header to open the task dialog, which uses the same layout as the former inline form.
- The task queue is saved to `queue.json` on exit and restored on the next launch. It also provides live progress / speed / elapsed time, the command line and log, and start / pause / resume / stop controls.

### Video Demux (Implemented)

- Extracts selected video, audio, and subtitle streams into separate elementary stream files without re-encoding. Stream copy keeps the original data intact.
- Accepts regular media containers (MKV, MP4, MOV, TS, M2TS, AVI), Blu-ray playlist files (`.mpls`), `index.bdmv`, and complete disc folders containing `BDMV` and `CERTIFICATE`. Disc sources are scanned for playlists, sorted by clip size so the main feature is selected first, and the referenced M2TS clips are used as the input.
- The new-task dialog probes the source and lists every stream with its type, PID, description, and forced flag. For disc sources a playlist dropdown shows each detected MPLS with duration and size, so you can switch between the main feature, episodes, and extras. Select the streams to extract; output extensions follow the codec (`.264` / `.hevc` / `.aac` / `.ac3` / `.thd` / `.dts` / `.sup` / `.srt` and more).
- Detected chapters appear as a chapter row at the end of the track list; tick its "Use" cell to export them as an OGM-compatible text file. Options: keep only forced subtitles, and split the embedded AC-3 core from TrueHD. Forced subtitles are the tracks flagged as forced by the source; the option filters the selected subtitles to those, leaving video and audio untouched.
- The page mirrors the re-encode layout: a queue table with live progress / elapsed time, a details panel with command and log, and start / pause / resume / stop controls. Files, playlist files, `index.bdmv`, and disc folders can be dragged into the input field, or picked with the file and folder buttons. The queue is saved to `demux_queue.json` next to the executable.

### PT-GEN (Implemented)

- Generates PT-style media information posts from a Douban subject link such as `https://movie.douban.com/subject/36449466/` or an IMDb title link such as `https://www.imdb.com/title/tt38277657/`.
- The source is auto-detected from the pasted link, and can also be chosen manually with the source dropdown (Auto detect / Douban / IMDb). Click **Generate** to fetch and render the result.
- Supports movies, TV series, documentaries, variety shows, animation and other subject types. The output follows the familiar PT-GEN BBCode layout with title, original and translated names, year, country, genre, language, runtime, release date, ratings, links, tags, episode count, directors, cast with character names, and synopsis.
- Douban poster images are repaired during generation: the working image host is used and the large poster variant is selected, so the `[img]` link opens correctly instead of returning an error. When a Douban subject carries an IMDb ID, both the Douban and IMDb posters are included.
- IMDb ratings and links are added to Douban results only when Douban itself provides an IMDb ID; titles are never searched on IMDb by name, which could match the wrong title.
- The result box shows the source, subject ID, character count and line count above the text, with **Copy** and **Clear** buttons on the right. IMDb results are built entirely from IMDb data, including the poster, ratings and synopsis, with no Douban information mixed in.

### Other Features

- **Video Remux**: repackage selected video, audio and subtitle streams into a new container (MKV, MP4, MOV, TS or M2TS) with FFmpeg stream copy, with no re-encoding and no quality loss. A single page accepts multiple media files, index.bdmv and MPLS playlists, lists every stream for per-track selection and metadata editing, and can write chapters from an input or a chapter file with either `Chapter <NUM:2>` or `第 <NUM:2> 章` naming. It shows live progress and start / abort controls, and logs each job without a persistent queue.
- **Settings**: UI language (English / Simplified Chinese / Traditional Chinese), light and dark themes, default output directory, log retention (30 days by default, allowed range 1-365 days), and GitHub Releases update checks. When a newer version is found, a dialog asks whether to download it; the Windows x64 build is saved next to the current EXE, and a second prompt offers to close this version and launch the new one. Cancelling either prompt leaves the current version untouched. It uses the bundled CA root certificates, retries once without the system proxy if certificate verification fails, and shows troubleshooting guidance. Only one instance can run at a time; launching the EXE again activates the existing window.
- Two modern tech-style themes, light and dark, switchable at runtime (light by default).
- Bundled FFmpeg / FFprobe **9.1** (gyan.dev essentials build, decode only), **x264 r3222** (8/10-bit), and **x265 4.3+171** (8/10-bit, MSVC VS2026 PGO build) native encoders; no extra installation is needed. Version numbers are shown in **Settings → About**.

## Encoding Pipeline

Encoding is a two-stage pipeline: **decode to a Y4M pipe → encode with the native encoder**. Only elementary streams are written.

### 1. Decode

- Regular media files: use `ffmpeg -i input -map 0:v:0 -f yuv4mpegpipe -pix_fmt yuv420p -` for 8-bit, or `ffmpeg -i input -map 0:v:0 -f yuv4mpegpipe -pix_fmt yuv420p10le -` for 10-bit (with `-strict -1`). The encoder matches this with `--output-depth 8` or `--output-depth 10`.
- VapourSynth scripts (`.vpy`): `vspipe -c y4m script.vpy -`. VapourSynth computes the script result and outputs Y4M; the script's own bit depth is converted to the selected 8/10-bit by the encoder's `--output-depth`. Requires `vspipe` from VapourSynth to be available on PATH.
- AviSynth scripts (`.avs` / `.avsi`): use `ffmpeg -f avisynth -i script.avs -map 0:v:0 -f yuv4mpegpipe -pix_fmt yuv420p -` for 8-bit, or `ffmpeg -f avisynth -i script.avs -map 0:v:0 -f yuv4mpegpipe -pix_fmt yuv420p10le -` for 10-bit. `-f avisynth` explicitly selects the demuxer; otherwise FFmpeg cannot recognize the script text. Requires a system-wide 64-bit AviSynth+ installation.

### 2. Encode

Native `x264` / `x265` reads the Y4M pipe from stdin and writes H.264 / HEVC elementary streams.

- CRF: `--crf <value>`; 2-Pass: `--pass 1/2 --bitrate <bitrate> --stats <stats file>`.
- Full native logs are preserved, for example `x264 [info]: consecutive B-frames: ...` and `x265 [info]: Main 10 profile ...`.
- The first pass of 2-Pass always analyzes video only.

> Bit depth: the bundled x264 r3222 and x265 4.3+171 both support 8-bit and 10-bit encoding. The UI exposes a bit-depth selector (x264 defaults to 8-bit, x265 to 10-bit). Profiles are determined jointly by the encoder and bit depth: x264 8-bit offers Baseline / Main / High (High by default), x264 10-bit only High 10, x265 8-bit only Main, and x265 10-bit only Main 10.

## Task List: Progress, Speed, Elapsed Time, and Remaining

Progress and speed have different meanings in the task list:

- **Progress**: how much of the task is done. x264 parses the percentage directly from its native output. x265 calculates it as `encoded frames ÷ estimated total frames × 100%` (the estimated total comes from the source duration × frame rate read by FFprobe). For 2-Pass, both passes are merged: pass 1 accounts for 0–50% and pass 2 for 50–100%. A completed task shows 100%; if source information cannot be read, progress stays at 0% during encoding but the job still finishes and jumps to 100% at the end.
- **Speed**: how fast encoding runs. While running, it comes from the native encoder's `fps` multiplier; for example, `45.6 fps` means 45.6 frames per second. Once a task finishes, it shows the average fps of the whole encode taken from the encoder's final summary line (for example `6.82 fps`). It shows `-` when paused or stopped.
- **Elapsed time**: the wall-clock time spent on the task, refreshed once per second. Paused time is excluded. The format is `xh xm xs` (English) or `x时 x分 x秒` (Chinese), with spaces between units and zero-leading units omitted.
- **Remaining**: estimated time left, derived from current progress. Progress is sampled every 5 seconds and the rate is smoothed with an exponential moving average. The format matches Elapsed time (`xh xm xs` in English, `x时 x分 x秒` in Chinese), and refreshes immediately when the interface language changes. It shows `-` during the first sampling window (no rate baseline yet), and when paused, finished, or stopped. The calculation stays in memory and is never written to the log.

In short: **progress = how much is done, speed = how fast it runs, remaining = roughly how long is left**.

## Output and File Locations

- Default output names follow `<original>_<x264 or x265>_<8bit or 10bit>_<YYYYMMDDHHMMSS>.<ext>`. Auto-generated paths update when the encoder or bit depth changes (x264 → `.264`, x265 → `.hevc`).
- The default output directory is the `output` folder next to the executable.
- Templates are stored in the `template` folder next to the executable and do not require administrator rights to write.
- Encode and demux logs are written to the `log` folder next to the executable, split into `reencode`, `remux`, and `demux` subdirectories. Each job has one UTF-8 log file containing the job start / end time, total elapsed time, the command line(s), and the final status. Re-encode logs keep the full native x264/x265 statistics; demux logs list each copied stream and the chapters file; remux logs list the destination container, selected streams and any codec warnings. Durations use English `h/m/s` units, with one blank line between modules but none inside a module. The same content is shown on the task details **Log** tab.
- Runtime logs are written by date to `log/app-YYYY-MM-DD.log` next to the executable, recording startup / shutdown, setting changes, template operations, task state, and exceptions. Files larger than 1 MiB are rotated to `app-YYYY-MM-DD-<timestamp>.archive.log`, with at most five archives kept.
- **Settings → Log → Log retention** defaults to 30 days (allowed range: 1-365 days): on startup and whenever the setting changes, `*.log` files under `log` older than the retention period (by modification time) are removed.

## Run

```bash
pip install -r requirements.txt
python main.py
```

When running from source, bundled tools in `resources/ffmpeg/` (ffmpeg, ffprobe), `resources/encoder/` (x264, x265), and `resources/mkvtoolnix/` (mkvmerge) are preferred; if they are missing, same-named commands on PATH are used instead.

> `ffmpeg.exe` / `ffprobe.exe` are not included in this repository: each is about 110 MB, exceeding GitHub's 100 MB per-file limit. To build from source, download the [gyan.dev FFmpeg 9.1 essentials build](https://www.gyan.dev/ffmpeg/builds/) (GPLv3) and place both executables in `resources/ffmpeg/`. The released single-file EXE already bundles them.

> `mkvmerge.exe` is bundled in `resources/mkvtoolnix/` and in the released EXE. It comes from [MKVToolNix 104.0](https://mkvtoolnix.download/) (GPLv2); source: <https://gitlab.com/mbunkus/mkvtoolnix>.

## Build (Windows Single-File)

The output is `dist/RipToolkits-v1.3.1-win-x64.exe` (the version comes from `app/version.py` and the architecture is Windows x64). The single-file build self-extracts bundled tools on every launch, so startup is slightly slower.

```bash
python -m PyInstaller --clean --noconfirm --onefile --windowed ^
  --name RipToolkits-v1.3.1-win-x64 --icon resources/app_icon.ico ^
  --distpath dist --workpath build ^
  --add-data "app;app" --add-data "resources/app_icon.ico;resources" ^
  --add-data "resources/check_mark.png;resources" ^
  --add-data "resources/combo_arrow_light.png;resources" ^
  --add-data "resources/combo_arrow_dark.png;resources" ^
  --add-data "resources/cacert.pem;resources" ^
  --add-binary "resources/ffmpeg/ffmpeg.exe;resources/ffmpeg" ^
  --add-binary "resources/ffmpeg/ffprobe.exe;resources/ffmpeg" ^
  --add-binary "resources/mkvtoolnix/mkvmerge.exe;resources/mkvtoolnix" ^
  --add-binary "resources/encoder/x264.exe;resources/encoder" ^
  --add-binary "resources/encoder/x265.exe;resources/encoder" ^
  --add-binary "resources/encoder/libx265_main12.dll;resources/encoder" main.py
```

## License and Notes

This project is licensed under the **GPLv3**. See the `LICENSE` file in the repository root.

> The bundled FFmpeg 9.1 essentials build uses the GPLv3 license; x264 (GPLv2+), x265 (GPLv2+), and the bundled MKVToolNix 104.0 `mkvmerge` (GPLv2) are also GPL-licensed. See the third-party notices at the end of `LICENSE` and comply with the corresponding terms when distributing the executable.

- Default output contains video only (no audio, subtitle, or data streams) and is an elementary stream (`.264` / `.hevc`). The first pass of 2-Pass always analyzes video only.
- **Custom encoder parameters** use native x264 / x265 command-line syntax (`--key value`). `key=value` and colon-separated dictionary syntax are also accepted; the program converts them automatically and preserves colons inside values, for example `--psy-rd 0.8:0.0`.
- Jobs run sequentially. Pause / resume is implemented by suspending processes. Stop terminates the current decoder and encoder processes; partially written output files are not deleted automatically.
- A 2-Pass job first runs a silent analysis pass and then the real encode; the two passes are merged into a single 0–100% progress display (see **Task List: Progress, Speed, and Elapsed Time**).
