"""Migra las imágenes locales heredadas de productos al almacenamiento central.

Uso:
    python manage.py migrate_legacy_media --dry-run
    python manage.py migrate_legacy_media
    python manage.py migrate_legacy_media --delete-local   # solo tras migrar y verificar

Los originales locales no se borran hasta confirmar que la variante "full" existe
en el almacenamiento. Es idempotente: omite ProductImage que ya tienen asset.
"""
from django.core.management.base import BaseCommand

from apps.inventory.models import ProductImage
from apps.media.models import MediaAsset
from apps.media.services import store_image_payload
from apps.media.storage import get_storage


class Command(BaseCommand):
    help = "Migra imágenes locales de productos a Cloudflare R2 (o al backend configurado)."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="Solo informa lo que migraría.")
        parser.add_argument(
            "--delete-local",
            action="store_true",
            help="Borra el archivo local únicamente después de verificar la copia remota.",
        )
        parser.add_argument("--limit", type=int, default=0, help="Máximo de imágenes a procesar.")

    def handle(self, *args, **options):
        queryset = (
            ProductImage.objects.filter(asset__isnull=True)
            .exclude(image="")
            .select_related("company", "product")
            .order_by("pk")
        )
        if options["limit"]:
            queryset = queryset[: options["limit"]]
        migrated = skipped = failed = deleted = 0
        for image in queryset.iterator():
            try:
                with image.image.storage.open(image.image.name, "rb") as handle:
                    payload = handle.read()
                if options["dry_run"]:
                    self.stdout.write(f"[dry-run] producto={image.product_id} archivo={image.image.name}")
                    skipped += 1
                    continue
                asset = store_image_payload(
                    company=image.company,
                    payload=payload,
                    filename=image.image.name,
                    module=MediaAsset.Module.PRODUCTS,
                    object_id=image.product_id,
                    created_by=image.created_by,
                    visibility=MediaAsset.Visibility.PRIVATE,
                    profile="product",
                )
                if not asset.variants.get("full"):
                    raise RuntimeError("La variante full no se almacenó; se conserva el original.")
                image.asset = asset
                image.width = asset.width
                image.height = asset.height
                image.size = asset.variants["full"]["size"]
                image.checksum = asset.checksum
                image.save(update_fields=["asset", "width", "height", "size", "checksum"])
                if options["delete_local"] and get_storage(asset.visibility).exists(asset.object_key):
                    for field in (image.image, image.thumbnail):
                        if field and field.name:
                            field.storage.delete(field.name)
                    deleted += 1
                migrated += 1
            except Exception as exc:  # continuar con el resto y reportar
                failed += 1
                self.stderr.write(f"ERROR producto={image.product_id} imagen={image.pk}: {exc}")
        self.stdout.write(
            f"migradas={migrated} omitidas={skipped} fallidas={failed} locales_borrados={deleted}"
        )
