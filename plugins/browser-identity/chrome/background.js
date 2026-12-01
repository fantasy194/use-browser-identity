"use strict";

importScripts("common.js");
const nativeHost = "com.codex.browser_identity";
const reconnectAlarm = "browser-identity-reconnect";
let watcherPort = null;
let watcherRevision = 0;
let retrySeconds = 1;
let retryTimer;

// The selected document checks its origin again before it navigates.
function navigateInPage(origin, path) {
  if (location.origin !== origin) return { error: "tab_changed" };
  const target = new URL(path, location.origin);
  if (target.origin !== origin) return { error: "failed" };
  location.assign(target.href);
  return { opened: true };
}

async function requestInWorker(job, controller = new AbortController()) {
  const timeout = setTimeout(() => controller.abort(), 10000);
  let started = false;
  let responseStatus;
  try {
    const url = new URL(job.path, job.origin);
    if (url.origin !== job.origin) return { error: "failed" };
    const options = {
      method: job.action === "rest" ? job.method : "GET",
      mode: "cors",
      credentials: "include",
      redirect: "error",
      cache: "no-store",
      signal: controller.signal
    };
    if (job.action === "rest" && Object.prototype.hasOwnProperty.call(job, "body")) {
      options.headers = { "Content-Type": "application/json" };
      options.body = job.body;
    }
    started = true;
    const response = await fetch(url.href, options);
    responseStatus = response.status;
    if (job.action === "check" || (job.action === "rest" && job.resultMode === "status")) {
      if (response.body) response.body.cancel().catch(() => {});
      return { status: response.status };
    }
    if (!response.ok || !response.body) {
      return job.action === "rest"
        ? { status: responseStatus, error: "count_unavailable" }
        : { error: "failed" };
    }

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
        return job.action === "rest"
          ? { status: responseStatus, error: "count_unavailable" }
          : { error: "failed" };
      }
      json += decoder.decode(value, { stream: true });
    }
    json += decoder.decode();
    const data = JSON.parse(json);
    const items = Array.isArray(data) ? data : data?.items;
    if (!Array.isArray(items)) {
      return job.action === "rest"
        ? { status: responseStatus, error: "count_unavailable" }
        : { error: "failed" };
    }
    return { status: response.status, count: items.length };
  } catch {
    if (job.action === "rest" && responseStatus !== undefined) {
      return job.resultMode === "count"
        ? { status: responseStatus, error: "count_unavailable" }
        : { status: responseStatus };
    }
    return { error: job.action === "rest" && started ? "outcome_unknown" : "failed" };
  } finally {
    clearTimeout(timeout);
  }
}

async function send(message) {
  const response = await chrome.runtime.sendNativeMessage(nativeHost, message);
  if (!response || response.ok !== true) throw new Error("Native host rejected the request");
  return response;
}

async function grantedSites() {
  // The native watch protocol requires a nonempty site list. Matching is automatic.
  return [{ scheme: "https", hostname: "localhost" }];
}

async function executeClaimed(job) {
  let result = { error: "failed" };
  try {
    if (["inspect", "cookies"].includes(job.action)) result = await inspectBrowser(job);
    else if (job.action === "open") result = await openTarget(job);
    else result = await requestInWorker(job);
  } catch {
    result = { error: "failed" };
  }
  try { await send({ op: "finish", id: job.id, result }); } catch { /* The request may have expired. */ }
}

async function claimAndStart(value) {
  let job;
  let claimed = false;
  try {
    job = BrowserIdentity.validateJob(value);
    const response = await send({ op: "claim", id: job.id });
    claimed = true;
    const claimedJob = BrowserIdentity.validateJob(response.job);
    if (JSON.stringify(claimedJob) !== JSON.stringify(job)) throw new Error("Invalid claim");
    executeClaimed(job).catch(() => {});
  } catch {
    if (claimed) {
      try { await send({ op: "finish", id: job.id, result: { error: "failed" } }); } catch { /* The request may have expired. */ }
    }
  }
}

async function scheduleReconnect() {
  const revision = watcherRevision;
  if (watcherPort || !(await grantedSites()).length || revision !== watcherRevision) return;
  clearTimeout(retryTimer);
  retryTimer = setTimeout(() => {
    retryTimer = undefined;
    reconcileWatcher().catch(() => {});
  }, retrySeconds * 1000);
  retrySeconds = Math.min(retrySeconds * 2, 8);
  await chrome.alarms.create(reconnectAlarm, { delayInMinutes: 0.5 });
  if (watcherPort || !(await grantedSites()).length) await chrome.alarms.clear(reconnectAlarm);
}

function stopWatcher() {
  watcherRevision++;
  clearTimeout(retryTimer);
  retryTimer = undefined;
  const previous = watcherPort;
  watcherPort = null;
  if (previous) {
    try { previous.disconnect(); } catch { /* The native host may already be gone. */ }
  }
}

function failWatcher(port) {
  if (watcherPort !== port) return;
  watcherPort = null;
  try { port.disconnect(); } catch { /* The native host may already be gone. */ }
  scheduleReconnect().catch(() => {});
}

async function reconcileWatcher() {
  const revision = ++watcherRevision;
  clearTimeout(retryTimer);
  retryTimer = undefined;
  const previous = watcherPort;
  watcherPort = null;
  if (previous) {
    try { previous.disconnect(); } catch { /* The native host may already be gone. */ }
  }
  await chrome.alarms.clear(reconnectAlarm);
  const sites = await grantedSites();
  if (revision !== watcherRevision || !sites.length || chrome.extension.inIncognitoContext) return;
  let port;
  try {
    port = chrome.runtime.connectNative(nativeHost);
  } catch {
    await scheduleReconnect();
    return;
  }
  if (revision !== watcherRevision) {
    port.disconnect();
    return;
  }
  watcherPort = port;
  async function watchNext() {
    if (watcherPort !== port) return;
    const current = await grantedSites();
    if (watcherPort !== port) return;
    if (!current.length) {
      watcherPort = null;
      port.disconnect();
      return;
    }
    port.postMessage({ op: "watch_sites", sites: current, rest: true });
  }

  port.onMessage.addListener(message => {
    if (watcherPort !== port) return;
    if (!message?.ok) {
      failWatcher(port);
      return;
    }
    retrySeconds = 1;
    (async () => {
      if (message.job) await claimAndStart(message.job);
      await watchNext();
    })().catch(() => failWatcher(port));
  });
  port.onDisconnect.addListener(() => {
    void chrome.runtime.lastError;
    if (watcherPort !== port) return;
    watcherPort = null;
    scheduleReconnect().catch(() => {});
  });
  try {
    await watchNext();
  } catch {
    failWatcher(port);
  }
}

chrome.permissions.onAdded.addListener(added => {
  if (!added.origins?.length) return;
  stopWatcher();
  reconcileWatcher().catch(() => {});
});
chrome.permissions.onRemoved.addListener(removed => {
  if (!removed.origins?.length) return;
  stopWatcher();
  reconcileWatcher().catch(() => {});
});
chrome.alarms.onAlarm.addListener(alarm => {
  if (alarm.name === reconnectAlarm) reconcileWatcher().catch(() => {});
});
chrome.runtime.onStartup.addListener(() => reconcileWatcher().catch(() => {}));
chrome.runtime.onInstalled.addListener(() => reconcileWatcher().catch(() => {}));
reconcileWatcher().catch(() => {});

function storageInPage(origin) {
  if (location.origin !== origin) return null;
  let localStorageCount = null;
  let sessionStorageCount = null;
  try { localStorageCount = localStorage.length; } catch { /* Storage access can be denied. */ }
  try { sessionStorageCount = sessionStorage.length; } catch { /* Storage access can be denied. */ }
  return { localStorageCount, sessionStorageCount };
}

async function readTabStorage(tab, origin) {
  try {
    const current = await chrome.tabs.get(tab.id);
    if (current.incognito || BrowserIdentity.originForTab(current.url, true) !== origin) return null;
    const injected = await chrome.scripting.executeScript({
      target: { tabId: tab.id },
      func: storageInPage,
      args: [origin]
    });
    return injected[0]?.result || null;
  } catch {
    return null;
  }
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
    const storage = await readTabStorage(candidates[0], job.origin);
    return storage ? { ...cookies, ...storage, storageSource: "existing_tab" } : unavailable;
  }
  return unavailable;
}

async function openTarget(job, tabId, windowId) {
  if (!Number.isInteger(windowId)) {
    const windows = await chrome.windows.getAll({ windowTypes: ["normal"] });
    const targetWindow = windows.find(window => window.focused && !window.incognito) ||
      windows.find(window => !window.incognito);
    if (!targetWindow) return { error: "failed" };
    windowId = targetWindow.id;
  }
  if (!Number.isInteger(tabId)) {
    const tabs = await chrome.tabs.query({ active: true, windowId });
    tabId = tabs[0]?.id;
  }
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
