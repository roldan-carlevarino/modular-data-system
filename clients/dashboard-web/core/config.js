// ============================================================
// CONFIG — single source of truth for the backend URL.
// Loaded first (not deferred) so every other script can use API_BASE.
//
// Override for local development (persists in localStorage):
//   ?api=http://localhost:8000   -> use that backend
//   ?api=default                 -> back to production
// ============================================================

const API_BASE_DEFAULT = "https://api-dashboard-production-fc05.up.railway.app";
const API_BASE_STORAGE_KEY = "dashboard.apiBase";

const API_BASE = (() => {
  try {
    const override = new URLSearchParams(window.location.search).get("api");
    if (override === "default") {
      localStorage.removeItem(API_BASE_STORAGE_KEY);
    } else if (override && /^https?:\/\//i.test(override)) {
      localStorage.setItem(API_BASE_STORAGE_KEY, override);
    }
    const stored = localStorage.getItem(API_BASE_STORAGE_KEY);
    return (stored || API_BASE_DEFAULT).replace(/\/+$/, "");
  } catch {
    return API_BASE_DEFAULT;
  }
})();

if (API_BASE !== API_BASE_DEFAULT) {
  console.info(`[config] Using API_BASE override: ${API_BASE} (reset with ?api=default)`);
}
