"""Unique keys for MySQL, which does not support conditional indexes."""
from django.db import migrations


def create_keys(apps, editor):
    if editor.connection.vendor != "mysql":
        return
    if editor.connection.mysql_is_mariadb:
        raise RuntimeError("La migración de índices por empresa requiere validación específica para MariaDB.")
    for table, index in (("inventory_warehouse", "inv_mysql_default_wh"),
                         ("inventory_unit", "inv_mysql_default_unit")):
        editor.execute(
            f"ALTER TABLE `{table}` ADD COLUMN `_inv_default_company` CHAR(32) "
            f"GENERATED ALWAYS AS (CASE WHEN is_default THEN company_id ELSE NULL END) STORED, "
            f"ADD UNIQUE INDEX `{index}` (`_inv_default_company`)"
        )
    editor.execute(
        "ALTER TABLE `inventory_storage_location` ADD COLUMN `_inv_default_warehouse` BIGINT "
        "GENERATED ALWAYS AS (CASE WHEN is_default THEN warehouse_id ELSE NULL END) STORED, "
        "ADD UNIQUE INDEX `inv_mysql_default_loc` (`_inv_default_warehouse`)"
    )
    editor.execute(
        "ALTER TABLE `inventory_product_category` "
        "ADD COLUMN `_inv_parent_key` BIGINT GENERATED ALWAYS AS (COALESCE(parent_id, 0)) STORED, "
        "ADD COLUMN `_inv_name_key` VARCHAR(120) GENERATED ALWAYS AS (LOWER(name)) STORED, "
        "ADD UNIQUE INDEX `inv_mysql_category_name` (`company_id`, `_inv_parent_key`, `_inv_name_key`)"
    )
    editor.execute(
        "ALTER TABLE `inventory_product_brand` "
        "ADD COLUMN `_inv_name_key` VARCHAR(120) GENERATED ALWAYS AS (LOWER(name)) STORED, "
        "ADD UNIQUE INDEX `inv_mysql_brand_name` (`company_id`, `_inv_name_key`)"
    )


def drop_keys(apps, editor):
    if editor.connection.vendor != "mysql":
        return
    editor.execute("ALTER TABLE `inventory_product_brand` DROP INDEX `inv_mysql_brand_name`, DROP COLUMN `_inv_name_key`")
    editor.execute("ALTER TABLE `inventory_product_category` DROP INDEX `inv_mysql_category_name`, DROP COLUMN `_inv_parent_key`, DROP COLUMN `_inv_name_key`")
    editor.execute("ALTER TABLE `inventory_storage_location` DROP INDEX `inv_mysql_default_loc`, DROP COLUMN `_inv_default_warehouse`")
    for table, index in (("inventory_warehouse", "inv_mysql_default_wh"), ("inventory_unit", "inv_mysql_default_unit")):
        editor.execute(f"ALTER TABLE `{table}` DROP INDEX `{index}`, DROP COLUMN `_inv_default_company`")


class Migration(migrations.Migration):
    atomic = False
    dependencies = [("inventory", "0001_initial")]
    operations = [migrations.RunPython(create_keys, drop_keys)]
