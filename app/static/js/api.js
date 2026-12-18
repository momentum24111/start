const headers = { "Content-Type": "application/json" };

async function request(path, options = {}) {
  const response = await fetch(path, { cache: "no-store", ...options });
  if (!response.ok) {
    const data = await response.json().catch(() => ({}));
    throw new Error(data.detail || `Request failed: ${response.status}`);
  }
  return response.json();
}

export const api = {
  getConfig: () => request("/api/config"),
  saveConfig: (config) => request("/api/config", { method: "PUT", headers, body: JSON.stringify(config) }),
  getSettings: () => request("/api/settings"),
  saveSettings: (settings) => request("/api/settings", { method: "PUT", headers, body: JSON.stringify(settings) }),
  getThemes: () => request("/api/themes"),
  getLanguages: () => request("/api/languages"),
  cacheFavicon: (url) => request("/api/favicon", { method: "POST", headers, body: JSON.stringify({ url }) }),
  fetchBookmarkMetadata: (url, { signal } = {}) =>
    request("/api/bookmark-metadata", { method: "POST", headers, body: JSON.stringify({ url }), signal }),
  restartApp: () => request("/api/restart", { method: "POST", headers, body: "{}" }),
  getBrowserExtensionTokens: () => request("/api/settings/browser-extension/tokens"),
  createBrowserExtensionToken: (label) =>
    request("/api/settings/browser-extension/tokens", {
      method: "POST",
      headers,
      body: JSON.stringify({ label })
    }),
  revokeBrowserExtensionToken: (id) =>
    request(`/api/settings/browser-extension/tokens/${encodeURIComponent(id)}/revoke`, {
      method: "POST",
      headers,
      body: "{}"
    }),
  renameBrowserExtensionToken: (id, label) =>
    request(`/api/settings/browser-extension/tokens/${encodeURIComponent(id)}/rename`, {
      method: "POST",
      headers,
      body: JSON.stringify({ label })
    }),
  getAgentAccess: () => request("/api/settings/agent-access"),
  createAgentAccessToken: (label) =>
    request("/api/settings/agent-access/tokens", {
      method: "POST",
      headers,
      body: JSON.stringify({ label })
    }),
  revokeAgentAccessToken: (id) =>
    request(`/api/settings/agent-access/tokens/${encodeURIComponent(id)}/revoke`, {
      method: "POST",
      headers,
      body: "{}"
    })
};
