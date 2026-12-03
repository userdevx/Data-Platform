// Typed API client. Every call goes to the backend, which stores all
// application data in the Data Engine. The browser keeps only the
// session token, in sessionStorage, never application data.

/** @typedef {{entity_id:string, category:string, data_type:string, content:any, unit:string, updated_at:string}} DataRecord */
/** @typedef {{entity_id:string, name:string, sha256:string, size:number, updated_at:string}} StoredFile */

let token = sessionStorage.getItem("session") || "";

async function call(method, path, body, raw = false) {
  const headers = token ? { Authorization: `Bearer ${token}` } : {};
  if (body !== undefined && !raw) headers["Content-Type"] = "application/json";
  const response = await fetch(path, {
    method,
    headers,
    body: body === undefined ? undefined : raw ? body : JSON.stringify(body),
  });
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || `Request failed (${response.status})`);
  return data;
}

export const api = {
  signedIn: () => Boolean(token),
  register(username, password) { return call("POST", "/api/auth/register", { username, password }); },
  async login(username, password) {
    token = (await call("POST", "/api/auth/login", { username, password })).token;
    sessionStorage.setItem("session", token);
  },
  async logout() {
    try { await call("POST", "/api/auth/logout"); } finally { token = ""; sessionStorage.removeItem("session"); }
  },
  /** @returns {Promise<DataRecord[]>} */
  listRecords(category) { return call("GET", category ? `/api/records?category=${encodeURIComponent(category)}` : "/api/records"); },
  createRecord(record) { return call("POST", "/api/records", record); },
  deleteRecord(entityId) { return call("DELETE", `/api/records/${encodeURIComponent(entityId)}`); },
  /** @returns {Promise<StoredFile[]>} */
  listFiles() { return call("GET", "/api/files"); },
  uploadFile(file) { return call("PUT", `/api/files/${encodeURIComponent(file.name)}`, file, true); },
};
