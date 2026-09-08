---
name: youtube-translate
description: 下载 YouTube 视频，使用 faster-whisper 转写源语言字幕，由 Agent 翻译为中文/双语 SRT，并通过 ffmpeg 烧录到 MP4。适用于用户提供 YouTube 链接并要求翻译视频、生成中文字幕或双语字幕；不用于仅总结视频内容、仅提取现有字幕或处理非 YouTube 视频。
metadata:
  version: "1.5.0"
  author: "WJQ123321-ops"
  contributors: "ZCode (GLM)"
  category: "media"
---

# YouTube 视频翻译

将 YouTube 视频下载、转写为源语言 SRT，由 Agent 翻译后烧录。脚本不调用翻译 API。
以下命令中的 `$SKILL_PATH` 表示此 skill 的实际目录；在所用 shell 中替换或设置该变量。

## 执行决策

1. 运行 `python "$SKILL_PATH/scripts/check_deps.py"` 检查依赖。pip 安装方式为 `pip install -U "yt-dlp[default]"`，另需 faster-whisper、ffmpeg（包含 subtitles/libass）和 ffprobe。Deno 是推荐的 EJS JavaScript 运行时，也可使用官方支持的 Node/QuickJS；PO Token 是不同机制。缺失依赖或下载受限时阅读 [下载排障](references/troubleshooting.md)。不得静默安装 PO Token provider。
2. 使用用户指定输出目录；未指定时使用当前工作区的 `outputs/youtube-translate`。不要写入固定盘符。已有产物默认受保护，只有用户要求替换时使用 `--overwrite`，否则选择新目录。
3. 确认源语言；英语使用默认 `--language en`，未知使用 `auto`。执行下载和转写；首次使用模型会联网下载模型，不在默认验证中加载模型。
4. 阅读 [翻译规范](references/translation_guide.md)，翻译源 SRT 为 `zh.srt`，保持条目时间轴，结合全文统一术语。源语言已是中文时，不要用译文覆盖源字幕，使用不同文件名。
5. 根据用户要求选择单语、bilingual 或 dual 烧录；默认双语可用 dual（源文小字在上，中文大字在下）。交付视频、字幕和输出 JSON 中的真实文件路径。

## 下载与转写

```bash
python "$SKILL_PATH/scripts/download_and_transcribe.py" "https://www.youtube.com/watch?v=VIDEO_ID" ./outputs/video --model base --language en --quality 1080p
```

质量为 `best/1080p/720p/480p`；设备为 `auto/cpu/cuda`。auto 仅针对 CUDA 初始化/运行库错误回退 CPU。输出 `video.mp4`、`audio.wav`、`<lang>.srt` 和实际写出的 `metadata.json`。下载优先 H.264 以改善播放兼容性，不承诺绕过 HTTP 403。

认证与运行时参数：

- `--cookies FILE` 和 `--cookies-from-browser BROWSER` 互斥。只有用户明确授权相应 Cookie 来源后才能传入；不得默认读取浏览器 Cookie、自动登录或自动换身份重试。
- `--extractor-args VALUE` 原样作为单个 yt-dlp 参数传入，可包含用户授权的 client/PO Token 设置；不要在对话或日志中复述秘密值。
- `--js-runtime deno/node/quickjs/bun`、`--js-runtime-path PATH` 指定官方支持的运行时和可执行文件/目录。Bun 已被官方弃用，支持版本以官方文档为准。默认遵循 yt-dlp 的 Deno 选择；旧 `--deno-path PATH` 保持兼容，不可与新运行时参数混用。
- `--proxy URL` 优先于 Windows 系统代理，后者优先于代理环境变量。日志隐藏凭据。

脚本忽略 yt-dlp 配置文件，防止配置中隐式认证、路径或输出设置。下载在隔离临时目录进行，整个转写成功后才发布产物；失败不会把旧视频当作下载结果。stdout 为最终 JSON，stderr 为脱敏进度。错误 JSON 包含 `status/stage/message/suggestions`，退出码非零。遇到 `Sign in to confirm you’re not a bot` 时停止并给出认证选项，属于外部限制，不得无限重试。

## 翻译与烧录

```bash
python "$SKILL_PATH/scripts/srt_utils.py" bilingual ./outputs/video/en.srt ./outputs/video/zh.srt ./outputs/video/bilingual.srt --strict --time-threshold 0.1
python "$SKILL_PATH/scripts/burn_subtitles.py" ./outputs/video/video.mp4 --dual ./outputs/video/en.srt ./outputs/video/zh.srt -o ./outputs/video/video_dual.mp4
```

单语用 `video.mp4 zh.srt`；双语 SRT 用 `video.mp4 bilingual.srt --bilingual`。`-o/--output` 可指定输出位置并自动创建父目录。旧单语/双语位置参数 `video srt output` 仍可用；dual 的自定义输出必须用 `-o`，有多余位置参数会明确报错。拒绝输出覆盖任一输入；显式 `--overwrite` 仅在成功编码后替换已有输出。

样式与编码：

- 自动查找中文字体（Windows 字体目录或 fc-list），失败回退 Arial；可用 `--font` 指定已安装字体。回退字体不保证中文字形存在。
- 字号/边距按视频高度相对 1080p 缩放，最小字号 12、边距 20。1080p 单语字号 24、双语/dual 18，边距 28；ffprobe 异常时警告并按 1080p 估算。`--font-size 1..1000`、`--margin-v 0..10000` 覆盖自动值。
- `--style outline/box`、`--position bottom/top/center`；dual 的 center 使用 bottom 布局，避免重叠。dual 对多行源字幕可能需要手动增大边距/调整排版。
- `--encoder auto/libx264/nvenc`：auto 实测 NVENC 后选择，否则用 libx264；强制 NVENC 不可用时明确失败。`--crf 0..51` 在 NVENC 映射到 CQ，数值并不保证同等视觉质量。
- `--preset ultrafast/superfast/veryfast/faster/fast/medium/slow/slower/veryslow`；旧 `slowest` 映射 veryslow。NVENC 映射 p1–p7。

SRT 支持 UTF-8（含 BOM）、CRLF、多行、**带 BOM 的 UTF-16LE/BE**，并保留系统编码回退；不支持自动猜测无 BOM UTF-16。输出统一 UTF-8。合并检查起止时间、一对一匹配；未匹配、重复/歧义匹配或过大时间差会警告，`--strict` 将其变为失败。不要忽略翻译后时间轴异常。

## 验证

```bash
python -m unittest discover -s tests -v
python -m compileall -q scripts tests
```

从仓库根目录运行；测试不下载 Whisper 模型、不读取浏览器 Cookie。真实下载测试仅在设置 `YOUTUBE_TEST_URL` 时执行，建议使用短视频。安装校验使用 skill-creator 的 `quick_validate.py`；Windows 中文环境设置 `PYTHONUTF8=1`。详细测试范围见 [README](README.md)。
