from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any

from django.db import transaction
from django.db.models import Case, IntegerField, Prefetch, Q, Sum, Value, When
from django.utils import timezone

from apps.contacts.models import CommercialContact
from apps.inventory.models import (
    Product,
    ProductCategory,
    ProductImage,
    ProductVariant,
    StockBalance,
)
from apps.invoicing.models import StockReservation
from apps.invoicing.money import MoneyError, compute_document
from apps.media import services as media_services
from apps.pos.models import (
    PosConfig,
    PosFavoriteProduct,
    PosRegister,
    PosSale,
    PosSaleAudit,
    PosSaleLine,
    PosSaleLineTax,
    PosShift,
)
from apps.pos.services import PosError, get_or_create_pos_config
from apps.tenants.models import TenantUser


def get_cashier_pos_permissions(company, user) -> dict[str, Any]:
    if getattr(user, "is_superuser", False):
        return {"role": "owner", "can_edit_price": True, "max_discount_percent": "100.00"}
    membership = TenantUser.objects.filter(tenant=company.tenant, user=user, is_active=True).first()
    role = (membership.role if membership else "member").lower()
    if role in {"owner", "admin"}:
        return {"role": role, "can_edit_price": True, "max_discount_percent": "100.00"}
    return {"role": role, "can_edit_price": False, "max_discount_percent": "15.00"}


def _resolve_register_location_id(register: PosRegister):
    return register.location_id or register.establishment.default_location_id


def _available_stock_map(company, location_id, variant_ids: list[int]) -> dict[int, Decimal]:
    if not location_id or not variant_ids:
        return {}
    balances = {
        b["variant_id"]: Decimal(str(b["quantity"] or 0))
        for b in StockBalance.objects.filter(
            company=company, location_id=location_id, variant_id__in=variant_ids
        ).values("variant_id", "quantity")
    }
    reserved = {
        r["variant_id"]: Decimal(str(r["total"] or 0))
        for r in StockReservation.objects.filter(
            company=company,
            location_id=location_id,
            variant_id__in=variant_ids,
            status=StockReservation.STATUS_ACTIVE,
        )
        .values("variant_id")
        .annotate(total=Sum("quantity"))
    }
    return {vid: max(Decimal("0.000"), balances.get(vid, Decimal("0.000")) - reserved.get(vid, Decimal("0.000"))) for vid in variant_ids}


def get_pos_terminal_context(company, user) -> dict[str, Any]:
    cfg = get_or_create_pos_config(company)
    perms = get_cashier_pos_permissions(company, user)
    registers = list(
        PosRegister.objects.select_related("establishment", "location", "establishment__default_location")
        .filter(company=company, environment=company.environment, is_active=True, establishment__is_active=True)
        .order_by("establishment__name", "name")
    )
    open_shifts = {
        str(s.register_id): s
        for s in PosShift.objects.select_related("register", "cashier").filter(
            company=company, environment=company.environment, status=PosShift.STATUS_OPEN
        )
    }
    categories = list(
        ProductCategory.objects.filter(company=company, is_active=True)
        .order_by("name")
        .values("id", "name")
    )
    suspended_count = PosSale.objects.filter(
        company=company, environment=company.environment, commercial_status=PosSale.COMMERCIAL_SUSPENDED
    ).count()

    reg_rows = []
    for r in registers:
        sh = open_shifts.get(str(r.id))
        reg_rows.append(
            {
                "id": str(r.id),
                "name": r.name,
                "terminal_number": r.terminal_number,
                "cashier_type": r.cashier_type,
                "establishment_id": str(r.establishment_id),
                "establishment_name": r.establishment.name,
                "location_id": _resolve_register_location_id(r),
                "open_shift": (
                    {
                        "id": str(sh.id),
                        "status": sh.status,
                        "opened_at": sh.opened_at.isoformat(),
                        "cashier_email": sh.cashier.email,
                        "opening_cash_amount": f"{sh.opening_cash_amount:.2f}",
                    }
                    if sh
                    else None
                ),
            }
        )

    from .checkout_services import ensure_default_pos_payment_methods

    payment_methods = [
        {
            "id": str(pm.id),
            "name": pm.name,
            "code": pm.code,
            "category": pm.category,
            "payment_method_id": pm.fiscal_payment_method_id,
            "means_payment_id": pm.means_payment_id,
            "means_payment_name": pm.means_payment_name,
            "affects_cash_drawer": pm.affects_cash_drawer,
            "requires_reference": pm.requires_reference,
            "is_active": pm.is_active,
        }
        for pm in ensure_default_pos_payment_methods(company)
        if pm.is_active
    ]

    return {
        "company": {
            "id": str(company.id),
            "legal_name": company.legal_name,
            "nit": company.nit,
            "environment": company.environment,
        },
        "cashier": {
            "id": str(user.id),
            "email": user.email,
            "full_name": getattr(user, "full_name", "") or user.email,
            **perms,
        },
        "config": {
            "default_document_mode": cfg.default_document_mode,
            "require_open_shift": cfg.require_open_shift,
            "thermal_paper_width_mm": cfg.thermal_paper_width_mm,
        },
        "registers": reg_rows,
        "categories": [{"id": str(c["id"]), "name": c["name"]} for c in categories],
        "payment_methods": payment_methods,
        "suspended_count": suspended_count,
        "default_customer": {
            "id": None,
            "name": "Consumidor final",
            "dni": "222222222222",
        },
    }


def _pos_price_includes_tax(product: Product, variant: ProductVariant) -> bool:
    """En POS se muestra `final_price`; si `final_price > base_price` con impuestos, ya incluye impuesto."""
    if variant.price_includes_tax:
        return True
    return bool(
        product.tax_behavior == product.TAX_TAXED
        and variant.base_price > Decimal("0")
        and variant.final_price > variant.base_price
    )


def search_pos_catalog(
    *,
    company,
    register: PosRegister | None,
    query: str = "",
    category_id: str = "",
    favorites_only: bool = False,
    page: int = 1,
    page_size: int = 24,
) -> dict[str, Any]:
    clean_q = (query or "").strip()
    page = max(1, int(page or 1))
    page_size = min(60, max(1, int(page_size or 24)))
    location_id = _resolve_register_location_id(register) if register else None

    qs = (
        Product.objects.filter(company=company, is_active=True, variants__is_active=True)
        .select_related("category", "unit")
        .prefetch_related(
            "taxes",
            Prefetch("variants", queryset=ProductVariant.objects.filter(is_active=True).order_by("position", "id")),
            Prefetch(
                "images",
                queryset=ProductImage.objects.select_related("asset").order_by("-is_primary", "position", "id"),
            ),
        )
        .distinct()
    )

    if category_id:
        qs = qs.filter(category_id=category_id)
    if favorites_only:
        fav_ids = PosFavoriteProduct.objects.filter(
            company=company, environment=company.environment
        ).values_list("product_id", flat=True)
        qs = qs.filter(id__in=fav_ids)

    if clean_q:
        qs = qs.filter(
            Q(variants__barcode__iexact=clean_q)
            | Q(variants__sku__iexact=clean_q)
            | Q(commercial_reference__iexact=clean_q)
            | Q(name__icontains=clean_q)
            | Q(variants__sku__icontains=clean_q)
            | Q(variants__barcode__icontains=clean_q)
            | Q(commercial_reference__icontains=clean_q)
        ).annotate(
            match_rank=Case(
                When(variants__barcode__iexact=clean_q, then=Value(0)),
                When(variants__sku__iexact=clean_q, then=Value(1)),
                When(commercial_reference__iexact=clean_q, then=Value(2)),
                default=Value(3),
                output_field=IntegerField(),
            )
        ).order_by("match_rank", "name", "id")
    else:
        qs = qs.order_by("name", "id")

    total_count = qs.count()
    offset = (page - 1) * page_size
    products = list(qs[offset : offset + page_size])

    all_variant_ids = [v.id for p in products for v in p.variants.all()]
    stock_map = _available_stock_map(company, location_id, all_variant_ids)
    fav_set = set(
        PosFavoriteProduct.objects.filter(
            company=company, environment=company.environment, product_id__in=[p.id for p in products]
        ).values_list("product_id", flat=True)
    )

    items = []
    exact_match = None
    for p in products:
        primary_img = next((img for img in p.images.all() if img.asset_id), None)
        thumb_url = ""
        if primary_img and primary_img.asset_id:
            urls = media_services.signed_variant_urls(primary_img.asset, {"thumbnail"})
            thumb_url = urls.get("thumbnail") or ""
        unit_name = p.unit.name if p.unit_id else "Unidad"
        unit_code = (p.unit.matias_unit_id or p.unit.code) if p.unit_id else "1093"
        allow_decimal = bool(p.unit and getattr(p.unit, "quantity_precision", 0) > 0)
        taxes_out = [
            {
                "tax_id": str(t.tax_id),
                "code": t.code,
                "name": t.name,
                "rate": str(t.rate),
                "fixed_amount": str(t.fixed_amount),
                "kind": "fixed" if t.fixed_amount > 0 and t.rate == 0 else "percent",
            }
            for t in p.taxes.all()
        ]
        variants_out = []
        total_stock = Decimal("0.000")
        for v in p.variants.all():
            avail = stock_map.get(v.id, Decimal("0.000")) if location_id else Decimal("999999.000")
            total_stock += avail
            v_dict = {
                "id": v.id,
                "sku": v.sku,
                "barcode": v.barcode,
                "label": v.combination_key or v.sku,
                "price": str(v.final_price),
                "base_price": str(v.base_price),
                "price_includes_tax": _pos_price_includes_tax(p, v),
                "available_stock": f"{avail:.3f}",
            }
            variants_out.append(v_dict)
            if clean_q and (v.barcode.lower() == clean_q.lower() or v.sku.lower() == clean_q.lower()):
                exact_match = {"product_id": p.id, "variant": v_dict}

        if not variants_out:
            continue
        default_v = variants_out[0]
        items.append(
            {
                "id": p.id,
                "name": p.name,
                "commercial_reference": p.commercial_reference,
                "category_id": str(p.category_id) if p.category_id else None,
                "category_name": p.category.name if p.category_id else "",
                "tax_behavior": p.tax_behavior,
                "unit_code": unit_code,
                "unit_name": unit_name,
                "allow_decimal": allow_decimal,
                "thumbnail_url": thumb_url,
                "is_favorite": p.id in fav_set,
                "taxes": taxes_out,
                "default_variant": default_v,
                "variants": variants_out,
                "total_available_stock": f"{total_stock:.3f}",
            }
        )

    return {
        "page": page,
        "page_size": page_size,
        "total": total_count,
        "has_next": offset + page_size < total_count,
        "exact_match": exact_match if exact_match and len(items) == 1 else None,
        "results": items,
    }


def toggle_pos_favorite(*, company, product_id: int, variant_id: int | None, user) -> bool:
    product = Product.objects.filter(id=product_id, company=company, is_active=True).first()
    if not product:
        raise PosError("Producto no encontrado.", code="product_not_found", status_code=404)
    variant = None
    if variant_id:
        variant = ProductVariant.objects.filter(id=variant_id, product=product, company=company).first()
    existing = PosFavoriteProduct.objects.filter(
        company=company, environment=company.environment, product=product, variant=variant
    ).first()
    if existing:
        existing.delete()
        return False
    PosFavoriteProduct.objects.create(
        company=company, environment=company.environment, product=product, variant=variant, created_by=user
    )
    return True


def _validate_and_calculate_lines(
    *,
    company,
    register: PosRegister,
    raw_lines: list[dict[str, Any]],
    general_discount_type: str,
    general_discount_value: str | Decimal,
    user,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    if not raw_lines:
        raise PosError("Agrega al menos un producto al carrito.", code="empty_cart")
    perms = get_cashier_pos_permissions(company, user)
    max_disc = Decimal(perms["max_discount_percent"])
    location_id = _resolve_register_location_id(register)

    variant_ids = [int(l["variant_id"]) for l in raw_lines if l.get("variant_id")]
    variants = {
        v.id: v
        for v in ProductVariant.objects.select_related("product", "product__unit")
        .prefetch_related("product__taxes")
        .filter(id__in=variant_ids, company=company, is_active=True, product__is_active=True)
    }
    stock_map = _available_stock_map(company, location_id, list(variants.keys()))

    prepared_inputs = []
    enriched_meta = []
    for raw in raw_lines:
        vid = int(raw.get("variant_id") or 0)
        variant = variants.get(vid)
        if not variant:
            raise PosError("Una variante seleccionada no existe o está inactiva.", code="variant_not_found")
        product = variant.product
        try:
            qty = Decimal(str(raw.get("quantity") or "0"))
        except (InvalidOperation, TypeError) as exc:
            raise PosError("Cantidad inválida.", code="invalid_quantity") from exc
        if qty <= Decimal("0"):
            raise PosError("La cantidad debe ser mayor a cero.", code="invalid_quantity")

        if location_id:
            avail = stock_map.get(vid, Decimal("0.000"))
            if avail <= Decimal("0.000") or qty > avail:
                raise PosError(
                    f"Stock insuficiente para {product.name} ({variant.sku}): disponible {avail:.3f}.",
                    code="insufficient_stock",
                )

        orig_price = variant.final_price
        req_price = Decimal(str(raw["unit_price"])) if raw.get("unit_price") not in (None, "") else orig_price
        if req_price < Decimal("0"):
            raise PosError("El precio no puede ser negativo.", code="negative_price")
        price_overridden = req_price.quantize(Decimal("0.0001")) != orig_price.quantize(Decimal("0.0001"))
        if price_overridden and not perms["can_edit_price"]:
            raise PosError(
                "No tienes autorización para modificar precios en POS.",
                code="price_override_forbidden",
                status_code=403,
            )

        disc_type = str(raw.get("discount_type") or "")
        disc_val = Decimal(str(raw.get("discount_value") or "0"))
        if disc_val < Decimal("0"):
            raise PosError("El descuento no puede ser negativo.", code="negative_discount")
        if disc_type == "percent" and disc_val > max_disc:
            raise PosError(
                f"El descuento por línea ({disc_val}%) supera tu límite autorizado ({max_disc}%).",
                code="discount_limit_exceeded",
                status_code=403,
            )

        taxes_list = [
            {
                "tax_id": str(t.tax_id),
                "code": t.code,
                "name": t.name,
                "rate": t.rate,
                "fixed_amount": t.fixed_amount,
                "kind": "fixed" if t.fixed_amount > 0 and t.rate == 0 else "percent",
            }
            for t in product.taxes.all()
        ]
        effective_includes_tax = _pos_price_includes_tax(product, variant)
        prepared_inputs.append(
            {
                "quantity": qty,
                "unit_price": req_price,
                "price_includes_tax": effective_includes_tax,
                "taxes": taxes_list,
                "discount_type": disc_type,
                "discount_value": disc_val,
                "tax_behavior": product.tax_behavior,
            }
        )
        enriched_meta.append(
            {
                "product": product,
                "variant": variant,
                "orig_price": orig_price,
                "price_overridden": price_overridden,
                "price_includes_tax": effective_includes_tax,
                "disc_type": disc_type,
                "disc_val": disc_val,
                "taxes_list": taxes_list,
                "notes": str(raw.get("notes") or "")[:200],
            }
        )

    g_type = str(general_discount_type or "")
    g_val = Decimal(str(general_discount_value or "0"))
    if g_val < Decimal("0"):
        raise PosError("El descuento general no puede ser negativo.", code="negative_discount")
    if g_type == "percent" and g_val > max_disc:
        raise PosError(
            f"El descuento general ({g_val}%) supera tu límite autorizado ({max_disc}%).",
            code="discount_limit_exceeded",
            status_code=403,
        )

    try:
        money = compute_document(
            prepared_inputs,
            global_discount={"type": g_type, "value": g_val} if g_type else None,
        )
    except MoneyError as exc:
        raise PosError(str(exc), code="money_validation_error", status_code=400) from exc

    return enriched_meta, money


def save_or_suspend_pos_sale(
    *,
    company,
    register_id: str,
    user,
    data: dict[str, Any],
    suspend: bool = False,
    sale_id: str | None = None,
) -> PosSale:
    cfg = get_or_create_pos_config(company)
    with transaction.atomic():
        register = (
            PosRegister.objects.select_for_update()
            .select_related("establishment")
            .filter(id=register_id, company=company, environment=company.environment, is_active=True)
            .first()
        )
        if not register:
            raise PosError("Caja POS no encontrada o inactiva.", code="register_not_found", status_code=404)

        shift = PosShift.objects.filter(register=register, status=PosShift.STATUS_OPEN).first()
        if cfg.require_open_shift and not shift:
            raise PosError("Debes abrir un turno de caja antes de registrar ventas.", code="shift_required", status_code=409)

        if sale_id:
            sale = (
                PosSale.objects.select_for_update()
                .filter(id=sale_id, company=company, environment=company.environment)
                .first()
            )
            if not sale:
                raise PosError("Borrador de venta no encontrado.", code="sale_not_found", status_code=404)
            expected_ver = data.get("version")
            if expected_ver is not None and int(expected_ver) != sale.version:
                raise PosError(
                    "Esta venta fue modificada desde otra terminal. Recárgala antes de continuar.",
                    code="version_conflict",
                    status_code=409,
                )
        else:
            sale = PosSale(
                company=company,
                environment=company.environment,
                establishment=register.establishment,
                register=register,
                shift=shift,
                cashier=user,
            )

        customer = None
        customer_name = "Consumidor final"
        customer_dni = "222222222222"
        customer_snapshot: dict[str, Any] = {}
        if data.get("customer_id"):
            customer = CommercialContact.objects.filter(
                id=data["customer_id"], tenant=company.tenant, is_active=True
            ).first()
            if not customer:
                raise PosError("Cliente no encontrado.", code="customer_not_found", status_code=404)
            customer_name = customer.company_name
            customer_dni = customer.dni
            customer_snapshot = customer.to_matias_customer_payload()

        g_type = str(data.get("general_discount_type") or "")
        g_val = str(data.get("general_discount_value") or "0")
        enriched_meta, money = _validate_and_calculate_lines(
            company=company,
            register=register,
            raw_lines=data.get("lines") or [],
            general_discount_type=g_type,
            general_discount_value=g_val,
            user=user,
        )

        sale.register = register
        sale.establishment = register.establishment
        sale.shift = shift
        sale.customer = customer
        sale.customer_name = customer_name
        sale.customer_dni = customer_dni
        sale.customer_snapshot = customer_snapshot
        sale.document_mode = str(data.get("document_mode") or cfg.default_document_mode)
        sale.commercial_status = PosSale.COMMERCIAL_SUSPENDED if suspend else PosSale.COMMERCIAL_DRAFT
        sale.suspended_at = timezone.now() if suspend else None
        sale.general_discount_type = g_type
        sale.general_discount_value = Decimal(str(g_val or "0"))
        sale.subtotal_gross = money["subtotal_gross"]
        sale.discount_total = money["line_discount_total"] + money["global_discount_total"]
        sale.subtotal_net = money["subtotal_net"]
        sale.tax_total = money["tax_total"]
        sale.total = money["total"]
        sale.notes = str(data.get("notes") or "")[:255]
        if sale.pk and sale_id:
            sale.version += 1
        sale.save()

        sale.lines.all().delete()
        for idx, (meta, mline) in enumerate(zip(enriched_meta, money["lines"]), start=1):
            p = meta["product"]
            v = meta["variant"]
            line_obj = PosSaleLine.objects.create(
                sale=sale,
                position=idx,
                product=p,
                variant=v,
                product_name=p.name,
                variant_sku=v.sku,
                variant_label=v.combination_key or v.sku,
                barcode=v.barcode,
                unit_code=(p.unit.matias_unit_id or p.unit.code) if p.unit_id else "1093",
                unit_name=p.unit.name if p.unit_id else "Unidad",
                allow_decimal_quantity=bool(p.unit and getattr(p.unit, "quantity_precision", 0) > 0),
                quantity=mline["quantity"],
                unit_price=mline["net_unit_price"],
                original_unit_price=meta["orig_price"],
                price_overridden=meta["price_overridden"],
                price_includes_tax=meta["price_includes_tax"],
                discount_type=meta["disc_type"],
                discount_value=meta["disc_val"],
                discount_amount=mline["discount_amount"],
                global_discount_amount=mline["global_discount_amount"],
                gross_amount=mline["gross_amount"],
                net_amount=mline["net_amount"],
                tax_amount=mline["tax_amount"],
                total=mline["total"],
                taxes_snapshot=[
                    {
                        "tax_id": t["tax_id"],
                        "name": t["name"],
                        "rate": str(t["rate"]),
                        "amount": str(t["amount"]),
                    }
                    for t in mline["taxes"]
                ],
                notes=meta["notes"],
            )
            for tidx, mtax in enumerate(mline["taxes"], start=1):
                PosSaleLineTax.objects.create(
                    line=line_obj,
                    tax_id=mtax["tax_id"],
                    code=mtax["code"],
                    name=mtax["name"],
                    rate=mtax["rate"],
                    kind=mtax["kind"],
                    taxable_base=mtax["taxable_base"],
                    amount=mtax["amount"],
                    position=tidx,
                )

        PosSaleAudit.objects.create(
            sale=sale,
            actor=user,
            action="sale.suspended" if suspend else "sale.draft_saved",
            details={"total": str(sale.total), "lines_count": len(enriched_meta), "version": sale.version},
        )
        return sale


def resume_pos_sale(*, company, sale_id: str, register_id: str | None, user) -> dict[str, Any]:
    with transaction.atomic():
        sale = (
            PosSale.objects.select_for_update()
            .select_related("register", "register__establishment")
            .prefetch_related("lines")
            .filter(id=sale_id, company=company, environment=company.environment)
            .first()
        )
        if not sale:
            raise PosError("Venta suspendida no encontrada.", code="sale_not_found", status_code=404)
        if sale.commercial_status not in {PosSale.COMMERCIAL_DRAFT, PosSale.COMMERCIAL_SUSPENDED}:
            raise PosError("La venta ya fue descartada.", code="sale_discarded", status_code=409)

        target_reg = sale.register
        if register_id and str(register_id) != str(sale.register_id):
            target_reg = PosRegister.objects.filter(
                id=register_id, company=company, environment=company.environment, is_active=True
            ).first()
            if not target_reg:
                raise PosError("Caja destino inválida.", code="register_not_found", status_code=404)
            sale.register = target_reg
            sale.establishment = target_reg.establishment

        location_id = _resolve_register_location_id(target_reg)
        v_ids = [l.variant_id for l in sale.lines.all() if l.variant_id]
        stock_map = _available_stock_map(company, location_id, v_ids)
        warnings = []
        for l in sale.lines.all():
            if location_id and l.variant_id:
                avail = stock_map.get(l.variant_id, Decimal("0.000"))
                if avail < l.quantity:
                    warnings.append(
                        f"{l.product_name}: stock actual {avail:.3f} menor a cantidad en carrito ({l.quantity:.3f})."
                    )

        sale.commercial_status = PosSale.COMMERCIAL_DRAFT
        sale.version += 1
        sale.save(update_fields=["register", "establishment", "commercial_status", "version", "updated_at"])
        PosSaleAudit.objects.create(sale=sale, actor=user, action="sale.resumed", details={"warnings": warnings})
        return {"sale": sale, "stock_warnings": warnings}
