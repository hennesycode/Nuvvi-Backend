/**
 * NUVVI Media Storage — Worker privado de Cloudflare.
 *
 * Archivo único para el panel de Cloudflare (Workers → Quick Edit) o Wrangler.
 * Binding: NUVVI_MEDIA → bucket nuvvi-production
 * Secret:  MEDIA_SIGNING_SECRET (mismo valor que el backend)
 * Vars:    ALLOWED_ORIGIN=https://nuvvi.cloud
 *          MEDIA_URL_MAX_TTL_SECONDS=300
 *
 * Contrato de URL:
 *   https://media.nuvvi.cloud/{environment}/private/companies/{company_uuid}/.../{variant}.webp
 *     ?exp=<unix>&sig=<hex(hmac_sha256(secret, `${key}\n${exp}\nprivate`))>
 *
 * Solo GET/HEAD. La firma y la expiración se validan ANTES de tocar Cache API o R2.
 * No se registran URLs, firmas ni secretos.
 */

const UUID = "[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}";
const KEY_PATTERN = new RegExp(
  `^(sandbox|production)/private/companies/${UUID}/[A-Za-z0-9][A-Za-z0-9/_.-]*\\.webp$`
);
const DEFAULT_MAX_TTL = 300;
// Claves inmutables/versionadas: la firma se valida en cada solicitud.
const CACHE_SECONDS = 86400;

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
  maxTtl = DEFAULT_MAX_TTL,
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

function corsHeaders(request, env) {
  const headers = new Headers();
  headers.set("Vary", "Origin");
  const origin = request.headers.get("Origin");
  const allowed = env.ALLOWED_ORIGIN || "";
  if (origin && allowed && origin === allowed) {
    headers.set("Access-Control-Allow-Origin", origin);
  }
  return headers;
}

function errorResponse(status, detail, request, env, extra = {}) {
  const headers = corsHeaders(request, env);
  headers.set("Content-Type", "application/json; charset=utf-8");
  headers.set("Cache-Control", "no-store");
  headers.set("X-Content-Type-Options", "nosniff");
  for (const [name, value] of Object.entries(extra)) headers.set(name, value);
  return new Response(JSON.stringify({ detail }), { status, headers });
}

function clientResponse(body, sourceHeaders, request, env) {
  const headers = new Headers(sourceHeaders);
  headers.set("Cache-Control", "private, no-store");
  headers.set("Referrer-Policy", "no-referrer");
  headers.set("X-Content-Type-Options", "nosniff");
  const origin = request.headers.get("Origin");
  const allowed = env.ALLOWED_ORIGIN || "";
  if (origin && allowed && origin === allowed) {
    headers.set("Access-Control-Allow-Origin", origin);
  } else {
    headers.delete("Access-Control-Allow-Origin");
  }
  headers.set("Vary", "Origin");
  return new Response(body, { status: 200, headers });
}

export default {
  async fetch(request, env, ctx) {
    if (request.method !== "GET" && request.method !== "HEAD") {
      return errorResponse(405, "Método no permitido.", request, env, { Allow: "GET, HEAD" });
    }
    if (!env.NUVVI_MEDIA) {
      return errorResponse(503, "Almacenamiento no disponible.", request, env);
    }
    const url = new URL(request.url);
    let key = "";
    try {
      key = decodeURIComponent(url.pathname.replace(/^\/+/, ""));
    } catch {
      return errorResponse(403, "No autorizado.", request, env);
    }
    const exp = Number(url.searchParams.get("exp") || 0);
    const sig = url.searchParams.get("sig") || "";
    const maxTtl = Number(env.MEDIA_URL_MAX_TTL_SECONDS || DEFAULT_MAX_TTL);
    const verdict = await verifySignedRequest({
      key,
      exp,
      sig,
      secret: env.MEDIA_SIGNING_SECRET,
      maxTtl: Number.isFinite(maxTtl) && maxTtl > 0 ? maxTtl : DEFAULT_MAX_TTL,
    });
    if (!verdict.ok) {
      if (verdict.reason === "configuration") {
        return errorResponse(503, "Configuración incompleta.", request, env);
      }
      return errorResponse(403, "No autorizado.", request, env);
    }

    const cache = caches.default;
    const cacheKey = new Request(`https://${url.host}/${key}`, { method: "GET" });
    let stored = await cache.match(cacheKey);
    if (!stored) {
      const object = await env.NUVVI_MEDIA.get(key);
      if (!object) return errorResponse(404, "No encontrado.", request, env);
      const headers = new Headers(corsHeaders(request, env));
      headers.set("Content-Type", object.httpMetadata?.contentType || "image/webp");
      headers.set("Cache-Control", `max-age=${CACHE_SECONDS}`);
      headers.set("X-Content-Type-Options", "nosniff");
      stored = new Response(object.body, { status: 200, headers });
      ctx.waitUntil(cache.put(cacheKey, stored.clone()));
    }
    const body = request.method === "HEAD" ? null : stored.body;
    return clientResponse(body, stored.headers, request, env);
  },
};
