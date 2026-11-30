---
name: use-browser-identity
description: 用户要求“使用浏览器身份”、按 host 查看 Chrome 已保存的 Cookie 和 Web Storage 概况、复用本机 Chrome 已登录的站点打开网页、检查同源接口或统计列表时使用。
---

从用户给的 host 或 URL 确定来源，保留显式端口。默认使用 HTTPS。对 URL 的路径与查询串保留原意。来源或需要执行的操作有歧义时，先让用户选定。请求路径会出现在浏览器确认面板中，只提交普通业务路径，不在路径中传递登录票据。

调用本插件的 `request_browser_action`。只问某个 host 或路径是否有已保存的 Cookie、数量或是否包含 HttpOnly 时，优先用 `cookies`，可在目标站点关闭或离线时完成，且不会访问它。需要同时查看 Web Storage 时用 `inspect`。用户要在 Chrome 打开网页选 `open`。要获取同源 GET 的 HTTP 状态选 `check`。要统计 JSON 数组或对象中 `items` 数组的长度选 `count`。cookies 和 inspect 默认统计适用于根 URL 的未分区 Cookie；用户关注某个接口或页面的 Cookie 时，传入对应站内 path。用户需要阅读完整内容或操作依赖网页自身认证逻辑的功能时，使用 `open`。主动写入、提交表单与导出凭据均超出工具契约。

记录返回的 id，一次意图只创建一个请求。告知用户可以在独立的扩展选项页或工具栏弹窗确认该 host 的动作，首次访问按 Chrome 提示授权。目标网站可以保持关闭。cookies、check、count 从扩展后台执行；需要页面存储时才选 inspect。随后使用 `browser_action_result`、同一个 id 和 `wait_seconds: 20` 等待并回报结果。pending 或 claimed 时可以继续分段等待，直到用户处理、请求过期或用户取消等待。无需用户在聊天里再确认一次，也不要为轮询创建新的请求。

根据工具返回状态作答。pending 或 claimed 表示尚未取得结果。rejected 表示用户已拒绝，结束操作。expired 或 not_found 表示没有可用结果。completed 时先检查 result.error。导航成功回执表示已发起访问。GET 的 200 也可能是登录页面，只有站点的实际行为可以证明身份有效。报告当前授权下 Chrome 对目标 URL 可见的 Cookie 和 HttpOnly 数量。只有子域授权时，Chrome 可能不计父域 Cookie；请勿将零条描述为没有登录凭证。报告 Web Storage 时，结合 storageSource 说明读取来源。临时标签页可读 localStorage，原标签页已关闭时 sessionStorageCount 为 null。不要把 null 当作 0，也不要根据数量推断登录成功。如果只看到旧字段 cookieVisible，说明回执来自旧版扩展，只能报告页面脚本可见性。
