# 下载认证与 EJS 排障

官方依据（核对日期 2026-09-08）：

- [yt-dlp EJS](https://github.com/yt-dlp/yt-dlp/wiki/EJS)
- [yt-dlp PO Token Guide](https://github.com/yt-dlp/yt-dlp/wiki/PO%20Token%20Guide)

## EJS 和 PO Token

EJS 用外部 JavaScript 运行时执行 challenge solver。Deno 为官方推荐且默认启用；Node、QuickJS 需要显式选择。Bun 已弃用，版本范围见官方页面。pip 使用 `pip install -U "yt-dlp[default]"` 同步安装兼容的 EJS 脚本；官方独立发行包已内置脚本。仅找到运行时不代表版本和 EJS 依赖一定兼容。

PO Token 用于部分 YouTube 客户端/请求的来源证明，和 EJS challenge 是相关但不同的机制。Deno 本身不是 PO Token provider。403 有多种原因，不能仅据此认定缺少 Deno 或 Token。官方指南推荐 provider，但其列出的第三方插件不属于 yt-dlp 官方；需要时说明插件及运行服务、由用户决定，禁止静默安装。

## 按错误采取下一步

| 诊断 | 处理 |
|---|---|
| `Sign in to confirm you’re not a bot` | 停止自动尝试。向用户说明认证限制，可在明确授权后用 `--cookies FILE` 或 `--cookies-from-browser BROWSER`，不自动登录或读取 Cookie |
| HTTP 403 | 保留上下文，检查 yt-dlp 版本、代理、客户端以及是否同时报告 EJS/Token 问题；不要承诺换编码或安装 Deno 就能解决 |
| PO Token missing | 阅读官方 PO Token Guide；经用户决定后配置 provider，或用 `--extractor-args VALUE` 传用户授权参数。勿在日志或对话中复述 Token |
| JavaScript runtime/EJS missing | 更新 default 依赖组，配置官方支持的运行时及路径；`--js-runtime node --js-runtime-path PATH` 可选其他运行时 |
| 输出已存在 | 改用新目录；仅用户要求替换时加 `--overwrite`。无需手工删除旧 `.part`，本次下载使用隔离目录 |

yt-dlp stderr/stdout 合流为实时脱敏过程日志，最终 stdout 是 JSON。失败消息保留有用错误尾部及分类建议，退出码非零。配置文件被禁用，因此自定义代理、运行时和认证要显式传参。默认每类 yt-dlp 重试最多 2 次，没有身份切换或无限外层重试。

Cookie 文件路径和浏览器参数不打印，代理用户名/密码和传入的 Token 脱敏；不要使用外部 shell 命令回显完整敏感参数。原始 yt-dlp info JSON 仅在临时目录读取，不作为交付文件保留，避免泄露签名媒体 URL。


## Windows 交接权限与分阶段恢复

曾有另一 AI 报告普通 Lenovo 用户无法读取先前会话的 video.mp4、audio.wav、en.srt、metadata.json，并怀疑 ACL。该报告仅是线索，不能据此确认根因，也不是提权授权。

旧 publish() 硬链接复用同一个文件对象；os.replace 直接移动临时文件对象，不能据此保证继承交付目录的安全描述符。新实现用目标目录中新建的随机同级文件复制字节（不使用 copy2/安全描述符复制），flush/fsync、SHA-256 比对后发布；Windows 无覆盖使用 rename 的“目标已存在即失败”语义，显式覆盖使用 replace。复制或提交前失败保留旧文件，删除本次临时副本；单文件提交原子，整个目录并非事务。

目标目录本身受限时，新文件仍可能受限。下载前目录读写检查、交付后完整读取哈希、SRT 严格解析、ffprobe 只能证明当前进程访问成功；不能证明普通用户或另一个会话成功。

权限失败时记录具体路径和阶段，只读诊断可用 `whoami`、`icacls "具体文件"`、`icacls "父目录"`、PowerShell `Get-Acl -LiteralPath "具体文件"`。让预期普通用户在其现有会话用文件读取/SRT 解析/ffprobe 再测，并记录执行身份。没有这个会话就报告跨会话未验证。不要默认 UAC 提权、takeown、递归重置 ACL 或授予 Everyone 全权限，不应循环重复同一失败操作。

同一 URL 和参数重试时 stages.json 核对每阶段文件哈希；下载、音频、识别、翻译、待校对各自记录完成。下载已验证保存后，转写失败不会删除视频。参数不符不复用；残缺/变动产物明确报错，旧文件默认保护，选择新目录或仅用户明确要求时 --overwrite。缺少状态文件的旧产物不会冒充本次下载，可用经过验证的本地视频和字幕进入 review_workflow.py preview/burn，无须网络。权限错误不会触发自动重新下载大视频。若状态保存失败而已发布视频存在，保留视频，先诊断目录/状态，不删视频重跑下载。


发布策略的依据：[Microsoft 文件安全与访问权限](https://learn.microsoft.com/en-us/windows/win32/fileio/file-security-and-access-rights)说明新建文件默认 ACL 继承父目录；[硬链接说明](https://learn.microsoft.com/en-us/windows/win32/fileio/hard-links-and-junctions)说明多个路径可指向同一个文件；[移动不重新计算继承权限](https://devblogs.microsoft.com/oldnewthing/20060824-16/?p=29973)说明直接移动不能保证改用新父目录的权限。它们支持修改发布机制，但不能证实上述历史访问失败的唯一根因。
