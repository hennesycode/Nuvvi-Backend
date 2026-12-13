from decimal import Decimal
from queue import Queue
from threading import Barrier, Thread
import uuid

from django.db import close_old_connections, connection
from django.test import TransactionTestCase, override_settings
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.tenants.models import Tenant
from .models import Product, ProductVariant, StockBalance, StockMovement, StorageLocation, Warehouse
from .test_products import _create_company


@override_settings(MIDDLEWARE=[])
class StockConcurrencyTests(TransactionTestCase):
    def setUp(self):
        if connection.vendor != "mysql":
            self.skipTest("Requiere MySQL y bloqueos de fila reales.")
        self.user = User.objects.create_user(email="stock-parallel@example.com", password="secret", full_name="Owner")
        self.tenant = Tenant.objects.create(name="Stock concurrente")
        self.company = _create_company(tenant=self.tenant, owner_user=self.user, name="StockConcurrente", nit="787")
        product = Product.objects.create(company=self.company, name="Producto")
        self.variant = ProductVariant.objects.create(company=self.company, product=product, sku="PAR-STOCK", is_default=True)
        warehouse = Warehouse.objects.create(company=self.company, code="MAIN", name="Principal", is_default=True)
        self.location = StorageLocation.objects.create(company=self.company, warehouse=warehouse, code="A", name="A", is_default=True)
        self.warehouse2 = Warehouse.objects.create(company=self.company, code="POS", name="Mostrador", is_default=False)
        self.location2 = StorageLocation.objects.create(company=self.company, warehouse=self.warehouse2, code="B", name="B", is_default=True)
        self.client = APIClient()
        self.client.force_authenticate(self.user)
        self.url = "/api/inventory/stock-movements/"
        self.transfers_url = "/api/inventory/stock-transfers/"

    def draft(self, kind, quantity):
        response = self.client.post(self.url, {
            "idempotency_key": str(uuid.uuid4()), "movement_type": kind, "reason": "Prueba",
            "lines": [{"variant": self.variant.pk, "location": self.location.pk, "quantity": quantity}],
        }, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        return response.data["id"]

    def parallel(self, paths, body=None):
        barrier, outcomes = Barrier(len(paths)), Queue()

        def run(path):
            close_old_connections()
            try:
                client = APIClient()
                client.force_authenticate(self.user)
                barrier.wait(timeout=10)
                response = client.post(path, body or {}, format="json")
                outcomes.put((response.status_code, response.data))
            except Exception as exc:
                outcomes.put(exc)
            finally:
                close_old_connections()

        threads = [Thread(target=run, args=(path,), daemon=True) for path in paths]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
            self.assertFalse(thread.is_alive(), "Operación concurrente bloqueada")
        results = [outcomes.get_nowait() for _ in paths]
        for result in results:
            if isinstance(result, Exception):
                raise result
        return results if body is not None else sorted(status for status, _ in results)

    def test_parallel_draft_retries_create_one_movement(self):
        key = str(uuid.uuid4())
        payload = {
            "idempotency_key": key, "movement_type": "in", "reason": "Reintento concurrente",
            "lines": [{"variant": self.variant.pk, "location": self.location.pk, "quantity": "3.000"}],
        }
        results = self.parallel([self.url, self.url], body=payload)
        self.assertEqual(sorted(status for status, _ in results), [201, 201])
        self.assertEqual(results[0][1]["id"], results[1][1]["id"])
        self.assertEqual(StockMovement.objects.filter(company=self.company, idempotency_key=key).count(), 1)

    def test_parallel_first_entries_preserve_balance_and_sequences(self):
        ids = [self.draft("in", "5"), self.draft("in", "7")]
        self.assertEqual(self.parallel([f"{self.url}{pk}/confirm/" for pk in ids]), [200, 200])
        self.assertEqual(StockBalance.objects.get(company=self.company).quantity, Decimal("12"))
        self.assertEqual(list(StockMovement.objects.filter(pk__in=ids).order_by("sequence").values_list("sequence", flat=True)), [1, 2])

    def test_parallel_outgoing_cannot_overdraw(self):
        initial = self.draft("in", "5")
        self.assertEqual(self.client.post(f"{self.url}{initial}/confirm/", {}, format="json").status_code, 200)
        ids = [self.draft("out", "4"), self.draft("out", "4")]
        self.assertEqual(self.parallel([f"{self.url}{pk}/confirm/" for pk in ids]), [200, 400])
        self.assertEqual(StockBalance.objects.get(company=self.company).quantity, Decimal("1"))
        self.assertEqual(StockMovement.objects.filter(pk__in=ids, status=StockMovement.CONFIRMED).count(), 1)

    def test_parallel_confirmation_of_same_draft_applies_once(self):
        pk = self.draft("in", "5")
        self.assertEqual(self.parallel([f"{self.url}{pk}/confirm/"] * 2), [200, 400])
        self.assertEqual(StockBalance.objects.get(company=self.company).quantity, Decimal("5"))
        self.assertEqual(StockMovement.objects.get(pk=pk).sequence, 1)

    def transfer_draft(self, quantity):
        response = self.client.post(self.transfers_url, {
            "idempotency_key": str(uuid.uuid4()),
            "source_location": self.location.pk,
            "destination_location": self.location2.pk,
            "reason": "Traslado concurrente",
            "lines": [{"variant": self.variant.pk, "quantity": quantity}],
        }, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        return response.data["id"]

    def balance_at(self, location):
        return StockBalance.objects.get(company=self.company, variant=self.variant, location=location).quantity

    def test_parallel_transfers_cannot_overdraw_source(self):
        initial = self.draft("in", "5")
        self.assertEqual(self.client.post(f"{self.url}{initial}/confirm/", {}, format="json").status_code, 200)
        ids = [self.transfer_draft("4.000"), self.transfer_draft("4.000")]
        self.assertEqual(self.parallel([f"{self.transfers_url}{pk}/confirm/" for pk in ids]), [200, 400])
        self.assertEqual(self.balance_at(self.location), Decimal("1"))
        self.assertEqual(self.balance_at(self.location2), Decimal("4"))
        self.assertEqual(
            self.balance_at(self.location) + self.balance_at(self.location2), Decimal("5")
        )

    def test_parallel_confirmation_of_same_transfer_applies_once(self):
        initial = self.draft("in", "5")
        self.assertEqual(self.client.post(f"{self.url}{initial}/confirm/", {}, format="json").status_code, 200)
        transfer = self.transfer_draft("2.000")
        self.assertEqual(self.parallel([f"{self.transfers_url}{transfer}/confirm/"] * 2), [200, 400])
        self.assertEqual(self.balance_at(self.location), Decimal("3"))
        self.assertEqual(self.balance_at(self.location2), Decimal("2"))

    def test_parallel_transfers_create_destination_balance_once(self):
        initial = self.draft("in", "5")
        self.assertEqual(self.client.post(f"{self.url}{initial}/confirm/", {}, format="json").status_code, 200)
        ids = [self.transfer_draft("2.000"), self.transfer_draft("2.000")]
        self.assertEqual(self.parallel([f"{self.transfers_url}{pk}/confirm/" for pk in ids]), [200, 200])
        self.assertEqual(self.balance_at(self.location), Decimal("1"))
        self.assertEqual(self.balance_at(self.location2), Decimal("4"))
        self.assertEqual(StockBalance.objects.filter(company=self.company, location=self.location2).count(), 1)
