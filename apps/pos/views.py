from __future__ import annotations

from decimal import Decimal, InvalidOperation

from django.db import IntegrityError, transaction
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.pos.models import PosEstablishment, PosRegister, PosShift
from apps.pos.serializers import (
    PosConfigSerializer,
    PosEstablishmentSerializer,
    PosRegisterSerializer,
    PosShiftSerializer,
    PosCashMovementSerializer,
)
from apps.pos.services import (
    PosError,
    close_pos_shift,
    get_or_create_pos_config,
    open_pos_shift,
    register_shift_cash_movement,
    validate_establishment_inventory,
)
from apps.tenants.portal_access import resolve_portal_company


def _parse_decimal(raw, default="0.00") -> Decimal:
    try:
        return Decimal(str(raw if raw not in (None, "") else default))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise PosError("Monto numérico inválido.", code="invalid_decimal") from exc


class PosConfigView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        company, _, _ = resolve_portal_company(request)
        cfg = get_or_create_pos_config(company)
        establishments_count = PosEstablishment.objects.filter(
            company=company, environment=company.environment, is_active=True
        ).count()
        registers_count = PosRegister.objects.filter(
            company=company, environment=company.environment, is_active=True
        ).count()
        open_shifts_count = PosShift.objects.filter(
            company=company, environment=company.environment, status=PosShift.STATUS_OPEN
        ).count()
        return Response(
            {
                "config": PosConfigSerializer(cfg).data,
                "summary": {
                    "establishments_active": establishments_count,
                    "registers_active": registers_count,
                    "open_shifts": open_shifts_count,
                },
            }
        )

    def put(self, request):
        company, _, _ = resolve_portal_company(request)
        cfg = get_or_create_pos_config(company)
        ser = PosConfigSerializer(cfg, data=request.data, partial=True)
        ser.is_valid(raise_exception=True)
        ser.save()
        return Response({"config": ser.data})


class PosEstablishmentListCreateView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        company, _, _ = resolve_portal_company(request)
        qs = PosEstablishment.objects.select_related("warehouse", "default_location").filter(
            company=company, environment=company.environment
        )
        return Response({"results": PosEstablishmentSerializer(qs, many=True).data})

    def post(self, request):
        company, _, _ = resolve_portal_company(request)
        ser = PosEstablishmentSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        try:
            wh, loc = validate_establishment_inventory(
                company,
                request.data.get("warehouse"),
                request.data.get("default_location"),
            )
            with transaction.atomic():
                if ser.validated_data.get("is_default"):
                    PosEstablishment.objects.filter(company=company, environment=company.environment).update(is_default=False)
                est = ser.save(
                    company=company,
                    environment=company.environment,
                    warehouse=wh,
                    default_location=loc,
                )
        except PosError as exc:
            return Response({"detail": str(exc), "code": exc.code}, status=exc.status_code)
        except IntegrityError:
            return Response({"detail": "Ya existe un establecimiento con ese código."}, status=status.HTTP_400_BAD_REQUEST)
        return Response(PosEstablishmentSerializer(est).data, status=status.HTTP_201_CREATED)


class PosEstablishmentDetailView(APIView):
    permission_classes = [IsAuthenticated]

    def put(self, request, establishment_id):
        company, _, _ = resolve_portal_company(request)
        est = PosEstablishment.objects.filter(
            id=establishment_id, company=company, environment=company.environment
        ).first()
        if not est:
            return Response({"detail": "Establecimiento no encontrado."}, status=status.HTTP_404_NOT_FOUND)
        ser = PosEstablishmentSerializer(est, data=request.data, partial=True)
        ser.is_valid(raise_exception=True)
        try:
            wh, loc = validate_establishment_inventory(
                company,
                request.data.get("warehouse", est.warehouse_id),
                request.data.get("default_location", est.default_location_id),
            )
            with transaction.atomic():
                if ser.validated_data.get("is_default"):
                    PosEstablishment.objects.filter(company=company, environment=company.environment).exclude(id=est.id).update(
                        is_default=False
                    )
                est = ser.save(warehouse=wh, default_location=loc)
        except PosError as exc:
            return Response({"detail": str(exc), "code": exc.code}, status=exc.status_code)
        except IntegrityError:
            return Response({"detail": "Código de establecimiento duplicado."}, status=status.HTTP_400_BAD_REQUEST)
        return Response(PosEstablishmentSerializer(est).data)


class PosRegisterListCreateView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        company, _, _ = resolve_portal_company(request)
        qs = PosRegister.objects.select_related("establishment", "location").filter(
            company=company, environment=company.environment
        )
        return Response({"results": PosRegisterSerializer(qs, many=True).data})

    def post(self, request):
        company, _, _ = resolve_portal_company(request)
        est = PosEstablishment.objects.filter(
            id=request.data.get("establishment"), company=company, environment=company.environment
        ).first()
        if not est:
            return Response({"detail": "Establecimiento inválido para esta empresa."}, status=status.HTTP_400_BAD_REQUEST)
        ser = PosRegisterSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        try:
            _, loc = validate_establishment_inventory(
                company,
                est.warehouse_id,
                request.data.get("location") or est.default_location_id,
            )
            with transaction.atomic():
                reg = ser.save(company=company, environment=company.environment, establishment=est, location=loc)
        except PosError as exc:
            return Response({"detail": str(exc), "code": exc.code}, status=exc.status_code)
        except IntegrityError:
            return Response({"detail": "Ya existe una caja con ese número de terminal."}, status=status.HTTP_400_BAD_REQUEST)
        return Response(PosRegisterSerializer(reg).data, status=status.HTTP_201_CREATED)


class PosRegisterDetailView(APIView):
    permission_classes = [IsAuthenticated]

    def put(self, request, register_id):
        company, _, _ = resolve_portal_company(request)
        reg = PosRegister.objects.select_related("establishment").filter(
            id=register_id, company=company, environment=company.environment
        ).first()
        if not reg:
            return Response({"detail": "Caja POS no encontrada."}, status=status.HTTP_404_NOT_FOUND)
        ser = PosRegisterSerializer(reg, data=request.data, partial=True)
        ser.is_valid(raise_exception=True)
        try:
            _, loc = validate_establishment_inventory(
                company,
                reg.establishment.warehouse_id,
                request.data.get("location", reg.location_id),
            )
            with transaction.atomic():
                reg = ser.save(location=loc)
        except PosError as exc:
            return Response({"detail": str(exc), "code": exc.code}, status=exc.status_code)
        except IntegrityError:
            return Response({"detail": "Número de terminal duplicado."}, status=status.HTTP_400_BAD_REQUEST)
        return Response(PosRegisterSerializer(reg).data)


class PosShiftListView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        company, _, _ = resolve_portal_company(request)
        cfg = get_or_create_pos_config(company)
        qs = PosShift.objects.select_related("register", "register__establishment", "cashier", "authorized_by").prefetch_related(
            "cash_movements", "cash_movements__created_by", "cash_movements__authorized_by"
        ).filter(company=company, environment=company.environment)
        status_filter = request.query_params.get("status")
        if status_filter:
            qs = qs.filter(status=status_filter)
        return Response(
            {
                "results": PosShiftSerializer(
                    qs[:50],
                    many=True,
                    context={"request": request, "blind_cash_count": cfg.blind_cash_count},
                ).data
            }
        )


class PosShiftOpenView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        company, _, _ = resolve_portal_company(request)
        try:
            opening_cash = _parse_decimal(request.data.get("opening_cash_amount"), "0.00")
            shift = open_pos_shift(
                company=company,
                register_id=request.data.get("register_id"),
                cashier=request.user,
                opening_cash_amount=opening_cash,
                opening_notes=str(request.data.get("opening_notes") or ""),
            )
        except PosError as exc:
            return Response({"detail": str(exc), "code": exc.code}, status=exc.status_code)
        return Response(PosShiftSerializer(shift, context={"request": request}).data, status=status.HTTP_201_CREATED)


class PosShiftCloseView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, shift_id):
        company, _, _ = resolve_portal_company(request)
        try:
            denoms = request.data.get("denomination_counts")
            counted = _parse_decimal(request.data.get("counted_cash_amount"), "0.00") if not denoms else None
            delivered = _parse_decimal(request.data.get("cash_delivered_amount"), "0.00")
            kept = _parse_decimal(request.data.get("cash_kept_in_drawer"), "0.00")
            next_base = _parse_decimal(request.data.get("next_shift_base_amount"), "0.00")
            shift = close_pos_shift(
                company=company,
                shift_id=shift_id,
                counted_cash_amount=counted,
                denomination_counts=denoms,
                closing_notes=str(request.data.get("closing_notes") or ""),
                difference_reason=str(request.data.get("difference_reason") or ""),
                cash_delivered_amount=delivered,
                cash_kept_in_drawer=kept,
                next_shift_base_amount=next_base,
                closing_idempotency_key=request.data.get("closing_idempotency_key"),
                actor=request.user,
            )
        except PosError as exc:
            return Response({"detail": str(exc), "code": exc.code}, status=exc.status_code)
        return Response(PosShiftSerializer(shift, context={"request": request}).data)


class PosShiftCashMovementView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, shift_id):
        company, _, _ = resolve_portal_company(request)
        try:
            amount = _parse_decimal(request.data.get("amount"), "0.00")
            mv = register_shift_cash_movement(
                company=company,
                shift_id=shift_id,
                movement_type=str(request.data.get("movement_type") or ""),
                amount=amount,
                reason=str(request.data.get("reason") or ""),
                reference=str(request.data.get("reference") or ""),
                actor=request.user,
            )
        except PosError as exc:
            return Response({"detail": str(exc), "code": exc.code}, status=exc.status_code)
        return Response(PosCashMovementSerializer(mv).data, status=status.HTTP_201_CREATED)
