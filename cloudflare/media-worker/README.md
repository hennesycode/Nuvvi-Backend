# nuvvi-media-worker

Worker privado de NUVVI Media Storage. Entrega **solo lectura** de variantes WebP
desde el bucket único `nuvvi-production`, validando una URL firmada antes de
consultar la caché o R2.

## Infraestructura asumida (ya configurada manualmente)

| Elemento | Valor |
|---|---|
| Bucket R2 | `nuvvi-production` |
| Worker | `nuvvi-media-production` |
| Binding R2 | `NUVVI_MEDIA` |
| Secreto | `MEDIA_SIGNING_SECRET` |
| Dominio | `media.nuvvi.cloud` |

## Contrato de URL

El backend genera:

```
https://media.nuvvi.cloud/{environment}/private/companies/{company_uuid}/.../full.webp?exp=<unix>&sig=<hex>
```

`signature = HMAC-SHA256(MEDIA_SIGNING_SECRET, `${key}\n${exp}\nprivate`)` en hexadecimal.
`exp` debe estar en el futuro y no superar 300 s (+5 s de tolerancia).

## Despliegue (no ejecutado en esta fase)

```bash
cd "Nuvvi BACKEND/cloudflare/media-worker"
npx wrangler login
npx wrangler secret put MEDIA_SIGNING_SECRET   # mismo valor que el backend
npx wrangler deploy
```

Luego, en Cloudflare → Workers → `nuvvi-media-production` → Custom Domains, asociar
`media.nuvvi.cloud`. El `wrangler.toml` ya declara:

- `NUVVI_MEDIA` → `nuvvi-production`
- `workers_dev = false`
- `ALLOWED_ORIGIN` (CORS restringido, sin `*`)
- `MEDIA_URL_MAX_TTL_SECONDS = "300"`

No se habilita `r2.dev`, no se expone el bucket por dominio directo y no se registra
el secreto en el repositorio.

## Seguridad

- Solo `GET` y `HEAD`; cualquier otro método responde `405`.
- Firma y expiración se validan **antes** de `caches.default.match` y de `NUVVI_MEDIA.get`.
- Comparación HMAC en tiempo constante.
- El Worker no escribe en R2 ni en el bucket.
- No hay `console.log` de URLs, firmas ni secretos.
- Error de configuración (sin secreto/binding) responde `503` sin detalles internos.
- Respuesta al navegador: `Cache-Control: private, no-store`; la Cache API guarda una
  copia por clave canónica durante **24 h** (objetos versionados e inmutables) **después**
  de autorizar cada solicitud. La autorización se revalida en cada petición.

## Pruebas

```bash
cd "Nuvvi BACKEND/cloudflare/media-worker"
node --test
```

Cubren: firma válida, firma inválida, URL vencida, TTL excesivo, método no permitido,
clave inexistente, `HEAD`, intento de traversal, CORS permitido/denegado y reutilización
de la Cache API (una sola lectura a R2 en dos solicitudes).
