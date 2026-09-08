# YouTube Translate 1.5.0

可安装的 Codex skill：YouTube 下载 → faster-whisper 源语言转写 → Agent 中文翻译 → ffmpeg 字幕烧录。正常自动触发保持开启，也可显式调用 `$youtube-translate`。不适用于只总结视频或只获取现有字幕。

## 安装

通过 Codex 的 skill-installer 从本仓库根目录安装，skill 名称为 `youtube-translate`。由安装器确认 `$CODEX_HOME/skills`（未设置时为 `~/.codex/skills`）；已有目录应先备份，再定点更新此 skill。不要把 SKILL.md 追加到 AGENTS.md。安装后下一轮对话可用。

源代码开发时，在独立 clone 中修改和测试，再安装验证后的副本；不要从 GitHub 重新下载覆盖尚未提交的修复。

## 依赖

```bash
pip install -U "yt-dlp[default]"
pip install faster-whisper
python scripts/check_deps.py
```

另需 ffmpeg（带 libass/subtitles）及 ffprobe。Deno 为推荐 EJS 运行时，Node/QuickJS 也可用；`check_deps.py --js-runtime node` 检查替代方案。检查器验证运行时可执行，不代替官方版本兼容性检查；独立 yt-dlp 二进制内置 EJS，pip 版须安装 default 依赖组。`--install` 显式升级上述两个 pip 包，不安装模型、系统软件或 PO Token provider。

Deno 不会单独生成 PO Token，缺少 Deno 也不等于所有视频必然 403。运行时版本、认证与 PO Token 排障统一见 [references/troubleshooting.md](references/troubleshooting.md)。

## 使用

```bash
python scripts/download_and_transcribe.py "https://www.youtube.com/watch?v=VIDEO_ID" ./outputs/video --quality 1080p --language en
# Agent 按 references/translation_guide.md 将 en.srt 翻译为 zh.srt
python scripts/srt_utils.py bilingual ./outputs/video/en.srt ./outputs/video/zh.srt ./outputs/video/bilingual.srt --strict --time-threshold 0.1
python scripts/burn_subtitles.py ./outputs/video/video.mp4 --dual ./outputs/video/en.srt ./outputs/video/zh.srt -o ./outputs/video/video_dual.mp4
```

输出目录默认 `./outputs/youtube-translate`，可通过位置参数指定。下载/转写发布 `video.mp4`、`audio.wav`、`<lang>.srt`、`metadata.json`；Agent 生成翻译文件，烧录生成最终视频。全程默认不覆盖；使用 `--overwrite` 明确替换。过程日志在 stderr，下载和烧录的最终结果为 stdout JSON。ffmpeg 需要重新编码视频。

| CLI | 参数与行为 |
|---|---|
| download_and_transcribe.py | `URL [OUTPUT_DIR]`；`--quality best/1080p/720p/480p`；`--model base`；`--language en/auto/语言代码`；`--device auto/cpu/cuda`；`--proxy`；`--overwrite` |
| 下载认证 | 互斥 `--cookies FILE` / `--cookies-from-browser BROWSER`，仅按用户明确授权使用；`--extractor-args VALUE` 不经 shell 拼接；不加载 yt-dlp 配置文件 |
| JS runtime | `--js-runtime deno/node/quickjs/bun` 与可选 `--js-runtime-path PATH`；旧 `--deno-path PATH` 兼容；Bun 已弃用 |
| burn_subtitles.py | `VIDEO SRT [OUTPUT]`，可用 `-o OUTPUT`；`--bilingual`；或 `VIDEO --dual EN ZH -o OUTPUT`，dual 拒绝多余位置参数 |
| 字体/排版 | 自动检测 CJK 字体，失败 Arial；字号与边距按高度缩放（1080p：单语 24、双语/dual 18，边距 28；最小 12/20），可用 `--font`、`--font-size`、`--margin-v` 覆盖 |
| 样式/编码 | `--style outline/box`；`--position bottom/top/center`（dual center 使用 bottom）；`--encoder auto/libx264/nvenc`；`--crf 0..51`（NVENC 为 CQ）；`--preset medium` 等 x264 预设，NVENC 映射 p1–p7 |
| srt_utils.py | `parse FILE`；`bilingual PRIMARY SECONDARY OUTPUT [--strict] [--time-threshold SECONDS] [--overwrite]`；默认容差 2 秒，同时检查起止点及一对一匹配 |

完整决策约束和选项范围见 [SKILL.md](SKILL.md)，每个 CLI 的 `--help` 可直接运行。支持中文、空格、英文单引号、逗号、分号路径。UTF-16 仅支持带 BOM；UTF-8 支持 BOM/CRLF/多行；写出统一 UTF-8。

## 测试

```bash
python -m unittest discover -s tests -v
python -m compileall -q scripts tests
```

默认使用标准库 unittest、mock 和几秒合成视频，覆盖真实单语/bilingual/dual 烧录及可见像素、特殊路径、自定义输出、覆盖保护、错误 JSON、敏感日志、认证命令和 SRT 时间轴。未安装 ffmpeg/ffprobe 时媒体集成测试会明确跳过。无需 Whisper 模型或大型测试依赖。

可选下载测试：设置 `YOUTUBE_TEST_URL` 为短 YouTube 视频链接后运行同一测试命令；不读取 Cookie，不加载模型。遇到反机器人登录要求时验证建议并标记受控外部限制（skip），其他下载异常仍报告失败。

使用 skill-creator 自带 `quick_validate.py SKILL_DIRECTORY` 校验元数据，Windows 请设置 `PYTHONUTF8=1`；该校验器依赖 PyYAML，运行时脚本不依赖它。

## 限制

YouTube 认证/IP/地区限制、格式变化或 PO Token 要求不能由本 skill 保证消除。首次实际转写需联网获取指定 Whisper 模型；GPU 运行库、中文字体和 ffmpeg 编码器取决于本机环境。dual 使用固定行距，多行/很长字幕应检查显示效果。文件逐个发布，磁盘写入错误可能导致部分新产物已发布，应检查 JSON stage 和输出目录后处理。
