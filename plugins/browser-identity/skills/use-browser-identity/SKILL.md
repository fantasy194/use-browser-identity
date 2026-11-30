---
name: use-browser-identity
description: 用户要求“使用浏览器身份”、复用本机 Chrome 已登录的站点打开网页、检查同源接口或统计列表时使用。
---

从用户给的 host 或 URL 确定来源，保留显式端口。默认使用 HTTPS。对 URL 的路径与查询串保留原意。来源或需要执行的操作有歧义时，先让用户选定。请求路径会出现在浏览器确认面板中，只提交普通业务路径，不在路径中传递登录票据。

调用本插件的 `request_browser_action`。会话概况选 `inspect`。用户要在 Chrome 打开网页选 `open`。要获取同源 GET 的 HTTP 状态选 `check`。要统计 JSON 数组或对象中 `items` 数组的长度选 `count`。只有后三种需要指定站内路径。用户需要阅读完整内容或操作依赖网页自身认证逻辑的功能时，使用 `open`。主动写入、提交表单与导出凭据均超出工具契约。

记录返回的 id，一次意图只创建一个请求。立即告知用户在目标来源已登录的 Chrome 标签页点击“使用浏览器身份”并核对动作和路径。随后使用 `browser_action_result`、同一个 id 和 `wait_seconds: 20` 等待并回报结果。pending 或 claimed 时可以继续分段等待，直到用户处理、请求过期或用户取消等待。无需用户在聊天里再确认一次，也不要为轮询创建新的请求。

根据工具返回状态作答。pending 或 claimed 表示尚未取得结果。rejected 表示用户已拒绝，结束操作。expired 或 not_found 表示没有可用结果。completed 时先检查 result.error。导航成功回执表示已发起访问。GET 的 200 也可能是登录页面，只有站点的实际行为可以证明身份有效。Cookie 可见性与两个存储区的条目数仅反映该标签页，null 表示该存储区不可读。仅 HttpOnly Cookie 的站点也可能已登录。
