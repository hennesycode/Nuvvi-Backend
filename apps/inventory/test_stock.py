from decimal import Decimal
from datetime import timedelta
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.db import connection, IntegrityError, transaction
from unittest import skipUnless
import uuid
from django.utils import timezone
from .models import InventoryUnit, Product, ProductVariant, StockBalance, StockMovement, StockMovementLine, StorageLocation
from .test_products import ProductTestBase, _create_company


class StockTests(ProductTestBase):
    def setUp(self):
        super().setUp()
        product = Product.objects.create(company=self.company, name="Producto", product_type="simple")
        self.variant = ProductVariant.objects.create(company=self.company, product=product, sku="STOCK", is_default=True)
        product2 = Product.objects.create(company=self.company, name="Otro producto", product_type="simple")
        self.variant2 = ProductVariant.objects.create(company=self.company, product=product2, sku="STOCK2", is_default=True)
        self.url = "/api/inventory/stock-movements/"

    def payload(self, kind="in", quantity="5.000"):
        return {"idempotency_key": str(uuid.uuid4()), "movement_type": kind, "reason": "Conteo", "lines": [
            {"variant": self.variant.pk, "location": self.location.pk, "quantity": quantity},
            {"variant": self.variant2.pk, "location": self.location.pk, "quantity": quantity},
        ]}

    def draft(self, **kwargs):
        response = self.client.post(self.url, self.payload(**kwargs), format="json")
        self.assertEqual(response.status_code, 201, response.data)
        return response.data["id"]

    def confirm(self, pk):
        return self.client.post(f"{self.url}{pk}/confirm/", {}, format="json")

    def test_confirm_and_reverse_multiline(self):
        pk = self.draft()
        self.assertFalse(StockBalance.objects.exists())
        response = self.confirm(pk)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["sequence"], 1)
        self.assertIsNotNone(response.data["confirmed_by"])
        self.assertEqual(response.data["lines"][0]["balance_before"], "0.000")
        self.assertEqual(response.data["lines"][0]["product_name"], "Producto")
        self.assertEqual(response.data["lines"][0]["variant_sku"], "STOCK")
        self.assertEqual(StockBalance.objects.count(), 2)
        self.assertEqual(self.confirm(pk).status_code, 400)
        reversal = self.client.post(f"{self.url}{pk}/reverse/", {"reason": "Error"}, format="json")
        self.assertEqual(reversal.status_code, 201, reversal.data)
        self.assertEqual(reversal.data["sequence"], 2)
        self.assertEqual(StockMovement.objects.get(pk=pk).status, "reversed")
        self.assertTrue(all(x.quantity == Decimal("0") for x in StockBalance.objects.all()))
        self.assertEqual(self.client.post(f"{self.url}{pk}/reverse/", {"reason": "Error"}, format="json").status_code, 400)
        obj = StockMovement.objects.get(pk=pk)
        obj.reason = "Cambio"
        with self.assertRaises(ValidationError):
            obj.save()

    def test_balance_labels_and_reversal_sequence_are_exposed(self):
        pk = self.draft(quantity="1.500")
        self.assertEqual(self.confirm(pk).status_code, 200)
        balances = self.client.get("/api/inventory/stock-balances/")
        self.assertEqual(balances.status_code, 200, balances.data)
        row = next(item for item in balances.data["results"] if item["variant"] == self.variant.pk)
        self.assertEqual(row["product_name"], "Producto")
        self.assertEqual(row["variant_sku"], "STOCK")
        reversal = self.client.post(f"{self.url}{pk}/reverse/", {"reason": "Error"}, format="json")
        self.assertEqual(reversal.status_code, 201, reversal.data)
        self.assertEqual(reversal.data["reversal_of_sequence"], 1)
        listed = self.client.get(self.url, {"movement_type": "reversal"})
        self.assertEqual(listed.status_code, 200, listed.data)
        self.assertEqual(listed.data["results"][0]["reversal_of_sequence"], 1)

    def test_draft_idempotency_replays_same_payload_and_conflicts_on_change(self):
        payload = self.payload(quantity="2.000")
        first = self.client.post(self.url, payload, format="json")
        replay = self.client.post(self.url, {**payload, "lines": list(reversed(payload["lines"]))}, format="json")
        self.assertEqual(first.status_code, 201, first.data)
        self.assertEqual(replay.status_code, 201, replay.data)
        self.assertEqual(first.data["id"], replay.data["id"])
        self.assertEqual(StockMovement.objects.count(), 1)

        changed = {**payload, "reason": "Contenido diferente"}
        conflict = self.client.post(self.url, changed, format="json")
        self.assertEqual(conflict.status_code, 409, conflict.data)
        self.assertEqual(StockMovement.objects.count(), 1)

    def test_negative_rollback_and_positive_lines(self):
        pk = self.draft(kind="out")
        self.assertEqual(self.confirm(pk).status_code, 400)
        self.assertFalse(StockBalance.objects.exists())
        self.assertEqual(StockMovement.objects.get(pk=pk).status, "draft")
        self.assertEqual(self.client.post(self.url, self.payload(quantity="0"), format="json").status_code, 400)

    def test_company_and_audit(self):
        other = _create_company(name="Other", nit="222")
        product = Product.objects.create(company=other, name="Otro")
        variant = ProductVariant.objects.create(company=other, product=product, sku="OTHER", is_default=True)
        payload = self.payload()
        payload["lines"][0]["variant"] = variant.pk
        self.assertEqual(self.client.post(self.url, payload, format="json").status_code, 400)
        pk = self.draft()
        with patch("apps.inventory.views.write_audit_log", return_value=None):
            self.assertEqual(self.confirm(pk).status_code, 503)
        self.assertFalse(StockBalance.objects.exists())

    def test_pagination_and_permissions(self):
        from apps.tenants.models import TenantUser
        user = self.add_member(TenantUser.Role.SELLER)
        client = self.client_for(user)
        response = client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertIn("results", response.data)
        self.assertEqual(client.post(self.url, self.payload(), format="json").status_code, 403)

    def test_unit_precision_checked_at_confirmation(self):
        unit = InventoryUnit.objects.create(company=self.company, matias_unit_id="stock-unit", name="Unidad", quantity_precision=0)
        product = self.variant.product
        product.unit = unit
        product.save()
        pk = self.draft(quantity="1.500")
        self.assertEqual(self.confirm(pk).status_code, 400)
        self.assertFalse(StockBalance.objects.exists())

    def test_reversal_uses_historical_quantity_after_unit_precision_change(self):
        unit = InventoryUnit.objects.create(company=self.company, matias_unit_id="stock-unit", name="Unidad", quantity_precision=3)
        product = self.variant.product
        product.unit = unit
        product.save()
        pk = self.draft(quantity="1.500")
        self.assertEqual(self.confirm(pk).status_code, 200)
        unit.quantity_precision = 0
        unit.save()
        response = self.client.post(f"{self.url}{pk}/reverse/", {"reason": "Error"}, format="json")
        self.assertEqual(response.status_code, 201, response.data)

    @skipUnless(connection.vendor == "mysql", "Las claves compuestas adicionales son específicas de MySQL.")
    def test_mysql_rejects_bulk_cross_company_stock_references(self):
        other = _create_company(name="Other", nit="222")
        product = Product.objects.create(company=other, name="Otro")
        variant = ProductVariant.objects.create(company=other, product=product, sku="OTHER", is_default=True)
        pk = self.draft()
        line = StockMovement.objects.get(pk=pk).lines.first()
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                type(line)._base_manager.filter(pk=line.pk).update(variant=variant)
        self.assertEqual(self.confirm(pk).status_code, 200)
        balance = StockBalance.objects.filter(variant=self.variant).get()
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                StockBalance._base_manager.filter(pk=balance.pk).update(variant=variant)

    def test_kardex_opening_not_affected_by_period_filters(self):
        pk = self.draft()
        self.assertEqual(self.confirm(pk).status_code, 200)
        yesterday = timezone.now() - timedelta(days=2)
        StockMovement._base_manager.filter(pk=pk).update(confirmed_at=yesterday)
        pk2 = self.draft(kind="out", quantity="2")
        self.assertEqual(self.confirm(pk2).status_code, 200)
        response = self.client.get("/api/inventory/stock-kardex/", {
            "variant": self.variant.pk, "date_from": str(timezone.localdate()),
            "movement_type": "out", "warehouse": self.location.warehouse_id,
        })
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(Decimal(response.data["opening_balance"]), Decimal("5"))
        self.assertEqual(response.data["total_entries"], "0.000")
        self.assertEqual(response.data["total_exits"], "2.000")
        self.assertEqual(response.data["closing_balance"], "3.000")
        self.assertEqual(response.data["current_balance"], "3.000")
        self.assertEqual(len(response.data["results"]), 1)
        self.assertNotIn("lines", response.data["results"][0]["movement"])
        self.assertEqual(response.data["results"][0]["balance_before"], "5.000")
        self.assertEqual(response.data["results"][0]["signed_quantity"], "-2.000")

    def test_kardex_isolation_and_search(self):
        pk = self.draft()
        self.assertEqual(self.confirm(pk).status_code, 200)
        response = self.client.get("/api/inventory/stock-kardex/", {"variant": self.variant.pk, "search": "missing"})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["count"], 0)
        self.assertEqual(response.data["total_entries"], "5.000")
        self.assertEqual(response.data["current_balance"], "5.000")
        other = _create_company(name="Other", nit="222")
        product = Product.objects.create(company=other, name="Otro")
        variant = ProductVariant.objects.create(company=other, product=product, sku="OTHER", is_default=True)
        self.assertEqual(self.client.get("/api/inventory/stock-kardex/", {"variant": variant.pk}).status_code, 404)

    def test_kardex_totals_include_hidden_rows_and_reversals(self):
        inbound = self.draft(quantity="5")
        self.assertEqual(self.confirm(inbound).status_code, 200)
        outbound = self.draft(kind="out", quantity="2")
        self.assertEqual(self.confirm(outbound).status_code, 200)
        reversal = self.client.post(f"{self.url}{outbound}/reverse/", {"reason": "Error"}, format="json")
        self.assertEqual(reversal.status_code, 201, reversal.data)
        response = self.client.get("/api/inventory/stock-kardex/", {
            "variant": self.variant.pk, "movement_type": "out", "page_size": 1,
        })
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["count"], 1)
        self.assertEqual(response.data["total_entries"], "7.000")
        self.assertEqual(response.data["total_exits"], "2.000")
        self.assertEqual(response.data["closing_balance"], "5.000")
        self.assertEqual(response.data["current_balance"], "5.000")

    def test_movement_filters_must_match_same_line(self):
        location2 = StorageLocation.objects.create(company=self.company, warehouse=self.warehouse, code="B-2", name="Otro")
        payload = self.payload()
        payload["lines"][1]["location"] = location2.pk
        created = self.client.post(self.url, payload, format="json")
        self.assertEqual(created.status_code, 201, created.data)
        response = self.client.get(self.url, {"variant": self.variant.pk, "location": location2.pk})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["count"], 0)
        response = self.client.get(self.url, {"variant": self.variant2.pk, "location": location2.pk})
        self.assertEqual(response.data["count"], 1)

    def test_stock_queryset_bulk_mutations_are_blocked(self):
        pk = self.draft()
        self.assertEqual(self.confirm(pk).status_code, 200)
        for queryset in (StockMovement.objects.filter(pk=pk), StockMovementLine.objects.filter(movement_id=pk),
                         StockBalance.objects.filter(variant=self.variant)):
            with self.assertRaises(ValidationError):
                queryset.update()
            with self.assertRaises(ValidationError):
                queryset.delete()
