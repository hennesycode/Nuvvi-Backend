"""Invariantes de dominio del inventario.

Estas reglas no dependen de la API ni del serializador: las aplican los modelos en
``clean()`` (y por tanto cualquier escritura con ``save()``), y los serializadores
las reutilizan para devolver errores por campo. Tampoco dependen del motor de base
de datos, por lo que siguen vigentes en SQLite y MySQL.
"""
from django.core.exceptions import ValidationError


def ancestors_of(node, parent_attr="parent"):
    """Recorre los ancestros de un nodo (más cercano primero) protegiéndose de ciclos previos."""
    seen = set()
    current = getattr(node, parent_attr)
    while current is not None and current.pk not in seen:
        seen.add(current.pk)
        yield current
        current = getattr(current, parent_attr)


def depth_of(node):
    return 1 + sum(1 for _ in ancestors_of(node))


def validate_hierarchy(instance, new_parent, *, max_depth, label):
    """Evita ciclos y profundidad excesiva al asignar ``new_parent`` a ``instance``."""
    if new_parent is not None and instance is not None and instance.pk:
        if new_parent.pk == instance.pk or any(a.pk == instance.pk for a in ancestors_of(new_parent)):
            raise ValidationError(
                {"parent": f"La {label} padre no puede ser la misma ni una de sus descendientes (ciclo)."}
            )
    subtree_depth = 1
    if instance is not None and instance.pk:
        frontier = [instance.pk]
        seen = set(frontier)
        level = 1
        while frontier:
            children = list(type(instance).objects.filter(parent_id__in=frontier).values_list("pk", flat=True))
            if any(child in seen for child in children):
                raise ValidationError({"parent": "La jerarquía contiene un ciclo."})
            if children:
                level += 1
                subtree_depth = level
            seen.update(children)
            frontier = children
    if (depth_of(new_parent) if new_parent else 0) + subtree_depth > max_depth:
        raise ValidationError({"parent": f"Se alcanzó la profundidad máxima permitida ({max_depth} niveles)."})


def ensure_same_company(company_id, reference, *, field, message):
    """Impide relacionar un registro con otro de una empresa distinta (incluido el mismo tenant)."""
    if reference is not None and company_id is not None and getattr(reference, "company_id", None) != company_id:
        raise ValidationError({field: message})
    return reference


def validate_category(instance, parent):
    """Categoría: padre de la misma empresa, activo y sin ciclos ni exceso de profundidad."""
    if parent is None:
        return
    ensure_same_company(
        instance.company_id, parent, field="parent", message="La categoría padre pertenece a otra empresa."
    )
    if instance.is_active and not parent.is_active:
        raise ValidationError({"parent": "La categoría padre debe estar activa."})
    validate_hierarchy(instance, parent, max_depth=instance.MAX_DEPTH, label="categoría")


def validate_location(instance, *, warehouse, parent):
    """Ubicación: almacén y padre de la misma empresa; padre del mismo almacén; sin ciclos."""
    if warehouse is None:
        raise ValidationError({"warehouse": "Selecciona un almacén."})
    ensure_same_company(
        instance.company_id, warehouse, field="warehouse", message="El almacén pertenece a otra empresa."
    )
    if instance.is_active and not warehouse.is_active:
        raise ValidationError({"warehouse": "El almacén debe estar activo."})
    if instance.pk:
        previous_warehouse_id = (
            type(instance).objects.filter(pk=instance.pk).values_list("warehouse_id", flat=True).first()
        )
        if previous_warehouse_id is not None and previous_warehouse_id != warehouse.pk:
            raise ValidationError({"warehouse": "No puedes mover una ubicación a otro almacén."})
    if parent is not None:
        ensure_same_company(
            instance.company_id, parent, field="parent", message="La ubicación padre pertenece a otra empresa."
        )
        if parent.warehouse_id != warehouse.pk:
            raise ValidationError({"parent": "La ubicación padre debe pertenecer al mismo almacén."})
        if instance.is_active and not parent.is_active:
            raise ValidationError({"parent": "La ubicación padre debe estar activa."})
        validate_hierarchy(instance, parent, max_depth=instance.MAX_DEPTH, label="ubicación")
    if instance.is_default and not instance.is_active:
        raise ValidationError({"is_default": "La ubicación predeterminada debe estar activa."})


def validate_warehouse(instance):
    if instance.is_default and not instance.is_active:
        raise ValidationError({"is_default": "El almacén predeterminado debe estar activo."})


def validate_unit(instance):
    if instance.is_default and not instance.is_active:
        raise ValidationError({"is_default": "La unidad de medida predeterminada debe estar activa."})


def validate_settings_defaults(instance):
    """Los predeterminados de las preferencias deben pertenecer a la empresa y estar activos."""
    for field, model_label, inactive_message in (
        ("default_warehouse", "El almacén predeterminado", "El almacén predeterminado debe estar activo."),
        (
            "default_unit",
            "La unidad de medida predeterminada",
            "La unidad de medida predeterminada debe estar activa.",
        ),
    ):
        reference = getattr(instance, field)
        if reference is None:
            continue
        ensure_same_company(
            instance.company_id,
            reference,
            field=field,
            message=f"{model_label} pertenece a otra empresa.",
        )
        if not reference.is_active:
            raise ValidationError({field: inactive_message})
