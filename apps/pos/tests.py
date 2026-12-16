from __future__ import annotations

from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from apps.companies.models import Company
from apps.inventory.models import StorageLocation, Warehouse
from apps.pos.models import PosCashMovement, PosConfig, PosEstablishment, PosRegister, PosShift
from apps.pos.services import (
    PosError,
    close_pos_shift,
    get_or_create_pos_config,
    open_pos_shift,
    register_shift_cash_movement,
)
from apps.tenants.models import Tenant, TenantUser

User = get_user_model()


class PosSetupAndShiftsTestCase(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(email="pos-qa@nuvvi.local", password="Password123!")
        self.other_user = User.objects.create_user(email="other-pos@nuvvi.local", password="Password123!")
        self.tenant = Tenant.objects.create(name="Tenant POS", status=Tenant.Status.ACTIVE)
        TenantUser.objects.create(tenant=self.tenant, user=self.user, role=TenantUser.Role.OWNER, is_active=True)
        self.company = Company.objects.create(
            tenant=self.tenant,
            owner_user=self.user,
            legal_name="COMERCIO POS SAS",
            nit="900600600",
            email="pos1@nuvvi.local",
            environment="sandbox",
        )
        self.other_tenant = Tenant.objects.create(name="Other POS", status=Tenant.Status.ACTIVE)
        TenantUser.objects.create(tenant=self.other_tenant, user=self.other_user, role=TenantUser.Role.OWNER, is_active=True)
        self.other_company = Company.objects.create(
            tenant=self.other_tenant,
            owner_user=self.other_user,
            legal_name="OTRA EMPRESA SAS",
            nit="900700700",
            email="pos2@nuvvi.local",
            environment="sandbox",
        )
        self.wh = Warehouse.objects.create(company=self.company, name="Sede Principal", code="SP1")
        self.loc = StorageLocation.objects.create(company=self.company, warehouse=self.wh, name="Piso Venta", code="PV1")
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)

    def test_establishment_register_and_pos_config_api(self):
        cfg = get_or_create_pos_config(self.company)
        self.assertEqual(cfg.default_document_mode, PosConfig.DOC_MODE_POS_EQUIVALENT)
        self.assertEqual(cfg.software_name, "NUVVI POS")

        res_est = self.client.post(
            f"/api/pos/establishments/?company_id={self.company.id}",
            {
                "name": "Tienda Norte",
                "code": "TN01",
                "address": "Cra 15 # 90-10",
                "warehouse": str(self.wh.id),
                "default_location": str(self.loc.id),
                "is_default": True,
            },
            format="json",
        )
        self.assertEqual(res_est.status_code, 201, res_est.data)
        est_id = res_est.data["id"]

        res_reg = self.client.post(
            f"/api/pos/registers/?company_id={self.company.id}",
            {
                "establishment": est_id,
                "name": "Caja 1",
                "terminal_number": "CJ001",
                "cashier_type": "Caja principal",
                "sales_code_prefix": "POS01",
            },
            format="json",
        )
        self.assertEqual(res_reg.status_code, 201, res_reg.data)
        reg_id = res_reg.data["id"]

        # Terminal duplicado en la misma empresa/ambiente falla
        dup_reg = self.client.post(
            f"/api/pos/registers/?company_id={self.company.id}",
            {"establishment": est_id, "name": "Caja Dup", "terminal_number": "CJ001"},
            format="json",
        )
        self.assertEqual(dup_reg.status_code, 400)

        # Aislamiento multiempresa
        other_client = APIClient()
        other_client.force_authenticate(user=self.other_user)
        iso = other_client.post(
            f"/api/pos/shifts/open/?company_id={self.other_company.id}",
            {"register_id": reg_id, "opening_cash_amount": "100000.00"},
            format="json",
        )
        self.assertEqual(iso.status_code, 404)

    def test_shift_open_single_active_cash_movements_and_close_arqueo(self):
        est = PosEstablishment.objects.create(
            company=self.company,
            environment="sandbox",
            name="Sede Centro",
            code="SC01",
            warehouse=self.wh,
            default_location=self.loc,
        )
        reg = PosRegister.objects.create(
            company=self.company,
            environment="sandbox",
            establishment=est,
            location=self.loc,
            name="Caja Express",
            terminal_number="CJ002",
        )

        shift = open_pos_shift(
            company=self.company,
            register_id=reg.id,
            cashier=self.user,
            opening_cash_amount=Decimal("200000.00"),
            opening_notes="Base inicial",
        )
        self.assertEqual(shift.status, PosShift.STATUS_OPEN)
        self.assertEqual(shift.expected_cash_amount, Decimal("200000.00"))

        # Bloquea segunda apertura simultánea en la misma caja
        with self.assertRaises(PosError) as ctx:
            open_pos_shift(
                company=self.company,
                register_id=reg.id,
                cashier=self.user,
                opening_cash_amount=Decimal("50000.00"),
            )
        self.assertEqual(ctx.exception.code, "shift_already_open")

        # Ingreso y retiro de efectivo
        register_shift_cash_movement(
            company=self.company,
            shift_id=shift.id,
            movement_type=PosCashMovement.TYPE_CASH_IN,
            amount=Decimal("50000.00"),
            reason="Sencillo adicional",
            actor=self.user,
        )
        register_shift_cash_movement(
            company=self.company,
            shift_id=shift.id,
            movement_type=PosCashMovement.TYPE_CASH_OUT,
            amount=Decimal("20000.00"),
            reason="Pago domicilio",
            actor=self.user,
        )
        shift.refresh_from_db()
        self.assertEqual(shift.expected_cash_amount, Decimal("230000.00"))

        # No permite retirar más del efectivo esperado
        with self.assertRaises(PosError):
            register_shift_cash_movement(
                company=self.company,
                shift_id=shift.id,
                movement_type=PosCashMovement.TYPE_CASH_OUT,
                amount=Decimal("500000.00"),
                reason="Exceso",
                actor=self.user,
            )

        closed = close_pos_shift(
            company=self.company,
            shift_id=shift.id,
            counted_cash_amount=Decimal("228500.00"),
            closing_notes="Faltante menor",
            actor=self.user,
        )
        self.assertEqual(closed.status, PosShift.STATUS_CLOSED)
        self.assertEqual(closed.cash_difference, Decimal("-1500.00"))
