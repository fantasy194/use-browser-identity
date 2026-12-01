# 使用浏览器身份

在 Codex 中提交接口 URL、HTTP 方法和可选的 JSON 请求体，Chrome 扩展会在后台发送请求并按浏览器规则携带 Cookie。请求和回执通过本机 Native Messaging 传递，执行时无需打开目标网页。

## 直接发起请求

支持 GET、HEAD、POST、PUT、PATCH、DELETE 和 OPTIONS。可以直接提交请求，无需预先登记接口。以下示例均使用示例域名。

| Codex 工具调用 | 结果示例 |
| --- | --- |
| `browser_request({"host":"portal.example.com","path":"/api/me","result":"status"})` | `{"status":200}` |
| `browser_request({"url":"https://portal.example.com/api/orders?state=open","result":"count"})` | `{"status":200,"count":3}` |
| `browser_request({"url":"https://portal.example.com/api/drafts","method":"POST","body":{"title":"草稿"}})` | `{"status":201}` |
| `browser_request({"url":"https://portal.example.com/api/drafts/42","method":"PUT","body":{"title":"修订稿"}})` | `{"status":204}` |

可以传完整的 `url`，也可以分别传 `host` 和 `path`。查询字符串会随请求发送，`#` 后的页面片段会被忽略。默认方法为 GET。提供 `body` 时按 JSON 发送，GET 和 HEAD 不接受请求体。默认返回 HTTP 状态码，`result: "count"` 返回 JSON 数组或 `items` 数组的长度。HEAD 只返回状态码。

Chrome 扩展获得 HTTP 和 HTTPS 网站访问权限后，各种方法均在后台直接执行。调用时无需打开网站或扩展面板。

工具会等待约 12 秒。仍在执行的请求可以用原 ID 调用 `browser_action_result` 取得回执。若请求已发出却未取得响应，回执会提示结果未知；先在服务端核实，避免重复创建或修改记录。

## 在 Windows 上安装

需要 Chrome、带 `plugin` 命令的 Codex，以及能通过 `python` 启动的 Python 3.10 或更新版本。运行插件只用 Python 标准库。从本仓库根目录打开 PowerShell，执行以下命令。本机 Codex 桌面版附带的命令是 `codex.exe`。

```powershell
codex.exe plugin marketplace add .
codex.exe plugin add browser-identity@browser-identity-local
.\scripts\install-native-host.ps1
```

1. 在 Chrome 地址栏打开 `chrome://extensions`，开启「开发者模式」，点击「加载已解压的扩展程序」，选择本仓库下的 `plugins/browser-identity/chrome`。
2. 在新的 Codex 对话里选择「使用浏览器身份」并描述操作。安装目录和仓库请保留在原位置，本机宿主的启动脚本会引用它们。

升级时更新仓库、重新运行 `codex.exe plugin add browser-identity@browser-identity-local`，并在 Chrome 扩展管理页重新加载「使用浏览器身份」。Codex 插件和 Chrome 扩展均为 0.4.2 时，新 Codex 对话可使用上述方法。Chrome 可能要求在权限升级时确认一次扩展权限。

## 使用示例

假设你已经在 Chrome 登录了 `portal.example.com`，可以在 Codex 中这样说。

| 对 Codex 说 | 得到的结果 |
| --- | --- |
| 使用浏览器身份，检查 portal.example.com 是否保存了 Cookie | Chrome 中适用于该 URL 的 Cookie 和 HttpOnly 数量。站点关闭或离线时也可查询，全程不访问该站点 |
| 使用浏览器身份，查看 portal.example.com 的会话概况 | 适用于目标 URL 的 Cookie 总数和 HttpOnly 数量，以及可读取的 localStorage、sessionStorage 条目数 |
| 使用浏览器身份，在 portal.example.com 打开 /orders | 从目标站点发起时在原标签页导航；从其他页面发起时在新标签页打开订单页 |
| 使用浏览器身份，检查 portal.example.com 的 /api/me 返回什么状态码 | 一次同源 GET 的 HTTP 状态码 |
| 使用浏览器身份，统计 portal.example.com 的 /api/orders 有几条记录 | 本次响应中 JSON 数组或 `items` 数组的长度，以及 HTTP 状态码 |

Codex 可在同一轮对话等待结果，单次等待最长 20 秒。后台请求使用当前普通 Chrome 配置的 Cookie 存储。多个标签页各自持有的页面令牌不参与这类请求。Cookie 自身按域和路径匹配。

## 登录态与结果

Chrome 统计当前普通配置中适用于指定 URL 的未分区 Cookie，包含符合域名、路径和协议规则的 HttpOnly Cookie。只给 host 时查询根路径。例如要检查只在 `/api/` 下发送的 Cookie，请说「检查 portal.example.com 的 /api/ 路径的 Cookie 概况」。统计不包含其他 Chrome 配置、无痕会话或第三方分区，计数为 0 也不能断定浏览器没有登录。

| 目标站点状态 | localStorage | sessionStorage |
| --- | --- | --- |
| 已在当前或后台标签页打开 | 从匹配来源的页面读取条目数 | 所选标签页的条目数。同一站点的多个标签页可以有不同结果 |
| 已关闭 | 返回 `null`，没有可供读取该来源 localStorage 的页面 | 返回 `null`，关闭的标签页没有可供查询的原会话 |
| 无法访问、跳转到其他来源或存储被屏蔽 | 不可读的数量返回 `null` | 不可读的数量返回 `null` |

查询 Cookie、完整会话概况和后台 GET 都不会自动新开站点标签页。扩展的 service worker 无法直接读取其他来源的 Web Storage。完整会话概况只从已打开的同源页面读取条目数，来源标记为 `existing_tab`；站点关闭时返回 `unavailable`，仍可报告存储的 Cookie 数量。需要访问网页时请明确请求打开。

此工具使用浏览器原生认证，向 Codex 返回状态码或列表数量。分页接口返回本页条目数。依赖页面注入 Bearer 或 CSRF 标头的 API 可能返回 401 或 403。HTTP 状态码不能代替接口自己的业务结果。

只提供 host 时默认 HTTPS。对于 HTTP 站点，请提供完整的 HTTP 来源。接口请求遇到重定向会失败，超时为 10 秒；计数最多读取 1 MiB 响应。导航回执表示 Chrome 已发起访问，目标站点可以继续它自己的登录跳转。

## 故障定位

| 现象 | 检查 |
| --- | --- |
| Codex 找不到工具 | 运行 `codex.exe plugin list --marketplace browser-identity-local` 检查插件安装状态；确认 `python --version`，然后在新对话中选择插件。 |
| 后台请求暂时没有结果 | 确认 Chrome 正在运行，扩展已启用。若为 `claimed`，按原 ID 查结果。 |
| 扩展提示无法连接本机组件 | 重新运行安装宿主脚本，核对 Chrome 扩展 ID 为 `kkallcifnenhhilainncnomcnlgakdfk`。 |
| 仍提示切换到目标标签页 | 在 Chrome 扩展管理页检查版本。如仍是 0.1.0，重新加载本仓库的扩展，确认 Codex 插件也已更新，再开新对话。 |
| 接口返回 401、403 或计数失败 | 先在该标签页确认账号和访问权限。对于需要站点前端附加令牌的接口，打开对应业务页面。计数接口还需要成功返回支持的 JSON 结构。 |

队列保存在当前用户的 `%LOCALAPPDATA%\UseBrowserIdentity\queue.sqlite3`。待执行请求的 JSON 正文临时保存在本机队列中；终态回执只含请求元数据和有限结果。过期约一天的记录会在下次访问队列时清理。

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
python -B tests/rest_browser_e2e.py
```

卸载时，在 Chrome 扩展管理页移除「使用浏览器身份」，再运行以下命令。宿主卸载脚本只清理自己的启动器、清单和注册项，队列位于上级目录。

```powershell
.\scripts\uninstall-native-host.ps1
codex.exe plugin remove browser-identity@browser-identity-local
codex.exe plugin marketplace remove browser-identity-local
```
