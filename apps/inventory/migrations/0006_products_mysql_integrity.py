"""Integridad MySQL para productos, variantes, precios e imágenes (Fase 03.3.2).

Django no crea en MySQL los índices únicos condicionales (código de barras no
vacío, imagen principal única, variante predeterminada única) ni claves foráneas
compuestas por empresa. Esta migración los añade con columnas generadas
``STORED`` y ``FOREIGN KEY (company_id, ...)``, de modo que la base rechaza
referencias cruzadas y duplicados incluso si un escritor omite el ORM.

SQLite no admite añadir restricciones con ``ALTER TABLE``; en ese motor la
protección equivalente es la capa de dominio y queda documentada como
limitación. MariaDB se rechaza explícitamente hasta validar sus columnas
generadas, igual que en ``0002_mysql_integrity``.
"""
from django.db import migrations


def create_constraints(apps, editor):
    if editor.connection.vendor != "mysql":
        return
    if editor.connection.mysql_is_mariadb:
        raise RuntimeError(
            "La integridad de productos requiere validación específica para MariaDB."
        )

    # Columnas generadas: los índices únicos de MySQL no admiten condiciones.
    editor.execute(
        "ALTER TABLE `inventory_product_variant` "
        "ADD COLUMN `_inv_barcode_key` VARCHAR(64) "
        "GENERATED ALWAYS AS (CASE WHEN barcode <> '' THEN barcode ELSE NULL END) STORED, "
        "ADD COLUMN `_inv_default_product` BIGINT "
        "GENERATED ALWAYS AS (CASE WHEN is_default THEN product_id ELSE NULL END) STORED"
    )
    editor.execute(
        "ALTER TABLE `inventory_product_variant` "
        "ADD UNIQUE INDEX `inv_mysql_variant_barcode` (`company_id`, `_inv_barcode_key`), "
        "ADD UNIQUE INDEX `inv_mysql_default_variant` (`_inv_default_product`)"
    )
    editor.execute(
        "ALTER TABLE `inventory_product_image` "
        "ADD COLUMN `_inv_primary_product` BIGINT "
        "GENERATED ALWAYS AS (CASE WHEN is_primary THEN product_id ELSE NULL END) STORED, "
        "ADD UNIQUE INDEX `inv_mysql_primary_image` (`_inv_primary_product`)"
    )

    # Índices únicos que InnoDB exige como destino de las claves compuestas.
    editor.execute(
        "ALTER TABLE `inventory_product_brand` "
        "ADD UNIQUE KEY `inv_uq_company_brand` (`company_id`, `id`)"
    )
    editor.execute(
        "ALTER TABLE `inventory_product_attribute` "
        "ADD UNIQUE KEY `inv_uq_company_attribute` (`company_id`, `id`)"
    )
    editor.execute(
        "ALTER TABLE `inventory_product` "
        "ADD UNIQUE KEY `inv_uq_company_product` (`company_id`, `id`)"
    )
    editor.execute(
        "ALTER TABLE `inventory_product_variant` "
        "ADD UNIQUE KEY `inv_uq_company_variant` (`company_id`, `id`)"
    )

    # Claves foráneas compuestas por empresa.
    statements = [
        "ALTER TABLE `inventory_product` "
        "ADD CONSTRAINT `inv_fk_product_company_category` "
        "FOREIGN KEY (`company_id`, `category_id`) "
        "REFERENCES `inventory_product_category` (`company_id`, `id`), "
        "ADD CONSTRAINT `inv_fk_product_company_brand` "
        "FOREIGN KEY (`company_id`, `brand_id`) "
        "REFERENCES `inventory_product_brand` (`company_id`, `id`), "
        "ADD CONSTRAINT `inv_fk_product_company_unit` "
        "FOREIGN KEY (`company_id`, `unit_id`) "
        "REFERENCES `inventory_unit` (`company_id`, `id`)",
        "ALTER TABLE `inventory_product_attribute_usage` "
        "ADD CONSTRAINT `inv_fk_usage_company_product` "
        "FOREIGN KEY (`company_id`, `product_id`) "
        "REFERENCES `inventory_product` (`company_id`, `id`), "
        "ADD CONSTRAINT `inv_fk_usage_company_attribute` "
        "FOREIGN KEY (`company_id`, `attribute_id`) "
        "REFERENCES `inventory_product_attribute` (`company_id`, `id`)",
        "ALTER TABLE `inventory_product_variant` "
        "ADD CONSTRAINT `inv_fk_variant_company_product` "
        "FOREIGN KEY (`company_id`, `product_id`) "
        "REFERENCES `inventory_product` (`company_id`, `id`)",
        "ALTER TABLE `inventory_product_variant_attribute_value` "
        "ADD CONSTRAINT `inv_fk_vattr_company_variant` "
        "FOREIGN KEY (`company_id`, `variant_id`) "
        "REFERENCES `inventory_product_variant` (`company_id`, `id`), "
        "ADD CONSTRAINT `inv_fk_vattr_company_attribute` "
        "FOREIGN KEY (`company_id`, `attribute_id`) "
        "REFERENCES `inventory_product_attribute` (`company_id`, `id`)",
        "ALTER TABLE `inventory_product_tax` "
        "ADD CONSTRAINT `inv_fk_tax_company_product` "
        "FOREIGN KEY (`company_id`, `product_id`) "
        "REFERENCES `inventory_product` (`company_id`, `id`)",
        "ALTER TABLE `inventory_product_image` "
        "ADD CONSTRAINT `inv_fk_image_company_product` "
        "FOREIGN KEY (`company_id`, `product_id`) "
        "REFERENCES `inventory_product` (`company_id`, `id`)",
        "ALTER TABLE `inventory_product_price_history` "
        "ADD CONSTRAINT `inv_fk_history_company_product` "
        "FOREIGN KEY (`company_id`, `product_id`) "
        "REFERENCES `inventory_product` (`company_id`, `id`), "
        "ADD CONSTRAINT `inv_fk_history_company_variant` "
        "FOREIGN KEY (`company_id`, `variant_id`) "
        "REFERENCES `inventory_product_variant` (`company_id`, `id`)",
        "ALTER TABLE `inventory_product_stock_policy` "
        "ADD CONSTRAINT `inv_fk_policy_company_product` "
        "FOREIGN KEY (`company_id`, `product_id`) "
        "REFERENCES `inventory_product` (`company_id`, `id`), "
        "ADD CONSTRAINT `inv_fk_policy_company_warehouse` "
        "FOREIGN KEY (`company_id`, `preferred_warehouse_id`) "
        "REFERENCES `inventory_warehouse` (`company_id`, `id`), "
        "ADD CONSTRAINT `inv_fk_policy_company_location` "
        "FOREIGN KEY (`company_id`, `preferred_location_id`) "
        "REFERENCES `inventory_storage_location` (`company_id`, `id`)",
    ]
    for statement in statements:
        editor.execute(statement)


def drop_constraints(apps, editor):
    if editor.connection.vendor != "mysql":
        return
    # Primero las claves foráneas que usan los índices como destino.
    statements = [
        "ALTER TABLE `inventory_product_stock_policy` "
        "DROP FOREIGN KEY `inv_fk_policy_company_location`, "
        "DROP FOREIGN KEY `inv_fk_policy_company_warehouse`, "
        "DROP FOREIGN KEY `inv_fk_policy_company_product`",
        "ALTER TABLE `inventory_product_price_history` "
        "DROP FOREIGN KEY `inv_fk_history_company_variant`, "
        "DROP FOREIGN KEY `inv_fk_history_company_product`",
        "ALTER TABLE `inventory_product_image` DROP FOREIGN KEY `inv_fk_image_company_product`",
        "ALTER TABLE `inventory_product_tax` DROP FOREIGN KEY `inv_fk_tax_company_product`",
        "ALTER TABLE `inventory_product_variant_attribute_value` "
        "DROP FOREIGN KEY `inv_fk_vattr_company_attribute`, "
        "DROP FOREIGN KEY `inv_fk_vattr_company_variant`",
        "ALTER TABLE `inventory_product_variant` DROP FOREIGN KEY `inv_fk_variant_company_product`",
        "ALTER TABLE `inventory_product_attribute_usage` "
        "DROP FOREIGN KEY `inv_fk_usage_company_attribute`, "
        "DROP FOREIGN KEY `inv_fk_usage_company_product`",
        "ALTER TABLE `inventory_product` "
        "DROP FOREIGN KEY `inv_fk_product_company_unit`, "
        "DROP FOREIGN KEY `inv_fk_product_company_brand`, "
        "DROP FOREIGN KEY `inv_fk_product_company_category`",
    ]
    for statement in statements:
        editor.execute(statement)

    editor.execute(
        "ALTER TABLE `inventory_product_image` "
        "DROP INDEX `inv_mysql_primary_image`, "
        "DROP COLUMN `_inv_primary_product`"
    )
    editor.execute(
        "ALTER TABLE `inventory_product_variant` "
        "DROP INDEX `inv_mysql_default_variant`, "
        "DROP INDEX `inv_mysql_variant_barcode`, "
        "DROP COLUMN `_inv_default_product`, "
        "DROP COLUMN `_inv_barcode_key`"
    )
    for table, key in (
        ("inventory_product_variant", "inv_uq_company_variant"),
        ("inventory_product", "inv_uq_company_product"),
        ("inventory_product_attribute", "inv_uq_company_attribute"),
        ("inventory_product_brand", "inv_uq_company_brand"),
    ):
        editor.execute(f"ALTER TABLE `{table}` DROP INDEX `{key}`")


class Migration(migrations.Migration):
    atomic = False

    dependencies = [("inventory", "0005_product_productattributeusage_productimage_and_more")]
    operations = [migrations.RunPython(create_constraints, drop_constraints)]
