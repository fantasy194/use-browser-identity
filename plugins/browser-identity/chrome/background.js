"use strict";

importScripts("common.js");
const nativeHost = "com.codex.browser_identity";
const reconnectAlarm = "silent-get-reconnect";
let watcherPort = null;
let watcherRevision = 0;
let retrySeconds = 1;
let retryTimer;
const activeAutomatic = new Map();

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

async function grantedSites() {
  const permissions = await chrome.permissions.getAll();
  return BrowserIdentity.grantedSites(permissions.origins);
}

function sameSite(left, right) {
  return left.scheme === right.scheme && left.hostname === right.hostname;
}

function siteForJob(job) {
  const url = new URL(job.origin);
  return { scheme: url.protocol.slice(0, -1), hostname: url.hostname };
}

async function siteIsGranted(site, snapshots) {
  if (!snapshots.some(candidate => sameSite(candidate, site))) return false;
  const current = await grantedSites();
  return current.some(candidate => sameSite(candidate, site));
}

async function runAutomatic(value, snapshots) {
  let job;
  let controller;
  let claimed = false;
  let result = { error: "failed" };
  try {
    job = BrowserIdentity.validateJob(value);
    if (!["check", "count"].includes(job.action)) return;
    const site = siteForJob(job);
    if (!(await siteIsGranted(site, snapshots))) return;
    const response = await send({ op: "claim", id: job.id });
    claimed = true;
    const claimedJob = BrowserIdentity.validateJob(response.job);
    if (JSON.stringify(claimedJob) !== JSON.stringify(job)) throw new Error("Invalid claim");
    controller = new AbortController();
    activeAutomatic.set(job.id, { site, controller });
    if (!(await siteIsGranted(site, snapshots)) || controller.signal.aborted) throw new Error("Site permission removed");
    result = await requestInWorker(job, controller);
  } catch {
    result = { error: "failed" };
  } finally {
    if (controller && activeAutomatic.get(job.id)?.controller === controller) activeAutomatic.delete(job.id);
    if (claimed) {
      try { await send({ op: "finish", id: job.id, result }); } catch { /* The request may have expired. */ }
    }
  }
}

function removedOriginMatches(site, patterns) {
  return patterns.some(pattern => {
    if (pattern === "<all_urls>") return true;
    const match = /^(\*|https?|file):\/\/([^/]+)\//.exec(pattern);
    if (!match) return true;
    if (match[1] !== "*" && match[1] !== site.scheme) return false;
    const hostname = match[2].replace(/:(?:\d+|\*)$/, "");
    if (hostname === "*") return true;
    if (hostname.startsWith("*.")) {
      const suffix = hostname.slice(2);
      return site.hostname === suffix || site.hostname.endsWith(`.${suffix}`);
    }
    return hostname === site.hostname;
  });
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
  let snapshots = [];

  async function watchNext() {
    if (watcherPort !== port) return;
    const current = await grantedSites();
    if (watcherPort !== port) return;
    if (!current.length) {
      watcherPort = null;
      port.disconnect();
      return;
    }
    snapshots = current;
    port.postMessage({ op: "watch_sites", sites: current });
  }

  port.onMessage.addListener(message => {
    if (watcherPort !== port) return;
    if (!message?.ok) {
      failWatcher(port);
      return;
    }
    retrySeconds = 1;
    const receivedSites = snapshots;
    (async () => {
      if (message.job) await runAutomatic(message.job, receivedSites);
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
  for (const { site, controller } of activeAutomatic.values()) {
    if (removedOriginMatches(site, removed.origins)) controller.abort();
  }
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
  if (sender.id !== chrome.runtime.id || !allowedPage) return false;
  if (message?.type !== "execute") return false;
  executeAndFinish(message.tabId, message.windowId, message.job, sender).then(ok => sendResponse({ ok }));
  return true;
});
