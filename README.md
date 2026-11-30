# 使用浏览器身份

在 Codex 里指定站点，在已经登录该站点的 Chrome 标签页点击扩展并确认操作。网页访问发生在原标签页，同源接口请求也从该标签页发出。Codex 通过本机 Native Messaging 桥接和 SQLite 队列取得操作结果。

## 在 Windows 上安装

需要 Chrome、带 `plugin` 命令的 Codex，以及能通过 `python` 启动的 Python 3.10 或更新版本。运行插件只用 Python 标准库。从本仓库根目录打开 PowerShell，执行以下命令。本机 Codex 桌面版附带的命令是 `codex.exe`。

```powershell
codex.exe plugin marketplace add .
codex.exe plugin add browser-identity@browser-identity-local
.\scripts\install-native-host.ps1
```

1. 在 Chrome 地址栏打开 `chrome://extensions`，开启「开发者模式」，点击「加载已解压的扩展程序」，选择本仓库下的 `plugins/browser-identity/chrome`。将「使用浏览器身份」固定在工具栏，方便从已登录的标签页调用。
2. 在新的 Codex 对话里选择「使用浏览器身份」并描述操作。安装目录和仓库请保留在原位置，本机宿主的启动脚本会引用它们。

## 使用示例

假设你已经在 Chrome 登录了 `portal.example.com`，可以在 Codex 中这样说。

| 对 Codex 说 | 确认后得到的结果 |
| --- | --- |
| 使用浏览器身份，查看 portal.example.com 的会话概况 | 当前页面是否有脚本可见的 Cookie，以及 localStorage、sessionStorage 各有几项 |
| 使用浏览器身份，在 portal.example.com 打开 /orders | 当前标签页导航到订单页，保留该标签页的 sessionStorage |
| 使用浏览器身份，检查 portal.example.com 的 /api/me 返回什么状态码 | 一次同源 GET 的 HTTP 状态码 |
| 使用浏览器身份，统计 portal.example.com 的 /api/orders 有几条记录 | 本次响应中 JSON 数组或 `items` 数组的长度，以及 HTTP 状态码 |

每次请求在队列中有效 5 分钟。在目标标签页点击扩展，核对显示的站点、操作和路径，再点击「允许并执行」或「拒绝」。Codex 可在同一轮对话等待结果，单次等待最长 20 秒。同一个 host 打开多个账号时，请在要使用的账号对应的窗口和标签页执行。来源按协议、域名和端口匹配。

## 登录态与结果

Chrome 会在请求中按自身规则携带 Cookie，包括符合条件的 HttpOnly Cookie。扩展只报告页面能否看到 Cookie，并用存储区的 `length` 读取条目数。存储被禁用时数量可为 `null`。站点是否已经登录，以站点自己的受保护页面或接口行为为准。

使用 Web Storage 中令牌的应用通常由自己的前端构造 Authorization 标头。此类站点可以使用「打开网页」，让站点自己的前端完成认证。插件的 GET 使用浏览器原生认证，只向 Codex 返回状态码或列表数量。原始 Cookie、存储键值、授权标头和接口响应正文均留在浏览器侧。分页接口返回的是本页条目数。

普通站点使用 HTTPS，本地测试可使用 HTTP 回环来源。接口请求遇到重定向会失败，超时为 10 秒；计数最多读取 1 MiB 响应。导航回执表示 Chrome 已发起访问，目标站点可以继续它自己的登录跳转。

## 故障定位

| 现象 | 检查 |
| --- | --- |
| Codex 找不到工具 | 运行 `codex.exe plugin list --marketplace browser-identity-local` 检查插件安装状态；确认 `python --version`，然后在新对话中选择插件。 |
| 扩展提示无法连接本机组件 | 重新运行安装宿主脚本，核对 Chrome 扩展 ID 为 `kkallcifnenhhilainncnomcnlgakdfk`。 |
| 扩展提示切换站点 | 核对地址栏的协议、域名和端口，再从匹配的标签页点击扩展。 |
| 接口返回 401、403 或计数失败 | 先在该标签页确认账号和访问权限。对于需要站点前端附加令牌的接口，打开对应业务页面。计数接口还需要成功返回支持的 JSON 结构。 |

队列保存在当前用户的 `%LOCALAPPDATA%\UseBrowserIdentity\queue.sqlite3`，包含请求 id、来源、路径、状态和有限的结果。过期约一天的记录会在下次访问队列时清理。请求路径应使用普通业务参数，避免放入一次性登录链接。

## 验证与卸载

从仓库根目录运行桥接层回归测试，以及隔离 Codex 配置下的安装和工具发现测试。

```powershell
python -B -m unittest discover -s plugins/browser-identity/bridge -v
python -B tests/codex_install.py
```

浏览器端到端测试使用一次性 Chromium 配置、本地 HTTP 测试站点和临时 Native Messaging 注册。请在正式安装宿主前运行，或使用尚未注册该宿主的 Windows 用户。测试需要 Python Playwright 及其配套 Chromium，可在虚拟环境中执行。

```powershell
python -m pip install playwright
python -m playwright install chromium
python -B tests/browser_e2e.py
```

卸载时，在 Chrome 扩展管理页移除「使用浏览器身份」，再运行以下命令。宿主卸载脚本只清理自己的启动器、清单和注册项，队列位于上级目录。

```powershell
.\scripts\uninstall-native-host.ps1
codex.exe plugin remove browser-identity@browser-identity-local
codex.exe plugin marketplace remove browser-identity-local
```
