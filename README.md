# 使用浏览器身份

在 Codex 中粘贴完整的接口 URL，Chrome 扩展会在后台发送 GET，并按浏览器规则携带 Cookie。请求和结果通过本机 Native Messaging 传递。日常调用不需要打开网站、点扩展或操作确认面板。

## 直接发起请求

Chrome 已授予扩展访问目标站点的权限时，可在 Codex 中直接说「使用浏览器身份，统计 portal.example.com 的 /api/orders?state=open 有几条」。各路径及其查询参数共用该站点访问权限。扩展选项页提供添加站点的入口，第一次使用新站点时可在那里授予 Chrome 所需的访问权限。

| Codex 工具调用 | 结果示例 |
| --- | --- |
| `browser_request({"host":"portal.example.com","path":"/api/me","result":"status"})` | `{"status":200}` |
| `browser_request({"url":"https://portal.example.com/api/orders?state=open","result":"count"})` | `{"status":200,"count":3}` |

可以传完整的 `url`，也可以分别传 `host` 和 `path`。URL 中的查询字符串会随请求发送，`#` 后的页面片段会被忽略。

保持当前普通配置的 Chrome 正在运行即可。工具在同一次调用中等待约 12 秒；成功时返回 `state: "completed"` 和结果。如果 Chrome 已领取但仍在执行，可以用返回的 id 查询回执。等待窗口内没有扩展领取的直接请求会过期，恢复连接或后来授权都不会补发它。

## 在 Windows 上安装

需要 Chrome、带 `plugin` 命令的 Codex，以及能通过 `python` 启动的 Python 3.10 或更新版本。运行插件只用 Python 标准库。从本仓库根目录打开 PowerShell，执行以下命令。本机 Codex 桌面版附带的命令是 `codex.exe`。

```powershell
codex.exe plugin marketplace add .
codex.exe plugin add browser-identity@browser-identity-local
.\scripts\install-native-host.ps1
```

1. 在 Chrome 地址栏打开 `chrome://extensions`，开启「开发者模式」，点击「加载已解压的扩展程序」，选择本仓库下的 `plugins/browser-identity/chrome`。可以将「使用浏览器身份」固定到工具栏，或在扩展详情中打开「扩展程序选项」作为独立请求面板。已有面板点击「刷新请求」即可查看队列中的下一项。
2. 在新的 Codex 对话里选择「使用浏览器身份」并描述操作。安装目录和仓库请保留在原位置，本机宿主的启动脚本会引用它们。

升级已安装的副本时，先更新本仓库，再运行 `codex.exe plugin add browser-identity@browser-identity-local`。完整 URL 入参由 Codex 插件 0.3.3 提供，兼容 Chrome 扩展 0.3.2。在新的 Codex 对话中使用 `browser_request` 即可。已有的精确站点权限会自动用于后台 GET。

## 使用示例

假设你已经在 Chrome 登录了 `portal.example.com`，可以在 Codex 中这样说。

| 对 Codex 说 | 确认后得到的结果 |
| --- | --- |
| 使用浏览器身份，检查 portal.example.com 是否保存了 Cookie | Chrome 中适用于该 URL 的 Cookie 和 HttpOnly 数量。站点关闭或离线时也可查询，全程不访问该站点 |
| 使用浏览器身份，查看 portal.example.com 的会话概况 | 适用于目标 URL 的 Cookie 总数和 HttpOnly 数量，以及可读取的 localStorage、sessionStorage 条目数 |
| 使用浏览器身份，在 portal.example.com 打开 /orders | 从目标站点发起时在原标签页导航；从其他页面发起时在新标签页打开订单页 |
| 使用浏览器身份，检查 portal.example.com 的 /api/me 返回什么状态码 | 一次同源 GET 的 HTTP 状态码 |
| 使用浏览器身份，统计 portal.example.com 的 /api/orders 有几条记录 | 本次响应中 JSON 数组或 `items` 数组的长度，以及 HTTP 状态码 |

需要面板确认的手动操作在队列中有效 5 分钟。对需要确认的请求，在扩展的独立面板中核对目标 host、操作和路径。首次访问某站点时按 Chrome 提示授权。也可以从工具栏的扩展弹窗确认。Codex 可在同一轮对话等待结果，单次等待最长 20 秒。后台请求使用当前普通 Chrome 配置的 Cookie 存储。多个标签页各自持有的页面令牌不参与这类请求。Chrome 向扩展授予所选协议和主机名的站点权限，覆盖该主机的端口。每次操作仍校验请求的完整来源（包括端口）。Cookie 自身按域和路径匹配。

## 登录态与结果

Chrome 会先统计当前普通配置中、在已授站点权限下可见且适用于指定 URL 的未分区 Cookie，包含符合域名、路径和协议规则的 HttpOnly Cookie。只给 host 时查询根路径。例如要检查只在 `/api/` 下发送的 Cookie，请说「检查 portal.example.com 的 /api/ 路径的 Cookie 概况」。统计不包含其他 Chrome 配置、无痕会话或第三方分区。仅授权子域时，Chrome 可能隐藏站点实际会携带的父域 Cookie；计数为 0 也不能断定浏览器没有登录。

| 目标站点状态 | localStorage | sessionStorage |
| --- | --- | --- |
| 已在当前或后台标签页打开 | 从匹配来源的页面读取条目数 | 所选标签页的条目数。同一站点的多个标签页可以有不同结果 |
| 已关闭 | 返回 `null`，没有可供读取该来源 localStorage 的页面 | 返回 `null`，关闭的标签页没有可供查询的原会话 |
| 无法访问、跳转到其他来源或存储被屏蔽 | 不可读的数量返回 `null` | 不可读的数量返回 `null` |

查询 Cookie、完整会话概况和后台 GET 都不会自动新开站点标签页。扩展的 service worker 无法直接读取其他来源的 Web Storage。完整会话概况只从已打开的同源页面读取条目数，来源标记为 `existing_tab`；站点关闭时返回 `unavailable`，仍可报告存储的 Cookie 数量。需要访问网页时请明确请求打开。

使用 Web Storage 中令牌的应用通常由自己的前端构造 Authorization 标头。此类站点可以使用「打开网页」，让站点自己的前端完成认证。插件的 GET 使用浏览器原生认证，只向 Codex 返回状态码或列表数量。原始 Cookie、存储键值、授权标头和接口响应正文均留在浏览器侧。分页接口返回的是本页条目数。

只提供 host 时默认 HTTPS。对于 HTTP 内网站点，请提供完整的 HTTP 来源来查询已保存的信息。网页导航和接口动作使用 HTTPS 或 HTTP 回环来源。接口请求遇到重定向会失败，超时为 10 秒；计数最多读取 1 MiB 响应。导航回执表示 Chrome 已发起访问，目标站点可以继续它自己的登录跳转。

## 故障定位

| 现象 | 检查 |
| --- | --- |
| Codex 找不到工具 | 运行 `codex.exe plugin list --marketplace browser-identity-local` 检查插件安装状态；确认 `python --version`，然后在新对话中选择插件。 |
| 后台请求暂时没有结果 | 确认 Chrome 正在运行，检查扩展是否已获得该协议和主机名的站点权限。已领取的请求可按原 id 查结果；未领取且已过期的请求需在恢复连接或授予权限后重新发起。 |
| 扩展提示无法连接本机组件 | 重新运行安装宿主脚本，核对 Chrome 扩展 ID 为 `kkallcifnenhhilainncnomcnlgakdfk`。 |
| 仍提示切换到目标标签页 | 在 Chrome 扩展管理页检查版本。如仍是 0.1.0，重新加载本仓库的扩展，确认 Codex 插件也已更新，再开新对话。 |
| 接口返回 401、403 或计数失败 | 先在该标签页确认账号和访问权限。对于需要站点前端附加令牌的接口，打开对应业务页面。计数接口还需要成功返回支持的 JSON 结构。 |

队列保存在当前用户的 `%LOCALAPPDATA%\UseBrowserIdentity\queue.sqlite3`，包含请求 id、来源、路径、状态和有限的结果。过期约一天的记录会在下次访问队列时清理。请求路径应使用普通业务参数，避免放入一次性登录链接。

## 验证与卸载

从仓库根目录运行桥接层回归测试，以及隔离 Codex 配置下的安装和工具发现测试。

```powershell
python -B -m unittest discover -s plugins/browser-identity/bridge -v
python -B tests/codex_install.py
```

浏览器端到端测试使用一次性 Chromium 配置、本地 HTTP 测试站点和临时 Native Messaging 注册。测试宿主使用独立的注册名称，可与已安装的插件并存。测试需要 Python Playwright 及其配套 Chromium，可在虚拟环境中执行。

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
