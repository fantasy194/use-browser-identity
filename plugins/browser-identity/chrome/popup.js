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
  reject: document.getElementById("reject")
};

let selectedTabId;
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

async function currentTabMatches(job) {
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  if (!tab || tab.id !== selectedTabId || typeof tab.url !== "string") return false;
  try {
    return new URL(tab.url).origin === job.origin;
  } catch {
    return false;
  }
}

function describe(job) {
  const descriptions = {
    inspect: ["检查会话概况", "读取当前页面可见 Cookie 是否存在，以及 localStorage 和 sessionStorage 的条目数量。"],
    check: ["检查接口", "通过当前页面发送同源 GET 请求，携带浏览器会话并返回状态码。"],
    count: ["统计接口结果", "通过当前页面发送同源 GET 请求，返回 JSON 数组或 items 数组的条目数量。"],
    open: ["打开网页", "使用当前浏览器会话在当前标签页打开该路径。"]
  };
  elements.origin.textContent = job.origin;
  elements.action.textContent = descriptions[job.action][0];
  elements.detail.textContent = descriptions[job.action][1];
  elements.pathRow.hidden = job.action === "inspect";
  elements.path.textContent = job.path || "";
}

async function initialize() {
  try {
    const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
    selectedTabId = tab?.id;
    const tabOrigin = BrowserIdentity.originForTab(tab?.url);
    let response = tabOrigin ? await send({ op: "peek", origin: tabOrigin }) : { job: null };
    if (!response.job) response = await send({ op: "peek" });
    if (!response.job) {
      setStatus("当前没有等待处理的请求。");
      return;
    }
    displayedJob = BrowserIdentity.validateJob(response.job);
    describe(displayedJob);
    elements.request.hidden = false;
    if (await currentTabMatches(displayedJob)) {
      setStatus("请确认以下请求。");
    } else {
      setStatus("请先切换到该站点的标签页，再重新打开扩展。", "error");
      elements.approve.disabled = true;
    }
  } catch {
    setStatus("无法连接本机组件或读取请求，请检查安装后重试。", "error");
  }
}

elements.approve.addEventListener("click", async () => {
  if (!displayedJob) return;
  setBusy(true);
  try {
    // The worker owns the complete claimed operation, including the receipt.
    const outcome = await chrome.runtime.sendMessage({ type: "execute", tabId: selectedTabId, job: displayedJob });
    elements.request.hidden = true;
    if (outcome?.ok) {
      setStatus("已完成，结果已返回 Codex。", "success");
    } else {
      setStatus("操作未完成。请确认标签页和连接状态后重试。", "error");
    }
  } catch {
    elements.request.hidden = true;
    setStatus("操作未完成。请确认标签页和连接状态后重试。", "error");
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

initialize();
