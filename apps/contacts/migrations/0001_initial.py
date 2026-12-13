from django.db import migrations, models
import django.db.models.deletion
import uuid


class Migration(migrations.Migration):

    initial = True

    dependencies = [
        ("accounts", "0004_add_company_role"),
        ("tenants", "0001_initial"),
    ]

    operations = [
        migrations.CreateModel(
            name="CommercialContact",
            fields=[
                ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ("contact_type", models.CharField(choices=[("customer", "Cliente"), ("supplier", "Proveedor"), ("both", "Cliente y proveedor")], default="customer", max_length=20)),
                ("identity_document_id", models.CharField(max_length=50)),
                ("identity_document_code", models.CharField(blank=True, default="", max_length=20)),
                ("identity_document_name", models.CharField(blank=True, default="", max_length=120)),
                ("dni", models.CharField(db_index=True, max_length=30)),
                ("verification_digit", models.CharField(blank=True, default="", max_length=2)),
                ("company_name", models.CharField(max_length=255)),
                ("type_organization_id", models.PositiveSmallIntegerField(default=2)),
                ("email", models.EmailField(max_length=255)),
                ("mobile", models.CharField(blank=True, default="", max_length=50)),
                ("country_id", models.CharField(default="45", max_length=50)),
                ("country_name", models.CharField(blank=True, default="", max_length=120)),
                ("department_id", models.CharField(blank=True, default="", max_length=50)),
                ("department_name", models.CharField(blank=True, default="", max_length=120)),
                ("city_id", models.CharField(blank=True, default="", max_length=50)),
                ("city_name", models.CharField(blank=True, default="", max_length=120)),
                ("address", models.CharField(blank=True, default="", max_length=255)),
                ("postal_code", models.CharField(blank=True, default="000000", max_length=20)),
                ("tax_regime_id", models.CharField(default="2", max_length=50)),
                ("tax_regime_name", models.CharField(blank=True, default="", max_length=160)),
                ("tax_level_id", models.CharField(default="5", max_length=50)),
                ("tax_level_name", models.CharField(blank=True, default="", max_length=160)),
                ("merchant_registration", models.CharField(blank=True, default="", max_length=80)),
                ("is_active", models.BooleanField(default=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("created_by", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="commercial_contacts_created", to="accounts.user")),
                ("tenant", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="commercial_contacts", to="tenants.tenant")),
            ],
            options={
                "db_table": "commercial_contacts",
                "ordering": ["company_name", "-created_at"],
                "indexes": [
                    models.Index(fields=["tenant", "is_active"], name="contacts_tenant_active_idx"),
                    models.Index(fields=["tenant", "dni"], name="contacts_tenant_dni_idx"),
                ],
                "constraints": [
                    models.UniqueConstraint(fields=["tenant", "dni"], name="unique_commercial_contact_dni_per_tenant"),
                ],
            },
        ),
    ]
