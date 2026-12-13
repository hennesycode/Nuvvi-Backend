from pathlib import Path
import tempfile

from django.conf import settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings

from apps.accounts.models import User
from apps.inventory import product_services
from apps.inventory.models import InventoryUnit, Product, ProductImage
from apps.inventory.product_serializers import ProductImageSerializer
from apps.media.models import MediaAsset
from apps.media.storage import MemoryStorage, get_storage, reset_storage_cache
from apps.media.tests.test_processors import png_bytes
from apps.media.tests.test_services import create_company


@override_settings(MEDIA_STORAGE_BACKEND="memory", MEDIA_STORAGE_REQUIRED=False)
class ProductImageIntegrationTests(TestCase):
    def setUp(self):
        MemoryStorage.clear()
        reset_storage_cache()
        self.user = User.objects.create_user(email="prod@media.test", password="secret", full_name="Owner")
        self.company = create_company(user=self.user, name="Product Media", nit="900400400")
        self.unit = InventoryUnit.objects.create(
            company=self.company, matias_unit_id="94", code="94", name="Unidad"
        )
        self.product = Product.objects.create(
            company=self.company,
            name="Aceite E2E",
            unit=self.unit,
            product_type=Product.TYPE_SIMPLE,
            tax_behavior=Product.TAX_TAXED,
        )

    def _add(self, *, primary=True):
        return product_services.add_product_image(
            product=self.product,
            upload=SimpleUploadedFile("aceite.png", png_bytes(800, 600), content_type="image/png"),
            alt_text="Aceite E2E",
            is_primary=primary,
            actor=self.user,
        )

    def test_product_image_uses_central_media_asset(self):
        image = self._add()
        self.assertIsNotNone(image.asset_id)
        asset = image.asset
        self.assertEqual(asset.company_id, self.company.pk)
        self.assertEqual(asset.module, MediaAsset.Module.PRODUCTS)
        self.assertIn(f"/inventory/products/{self.product.pk}/", asset.object_key)
        self.assertEqual((image.width, image.height), (800, 600))
        self.assertEqual(image.size, asset.variants["full"]["size"])
        self.assertEqual(image.checksum, asset.checksum)
        self.assertEqual(image.image.name, "")
        self.assertTrue(image.is_primary)

        data = ProductImageSerializer(image).data
        self.assertIn("variants", data)
        self.assertEqual(set(data["variants"]), {"thumbnail", "medium", "full"})

        full = product_services.image_file_response(image, thumb=False)
        thumb = product_services.image_file_response(image, thumb=True)
        self.assertEqual(full.status_code, 200)
        self.assertEqual(full["Content-Type"], "image/webp")
        self.assertEqual(full["Cache-Control"], "private, no-store")
        self.assertNotEqual(full.content, thumb.content)
        self.assertLess(len(thumb.content), len(full.content))

    def test_delete_image_removes_media_asset_after_commit(self):
        image = self._add()
        asset_id = image.asset_id
        keys = [variant["key"] for variant in image.asset.variants.values()]
        with self.captureOnCommitCallbacks(execute=True):
            product_services.delete_product_image(image)
        self.assertFalse(ProductImage.objects.filter(pk=image.pk).exists())
        self.assertFalse(MediaAsset.objects.filter(pk=asset_id).exists())
        for key in keys:
            self.assertFalse(get_storage().exists(key))

    def test_media_asset_is_protected_while_image_exists(self):
        image = self._add()
        with self.assertRaises(Exception):
            image.asset.delete()
        self.assertTrue(MediaAsset.objects.filter(pk=image.asset_id).exists())

    def test_upload_does_not_write_images_to_server_disk(self):
        with tempfile.TemporaryDirectory() as folder, override_settings(MEDIA_ROOT=folder):
            self._add()
            self.assertEqual(list(Path(folder).rglob("*")), [])
