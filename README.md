# YouTube Translate 1.9.3

可安装的 Codex skill：在 work 下下载及转写 → 本地 Hy-MT3-7B Q4_K_M 初译 → Agent 全文校对 → 严格校验 → 只交付 bilingual.reviewed.srt → 保留 work 中的原视频及校对材料供后续复核或烧录。校对范围和疑点在回复中简述，不默认交付单语文件、报告或视频。无需默认外部二次校对；用户明确要求烧录后才预览并编码。正常自动触发保持开启，也可显式调用 `$youtube-translate`。不适用于只总结视频。

## 安装

通过 Codex 的 skill-installer 从本仓库根目录安装，skill 名称为 `youtube-translate`。由安装器确认 `$CODEX_HOME/skills`（未设置时为 `~/.codex/skills`）；已有目录应先备份，再定点更新此 skill。不要把 SKILL.md 追加到 AGENTS.md。安装后下一轮对话可用。

源代码开发时，在独立 clone 中修改和测试，再安装验证后的副本；不要从 GitHub 重新下载覆盖尚未提交的修复。

## 依赖

```bash
pip install -U "yt-dlp[default]"
pip install faster-whisper
python scripts/check_deps.py
# 仅在需要识别时：python scripts/check_deps.py --require-asr
```

另需 ffmpeg（带 libass/subtitles）及 ffprobe。ASR 使用 `asr_runtime.json` 中的实际 Python；CUDA 识别前运行 `asr_preflight.py`，不能凭 NVENC 成功判断 ASR 可用。Deno 为推荐 EJS 运行时，Node/QuickJS 也可用；`check_deps.py --js-runtime node` 检查替代方案。检查器验证运行时可执行，不代替官方版本兼容性检查；独立 yt-dlp 二进制内置 EJS，pip 版须安装 default 依赖组。`--install` 显式升级上述两个 pip 包，不安装模型、系统软件或 PO Token provider。

Deno 不会单独生成 PO Token，缺少 Deno 也不等于所有视频必然 403。运行时版本、认证与 PO Token 排障统一见 [references/troubleshooting.md](references/troubleshooting.md)。

## 使用

```bash
python scripts/download_and_transcribe.py "https://www.youtube.com/watch?v=VIDEO_ID" ./work/youtube-translate-VIDEO_ID --quality 1080p --language en
pwsh -File scripts/local_model.ps1 -Action start
python -X utf8 scripts/translate_srt.py ./work/youtube-translate-VIDEO_ID/en.srt ./work/youtube-translate-VIDEO_ID/zh.srt --source-language en
# Agent 在该任务目录阅读全文校对，暂存初稿、配对校对稿和 review_report.json。
python scripts/review_workflow.py deliver ./work/youtube-translate-VIDEO_ID/en.reviewed.srt ./work/youtube-translate-VIDEO_ID/zh.reviewed.srt ./outputs/youtube-translate --reviewed --reviewer agent --review-report ./work/youtube-translate-VIDEO_ID/review_report.json --original-source ./work/youtube-translate-VIDEO_ID/en.srt --original-chinese ./work/youtube-translate-VIDEO_ID/zh.srt --origin platform --video ./work/youtube-translate-VIDEO_ID/video.mp4
# 成功后发布双语字幕，同时保留任务目录供后续复核/烧录；失败也保留以便续跑。origin 按 metadata.json 选择。
```

最终输出目录默认 `./outputs/youtube-translate`，只发布完整 `bilingual.reviewed.srt`（中文在上、源语言在下）。下载、音频、单语初稿及校对稿、缓存、元数据、状态和报告都放在当前工作区独立的 work 任务目录；字幕交付后继续保留；成片通过验证并成功发布，或用户明确结束媒体任务/要求清理后，才可清理。失败保留。用户提供的原文件、模型和运行时不删除。`--keep-intermediates` 只控制是否额外交付单语稿及报告；保留 work 无需该参数。字幕交付默认不传清理参数，回复同时给出保留的原视频路径。全程默认不覆盖；使用 `--overwrite` 明确替换。过程日志在 stderr，最终 JSON 返回校对范围与疑点摘要，不把整份字幕输出到聊天。

本机模型存储在 `D:/agentdata/models/Hy-MT3-7B-Q4_K_M`，便携 llama.cpp 在 `D:/agentdata/runtimes/llama.cpp`，服务状态及日志在其 `state/hy-mt3-7b-q4-k-m` 子目录。根目录 `local_model.json` 记录服务配置；`local_model.ps1 -Action start/status/stop` 启停或查看服务。仅监听 localhost，默认翻译端点 `http://127.0.0.1:18080/v1`、模型 alias `hy-mt3-7b-q4-k-m`，不会消耗云端翻译额度。Agent 全文校对仍会使用 Codex 额度，节省比例需按真实使用评估。

| CLI | 参数与行为 |
|---|---|
| download_and_transcribe.py | `URL [OUTPUT_DIR]`；默认 `--quality 1080p`；模型默认 `large-v3-turbo`（已部署固定路径）；`--model-dir`；`--language en/auto/语言代码`；默认 `--device cuda`，失败停止；`--proxy`；`--overwrite` |
| download_video.py | `URL WORK_JOB --quality 1080p`；只下载／续用视频并检查实际尺寸，不运行识别或字幕步骤 |
| asr_preflight.py | 默认检查 GPU 库；`--probe-model CACHED_MODEL --model-dir CACHE` 做合成静音运算检查，不下载模型，不识别用户视频 |
| media_quality.py | `check VIDEO`／`verify ORIGINAL RENDER`／`publish ORIGINAL RENDER FINAL`；默认 1080p 源门、原生尺寸保持、全片时长及音轨检查；publish 校验哈希并可清理单个任务目录 |
| 下载认证 | 互斥 `--cookies FILE` / `--cookies-from-browser BROWSER`，仅按用户明确授权使用；`--extractor-args VALUE` 不经 shell 拼接；不加载 yt-dlp 配置文件 |
| JS runtime | `--js-runtime deno/node/quickjs/bun` 与可选 `--js-runtime-path PATH`；旧 `--deno-path PATH` 兼容；Bun 已弃用 |
| translate_srt.py | `SOURCE OUTPUT`；`--base-url`；`--model`；`--model-revision SHA256`；`--source-language en`；`--batch-size 8`；`--context-size 2`；`--glossary JSON`；`--cache FILE`；`--overwrite`。缓存默认 `OUTPUT.with_suffix('.translation-cache.json')`，每批保存，时间轴由脚本复制 |
| review_workflow.py deliver | `--reviewed --reviewer agent --review-report JSON --original-source FILE --original-chinese FILE` 默认只发布双语 SRT；`--cleanup-work-dir` 仅在用户明确结束媒体任务/要求清理时用于清理工作区 work 下的单个任务目录；`--keep-intermediates` 按用户要求交付单语稿及报告；普通 deliver 仅用于可选外部校对 |
| review_workflow.py preview/burn | `BILINGUAL OUTPUT_DIR --bilingual-input --video VIDEO --reviewed --quality 1080p` 直接复用最终双语并检查实际清晰度／成片；也支持原 `SOURCE ZH OUTPUT_DIR` 配对模式；预览和烧录使用同一目录，burn 需要实际目视验收后的 `--preview-checked` |
| burn_subtitles.py | `VIDEO SRT [OUTPUT]`，可用 `-o OUTPUT`；`--bilingual`；或 `VIDEO --dual EN ZH -o OUTPUT`，dual 拒绝多余位置参数 |
| 字体/排版 | 自动检测 CJK 字体，缺失时报错；字号与边距按高度缩放（1080p：单语 24、双语/dual 18，边距 28；最小 12/20），可用 `--font`、`--font-size`、`--margin-v` 覆盖 |
| 样式/编码 | `--style outline/box`；`--position bottom/top/center`（dual 也支持 center）；`--encoder auto/libx264/nvenc`；`--crf 0..51`（NVENC 为 CQ）；`--preset medium` 等 x264 预设，NVENC 映射 p1–p7 |
| srt_utils.py | `parse FILE`；`bilingual SOURCE ZH OUTPUT [--strict] [--time-threshold SECONDS] [--overwrite]`；默认中文在上，可用 --order source-first；默认容差 2 秒，交付入口强制逐条时间轴完全一致 |

完整决策约束和选项范围见 [SKILL.md](SKILL.md)；分路线执行、明确命令、失败处理及交付门见 [references/execution_workflow.md](references/execution_workflow.md)，每个 CLI 的 `--help` 可直接运行。支持中文、空格、英文单引号、逗号、分号路径。UTF-16 仅支持带 BOM；UTF-8 支持 BOM/CRLF/多行；写出统一 UTF-8。

## 测试

```bash
python -m unittest discover -s tests -v
python -m compileall -q scripts tests
```

默认使用标准库 unittest、mock 和几秒合成视频，覆盖真实单语/bilingual/dual 烧录及可见像素、特殊路径、自定义输出、覆盖保护、错误 JSON、敏感日志、认证命令和 SRT 时间轴。未安装 ffmpeg/ffprobe 时媒体集成测试会明确跳过。无需 Whisper 模型或大型测试依赖。

可选下载测试：设置 `YOUTUBE_TEST_URL` 为短 YouTube 视频链接后运行同一测试命令；不读取 Cookie，不加载模型。遇到反机器人登录要求时验证建议并标记受控外部限制（skip），其他下载异常仍报告失败。

使用 skill-creator 自带 `quick_validate.py SKILL_DIRECTORY` 校验元数据，Windows 请设置 `PYTHONUTF8=1`；该校验器依赖 PyYAML，运行时脚本不依赖它。

## 限制

YouTube 认证/IP/地区限制、格式变化或 PO Token 要求不能由本 skill 保证消除。首次实际转写需联网获取指定 Whisper 模型；GPU 运行库、中文字体和 ffmpeg 编码器取决于本机环境。dual 使用同一字幕块自动换行，多行/很长字幕仍须目视检查字号和遮挡。文件逐个发布，磁盘写入错误可能导致部分新产物已发布，应检查 JSON stage 和输出目录后处理。

## 恢复、校对与本地烧录

`stages.json` 用来源、相关参数及文件 SHA-256 判定复用，转写失败不会清掉已发布视频；下载前验证目录读写。已有可用字幕传 `--source-srt FILE --subtitle-origin platform`，不加载 Whisper；指定语言的平台字幕优先，无轨道才转写。未知语言 auto 需先确定语言以获取平台轨道，或使用识别。未登记旧文件、不同来源或残缺结果不会自动复用。权限失败停止，不自动重新下载大视频。

Agent 逐条阅读全文中外文字幕，直接修订问题后记录 `review_report.json`：`reviewer: "agent"`、`scope: "full"`、实际 `reviewed_entries`、是否真实听原声的 `audio_checked` 布尔值，以及 `changes`、`uncertainties`、`limitations` 数组。报告中的修改按序号写前后文本和原因；仅文本校对须写未核实原声/转写漏句。结构检查或抽查不能冒充全文语义校对。完整 schema 和示例见 [翻译规范](references/translation_guide.md)。交付写清实际完成的范围和疑点，本阶段未烧录；用户明确要求即可继续，无需外部二次校对。非英语把 en 换成实际语言；中文源文用 zh.source，译文用 zh。

用户选择外部校对时，不带 `--reviewed` 的 `deliver SOURCE ZH JOB_DIR/external-review` 在任务目录准备三版初稿和 `review_prompt.txt`，等待校对时不清理。最终字幕交付仍默认只发布双语 SRT，保留中间文件供修订及烧录。

```bash
python scripts/review_workflow.py preview ./outputs/youtube-translate/bilingual.reviewed.srt ./work/youtube-burn-VIDEO_ID --video ./work/youtube-burn-VIDEO_ID/video.mp4 --reviewed --bilingual-input
# 实际检查 preview.mp4；无法目视检查时停止并如实说明，不传下面的确认参数。
python scripts/review_workflow.py burn ./outputs/youtube-translate/bilingual.reviewed.srt ./work/youtube-burn-VIDEO_ID --video ./work/youtube-burn-VIDEO_ID/video.mp4 --reviewed --bilingual-input --preview-checked
```

默认单个双语入口不导入下载/转写模块，不拆分或复制双语字幕，按文件排列使用 `--mode bilingual`。优先复用 work 中保留的原视频；原视频因用户清理等原因缺失时只重新下载视频，不转写或翻译。预览与烧录必须使用同一任务目录读取回执，完成后只发布验证过的成品视频并清理任务目录。用户选择保留配对稿时仍可按原双文件入口重新生成双语并用 dual/single；已有不一致双语不自动覆盖。用户明确跳过校对时使用 `--skip-review`，仍需预览与目视检查。

Windows 发布使用目标目录新建副本及哈希验证，不继承临时源文件的安全描述符；目标目录自身权限仍须适当。不默认提权或重置 ACL。当前进程读取成功不证明普通用户跨会话可读，必须分别说明，诊断见 troubleshooting.md。

已有离线测试覆盖可选外部交接、失败保留视频、复用/损坏拒绝、发布失败保留旧文件、授权/预览门控、本地校对字幕烧录和实际像素布局。内部校对交付测试检查默认仅双语、可选中间稿保留、原稿保护、配对时间轴和实际范围声明；脚本测试不能证明语义校对。Windows 模拟权限异常和真实一次性文件检查分别记录，没有另一普通用户会话时不宣称跨会话已验证。

## 本机 ASR 部署

Python：`D:/agentdata/runtimes/faster-whisper/Scripts/python.exe`。模型：`D:/agentdata/models/Whisper/large-v3-turbo`。CUDA 12 库和 cuDNN 9 在该独立运行时内，由 `asr_runtime.json` 的 `dll_directories` 加载，无需设置全局 PATH。默认 GPU int8_float16；已通过目标模型的 GPU 运算和已知合成英文语音转写检查，测试证据在 `C:/Users/Lenovo/Desktop/test-results/youtube-translate/asr-gpu-20261010/asr_gpu_validation.json`。
