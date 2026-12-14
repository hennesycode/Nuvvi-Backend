"""Servicios de escritura y cálculo de productos, variantes, impuestos e imágenes.

Toda mutación pasa por aquí para que la API, la duplicación y las pruebas compartan
las mismas invariantes: aislamiento por empresa, SKU único por empresa, una variante
por combinación, precios recalculados con ``Decimal`` y auditoría/transacción en la
capa de vista.
"""
import hashlib
from decimal import Decimal, ROUND_HALF_UP
from io import BytesIO
from pathlib import Path
import uuid

from django.core.files.base import ContentFile
from django.db import transaction
from django.http import FileResponse, Http404, HttpResponse, HttpResponseRedirect
from PIL import Image, UnidentifiedImageError
from rest_framework.exceptions import ValidationError

from apps.media import services as media_services
from apps.media.models import MediaAsset

from . import catalogs, product_domain, stock_services
from .models import (
    InventorySettings,
    Product,
    ProductAttribute,
    ProductAttributeUsage,
    ProductImage,
    ProductPriceHistory,
    ProductStockPolicy,
    ProductTax,
    ProductVariant,
    ProductVariantAttributeValue,
    StockMovement,
)

MAX_IMAGES_PER_PRODUCT = 8
MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_IMAGE_PIXELS = 40_000_000
MAIN_IMAGE_MAX = 1600
THUMBNAIL_MAX = 320
REASON_CREATED = "creacion"
REASON_UPDATED = "precios_actualizados"
REASON_TAXES = "impuestos_actualizados"


class ProductWriteService:
    """Operaciones transaccionales sobre productos. El llamador abre ``atomic``."""

    # ------------------------------------------------------------------ settings
    def _lock_settings(self, company):
        settings_obj, _ = InventorySettings.objects.select_for_update().get_or_create(company=company)
        return settings_obj

    def _settings_for_read(self, company):
        return InventorySettings.objects.filter(company=company).first()

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def _assert_company(company, obj, field, message):
        if obj is not None and getattr(obj, "company_id", None) != company.pk:
            raise ValidationError({field: message})

    def _resolve_identification_name(self, company, identification_id):
        identification_id = str(identification_id or "").strip()
        if not identification_id:
            return ""
        catalog = catalogs.synced_catalogs(company.environment).get("type_item_identifications") or []
        found = catalogs.find_identification(catalog, identification_id)
        return found[1] if found else ""

    def _prepare_taxes(self, company, raw_taxes, tax_behavior):
        raw_taxes = raw_taxes or []
        if tax_behavior != Product.TAX_TAXED and raw_taxes:
            raise ValidationError(
                {"taxes": "Un producto exento o excluido no puede tener impuestos configurados."}
            )
        catalog = catalogs.synced_catalogs(company.environment).get("taxes") or []
        seen, prepared = set(), []
        for row in raw_taxes:
            tax_id = str(row.get("tax_id") or "").strip()
            if not tax_id:
                raise ValidationError({"taxes": "Cada impuesto requiere un identificador."})
            if tax_id in seen:
                raise ValidationError({"taxes": f"El impuesto {tax_id} está repetido."})
            seen.add(tax_id)
            rate = Decimal(row.get("rate") or 0)
            fixed = Decimal(row.get("fixed_amount") or 0)
            if rate < 0 or fixed < 0:
                raise ValidationError({"taxes": "Los impuestos no pueden ser negativos."})
            identity = catalogs.find_tax(catalog, tax_id)
            code = str(row.get("code") or (identity[1] if identity else "")).strip()[:20]
            name = str(row.get("name") or (identity[2] if identity else "") or tax_id).strip()[:120]
            prepared.append(
                {
                    "tax_id": tax_id,
                    "code": code,
                    "name": name,
                    "rate": product_domain.q4(rate),
                    "fixed_amount": product_domain.q4(fixed),
                }
            )
        return prepared

    def _existing_taxes(self, product):
        return [
            {
                "tax_id": tax.tax_id,
                "code": tax.code,
                "name": tax.name,
                "rate": tax.rate,
                "fixed_amount": tax.fixed_amount,
            }
            for tax in product.taxes.all()
        ]

    def _sync_taxes(self, product, prepared_taxes):
        product.taxes.all().delete()
        ProductTax.objects.bulk_create(
            [
                ProductTax(
                    company=product.company,
                    product=product,
                    tax_id=row["tax_id"],
                    code=row["code"],
                    name=row["name"],
                    rate=row["rate"],
                    fixed_amount=row["fixed_amount"],
                )
                for row in prepared_taxes
            ]
        )

    def _prepare_attributes(self, company, entries):
        entries = entries or []
        seen_attributes, prepared = set(), []
        for entry in entries:
            attribute = entry.get("attribute")
            if attribute is None:
                raise ValidationError({"attributes": "Cada atributo requiere un identificador."})
            self._assert_company(
                company, attribute, "attributes", "El atributo pertenece a otra empresa."
            )
            if not attribute.is_active:
                raise ValidationError({"attributes": f"El atributo «{attribute.name}» está inactivo."})
            if attribute.pk in seen_attributes:
                raise ValidationError({"attributes": f"El atributo «{attribute.name}» está repetido."})
            seen_attributes.add(attribute.pk)
            values = entry.get("values") or []
            if not values:
                raise ValidationError(
                    {"attributes": f"El atributo «{attribute.name}» requiere al menos un valor."}
                )
            seen_values, prepared_values = set(), []
            for value in values:
                self._assert_company(
                    company, value.attribute, "attributes", "El atributo del valor pertenece a otra empresa."
                )
                if value.attribute_id != attribute.pk:
                    raise ValidationError(
                        {"attributes": f"El valor «{value.value}» no pertenece al atributo «{attribute.name}»."}
                    )
                if not value.is_active:
                    raise ValidationError(
                        {"attributes": f"El valor «{value.value}» está inactivo."}
                    )
                if value.pk in seen_values:
                    raise ValidationError({"attributes": "Un valor de atributo está repetido."})
                seen_values.add(value.pk)
                prepared_values.append(value)
            prepared.append({"attribute": attribute, "values": prepared_values})
        return prepared

    def _sync_attribute_usages(self, product, prepared_attributes):
        wanted = {entry["attribute"].pk for entry in prepared_attributes}
        product.attribute_usages.exclude(attribute_id__in=wanted).delete()
        for entry in prepared_attributes:
            ProductAttributeUsage.objects.get_or_create(
                company=product.company,
                product=product,
                attribute=entry["attribute"],
            )

    def _effective_attributes(self, product):
        return [
            {"attribute": usage.attribute, "values": list(usage.attribute.values.filter(is_active=True))}
            for usage in product.attribute_usages.select_related("attribute").all()
        ]

    def _generate_sku(self, settings_obj, company, reserved):
        number = max(1, int(settings_obj.sku_next_number or 1))
        while True:
            sku = product_domain.format_sku(settings_obj.sku_prefix, number)
            if sku in reserved:
                number += 1
                continue
            if not ProductVariant.objects.filter(company=company, sku=sku).exists():
                break
            number += 1
        settings_obj.sku_next_number = number + 1
        settings_obj.save(update_fields=["sku_next_number", "updated_at"])
        reserved.add(sku)
        return sku

    def _assert_sku_available(self, company, sku, exclude_pk=None):
        qs = ProductVariant.objects.filter(company=company, sku=sku)
        if exclude_pk:
            qs = qs.exclude(pk=exclude_pk)
        if qs.exists():
            raise ValidationError({"sku": f"El SKU «{sku}» ya existe en la empresa."})

    def _assert_barcode_available(self, company, barcode, exclude_pk=None):
        if not barcode:
            return
        # La colación por defecto de MySQL es insensible a mayúsculas; la API usa
        # la misma semántica para que SQLite y MySQL acepten/rechacen lo mismo.
        qs = ProductVariant.objects.filter(company=company, barcode__iexact=barcode)
        if exclude_pk:
            qs = qs.exclude(pk=exclude_pk)
        if qs.exists():
            raise ValidationError({"barcode": f"El código de barras «{barcode}» ya existe en la empresa."})

    def _prepare_variant(self, *, company, product, entry, index, attributes, taxes, settings_obj,
                         existing, reserved, kept_combinations):
        variant = None
        if entry.get("id"):
            variant = existing.get(entry["id"])
            if variant is None:
                raise ValidationError({"variants": "Una de las variantes no pertenece a este producto."})
        previous = None
        if variant is not None:
            previous = {
                "cost": variant.cost,
                "base_price": variant.base_price,
                "final_price": variant.final_price,
                "tax_amount": variant.tax_amount,
                "price_mode": variant.price_mode,
                "price_includes_tax": variant.price_includes_tax,
            }

        values = list(entry.get("attribute_values") or [])
        declared = {item["attribute"].pk: {v.pk for v in item["values"]} for item in attributes}
        if product.product_type == Product.TYPE_SIMPLE:
            if declared:
                raise ValidationError(
                    {"attributes": "Un producto simple no puede declarar atributos de variante."}
                )
            if values:
                raise ValidationError(
                    {"variants": "Un producto simple no admite valores de atributo en su variante."}
                )
            combination_key = ""
        else:
            if not declared:
                raise ValidationError(
                    {"attributes": "Un producto con variantes debe declarar al menos un atributo."}
                )
            by_attribute = {}
            for value in values:
                self._assert_company(
                    company, value.attribute, "variants", "El atributo del valor pertenece a otra empresa."
                )
                by_attribute.setdefault(value.attribute_id, []).append(value)
            if set(by_attribute) != set(declared):
                raise ValidationError(
                    {"variants": "Cada variante debe tener exactamente un valor por cada atributo declarado."}
                )
            for attribute_id, attribute_values in by_attribute.items():
                if len(attribute_values) != 1:
                    raise ValidationError(
                        {"variants": "Cada variante debe tener un único valor por atributo."}
                    )
                if attribute_values[0].pk not in declared[attribute_id]:
                    raise ValidationError(
                        {"variants": "Un valor de la variante no pertenece a los valores declarados del atributo."}
                    )
            combination_key = product_domain.build_combination_key([v.pk for v in values])
            if combination_key in kept_combinations:
                raise ValidationError(
                    {"variants": "Hay dos variantes con la misma combinación de atributos."}
                )
            kept_combinations.add(combination_key)
            duplicate_qs = ProductVariant.objects.filter(
                product=product, combination_key=combination_key
            )
            if variant is not None:
                duplicate_qs = duplicate_qs.exclude(pk=variant.pk)
            if duplicate_qs.exists():
                raise ValidationError(
                    {"variants": "Ya existe una variante con esa combinación de atributos."}
                )

        raw_sku = product_domain.normalize_sku(entry.get("sku"))
        if not raw_sku and variant is not None:
            raw_sku = variant.sku
        if raw_sku:
            if not product_domain.is_valid_sku(raw_sku):
                raise ValidationError(
                    {"sku": "El SKU debe empezar por letra o número y solo admite A-Z, 0-9, punto, guion y guion bajo (máximo 60)."}
                )
            self._assert_sku_available(company, raw_sku, exclude_pk=variant.pk if variant else None)
        elif settings_obj.auto_generate_sku:
            raw_sku = self._generate_sku(settings_obj, company, reserved)
        else:
            raise ValidationError(
                {"sku": "El SKU es obligatorio porque la generación automática está desactivada."}
            )

        barcode = product_domain.normalize_barcode(
            entry.get("barcode", variant.barcode if variant else "")
        )
        if barcode and not product_domain.is_valid_barcode(barcode):
            raise ValidationError(
                {"barcode": "El código de barras debe tener entre 4 y 64 caracteres A-Z, a-z, 0-9, punto, guion o guion bajo."}
            )
        self._assert_barcode_available(company, barcode, exclude_pk=variant.pk if variant else None)

        cost = Decimal(entry.get("cost") or 0)
        price_mode = entry.get("price_mode") or ProductVariant.MODE_DIRECT
        price_value = Decimal(entry.get("price_value") or 0)
        price_includes_tax = bool(entry.get("price_includes_tax", False))
        prices = product_domain.compute_variant_prices(
            cost=cost,
            price_mode=price_mode,
            price_value=price_value,
            price_includes_tax=price_includes_tax,
            taxes=taxes,
        )
        return {
            "variant": variant,
            "previous": previous,
            "sku": raw_sku,
            "barcode": barcode,
            "combination_key": combination_key,
            "is_default": product.product_type == Product.TYPE_SIMPLE,
            "is_active": bool(entry.get("is_active", True)),
            "position": index,
            "price_mode": price_mode,
            "price_includes_tax": price_includes_tax,
            "attribute_values": values,
            **prices,
        }

    def _sync_variant_attribute_values(self, variant, values):
        variant.attribute_values.all().delete()
        for value in values:
            ProductVariantAttributeValue.objects.create(
                company=variant.company,
                variant=variant,
                attribute=value.attribute,
                value=value,
            )

    def _record_history(self, variant, *, actor, reason, taxes):
        ProductPriceHistory.objects.create(
            company=variant.company,
            product=variant.product,
            variant=variant,
            cost=variant.cost,
            base_price=variant.base_price,
            final_price=variant.final_price,
            tax_amount=variant.tax_amount,
            margin_percent=variant.margin_percent,
            markup_percent=variant.markup_percent,
            price_mode=variant.price_mode,
            taxes_snapshot=product_domain.taxes_snapshot(taxes),
            reason=reason,
            changed_by=actor,
        )

    def _persist_variants(self, *, product, prepared_variants, taxes, actor, created):
        saved = []
        for prepared in prepared_variants:
            variant = prepared["variant"] or ProductVariant(
                company=product.company, product=product, created_by=actor
            )
            for field in (
                "sku", "barcode", "combination_key", "is_default", "is_active", "position",
                "cost", "base_price", "final_price", "tax_amount", "price_mode",
                "markup_percent", "margin_percent", "price_includes_tax",
            ):
                setattr(variant, field, prepared[field])
            variant.save()
            self._sync_variant_attribute_values(variant, prepared["attribute_values"])
            changed = created or prepared["previous"] is None
            if not changed and prepared["previous"] is not None:
                previous = prepared["previous"]
                changed = any(
                    previous[field] != getattr(variant, field)
                    for field in (
                        "cost", "base_price", "final_price", "tax_amount",
                        "price_mode", "price_includes_tax",
                    )
                )
            if changed:
                self._record_history(variant, actor=actor, reason=REASON_CREATED if created else REASON_UPDATED, taxes=taxes)
            saved.append(variant)
        return saved

    def _validate_existing_variants(self, product, attributes):
        declared = {item["attribute"].pk: {v.pk for v in item["values"]} for item in attributes}
        for variant in product.variants.all():
            rows = list(variant.attribute_values.all())
            by_attribute = {}
            for row in rows:
                by_attribute.setdefault(row.attribute_id, []).append(row.value_id)
            if product.product_type == Product.TYPE_SIMPLE:
                if rows:
                    raise ValidationError(
                        {"variants": "Un producto simple no puede tener valores de atributo."}
                    )
                continue
            if set(by_attribute) != set(declared):
                raise ValidationError(
                    {"variants": "Las variantes existentes no coinciden con los atributos enviados; envía también las variantes."}
                )
            for attribute_id, value_ids in by_attribute.items():
                if len(value_ids) != 1 or value_ids[0] not in declared[attribute_id]:
                    raise ValidationError(
                        {"variants": "Las variantes existentes no coinciden con los valores de atributo declarados."}
                    )

    def _sync_stock_policy(self, product, stock_policy):
        if stock_policy is None:
            ProductStockPolicy.objects.filter(product=product).delete()
            return None
        policy, _ = ProductStockPolicy.objects.get_or_create(
            company=product.company, product=product
        )
        policy.min_stock = stock_policy.get("min_stock", Decimal("0"))
        policy.max_stock = stock_policy.get("max_stock")
        policy.reorder_point = stock_policy.get("reorder_point")
        policy.preferred_warehouse = stock_policy.get("preferred_warehouse")
        policy.preferred_location = stock_policy.get("preferred_location")
        policy.control_lots = False
        policy.control_serial_numbers = False
        policy.control_expiry = False
        policy.save()
        return policy

    # ------------------------------------------------------------------ create
    def create_product(self, *, company, actor, data, tenant=None, audit_movement=None):
        settings_obj = self._lock_settings(company)
        data = dict(data)
        products_type = data.get("product_type") or Product.TYPE_SIMPLE
        tax_behavior = data.get("tax_behavior") or Product.TAX_TAXED
        attributes = self._prepare_attributes(company, data.get("attributes") or [])
        if products_type == Product.TYPE_SIMPLE and attributes:
            raise ValidationError(
                {"attributes": "Un producto simple no puede declarar atributos de variante."}
            )
        taxes = self._prepare_taxes(company, data.get("taxes") or [], tax_behavior)
        variants_input = list(data.get("variants") or [])
        if products_type == Product.TYPE_SIMPLE:
            if len(variants_input) > 1:
                raise ValidationError({"variants": "Un producto simple admite una sola variante."})
            if not variants_input:
                variants_input = [{}]
        elif not variants_input:
            raise ValidationError({"variants": "Un producto con variantes requiere al menos una variante."})

        product = Product(
            company=company,
            created_by=actor,
            name=data["name"],
            description=data.get("description") or "",
            commercial_reference=data.get("commercial_reference") or "",
            model_name=data.get("model_name") or "",
            category=data.get("category"),
            brand=data.get("brand"),
            unit=data.get("unit"),
            identification_standard_id=str(data.get("identification_standard_id") or "").strip(),
            identification_standard_name=self._resolve_identification_name(
                company, data.get("identification_standard_id")
            ),
            product_type=products_type,
            tax_behavior=tax_behavior,
        )
        product.save()
        self._sync_attribute_usages(product, attributes)
        self._sync_taxes(product, taxes)

        reserved = set()
        kept_combinations = set()
        prepared_variants = [
            self._prepare_variant(
                company=company,
                product=product,
                entry=entry,
                index=index,
                attributes=attributes,
                taxes=taxes,
                settings_obj=settings_obj,
                existing={},
                reserved=reserved,
                kept_combinations=kept_combinations,
            )
            for index, entry in enumerate(variants_input)
        ]
        self._persist_variants(
            product=product, prepared_variants=prepared_variants, taxes=taxes, actor=actor, created=True
        )
        if "stock_policy" in data:
            self._sync_stock_policy(product, data.get("stock_policy"))
        initial_stock = data.get("initial_stock")
        if initial_stock is not None and int(initial_stock) > 0:
            self._register_initial_stock(
                company=company,
                tenant=tenant or company.tenant,
                actor=actor,
                product=product,
                stock_policy=data.get("stock_policy"),
                quantity=int(initial_stock),
                audit_movement=audit_movement,
            )
        return product

    def _register_initial_stock(
        self, *, company, tenant, actor, product, stock_policy, quantity, audit_movement=None
    ):
        location = (stock_policy or {}).get("preferred_location")
        if location is None:
            raise ValidationError(
                {
                    "preferred_location": (
                        "Selecciona un almacén y una ubicación preferida para registrar el stock inicial."
                    )
                }
            )
        active_variants = [v for v in product.variants.all() if v.is_active]
        if not active_variants:
            raise ValidationError(
                {"variants": "Se requiere al menos una variante activa para registrar el stock inicial."}
            )
        first_sku = active_variants[0].sku or ""
        movement = stock_services.create_draft(
            company=company,
            actor=actor,
            data={
                "movement_type": StockMovement.IN,
                "reason": "Entrada inicial al crear producto",
                "reference": first_sku[:120],
                "observations": f"Stock inicial registrado al crear {product.name}.",
                "idempotency_key": uuid.uuid4(),
                "lines": [
                    {
                        "variant": variant.pk,
                        "location": location.pk,
                        "quantity": Decimal(quantity),
                    }
                    for variant in active_variants
                ],
            },
        )
        stock_services.confirm(
            company=company,
            tenant=tenant,
            movement_id=movement.pk,
            actor=actor,
            audit=audit_movement or (lambda _obj: None),
        )

    # ------------------------------------------------------------------ update
    def update_product(self, *, product, actor, data):
        company = product.company
        settings_obj = self._lock_settings(company)
        data = dict(data)

        if data.get("product_type") and data["product_type"] != product.product_type:
            raise ValidationError(
                {"product_type": "No puedes cambiar el tipo de un producto existente; crea uno nuevo."}
            )
        tax_behavior = data.get("tax_behavior") or product.tax_behavior
        attributes = None
        if "attributes" in data:
            attributes = self._prepare_attributes(company, data.get("attributes") or [])
        effective_attributes = attributes if attributes is not None else self._effective_attributes(product)
        if product.product_type == Product.TYPE_SIMPLE and effective_attributes:
            raise ValidationError(
                {"attributes": "Un producto simple no puede declarar atributos de variante."}
            )

        previous_taxes = self._existing_taxes(product)
        taxes = None
        taxes_changed = False
        if "taxes" in data:
            taxes = self._prepare_taxes(company, data.get("taxes") or [], tax_behavior)
            taxes_changed = [
                {k: str(v) for k, v in row.items()} for row in taxes
            ] != [{k: str(v) for k, v in row.items()} for row in previous_taxes]
        elif tax_behavior != Product.TAX_TAXED and previous_taxes:
            taxes = self._prepare_taxes(company, [], tax_behavior)
            taxes_changed = True
        effective_taxes = taxes if taxes_changed else previous_taxes

        if attributes is not None:
            self._sync_attribute_usages(product, attributes)
            if "variants" not in data:
                self._validate_existing_variants(product, effective_attributes)

        scalar_fields = (
            "name", "description", "commercial_reference", "model_name",
            "category", "brand", "unit", "tax_behavior",
        )
        for field in scalar_fields:
            if field in data:
                setattr(product, field, data[field])
        if "identification_standard_id" in data:
            product.identification_standard_id = str(data["identification_standard_id"] or "").strip()
            product.identification_standard_name = self._resolve_identification_name(
                company, data["identification_standard_id"]
            )
        product.tax_behavior = tax_behavior
        # Se eliminan los impuestos antes de guardar para que ``Product.clean`` no
        # rechace el cambio a exento/excluido con impuestos previos.
        if taxes_changed:
            product.taxes.all().delete()
        product.save()
        if taxes_changed:
            self._sync_taxes(product, effective_taxes)

        if "variants" in data:
            variants_input = list(data.get("variants") or [])
            if not variants_input:
                raise ValidationError({"variants": "El producto debe conservar al menos una variante."})
            if product.product_type == Product.TYPE_SIMPLE and len(variants_input) > 1:
                raise ValidationError({"variants": "Un producto simple admite una sola variante."})
            # Se eliminan primero las variantes que ya no vienen en el payload: si
            # se creara la nueva variante predeterminada antes, chocaría con la
            # restricción de variante predeterminada única del producto simple.
            provided_ids = {entry["id"] for entry in variants_input if entry.get("id")}
            removed = product.variants.exclude(pk__in=provided_ids) if provided_ids else product.variants.all()
            if removed.filter(stock_movement_lines__isnull=False).exists() or removed.filter(stock_balances__isnull=False).exists():
                raise ValidationError({"variants": "No puedes eliminar variantes con movimientos o saldos de inventario."})
            removed.delete()
            existing = {variant.pk: variant for variant in product.variants.all()}
            reserved = set()
            kept_combinations = set()
            prepared_variants = [
                self._prepare_variant(
                    company=company,
                    product=product,
                    entry=entry,
                    index=index,
                    attributes=effective_attributes,
                    taxes=effective_taxes,
                    settings_obj=settings_obj,
                    existing=existing,
                    reserved=reserved,
                    kept_combinations=kept_combinations,
                )
                for index, entry in enumerate(variants_input)
            ]
            self._persist_variants(
                product=product,
                prepared_variants=prepared_variants,
                taxes=effective_taxes,
                actor=actor,
                created=False,
            )
        elif taxes_changed:
            for variant in product.variants.all():
                previous = {
                    "cost": variant.cost,
                    "base_price": variant.base_price,
                    "final_price": variant.final_price,
                    "tax_amount": variant.tax_amount,
                    "price_mode": variant.price_mode,
                    "price_includes_tax": variant.price_includes_tax,
                }
                prices = product_domain.reprice_existing_variant(variant, effective_taxes)
                for field, value in prices.items():
                    setattr(variant, field, value)
                variant.save()
                if any(previous[field] != getattr(variant, field) for field in previous):
                    self._record_history(
                        variant, actor=actor, reason=REASON_TAXES, taxes=effective_taxes
                    )

        if "stock_policy" in data:
            self._sync_stock_policy(product, data.get("stock_policy"))
        initial_stock = data.get("initial_stock")
        if initial_stock is not None and int(initial_stock) > 0:
            self._register_initial_stock(
                company=company,
                tenant=tenant or company.tenant,
                actor=actor,
                product=product,
                stock_policy=data.get("stock_policy"),
                quantity=int(initial_stock),
                audit_movement=audit_movement,
            )
        return product

    def _register_initial_stock(
        self, *, company, tenant, actor, product, stock_policy, quantity, audit_movement=None
    ):
        location = (stock_policy or {}).get("preferred_location")
        if location is None:
            raise ValidationError(
                {
                    "preferred_location": (
                        "Selecciona un almacén y una ubicación preferida para registrar el stock inicial."
                    )
                }
            )
        active_variants = [v for v in product.variants.all() if v.is_active]
        if not active_variants:
            raise ValidationError(
                {"variants": "Se requiere al menos una variante activa para registrar el stock inicial."}
            )
        first_sku = active_variants[0].sku or ""
        movement = stock_services.create_draft(
            company=company,
            actor=actor,
            data={
                "movement_type": StockMovement.IN,
                "reason": "Entrada inicial al crear producto",
                "reference": first_sku[:120],
                "observations": f"Stock inicial registrado al crear {product.name}.",
                "idempotency_key": uuid.uuid4(),
                "lines": [
                    {
                        "variant": variant.pk,
                        "location": location.pk,
                        "quantity": Decimal(quantity),
                    }
                    for variant in active_variants
                ],
            },
        )
        stock_services.confirm(
            company=company,
            tenant=tenant,
            movement_id=movement.pk,
            actor=actor,
            audit=audit_movement or (lambda _obj: None),
        )

    # ------------------------------------------------------------------ duplicate
    def duplicate_product(self, *, product, actor):
        company = product.company
        settings_obj = self._lock_settings(company)
        clone = Product(
            company=company,
            created_by=actor,
            name=f"{product.name} (copia)"[:200],
            description=product.description,
            commercial_reference=product.commercial_reference,
            model_name=product.model_name,
            category=product.category,
            brand=product.brand,
            unit=product.unit,
            identification_standard_id=product.identification_standard_id,
            identification_standard_name=product.identification_standard_name,
            product_type=product.product_type,
            tax_behavior=product.tax_behavior,
            is_active=False,
        )
        clone.save()
        attributes = [
            {
                "attribute": usage.attribute,
                "values": list(usage.attribute.values.filter(is_active=True)),
            }
            for usage in product.attribute_usages.select_related("attribute").all()
        ]
        self._sync_attribute_usages(clone, attributes)
        taxes = [
            {
                "tax_id": tax.tax_id,
                "code": tax.code,
                "name": tax.name,
                "rate": tax.rate,
                "fixed_amount": tax.fixed_amount,
            }
            for tax in product.taxes.all()
        ]
        self._sync_taxes(clone, taxes)

        reserved = set()
        prepared_variants = []
        for index, variant in enumerate(
            product.variants.prefetch_related("attribute_values").order_by("position", "id")
        ):
            if variant.price_mode == ProductVariant.MODE_MARKUP:
                price_value = variant.markup_percent or 0
            elif variant.price_mode == ProductVariant.MODE_MARGIN:
                price_value = variant.margin_percent or 0
            elif variant.price_includes_tax:
                price_value = variant.final_price
            else:
                price_value = variant.base_price
            prices = product_domain.compute_variant_prices(
                cost=variant.cost,
                price_mode=variant.price_mode,
                price_value=price_value,
                price_includes_tax=variant.price_includes_tax,
                taxes=taxes,
            )
            sku = self._generate_sku(settings_obj, company, reserved)
            prepared_variants.append(
                {
                    "variant": None,
                    "previous": None,
                    "sku": sku,
                    "barcode": "",
                    "combination_key": variant.combination_key,
                    "is_default": variant.is_default,
                    "is_active": variant.is_active,
                    "position": index,
                    "price_mode": variant.price_mode,
                    "price_includes_tax": variant.price_includes_tax,
                    "attribute_values": [row.value for row in variant.attribute_values.all()],
                    **prices,
                }
            )
        self._persist_variants(
            product=clone, prepared_variants=prepared_variants, taxes=taxes, actor=actor, created=True
        )
        if product.stock_policy:
            policy = product.stock_policy
            self._sync_stock_policy(
                clone,
                {
                    "min_stock": policy.min_stock,
                    "max_stock": policy.max_stock,
                    "reorder_point": policy.reorder_point,
                    "preferred_warehouse": policy.preferred_warehouse,
                    "preferred_location": policy.preferred_location,
                },
            )
        return clone


class ProductQ:
    """Consultas de solo lectura reutilizadas por la API."""

    @staticmethod
    def stats(company):
        products = Product.objects.filter(company=company)
        return {
            "active": products.filter(is_active=True).count(),
            "inactive": products.filter(is_active=False).count(),
            "variant_products": products.filter(product_type=Product.TYPE_VARIANT).count(),
            "sku_count": ProductVariant.objects.filter(company=company).count(),
        }

    @staticmethod
    def price_summary(product, variants=None):
        variants = list(variants if variants is not None else product.variants.all())
        if not variants:
            return {
                "variant_count": 0,
                "min_base_price": None,
                "max_base_price": None,
                "min_final_price": None,
                "max_final_price": None,
                "has_prices": False,
            }
        base_prices = [variant.base_price for variant in variants]
        final_prices = [variant.final_price for variant in variants]
        return {
            "variant_count": len(variants),
            "min_base_price": min(base_prices),
            "max_base_price": max(base_prices),
            "min_final_price": min(final_prices),
            "max_final_price": max(final_prices),
            "has_prices": any(price > 0 for price in final_prices),
        }


# ---------------------------------------------------------------------- availability
def check_field_availability(*, company, field, value, exclude_variant_id=None):
    """Disponibilidad de SKU/código de barras dentro de la empresa autorizada."""
    if field not in ("sku", "barcode"):
        raise ValidationError({"field": "Solo se puede validar el SKU o el código de barras."})
    exclude = None
    if exclude_variant_id is not None:
        exclude = ProductVariant.objects.filter(pk=exclude_variant_id, company=company).first()
        if exclude is None:
            raise ValidationError({"exclude": "La variante a excluir no pertenece a la empresa."})
    if field == "sku":
        normalized = product_domain.normalize_sku(value)
        if not normalized:
            raise ValidationError({"value": "El SKU a validar no puede estar vacío."})
        if not product_domain.is_valid_sku(normalized):
            return {
                "available": False,
                "normalized": normalized,
                "detail": "El SKU debe empezar por letra o número y solo admite A-Z, 0-9, punto, guion y guion bajo (máximo 60).",
            }
        qs = ProductVariant.objects.filter(company=company, sku=normalized)
        detail = "Ya existe una variante con este SKU en la empresa."
    else:
        normalized = product_domain.normalize_barcode(value)
        if not normalized:
            raise ValidationError({"value": "El código de barras a validar no puede estar vacío."})
        if not product_domain.is_valid_barcode(normalized):
            return {
                "available": False,
                "normalized": normalized,
                "detail": "El código de barras debe tener entre 4 y 64 caracteres A-Z, a-z, 0-9, punto, guion o guion bajo.",
            }
        qs = ProductVariant.objects.filter(company=company, barcode__iexact=normalized)
        detail = "Ya existe una variante con este código de barras en la empresa."
    if exclude is not None:
        qs = qs.exclude(pk=exclude.pk)
    taken = qs.exists()
    return {"available": not taken, "normalized": normalized, "detail": detail if taken else None}


# ---------------------------------------------------------------------- variants
def generate_variant_combinations(*, company, attributes):
    """Producto cartesiano de valores de atributo, con tope de 500 combinaciones."""
    if not attributes:
        raise ValidationError({"attributes": "Selecciona al menos un atributo con valores."})
    seen_attributes, prepared = set(), []
    for entry in attributes:
        attribute_id = entry.get("attribute")
        try:
            attribute_id = int(attribute_id)
        except (TypeError, ValueError):
            raise ValidationError({"attributes": "El atributo no es válido."})
        attribute = ProductAttribute.objects.filter(pk=attribute_id, company=company).first()
        if attribute is None:
            raise ValidationError({"attributes": "El atributo no existe en la empresa."})
        if not attribute.is_active:
            raise ValidationError({"attributes": f"El atributo «{attribute.name}» está inactivo."})
        if attribute.pk in seen_attributes:
            raise ValidationError({"attributes": f"El atributo «{attribute.name}» está repetido."})
        seen_attributes.add(attribute.pk)
        raw_values = entry.get("values") or []
        if not raw_values:
            raise ValidationError({"attributes": f"El atributo «{attribute.name}» requiere valores."})
        try:
            value_ids = [int(value_id) for value_id in raw_values]
        except (TypeError, ValueError):
            raise ValidationError({"attributes": "Alguno de los valores no es válido."})
        if len(value_ids) != len(set(value_ids)):
            raise ValidationError(
                {"attributes": f"El atributo «{attribute.name}» tiene valores repetidos."}
            )
        values = list(
            attribute.values.filter(pk__in=value_ids, is_active=True).order_by("sort_order", "id")
        )
        if len(values) != len(value_ids):
            raise ValidationError(
                {"attributes": f"Alguno de los valores no pertenece al atributo «{attribute.name}» o está inactivo."}
            )
        prepared.append({"attribute": attribute, "values": values})

    total = 1
    for entry in prepared:
        total *= len(entry["values"])
    if total > product_domain.MAX_VARIANTS:
        raise ValidationError(
            {"attributes": f"La combinación supera el máximo de {product_domain.MAX_VARIANTS} variantes."}
        )
    combinations = [([], [])]
    for entry in prepared:
        combinations = [
            (ids + [value.pk], labels + [value.value])
            for ids, labels in combinations
            for value in entry["values"]
        ]
    return {
        "combinations": [
            {"attribute_value_ids": ids, "labels": labels} for ids, labels in combinations
        ]
    }


# ---------------------------------------------------------------------- images
def _normalized_rgba_or_rgb(image):
    if image.mode in ("RGBA", "LA") or (image.mode == "P" and "transparency" in image.info):
        return image.convert("RGBA")
    return image.convert("RGB")


def _clean_image(image):
    """Copia sin metadatos (EXIF/ICC/texto) antes de re-codificar."""
    source = _normalized_rgba_or_rgb(image)
    clean = Image.new(source.mode, source.size)
    clean.putdata(list(source.getdata()))
    return clean


def _encode_webp(image, max_dimension):
    clean = _clean_image(image)
    clean.thumbnail((max_dimension, max_dimension), Image.LANCZOS)
    buffer = BytesIO()
    clean.save(buffer, format="WEBP", quality=82, method=6)
    return buffer.getvalue(), clean.width, clean.height


def add_product_image(*, product, upload, alt_text="", is_primary=False, actor=None):
    if product.images.count() >= MAX_IMAGES_PER_PRODUCT:
        raise ValidationError({"image": f"Cada producto admite como máximo {MAX_IMAGES_PER_PRODUCT} imágenes."})
    asset = media_services.upload_image(
        company=product.company,
        upload=upload,
        module=MediaAsset.Module.PRODUCTS,
        object_id=product.pk,
        created_by=actor,
        profile="product",
    )
    if is_primary or not product.images.filter(is_primary=True).exists():
        product.images.filter(is_primary=True).update(is_primary=False)
        is_primary = True
    max_position = product.images.order_by("-position").values_list("position", flat=True).first() or 0
    full = asset.variants.get("full") or {}
    instance = ProductImage(
        company=product.company,
        product=product,
        created_by=actor,
        alt_text=(alt_text or "").strip()[:160],
        position=max_position + 1,
        is_primary=is_primary,
        width=asset.width,
        height=asset.height,
        size=full.get("size") or asset.optimized_size,
        checksum=asset.checksum,
        asset=asset,
    )
    try:
        instance.save()
    except Exception:
        media_services.delete_asset(asset)
        raise
    return instance


def replace_product_image(*, image, upload, alt_text=None, actor=None):
    """Sustituye el contenido conservando la fila (id, posición y principal).

    La imagen anterior solo se elimina cuando la transacción confirma; si la
    carga o el guardado fallan, se compensa el activo nuevo y se conserva el viejo.
    """
    product = image.product
    new_asset = media_services.upload_image(
        company=product.company,
        upload=upload,
        module=MediaAsset.Module.PRODUCTS,
        object_id=product.pk,
        created_by=actor,
        profile="product",
    )
    old_asset = image.asset
    old_image = image.image
    old_thumbnail = image.thumbnail
    full = new_asset.variants.get("full") or {}
    image.asset = new_asset
    image.image = ""
    image.thumbnail = ""
    image.width = new_asset.width
    image.height = new_asset.height
    image.size = full.get("size") or new_asset.optimized_size
    image.checksum = new_asset.checksum
    if alt_text is not None:
        image.alt_text = (alt_text or "").strip()[:160]
    try:
        image.save()
    except Exception:
        media_services.delete_asset(new_asset)
        raise
    if old_asset is not None:
        media_services.delete_asset_on_commit(old_asset)
    elif old_image and old_image.name:
        names = [old_image.name] + (
            [old_thumbnail.name] if old_thumbnail and old_thumbnail.name else []
        )
        storage = old_image.storage
        transaction.on_commit(lambda: [storage.delete(name) for name in names])
    return image


def delete_product_image(image):
    product = image.product
    was_primary = image.is_primary
    # Primero se elimina la fila: la restricción de imagen principal única se
    # evaluaría al promover el reemplazo mientras la imagen anterior sigue viva.
    image.delete()
    if was_primary:
        replacement = product.images.order_by("position", "id").first()
        if replacement is not None:
            product.images.filter(pk=replacement.pk).update(is_primary=True)


def image_file_response(image, *, thumb=False, variant=None):
    if image.asset_id:
        allowed = {"thumbnail", "medium", "full"}
        chosen = variant if variant in allowed else ("thumbnail" if thumb else "full")
        signed = media_services.signed_url(image.asset, chosen)
        if signed:
            # Con CDN configurado Django solo autoriza; el navegador descarga de Cloudflare.
            response = HttpResponseRedirect(signed["url"])
            response["Cache-Control"] = "private, no-store"
            return response
        data, content_type = media_services.open_variant(
            image.asset, chosen
        )
        response = HttpResponse(data, content_type=content_type)
        response["Cache-Control"] = "private, no-store"
        response["X-Content-Type-Options"] = "nosniff"
        response["Content-Disposition"] = "inline"
        return response
    field = image.thumbnail if thumb and image.thumbnail else image.image
    if not field or not field.name:
        raise Http404("La imagen no tiene archivo.")
    try:
        handle = field.storage.open(field.name, "rb")
    except (FileNotFoundError, OSError):
        raise Http404("El archivo de la imagen no está disponible.")
    response = FileResponse(
        handle,
        content_type="image/webp",
        as_attachment=False,
        filename=Path(field.name).name,
    )
    response["Cache-Control"] = "private, no-store"
    response["X-Content-Type-Options"] = "nosniff"
    return response


# ---------------------------------------------------------------------- MATIAS adapter
def _matias_money(value):
    return str(Decimal(value).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _quantity_string(value):
    normalized = Decimal(value).normalize()
    text = format(normalized, "f")
    return text


def _unit_for_line(product, settings_obj):
    unit = product.unit or (settings_obj.default_unit if settings_obj else None)
    if unit is None or not unit.matias_unit_id:
        raise ValidationError(
            {"unit": "El producto no tiene unidad de medida MATIAS; configúrala antes de facturar."}
        )
    return unit


def _identification_for_line(product, settings_obj):
    identification_id = product.identification_standard_id or (
        settings_obj.default_identification_standard_id if settings_obj else ""
    )
    if not identification_id:
        raise ValidationError(
            {"identification_standard_id": "Configura el estándar de identificación del producto o de la empresa."}
        )
    return str(identification_id)


def _variant_labels(variant):
    return [
        row.value.value
        for row in variant.attribute_values.select_related("value").order_by("attribute_id", "id")
    ]


def build_matias_line_payload(variant, quantity=1):
    """Construye la línea de factura MATIAS para una variante, sin emitir ni consumir.

    No realiza llamadas HTTP ni operaciones fiscales: solo traduce datos locales al
    esquema de línea documentado por MATIAS (`code`, `description`,
    `quantity_units_id`, `type_item_identifications_id`, `price_amount`,
    `line_extension_amount`, `invoiced_quantity`, `base_quantity`, `brand_name`,
    `model_name`, `tax_totals`).
    """
    try:
        amount = Decimal(str(quantity))
    except Exception:
        raise ValidationError({"quantity": "La cantidad no es válida."})
    if amount <= 0:
        raise ValidationError({"quantity": "La cantidad debe ser mayor que cero."})

    product = variant.product
    settings_obj = (
        InventorySettings.objects.filter(company=variant.company).first()
        if variant.company_id
        else None
    )
    unit = _unit_for_line(product, settings_obj)
    identification_id = _identification_for_line(product, settings_obj)

    base_price = Decimal(variant.base_price)
    line_extension = base_price * amount
    labels = _variant_labels(variant)
    description = product.name if not labels else f"{product.name} · {' / '.join(labels)}"

    tax_totals = []
    for tax in product.taxes.all().order_by("id"):
        rate = Decimal(tax.rate)
        fixed = Decimal(tax.fixed_amount)
        if rate > 0:
            taxable_amount = line_extension
            tax_amount = (line_extension * rate / Decimal("100")) + (fixed * amount)
            percent = rate
        else:
            taxable_amount = Decimal("0")
            tax_amount = fixed * amount
            percent = Decimal("0")
        tax_totals.append(
            {
                "tax_id": str(tax.tax_id),
                "code": tax.code,
                "percent": _matias_money(percent),
                "taxable_amount": _matias_money(taxable_amount),
                "tax_amount": _matias_money(tax_amount),
            }
        )

    payload = {
        "code": variant.sku,
        "description": description,
        "quantity_units_id": str(unit.matias_unit_id),
        "type_item_identifications_id": identification_id,
        "price_amount": _matias_money(base_price),
        "line_extension_amount": _matias_money(line_extension),
        "invoiced_quantity": _quantity_string(amount),
        "base_quantity": _quantity_string(amount),
        "brand_name": product.brand.name if product.brand_id else "",
        "model_name": product.model_name or "",
        "tax_totals": tax_totals,
    }
    return payload
