"use strict";

const nativeHost = "com.codex.browser_identity";
const elements = {
  status: document.getElementById("status"),
  request: document.getElementById("request"),
  origin: document.getElementById("origin"),
  action: document.getElementById("action"),
  path: document.getElementById("path"),
  pathRow: document.getElementById("path-row"),
  detail: document.getElementById("detail"),
  approve: document.getElementById("approve"),
  reject: document.getElementById("reject"),
  openPanel: document.getElementById("open-panel"),
  refresh: document.getElementById("refresh"),
  siteForm: document.getElementById("site-form"),
  siteOrigin: document.getElementById("site-origin"),
  siteStatus: document.getElementById("site-status"),
  siteList: document.getElementById("site-list")
};

let selectedTabId;
let selectedWindowId;
let displayedJob;
let needsPermission = false;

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

function describe(job) {
  const descriptions = {
    inspect: ["检查会话概况", "返回授权范围内的 Cookie 数量和已打开同源页面的存储条目数量。若没有同源页面，存储数量不可用。"],
    cookies: ["检查 Cookie", "返回授权范围内匹配路径的 Cookie 数量。"],
    check: ["检查接口", "发送 GET 请求，携带浏览器会话并返回状态码。"],
    count: ["统计接口结果", "发送 GET 请求，返回 JSON 数组或 items 数组的条目数量。"],
    open: ["打开网页", "使用浏览器会话在同源原标签页或新标签页打开该路径。"]
  };
  elements.origin.textContent = job.origin;
  elements.action.textContent = descriptions[job.action][0];
  elements.detail.textContent = descriptions[job.action][1];
  elements.pathRow.hidden = ["inspect", "cookies"].includes(job.action) && job.path === "/";
  elements.path.textContent = job.path || "";
}

async function initialize() {
  try {
    displayedJob = undefined;
    elements.request.hidden = true;
    setBusy(false);
    setStatus("正在检查请求…");
    const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
    const current = await chrome.tabs.getCurrent();
    const window = await chrome.windows.getCurrent();
    const params = new URL(location.href).searchParams;
    selectedTabId = params.has("sourceTabId") ? Number(params.get("sourceTabId")) : tab?.id;
    selectedWindowId = window.id;
    elements.openPanel.hidden = Boolean(current);
    document.body.classList.toggle("panel", Boolean(current));
    const response = await send({ op: "peek" });
    if (!response.job) {
      setStatus("当前没有等待处理的请求。");
      return;
    }
    displayedJob = BrowserIdentity.validateJob(response.job);
    describe(displayedJob);
    elements.request.hidden = false;
    if (window.incognito || chrome.extension.inIncognitoContext) {
      setStatus("请在普通浏览窗口中处理此请求。", "error");
      elements.approve.disabled = true;
    } else {
      needsPermission = !(await chrome.permissions.contains(BrowserIdentity.permissionRequest(displayedJob)));
      elements.approve.textContent = needsPermission ? "继续授权" : "允许并执行";
      setStatus("请确认以下请求。");
    }
  } catch {
    setStatus("无法连接本机组件或读取请求，请检查安装后重试。", "error");
  }
}

elements.approve.addEventListener("click", async () => {
  if (!displayedJob) return;
  setBusy(true);
  try {
    if (needsPermission) {
      const params = new URLSearchParams({
        id: displayedJob.id,
        origin: displayedJob.origin,
        sourceTabId: String(selectedTabId),
        sourceWindowId: String(selectedWindowId)
      });
      await chrome.tabs.create({ url: `${chrome.runtime.getURL("approval.html")}?${params}` });
      elements.request.hidden = true;
      setStatus("请在打开的授权页面继续。");
      return;
    }
    // The worker owns the complete claimed operation, including the receipt.
    const outcome = await chrome.runtime.sendMessage({ type: "execute", tabId: selectedTabId, windowId: selectedWindowId, job: displayedJob });
    elements.request.hidden = true;
    if (outcome?.ok) {
      setStatus("已完成，结果已返回 Codex。", "success");
    } else {
      setStatus("操作未完成。请确认站点权限和连接状态后重试。", "error");
    }
  } catch {
    elements.request.hidden = true;
    setStatus("操作未完成。请确认站点权限和连接状态后重试。", "error");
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
    setStatus("无法处理该请求，请在 Codex 中重试。", "error");
  }
});

elements.openPanel.addEventListener("click", async () => {
  const params = new URLSearchParams({ sourceTabId: String(selectedTabId), sourceWindowId: String(selectedWindowId) });
  await chrome.tabs.create({ url: `${chrome.runtime.getURL("popup.html")}?${params}` });
});
elements.refresh.addEventListener("click", initialize);

async function renderSites() {
  try {
    const permissions = await chrome.permissions.getAll();
    const sites = BrowserIdentity.grantedSites(permissions.origins);
    elements.siteList.replaceChildren();
    if (!sites.length) {
      elements.siteStatus.textContent = "还没有授权站点。";
      return;
    }
    elements.siteStatus.textContent = `已授权 ${sites.length} 个站点。`;
    for (const site of sites) {
      const item = document.createElement("li");
      const label = document.createElement("span");
      const origin = `${site.scheme}://${site.hostname}`;
      label.textContent = origin;
      const remove = document.createElement("button");
      remove.type = "button";
      remove.textContent = "撤销";
      remove.setAttribute("aria-label", `撤销 ${origin} 的站点权限`);
      remove.addEventListener("click", async () => {
        try {
          const success = await chrome.permissions.remove({ origins: [`${origin}/*`] });
          if (!success) throw new Error("Permission could not be removed");
          await renderSites();
        } catch {
          elements.siteStatus.textContent = "无法撤销站点权限，请重试。";
        }
      });
      item.append(label, remove);
      elements.siteList.append(item);
    }
  } catch {
    elements.siteStatus.textContent = "无法读取站点权限。";
  }
}

elements.siteForm.addEventListener("submit", async event => {
  event.preventDefault();
  let site;
  try {
    site = BrowserIdentity.siteFromInput(elements.siteOrigin.value.trim());
  } catch {
    elements.siteStatus.textContent = "请输入完整的 HTTP 或 HTTPS 站点来源。";
    return;
  }
  try {
    // The permission prompt is opened directly from the submit gesture.
    const granted = await chrome.permissions.request({ origins: [`${site.scheme}://${site.hostname}/*`] });
    if (!granted) {
      elements.siteStatus.textContent = "未获得站点权限。";
      return;
    }
    elements.siteOrigin.value = "";
    await renderSites();
  } catch {
    elements.siteStatus.textContent = "无法添加站点，请检查来源后重试。";
  }
});

chrome.permissions.onAdded.addListener(renderSites);
chrome.permissions.onRemoved.addListener(renderSites);

initialize();
renderSites();
