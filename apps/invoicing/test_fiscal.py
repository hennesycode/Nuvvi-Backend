from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.companies.models import Company, CompanyProviderLink
from apps.dian.matias_service import encrypt_secret
from apps.dian.models import MatiasConnection
from apps.invoicing.models import (
    InvoiceFiscalPreparation,
    NumberingRangeSnapshot,
    SalesInvoice,
    SalesInvoiceLine,
)
from apps.inventory.models import (
    InventoryUnit,
    Product,
    ProductTax,
    ProductVariant,
    StockBalance,
    StorageLocation,
    Warehouse,
)
from apps.tenants.models import Tenant, TenantUser


def make_company(*, name="Fiscal", owner=None):
    tenant = Tenant.objects.create(name=f"Tenant {name}")
    return Company.objects.create(
        tenant=tenant,
        environment="sandbox",
        legal_name=name,
        nit=f"NIT-{name}",
        email=f"{name.lower()}@example.com",
        owner_first_name="A",
        owner_last_name="B",
        owner_user=owner,
        country_id="1",
        city_id="1",
        address="Calle 1",
        mobile="3000000000",
        local_status=Company.LOCAL_ACTIVE,
        onboarding_status=Company.ONBOARDING_READY_TO_INVOICE,
    )


def configure_connection():
    connection, _ = MatiasConnection.objects.get_or_create(
        environment=MatiasConnection.ENVIRONMENT_SANDBOX,
        defaults={"name": "MATIAS_SANDBOX"},
    )
    connection.base_url = "https://sandbox-api.matias-api.com/api/ubl2.1"
    connection.enabled = True
    connection.encrypted_access_token = encrypt_secret("token")
    connection.token_expires_at = timezone.now() + timedelta(days=1)
    connection.save()
    return connection


def make_catalog(company):
    unit = InventoryUnit.objects.create(
        company=company, matias_unit_id="1093", code="94", name="Unidad", alias="Unidad", is_default=True
    )
    product = Product.objects.create(
        company=company, name="Camiseta negra", product_type=Product.TYPE_SIMPLE, tax_behavior=Product.TAX_TAXED, unit=unit
    )
    ProductTax.objects.create(company=company, product=product, tax_id="1", code="01", name="IVA 19%", rate=Decimal("19.0000"))
    variant = ProductVariant.objects.create(
        company=company, product=product, sku="CAM-N", is_default=True,
        base_price=Decimal("50000.0000"), final_price=Decimal("50000.0000"),
    )
    warehouse = Warehouse.objects.create(company=company, code="WH1", name="Principal", is_default=True)
    location = StorageLocation.objects.create(company=company, warehouse=warehouse, code="L1", name="Piso 1", is_default=True)
    StockBalance.objects.create(company=company, variant=variant, location=location, quantity=Decimal("10.000"))
    return {"unit": unit, "product": product, "variant": variant, "warehouse": warehouse, "location": location}


def seed_resolution(company, **overrides):
    today = timezone.localdate()
    resolution = {
        "id": "813",
        "type_document_id": 7,
        "resolution_number": "18764074347312",
        "prefix": "FV",
        "invoice_name": "FACTURA ELECTRÓNICA DE VENTA",
        "range_from": 1,
        "range_up": 5000,
        "initial_number": 1,
        "date_from": (today - timedelta(days=30)).isoformat(),
        "date_up": (today + timedelta(days=365)).isoformat(),
        "active": True,
    }
    resolution.update(overrides)
    NumberingRangeSnapshot.objects.create(
        company=company,
        environment=company.environment,
        document_type=7,
        kind=NumberingRangeSnapshot.KIND_RESOLUTIONS,
        payload={"resolutions": [resolution]},
        success=True,
    )
    return resolution


class FiscalPreparationTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(email="fiscal@test.local", password="x", full_name="Fiscal")
        self.company = make_company(owner=self.user)
        TenantUser.objects.create(tenant=self.company.tenant, user=self.user, role=TenantUser.Role.OWNER)
        configure_connection()
        CompanyProviderLink.objects.create(
            company=self.company,
            provider=CompanyProviderLink.PROVIDER_MATIAS,
            environment="sandbox",
            matias_client_uuid="client-uuid-fiscal",
        )
        self.catalog = make_catalog(self.company)
        seed_resolution(self.company)
        self.client = APIClient()
        self.client.force_authenticate(self.user)
        self.invoice = self._create_draft()

    def _create_draft(self, *, consumer=False):
        customer = (
            {"company_name": "Consumidor final", "dni": "222222222222", "consumer_final": True}
            if consumer
            else {
                "company_name": "Cliente SAS",
                "dni": "900123456",
                "email": "cliente@example.com",
                "identity_document_id": "3",
                "identity_document_code": "31",
                "country_id": "45",
                "city_id": "149",
                "postal_code": "110111",
                "address": "Calle 1",
            }
        )
        payload = {
            "customer": customer,
            "warehouse_id": self.catalog["warehouse"].id,
            "location_id": self.catalog["location"].id,
            "lines": [{"variant_id": self.catalog["variant"].id, "quantity": "2"}],
            "payments": [{"payment_method_id": 1, "means_payment_id": 10, "value_paid": "119000.00"}],
        }
        response = self.client.post(
            "/api/invoicing/invoices/", payload, format="json", HTTP_X_COMPANY_ID=str(self.company.pk)
        )
        assert response.status_code == 201, response.data
        return SalesInvoice.objects.get(pk=response.data["id"])

    def prepare(self, resolution_id="813"):
        return self.client.post(
            f"/api/invoicing/invoices/{self.invoice.pk}/prepare/",
            {"resolution_id": resolution_id, "graphic_representation": True, "send_email": False},
            format="json",
            HTTP_X_COMPANY_ID=str(self.company.pk),
        )

    def test_numbering_ranges_filters_invoice_and_normalizes(self):
        resolutions_response = {
            "ok": True,
            "status_code": 200,
            "data": {
                "dataRecords": {
                    "data": [
                        {
                            "id": 813,
                            "type_document_id": 7,
                            "resolution_number": "18764074347312",
                            "prefix": "FV",
                            "range_from": 1,
                            "range_up": 5000,
                            "initial_number": 1,
                            "date_from": "2026-01-01",
                            "date_up": "2027-12-31",
                            "active": 1,
                        },
                        {"id": 900, "type_document_id": 5, "resolution_number": "NC1", "active": 1},
                    ]
                }
            },
        }
        ranges_response = {
            "ok": True,
            "status_code": 200,
            "data": {
                "ResponseDian": {
                    "Envelope": {
                        "Body": {
                            "GetNumberingRangeResponse": {
                                "GetNumberingRangeResult": {
                                    "OperationCode": "100",
                                    "ResponseList": {
                                        "NumberRangeResponse": [
                                            {
                                                "ResolutionNumber": "18764074347312",
                                                "Prefix": "FV",
                                                "FromNumber": "1",
                                                "ToNumber": "5000",
                                                "ValidDateFrom": "2026-01-01",
                                                "ValidDateTo": "2027-12-31",
                                                "TechnicalKey": "key",
                                            }
                                        ]
                                    },
                                }
                            }
                        }
                    }
                },
                "sync": {"created": 0, "updated": 1, "failed": 0, "total": 1},
            },
        }
        with patch(
            "apps.dian.matias_service.matias_request", side_effect=[resolutions_response, ranges_response]
        ):
            response = self.client.get(
                "/api/invoicing/numbering-ranges/",
                {"sync": 1},
                HTTP_X_COMPANY_ID=str(self.company.pk),
            )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(len(response.data["resolutions"]), 1)
        self.assertEqual(response.data["resolutions"][0]["resolution_number"], "18764074347312")
        self.assertEqual(len(response.data["ranges"]), 1)
        self.assertEqual(response.data["ranges"][0]["prefix"], "FV")

    def test_prepare_builds_payload_without_document_number(self):
        response = self.prepare()
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data["prepared"], response.data)
        payload = response.data["payload"]
        self.assertNotIn("document_number", payload)
        self.assertEqual(payload["type_document_id"], 7)
        self.assertEqual(payload["operation_type_id"], 1)
        self.assertEqual(payload["resolution_number"], "18764074347312")
        self.assertEqual(payload["prefix"], "FV")
        self.assertEqual(payload["uuid"], response.data["document_uuid"])
        self.assertEqual(payload["legal_monetary_totals"]["payable_amount"], "119000.00")
        self.assertEqual(payload["lines"][0]["quantity_units_id"], "1093")
        self.assertIn("customer", payload)
        self.invoice.refresh_from_db()
        self.assertEqual(str(self.invoice.document_uuid), response.data["document_uuid"])
        self.assertTrue(InvoiceFiscalPreparation.objects.filter(invoice=self.invoice, status="prepared").exists())
        statuses = {check["key"]: check["status"] for check in response.data["checks"]}
        self.assertEqual(statuses["resolution"], "ok")
        self.assertEqual(statuses["schema"], "warning")

    def test_blocked_when_resolution_expired(self):
        NumberingRangeSnapshot.objects.all().delete()
        seed_resolution(
            self.company,
            date_from=(timezone.localdate() - timedelta(days=400)).isoformat(),
            date_up=(timezone.localdate() - timedelta(days=1)).isoformat(),
        )
        response = self.prepare()
        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(response.data["prepared"])
        self.assertTrue(any("vencida" in message for message in response.data["blocking"]))
        self.assertFalse(InvoiceFiscalPreparation.objects.filter(invoice=self.invoice).exists())

    def test_other_company_resolution_is_rejected(self):
        other = make_company(name="Otra")
        seed_resolution(other, id="999", resolution_number="OTHER")
        response = self.prepare("999")
        self.assertFalse(response.data["prepared"])
        self.assertTrue(any("resolución" in message.lower() for message in response.data["blocking"]))

    def test_edit_invalidates_preparation(self):
        self.prepare()
        payload = {
            "version": self.invoice.version,
            "customer": {"company_name": "Cliente SAS", "dni": "900123456", "email": "cliente@example.com"},
            "warehouse_id": self.catalog["warehouse"].id,
            "location_id": self.catalog["location"].id,
            "lines": [{"variant_id": self.catalog["variant"].id, "quantity": "1"}],
            "payments": [{"payment_method_id": 1, "means_payment_id": 10, "value_paid": "59500.00"}],
        }
        updated = self.client.put(
            f"/api/invoicing/invoices/{self.invoice.pk}/",
            payload,
            format="json",
            HTTP_X_COMPANY_ID=str(self.company.pk),
        )
        self.assertEqual(updated.status_code, 200, updated.data)
        self.assertFalse(InvoiceFiscalPreparation.objects.filter(invoice=self.invoice, status="prepared").exists())
        latest = self.client.get(
            f"/api/invoicing/invoices/{self.invoice.pk}/preparation/",
            HTTP_X_COMPANY_ID=str(self.company.pk),
        )
        self.assertEqual(latest.status_code, 200)
        self.assertFalse(latest.data["prepared"])

    def test_missing_unit_blocks_preparation(self):
        SalesInvoiceLine.objects.filter(invoice=self.invoice).update(unit_code="")
        response = self.prepare()
        self.assertFalse(response.data["prepared"])
        self.assertTrue(any("unidad" in message.lower() for message in response.data["blocking"]))

    def test_totals_tampering_blocks_preparation(self):
        SalesInvoice.objects.filter(pk=self.invoice.pk).update(total=Decimal("1.00"))
        response = self.prepare()
        self.assertFalse(response.data["prepared"])
        self.assertTrue(any("totales" in message.lower() for message in response.data["blocking"]))

    def test_consumer_final_omits_customer(self):
        invoice = self._create_draft(consumer=True)
        response = self.client.post(
            f"/api/invoicing/invoices/{invoice.pk}/prepare/",
            {"resolution_id": "813"},
            format="json",
            HTTP_X_COMPANY_ID=str(self.company.pk),
        )
        self.assertTrue(response.data["prepared"], response.data)
        self.assertNotIn("customer", response.data["payload"])

    def test_readonly_role_cannot_prepare(self):
        reader = User.objects.create_user(email="reader@fiscal.local", password="x", full_name="Reader")
        TenantUser.objects.create(tenant=self.company.tenant, user=reader, role=TenantUser.Role.READONLY)
        client = APIClient()
        client.force_authenticate(reader)
        response = client.post(
            f"/api/invoicing/invoices/{self.invoice.pk}/prepare/",
            {"resolution_id": "813"},
            format="json",
            HTTP_X_COMPANY_ID=str(self.company.pk),
        )
        self.assertEqual(response.status_code, 403)

    def test_payload_omits_prefix_when_resolution_has_none(self):
        NumberingRangeSnapshot.objects.all().delete()
        seed_resolution(self.company, prefix="")
        response = self.prepare()
        self.assertTrue(response.data["prepared"], response.data)
        self.assertNotIn("prefix", response.data["payload"])

    def test_fetch_resolutions_promotes_ready_to_invoice_when_linked_and_enabled(self):
        self.company.onboarding_status = Company.ONBOARDING_TAX_INFORMATION_PENDING
        self.company.save(update_fields=["onboarding_status"])
        CompanyProviderLink.objects.filter(company=self.company).update(
            provider_status=CompanyProviderLink.STATUS_REGISTERED,
            enabled_in_provider=True,
        )
        with patch("apps.dian.matias_service.matias_request") as mocked:
            mocked.return_value = {
                "ok": True,
                "status_code": 200,
                "data": {
                    "dataRecords": {
                        "data": [
                            {
                                "id": 813,
                                "type_document_id": 7,
                                "resolution_number": "18764074347312",
                                "prefix": "FV",
                                "range_from": 1,
                                "range_up": 5000,
                                "initial_number": 1,
                                "date_from": timezone.localdate().isoformat(),
                                "date_up": (timezone.localdate() + timedelta(days=365)).isoformat(),
                                "active": 1,
                            }
                        ]
                    }
                },
            }
            response = self.client.get(
                "/api/invoicing/numbering-ranges/",
                HTTP_X_COMPANY_ID=str(self.company.pk),
            )
        self.assertEqual(response.status_code, 200, response.data)
        self.company.refresh_from_db()
        self.assertEqual(self.company.onboarding_status, Company.ONBOARDING_READY_TO_INVOICE)
