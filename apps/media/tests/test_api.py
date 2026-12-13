from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.media.models import MediaAsset
from apps.media.storage import MemoryStorage, get_storage, reset_storage_cache
from apps.media.tests.test_processors import png_bytes
from apps.media.tests.test_services import create_company
from apps.tenants.models import TenantUser


def image_file(name="foto.png"):
    return SimpleUploadedFile(name, png_bytes(640, 480), content_type="image/png")


@override_settings(
    MEDIA_STORAGE_BACKEND="memory",
    MEDIA_STORAGE_REQUIRED=False,
    MEDIA_SIGNING_SECRET="api-secret",
    MEDIA_PRIVATE_BASE_URL="https://media.nuvvi.test",
)
class MediaApiTests(TestCase):
    def setUp(self):
        MemoryStorage.clear()
        reset_storage_cache()
        self.user = User.objects.create_user(email="api-owner@media.test", password="secret", full_name="Owner")
        self.company = create_company(user=self.user, name="Alpha Media", nit="900200200")
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def _upload(self, **overrides):
        payload = {
            "image": image_file(),
            "module": "inventory.products",
            "object_id": "7",
            **overrides,
        }
        return self.client.post(
            f"/api/media/images/?company_id={self.company.pk}", payload, format="multipart"
        )

    def test_upload_metadata_and_authenticated_file(self):
        response = self._upload()
        self.assertEqual(response.status_code, 201, response.content)
        data = response.json()
        self.assertEqual(data["module"], "inventory.products")
        self.assertEqual(set(data["variants"]), {"thumbnail", "medium", "full"})
        asset = MediaAsset.objects.get(pk=data["id"])
        self.assertEqual(asset.company_id, self.company.pk)

        file_response = self.client.get(
            f"/api/media/assets/{asset.pk}/file/?company_id={self.company.pk}&variant=thumbnail"
        )
        self.assertEqual(file_response.status_code, 200)
        self.assertEqual(file_response["Content-Type"], "image/webp")
        self.assertTrue(file_response.content.startswith(b"RIFF"))
        self.assertIn(b"WEBP", file_response.content[:16])
        self.assertEqual(file_response["Cache-Control"], "private, no-store")

        url_response = self.client.get(
            f"/api/media/assets/{asset.pk}/url/?company_id={self.company.pk}&variant=medium"
        )
        self.assertEqual(url_response.status_code, 200)
        self.assertTrue(url_response.json()["enabled"])
        self.assertTrue(url_response.json()["url"].startswith("https://media.nuvvi.test/"))

    def test_delete_removes_row_and_objects(self):
        data = self._upload().json()
        asset = MediaAsset.objects.get(pk=data["id"])
        keys = [variant["key"] for variant in asset.variants.values()]
        response = self.client.delete(f"/api/media/assets/{asset.pk}/?company_id={self.company.pk}")
        self.assertEqual(response.status_code, 204)
        self.assertFalse(MediaAsset.objects.filter(pk=asset.pk).exists())
        for key in keys:
            self.assertFalse(get_storage().exists(key))

    def test_public_visibility_only_for_logos(self):
        response = self._upload(visibility="public")
        self.assertEqual(response.status_code, 400)
        self.assertIn("visibility", response.json())

    def test_public_assets_are_disabled_by_default(self):
        response = self._upload(module="branding.logos", visibility="public")
        self.assertEqual(response.status_code, 400)
        self.assertIn("visibility", response.json())

    def test_read_only_can_view_but_not_upload(self):
        data = self._upload().json()
        reader = User.objects.create_user(email="reader@media.test", password="secret", full_name="Reader")
        TenantUser.objects.create(tenant=self.company.tenant, user=reader, role=TenantUser.Role.READONLY)
        self.client.force_authenticate(reader)
        asset = MediaAsset.objects.get(pk=data["id"])
        file_response = self.client.get(
            f"/api/media/assets/{asset.pk}/file/?company_id={self.company.pk}"
        )
        self.assertEqual(file_response.status_code, 200)
        denied = self._upload()
        self.assertEqual(denied.status_code, 403)

    def test_cross_company_asset_is_hidden(self):
        data = self._upload().json()
        asset = MediaAsset.objects.get(pk=data["id"])
        beta_user = User.objects.create_user(email="beta@media.test", password="secret", full_name="Beta")
        beta_company = create_company(user=beta_user, name="Beta Media", nit="900300300")
        self.client.force_authenticate(beta_user)

        foreign_company = self.client.get(
            f"/api/media/assets/{asset.pk}/file/?company_id={self.company.pk}"
        )
        self.assertEqual(foreign_company.status_code, 403)
        own_company_wrong_asset = self.client.get(
            f"/api/media/assets/{asset.pk}/file/?company_id={beta_company.pk}"
        )
        self.assertEqual(own_company_wrong_asset.status_code, 404)

    def test_same_tenant_companies_are_isolated(self):
        data = self._upload().json()
        asset = MediaAsset.objects.get(pk=data["id"])
        sibling_user = User.objects.create_user(
            email="sibling@media.test", password="secret", full_name="Sibling"
        )
        sibling_company = create_company(
            user=sibling_user,
            tenant=self.company.tenant,
            name="Sibling Media",
            nit="900500500",
        )
        self.client.force_authenticate(sibling_user)
        foreign = self.client.get(
            f"/api/media/assets/{asset.pk}/file/?company_id={self.company.pk}"
        )
        self.assertEqual(foreign.status_code, 403)
        own_wrong_asset = self.client.get(
            f"/api/media/assets/{asset.pk}/file/?company_id={sibling_company.pk}"
        )
        self.assertEqual(own_wrong_asset.status_code, 404)

    def test_rejects_invalid_image(self):
        payload = {
            "image": SimpleUploadedFile("falso.png", b"no soy imagen", content_type="image/png"),
            "module": "inventory.products",
        }
        response = self.client.post(
            f"/api/media/images/?company_id={self.company.pk}", payload, format="multipart"
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("image", response.json())

    @override_settings(IMAGE_MAX_UPLOAD_MB=1)
    def test_oversized_upload_is_rejected_before_parsing(self):
        payload = b"x" * (2 * 1024 * 1024)
        response = self.client.post(
            f"/api/media/images/?company_id={self.company.pk}",
            {
                "image": SimpleUploadedFile("grande.png", payload, content_type="image/png"),
                "module": "inventory.products",
            },
            format="multipart",
        )
        self.assertEqual(response.status_code, 413)
        self.assertIn("1 MB", response.json()["detail"])
