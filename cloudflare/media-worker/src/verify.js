/**
 * Verificación de URLs firmadas de NUVVI Media Storage.
 * Formato: <key>?exp=<unix>&sig=<hmac_sha256_hex(secret, `${key}\n${exp}\nprivate`)>
 */
const UUID = "[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}";
const KEY_PATTERN = new RegExp(
  `^(sandbox|production)/private/companies/${UUID}/[A-Za-z0-9][A-Za-z0-9/_.-]*\\.webp$`
);

export function isValidObjectKey(key) {
  if (typeof key !== "string" || !key || key.length > 512) return false;
  if (key.includes("..") || key.includes("//") || key.includes("\\")) return false;
  if (key.startsWith("/") || key.endsWith("/")) return false;
  return KEY_PATTERN.test(key);
}

export function timingSafeEqual(a, b) {
  if (typeof a !== "string" || typeof b !== "string" || a.length !== b.length) return false;
  let diff = 0;
  for (let i = 0; i < a.length; i += 1) diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return diff === 0;
}

export async function hmacHex(secret, message) {
  const encoder = new TextEncoder();
  const key = await crypto.subtle.importKey(
    "raw",
    encoder.encode(secret),
    { name: "HMAC", hash: "SHA-256" },
    false,
    ["sign"]
  );
  const digest = await crypto.subtle.sign("HMAC", key, encoder.encode(message));
  return [...new Uint8Array(digest)].map((byte) => byte.toString(16).padStart(2, "0")).join("");
}

export async function verifySignedRequest({
  key,
  exp,
  sig,
  secret,
  now = Math.floor(Date.now() / 1000),
  maxTtl = 300,
}) {
  if (!secret) return { ok: false, status: 503, reason: "configuration" };
  if (!isValidObjectKey(key)) return { ok: false, status: 403, reason: "key" };
  if (!Number.isInteger(exp) || exp <= now) return { ok: false, status: 403, reason: "expired" };
  if (exp - now > maxTtl + 5) return { ok: false, status: 403, reason: "ttl" };
  if (typeof sig !== "string" || !/^[0-9a-f]{64}$/i.test(sig)) {
    return { ok: false, status: 403, reason: "signature" };
  }
  const expected = await hmacHex(secret, `${key}\n${exp}\nprivate`);
  if (!timingSafeEqual(expected, sig.toLowerCase())) {
    return { ok: false, status: 403, reason: "signature" };
  }
  return { ok: true, status: 200 };
}
