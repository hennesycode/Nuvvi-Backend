# Inventario: alcance, integridad y validación

Cada registro de inventario pertenece a una **empresa** (`Company`), incluidas
las preferencias y los predeterminados; empresas del mismo tenant no comparten
registros. El `company_id` identifica la empresa autorizada y determina el
ambiente MATIAS. La membresía activa de tenant sigue concediendo acceso a las
empresas de ese tenant según la política existente del portal; no es una lista
de permisos individuales por empresa.

## Capas de protección multiempresa

1. **Dominio (`apps/inventory/domain.py` + `models.clean`)**: toda escritura con
   `save()` valida que el padre, el almacén, la ubicación padre y los
   predeterminados pertenezcan a la misma empresa; impide ciclos, profundidad
   excesiva, padres inactivos y desactivar entidades con dependencias activas.
   No depende del serializador ni del motor de base de datos.
2. **API (`serializers.py`)**: valida formato de entrada y devuelve errores por
   campo reutilizando las mismas reglas de dominio. La API nunca sustituye la
   validación de dominio.
3. **Base de datos**: índices únicos por empresa, índices únicos condicionales
   emulados con columnas generadas (MySQL) y claves foráneas compuestas por
   empresa. Ver detalle abajo.

`models.save()` no protege `QuerySet.update()`, `bulk_create()` ni SQL directo:
esas vías quedan cubiertas por las restricciones de base de datos en MySQL.

## Migraciones

`0001_initial` crea las tablas con `company_id`. `0002_mysql_integrity` añade en
MySQL los índices únicos que Django omite por ser condicionales, mediante
columnas generadas `STORED` (un índice único sobre una expresión condicional no
existe en MySQL). `0003_verify_company_schema` rechaza bases con el esquema
anterior por tenant: no se reasignan registros por deducción.

`0004_mysql_tenant_fks` (MySQL/InnoDB) añade claves foráneas compuestas:

- categoría `(company_id, parent_id) → categoría (company_id, id)`
- ubicación `(company_id, warehouse_id) → almacén (company_id, id)`
- ubicación `(warehouse_id, parent_id) → ubicación (warehouse_id, id)`
- preferencias `(company_id, default_warehouse_id/default_unit_id) → empresa + almacén/unidad`

Estas claves impiden referencias cruzadas incluso para escritores que omiten el
ORM. InnoDB exige un índice único en las columnas referenciadas; por eso la
misma migración crea los índices `(company_id, id)` y `(warehouse_id, id)`.

**Antes de desplegar 0004 sobre una base con datos de inventario**, verificar que
no existan referencias cruzadas; si existen, la migración falla (fail-closed) y
debe reconciliarse manualmente con revisión:

```sql
SELECT c.id, c.company_id, c.parent_id
FROM inventory_product_category c
JOIN inventory_product_category p ON p.id = c.parent_id
WHERE c.company_id <> p.company_id;

SELECT l.id, l.company_id, l.warehouse_id
FROM inventory_storage_location l
JOIN inventory_warehouse w ON w.id = l.warehouse_id
WHERE l.company_id <> w.company_id;

SELECT l.id, l.warehouse_id, l.parent_id
FROM inventory_storage_location l
JOIN inventory_storage_location p ON p.id = l.parent_id
WHERE l.warehouse_id <> p.warehouse_id;

SELECT s.company_id, s.default_warehouse_id, s.default_unit_id
FROM inventory_settings s
LEFT JOIN inventory_warehouse w ON w.id = s.default_warehouse_id
LEFT JOIN inventory_unit u ON u.id = s.default_unit_id
WHERE (w.id IS NOT NULL AND w.company_id <> s.company_id)
   OR (u.id IS NOT NULL AND u.company_id <> s.company_id);
```

Los `ALTER TABLE` de MySQL no son transaccionales: si una migración falla a
mitad, inspeccionar el esquema y reconciliarlo antes de reintentar. `0004` es
reversible (`migrate inventory 0003`), pero en producción se prefiere corregir
hacia adelante.

**No reescribir una migración ya aplicada.** El historial se validó en MySQL 8.4:
aplicación desde base vacía, actualización desde `main` (versión anterior) con
datos existentes, reversión y reaplicación de `0004`, y segunda ejecución sin
cambios.

## MySQL validado

- Imagen declarada del proyecto: `mysql:8.4` (LTS) en `docker-compose.local.yml`.
- Versión efectiva de las pruebas: **8.4.13**, `utf8mb4`, colación
  `utf8mb4_0900_ai_ci`, `sql_mode` estricto
  (`STRICT_TRANS_TABLES,NO_ZERO_IN_DATE,NO_ZERO_DATE,ERROR_FOR_DIVISION_BY_ZERO,NO_ENGINE_SUBSTITUTION`).
- **Pendiente de confirmación:** la base de producción la aprovisiona Dokploy y
  no está declarada en `docker-compose.yml`; debe confirmarse la versión, el
  motor (MySQL vs MariaDB) y la colación del destino antes del despliegue.
- MariaDB se rechaza explícitamente en `0002` hasta validar su tipo UUID y la
  semántica de columnas generadas; no se ha probado.

## Concurrencia

Las escrituras de la API e inicialización bloquean la fila `Tenant`
(`SELECT ... FOR UPDATE`) antes de validar y escribir, de modo que dos
solicitudes de la misma empresa se serializan. Otros escritores directos deben
respetar el mismo protocolo o apoyarse en las restricciones de base de datos.

Pruebas ejecutadas en MySQL (no aplican a SQLite, que no prueba bloqueo por fila
ni las claves compuestas):

- inicialización simultánea: una sola configuración, un solo almacén y una sola
  ubicación predeterminada;
- creación simultánea del mismo código de almacén, del mismo código de ubicación
  y del mismo nombre de categoría bajo el mismo padre: una creación y un rechazo;
- cambios simultáneos de predeterminados: ambos responden y queda exactamente uno;
- la base rechaza duplicados de predeterminados, nombres de categoría/marca y
  referencias cruzadas entre empresas aunque se omita el ORM.

`SQLite` conserva la validación de dominio, pero **no** las claves compuestas ni
el bloqueo por fila; sus pruebas no sustituyen la validación en MySQL.

## Limitaciones que permanecen fuera de la base de datos

- **Ciclos y profundidad jerárquica**: no son expresables con claves foráneas ni
  `CHECK` en MySQL/SQLite; los valida exclusivamente la capa de dominio
  (`domain.validate_hierarchy`).
- **Padre/almacén activo y desactivación de entidades con dependencias**: reglas
  de dominio. `QuerySet.update()`, `bulk_create()` y SQL directo pueden omitirlas;
  en MySQL las referencias cruzadas y los duplicados siguen bloqueados por las
  restricciones, pero no estas reglas de estado.
- **MariaDB**: no validado. `0002` se detiene explícitamente para evitar asumir
  compatibilidad del tipo UUID y de las columnas generadas.
- **Producción**: la versión/colación del MySQL de Dokploy debe confirmarse antes
  de aplicar las migraciones; no está declarada en el repositorio.

Antes de `0002`, si la base ya tuviera datos, comprobar que no existan
predeterminados duplicados ni nombres de categoría/marca duplicados por empresa y
padre; el índice único fallaría y la migración se detendría.

## Desactivación de entidades relacionadas

Una categoría con subcategorías activas, un almacén predeterminado o con
ubicaciones activas, una ubicación predeterminada o con sububicaciones activas,
y una unidad predeterminada no pueden desactivarse. La regla se aplica tanto en
el endpoint `toggle-active` como en `save()` (dominio).

## Auditoría

La auditoría de mutaciones es obligatoria: ante fallo se revierte la escritura y
la API devuelve 503. Se registran empresa, ID, campos modificados y efectos
seguros, sin valores sensibles ni credenciales.

## Listados

Las listas usan `count`, `next`, `previous` y `results`; aceptan `page`,
`page_size` (máximo 100), `search` por nombre e `is_active`. La inicialización
no reactiva registros desactivados y devuelve `created.warnings` cuando falta
una unidad predeterminada; en ese caso `initialized_at` permanece vacío.

## Productos, variantes y precios (Fase 03.3.2)

Cada producto, variante, impuesto, imagen, histórico y política pertenece a una
**empresa**. Las referencias (categoría, marca, unidad, atributo, valor,
almacén, ubicación y producto de la variante) se validan por empresa en el
servicio y en la base (MySQL).

### Reglas de dominio y servicios

- **SKU único por empresa** entre todas las variantes (activas o no). El SKU
  manual se normaliza a mayúsculas y cumple `[A-Z0-9][A-Z0-9._-]{0,59}`. La
  generación automática usa `InventorySettings.sku_prefix` y
  `sku_next_number`, en formato `PREFIX-000001`.
- **Concurrencia de SKU:** la escritura bloquea la fila `Tenant` y luego
  `InventorySettings` (`select_for_update`); incrementar el consecutivo y crear
  la variante ocurre en la misma transacción, por lo que dos solicitudes
  simultáneas no repiten SKU ni números.
- **Combinaciones:** `combination_key` es la lista ordenada de IDs de valores
  (`10-12`) y es única por producto. Un producto simple tiene exactamente una
  variante interna (`is_default=True`, clave vacía); uno con variantes exige un
  valor por cada atributo declarado y no admite variante predeterminada.
- **Código de barras:** opcional, `[A-Za-z0-9._-]{4,64}` y único por empresa
  cuando no está vacío. La comparación es insensible a mayúsculas para que
  SQLite y la colación `utf8mb4_0900_ai_ci` de MySQL se comporten igual.
- **Precios:** `Decimal` y `ROUND_HALF_UP` a 4 decimales. `base_price`,
  `final_price = base*(1+Σrate/100)+Σfixed`, `tax_amount = final-base` y
  `margin_percent = (base-cost)/base*100`. Los modos son directo (con o sin
  impuesto incluido), recargo (`base=cost*(1+markup/100)`) y margen
  (`base=cost/(1-margin/100)`, margen estrictamente menor a 100). Al cambiar
  impuestos se recalculan todas las variantes y se registra histórico.
- **Impuestos:** `taxed` admite impuestos; `exempt` y `excluded` exigen lista
  vacía (al cambiar el comportamiento se limpian y se recalcula). La tarifa y el
  valor fijo los define el payload; de MATIAS solo se leen `id`, `code` y
  `name_taxe` del catálogo sincronizado, sin llamadas de red durante la
  escritura.
- **Costos:** visibles para `owner`, `admin`, `warehouse` y `accountant`;
  ocultos (`null`) para `readonly`, `cashier` y `developer`. La escritura de
  productos exige rol de gestión de inventario.
- **Stock:** solo `min_stock`, `max_stock`, `reorder_point`, almacén/ubicación
  preferidos. Lotes, series y vencimiento se rechazan (`400`) hasta una fase
  posterior; el stock no es editable en producto ni variante.
- **Imágenes:** máximo 8 por producto y 8 MB por archivo; JPEG/PNG/WebP
  verificados con Pillow, re-codificados a WebP sin metadatos (máx. 1600 px) y
  miniatura de 320 px. Se guarda checksum SHA-256. Una sola imagen principal por
  producto (transacción). `ProductImage.delete()` programa el borrado de los
  archivos con `transaction.on_commit`, nunca antes del commit.
- **Archivos:** no se expone URL pública. `GET
  /api/inventory/products/{id}/images/{image_id}/file/` exige autenticación,
  resuelve la imagen dentro de la empresa activa y responde `FileResponse`
  privado (`Cache-Control: private, no-store`).
- **Auditoría:** creación, actualización, cambio de estado, duplicación y
  operaciones de imágenes registran `AuditLog`. Si `write_audit_log` devuelve
  `None`, la transacción se revierte y la API responde `503`.

### Migración `0006_products_mysql_integrity`

Solo MySQL/InnoDB (MariaDB se rechaza de forma explícita). Añade:

- columnas generadas `STORED` + índice único para código de barras no vacío
  (`company_id`, `_inv_barcode_key`), variante predeterminada única
  (`_inv_default_product`) e imagen principal única (`_inv_primary_product`);
- índices únicos `(company_id, id)` en producto, variante, marca y atributo,
  necesarios como destino de las claves compuestas;
- claves foráneas compuestas `(company_id, ...)` para producto→categoría,
  marca y unidad; uso→producto y atributo; variante→producto; valor de
  atributo→variante y atributo; impuesto→producto; imagen→producto;
  histórico→producto y variante; política→producto, almacén y ubicación.

**Antes de desplegar 0006**, verificar que no existan datos que violen las
nuevas restricciones (la migración falla y no reasigna datos):

```sql
SELECT p.id, p.company_id, p.category_id, p.brand_id, p.unit_id
FROM inventory_product p
LEFT JOIN inventory_product_category c ON c.id = p.category_id
LEFT JOIN inventory_product_brand b ON b.id = p.brand_id
LEFT JOIN inventory_unit u ON u.id = p.unit_id
WHERE (c.id IS NOT NULL AND c.company_id <> p.company_id)
   OR (b.id IS NOT NULL AND b.company_id <> p.company_id)
   OR (u.id IS NOT NULL AND u.company_id <> p.company_id);

SELECT company_id, sku, COUNT(*) FROM inventory_product_variant
GROUP BY company_id, sku HAVING COUNT(*) > 1;
SELECT company_id, barcode, COUNT(*) FROM inventory_product_variant
WHERE barcode <> '' GROUP BY company_id, barcode HAVING COUNT(*) > 1;
SELECT product_id, COUNT(*) FROM inventory_product_variant
WHERE is_default GROUP BY product_id HAVING COUNT(*) > 1;
SELECT product_id, COUNT(*) FROM inventory_product_image
WHERE is_primary GROUP BY product_id HAVING COUNT(*) > 1;
SELECT v.id, v.company_id, v.product_id FROM inventory_product_variant v
JOIN inventory_product p ON p.id = v.product_id WHERE v.company_id <> p.company_id;
```

La migración es reversible (`migrate inventory 0005`); se validó en MySQL 8.4
desde base vacía, reversión y reaplicación. En SQLite se omite por completo: no
admite añadir restricciones con `ALTER TABLE` y su protección equivalente es la
capa de dominio/servicio.

### Limitaciones conocidas de esta fase

- SQLite no aplica las claves compuestas ni las columnas generadas; las pruebas
  de base de datos de esta fase se ejecutan en MySQL.
- La colación de MySQL hace que el código de barras y el SKU (normalizado)
  comparen sin distinguir mayúsculas; la API replica esa semántica.
- Si falla la auditoría después de escrituras de imagen, la fila se revierte,
  pero los archivos recién guardados pueden quedar huérfanos en el
  almacenamiento; su limpieza es una tarea operativa pendiente.
- La duplicación no copia archivos de imagen ni bodegas/lotes (no existen aún);
  genera SKU nuevos y deja el producto duplicado inactivo.
- La eliminación de una variante con histórico arrastra su histórico
  (`CASCADE`); no se conserva para ventas ya emitidas porque aún no existe el
  módulo de documentos.
