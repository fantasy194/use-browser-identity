---
name: use-browser-identity
description: 用户要求“使用浏览器身份”、按 host 查看 Chrome 已保存的 Cookie 和 Web Storage 概况、复用本机 Chrome 已登录的站点打开网页、检查同源接口或统计列表时使用。
---

从用户给的 host 或 URL 确定来源，保留显式端口。默认使用 HTTPS。对 URL 的路径与查询串保留原意。来源或需要执行的操作有歧义时，先让用户选定。

用户请求接口时直接调用 `browser_request`。完整链接传 `url`，分开给出的站点和路径传 `host` 和 `path`。按用户指定的方法传 `method`，支持 GET、HEAD、POST、PUT、PATCH、DELETE 和 OPTIONS，默认 GET。需要 JSON 正文时用 `body` 传实际 JSON 值；GET 和 HEAD 不带正文。`result` 默认为 `status`，返回实际 HTTP 状态码；`count` 返回 JSON 数组或 `items` 数组的长度。HEAD 使用 `status`。

直接提交请求即可，Chrome 在后台执行。若为 `claimed`，用同一 ID 调用 `browser_action_result` 等待。遇到 `outcome_unknown` 时报告请求可能已生效，先核对服务端状态。不要因中断或超时重新提交可能产生副作用的请求。请求未被领取时提示用户检查 Chrome 和扩展连接。

需要查看已保存的 Cookie 数量时，用 `request_browser_action` 的 `cookies` 动作。需要同时检查 Web Storage 时用 `inspect`。访问页面时用 `open`。Cookie 默认匹配根 URL；用户关注具体路径时传入该 path。按返回的 id 查询结果。接口回执提供 HTTP 状态或列表数量。需要业务响应正文或依赖页面构造认证头时，要向用户说明该限制。

根据工具返回状态作答。pending 或 claimed 表示尚未取得结果。expired 或 not_found 表示没有可用结果。completed 时先检查 result.error。导航成功回执表示已发起访问。GET 的 200 也可能是登录页面，只有站点的实际行为可以证明身份有效。报告 Chrome 对目标 URL 可见的 Cookie 和 HttpOnly 数量，请勿将零条描述为没有登录凭证。报告 Web Storage 时，结合 storageSource 说明读取来源。只有已有同源页面时才能读取页面的 localStorage 和 sessionStorage 数量；站点关闭时，返回不可用并说明原因。不要自动打开标签页补查。不要把 null 当作 0，也不要根据数量推断登录成功。如果只看到旧字段 cookieVisible，说明回执来自旧版扩展，只能报告页面脚本可见性。
