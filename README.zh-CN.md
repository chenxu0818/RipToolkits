# RipToolkits

[English](README.md) · 简体中文

视频编码工具箱，基于 Python + PySide6。

## 功能概览

### 视频重编码（已实现）

- 输入媒体 / AviSynth / VapourSynth 脚本，解码成 Y4M 管道后由原生 x264 / x265 压制；输入文件可直接拖入窗口。
  - VapourSynth（`.vpy`）：由系统 PATH 中的 `vspipe` 解码。
  - AviSynth（`.avs` / `.avsi`）：由内置 FFmpeg 的 `avisynth` demuxer 解码，需系统安装 **64 位 AviSynth+**（32 位 AviSynth 无法配合 64 位 FFmpeg）。
- **x264 / x265 均可选 8-bit 或 10-bit**（x264 默认 8-bit，x265 默认 10-bit，切换编码器时自动切换到各自默认值）；输出裸流后缀 x264 → `.264`、x265 → `.hevc`。
- 只输出视频裸流（`.264` / `.hevc`），不保留音轨、字幕与数据流。
- 码率控制：CRF / 2-Pass（CRF 模式下目标码率置灰，2-Pass 模式下 CRF 值置灰）。
- Preset（默认 `veryslow`）/ Tuning / Profile、自定义编码参数（原生 `--key value` 写法）、额外解码输入参数。
- 可按当前参数新增 / 重命名 / 删除模板，模板保存在 EXE 同目录的 `template/templates.json`。
- 重编码页直接展示任务队列与任务详情；点队列标题栏中的「新建压制任务」按钮才打开新建任务窗口，窗口布局与原来的新建任务界面一致。
- 任务队列（关闭软件后自动保存到 `queue.json`，下次启动恢复）、实时进度 / 速度 / 耗时、命令行与日志、启动 / 暂停 / 继续 / 终止。

### 视频分离（已实现）

- 将选中的视频、音频、字幕轨道无重编码提取为独立裸流文件，流复制保留原始数据。
- 支持常规媒体容器（MKV、MP4、MOV、TS、M2TS、AVI）、蓝光播放列表文件（`.mpls`）、`index.bdmv` 以及包含 `BDMV` 和 `CERTIFICATE` 的完整原盘目录。原盘会自动扫描播放列表，并按片段体积排序把正片排在首位；播放列表直接解析出片段引用、轨道描述与章节标记，再用引用的 M2TS 片段作为输入。
- 新建任务窗口会探测源文件，列出每条轨道的类型、PID、描述与强制标记；原盘来源还会显示播放列表下拉框，列出每个 MPLS 的时长与体积，可在正片、剧集与花絮之间切换。勾选要提取的轨道后，输出后缀随编码自动确定（`.264` / `.hevc` / `.aac` / `.ac3` / `.thd` / `.dts` / `.sup` / `.srt` 等）。
- 探测到的章节会作为一行「章节」显示在轨道列表末尾，勾选其「使用」单元格即可导出为 OGM 兼容文本文件。选项：仅保留强制字幕、从 TrueHD 中分离内嵌 AC-3。强制字幕是源文件中被标记为强制的字幕轨；勾选后只在已选字幕中保留强制轨，不影响视频和音频。
- 页面布局与重编码页一致：任务队列表格显示实时进度与耗时，详情面板显示命令行与日志，并提供启动 / 暂停 / 继续 / 终止；输入栏支持拖入文件、播放列表、`index.bdmv` 或原盘目录，也可用文件按钮和目录按钮选择。队列保存到 EXE 同目录的 `demux_queue.json`。

### PT-GEN（已实现）

- 根据豆瓣条目链接（如 `https://movie.douban.com/subject/36449466/`）或 IMDb 标题链接（如 `https://www.imdb.com/title/tt38277657/`）生成 PT 格式的影视信息帖。
- 粘贴链接后自动识别来源，也可通过来源下拉框手动选择（自动识别 / 豆瓣 / IMDb）；点击「开始生成」即抓取并渲染结果。
- 支持电影、电视剧、纪录片、综艺、动画片等各类条目。输出采用常见 PT-GEN BBCode 格式，包含片名、原名与译名、年代、产地、类别、语言、片长、上映日期、评分、链接、标签、集数、导演、主演及饰演角色、简介。
- 生成时会修复豆瓣海报图片：使用可访问的图片域名并选用大图尺寸，`[img]` 链接可正常打开，不会再返回错误。豆瓣条目自带 IMDb 编号时，会同时输出豆瓣与 IMDb 两张海报。
- 只有豆瓣条目本身带有 IMDb 编号时，才在结果里加入 IMDb 评分与链接；不会按片名去 IMDb 搜索，避免同名影片误匹配。
- 结果框上方显示来源、条目 ID、字符数与行数，右侧提供「复制」与「清空」按钮。IMDb 链接生成的内容全部取自 IMDb，包括海报、评分与简介，不会混入豆瓣信息。

### 其他功能

- **视频重封装**：用 FFmpeg 流复制把选定的视频、音频、字幕轨道重新打包到新容器（MKV、MP4、MOV、TS 或 M2TS），不重编码、无画质损失。单页可添加多个媒体文件、index.bdmv 与 MPLS 播放列表，逐轨选择并编辑语言、标题、默认与强制标记；章节可取自输入或章节文件，支持 `Chapter <NUM:2>` 与 `第 <NUM:2> 章` 两种命名。任务显示实时进度并提供开始 / 终止控制，不设持久化队列。
- **设置**：界面语言（English / 简体中文 / 繁體中文）、深浅主题、默认输出目录、日志有效期（默认 30 天，可设置 1-365 天）、GitHub Releases 更新检查。发现新版本时弹窗询问是否下载；Windows x64 安装包会保存到当前 EXE 同目录，下载完成后再询问是否关闭当前版本并打开新版本。任一弹窗点「否/取消」都不会改动当前版本。检查与下载均使用内置 CA 根证书，证书验证失败会绕过系统代理重试一次并给出排查提示。同时只允许运行一个实例，再次双击 EXE 会激活已打开的窗口。
- 深色 / 浅色两套现代化科技风主题，可实时切换（默认浅色）。
- 内置 FFmpeg / FFprobe **9.1**（gyan.dev essentials build，仅用于解码）、**x264 r3222**（8/10-bit）与 **x265 4.3+171**（8/10-bit，MSVC VS2026 PGO 构建）原生编码器，无需额外安装；版本号显示在「设置 → 关于」。

## 编码链路

压制采用「解码为 Y4M 管道 → 原生编码器压制」两段式，只输出裸流。

### 1. 解码

- 普通媒体文件：8-bit 用 `ffmpeg -i 输入 -map 0:v:0 -f yuv4mpegpipe -pix_fmt yuv420p -`，10-bit 用 `ffmpeg -i 输入 -map 0:v:0 -f yuv4mpegpipe -pix_fmt yuv420p10le -`（需加 `-strict -1`）；编码器通过 `--output-depth 8` 或 `--output-depth 10` 匹配。
- VapourSynth 脚本（`.vpy`）：`vspipe -c y4m 脚本.vpy -`，由 VapourSynth 计算脚本结果并输出 Y4M（脚本自身的位深由编码器 `--output-depth` 转换到所选的 8/10-bit）；需要在 PATH 中安装 VapourSynth 的 `vspipe`。
- AviSynth 脚本（`.avs` / `.avsi`）：8-bit 用 `ffmpeg -f avisynth -i 脚本.avs -map 0:v:0 -f yuv4mpegpipe -pix_fmt yuv420p -`，10-bit 用 `ffmpeg -f avisynth -i 脚本.avs -map 0:v:0 -f yuv4mpegpipe -pix_fmt yuv420p10le -`；`-f avisynth` 显式指定 demuxer，否则 FFmpeg 无法识别脚本文本；需要系统安装 64 位 AviSynth+。

### 2. 压制

原生 `x264` / `x265` 从 stdin 读取 Y4M 管道，输出 H.264 / HEVC 裸流。

- CRF：`--crf <值>`；2-Pass：`--pass 1/2 --bitrate <码率> --stats <统计文件>`。
- 保留完整原生日志，例如 `x264 [info]: consecutive B-frames: ...`、`x265 [info]: Main 10 profile ...` 等编码器统计行。
- 2-Pass 的第一遍始终只分析视频。

> 关于位深：内置 x264 r3222 与 x265 4.3+171 均支持 8-bit / 10-bit 编码，界面提供位深下拉框（x264 默认 8-bit、x265 默认 10-bit）；profile 选项由「编码器 + 位深」共同决定：x264 8-bit 可选 Baseline / Main / High（默认 High），x264 10-bit 仅 High 10，x265 8-bit 仅 Main，x265 10-bit 仅 Main 10。

## 任务列表：进度、速度、耗时与预计剩余

任务列表中的「进度」和「速度」含义不同：

- **进度**：任务完成了多少。x264 直接解析原生输出的百分比；x265 按「已编码帧数 ÷ 预估总帧数 × 100%」计算（预估总帧数由 FFprobe 读取的源时长 × 帧率得到）。2-Pass 会把两遍合并显示：第一遍占 0–50%，第二遍占 50–100%。任务完成后显示 100%；若读不到源视频信息，编码过程中会显示 0%，但仍可正常完成编码，结束时跳到 100%。
- **速度**：编码有多快。运行中取自原生编码器的 `fps` 倍率，例如 `45.6 fps` 表示每秒编码 45.6 帧；任务完成后改为显示编码器总结行给出的整个压制过程平均 fps（例如 `6.82 fps`）。暂停或终止时显示为 `-`。
- **耗时**：任务实际花费的墙钟时间，每秒刷新，暂停时长不计入；中文格式为 `x时 x分 x秒`，英文格式为 `xh xm xs`，单位之间加空格，为 0 的高位单位省略。
- **预计剩余**：按当前进度推算的剩余时间。每 5 秒采样一次进度并计算速率，用指数移动平均平滑后估算，时间格式与「耗时」一致（中文 `x时 x分 x秒`，英文 `xh xm xs`，切换语言时立即刷新）；前一个采样周期（尚无速率基准）、暂停、完成或终止时显示为 `-`。计算仅在内存中进行，不写入日志。

简单说：**进度 = 完成多少，速度 = 有多快，预计剩余 = 大约还要多久**。

## 输出与文件位置

- 默认输出名格式为 `<原名>_<x264或x265>_<8bit或10bit>_<YYYYMMDDHHMMSS>.<扩展名>`，切换编码器或位深时自动生成的路径同步更新（x264 → `.264`，x265 → `.hevc`）。
- 默认输出目录为 EXE 同目录的 `output` 文件夹。
- 模板文件位于 EXE 同目录的 `template` 文件夹，不需管理员权限即可写入。
- 编码与分离日志位于 EXE 同目录的 `log` 文件夹，按功能分为 `reencode`、`remux`、`demux` 三个子目录；每个任务一个 UTF-8 日志文件，包含任务开始 / 结束时间、总耗时、命令行与结束状态。重编码日志保留原生 x264/x265 的完整统计输出，分离日志记录每条复制的轨道与章节文件，重封装日志记录目标容器、选定轨道与编码兼容性提示。耗时使用 `h/m/s` 英文单位，模块之间保留一个空行、模块内不留空行。任务详情的「日志」页显示同样的内容。
- 软件运行日志按日期写在 EXE 同目录的 `log/app-YYYY-MM-DD.log`，记录启动 / 退出、设置变更、模板操作、任务状态与异常；超过 1 MiB 会轮转为 `app-YYYY-MM-DD-<时间戳>.archive.log`，最多保留 5 份归档。
- 「设置 → 日志 → 日志有效期」默认 30 天，可设置 1-365 天：启动时和修改该设置时，会自动删除 `log` 下修改时间超过有效期的 `*.log` 文件。

## 运行

```bash
pip install -r requirements.txt
python main.py
```

源码运行时会优先使用 `resources/ffmpeg/`（ffmpeg、ffprobe）、`resources/encoder/`（x264、x265）与 `resources/mkvtoolnix/`（mkvmerge）下的内置工具；若目录中没有，则使用 PATH 中的同名命令。

> 仓库未收录 `ffmpeg.exe` / `ffprobe.exe`：单个文件约 110 MB，超过 GitHub 单文件 100 MB 上限。若要从源码构建，请自行下载 [gyan.dev FFmpeg 9.1 essentials](https://www.gyan.dev/ffmpeg/builds/)（GPLv3），解压后将两个 exe 放入 `resources/ffmpeg/`；发布的单文件 EXE 已内置这两个工具，无需额外操作。

> `mkvmerge.exe` 来自 [MKVToolNix 104.0](https://mkvtoolnix.download/)（GPLv2），已放入 `resources/mkvtoolnix/` 并随单文件 EXE 分发；源码：<https://gitlab.com/mbunkus/mkvtoolnix>。

## 构建（Windows 单文件版）

产物为 `dist/RipToolkits-v1.3.1-win-x64.exe`（版本号取自 `app/version.py`，架构为 Windows x64）。单文件版每次启动会自解压内置工具，启动略慢。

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

## 许可与补充说明

本项目采用 **GPLv3** 许可，详见仓库根目录的 `LICENSE` 文件。

> 内置 FFmpeg 9.1 essentials build 采用 GPLv3 许可；x264（GPLv2+）、x265（GPLv2+）与随附的 MKVToolNix 104.0 `mkvmerge`（GPLv2）同样为 GPL 许可。详见 `LICENSE` 末尾的第三方组件说明，随 EXE 分发时请遵守相应许可证要求。

- 默认输出只含视频（无音轨、字幕、数据流），且为裸流（`.264` / `.hevc`）。2-Pass 的第一遍始终只分析视频。
- 「自定义编码参数」使用 x264 / x265 原生命令行写法（`--key value`），也接受 `key=value` 与冒号分隔的字典写法；程序会自动转换并保留值中自带的冒号，例如 `--psy-rd 0.8:0.0`。
- 任务按顺序执行；暂停 / 继续基于进程挂起实现，终止会结束当前解码与编码进程，已写入的部分输出文件不会被自动删除。
- 2-Pass 会先执行一遍静音分析，再执行正式编码；两遍的进度合并显示为 0–100%（详见「任务列表：进度、速度与耗时」）。
