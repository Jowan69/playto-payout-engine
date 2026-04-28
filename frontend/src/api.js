// Base URL is read from VITE_API_BASE at build time, with a sensible local
// dev default. In Vercel/Render set VITE_API_BASE=https://your-api.example.com
const API_BASE = import.meta.env.VITE_API_BASE || "http://localhost:8000";

function apiUrl(path) {
  return `${API_BASE}${path}`;
}

async function request(path, { method = "GET", merchantId, body, idempotencyKey } = {}) {
  const headers = { "Content-Type": "application/json" };
  if (merchantId) headers["X-Merchant-Id"] = merchantId;
  if (idempotencyKey) headers["Idempotency-Key"] = idempotencyKey;

  const res = await fetch(apiUrl(path), {
    method,
    headers,
    body: body ? JSON.stringify(body) : undefined,
  });

  let data = null;
  try {
    data = await res.json();
  } catch {
    /* no JSON body, e.g. 204 */
  }

  if (!res.ok) {
    const err = new Error(data?.detail || data?.error || `HTTP ${res.status}`);
    err.status = res.status;
    err.data = data;
    throw err;
  }
  return { data, replayed: res.headers.get("X-Idempotent-Replayed") === "true" };
}

export const api = {
  listMerchants: () => request("/api/v1/merchants").then((r) => r.data),
  getMe: (merchantId) => request("/api/v1/me", { merchantId }).then((r) => r.data),
  listPayouts: (merchantId) =>
    request("/api/v1/payouts", { merchantId }).then((r) => r.data),
  createPayout: (merchantId, body, idempotencyKey) =>
    request("/api/v1/payouts", {
      method: "POST",
      merchantId,
      body,
      idempotencyKey,
    }),
 tick: () => request("/api/v1/_tick", { method: "POST" }).then((r) => r.data),
};

export function formatRupees(paise) {
  // Format paise (BigInt-safe range for normal payouts) as ₹X,XX,XXX.YY
  const sign = paise < 0 ? "-" : "";
  const abs = Math.abs(paise);
  const rupees = Math.floor(abs / 100);
  const p = abs % 100;
  // Indian numbering grouping: 12,34,56,789
  const rupeesStr = rupees.toString();
  let formatted;
  if (rupeesStr.length <= 3) {
    formatted = rupeesStr;
  } else {
    const last3 = rupeesStr.slice(-3);
    const rest = rupeesStr.slice(0, -3);
    formatted = rest.replace(/\B(?=(\d{2})+(?!\d))/g, ",") + "," + last3;
  }
  return `${sign}₹${formatted}.${p.toString().padStart(2, "0")}`;
}

export function uuidv4() {
  if (crypto && crypto.randomUUID) return crypto.randomUUID();
  // Fallback for older browsers
  return "xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx".replace(/[xy]/g, (c) => {
    const r = (Math.random() * 16) | 0;
    const v = c === "x" ? r : (r & 0x3) | 0x8;
    return v.toString(16);
  });
}
