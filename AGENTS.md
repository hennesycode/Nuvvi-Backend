# Reglas del backend para MATIAS API

Estas instrucciones complementan el `AGENTS.md` del workspace Nuvvi. Aplican a todo trabajo de integración MATIAS en este repositorio Django.

## Contexto obligatorio

- Activa y sigue la skill `matias-api-ubl21` en toda tarea relacionada con MATIAS.
- Consulta los paquetes relevantes de `../.claude/skills/matias-api-ubl21/references/`; para facturas, empieza por `invoicing-pos-notes.md`, para autenticación/ambientes por `quickstart-auth-sandbox.md` y para respuestas/reintentos por `troubleshooting-errors.md`.
- Fuentes oficiales vigentes: documentación <https://docs.matias-api.com/docs/intro/>, Swagger <https://api-v2.matias-api.com/api/docs>, Postman <https://documenter.getpostman.com/view/8699065/2s9YyvBLby> y OpenAPI <https://docs.matias-api.com/openapi.json>. Verifica en ellas rutas, campos y respuestas antes de implementarlos.
- La app utiliza Django/DRF. No apliques ejemplos Node.js/TypeScript literalmente: adapta la integración a Python y a la arquitectura existente.

## Obligación permanente (desde la Fase 04.2)

- Toda funcionalidad de facturación (impuestos, descuentos, medios de pago, numeración, notas, estructuras monetarias, validación DIAN, PDF/XML/CUFE) exige consultar la skill y contrastar el contrato oficial antes de escribir código.
- Verifica en la documentación vigente `allowance_charges`, `tax_totals`, `legal_monetary_totals` y `payments`; no asumas equivalencias no documentadas (por ejemplo, `tax_exclusive_amount` no siempre es la suma de líneas).
- El motor monetario vive en `apps/invoicing/money.py`, usa `Decimal` y redondeo HALF_UP; el frontend replica el cálculo, pero el backend recalcula todo antes de persistir.
- No inventes catálogos ni identificadores fiscales: resuélvelos desde MATIAS o desde los catálogos sincronizados.

## Reglas de implementación

- Mantén las llamadas a MATIAS en el backend y reutiliza `apps/dian` y sus servicios, modelos, serializers, vistas y permisos existentes. No dupliques clientes HTTP ni lógica de proveedores.
- Revisa `apps/dian/INTEGRATION_NOTES.md` antes de ampliar preparación, consultas, aceptación o emisión. Sus gates y limitaciones son intencionales: no los desactives ni habilites emisión solo para hacer pasar una prueba.
- El frontend nunca debe recibir el token MATIAS ni llamar directamente al proveedor.
- Resuelve el ambiente, URL, token y `client_uuid` mediante la conexión MATIAS autorizada para la empresa y el usuario. Mantén aislamiento por tenant y por ambiente.
- Sandbox: `https://sandbox-api.matias-api.com/api/ubl2.1`. Producción: solo la URL específica asignada por MATIAS; sin inferencias ni fallback.
- Envía `Authorization: Bearer …`, `Accept: application/json` y `Content-Type: application/json` según corresponda al contrato oficial.
- Usa `Decimal` para dinero, bases, impuestos y totales; sigue precisión y redondeo del contrato vigente.
- Usa UUID v4 para idempotencia cuando el endpoint lo admita y persiste la operación en los modelos existentes. No asumas que repetir HTTP es seguro.
- No registres tokens, datos de autenticación, certificados, payloads completos con PII ni respuestas sensibles en logs. Aplica redacción y permisos existentes.

## Fallos y seguridad fiscal

- Distingue `401`, `404` durante login, `409`, `422`, `500`, `503`, timeout y respuestas ambiguas.
- Ante `409`, timeout, `500` o `503` de emisión, no cambies el consecutivo ni generes un documento nuevo. Consulta primero el estado con una ruta confirmada en la documentación actual.
- No interpretes un HTTP exitoso como aceptación DIAN. Aplica solo el criterio de aceptación confirmado oficialmente y por `INTEGRATION_NOTES.md`; no registres consumo si el documento no cumple ese criterio.
- Mantén comportamiento fail-closed ante contrato, esquema, estado DIAN, autorización o configuración no verificados. No habilites producción sin revisión y autorización explícitas.

## Pruebas

- Añade pruebas aisladas con respuestas mockeadas; no llames a Producción.
- Cubre aislamiento por tenant/ambiente, permisos, cabeceras, UUID/idempotencia y errores/reintentos pertinentes.
- Ejecuta las pruebas focalizadas de `apps/dian` y las áreas afectadas, y revisa el diff antes de finalizar. Conserva cambios locales preexistentes.

## Estándares permanentes de NUVVI

Además de las reglas MATIAS, aplican las del `AGENTS.md` raíz. Para inventario:

- Un solo motor (`apps/inventory`). Reutiliza `StockBalance`, `StockMovement`, `StockMovementLine` y `stock_services`; no crees tablas ni servicios de existencias paralelos.
- Toda mutación de stock pasa por servicios transaccionales con bloqueo de tenant, idempotencia, auditoría, secuencia por empresa y validación de empresa/ubicación/estado.
- Prohibido permitir saldos negativos. Un producto/variante sin disponibilidad no puede consumirse.
- Movimientos y traslados confirmados son inmutables; se corrigen con reversión auditable.
- Los traslados conservan el inventario total: solo cambian la distribución entre ubicaciones.
- Las migraciones locales se aplican sobre MySQL 8.4.13 (`nuvvi_dev`); las pruebas usan bases aisladas dentro del mismo servidor. No uses `--fake` ni edites `django_migrations`.
- Docker: un único `docker-compose.local.yml` con `nuvvi-backend`, `nuvvi-frontend`, `nuvvi-mysql`, `nuvvi-redis`. No crees contenedores nuevos por fase.
- Pruebas: durante el desarrollo ejecuta solo el área afectada; al cerrar la fase, una regresión completa.
