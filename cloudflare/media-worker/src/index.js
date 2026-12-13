/**
 * Worker privado de NUVVI Media Storage.
 * - Solo GET/HEAD.
 * - Valida firma HMAC y expiración antes de consultar Cache API o R2.
 * - Sirve variantes WebP optimizadas desde el binding NUVVI_MEDIA.
 * - No registra URLs firmadas ni secretos.
 */
import { verifySignedRequest } from "./verify.js";

const DEFAULT_MAX_TTL = 300;
// 24 h para claves versionadas e inmutables; la firma se valida en cada solicitud.
const CACHE_SECONDS = 86400;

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
