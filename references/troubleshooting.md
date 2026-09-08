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
