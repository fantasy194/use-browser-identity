---
name: use-browser-identity
description: 用户要求“使用浏览器身份”、按 host 查看 Chrome 已保存的 Cookie 和 Web Storage 概况、复用本机 Chrome 已登录的站点打开网页、检查同源接口或统计列表时使用。
---

从用户给的 host 或 URL 确定来源，保留显式端口。默认使用 HTTPS。对 URL 的路径与查询串保留原意。来源或需要执行的操作有歧义时，先让用户选定。请求路径会出现在浏览器确认面板中，只提交普通业务路径，不在路径中传递登录票据。

用户要求 GET 时，直接调用 `browser_request`。用户粘贴完整链接时原样传 `url`，用户分别提供站点和路径时传 `host` 和 `path`。可选的 `result` 默认为 `status`，返回 GET 状态码；`count` 返回 JSON 数组或 `items` 数组的长度。Chrome 已获得该站点权限时会在后台执行。按工具回执报告结果。如果用户明确要求 POST 或其他方法，告知当前能力，避免误发 GET。

若请求已被领取但尚未完成，使用返回的 id 调用 `browser_action_result` 等待。若等待窗口内未被领取，说明该次请求没有执行，提示用户检查普通 Chrome 是否运行，以及扩展对该站点的访问权限。新站点只需在扩展选项页添加一次并按 Chrome 提示授权。不要把直接调用转成逐次弹窗或重复创建同一请求。

需要查看已保存的 Cookie 数量时，用 `request_browser_action` 的 `cookies` 动作。需要同时检查 Web Storage 时用 `inspect`。访问页面或阅读完整内容时用 `open`。Cookie 默认匹配根 URL；用户关注具体路径时传入该 path。这几种动作在扩展面板中按次确认，再按 id 查询结果。当前接口工具支持 GET 状态码和列表数量。对于必须由页面自行构造认证头或需要其他接口操作的任务，说明工具能力并视用户意图打开相应页面。

根据工具返回状态作答。pending 或 claimed 表示尚未取得结果。rejected 表示用户已拒绝，结束操作。expired 或 not_found 表示没有可用结果。completed 时先检查 result.error。导航成功回执表示已发起访问。GET 的 200 也可能是登录页面，只有站点的实际行为可以证明身份有效。报告当前授权下 Chrome 对目标 URL 可见的 Cookie 和 HttpOnly 数量。只有子域授权时，Chrome 可能不计父域 Cookie；请勿将零条描述为没有登录凭证。报告 Web Storage 时，结合 storageSource 说明读取来源。只有已有同源页面时才能读取页面的 localStorage 和 sessionStorage 数量；站点关闭时，返回不可用并说明原因。不要自动打开标签页补查。不要把 null 当作 0，也不要根据数量推断登录成功。如果只看到旧字段 cookieVisible，说明回执来自旧版扩展，只能报告页面脚本可见性。
