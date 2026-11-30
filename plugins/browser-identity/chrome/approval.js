"use strict";

const nativeHost = "com.codex.browser_identity";
const elements = {
  status: document.getElementById("status"),
  request: document.getElementById("request"),
  origin: document.getElementById("origin"),
  path: document.getElementById("path"),
  pathRow: document.getElementById("path-row"),
  detail: document.getElementById("detail"),
  approve: document.getElementById("approve"),
  reject: document.getElementById("reject")
};
const params = new URL(location.href).searchParams;
const requestedId = params.get("id");
const requestedOrigin = params.get("origin");
const sourceTabId = Number(params.get("sourceTabId"));
const sourceWindowId = Number(params.get("sourceWindowId"));
let displayedJob;

function setStatus(message, kind = "") {
  elements.status.textContent = message;
  elements.status.className = `status ${kind}`;
}

function setBusy(busy) {
  elements.approve.disabled = busy;
  elements.reject.disabled = busy;
}

async function send(message) {
  const response = await chrome.runtime.sendNativeMessage(nativeHost, message);
  if (!response || response.ok !== true) throw new Error("Native host rejected the request");
  return response;
}

async function initialize() {
  try {
    if (!requestedId || !requestedOrigin || !params.has("sourceWindowId") ||
        !Number.isInteger(sourceWindowId)) throw new Error("Invalid request");
    const response = await send({ op: "peek", origin: requestedOrigin });
    displayedJob = BrowserIdentity.validateJob(response.job);
    if (displayedJob.id !== requestedId || displayedJob.origin !== requestedOrigin) throw new Error("Request changed");
    const sourceWindow = await chrome.windows.get(sourceWindowId);
    if (sourceWindow.incognito || chrome.extension.inIncognitoContext) throw new Error("Incognito");
    elements.origin.textContent = displayedJob.origin;
    elements.path.textContent = displayedJob.path;
    elements.pathRow.hidden = displayedJob.path === "/";
    const descriptions = {
      inspect: "Chrome 将询问此站点的 Cookie 和页面权限。结果只包含数量。若没有已打开的同源页面，会临时加载站点首页并关闭后台标签页。",
      cookies: "Chrome 将询问此站点的 Cookie 和页面权限。结果只包含授权范围内匹配路径的 Cookie 数量。",
      check: "Chrome 将询问此站点的页面权限。请求返回 HTTP 状态码。",
      count: "Chrome 将询问此站点的页面权限。请求返回接口响应中的数组数量。",
      open: "Chrome 将询问此站点的页面权限。操作会打开指定路径。"
    };
    elements.detail.textContent = descriptions[displayedJob.action];
    elements.request.hidden = false;
    setStatus("请确认以下请求。");
  } catch {
    setStatus("请求已失效或不在普通浏览窗口中，请返回 Codex 重试。", "error");
  }
}

elements.approve.addEventListener("click", async () => {
  if (!displayedJob) return;
  setBusy(true);
  let granted = false;
  try {
    // This extension-owned tab survives Chrome's native permission dialog.
    granted = await chrome.permissions.request(BrowserIdentity.permissionRequest(displayedJob));
  } catch { /* Invalid or denied permissions are handled as a refusal. */ }
  if (!granted) {
    try {
      await send({ op: "reject", id: displayedJob.id });
      elements.request.hidden = true;
      setStatus("未获得站点权限，已拒绝请求。", "error");
    } catch {
      elements.request.hidden = true;
      setStatus("未获得站点权限，且无法回传拒绝状态。请返回 Codex 重试。", "error");
    }
    return;
  }
  try {
    const outcome = await chrome.runtime.sendMessage({ type: "execute", tabId: sourceTabId, windowId: sourceWindowId, job: displayedJob });
    elements.request.hidden = true;
    setStatus(outcome?.ok ? "已完成，结果已返回 Codex。" : "操作未完成，请返回 Codex 查看结果。", outcome?.ok ? "success" : "error");
  } catch {
    elements.request.hidden = true;
    setStatus("操作未完成，请返回 Codex 查看结果。", "error");
  }
});

elements.reject.addEventListener("click", async () => {
  if (!displayedJob) return;
  setBusy(true);
  try {
    await send({ op: "reject", id: displayedJob.id });
    elements.request.hidden = true;
    setStatus("已拒绝请求。", "success");
  } catch {
    elements.request.hidden = true;
    setStatus("无法处理该请求，请返回 Codex 重试。", "error");
  }
});

initialize();
