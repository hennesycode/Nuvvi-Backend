import assert from "node:assert/strict";
import test from "node:test";

import worker from "../src/index.js";
import { hmacHex, isValidObjectKey, verifySignedRequest } from "../src/verify.js";

const SECRET = "test-signing-secret";
const COMPANY = "8bca12cc-520a-4f92-9ac9-76760888d94a";
const ASSET = "3f5a2c1e-9b7d-4e2a-8c6f-1a2b3c4d5e6f";
const KEY = `sandbox/private/companies/${COMPANY}/inventory/products/3/${ASSET}/full.webp`;
const ORIGIN = "https://nuvvi.cloud";
const BYTES = new TextEncoder().encode("webp-bytes");

function fakeCaches() {
  const store = new Map();
  return {
    store,
    default: {
      async match(request) {
        const hit = store.get(request.url);
        return hit ? hit.clone() : null;
      },
      async put(request, response) {
        store.set(request.url, response.clone());
      },
    },
  };
}

function envFactory({ object = BYTES, secret = SECRET } = {}) {
  const stats = { gets: 0 };
  const env = {
    MEDIA_SIGNING_SECRET: secret,
    ALLOWED_ORIGIN: ORIGIN,
    MEDIA_URL_MAX_TTL_SECONDS: "300",
    NUVVI_MEDIA: {
      async get(key) {
        stats.gets += 1;
        if (key !== KEY || !object) return null;
        return { body: object, httpMetadata: { contentType: "image/webp" } };
      },
    },
  };
  return { env, stats };
}

async function signedUrl({ expOffset = 120, signature, exp } = {}) {
  const expires = exp ?? Math.floor(Date.now() / 1000) + expOffset;
  const sig = signature ?? (await hmacHex(SECRET, `${KEY}\n${expires}\nprivate`));
  return `https://media.nuvvi.cloud/${KEY}?exp=${expires}&sig=${sig}`;
}

async function run(url, { method = "GET", origin = ORIGIN, envInfo = envFactory() } = {}) {
  const pending = [];
  const headers = origin ? { Origin: origin } : {};
  const response = await worker.fetch(new Request(url, { method, headers }), envInfo.env, {
    waitUntil: (promise) => pending.push(promise),
  });
  await Promise.all(pending);
  return { response, stats: envInfo.stats };
}

test("URL firmada válida entrega la imagen y usa la caché", async () => {
  globalThis.caches = fakeCaches();
  const url = await signedUrl();
  const first = await run(url);
  assert.equal(first.response.status, 200);
  assert.equal(first.response.headers.get("Content-Type"), "image/webp");
  assert.equal(first.response.headers.get("Cache-Control"), "private, no-store");
  assert.equal(first.response.headers.get("Access-Control-Allow-Origin"), ORIGIN);
  assert.equal(first.stats.gets, 1);
  assert.equal(await first.response.text(), "webp-bytes");
  const cached = globalThis.caches.store.values().next().value;
  assert.match(cached.headers.get("Cache-Control"), /max-age=86400/);

  const info = envFactory();
  const second = await run(url, { envInfo: info });
  assert.equal(second.response.status, 200);
  assert.equal(second.stats.gets, 0, "la segunda lectura debe salir de Cache API");
});

test("firma inválida se rechaza antes de R2", async () => {
  globalThis.caches = fakeCaches();
  const url = await signedUrl({ signature: "0".repeat(64) });
  const result = await run(url);
  assert.equal(result.response.status, 403);
  assert.equal(result.stats.gets, 0);
});

test("URL vencida se rechaza", async () => {
  globalThis.caches = fakeCaches();
  const url = await signedUrl({ exp: Math.floor(Date.now() / 1000) - 5 });
  const result = await run(url);
  assert.equal(result.response.status, 403);
  assert.equal(result.stats.gets, 0);
});

test("TTL mayor a 300 s se rechaza", async () => {
  globalThis.caches = fakeCaches();
  const url = await signedUrl({ expOffset: 1000 });
  const result = await run(url);
  assert.equal(result.response.status, 403);
  assert.equal(result.stats.gets, 0);
});

test("solo se permiten GET y HEAD", async () => {
  globalThis.caches = fakeCaches();
  const url = await signedUrl();
  const result = await run(url, { method: "POST" });
  assert.equal(result.response.status, 405);
  assert.equal(result.response.headers.get("Allow"), "GET, HEAD");
});

test("HEAD responde sin cuerpo", async () => {
  globalThis.caches = fakeCaches();
  const url = await signedUrl();
  const result = await run(url, { method: "HEAD" });
  assert.equal(result.response.status, 200);
  assert.equal(await result.response.text(), "");
});

test("objeto inexistente responde 404", async () => {
  globalThis.caches = fakeCaches();
  const url = await signedUrl();
  const result = await run(url, { envInfo: envFactory({ object: null }) });
  assert.equal(result.response.status, 404);
});

test("claves con traversal o formato inválido se rechazan", async () => {
  globalThis.caches = fakeCaches();
  const badKey = "sandbox/private/companies/../../etc/passwd.webp";
  const exp = Math.floor(Date.now() / 1000) + 60;
  const sig = await hmacHex(SECRET, `${badKey}\n${exp}\nprivate`);
  const url = `https://media.nuvvi.cloud/${badKey}?exp=${exp}&sig=${sig}`;
  const result = await run(url);
  assert.equal(result.response.status, 403);
  assert.equal(isValidObjectKey(badKey), false);
});

test("CORS no se concede a orígenes no autorizados", async () => {
  globalThis.caches = fakeCaches();
  const url = await signedUrl();
  const result = await run(url, { origin: "https://evil.example" });
  assert.equal(result.response.status, 200);
  assert.equal(result.response.headers.get("Access-Control-Allow-Origin"), null);
});

test("sin secreto configurado responde 503", async () => {
  globalThis.caches = fakeCaches();
  const url = await signedUrl();
  const result = await run(url, { envInfo: envFactory({ secret: "" }) });
  assert.equal(result.response.status, 503);
});

test("verifySignedRequest detecta manipulación de la clave", async () => {
  const exp = Math.floor(Date.now() / 1000) + 60;
  const sig = await hmacHex(SECRET, `${KEY}\n${exp}\nprivate`);
  const tampered = KEY.replace("/full.webp", "/thumbnail.webp");
  const verdict = await verifySignedRequest({ key: tampered, exp, sig, secret: SECRET });
  assert.equal(verdict.ok, false);
  assert.equal(verdict.status, 403);
});
