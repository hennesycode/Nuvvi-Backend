# Existencias

`POST stock-movements/` crea un borrador con `movement_type` (`initial`, `in`,
`out`), `reason` y `lines` con `variant`, `location` y `quantity` positiva
(tres decimales). Cada pareja variante/ubicación aparece una sola vez.
`POST stock-movements/{id}/confirm/` aplica todas las líneas atómicamente;
`POST stock-movements/{id}/reverse/` recibe `reason` y genera un movimiento
compensatorio confirmado. Revertir una entrada puede fallar si ya se consumió
el saldo. El saldo inicial solo procede si no existen movimientos anteriores
para esa pareja. Nunca se permite saldo negativo, independientemente de las
preferencias antiguas.

La secuencia se asigna al confirmar, por empresa, bajo bloqueo del tenant.
La fecha efectiva es exclusivamente `confirmed_at`, generada por el servidor
al confirmar: no se aceptan fechas de usuario ni retroactividad. Las listas
de movimientos y saldos están paginadas; admiten `variant` y `location`.
Movimientos también admite `status`, `movement_type`, `date_from` y `date_to`
(fechas de confirmación). No incluye compras, ventas ni valoración.

Cada unidad tiene `quantity_precision` de 0 a 3 (por defecto 3); si el
producto carece de unidad se permiten tres decimales. La precisión vigente se
comprueba al confirmar. Se guardan `confirmed_by`, referencia, observaciones y
saldo anterior y posterior por línea. La referencia no tiene efecto fiscal.

`GET stock-kardex/?variant=ID` devuelve líneas confirmadas o revertidas con
cantidades firmadas y saldos por ubicación. Admite `location`, `warehouse`,
`date_from`, `date_to`, `movement_type`, `search` y `ordering=sequence` o
`-sequence`, además de paginación. `opening_balance` agrega todo el stock de
la variante en el alcance de ubicación/almacén antes de `date_from`; sin fecha
inicial es cero. Los filtros de tipo y búsqueda solo filtran filas, no la
apertura. Los saldos antes/después de cada línea pertenecen a su ubicación,
no representan un acumulado global ni necesariamente la fila visible anterior.

Los agregados se calculan en servidor antes de paginar. `opening_balance` es
el saldo anterior a `date_from`; `total_entries` y `total_exits` suman las
cantidades positivas y negativas respectivamente en el período inclusivo, con
reversiones según su signo efectivo. `closing_balance` es apertura más entradas
menos salidas hasta `date_to` (o hasta el presente si no se indica).
`current_balance` incluye todo el historial confirmado hasta el presente,
independientemente de las fechas. Todos respetan empresa, variante, ubicación
y almacén; `movement_type` y `search` solo filtran las filas y no estos
agregados. Así una búsqueda o tipo no altera artificialmente el saldo físico.
Las cifras son cadenas decimales con tres posiciones.

Los servicios de escritura ejecutan sus transacciones bajo el bloqueo del
tenant. Los managers públicos de movimientos, líneas y saldos rechazan
`update`, `delete`, `bulk_update` y `bulk_create` en QuerySets, incluso para
borradores. La mutación legítima se hace mediante los servicios.

En MySQL, la migración 0010 agrega claves foráneas compuestas para que las
líneas y saldos referencien movimiento, variante y ubicación de su misma
empresa, y para la empresa de `reversal_of`. En otros motores estas claves
adicionales no se crean. Las protecciones ORM pueden eludirse mediante
`_base_manager`, `save()` directo de un saldo, SQL directo u otros procesos;
no garantizan por sí solas que el saldo coincida con el libro. Limitar los
permisos de escritura directa y utilizar los servicios. La DDL de
MySQL no es transaccional; antes de desplegar la migración conviene verificar
que no haya referencias cruzadas heredadas, pues causarán un fallo.
Las reversiones usan la cantidad histórica aunque la precisión de la unidad
haya cambiado; la precisión actual se valida únicamente en movimientos nuevos.
