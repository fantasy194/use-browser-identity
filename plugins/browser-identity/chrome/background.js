"use strict";

importScripts("common.js");
const nativeHost = "com.codex.browser_identity";

// The selected document checks its origin again before it navigates.
function navigateInPage(origin, path) {
  if (location.origin !== origin) return { error: "tab_changed" };
  const target = new URL(path, location.origin);
  if (target.origin !== origin) return { error: "failed" };
  location.assign(target.href);
  return { opened: true };
}

async function requestInWorker(job) {
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 10000);
  try {
    const url = new URL(job.path, job.origin);
    if (url.origin !== job.origin) return { error: "failed" };
    const response = await fetch(url.href, {
      method: "GET",
      mode: "cors",
      credentials: "include",
      redirect: "error",
      cache: "no-store",
      signal: controller.signal
    });
    if (job.action === "check") {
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

function storageInPage(origin, includeSession) {
  if (location.origin !== origin) return null;
  let localStorageCount = null;
  let sessionStorageCount = null;
  try { localStorageCount = localStorage.length; } catch { /* Storage access can be denied. */ }
  if (includeSession) {
    try { sessionStorageCount = sessionStorage.length; } catch { /* Storage access can be denied. */ }
  }
  return { localStorageCount, sessionStorageCount };
}

async function readTabStorage(tab, origin, includeSession) {
  try {
    const current = await chrome.tabs.get(tab.id);
    if (current.incognito || BrowserIdentity.originForTab(current.url, true) !== origin) return null;
    const injected = await chrome.scripting.executeScript({
      target: { tabId: tab.id },
      func: storageInPage,
      args: [origin, includeSession]
    });
    return injected[0]?.result || null;
  } catch {
    return null;
  }
}

function waitForPage(tabId, origin) {
  return new Promise(resolve => {
    let settled = false;
    const finish = value => {
      if (settled) return;
      settled = true;
      clearTimeout(timeout);
      chrome.tabs.onUpdated.removeListener(onUpdated);
      resolve(value);
    };
    const inspect = tab => {
      if (tab?.status === "complete") {
        finish(!tab.incognito && BrowserIdentity.originForTab(tab.url, true) === origin);
      }
    };
    const onUpdated = (updatedId, _change, tab) => {
      if (updatedId === tabId) inspect(tab);
    };
    const timeout = setTimeout(() => finish(false), 10000);
    chrome.tabs.onUpdated.addListener(onUpdated);
    chrome.tabs.get(tabId).then(inspect, () => finish(false));
  });
}

async function cookieCounts(job) {
  try {
    const cookies = await chrome.cookies.getAll({ url: new URL(job.path, job.origin).href });
    return {
      cookieCount: cookies.length,
      httpOnlyCookieCount: cookies.filter(cookie => cookie.httpOnly).length
    };
  } catch {
    return { cookieCount: null, httpOnlyCookieCount: null };
  }
}

async function inspectBrowser(job, windowId) {
  // Snapshot stored cookies before creating any temporary page or network request.
  const cookies = await cookieCounts(job);
  if (job.action === "cookies") return cookies;

  const unavailable = {
    ...cookies,
    localStorageCount: null,
    sessionStorageCount: null,
    storageSource: "unavailable"
  };
  let tabs;
  try {
    tabs = await chrome.tabs.query({});
  } catch {
    return unavailable;
  }
  const candidates = tabs.filter(tab => !tab.incognito && BrowserIdentity.originForTab(tab.url, true) === job.origin);
  candidates.sort((a, b) => {
    const aPreferred = a.active && a.windowId === windowId ? 1 : 0;
    const bPreferred = b.active && b.windowId === windowId ? 1 : 0;
    return bPreferred - aPreferred || (b.lastAccessed || 0) - (a.lastAccessed || 0);
  });
  if (candidates.length) {
    const storage = await readTabStorage(candidates[0], job.origin, true);
    return storage ? { ...cookies, ...storage, storageSource: "existing_tab" } : unavailable;
  }

  let temporary;
  try {
    temporary = await chrome.tabs.create({ url: `${job.origin}/`, windowId, active: false });
    if (temporary.incognito || !(await waitForPage(temporary.id, job.origin))) return unavailable;
    const storage = await readTabStorage(temporary, job.origin, false);
    return storage ? { ...cookies, ...storage, storageSource: "temporary_tab" } : unavailable;
  } catch {
    return unavailable;
  } finally {
    if (temporary?.id) {
      try {
        const current = await chrome.tabs.get(temporary.id);
        // Do not close a temporary tab that the user has activated.
        if (!current.active) await chrome.tabs.remove(temporary.id);
      } catch { /* It may already have been closed. */ }
    }
  }
}

async function openTarget(job, tabId, windowId) {
  let tab;
  if (Number.isInteger(tabId)) {
    try {
      tab = await chrome.tabs.get(tabId);
    } catch { /* A closed source tab is replaced by a new tab. */ }
  }
  if (tab && !tab.incognito && tab.windowId === windowId && BrowserIdentity.originForTab(tab.url) === job.origin) {
    try {
      const injected = await chrome.scripting.executeScript({
        target: { tabId },
        func: navigateInPage,
        args: [job.origin, job.path]
      });
      const result = injected[0]?.result || { error: "failed" };
      if (result.opened) {
        try { await chrome.tabs.update(tabId, { active: true }); } catch { /* Navigation was already dispatched. */ }
      }
      return result;
    } catch {
      return { error: "failed" };
    }
  }
  const target = new URL(job.path, job.origin);
  if (target.origin !== job.origin) return { error: "failed" };
  await chrome.tabs.create({ url: target.href, windowId, active: true });
  return { opened: true };
}

async function executeAndFinish(tabId, windowId, displayed, sender) {
  let job;
  let claimed = false;
  let result = { error: "failed" };
  try {
    if (!Number.isInteger(windowId)) throw new Error("Invalid window");
    job = BrowserIdentity.validateJob(displayed);
    const summaryAction = ["inspect", "cookies"].includes(job.action);
    const window = await chrome.windows.get(windowId);
    if (window.incognito || sender?.tab?.incognito || chrome.extension.inIncognitoContext) throw new Error("failed");
    const granted = await chrome.permissions.contains(BrowserIdentity.permissionRequest(job));
    if (!granted) {
      await send({ op: "reject", id: job.id });
      return false;
    }
    const response = await send({ op: "claim", id: job.id });
    claimed = true;
    const claimedJob = BrowserIdentity.validateJob(response.job);
    if (JSON.stringify(claimedJob) !== JSON.stringify(job)) throw new Error("Invalid claim");
    if (summaryAction) {
      result = await inspectBrowser(job, windowId);
    } else if (job.action === "open") {
      result = await openTarget(job, tabId, windowId);
    } else {
      result = await requestInWorker(job);
    }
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
  const senderUrl = new URL(sender.url || "about:blank");
  const allowedPage = senderUrl.protocol === "chrome-extension:" && senderUrl.host === chrome.runtime.id &&
    ["/popup.html", "/approval.html"].includes(senderUrl.pathname);
  if (sender.id !== chrome.runtime.id || !allowedPage || message?.type !== "execute") return false;
  executeAndFinish(message.tabId, message.windowId, message.job, sender).then(ok => sendResponse({ ok }));
  return true;
});
