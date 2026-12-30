# 🖥️ Bot-Hosting 自动续期与部署巡检（Camoufox 版）

本项目参考 [tserverjs/obsdnhost-camoufox](https://github.com/tserverjs/obsdnhost-camoufox) 编写，使用 Python + [Camoufox](https://camoufox.com)（开源、免费、无需 license key 的反检测 Firefox 浏览器），自动完成 Bot-Hosting.net 的邮箱登录、Cloudflare Turnstile 验证、尝试免费套餐续期（站点拒绝时推送手动续期入口）、部署状态检查与启动，并通过企业微信机器人推送中文美化后的巡检结果。

> ⚠️ **重要：Bot-Hosting.net 官方禁止脚本自动续期**。官方文档 [Renew the Free Plan](https://bot-hosting.net/docs/guides/renew-free-subscription) 明确要求免费套餐续期必须由本人在自己的浏览器里完成，脚本/工具会被拒绝并返回：
>
> `Automatic renewals are not allowed. Renew from your own browser.`（中文：不允许自动续期。请在你自己的浏览器中续期。）
>
> 本项目会按页面流程尝试续期，但**无法绕过该限制**。被拒绝时会在企业微信里推送原因和手动续期入口；免费套餐到期前 48 小时也会推送提醒。想免手动续期只能改用付费套餐。

## ✨ 功能流程

1. 打开 <https://bot-hosting.net/login>，输入邮箱后点击 **Continue with email**；
2. 在 Password 输入框输入密码，处理登录页的 Cloudflare Turnstile，点击 **Sign in** 登录；
3. 登录后进入 Dashboard，检查是否出现免费套餐**宽限期**续期提示，例如：

   ```text
   你的免费套餐需要续期。
   你的部署已停用。请在 12月22日 前续费以重新启动，否则它们将被删除。
   [续期 4 天]
   ```

   - 出现：点击「续期 4 天」打开续期弹窗 → 完成弹窗里的第二个 Turnstile → 再点击弹窗里的「续期 4 天」；若站点返回“不允许自动续期”，脚本会如实报告并推送手动续期入口；
   - 未出现：**继续打开 Billing 页面**（`/dash/billings`），检查免费套餐 plan strip 的续期按钮：
     - 按钮已解锁（文案类似「将你的 Free 套餐延长 4 天」）→ 点击打开续期弹窗，按同样流程续期；
     - 按钮冷却中（文案类似「23:59:59 后可续期」）→ 跳过续期，在报告中显示按钮状态和解锁时间。

   > 免费套餐的续期入口在 **Billing 页**，按钮在到期前 3 天解锁；Dashboard 的续期横幅只在到期后的宽限期才出现，所以不能只看 Dashboard。报告中的「免费续期截止」「续期按钮解锁」来自站点 `subscription` 实时数据，并会按当前时间标注「已解锁 / 约 X 小时后解锁」「续期前/续期后页面提示」。

4. 读取 Dashboard 部署列表（名称、状态、运行时长、备份、内存、CPU、存储等），并调用站点前端同款接口读取实时状态：

   - `GET /api/deployments/{id}/resources`：实时运行状态与资源占用；
   - `/dash/__data.json` / `/dash/deployments/{id}/__data.json`：SvelteKit 页面数据（`lifecycleState` 等）。

   对状态不是「运行中 / 启动中」的部署（尤其是「已停用」），点击服务器名称进入详情页，寻找并点击 **Start / 启动** 按钮：

   - 启动后轮询最新状态；
   - 如果部署处于 `suspended`（已停用），详情页通常不会提供可用的 Start 按钮，需要先续期恢复，脚本会在推送里如实说明。

5. 将服务器状态信息中文美化后，以 **txt 文本** 发送到企业微信机器人（超过单条 2048 字节会自动分片），同时保存：

   ```text
   screenshots/bothosting_result.txt
   screenshots/bothosting_result.json
   ```

   并由 GitHub Actions 作为 Artifact 上传（截图 + txt/json）。录屏（如有）单独上传到 GitHub Release，直接得到 webm 文件，不再打包成 zip。

> 页面语言跟随浏览器 locale（默认 `zh-CN`）。脚本主要依赖 DOM 结构、SvelteKit 数据接口和站点的 `state / lifecycleState` 字段，按钮匹配内置了多语言文案兜底，不依赖某一门语言的固定文字。

## 📁 文件说明

| 文件 | 说明 |
| --- | --- |
| `bothosting-auto.py` | 主脚本：登录、Turnstile、续期、部署巡检、企业微信推送 |
| `.github/workflows/bothosting.yml` | GitHub Actions 工作流（每天北京时间 10:00 + 手动触发） |
| `requirements.txt` | Python 依赖（使用最新 `camoufox[geoip]` 与 `requests`，不固定版本） |
| `setup_secrets.py` | 用 GitHub API 一键写入 Actions Secrets（需 `GITHUB_TOKEN` 与 `pynacl`） |
| `trigger_workflows.py` | 外部 cron / 手动调用 `workflow_dispatch` 触发工作流 |
| `.gitignore` | 忽略截图、录屏、缓存等 |

## 🔐 配置 Secrets

在仓库 **Settings → Secrets and variables → Actions** 添加：

| Secret | 必填 | 说明 |
| --- | --- | --- |
| `BOTHOSTING_USER` | ✅ | Bot-Hosting.net 登录邮箱 |
| `BOTHOSTING_PASS` | ✅ | 登录密码 |
| `WECHAT_WEBHOOK_KEY` | 推荐 | 企业微信机器人 Webhook 的 `key` 参数（不是完整 URL） |
| `GOST_PROXY` | 可选 | GOST 代理（如 `socks5://user:pass@host:port`），不配置则直连 |

可选仓库变量（**Settings → Secrets and variables → Actions → Variables**）：

| Variable | 默认 | 说明 |
| --- | --- | --- |
| `CAMOUFOX_LOCALE` | `zh-CN` | 浏览器语言，如 `zh-CN` / `en-US` |
| `ENABLE_VIDEO` | `true` | 设为 `false` 可关闭录屏，节省时间 |

也可以用脚本批量写入（本机需 `pip install pynacl requests`）：

```bash
export GITHUB_TOKEN=ghp_xxx            # 需要 repo 权限
export BOTHOSTING_USER='you@example.com'
export BOTHOSTING_PASS='your-password'
export WECHAT_WEBHOOK_KEY='xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx'   # 可留空
python setup_secrets.py                # 默认写入 tserverjs/bothosting-camoufox
```

## 🚀 触发方式

- **手动运行**：仓库 **Actions → 🖥️ Bot-Hosting 自动续期与部署巡检（Camoufox）→ Run workflow**
- **定时运行**：默认每天 UTC 02:00（北京时间 10:00）执行一次。
- **外部定时补跑**（解决 GitHub schedule 漂移）：

  ```bash
  export GITHUB_TOKEN=ghp_xxx
  python trigger_workflows.py
  ```

  cron 示例：

  ```cron
  0 10 * * * cd /path/to/bothosting-camoufox && /usr/bin/python3 trigger_workflows.py >> /var/log/bothosting-trigger.log 2>&1
  ```

## 🎬 录屏视频（webm 直链，非 zip）

GitHub Actions 的 **Artifact 下载时一定会被打包成 zip**（即使里面只有一个 `.webm`）。为了能直接拿到/播放 webm，工作流会把录屏作为 **GitHub Release 附件** 上传到固定标签 `recording-latest`：

```text
https://github.com/tserverjs/bothosting-camoufox/releases/download/recording-latest/bothosting-auto.webm
```

- 每次运行都会用本次录屏覆盖这个附件（`--clobber`），链接保持不变；
- 直接下载就是 `.webm`，不是压缩包；
- 运行日志的 **Summary** 页面也会显示本次的直链；
- 截图和结果 txt/json 仍通过 Artifact 上传（它们是文本/图片，zip 影响不大）。

> 上传 Release 需要 `GITHUB_TOKEN` 有写权限。工作流已声明 `permissions: contents: write`。
> 如果运行日志出现 `录屏 Release` 警告，请到仓库 **Settings → Actions → General → Workflow permissions** 确认允许 **Read and write permissions**（或为该仓库的 Actions 授予写权限）。

## 💻 本地运行

```bash
pip install -r requirements.txt
python -m camoufox fetch
# 可选：python -m playwright install-deps firefox
export BOTHOSTING_USER='you@example.com'
export BOTHOSTING_PASS='your-password'
export WECHAT_WEBHOOK_KEY='xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx'   # 可留空
# Linux 可用 HEADLESS=virtual；macOS/Windows 本地没有 Xvfb，默认自动使用 true
# 本地有显示器时可设为 false 观察操作
export HEADLESS=true
python bothosting-auto.py
```

只检查录屏 ffmpeg 是否可用：

```bash
python bothosting-auto.py --check-ffmpeg
```

## 🧩 实现要点

- **登录**：`#email` → 邮箱表单提交按钮（Continue with email）→ `#ea-password` → 登录表单里的 Turnstile → 登录表单的 `button[type=submit]`（Sign in）。成功后站点会跳转到 `/dash`。
- **Turnstile**：登录页和续期弹窗各有一个独立的 Turnstile。脚本通过隐藏 `cf-turnstile-response` input、`window.turnstile.getResponse()` 与 `page.frames` 匹配 `cf-chl-widget-*` frame，自动点击/等待验证通过。
- **续期**：Dashboard 在免费套餐处于宽限期时会渲染续期提示与「续期 4 天」按钮。点击后弹出 `#renew-dialog`；弹窗内再次通过 Turnstile 后点击主按钮，前端实际调用：

  ```http
  POST /api/billing/renew-free
  Content-Type: application/json

  {"turnstileToken": "..."}
  ```

  成功时弹窗关闭；失败时弹窗内显示错误原文，脚本会记录到推送中。
- **部署状态**：
  - 优先使用 `/api/deployments/{id}/resources` 返回的 `state`（`running` / `starting` / `stopping` / `installing` / `stopped`）和页面数据里的 `lifecycleState`（`suspended` 等）；
  - 资源用量、运行时长（毫秒）等也来自该接口；
  - 对非运行中的部署，进入 `/dash/deployments/{id}`，在 `.dep-head .pgroup` 里查找可点击的启动按钮并点击；点击后轮询状态直到变为 `starting` / `running` 或超时。
- **企业微信**：文本消息 content 上限 2048 字节，脚本按 UTF-8 字节数在换行处切分后逐条发送。
- **失败可观测**：关键步骤截图到 `screenshots/`；看门狗在超过 `WATCHDOG_SECONDS` 时强制中止并给企微发送超时告警。

## 🖱️ 真人化输入 / 关于 CDP

Camoufox 基于 **Firefox**，而 **CDP（Chrome DevTools Protocol）只支持 Chromium**，所以不能在 Camoufox 里直接使用 CDP 的 `Input.dispatchMouseEvent`。本项目保持 Camoufox 的前提下，使用 Playwright 的底层鼠标/键盘输入事件模拟真人：

- 邮箱/密码逐字符输入，随机击键间隔与偶发停顿；
- 点击使用随机落点、贝塞尔曲线鼠标轨迹、随机按压时长，并开启 Camoufox `humanize=True`；
- Turnstile 的复选框/组件点击也走真人化点击。

如果必须使用 CDP，就需要把浏览器换成 Chromium（Playwright Chromium/CDP），但这将不再是 Camoufox 方案。

## ⚠️ 注意事项

1. **Cloudflare Turnstile** 与站点风控：Camoufox 会尽量通过验证，但 Cloudflare 策略随时可能调整；如果失败，可在本地有显示器环境（`HEADLESS=false`）观察并调整选择器 / 等待时间。
2. **自动续期会被站点拒绝（官方政策）**：Bot-Hosting.net 官方文档明确说明免费套餐续期必须来自本人的浏览器，脚本自动续期会返回 `RENEW_AUTOMATED`：

   ```text
   Automatic renewals are not allowed. Renew from your own browser.
   不允许自动续期。请在你自己的浏览器中续期。
   ```

   这不是 Camoufox 风控或脚本 bug，无法通过修改代码/浏览器绕过。本项目的处理方式是：推送失败原因、附上手动续期入口 `https://bot-hosting.net/dash/billings`，并在免费套餐到期前 48 小时提前提醒。需要全自动续期只能使用付费套餐。[官方说明](https://bot-hosting.net/docs/guides/renew-free-subscription)
3. **已停用的部署**：站点逻辑里 `lifecycleState === "suspended"` 时电源按钮会被禁用/隐藏；续期成功后通常会由后端自动恢复。脚本仍会按你的要求进入详情页寻找 Start 按钮，找不到时会在推送里说明。
4. 请遵守 Bot-Hosting.net 的服务条款与合理使用限制，不要高频运行或滥用自动化。默认每天一次即可覆盖免费套餐 4 天续期窗口。
5. 页面结构可能随站点更新变化。主要选择器 / 接口集中在 `bothosting-auto.py` 的 `SCRAPE_DASHBOARD_JS`、`find_renew_trigger`、`find_start_button` 中，便于后续维护。
6. **登录 Turnstile 失败会自动重试**：组件报错、出现 `-fr` 失败反馈 frame 或超时时，脚本会清 Cookie、刷新登录页并重试（默认最多 4 次，可通过 `LOGIN_MAX_ATTEMPTS` 调整）。如果仍失败或续期请求失败，脚本在企微通知和结果文件写完后会以非零状态退出，让 GitHub Actions 运行直接显示 failure（截图/录屏步骤仍会执行）。

## 🧪 推送示例

```text
🖥️ Bot-Hosting.net 自动巡检报告
⏰ 检查时间：2026-12-19 10:00:00（北京时间）

📦 账号套餐：free（状态：宽限期（需要续期））
📅 免费续期截止：2026-12-22 10:00（北京时间）
🔄 续期：检测到免费套餐续期提示 → 已点击「续期 4 天」→ ✅ 续期成功
   到期时间：2026-12-18 10:00 → 2026-12-22 10:00

🖥️ 部署状态（共 1 个）：

1. jjboomweb
   类型：Python, jjboom's Workspace
   状态：运行中 🟢
   运行时长：2 天 3 小时
   最近备份：4 天前
   内存：0 MB / 256 MB
   CPU：0% / 15%
   存储：3 MB / 512 MB
   操作：✅ 部署正在运行，状态正常
```
