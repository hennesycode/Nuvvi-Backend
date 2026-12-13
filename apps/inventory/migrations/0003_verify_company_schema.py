"""Reject previously applied tenant-scoped inventory schemas; never infer ownership."""
from django.db import migrations


def verify_company_schema(apps, schema_editor):
    tables = (
        "inventory_product_category", "inventory_product_brand", "inventory_warehouse",
        "inventory_storage_location", "inventory_product_attribute", "inventory_unit",
        "inventory_settings",
    )
    connection = schema_editor.connection
    with connection.cursor() as cursor:
        for table in tables:
            columns = {col.name for col in connection.introspection.get_table_description(cursor, table)}
            if "company_id" not in columns or "tenant_id" in columns:
                raise RuntimeError(
                    "El esquema de inventario anterior es por tenant. Se requiere una migración "
                    "y asignación de datos a empresas revisada; no se asignarán automáticamente."
                )


class Migration(migrations.Migration):
    dependencies = [("inventory", "0002_mysql_integrity")]
    operations = [migrations.RunPython(verify_company_schema, migrations.RunPython.noop)]
