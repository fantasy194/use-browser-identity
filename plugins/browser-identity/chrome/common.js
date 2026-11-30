"use strict";

// The same validation is used for the displayed job and the claimed job.
globalThis.BrowserIdentity = {
  originForTab(value) {
    try {
      const url = new URL(value);
      const loopback = url.hostname === "localhost" || url.hostname === "[::1]" ||
        /^127(?:\.\d{1,3}){3}$/.test(url.hostname);
      if (url.protocol === "https:" || (url.protocol === "http:" && loopback)) return url.origin;
    } catch { /* Restricted and non-web pages do not have a usable origin. */ }
    return undefined;
  },

  validateJob(job) {
    if (!job || typeof job.id !== "string" || !job.id || typeof job.origin !== "string" ||
        !["inspect", "open", "check", "count"].includes(job.action)) {
      throw new Error("Invalid request");
    }
    const origin = new URL(job.origin);
    if (origin.origin !== job.origin || origin.username || origin.password ||
        this.originForTab(job.origin) !== job.origin) {
      throw new Error("Invalid origin");
    }
    if (job.action !== "inspect" &&
        (typeof job.path !== "string" || !job.path.startsWith("/") ||
         job.path.startsWith("//") || /[\\\u0000-\u001f\u007f]/.test(job.path) ||
         new URL(job.path, origin).origin !== origin.origin)) {
      throw new Error("Invalid path");
    }
    return { id: job.id, origin: job.origin, action: job.action, path: job.path };
  }
};
