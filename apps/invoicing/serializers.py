from decimal import Decimal

from django.db import IntegrityError, transaction
from django.db.models import Sum
from django.utils import timezone
from rest_framework import serializers
from rest_framework.exceptions import APIException

from apps.contacts.models import CommercialContact
from apps.inventory.models import ProductVariant, StockBalance, StorageLocation, Warehouse

from .models import SalesInvoice, SalesInvoiceLine, SalesInvoiceLineTax, SalesInvoicePayment
from .money import MoneyError, build_matias_money, compute_document

PRICE_EDIT_ROLES = {"owner", "admin", "accountant"}


class DraftConflict(APIException):
    status_code = 409
    default_detail = "La factura cambió en otra sesión. Recarga antes de guardar."
    default_code = "draft_version_conflict"


class SalesInvoiceLineTaxSerializer(serializers.ModelSerializer):
    class Meta:
        model = SalesInvoiceLineTax
        fields = ["tax_id", "code", "name", "rate", "kind", "taxable_base", "amount"]


class SalesInvoiceLineSerializer(serializers.ModelSerializer):
    taxes = SalesInvoiceLineTaxSerializer(many=True, read_only=True)

    class Meta:
        model = SalesInvoiceLine
        fields = [
            "id", "product", "variant", "product_name", "variant_sku", "variant_label",
            "description", "unit_code", "unit_name", "tax_behavior", "quantity",
            "unit_price", "net_unit_price", "price_includes_tax", "gross_amount", "discount_percent",
            "discount_amount", "global_discount_amount", "net_amount", "tax_amount",
            "total", "position", "taxes",
        ]


class SalesInvoicePaymentSerializer(serializers.ModelSerializer):
    class Meta:
        model = SalesInvoicePayment
        fields = [
            "id", "payment_method_id", "means_payment_id", "means_payment_name",
            "value_paid", "reference", "due_date", "duration_days", "position",
        ]


class SalesInvoiceSerializer(serializers.ModelSerializer):
    status_label = serializers.CharField(source="get_status_display", read_only=True)
    display_number = serializers.CharField(read_only=True)
    lines = SalesInvoiceLineSerializer(many=True, read_only=True)
    payments = SalesInvoicePaymentSerializer(many=True, read_only=True)
    warehouse_name = serializers.CharField(source="warehouse.name", read_only=True, default="")
    location_name = serializers.CharField(source="location.name", read_only=True, default="")
    payments_total = serializers.SerializerMethodField()
    balance_due = serializers.SerializerMethodField()
    matias_money = serializers.SerializerMethodField()

    class Meta:
        model = SalesInvoice
        fields = [
            "id", "status", "status_label", "display_number", "environment",
            "customer", "customer_name", "customer_dni", "customer_snapshot",
            "warehouse", "warehouse_name", "location", "location_name",
            "notes", "payment_terms", "credit_due_date", "credit_days",
            "global_discount_type", "global_discount_value", "global_discount_total",
            "subtotal_gross", "line_discount_total", "subtotal_net", "tax_total",
            "total", "currency", "version", "client_uuid", "prefix", "number",
            "document_uuid", "issued_at", "created_at", "updated_at", "lines",
            "payments", "payments_total", "balance_due", "matias_money",
        ]
        read_only_fields = fields

    def get_payments_total(self, obj) -> str:
        return f"{sum((p.value_paid for p in obj.payments.all()), Decimal('0.00')):.2f}"

    def get_balance_due(self, obj) -> str:
        paid = sum((p.value_paid for p in obj.payments.all()), Decimal("0.00"))
        return f"{max(obj.total - paid, Decimal('0.00')):.2f}"

    def get_matias_money(self, obj) -> dict:
        return build_stored_matias_money(obj)


def build_stored_matias_money(obj) -> dict:
    lines = list(obj.lines.all())
    sources = [
        {
            "product_name": line.product_name,
            "variant_sku": line.variant_sku,
            "description": line.description or line.product_name,
            "unit_code": line.unit_code,
        }
        for line in lines
    ]
    result = {
        "lines": [
            {
                "quantity": line.quantity,
                "unit_price": line.unit_price,
                "net_unit_price": line.net_unit_price,
                "price_includes_tax": line.price_includes_tax,
                "gross_amount": line.gross_amount,
                "discount_amount": line.discount_amount,
                "global_discount_amount": line.global_discount_amount,
                "net_amount": line.net_amount,
                "tax_amount": line.tax_amount,
                "total": line.total,
                "taxes": [
                    {
                        "tax_id": tax.tax_id,
                        "code": tax.code,
                        "name": tax.name,
                        "rate": tax.rate,
                        "kind": tax.kind,
                        "taxable_base": tax.taxable_base,
                        "amount": tax.amount,
                        "per_unit_amount": tax.amount / line.quantity if line.quantity else Decimal("0"),
                    }
                    for tax in line.taxes.all()
                ],
            }
            for line in lines
        ],
        "subtotal_net": obj.subtotal_net,
        "tax_exclusive_amount": sum((line.net_amount for line in lines if line.taxes.exists()), Decimal("0.00")),
        "tax_inclusive_amount": obj.subtotal_net + obj.tax_total,
        "payable_amount": obj.total,
        "tax_groups": [],
    }
    for line in lines:
        for tax in line.taxes.all():
            existing = next(
                (g for g in result["tax_groups"] if g["tax_id"] == tax.tax_id and g["rate"] == tax.rate),
                None,
            )
            if existing:
                existing["taxable_base"] += tax.taxable_base
                existing["amount"] += tax.amount
            else:
                result["tax_groups"].append(
                    {
                        "tax_id": tax.tax_id,
                        "code": tax.code,
                        "name": tax.name,
                        "rate": tax.rate,
                        "kind": tax.kind,
                        "taxable_base": tax.taxable_base,
                        "amount": tax.amount,
                    }
                )
    return build_matias_money(result, sources)


class InvoiceLineInputSerializer(serializers.Serializer):
    variant_id = serializers.IntegerField(min_value=1)
    quantity = serializers.DecimalField(max_digits=18, decimal_places=3)
    unit_price = serializers.DecimalField(max_digits=18, decimal_places=4, required=False, allow_null=True)
    description = serializers.CharField(max_length=255, required=False, allow_blank=True)
    discount_type = serializers.ChoiceField(choices=["", "percent", "amount"], required=False, default="")
    discount_value = serializers.DecimalField(max_digits=18, decimal_places=4, required=False, default=Decimal("0"))
    discount_reason = serializers.CharField(max_length=120, required=False, allow_blank=True)

    def validate(self, attrs):
        quantity = attrs["quantity"]
        if quantity <= 0:
            raise serializers.ValidationError({"quantity": "La cantidad debe ser mayor que cero."})
        if quantity < Decimal("0.001"):
            raise serializers.ValidationError({"quantity": "La cantidad mínima es 0.001."})
        if attrs.get("unit_price") is not None and attrs["unit_price"] < 0:
            raise serializers.ValidationError({"unit_price": "El precio no puede ser negativo."})
        if attrs.get("discount_value", Decimal("0")) < 0:
            raise serializers.ValidationError({"discount_value": "El descuento no puede ser negativo."})
        if attrs.get("discount_type") == "percent" and attrs.get("discount_value", Decimal("0")) > 100:
            raise serializers.ValidationError({"discount_value": "El porcentaje no puede superar 100."})
        return attrs


class InvoicePaymentInputSerializer(serializers.Serializer):
    payment_method_id = serializers.ChoiceField(choices=[1, 2], default=1)
    means_payment_id = serializers.IntegerField(min_value=1, default=10)
    means_payment_name = serializers.CharField(max_length=120, required=False, allow_blank=True)
    value_paid = serializers.DecimalField(max_digits=18, decimal_places=2, min_value=Decimal("0"))
    reference = serializers.CharField(max_length=120, required=False, allow_blank=True)
    due_date = serializers.DateField(required=False, allow_null=True)
    duration_days = serializers.IntegerField(min_value=0, required=False, allow_null=True)

    def validate(self, attrs):
        if attrs["payment_method_id"] == 2 and not attrs.get("due_date"):
            raise serializers.ValidationError({"due_date": "La fecha de vencimiento es obligatoria para crédito."})
        return attrs


class InvoiceDraftInputSerializer(serializers.Serializer):
    client_uuid = serializers.UUIDField(required=False)
    version = serializers.IntegerField(min_value=1, required=False)
    customer_id = serializers.UUIDField(required=False, allow_null=True)
    customer = serializers.JSONField(required=False)
    warehouse_id = serializers.IntegerField(required=False, allow_null=True)
    location_id = serializers.IntegerField(required=False, allow_null=True)
    notes = serializers.CharField(max_length=2000, required=False, allow_blank=True)
    payment_terms = serializers.ChoiceField(choices=["cash", "credit"], default="cash")
    credit_due_date = serializers.DateField(required=False, allow_null=True)
    credit_days = serializers.IntegerField(min_value=0, required=False, allow_null=True)
    global_discount = serializers.DictField(required=False)
    lines = InvoiceLineInputSerializer(many=True)
    payments = InvoicePaymentInputSerializer(many=True, required=False, default=list)

    def validate_lines(self, lines):
        if not lines:
            raise serializers.ValidationError("Agrega al menos un producto.")
        merged = {}
        order = []
        for line in lines:
            key = (
                line["variant_id"],
                str(line.get("unit_price") or ""),
                line.get("discount_type") or "",
                str(line.get("discount_value") or "0"),
            )
            if key in merged:
                merged[key]["quantity"] += line["quantity"]
                merged[key]["quantity"] = merged[key]["quantity"].quantize(Decimal("0.001"))
            else:
                merged[key] = dict(line)
                order.append(key)
        result = [merged[key] for key in order]
        for line in result:
            if line.get("unit_price") is not None:
                line["unit_price"] = line["unit_price"].quantize(Decimal("0.0001"))
        return result

    def validate_global_discount(self, value):
        if not value:
            return {"type": "", "value": Decimal("0")}
        discount_type = str(value.get("type") or "").strip()
        if discount_type not in ("", "percent", "amount"):
            raise serializers.ValidationError("El tipo de descuento general no es válido.")
        try:
            amount = Decimal(str(value.get("value") or "0"))
        except Exception:
            raise serializers.ValidationError("El valor del descuento general no es válido.")
        if amount < 0:
            raise serializers.ValidationError("El descuento general no puede ser negativo.")
        if discount_type == "percent" and amount > 100:
            raise serializers.ValidationError("El porcentaje general no puede superar 100.")
        return {"type": discount_type, "value": amount}

    def validate(self, attrs):
        company = self.context["company"]
        role = self.context.get("role_label", "")
        customer = None
        if attrs.get("customer_id"):
            customer = CommercialContact.objects.filter(tenant=company.tenant, pk=attrs["customer_id"], is_active=True).first()
            if not customer:
                raise serializers.ValidationError({"customer_id": "El cliente no existe en esta empresa."})
        if not customer:
            snapshot = attrs.get("customer") or {}
            if not str(snapshot.get("company_name") or "").strip() or not str(snapshot.get("dni") or "").strip():
                raise serializers.ValidationError({"customer": "Selecciona un cliente o registra nombre e identificación."})

        warehouse = None
        if attrs.get("warehouse_id"):
            warehouse = Warehouse.objects.filter(company=company, pk=attrs["warehouse_id"]).first()
            if not warehouse:
                raise serializers.ValidationError({"warehouse_id": "El almacén no pertenece a la empresa."})
        location = None
        if attrs.get("location_id"):
            location = StorageLocation.objects.filter(company=company, pk=attrs["location_id"]).first()
            if not location:
                raise serializers.ValidationError({"location_id": "La ubicación no pertenece a la empresa."})
            if warehouse and location.warehouse_id != warehouse.id:
                raise serializers.ValidationError({"location_id": "La ubicación no pertenece al almacén indicado."})

        variants = {
            variant.id: variant
            for variant in ProductVariant.objects.select_related("product__unit").filter(
                company=company, is_active=True, id__in=[line["variant_id"] for line in attrs["lines"]]
            )
        }
        if len(variants) != len({line["variant_id"] for line in attrs["lines"]}):
            raise serializers.ValidationError({"lines": "Algún producto no existe, está inactivo o es de otra empresa."})

        prepared = []
        for line in attrs["lines"]:
            variant = variants[line["variant_id"]]
            product = variant.product
            taxes = [
                {
                    "tax_id": tax.tax_id,
                    "code": tax.code,
                    "name": tax.name,
                    "rate": tax.rate,
                    "fixed_amount": tax.fixed_amount,
                }
                for tax in product.taxes.all()
            ] if product.tax_behavior == product.TAX_TAXED else []
            price = line.get("unit_price")
            if price is None:
                if (
                    not variant.price_includes_tax
                    and variant.base_price > Decimal("0")
                    and variant.final_price > variant.base_price
                ):
                    price = variant.base_price
                else:
                    price = variant.final_price or variant.base_price or Decimal("0")
            elif role not in PRICE_EDIT_ROLES:
                raise serializers.ValidationError(
                    {"lines": "Tu rol no puede modificar precios; usa el precio del catálogo."}
                )
            prepared.append(
                {
                    "variant": variant,
                    "product": product,
                    "quantity": line["quantity"],
                    "unit_price": price,
                    "price_includes_tax": variant.price_includes_tax,
                    "taxes": taxes,
                    "tax_behavior": product.tax_behavior,
                    "discount_type": line.get("discount_type") or "",
                    "discount_value": line.get("discount_value") or Decimal("0"),
                    "discount_reason": line.get("discount_reason") or "",
                    "description": line.get("description") or "",
                }
            )

        try:
            result = compute_document(prepared, attrs.get("global_discount") or {})
        except MoneyError as exc:
            raise serializers.ValidationError({"detail": str(exc)})

        if location:
            balances = {
                row["variant_id"]: row["total"]
                for row in StockBalance.objects.filter(
                    company=company, location=location, variant_id__in=variants.keys()
                )
                .values("variant_id")
                .annotate(total=Sum("quantity"))
            }
            requested = {}
            for line in prepared:
                requested[line["variant"].id] = requested.get(line["variant"].id, Decimal("0")) + line["quantity"]
            for variant_id, quantity in requested.items():
                available = balances.get(variant_id, Decimal("0"))
                if quantity > available:
                    raise serializers.ValidationError(
                        {"lines": f"Stock insuficiente para {variants[variant_id].sku}: disponible {available}."}
                    )

        payments = attrs.get("payments") or []
        paid = sum((payment["value_paid"] for payment in payments), Decimal("0.00"))
        if paid > result["total"]:
            raise serializers.ValidationError({"payments": "Los pagos no pueden superar el total de la factura."})

        attrs["_customer"] = customer
        attrs["_warehouse"] = warehouse
        attrs["_location"] = location
        attrs["_prepared"] = prepared
        attrs["_result"] = result
        return attrs


def _customer_snapshot(customer, data):
    if customer:
        return {
            "company_name": customer.company_name,
            "dni": customer.dni,
            "email": customer.email,
            "identity_document_id": customer.identity_document_id,
            "identity_document_code": customer.identity_document_code,
            "verification_digit": customer.verification_digit,
            "type_organization_id": customer.type_organization_id,
            "tax_regime_id": customer.tax_regime_id,
            "tax_level_id": customer.tax_level_id,
            "country_id": customer.country_id,
            "department_id": customer.department_id,
            "city_id": customer.city_id,
            "address": customer.address,
            "postal_code": customer.postal_code,
            "mobile": customer.mobile,
            "contact_id": str(customer.id),
        }
    snapshot = dict(data.get("customer") or {})
    allowed = {
        "company_name", "dni", "email", "identity_document_id", "identity_document_code",
        "verification_digit", "type_organization_id", "tax_regime_id", "tax_level_id",
        "country_id", "department_id", "city_id", "address", "postal_code", "mobile",
        "consumer_final",
    }
    return {key: snapshot.get(key, "") for key in allowed if key in snapshot}


def save_draft(serializer: InvoiceDraftInputSerializer, *, instance=None, actor=None):
    data = serializer.validated_data
    company = serializer.context["company"]
    result = data["_result"]
    customer = data["_customer"]
    snapshot = _customer_snapshot(customer, data)
    client_uuid = data.get("client_uuid")
    with transaction.atomic():
        if instance is not None:
            if instance.status != SalesInvoice.STATUS_DRAFT:
                raise serializers.ValidationError({"detail": "Solo se pueden editar borradores."})
            invoice = SalesInvoice.objects.select_for_update().get(pk=instance.pk)
            expected = data.get("version")
            if expected is not None and expected != invoice.version:
                raise DraftConflict({"version": "La factura cambió en otra sesión. Recarga antes de guardar."})
        else:
            existing = SalesInvoice.objects.filter(company=company, client_uuid=client_uuid).first() if client_uuid else None
            if existing:
                return existing, False
            invoice = SalesInvoice(company=company, client_uuid=client_uuid)
        invoice.customer = customer
        invoice.customer_name = snapshot["company_name"]
        invoice.customer_dni = snapshot["dni"]
        invoice.customer_snapshot = snapshot
        invoice.environment = company.environment
        invoice.warehouse = data["_warehouse"]
        invoice.location = data["_location"]
        invoice.notes = data.get("notes") or ""
        invoice.payment_terms = data.get("payment_terms") or SalesInvoice.PAYMENT_CASH
        invoice.credit_due_date = data.get("credit_due_date")
        invoice.credit_days = data.get("credit_days")
        global_discount = result["global_discount_input"]
        invoice.global_discount_type = global_discount["type"]
        invoice.global_discount_value = global_discount["value"]
        invoice.global_discount_total = result["global_discount_total"]
        invoice.subtotal_gross = result["subtotal_gross"]
        invoice.line_discount_total = result["line_discount_total"]
        invoice.subtotal_net = result["subtotal_net"]
        invoice.tax_total = result["tax_total"]
        invoice.total = result["total"]
        invoice.currency = "COP"
        if instance is None:
            invoice.created_by = actor
            invoice.version = 1
        else:
            invoice.version += 1
        try:
            with transaction.atomic():
                invoice.save()
        except IntegrityError:
            if instance is None and client_uuid:
                existing = SalesInvoice.objects.filter(company=company, client_uuid=client_uuid).first()
                if existing:
                    return existing, False
            raise

        if instance is not None:
            invoice.preparations.filter(status="prepared").update(
                status="invalidated", invalidated_at=timezone.now()
            )

        invoice.lines.all().delete()
        for position, (prepared, computed) in enumerate(zip(data["_prepared"], result["lines"])):
            variant = prepared["variant"]
            product = prepared["product"]
            unit = product.unit
            line = SalesInvoiceLine.objects.create(
                invoice=invoice,
                product=product,
                variant=variant,
                product_name=product.name,
                variant_sku=variant.sku,
                variant_label=variant.combination_key or "",
                description=prepared["description"] or product.name,
                unit_code=(unit.matias_unit_id if unit else ""),
                unit_name=(unit.alias or unit.name) if unit else "",
                tax_behavior=prepared["tax_behavior"],
                quantity=computed["quantity"],
                unit_price=computed["unit_price"],
                net_unit_price=computed["net_unit_price"],
                price_includes_tax=prepared["price_includes_tax"],
                gross_amount=computed["gross_amount"],
                discount_percent=(
                    prepared["discount_value"] if prepared["discount_type"] == "percent" else Decimal("0")
                ),
                discount_amount=computed["discount_amount"],
                global_discount_amount=computed["global_discount_amount"],
                net_amount=computed["net_amount"],
                tax_amount=computed["tax_amount"],
                total=computed["total"],
                taxes_snapshot=[
                    {
                        "tax_id": tax["tax_id"],
                        "code": tax["code"],
                        "name": tax["name"],
                        "rate": str(tax["rate"]),
                    }
                    for tax in prepared["taxes"]
                ],
                position=position,
            )
            for tax_position, tax in enumerate(computed["taxes"]):
                SalesInvoiceLineTax.objects.create(
                    line=line,
                    tax_id=tax["tax_id"],
                    code=tax["code"],
                    name=tax["name"],
                    rate=tax["rate"],
                    kind=tax["kind"],
                    taxable_base=tax["taxable_base"],
                    amount=tax["amount"],
                    position=tax_position,
                )

        invoice.payments.all().delete()
        for position, payment in enumerate(data.get("payments") or []):
            SalesInvoicePayment.objects.create(
                invoice=invoice,
                payment_method_id=payment["payment_method_id"],
                means_payment_id=payment["means_payment_id"],
                means_payment_name=payment.get("means_payment_name") or "",
                value_paid=payment["value_paid"],
                reference=payment.get("reference") or "",
                due_date=payment.get("due_date"),
                duration_days=payment.get("duration_days"),
                position=position,
            )
    return invoice, True

class InvoicePrepareInputSerializer(serializers.Serializer):
    resolution_id = serializers.CharField(max_length=40)
    graphic_representation = serializers.BooleanField(default=True)
    send_email = serializers.BooleanField(default=False)

    def validate_resolution_id(self, value):
        value = str(value).strip()
        if not value:
            raise serializers.ValidationError("Selecciona una resolución de numeración.")
        return value
