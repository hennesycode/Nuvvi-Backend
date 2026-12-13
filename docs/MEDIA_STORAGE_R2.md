# NUVVI Media Storage (Fase 03.3.2.1)

Infraestructura centralizada de imágenes: **Cloudflare R2 + CDN/Worker + Pillow + Django**.
Todas las imágenes dinámicas de NUVVI se guardan en R2; MySQL solo conserva metadatos.

> Estado: implementado y probado localmente con backend en memoria. **No se han creado
> el bucket, dominios ni credenciales**, y no se ha desplegado nada. La prueba contra el
> bucket real queda pendiente de que se provisionen credenciales (nunca por chat).

## 1. Arquitectura

```
Frontend (JWT) → API Django → valida permisos + procesa (Pillow) → R2 (S3 API)
                                  │
                                  └─ MediaAsset (MySQL): claves, tamaños, checksum, visibilidad
Frontend ← /api/inventory/.../file/ (proxy autenticado) ← R2
          (futuro) media.nuvvi.cloud Worker + CDN ← R2 para URLs firmadas
```

* **Una sola cubeta** (`nuvvi-production`) mientras iniciemos; privado/público y
  sandbox/producción se separan por prefijo lógico de objeto y se controlan en el Worker.
* Aislamiento estricto por `Company`; claves con UUID inmutables.
* Backend `memory` solo para desarrollo/pruebas. En producción `MEDIA_STORAGE_BACKEND=r2`
  y `MEDIA_STORAGE_REQUIRED=true`; si falta configuración la app falla al iniciar.
* No hay fallback silencioso a disco: `MEDIA_LOCAL_FALLBACK` se documenta pero el código
  no escribe imágenes en `MEDIA_ROOT`.

## 2. Bucket único y dominios

Mientras iniciemos usamos **una sola cubeta**: `nuvvi-production`. No se crean cuatro
buckets ni se expone el bucket por dominio directo. La separación se hace por prefijo:

| Prefijo | Contenido | Acceso |
|---|---|---|
| `sandbox/private/companies/...` | Imágenes privadas de pruebas | Worker privado con firma |
| `sandbox/public/companies/...` | Logos públicos de pruebas | Worker público (solo prefijo `public/`) |
| `production/private/companies/...` | Imágenes privadas de clientes | Worker privado con firma |
| `production/public/companies/...` | Logos autorizados | Worker público (solo prefijo `public/`) |

Dominios: `media.nuvvi.cloud` (privado, Worker; rechaza cualquier clave que no empiece
por `{environment}/private/`) y `assets.nuvvi.cloud` (público, Worker; rechaza cualquier
clave que no empiece por `{environment}/public/`).
**No habilitar `r2.dev` ni acceso público directo al bucket.**

Creación (con Wrangler):

```bash
npx wrangler r2 bucket create nuvvi-production
```

Un único token de R2 con permiso de lectura/escritura **solo** sobre `nuvvi-production`.
CORS (solo si el navegador accede directo; el flujo normal usa la API): únicamente el
origen de la aplicación, métodos `GET, HEAD`, cabeceras `Authorization, Content-Type`.

## 3. Organización de objetos

```
{environment}/{private|public}/companies/{company_uuid}/
  inventory/products/{product_id}/{image_uuid}/thumbnail.webp
                                              medium.webp
                                              full.webp
  inventory/categories/...   inventory/brands/...
  branding/logos/{image_uuid}/logo.webp
  contacts/...  users/avatars/{image_uuid}/avatar.webp  services/...
```

Variantes por perfil (lado mayor, sin ampliar, proporción intacta, WebP):

| Perfil | Variantes | Uso |
|---|---|---|
| product | thumbnail 160/q80, medium 640/q85, full 1600/q90 | Productos |
| logo | logo 1024 lossless | Identidad |
| avatar | avatar 256/q85 | Perfiles |

EXIF se aplica (orientación) y luego se descarta; se conserva alfa; los logos usan
WebP lossless. Límites: 15 MB, 40 MP, solo JPEG/PNG/WebP, contenido verificado con Pillow.

## 4. Variables de entorno (Dokploy)

Copiar el bloque de `.env.example` (sección `NUVVI MEDIA STORAGE`). Reglas:

* Credenciales R2 **solo backend**; jamás en variables `VITE_*`, repositorio o navegador.
* Un token de R2 limitado a `nuvvi-production` (rotar si se separan buckets después).
* `MEDIA_SIGNING_SECRET` debe ser aleatorio (32+ bytes) y distinto por ambiente.
* `MEDIA_STORAGE_REQUIRED=true` en producción; la aplicación falla cerrada si falta R2.
* `MEDIA_PRIVATE_BASE_URL`/`MEDIA_PUBLIC_BASE_URL` solo cuando el Worker/dominio exista.

## 5. Worker de entrega privada (ejemplo, no desplegado)

El Worker valida la firma **antes** de consultar caché o R2; así un acierto de caché no
elude permisos. El backend genera `?exp=<unix>&sig=<hmac_sha256(key\n exp\n visibility)>`.

```js
// wrangler.toml: [[r2_buckets]] binding = "MEDIA_PRIVATE" bucket_name = "nuvvi-production"
export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);
    const key = decodeURIComponent(url.pathname.replace(/^\//, ""));
    const exp = Number(url.searchParams.get("exp") || 0);
    const sig = url.searchParams.get("sig") || "";
    if (!key || !/^(sandbox|production)\/private\/companies\/[0-9a-f-]{36}\//.test(key) || exp < Math.floor(Date.now() / 1000)) {
      return new Response("No autorizado", { status: 403 });
    }
    const enc = new TextEncoder();
    const cryptoKey = await crypto.subtle.importKey(
      "raw", enc.encode(env.MEDIA_SIGNING_SECRET),
      { name: "HMAC", hash: "SHA-256" }, false, ["sign"]
    );
    const digest = await crypto.subtle.sign("HMAC", cryptoKey, enc.encode(`${key}\n${exp}\nprivate`));
    const expected = [...new Uint8Array(digest)].map((b) => b.toString(16).padStart(2, "0")).join("");
    if (!safeEqual(expected, sig)) {
      return new Response("No autorizado", { status: 403 });
    }
    const cache = caches.default;
    const cacheKey = new Request(url.toString(), request);
    let response = await cache.match(cacheKey);
    if (!response) {
      const object = await env.MEDIA_PRIVATE.get(key);
      if (!object) return new Response("No encontrado", { status: 404 });
      response = new Response(object.body, {
        headers: {
          "Content-Type": object.httpMetadata?.contentType || "image/webp",
          "Cache-Control": "private, max-age=60",
          "X-Content-Type-Options": "nosniff",
        },
      });
      ctx.waitUntil(cache.put(cacheKey, response.clone()));
    }
    return response;
  },
};

function safeEqual(a, b) {
  if (a.length !== b.length) return false;
  let diff = 0;
  for (let i = 0; i < a.length; i += 1) diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return diff === 0;
}
```

* Ruta pública: `assets.nuvvi.cloud` se sirve con un Worker (misma cubeta) que **solo**
  acepta claves `*/public/*`; no se conecta un dominio personalizado directo al bucket.
* Rotación de `MEDIA_SIGNING_SECRET`: cambiar en backend y Worker a la vez; las URLs
  anteriores dejan de valer (TTL por defecto 300 s).

## 6. Integración con Productos

`ProductImage` conserva el contrato (`id`, `alt_text`, `is_primary`, `width`, `height`) y
añade `asset` (FK a `MediaAsset`). La carga usa `MediaService`; el archivo se sirve por
`/api/inventory/products/{id}/images/{image_id}/file/?variant=thumbnail|medium|full`
(proxy autenticado, `Cache-Control: private, no-store`). El frontend pide miniaturas en
listados y `full` solo en el detalle, con deduplicación de solicitudes concurrentes.

Imágenes locales heredadas: `ProductImage` sin `asset` sigue sirviéndose desde disco
hasta migrarlas:

```bash
python manage.py migrate
python manage.py migrate_legacy_media --dry-run
python manage.py migrate_legacy_media
python manage.py migrate_legacy_media --delete-local   # solo tras verificar la copia
```

El comando es idempotente, conserva el original hasta confirmar la variante `full` y
registra errores sin detener el resto. No se debe ejecutar `--delete-local` sin backup.

## 7. API central

| Método | Ruta | Descripción |
|---|---|---|
| POST | `/api/media/images/?company_id=` | multipart `image`, `module`, `object_id` (opcional), `visibility` |
| GET | `/api/media/assets/{uuid}/?company_id=` | Metadatos |
| GET | `/api/media/assets/{uuid}/file/?variant=&company_id=` | Binario autenticado |
| GET | `/api/media/assets/{uuid}/url/?variant=&company_id=` | URL firmada (si CDN configurado) |
| DELETE | `/api/media/assets/{uuid}/?company_id=` | Elimina objetos y registro |

Solo `branding.logos` puede publicarse; escrituras requieren rol de gestión de inventario
(Titular/Owner/Admin/Warehouse). Un activo de otra empresa responde 404/403 sin filtrar datos.

## 8. Rendimiento y caché

* Variantes por uso; listados solo piden `thumbnail` (160 px).
* Proxy privado: `Cache-Control: private, no-store`; el Worker privado valida firma en
  cada solicitud y cachea como máximo 60 s tras autenticar.
* Público: `public, max-age=31536000, immutable` (claves con UUID no se reemplazan).
* Frontend: `loading="lazy"`, `decoding="async"`, skeleton y dedupe en vuelo.

## 9. Verificación local ejecutada

* `python manage.py test apps.media apps.inventory.test_products` → **104 pruebas OK**
  (procesador PNG/JPEG/EXIF/alfa/lossless, límites, storage R2 con Stubber, compensación,
  URLs HMAC, API, permisos, mismo tenant, integración ProductImage).
* Migraciones aplican en MySQL (guardas `vendor`) y SQLite de pruebas.
* Pendiente: prueba real contra `nuvvi-production`, métricas de latencia/CDN, Worker desplegado
  y regresión MySQL 8.4.13 con el entorno del lead (requiere credenciales/DB aislada).

## 10. Publicación (no ejecutar aún)

1. Crear la cubeta única `nuvvi-production` y un token limitado a ella.
2. Configurar dominios y desplegar el Worker; probar firma/expirados/caché.
3. Definir variables en Dokploy y reiniciar el backend (falla cerrada si falta algo).
4. Ejecutar `migrate` y `migrate_legacy_media`; verificar muestras y checksums.
5. Regresión completa (backend MySQL, frontend, Playwright) y backup externo.
6. Revisar `autoDeploy` y confirmar autorización antes de publicar en `main`.
