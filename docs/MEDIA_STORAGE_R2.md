# NUVVI Media Storage (Fase 03.3.2.1)

Infraestructura centralizada de imágenes: **Cloudflare R2 + Worker + Cache API + Pillow + Django**.
MySQL solo conserva metadatos; los binarios nunca se guardan en el servidor.

## 1. Infraestructura configurada (manual)

| Elemento | Valor |
|---|---|
| Bucket R2 (único, privado) | `nuvvi-production` |
| Worker | `nuvvi-media-production` |
| Binding R2 | `NUVVI_MEDIA` |
| Secreto del Worker | `MEDIA_SIGNING_SECRET` |
| Dominio | `media.nuvvi.cloud` |
| Código del Worker | `cloudflare/media-worker/` de este repositorio |
| Backend | Django + boto3 (API S3 de R2) |

No se crean buckets adicionales, no se habilita `r2.dev` y el bucket no se expone por
dominio directo: todo pasa por el Worker, que solo permite lectura (`GET`/`HEAD`).

## 2. Organización y versionado de objetos

```
{environment}/{private}/companies/{company_uuid}/
  inventory/products/{product_id}/{asset_uuid}/thumbnail.webp
  inventory/products/{product_id}/{asset_uuid}/medium.webp
  inventory/products/{product_id}/{asset_uuid}/full.webp
  inventory/categories/...   inventory/brands/...
  branding/logos/{asset_uuid}/logo.webp
  contacts/...  users/avatars/{asset_uuid}/avatar.webp  services/...
```

* `{environment}` es `sandbox` o `production` (se deriva de la empresa).
* `{company_uuid}` es el identificador inmutable de Company: aislamiento estricto.
* `{asset_uuid}` es la versión inmutable del contenido. Un reemplazo crea un nuevo
  activo (nuevo UUID y nuevas claves) y solo elimina el anterior cuando la transacción
  confirma; por eso las URLs no se pisan entre versiones.
* Hoy solo se usan prefijos `private/`; la entrega pública está **deshabilitada**
  (`MEDIA_ALLOW_PUBLIC_ASSETS=false`) hasta que exista un dominio público aprobado.

Variantes (lado mayor, sin ampliar, proporción intacta, WebP):

| Perfil | Variantes | Uso |
|---|---|---|
| product | thumbnail 160/q80, medium 640/q85, full 1600/q90 | Productos |
| logo | logo 1024 lossless | Identidad |
| avatar | avatar 256/q85 | Perfiles |

EXIF se aplica y luego se descarta; se conserva alfa; los logos usan WebP lossless.
Límites: 15 MB, 40 MP, solo JPEG/PNG/WebP, contenido verificado con Pillow. Los uploads
aceptados se procesan en memoria; no hay persistencia de imágenes en `MEDIA_ROOT`.

## 3. Flujo de carga y entrega

```
Frontend (JWT) → API Django → permisos + Pillow (WebP, variantes, EXIF) → boto3 → R2
                                     │
                                     └─ MediaAsset (MySQL): claves, tamaños, checksum, company
Frontend ← proxy autenticado /api/inventory/.../file/?variant=...   ← R2
Navegador/CDN ← media.nuvvi.cloud Worker (URL firmada + Cache API) ← R2
```

* El proxy autenticado (`Cache-Control: private, no-store`) mantiene el flujo actual
  de Productos sin exponer URLs.
* `GET /api/media/assets/{uuid}/url/?variant=...&company_id=...` entrega una URL firmada
  para `media.nuvvi.cloud` cuando el Worker está configurado.
* El backend firma con HMAC-SHA256: `sig = hex(hmac(secret, "{key}\n{exp}\nprivate"))`.
  TTL por defecto y máximo: **300 s**. El Worker rechaza `exp` vencido o TTL > 300 s
  (+5 s de tolerancia de reloj).
* El Worker valida firma, expiración y formato de clave **antes** de consultar
  `caches.default` o `NUVVI_MEDIA`; un acierto de caché nunca omite la autorización.
  La caché se indexa por la clave canónica (sin `sig`) durante 60 s; la respuesta al
  navegador es `private, no-store`.

## 4. Worker versionado

Directorio: `cloudflare/media-worker/`

```
media-worker/
├── wrangler.toml          # nombre, binding NUVVI_MEDIA, bucket, vars no secretas
├── package.json           # node --test
├── src/index.js           # GET/HEAD, HMAC, Cache API, sin logs de URL/secreto
├── src/verify.js          # firma, expiración, claves válidas, comparación constante
├── test/worker.test.mjs   # 11 pruebas
└── README.md
```

Despliegue (no ejecutado en esta fase):

```bash
cd "Nuvvi BACKEND/cloudflare/media-worker"
npx wrangler login
npx wrangler secret put MEDIA_SIGNING_SECRET   # mismo valor que el backend
npx wrangler deploy
```

Después, asociar `media.nuvvi.cloud` como Custom Domain del Worker. `wrangler.toml` ya
declara `NUVVI_MEDIA → nuvvi-production`, `workers_dev = false`, `ALLOWED_ORIGIN` y
`MEDIA_URL_MAX_TTL_SECONDS=300`. El secreto no está en el repositorio.

## 5. Variables de entorno definitivas (Dokploy Backend)

```env
MEDIA_STORAGE_BACKEND=r2
MEDIA_STORAGE_REQUIRED=true
MEDIA_LOCAL_FALLBACK=false
MEDIA_KEEP_ORIGINAL=false

R2_ACCOUNT_ID=...
R2_ACCESS_KEY_ID=...
R2_SECRET_ACCESS_KEY=...
R2_ENDPOINT_URL=              # opcional; se deriva de R2_ACCOUNT_ID
R2_REGION=auto
R2_BUCKET=nuvvi-production

MEDIA_PRIVATE_BASE_URL=https://media.nuvvi.cloud
MEDIA_PUBLIC_BASE_URL=
MEDIA_ALLOW_PUBLIC_ASSETS=false
MEDIA_URL_TTL_SECONDS=300
MEDIA_URL_MAX_TTL_SECONDS=300
MEDIA_SIGNING_SECRET=...      # mismo valor que el secreto del Worker

IMAGE_OUTPUT_FORMAT=WEBP
IMAGE_MAX_UPLOAD_MB=15
IMAGE_MAX_PIXELS=40000000
IMAGE_WEBP_QUALITY=90
IMAGE_WEBP_METHOD=6
IMAGE_THUMBNAIL_SIZE=160
IMAGE_THUMBNAIL_QUALITY=80
IMAGE_MEDIUM_SIZE=640
IMAGE_MEDIUM_QUALITY=85
IMAGE_FULL_SIZE=1600
IMAGE_FULL_QUALITY=90
IMAGE_LOGO_SIZE=1024
IMAGE_AVATAR_SIZE=256
```

El Worker requiere además `MEDIA_SIGNING_SECRET` (secret) y `ALLOWED_ORIGIN`
(por defecto `https://nuvvi.cloud`). Nunca usar variables `VITE_*` para secretos.

## 6. API e integración

| Método | Ruta | Descripción |
|---|---|---|
| POST | `/api/media/images/?company_id=` | multipart `image`, `module`, `object_id`, `visibility` (privada) |
| GET | `/api/media/assets/{uuid}/?company_id=` | Metadatos |
| GET | `/api/media/assets/{uuid}/file/?variant=&company_id=` | Binario autenticado |
| GET | `/api/media/assets/{uuid}/url/?variant=&company_id=` | URL firmada (300 s) |
| DELETE | `/api/media/assets/{uuid}/?company_id=` | Elimina objetos y registro |
| POST | `/api/inventory/products/{id}/images/{image_id}/replace/` | Reemplazo seguro de imagen de producto |

Productos usa `MediaAsset` mediante `ProductImage.asset`; conserva el contrato de API,
sirve `thumbnail|medium|full` y mantiene imágenes locales heredadas hasta migrarlas.
El reemplazo sube el nuevo contenido, actualiza la misma fila (id/posición/principal) y
solo entonces elimina el activo anterior, tras el commit.

## 7. Pruebas ejecutadas

| Suite | Resultado |
|---|---|
| `manage.py test apps.media` | **29 OK** |
| `manage.py test apps.media apps.inventory.test_products` | **106 OK** (8 skipped) |
| `manage.py test apps.inventory apps.media` | **136 OK** (15 skipped) |
| Worker `node --test` | **11 OK** |
| `makemigrations --check` | No changes detected |
| Frontend `npm test` / `npm run build` | 24/24 / OK |

Cubierto: PNG/JPEG/WebP, alfa, orientación EXIF, metadatos, tamaños, bombas de
descompresión, límites, compensación ante fallo de R2, R2 con Stubber, HMAC, firma
inválida, vencida, TTL excesivo, método no permitido, CORS denegado, caché (una sola
lectura R2 en dos solicitudes), aislamiento por empresa y mismo tenant, reemplazo y
eliminación, y ausencia de escritura en disco.

## 8. Pendiente antes de publicar

1. Desplegar el Worker y probar el bucket real (no se hace en esta fase).
2. Ejecutar `migrate` y `migrate_legacy_media --dry-run` en el entorno autorizado.
3. Regresión MySQL 8.4.13 (la CLI local no accede al MySQL aislado; se usó SQLite).
4. Repetir Playwright con backend/frontend levantados y R2 Sandbox/producción.
5. Verificar logs de Cloudflare/Dokploy sin URLs firmadas ni secretos.
6. Backup externo y revisión de `autoDeploy` antes de publicar en `main`.
