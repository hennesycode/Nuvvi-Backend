from django.db import migrations, models
import django.db.models.deletion


def populate_company(apps, schema_editor):
    Line = apps.get_model("inventory", "StockMovementLine")
    for line in Line.objects.select_related("movement").iterator():
        line.company_id = line.movement.company_id
        line.save(update_fields=["company"])


def add_mysql_constraints(apps, schema_editor):
    if schema_editor.connection.vendor != "mysql":
        return
    statements = [
        "ALTER TABLE inventory_product_variant ADD UNIQUE KEY inv_variant_id_company (id, company_id)",
        "ALTER TABLE inventory_storage_location ADD UNIQUE KEY inv_location_id_company (id, company_id)",
        "ALTER TABLE inventory_stock_movement ADD UNIQUE KEY inv_movement_id_company (id, company_id)",
        "ALTER TABLE inventory_stock_movement ADD CONSTRAINT inv_reverse_company_fk FOREIGN KEY (reversal_of_id, company_id) REFERENCES inventory_stock_movement (id, company_id)",
        "ALTER TABLE inventory_stock_balance ADD CONSTRAINT inv_bal_var_company_fk FOREIGN KEY (variant_id, company_id) REFERENCES inventory_product_variant (id, company_id)",
        "ALTER TABLE inventory_stock_balance ADD CONSTRAINT inv_bal_loc_company_fk FOREIGN KEY (location_id, company_id) REFERENCES inventory_storage_location (id, company_id)",
        "ALTER TABLE inventory_stock_movement_line ADD CONSTRAINT inv_line_mov_company_fk FOREIGN KEY (movement_id, company_id) REFERENCES inventory_stock_movement (id, company_id)",
        "ALTER TABLE inventory_stock_movement_line ADD CONSTRAINT inv_line_var_company_fk FOREIGN KEY (variant_id, company_id) REFERENCES inventory_product_variant (id, company_id)",
        "ALTER TABLE inventory_stock_movement_line ADD CONSTRAINT inv_line_loc_company_fk FOREIGN KEY (location_id, company_id) REFERENCES inventory_storage_location (id, company_id)",
    ]
    for statement in statements:
        schema_editor.execute(statement)


def remove_mysql_constraints(apps, schema_editor):
    if schema_editor.connection.vendor != "mysql":
        return
    for table, constraint in [
        ("inventory_stock_movement_line", "inv_line_loc_company_fk"),
        ("inventory_stock_movement_line", "inv_line_var_company_fk"),
        ("inventory_stock_movement_line", "inv_line_mov_company_fk"),
        ("inventory_stock_balance", "inv_bal_loc_company_fk"),
        ("inventory_stock_balance", "inv_bal_var_company_fk"),
        ("inventory_stock_movement", "inv_reverse_company_fk"),
    ]:
        schema_editor.execute(f"ALTER TABLE {table} DROP FOREIGN KEY {constraint}")
    for table, index in [
        ("inventory_stock_movement", "inv_movement_id_company"),
        ("inventory_storage_location", "inv_location_id_company"),
        ("inventory_product_variant", "inv_variant_id_company"),
    ]:
        schema_editor.execute(f"ALTER TABLE {table} DROP INDEX {index}")


class Migration(migrations.Migration):
    atomic = False
    dependencies = [("inventory", "0009_inventoryunit_quantity_precision_and_more")]
    operations = [
        migrations.AddField(
            model_name="stockmovementline", name="company",
            field=models.ForeignKey(null=True, on_delete=django.db.models.deletion.PROTECT, related_name="+", to="companies.company"),
        ),
        migrations.RunPython(populate_company, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="stockmovementline", name="company",
            field=models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="+", to="companies.company"),
        ),
        migrations.RunPython(add_mysql_constraints, remove_mysql_constraints),
    ]
