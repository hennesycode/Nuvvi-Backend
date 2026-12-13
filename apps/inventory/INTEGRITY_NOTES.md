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
