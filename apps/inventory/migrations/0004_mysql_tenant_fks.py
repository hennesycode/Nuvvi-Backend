"""Claves foráneas compuestas por empresa para MySQL.

Django crea claves foráneas de una sola columna, por lo que una empresa podía
referenciar el padre, el almacén o el predeterminado de otra empresa escribiendo
directamente en la base de datos. Las claves compuestas ``(company_id, id)``
impiden esas referencias cruzadas también para escritores que no pasan por el ORM.

MySQL/InnoDB exige un índice único en las columnas referenciadas; por eso se añaden
índices únicos auxiliares ``(company_id, id)`` y ``(warehouse_id, id)``.

SQLite no permite añadir restricciones con ``ALTER TABLE``; en ese motor la
protección equivalente es la capa de dominio (``models.clean``) y está documentada
como limitación en ``INTEGRITY_NOTES.md``.
"""
from django.db import migrations


def create_constraints(apps, editor):
    if editor.connection.vendor != "mysql":
        return
    statements = [
        "ALTER TABLE `inventory_warehouse` ADD UNIQUE KEY `inv_uq_company_warehouse` (`company_id`, `id`)",
        "ALTER TABLE `inventory_unit` ADD UNIQUE KEY `inv_uq_company_unit` (`company_id`, `id`)",
        "ALTER TABLE `inventory_product_category` "
        "ADD UNIQUE KEY `inv_uq_company_category` (`company_id`, `id`), "
        "ADD CONSTRAINT `inv_fk_category_company_parent` "
        "FOREIGN KEY (`company_id`, `parent_id`) "
        "REFERENCES `inventory_product_category` (`company_id`, `id`)",
        "ALTER TABLE `inventory_storage_location` "
        "ADD UNIQUE KEY `inv_uq_company_location` (`company_id`, `id`), "
        "ADD UNIQUE KEY `inv_uq_warehouse_location` (`warehouse_id`, `id`), "
        "ADD CONSTRAINT `inv_fk_location_company_warehouse` "
        "FOREIGN KEY (`company_id`, `warehouse_id`) "
        "REFERENCES `inventory_warehouse` (`company_id`, `id`), "
        "ADD CONSTRAINT `inv_fk_location_warehouse_parent` "
        "FOREIGN KEY (`warehouse_id`, `parent_id`) "
        "REFERENCES `inventory_storage_location` (`warehouse_id`, `id`)",
        "ALTER TABLE `inventory_settings` "
        "ADD CONSTRAINT `inv_fk_settings_company_warehouse` "
        "FOREIGN KEY (`company_id`, `default_warehouse_id`) "
        "REFERENCES `inventory_warehouse` (`company_id`, `id`), "
        "ADD CONSTRAINT `inv_fk_settings_company_unit` "
        "FOREIGN KEY (`company_id`, `default_unit_id`) "
        "REFERENCES `inventory_unit` (`company_id`, `id`)",
    ]
    for statement in statements:
        editor.execute(statement)


def drop_constraints(apps, editor):
    if editor.connection.vendor != "mysql":
        return
    statements = [
        "ALTER TABLE `inventory_settings` "
        "DROP FOREIGN KEY `inv_fk_settings_company_unit`, "
        "DROP FOREIGN KEY `inv_fk_settings_company_warehouse`",
        "ALTER TABLE `inventory_storage_location` "
        "DROP FOREIGN KEY `inv_fk_location_warehouse_parent`, "
        "DROP FOREIGN KEY `inv_fk_location_company_warehouse`",
        "ALTER TABLE `inventory_product_category` DROP FOREIGN KEY `inv_fk_category_company_parent`",
        # Los índices únicos solo pueden eliminarse después de retirar las claves
        # foráneas que los usan como índice referenciado.
        "ALTER TABLE `inventory_storage_location` "
        "DROP INDEX `inv_uq_warehouse_location`, "
        "DROP INDEX `inv_uq_company_location`",
        "ALTER TABLE `inventory_product_category` DROP INDEX `inv_uq_company_category`",
        "ALTER TABLE `inventory_unit` DROP INDEX `inv_uq_company_unit`",
        "ALTER TABLE `inventory_warehouse` DROP INDEX `inv_uq_company_warehouse`",
    ]
    for statement in statements:
        editor.execute(statement)


class Migration(migrations.Migration):
    atomic = False

    dependencies = [("inventory", "0003_verify_company_schema")]
    operations = [migrations.RunPython(create_constraints, drop_constraints)]
