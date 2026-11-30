"use strict";

importScripts("common.js");
const nativeHost = "com.codex.browser_identity";

// This fixed function runs in the chosen document. No credential values leave it.
async function runInPage(origin, action, path) {
  if (location.origin !== origin) return { error: "tab_changed" };
  if (action === "open") {
    const target = new URL(path, location.origin);
    if (target.origin !== origin) return { error: "failed" };
    location.assign(target.href);
    return { opened: true };
  }
  if (action === "inspect") {
    try {
      const cookieVisible = document.cookie.length > 0;
      let localStorageCount = null;
      let sessionStorageCount = null;
      try { localStorageCount = localStorage.length; } catch { /* Storage access can be denied. */ }
      try { sessionStorageCount = sessionStorage.length; } catch { /* Storage access can be denied. */ }
      return { cookieVisible, localStorageCount, sessionStorageCount };
    } catch {
      return { error: "failed" };
    }
  }
  if (action !== "check" && action !== "count") return { error: "failed" };

  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 10000);
  try {
    const url = new URL(path, location.origin);
    if (url.origin !== origin) return { error: "failed" };
    const response = await fetch(url.href, {
      method: "GET",
      mode: "same-origin",
      credentials: "include",
      redirect: "error",
      cache: "no-store",
      signal: controller.signal
    });
    if (location.origin !== origin) return { error: "tab_changed" };
    if (action === "check") {
      if (response.body) response.body.cancel().catch(() => {});
      return { status: response.status };
    }
    if (!response.ok || !response.body) return { error: "failed" };

    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let length = 0;
    let json = "";
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      length += value.byteLength;
      if (length > 1024 * 1024) {
        controller.abort();
        return { error: "failed" };
      }
      json += decoder.decode(value, { stream: true });
    }
    json += decoder.decode();
    const data = JSON.parse(json);
    const items = Array.isArray(data) ? data : data?.items;
    if (!Array.isArray(items)) return { error: "failed" };
    if (location.origin !== origin) return { error: "tab_changed" };
    return { status: response.status, count: items.length };
  } catch {
    return { error: "failed" };
  } finally {
    clearTimeout(timeout);
  }
}

async function send(message) {
  const response = await chrome.runtime.sendNativeMessage(nativeHost, message);
  if (!response || response.ok !== true) throw new Error("Native host rejected the request");
  return response;
}

async function tabMatches(tabId, origin) {
  const tab = await chrome.tabs.get(tabId);
  return tab.active && BrowserIdentity.originForTab(tab.url) === origin;
}

async function executeAndFinish(tabId, displayed) {
  let job;
  let claimed = false;
  let result = { error: "failed" };
  try {
    if (!Number.isInteger(tabId)) throw new Error("Invalid tab");
    job = BrowserIdentity.validateJob(displayed);
    if (!(await tabMatches(tabId, job.origin))) throw new Error("tab_changed");
    const response = await send({ op: "claim", id: job.id });
    claimed = true;
    const claimedJob = BrowserIdentity.validateJob(response.job);
    if (JSON.stringify(claimedJob) !== JSON.stringify(job)) throw new Error("Invalid claim");
    if (!(await tabMatches(tabId, job.origin))) throw new Error("tab_changed");
    const injected = await chrome.scripting.executeScript({
      target: { tabId },
      func: runInPage,
      args: [job.origin, job.action, job.path]
    });
    result = injected[0]?.result || { error: "failed" };
  } catch (error) {
    result = { error: error.message === "tab_changed" ? "tab_changed" : "failed" };
  }
  if (!claimed) return false;
  try {
    await send({ op: "finish", id: job.id, result });
    return !result.error;
  } catch {
    return false;
  }
}

chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  if (sender.id !== chrome.runtime.id || sender.url !== chrome.runtime.getURL("popup.html") ||
      message?.type !== "execute") return false;
  executeAndFinish(message.tabId, message.job).then(ok => sendResponse({ ok }));
  return true;
});
