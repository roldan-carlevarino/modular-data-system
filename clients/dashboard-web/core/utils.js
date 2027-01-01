// ============================================================
// UTILS — shared helpers available to every script.
// Loaded right after config.js (not deferred).
// ============================================================

// Escape text for safe insertion into HTML (text and attribute values).
function escapeHtml(value) {
  return String(value ?? "").replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));
}

// Escaped href for remote/user data: only http(s) is allowed (blocks javascript: etc.);
// scheme-less values like "arxiv.org/abs/x" are treated as https.
function safeUrl(url) {
  const v = String(url ?? "").trim();
  if (/^https?:\/\//i.test(v)) return escapeHtml(v);
  if (/^[a-z][a-z0-9+.-]*:/i.test(v)) return "#";
  return v ? escapeHtml("https://" + v) : "#";
}

// Sanitize rendered HTML (markdown output, LLM/user content) before innerHTML.
// Fails closed: without DOMPurify the markup is shown escaped, never executed.
function sanitizeHtml(html) {
  if (typeof DOMPurify === "undefined" || !DOMPurify.isSupported) return escapeHtml(html);
  return DOMPurify.sanitize(String(html ?? ""), { ADD_ATTR: ["target"] });
}

// ---- API helper ----
// Thin wrapper over fetch (auth headers are added by the fetch wrapper in auth.js):
// builds the URL from API_BASE, JSON-encodes bodies, checks res.ok and parses the
// response. Failures throw ApiError with the backend's `detail` message.
//
//   const tasks = await api.get("/tasks/today");
//   await api.post("/water/drink", { water_increase: 250 });
//   await api.get("/rss/top-global", { query: { limit: 3 } });

class ApiError extends Error {
  constructor(status, detail, response) {
    super(typeof detail === "string" ? detail : `Request failed (${status})`);
    this.name = "ApiError";
    this.status = status;
    this.detail = detail;
    this.response = response;
  }
}

async function apiRequest(path, { method = "GET", body, query, headers = {}, signal } = {}) {
  let url = /^https?:\/\//i.test(path) ? path : `${API_BASE}${path.startsWith("/") ? "" : "/"}${path}`;

  if (query) {
    const params = new URLSearchParams();
    Object.entries(query).forEach(([key, value]) => {
      if (value === undefined || value === null) return;
      (Array.isArray(value) ? value : [value]).forEach((v) => params.append(key, v));
    });
    const qs = params.toString();
    if (qs) url += (url.includes("?") ? "&" : "?") + qs;
  }

  const options = { method, headers: { ...headers }, signal };
  if (body !== undefined) {
    if (body instanceof FormData || body instanceof URLSearchParams || body instanceof Blob) {
      options.body = body;
    } else {
      options.headers["Content-Type"] = "application/json";
      options.body = JSON.stringify(body);
    }
  }

  const res = await fetch(url, options);
  const isJson = (res.headers.get("content-type") || "").includes("application/json");
  const data = res.status === 204 ? null : await (isJson ? res.json() : res.text()).catch(() => null);

  if (!res.ok) {
    const detail = data && typeof data === "object" && "detail" in data ? data.detail : data;
    throw new ApiError(res.status, detail || `Request failed (${res.status})`, res);
  }
  return data;
}

const api = {
  request: apiRequest,
  get: (path, opts) => apiRequest(path, { ...opts, method: "GET" }),
  post: (path, body, opts) => apiRequest(path, { ...opts, method: "POST", body }),
  put: (path, body, opts) => apiRequest(path, { ...opts, method: "PUT", body }),
  patch: (path, body, opts) => apiRequest(path, { ...opts, method: "PATCH", body }),
  delete: (path, opts) => apiRequest(path, { ...opts, method: "DELETE" }),
};

// ---- Polling that pauses while the browser tab is hidden ----
// Calls fn every `ms` while the page is visible; when the tab becomes visible
// again it runs fn immediately (if `refreshOnVisible`) and resumes the timer.
// Returns a stop() function.
function visibleInterval(fn, ms, { refreshOnVisible = true } = {}) {
  let timer = null;
  const start = () => {
    if (timer === null) timer = setInterval(fn, ms);
  };
  const pause = () => {
    if (timer !== null) {
      clearInterval(timer);
      timer = null;
    }
  };
  const onVisibility = () => {
    if (document.hidden) {
      pause();
    } else {
      if (refreshOnVisible) fn();
      start();
    }
  };
  document.addEventListener("visibilitychange", onVisibility);
  if (!document.hidden) start();
  return () => {
    pause();
    document.removeEventListener("visibilitychange", onVisibility);
  };
}

// ---- On-demand script loading (for heavy libraries used by a single tab) ----
const _scriptPromises = new Map();

function loadScript(src) {
  if (!_scriptPromises.has(src)) {
    _scriptPromises.set(src, new Promise((resolve, reject) => {
      const el = document.createElement("script");
      el.src = src;
      el.async = false; // preserve execution order between dependent scripts
      el.onload = () => resolve();
      el.onerror = () => {
        _scriptPromises.delete(src); // allow a retry later
        el.remove();
        reject(new Error(`Failed to load ${src}`));
      };
      document.head.appendChild(el);
    }));
  }
  return _scriptPromises.get(src);
}

// Load scripts in order (each may depend on the previous one).
async function loadScripts(...srcs) {
  for (const src of srcs) await loadScript(src);
}
