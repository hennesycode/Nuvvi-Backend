from decimal import Decimal
import uuid

from apps.inventory.models import InventoryUnit, Product, ProductVariant, StockBalance, StockMovement, StorageLocation, Warehouse
from apps.tenants.models import TenantUser
from .test_products import ProductTestBase, _create_company


class StockTransferTests(ProductTestBase):
    def setUp(self):
        super().setUp()
        self.warehouse2 = Warehouse.objects.create(company=self.company, code="POS", name="Punto de venta", is_default=False)
        self.location2 = StorageLocation.objects.create(
            company=self.company, warehouse=self.warehouse2, code="MOSTRADOR", name="Mostrador", is_default=True
        )
        product = Product.objects.create(company=self.company, name="Producto traslado", product_type="simple")
        self.variant = ProductVariant.objects.create(
            company=self.company, product=product, sku="TRANSFER-1", is_default=True
        )
        self.url = "/api/inventory/stock-transfers/"
        self.movements_url = "/api/inventory/stock-movements/"

    # ------------------------------------------------------------------ helpers
    def initial(self, variant=None, location=None, quantity="5.000"):
        response = self.client.post(self.movements_url, {
            "idempotency_key": str(uuid.uuid4()),
            "movement_type": "initial",
            "reason": "Saldo inicial",
            "lines": [{"variant": (variant or self.variant).pk, "location": (location or self.location).pk, "quantity": quantity}],
        }, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(self.client.post(f"{self.movements_url}{response.data['id']}/confirm/", {}, format="json").status_code, 200)
        return response.data["id"]

    def payload(self, *, source=None, destination=None, lines=None, key="11111111-1111-4111-8111-111111111111"):
        return {
            "idempotency_key": key,
            "source_location": (source or self.location).pk,
            "destination_location": (destination or self.location2).pk,
            "reason": "Reposición de mostrador",
            "reference": "TR-1",
            "observations": "Prueba",
            "lines": lines or [{"variant": self.variant.pk, "quantity": "2.000"}],
        }

    def draft(self, **kwargs):
        response = self.client.post(self.url, self.payload(**kwargs), format="json")
        self.assertEqual(response.status_code, 201, response.data)
        return response.data

    def confirm(self, pk):
        return self.client.post(f"{self.url}{pk}/confirm/", {}, format="json")

    def balance(self, variant, location):
        return StockBalance.objects.get(company=self.company, variant=variant, location=location).quantity

    # ------------------------------------------------------------------ creación
    def test_transfer_moves_stock_and_conserves_total(self):
        self.initial(quantity="5.000")
        draft = self.draft()
        self.assertEqual(draft["reference_count"], 1)
        self.assertEqual(draft["total_quantity"], "2.000")
        self.assertEqual(draft["source_location"], self.location.pk)
        self.assertEqual(draft["destination_location"], self.location2.pk)
        self.assertFalse(StockBalance.objects.filter(location=self.location2).exists())

        response = self.confirm(draft["id"])
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["sequence"], 2)
        self.assertEqual(self.balance(self.variant, self.location), Decimal("3.000"))
        self.assertEqual(self.balance(self.variant, self.location2), Decimal("2.000"))
        self.assertEqual(
            sum(StockBalance.objects.filter(company=self.company, variant=self.variant).values_list("quantity", flat=True)),
            Decimal("5.000"),
        )
        movement = StockMovement.objects.get(pk=draft["id"])
        self.assertEqual(movement.movement_type, StockMovement.TRANSFER)
        directions = set(movement.lines.values_list("direction", flat=True))
        self.assertEqual(directions, {"out", "in"})
        out_line = movement.lines.get(direction="out")
        in_line = movement.lines.get(direction="in")
        self.assertEqual(out_line.balance_before, Decimal("5.000"))
        self.assertEqual(out_line.balance_after, Decimal("3.000"))
        self.assertEqual(in_line.balance_before, Decimal("0.000"))
        self.assertEqual(in_line.balance_after, Decimal("2.000"))

    def test_transfer_between_locations_of_same_warehouse(self):
        self.initial(quantity="4.000")
        inner = StorageLocation.objects.create(
            company=self.company, warehouse=self.warehouse, code="B-9", name="Pasillo 9", is_default=False
        )
        draft = self.draft(source=self.location, destination=inner, lines=[{"variant": self.variant.pk, "quantity": "1.500"}])
        self.assertEqual(self.confirm(draft["id"]).status_code, 200)
        self.assertEqual(self.balance(self.variant, self.location), Decimal("2.500"))
        self.assertEqual(self.balance(self.variant, inner), Decimal("1.500"))

    def test_multiline_transfer_is_atomic(self):
        product2 = Product.objects.create(company=self.company, name="Zapatos")
        variant2 = ProductVariant.objects.create(company=self.company, product=product2, sku="SHOES", is_default=True)
        self.initial(variant=self.variant, quantity="5.000")
        self.initial(variant=variant2, quantity="1.000")
        draft = self.draft(lines=[
            {"variant": self.variant.pk, "quantity": "2.000"},
            {"variant": variant2.pk, "quantity": "1.000"},
        ])
        self.assertEqual(draft["reference_count"], 2)
        self.assertEqual(self.confirm(draft["id"]).status_code, 200)
        self.assertEqual(self.balance(self.variant, self.location2), Decimal("2.000"))
        self.assertEqual(self.balance(variant2, self.location2), Decimal("1.000"))

    def test_multiline_transfer_rolls_back_when_one_line_is_insufficient(self):
        product2 = Product.objects.create(company=self.company, name="Zapatos")
        variant2 = ProductVariant.objects.create(company=self.company, product=product2, sku="SHOES", is_default=True)
        self.initial(variant=self.variant, quantity="5.000")
        self.initial(variant=variant2, quantity="1.000")
        before = dict(StockBalance.objects.filter(company=self.company).values_list("location_id", "quantity"))
        draft = self.draft(lines=[
            {"variant": self.variant.pk, "quantity": "2.000"},
            {"variant": variant2.pk, "quantity": "3.000"},
        ])
        response = self.confirm(draft["id"])
        self.assertEqual(response.status_code, 400)
        self.assertIn("negativas", str(response.data))
        self.assertEqual(dict(StockBalance.objects.filter(company=self.company).values_list("location_id", "quantity")), before)
        self.assertEqual(StockMovement.objects.get(pk=draft["id"]).status, StockMovement.DRAFT)
        self.assertFalse(StockMovement.objects.filter(status=StockMovement.CONFIRMED, movement_type=StockMovement.TRANSFER).exists())

    def test_transfer_rejects_same_location_and_foreign_company(self):
        self.initial()
        same = self.payload(destination=self.location)
        self.assertEqual(self.client.post(self.url, same, format="json").status_code, 400)
        other = _create_company(name="Ajena", nit="999")
        foreign = StorageLocation.objects.create(
            company=other,
            warehouse=Warehouse.objects.create(company=other, code="X", name="X"),
            code="X",
            name="X",
        )
        self.assertEqual(self.client.post(self.url, self.payload(destination=foreign), format="json").status_code, 400)

    def test_transfer_rejects_inactive_location_and_nonpositive_quantity(self):
        self.initial()
        self.location2.is_default = False
        self.location2.save(update_fields=["is_default", "updated_at"])
        self.location2.is_active = False
        self.location2.save(update_fields=["is_active", "updated_at"])
        self.assertEqual(self.client.post(self.url, self.payload(), format="json").status_code, 400)
        self.location2.is_active = True
        self.location2.save(update_fields=["is_active", "updated_at"])
        bad = self.payload(lines=[{"variant": self.variant.pk, "quantity": "0"}])
        self.assertEqual(self.client.post(self.url, bad, format="json").status_code, 400)

    def test_transfer_idempotency_and_double_confirmation(self):
        self.initial()
        payload = self.payload()
        first = self.client.post(self.url, payload, format="json")
        replay = self.client.post(self.url, payload, format="json")
        self.assertEqual(first.status_code, 201, first.data)
        self.assertEqual(replay.status_code, 201, replay.data)
        self.assertEqual(first.data["id"], replay.data["id"])
        self.assertEqual(StockMovement.objects.filter(company=self.company, movement_type="transfer").count(), 1)
        changed = {**payload, "reason": "Otro motivo"}
        self.assertEqual(self.client.post(self.url, changed, format="json").status_code, 409)
        self.assertEqual(self.confirm(first.data["id"]).status_code, 200)
        self.assertEqual(self.confirm(first.data["id"]).status_code, 400)
        self.assertEqual(self.balance(self.variant, self.location2), Decimal("2.000"))

    def test_transfer_reversal_returns_stock_and_conserves_total(self):
        self.initial(quantity="5.000")
        draft = self.draft(lines=[{"variant": self.variant.pk, "quantity": "2.000"}])
        self.assertEqual(self.confirm(draft["id"]).status_code, 200)
        reversal = self.client.post(f"{self.url}{draft['id']}/reverse/", {"reason": "Error de destino"}, format="json")
        self.assertEqual(reversal.status_code, 201, reversal.data)
        self.assertEqual(reversal.data["status"], "confirmed")
        self.assertEqual(reversal.data["reversal_of"], draft["id"])
        self.assertEqual(self.balance(self.variant, self.location), Decimal("5.000"))
        self.assertEqual(self.balance(self.variant, self.location2), Decimal("0.000"))
        self.assertEqual(StockMovement.objects.get(pk=draft["id"]).status, StockMovement.REVERSED)
        directions = {line["direction"] for line in reversal.data["lines"]}
        self.assertEqual(directions, {"out", "in"})
        self.assertEqual(self.client.post(f"{self.url}{draft['id']}/reverse/", {"reason": "Otra"}, format="json").status_code, 400)

    def test_transfer_reversal_blocked_when_destination_was_consumed(self):
        self.initial(quantity="5.000")
        draft = self.draft(lines=[{"variant": self.variant.pk, "quantity": "3.000"}])
        self.assertEqual(self.confirm(draft["id"]).status_code, 200)
        out = self.client.post(self.movements_url, {
            "idempotency_key": str(uuid.uuid4()),
            "movement_type": "out", "reason": "Venta",
            "lines": [{"variant": self.variant.pk, "location": self.location2.pk, "quantity": "2.000"}],
        }, format="json")
        self.assertEqual(out.status_code, 201, out.data)
        self.assertEqual(self.client.post(f"{self.movements_url}{out.data['id']}/confirm/", {}, format="json").status_code, 200)
        response = self.client.post(f"{self.url}{draft['id']}/reverse/", {"reason": "Error"}, format="json")
        self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual(StockBalance.objects.get(company=self.company, variant=self.variant, location=self.location2).quantity, Decimal("1.000"))

    def test_transfer_precision_is_checked_on_confirmation(self):
        unit = InventoryUnit.objects.create(company=self.company, matias_unit_id="u0", name="Caja", quantity_precision=0)
        variant = self.variant
        variant.product.unit = unit
        variant.product.save(update_fields=["unit", "updated_at"])
        self.initial(quantity="5")
        draft = self.draft(lines=[{"variant": self.variant.pk, "quantity": "1.500"}])
        response = self.confirm(draft["id"])
        self.assertEqual(response.status_code, 400)
        self.assertFalse(StockBalance.objects.filter(location=self.location2).exists())

    def test_transfer_list_filters_and_isolation(self):
        self.initial()
        draft = self.draft()
        self.assertEqual(self.confirm(draft["id"]).status_code, 200)
        listed = self.client.get(self.url, {"source": self.location.pk})
        self.assertEqual(listed.status_code, 200, listed.data)
        self.assertEqual(listed.data["count"], 1)
        self.assertEqual(self.client.get(self.url, {"status": "draft"}).data["count"], 0)
        self.assertEqual(self.client.get(self.url, {"search": "mostrador"}).data["count"], 1)
        other = _create_company(name="Otra", nit="888")
        self.assertEqual(self.client.get(self.url, {"company_id": other.pk}).status_code, 403)

    def test_transfer_permissions(self):
        self.initial()
        draft = self.draft()
        reader = self.add_member(TenantUser.Role.READONLY)
        reader_client = self.client_for(reader)
        self.assertEqual(reader_client.get(self.url).status_code, 200)
        self.assertEqual(reader_client.post(self.url, self.payload(key="22222222-2222-4222-8222-222222222222"), format="json").status_code, 403)
        self.assertEqual(reader_client.post(f"{self.url}{draft['id']}/confirm/", {}, format="json").status_code, 403)
        self.assertEqual(self.confirm(draft["id"]).status_code, 200)
        self.assertEqual(reader_client.post(f"{self.url}{draft['id']}/reverse/", {"reason": "X"}, format="json").status_code, 403)

    def test_kardex_reflects_transfer_out_and_in_and_conserves_balance(self):
        self.initial(quantity="5.000")
        draft = self.draft(lines=[{"variant": self.variant.pk, "quantity": "2.000"}])
        self.assertEqual(self.confirm(draft["id"]).status_code, 200)
        source = self.client.get("/api/inventory/stock-kardex/", {"variant": self.variant.pk, "location": self.location.pk})
        self.assertEqual(source.status_code, 200, source.data)
        transfer_rows = [row for row in source.data["results"] if row["movement"]["movement_type"] == "transfer"]
        self.assertEqual(len(transfer_rows), 1)
        self.assertEqual(transfer_rows[0]["direction"], "out")
        self.assertEqual(transfer_rows[0]["signed_quantity"], "-2.000")
        self.assertEqual(source.data["current_balance"], "3.000")
        destination = self.client.get("/api/inventory/stock-kardex/", {"variant": self.variant.pk, "location": self.location2.pk})
        self.assertEqual(destination.data["results"][0]["direction"], "in")
        self.assertEqual(destination.data["results"][0]["signed_quantity"], "2.000")
        self.assertEqual(destination.data["current_balance"], "2.000")

    def test_product_list_exposes_total_stock_for_simple_and_variant_products(self):
        self.initial(quantity="5.000")
        simple = self.client.get("/api/inventory/products/", {"company_id": self.company.pk})
        row = next(item for item in simple.data["results"] if item["id"] == self.variant.product_id)
        self.assertEqual(row["total_stock"], "5.000")
        variant_product = Product.objects.create(company=self.company, name="Con variantes", product_type="variant")
        v1 = ProductVariant.objects.create(company=self.company, product=variant_product, sku="V-1", combination_key="v1", is_default=True)
        v2 = ProductVariant.objects.create(company=self.company, product=variant_product, sku="V-2", combination_key="v2")
        StockBalance.objects.create(company=self.company, variant=v1, location=self.location, quantity=Decimal("2.000"))
        StockBalance.objects.create(company=self.company, variant=v2, location=self.location2, quantity=Decimal("3.500"))
        listed = self.client.get("/api/inventory/products/", {"company_id": self.company.pk})
        row = next(item for item in listed.data["results"] if item["id"] == variant_product.pk)
        self.assertEqual(row["total_stock"], "5.500")

    @staticmethod
    def _direction_set(data):
        return {line["direction"] for line in data}
