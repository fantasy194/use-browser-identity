"use strict";

// The same validation is used for the displayed job and the claimed job.
globalThis.BrowserIdentity = {
  originForTab(value, allowHttp = true) {
    try {
      const url = new URL(value);
      const loopback = url.hostname === "localhost" || url.hostname === "[::1]" ||
        /^127(?:\.\d{1,3}){3}$/.test(url.hostname);
      if (url.protocol === "https:" || (url.protocol === "http:" && (allowHttp || loopback))) return url.origin;
    } catch { /* Restricted and non-web pages do not have a usable origin. */ }
    return undefined;
  },

  validateJob(job) {
    if (!job || typeof job.id !== "string" || !job.id || typeof job.origin !== "string" ||
        !["inspect", "cookies", "open", "check", "count", "rest"].includes(job.action)) {
      throw new Error("Invalid request");
    }
    const origin = new URL(job.origin);
    if (origin.origin !== job.origin || origin.username || origin.password ||
        this.originForTab(job.origin) !== job.origin) {
      throw new Error("Invalid origin");
    }
    if (typeof job.path !== "string" || job.path.length > 4096 || !job.path.startsWith("/") ||
        job.path.startsWith("//") || /[\\\u0000-\u001f\u007f]/.test(job.path) ||
        (job.action !== "open" && job.path.includes("#")) ||
        new URL(job.path, origin).origin !== origin.origin) {
      throw new Error("Invalid path");
    }
    const validated = { id: job.id, origin: job.origin, action: job.action, path: job.path };
    if (job.action === "rest") {
      if (!["HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"].includes(job.method)) {
        throw new Error("Invalid method");
      }
      if (!["status", "count"].includes(job.resultMode) ||
          (job.method === "HEAD" && job.resultMode !== "status")) throw new Error("Invalid result mode");
      validated.method = job.method;
      validated.resultMode = job.resultMode;
      if (Object.prototype.hasOwnProperty.call(job, "body")) {
        if (job.method === "HEAD" || typeof job.body !== "string") throw new Error("Invalid body");
        JSON.parse(job.body);
        validated.body = job.body;
      }
    }
    return validated;
  }
};
