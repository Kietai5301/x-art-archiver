# X Art Archiver

在 Windows 或 Linux 上本地归档 X（Twitter）画师发布的图片与视频。**实时抓取以 X List 的最新时间线为主要来源**。项目用 `twscrape` 轮询一个或多个 List，从同一条时间线跟踪多位画师，按账号 ID 匹配已启用的追踪对象，并下载时间窗口内的新媒体。

**账号是否为画师需要人工判断。** 可以从某个 X 账号的关注列表导入候选，候选评分只用于排序和筛选。请查看候选账号的主页和近期作品，再决定是否采纳。

## 安装

准备 Python 3.11 或更新的版本。使用 Web 管理界面还需要 Node.js 22.12 或更新的版本及 npm。下面的命令都在项目根目录运行。只用 CLI 时可以跳过 npm 命令。

### Windows PowerShell

```powershell
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install .
Copy-Item .env.example .env
npm.cmd --prefix web ci
```

### Linux

需要系统的 Python 虚拟环境支持。Debian 和 Ubuntu 提供 `python3-venv` 包。

```bash
python3 -m venv .venv
./.venv/bin/python -m pip install .
cp .env.example .env
npm --prefix web ci
```

## 启动 Web 管理界面

在第一个终端设置管理员密码并启动后端。设置密码只在首次使用或重置密码时需要执行。

### Windows PowerShell

```powershell
.\.venv\Scripts\x-art-archiver.exe auth set-password
.\.venv\Scripts\x-art-archiver.exe serve
```

在第二个终端启动前端。

```powershell
npm.cmd --prefix web run dev
```

### Linux

```bash
./.venv/bin/x-art-archiver auth set-password
./.venv/bin/x-art-archiver serve
```

在第二个终端启动前端。

```bash
npm --prefix web run dev
```

打开 [Web 管理界面](http://127.0.0.1:5173)，用刚设置的密码登录。前端通过本机的 8010 端口访问后端。在「账号」中添加有权使用的 X 账号并点击「同步 twscrape」。可以在「图库」中查看下载结果。

## 用 X List 抓取时间线

1. 在 X 上准备一个用于追踪的 List。在 `.env` 中填写 `REALTIME_LIST_ID`，值为 List 链接中 `/i/lists/` 后的数字。若要轮询多个 List，用逗号分隔填写 `REALTIME_LIST_IDS`。如果后端已经启动，改完配置后重启后端。
2. 在「画师」中添加已确认的目标账号，并把它们加入对应的 X List。也可以在「候选画师」中导入关注列表。人工确认账号是画师后，提交加入 List，并在确认 X 上已加入后点击「人工确认已在 List」。需要单独抓取的账号可以选择「采纳为个人抓取」。
3. 按下方的[命令行说明](#使用命令行)运行 `x-art-archiver realtime-list run-once` 扫描一次，或运行 `x-art-archiver realtime-list watch` 持续轮询。

## 使用命令行

下文的 `x-art-archiver` 对应 Windows 的 `.\.venv\Scripts\x-art-archiver.exe` 或 Linux 的 `./.venv/bin/x-art-archiver`。用 `--help` 查看完整命令，用 `--version` 查看当前版本。

纯命令行用户可以从本地 CSV 导入账号。CSV 的必填列为 `username,auth_token,ct0`，可选列为 `proxy,note,enabled`。含真实 Cookie 的 CSV 应保存在仓库外。

```text
x-art-archiver accounts import "/path/to/accounts.csv"
x-art-archiver accounts sync-twscrape
x-art-archiver config validate
x-art-archiver fetch example_artist --limit 30
```

将示例中的 CSV 路径和 `example_artist` 换成实际值。`fetch` 默认只下载图片，可加 `--include-videos` 下载视频。

| 操作 | 命令 |
| --- | --- |
| 添加追踪画师 | `x-art-archiver artists add example_artist` |
| 抓取追踪列表 | `x-art-archiver fetch-watchlist` |
| 抓取单个画师的历史媒体 | `x-art-archiver init-full example_artist --max-pages 5` |
| 执行一次日常增量抓取 | `x-art-archiver schedule run-once` |
| 单次检查 X List | `x-art-archiver realtime-list run-once` |
| 持续轮询 X List | `x-art-archiver realtime-list watch` |
| 重试下载失败项 | `x-art-archiver retry-failed --limit 30` |
| 备份应用数据库 | `x-art-archiver db backup` |

默认账号池保存在 `accounts.db`，应用数据库保存在 `data/app.db`，媒体保存在 `data/downloads/`。更多配置见 [配置示例](.env.example)。

## 版本与升级

项目版本由 [requirements.txt](requirements.txt) 中锁定的 `twscrape` 版本生成。升级时改这一行并重新运行对应系统的安装命令。`pip install .` 会自动安装匹配的 `twscrape`。如果已安装运行中的版本，安装完成后重启后端。发布 Git 标签时，使用 `--version` 输出的版本号。
