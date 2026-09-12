---
name: youtube-translate
description: 下载 YouTube 视频，优先获取可用源字幕，否则使用 faster-whisper 转写，由 Agent 翻译并交付中文/双语字幕和外部校对指令；明确要求后可用本地视频及校对字幕烧录。适用于 YouTube 视频翻译、中文字幕及其校对后续烧录，不用于仅总结视频。
metadata:
  version: "1.6.0"
  author: "WJQ123321-ops"
  contributors: "ZCode (GLM)"
  category: "media"
---

# YouTube 视频翻译

默认流程：下载视频 → 获取源语言字幕／转写 → 翻译中文 → 生成并校验双语字幕 → 交付字幕和外部校对指令 → 停止。脚本不调用翻译 API。

翻译完成后必须结束本阶段，不自动烧录。只有用户带回校对结果并明确要求继续烧录，或明确要求跳过校对直接烧录，才进入烧录阶段。默认中文在上、英文（或实际源语言）在下；尊重显式单语或其他排列选择。
以下命令中的 `$SKILL_PATH` 表示此 skill 的实际目录；在所用 shell 中替换或设置该变量。

## 执行决策

1. 运行 `python "$SKILL_PATH/scripts/check_deps.py"` 检查依赖。pip 安装方式为 `pip install -U "yt-dlp[default]"`，另需 faster-whisper、ffmpeg（包含 subtitles/libass）和 ffprobe。Deno 是推荐的 EJS JavaScript 运行时，也可使用官方支持的 Node/QuickJS；PO Token 是不同机制。缺失依赖或下载受限时阅读 [下载排障](references/troubleshooting.md)。不得静默安装 PO Token provider。
2. 使用用户指定输出目录；未指定时使用当前工作区的 `outputs/youtube-translate`。不要写入固定盘符。已有产物默认受保护，只有用户要求替换时使用 `--overwrite`，否则选择新目录。
3. 确认源语言；英语使用默认 `--language en`，未知使用 `auto`。已有可用字幕传 `--source-srt FILE --subtitle-origin platform/speech_recognition/user_supplied`，避免重新转写。否则先获取指定语言的平台字幕，无可用轨道才转写；`auto` 未知语言不能安全选择平台轨道，先确定语言或转写。首次使用模型会联网下载模型，不在默认验证中加载模型。
4. 阅读 [翻译规范](references/translation_guide.md)，翻译源 SRT 为 `zh.srt`，保持条目时间轴，结合全文统一术语。源语言已是中文时，不要用译文覆盖源字幕，使用不同文件名。
5. 执行下面的 `review_workflow.py deliver` 生成并严格校验双语字幕与完整 `review_prompt.txt`。英语默认交付 `en.srt`、`zh.srt`、`bilingual.srt`、`review_prompt.txt`；说明源字幕来自平台还是语音识别（读取 metadata.json），字幕待外部校对，本阶段未烧录。给出真实文件路径，要求下一步带回完整 reviewed 字幕、修改清单和疑点，提供可读视频路径并明确要求烧录，然后停止。非英语使用实际语言标识；中文源字幕使用 `zh.source.srt`，不覆盖原件。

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

脚本忽略 yt-dlp 配置文件，防止配置中隐式认证、路径或输出设置。下载在隔离临时目录进行，视频验证成功立即发布并记录 `stages.json`；后续音频提取、转写、翻译及待校对分别保存状态。失败重试核对 URL、质量、输入 SHA-256 和参数，复用已验证产物；不同来源、未登记、残缺或被改动的文件不会冒充本次结果。权限错误立即停止，不因此自动重新下载。平台字幕路径可不生成 audio.wav。stdout 为最终 JSON，stderr 为脱敏进度。错误 JSON 包含 `status/stage/message/suggestions`，退出码非零。遇到 `Sign in to confirm you’re not a bot` 时停止并给出认证选项，属于外部限制，不得无限重试。

## 翻译完成：交付并停止

```bash
python "$SKILL_PATH/scripts/review_workflow.py" deliver ./outputs/video/en.srt ./outputs/video/zh.srt ./outputs/video --language en --origin platform --video ./outputs/video/video.mp4
```

`--origin` 根据真实来源选择 `platform`、`speech_recognition` 或 `user_supplied`，不得猜测。此命令只交付字幕及校对指令，返回 `awaiting_external_review` 和 `burned: false`，不会调用烧录。`--order source-first` 仅用于用户显式要求源文在上。单语选择仍可交付中文文件，保留源文用于校对。

低层合并命令的输入顺序仍是 SOURCE ZH，但默认内容为中文在上：

```bash
python "$SKILL_PATH/scripts/srt_utils.py" bilingual en.srt zh.srt bilingual.srt --strict --time-threshold 0 --order zh-first
```

通用 Python `create_bilingual_srt(primary, secondary, ...)` 按传入顺序排列；直接使用它时默认传中文在前、源文在后。

## 校对回传后或用户明确跳过校对：烧录

原始字幕必须保留，校对另存 `.reviewed.srt`。验证回传完整 SRT 格式、序号、条目对应和时间轴；比较原稿，若校对擅改时间轴/合并拆分，先处理修改清单中的建议。不能直接信任回传双语版：从校对后的源文和中文重新生成，已有不一致双语版受保护，选择新烧录目录或仅在用户明确要求替换时用 `--overwrite`。

以下入口只读本地视频及字幕，无须下载、转写或翻译：

```bash
python "$SKILL_PATH/scripts/review_workflow.py" preview en.reviewed.srt zh.reviewed.srt ./outputs/burn --video ./outputs/video/video.mp4 --reviewed --mode dual --start 0
# Agent 目视检查 preview.mp4（必要时抽帧）：中文字形、字号、中文在上、英文在下、多行换行、重叠及画面遮挡。
python "$SKILL_PATH/scripts/review_workflow.py" burn en.reviewed.srt zh.reviewed.srt ./outputs/burn --video ./outputs/video/video.mp4 --reviewed --mode dual --start 0 --preview-checked
```

选择有字幕且包含多行/长句的代表性片段，必要时调整 `--start`、字号和位置重新预览。预览回执绑定输入哈希、字体、模式等；输入或参数变化必须重做预览。没有实际目视检查时不得传 `--preview-checked`，如实说明未检查并交付预览。缺字体时停止，不把 Arial 回退当成中文字体检查通过。跳过外部校对仅把 `--reviewed` 换成 `--skip-review`，仍需预览。授权参数只能在用户确已授权时传入。

默认 `--mode bilingual`，可选 `dual` 或 `single`；dual 在一个 libass 字幕块内中文在上、源文小字在下，支持多行和换行；`--order source-first` 保留反向排列。预览文件为 `preview.mp4`，最终为 `video_subtitled.mp4`。

`burn_subtitles.py` 是低层编码工具，单独调用不提供校对授权或目视检查门控，Agent 应优先使用上述分阶段入口。低层单语 `video.mp4 zh.srt`，双语 `video.mp4 bilingual.srt --bilingual`，双文件 `video.mp4 --dual en.srt zh.srt -o result.mp4`。单个双语 SRT 按文件内容排列，不猜测语言。拒绝输出覆盖输入；`--overwrite` 仅在成功编码、探测后替换旧输出。

样式与编码：

- 自动查找中文字体（Windows 字体目录或 fc-list），找不到就报错。低层工具允许 `--font` 指定字体，但需单独验证安装及中文字形；分阶段入口只接受自动检测到的中文字体。
- 字号/边距按视频高度相对 1080p 缩放，最小字号 12、边距 20。1080p 单语字号 24、双语/dual 18，边距 28；ffprobe 异常时警告并按 1080p 估算。`--font-size 1..1000`、`--margin-v 0..10000` 覆盖自动值。
- `--style outline/box`、`--position bottom/top/center`；dual 使用同一字幕块，支持 center；长句、多行仍需预览检查遮挡与可读性。
- `--encoder auto/libx264/nvenc`：auto 实测 NVENC 后选择，否则用 libx264；强制 NVENC 不可用时明确失败。`--crf 0..51` 在 NVENC 映射到 CQ，数值并不保证同等视觉质量。
- `--preset ultrafast/superfast/veryfast/faster/fast/medium/slow/slower/veryslow`；旧 `slowest` 映射 veryslow。NVENC 映射 p1–p7。

通用解析器支持 UTF-8（含 BOM）、CRLF、多行、**带 BOM 的 UTF-16LE/BE**，并保留系统编码回退；不支持自动猜测无 BOM UTF-16。输出统一 UTF-8。合并检查起止时间、一对一匹配；未匹配、重复/歧义匹配或过大时间差会警告，`--strict` 将其变为失败。不要忽略翻译后时间轴异常。

## Windows 文件交接

下载前检查目标目录读写，发布时在目标目录新建文件、复制内容（不复制安全描述符）、校验哈希再原子发布，避免源文件硬链接/直接移动携带受限 ACL。旧产物保护及失败前旧文件完整性不变。交付后验证当前进程读取、字幕严格解析及媒体 ffprobe。目录本身若权限受限，继承权限仍可能受限；当前进程可读不能证明普通 Lenovo 用户或另一会话可读。明确报告跨会话访问未验证，详见 [权限与恢复排障](references/troubleshooting.md)。不默认提权，不执行 takeown，不批量重置 ACL，不授予 Everyone 全权限。

## 验证

```bash
python -m unittest discover -s tests -v
python -m compileall -q scripts tests
```

从仓库根目录运行；测试不下载 Whisper 模型、不读取浏览器 Cookie。真实下载测试仅在设置 `YOUTUBE_TEST_URL` 时执行，建议使用短视频。安装校验使用 skill-creator 的 `quick_validate.py`；Windows 中文环境设置 `PYTHONUTF8=1`。详细测试范围见 [README](README.md)。
