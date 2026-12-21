# NUVVI 04.5.1 — Operación: Sandbox, respaldo y despliegue

Documento operativo. No contiene secretos. Sustituir valores entre `<>` por los del entorno autorizado.

## 1. Matias Sandbox real (procedimiento exacto)

1. Crear/entrar a la cuenta Sandbox en `https://sandbox-auth.matias-api.com/` (cuenta independiente de Producción).
2. Verificar el correo de la cuenta. Sin verificación, `POST /auth/login` responde 404.
3. Generar un Personal Access Token:
   - `POST https://sandbox-api.matias-api.com/api/ubl2.1/tokens` autenticado con el token de sesión.
   - Body: `{"name": "Nuvvi Sandbox", "expires_in_days": 365}`.
   - El PAT se muestra una sola vez. Guardarlo solo en el gestor de secretos / panel admin de NUVVI.
4. En NUVVI (admin → **Conexión proveedor**):
   - Ambiente: `sandbox`.
   - URL base: `https://sandbox-api.matias-api.com/api/ubl2.1`.
   - Pegar el PAT y usar **Probar conexión** (consulta de solo lectura).
   - Verificar: servidor, autenticación, empresa principal, multiempresa y membresía.
5. Vincular la empresa/subcuenta de prueba (`CompanyProviderLink` con `matias_client_uuid`) y registrar resolución de prueba con `/resolutions`.
6. Habilitar emisión Sandbox únicamente cuando la conexión y el alistamiento estén verificados:
   - `MATIAS_INVOICE_EMISSION_ENABLED=True`
   - `MATIAS_SANDBOX_EMISSION_ENABLED=True`
   - `MATIAS_PRODUCTION_EMISSION_ENABLED=False`
   - `INVOICE_EMISSION_SIMULATOR=False`
7. Ejecutar una factura de prueba desde NUVVI y verificar:
   - Respuesta MATIAS y `IsValid=true` / `StatusCode=00`.
   - Documento visible en la plataforma Sandbox.
   - Recuperación de PDF/XML/adjuntos.
   - Movimiento de inventario y cupo una sola vez.
8. Registros a conservar: número, CUFE, UUID, tamaños, SHA-256 y fechas. No emitir documentos fiscales reales.

Notas Sandbox:
- `GET /acquirer` y `GET /numbering-range` no están disponibles; usar datos manuales y resoluciones de prueba.
- El simulador local nunca sustituye una prueba Sandbox real.

## 2. Respaldo documental independiente

Comandos (backend):

```bash
python manage.py backup_invoice_documents --dest /backups/nuvvi-documentos
python manage.py restore_invoice_documents --source /backups/nuvvi-documentos/<fecha> \
  --restore-objects --restore-metadata
```

- El respaldo genera `manifest.json` con metadatos, SHA-256, configuración visual y marca.
- Los objetos se guardan por hash (`objects/<sha256>.<ext>`), sin duplicar binarios.
- La restauración verifica SHA-256 antes de reescribir objetos o recrear metadatos.
- Programar una copia diaria y conservar una réplica fuera del bucket principal (R2 independiente o almacenamiento externo).
- Probar la restauración al menos una vez antes de producción comercial.
- No aplicar purgas automáticas de retención hasta contar con aprobación jurídica.

## 3. Despliegue (Dokploy / producción)

Servicios requeridos (`docker-compose.yml` backend):
- `backend` (daphne ASGI para HTTP + WebSocket, healthcheck `/api/health/`)
- `worker` (Celery worker)
- `beat` (Celery beat, una sola instancia)
- `mysql` 8.4.13
- `redis`

Frontend: repositorio propio con `Dockerfile` + `nginx.conf` (SPA y `env-config.js`).

Variables críticas (nombres existentes):
- `DJANGO_SETTINGS_MODULE`, `DJANGO_SECRET_KEY`, `DJANGO_ALLOWED_HOSTS`, `ENVIRONMENT`
- `DATABASE_URL` o `MYSQL_*`
- `REDIS_URL`
- `MATIAS_ENCRYPTION_KEY`, `MATIAS_API_PRODUCTION_BASE_URL`
- `MATIAS_INVOICE_EMISSION_ENABLED=False`, `MATIAS_SANDBOX_EMISSION_ENABLED`, `MATIAS_PRODUCTION_EMISSION_ENABLED=False`
- `INVOICE_EMISSION_SIMULATOR=False`
- `INVOICE_DOCUMENT_AUTO_RECOVERY=True`, `INVOICE_DOCUMENT_URL_TTL=300`
- `MEDIA_STORAGE_BACKEND=r2`, `MEDIA_STORAGE_REQUIRED=true`, `R2_*`, `MEDIA_PRIVATE_BASE_URL`, `MEDIA_SIGNING_SECRET`
- `DOCUMENTS_LOCAL_ROOT` solo si se usa disco local (no en producción con R2).

Checklist previo:
1. Migraciones aplicadas.
2. Backend, worker y beat arriba; healthcheck OK.
3. Redis y MySQL persistentes.
4. R2 privado accesible y documentos servidos por URL firmada.
5. Simulador deshabilitado.
6. Producción fiscal deshabilitada hasta autorización.
7. Respaldo y restauración probados.
