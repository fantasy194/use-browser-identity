"use strict";

const status = document.getElementById("status");

async function initialize() {
  try {
    const currentTab = await chrome.tabs.getCurrent();
    document.body.classList.toggle("panel", Boolean(currentTab));
    const response = await chrome.runtime.sendNativeMessage("com.codex.browser_identity", { op: "peek" });
    if (!response?.ok) throw new Error("Native host unavailable");
    status.textContent = "本机组件已连接。";
    status.classList.add("success");
  } catch {
    status.textContent = "无法连接本机组件，请检查插件安装。";
    status.classList.add("error");
  }
}

initialize();
