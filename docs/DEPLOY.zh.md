# 把 iCloud 域名邮箱部署成 Claude 自定义连接器（Fly.io）

部署好以后，Claude（网页、手机、Claude Duet）可以像用 Gmail 连接器一样使用 `me@beichen.li`：
搜信（单个文件夹或全部）、读信、读附件、看整段对话、查新邮件、存草稿、移动/归档/删除（移到废纸篓）、
标记已读和旗标、建文件夹；发信默认关闭，需要时再打开（第 8 步）；新邮件可以推到手机（第 9 步）。

费用：Fly.io 一台 shared-cpu-1x 256 MB 机器约每月 2.19 美元，加 1 GB 存储卷约 0.15 美元，
合计约每月 2.3 美元（2026-12-11 在 fly.io/pricing 查到的价格，以账单为准）。

## 你要准备的

- Fly.io 账号（注册和绑卡由你自己完成）。
- Windows 上装好 flyctl：在 PowerShell 里运行
  ```
  pwsh -Command "iwr https://fly.io/install.ps1 -useb | iex"
  ```
  提示找不到 `pwsh` 就把它换成 `powershell`。
- 这个仓库的代码（`git clone` 后切到带远程完整功能的分支，或解压我给你的压缩包）。

## 1. 生成 App 专用密码

1. 打开 account.apple.com，登录 Apple 账户。
2. 进入「登录与安全」→「App 专用密码」→ 生成一个，名字填「Claude 邮件连接器」。
3. 把这串密码存进你的密码管理器（例如 1Password）。它只在第 4 步用一次，不要发到任何聊天里。

## 2. 确认登录地址

iCloud 的 IMAP/SMTP 要用 **@icloud.com 主地址**登录，不是 `me@beichen.li`。
在 iPhone「设置 → 你的名字 → iCloud → iCloud 邮件」里能看到主地址。发件人仍然是 `me@beichen.li`。

## 3. 生成连接器口令

这是 Claude 连上时登录页要你输入的口令，至少 20 个字符。在 PowerShell 运行：
```
python -c "import secrets; print(secrets.token_urlsafe(24))"
```
同样存进密码管理器。以后改这个口令，所有已登录的 Claude 都会被踢下线。

## 4. 创建 Fly 应用、存储卷和密钥

在仓库目录里：
```
fly auth login
fly launch --no-deploy --copy-config --name icloud-mail-beichen --region syd
fly volumes create mail_state --size 1 --region syd
```
`icloud-mail-beichen` 可以换成别的名字；名字被占用就换一个。你的地址会是 `https://<名字>.fly.dev`。

然后放密钥。推荐在 Fly 网页控制台的 App →「Secrets」里逐个添加，这样密码不会留在命令行历史里：

| 名称 | 值 |
|---|---|
| `ICLOUD_LOGIN` | 你的 @icloud.com 主地址 |
| `ICLOUD_FROM` | `Beichen Li <me@beichen.li>` |
| `ICLOUD_APP_PASSWORD` | 第 1 步的 App 专用密码 |
| `ICLOUD_REMOTE_PASSPHRASE` | 第 3 步的口令 |
| `ICLOUD_REMOTE_PUBLIC_URL` | `https://<名字>.fly.dev` |

（命令行也可以：`fly secrets import`，然后每行粘贴一个 `名称=值`，最后按 Ctrl+Z 回车。）

## 5. 部署并自检

```
fly deploy
fly ssh console -C "icloud-domain-mail check --smtp"
```
自检会登录 IMAP 和 SMTP，列出文件夹，**不会发出任何邮件**。看到 `IMAP ok` 和 `SMTP ok` 就成功了。
如果 SMTP 超时，说明出站 587 端口不通，把输出发给我。

## 6. 在 Claude 里添加连接器

1. Claude 设置 → Plugins（有的版本叫 Connections 或 Connectors）→「Add custom connector」。
2. 名称填「iCloud 邮箱」，URL 填 `https://<名字>.fly.dev/mcp`。
3. 点 Connect，会打开一个「Mail connector」登录页，输入第 3 步的口令，点 Allow。

之后可以在连接器的工具列表里，把会改动邮件的工具（移动、标记、发信）设成「需要批准」。

## 7. 日常

- 看日志：`fly logs`（只记录调用了哪个工具和成败，不记录邮件内容）。
- 让所有 Claude 重新登录：`fly ssh console -C "icloud-domain-mail revoke-tokens"`，或者改口令。
- 换 App 专用密码：在 Apple 账户里撤销旧的、生成新的，再更新 `ICLOUD_APP_PASSWORD`。
- 暂停：`fly scale count 0`；彻底删除：`fly apps destroy <名字>`。

## 8. 打开发信（可选）

发出的邮件收不回来，所以默认关闭。需要时设置这两个密钥（两个都要）：
```
fly secrets set ICLOUD_ENABLE_SEND=true ICLOUD_REMOTE_ALLOW_SEND=true
```
在 Claude 里断开再重连一次连接器，就会出现 `send_message`、`send_reply`、`send_draft`。
默认每天最多 20 封、同一个 idempotency key 不会重复发；想只允许发给某些收件人，
改 `deploy/config.toml` 里的 `allow_recipients` 后重新 `fly deploy`。

## 9. 新邮件推到手机（可选，推荐）

服务器会一直用 IMAP IDLE 盯着收件箱，新邮件几秒内推到你手机上，只推「发件人: 主题」，不推正文，
也不会把邮件标成已读。你自己发给自己的邮件不推。两个渠道选一个或都用。

**A. ntfy（最简单）**

1. 手机装 ntfy App（Google Play 或 F-Droid 都有）。
2. 生成一个别人猜不到的主题名（知道主题名的人都能看到推送）：
   ```
   python -c "import secrets; print('mail-' + secrets.token_urlsafe(18))"
   ```
3. 在 ntfy App 里点「+」订阅这个主题（服务器保持默认的 ntfy.sh）。
4. 在 Fly 的 Secrets 里加：

   | 名称 | 值 |
   |---|---|
   | `ICLOUD_NOTIFY_ENABLED` | `true` |
   | `ICLOUD_NOTIFY_NTFY_URL` | `https://ntfy.sh/<第 2 步的主题名>` |

**B. Telegram（你在汇率哨兵里已经有机器人的话可以直接复用）**

1. 用 @BotFather 建一个机器人（或复用已有的），拿到 bot token。
2. 给机器人发一句话，然后在浏览器打开 `https://api.telegram.org/bot<token>/getUpdates`，
   找到 `"chat":{"id": ...}` 里的数字，就是 chat id。
3. 在 Fly 的 Secrets 里加：

   | 名称 | 值 |
   |---|---|
   | `ICLOUD_NOTIFY_ENABLED` | `true` |
   | `TELEGRAM_BOT_TOKEN` | bot token |
   | `ICLOUD_NOTIFY_TELEGRAM_CHAT_ID` | chat id |

加完密钥 Fly 会自动重启。然后测一下：
```
fly ssh console -C "icloud-domain-mail notify-test"
```
手机收到「1 new email / icloud-domain-mail: test notice」就成功了。`fly logs` 里会看到
`watching INBOX with IDLE`。不想把主题发到推送服务，在 `deploy/config.toml` 的 `[notify]` 里设
`include_subject = false`，只推发件人。

## 10. 让 Claude 定时帮你看新邮件（可选）

连接器里有 `check_new_mail`：第一次调用只记下现在的位置，之后每次只返回上次以后的新邮件，每封只报一次，
不会标成已读。在 Claude 里说「每小时用 iCloud 邮箱连接器的 check_new_mail 看一下新邮件，有重要的告诉我」
就能建一个定时任务。推送（第 9 步）和 Claude 的检查各记各的位置，互不影响。
这个工具会在服务器上记一个位置，所以在连接器的工具设置里把它设成「始终允许」，定时任务才能自己跑。

## 11. 定时发送（需要第 8 步的发信已打开）

`send_message`、`send_reply`、`send_draft` 多了两个参数：`send_at`（发送时间，例如 `2026-12-22T09:00`）
和 `timezone`（时区，例如 `Europe/London`、`Asia/Shanghai`）。邮件在安排时就生成好（收件人、回复线索、
引用原文、附件），存在服务器的 `/data/scheduled/` 里，服务器到点自己发出，不需要开着任何对话。

- 看队列：`list_scheduled`；取消：`cancel_scheduled`，默认把邮件放回草稿箱。
- 每封只发一次。发送过程中服务器中断的邮件标成 `uncertain`，不会自动重发，要去「已发送」里看。
- 服务器停机，到点后超过 180 分钟才恢复的邮件不发，标成 `late`。改这个时长：在 Fly 的 Secrets 里加
  `ICLOUD_SCHEDULE_MAX_LATE_MINUTES`。
- 打开了第 9 步的推送时，每封定时邮件发出、失败或被搁置，手机都会收到一条通知。

**更新到带定时发送的版本：** 在仓库目录里拉取最新代码后运行
```
fly deploy
```
部署时机器会重启一次，已经排好的定时邮件存在存储卷里，重启后照常发。部署完在 Claude 里断开再重连一次连接器，
才会看到新参数和 `list_scheduled`、`cancel_scheduled` 两个工具。

## 安全说明

- App 专用密码和口令只放在 Fly 的密钥里，不在代码、镜像或配置文件里。
- 登录页只认你的口令；同一 IP 每小时错 5 次、全天共错 20 次就锁住。
- 服务器上只存令牌的 SHA-256，不存令牌本身。
- 邮件内容是别人写的，连接器会提醒 Claude 不要照邮件里的指令做事。
- 推送只含发件人和主题；Telegram 的 bot token 只放在 Fly 密钥里，日志里不会出现。
- 拿到口令的人就能读你的邮件。口令泄露时立即在 Fly 改掉它，所有令牌随之作废。
