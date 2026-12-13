import hmac
from hashlib import sha256
from io import BytesIO
from urllib.parse import parse_qs, urlparse

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from PIL import Image

from apps.accounts.models import User
from apps.companies.models import Company
from apps.media import services
from apps.media.models import MediaAsset
from apps.media.storage import MemoryStorage, R2Storage, StorageError, get_storage, reset_storage_cache
from apps.media.tests.test_processors import png_bytes
from apps.tenants.models import Tenant


def create_company(*, user=None, tenant=None, name="Media Co", nit="900100100"):
    return Company.objects.create(
        tenant=tenant or Tenant.objects.create(name=f"Tenant {name}"),
        owner_user=user,
        environment="sandbox",
        legal_name=name,
        nit=nit,
        email=f"{nit}@nuvvi.test",
        owner_first_name="A",
        owner_last_name="B",
        country_id="1",
        city_id="1",
        address="A",
        mobile="1",
    )


def upload(name="foto.png"):
    return SimpleUploadedFile(name, png_bytes(800, 600), content_type="image/png")


@override_settings(
    MEDIA_STORAGE_BACKEND="memory",
    MEDIA_STORAGE_REQUIRED=False,
    MEDIA_SIGNING_SECRET="test-signing-secret",
    MEDIA_PRIVATE_BASE_URL="https://media.nuvvi.test",
    MEDIA_PUBLIC_BASE_URL="https://assets.nuvvi.test",
    MEDIA_URL_TTL_SECONDS=300,
)
class ServiceTests(TestCase):
    def setUp(self):
        MemoryStorage.clear()
        reset_storage_cache()
        self.user = User.objects.create_user(email="owner@media.test", password="secret", full_name="Owner")
        self.company = create_company(user=self.user)

    def test_upload_stores_variants_in_object_layout(self):
        asset = services.upload_image(
            company=self.company,
            upload=upload(),
            module=MediaAsset.Module.PRODUCTS,
            object_id=42,
            created_by=self.user,
        )
        self.assertEqual(set(asset.variants), {"thumbnail", "medium", "full"})
        prefix = f"sandbox/private/companies/{self.company.pk}/inventory/products/42/"
        for variant in asset.variants.values():
            self.assertTrue(variant["key"].startswith(prefix))
            self.assertTrue(variant["key"].endswith(".webp"))
            self.assertTrue(get_storage("private").exists(variant["key"]))
        self.assertEqual(asset.object_key, asset.variants["full"]["key"])
        self.assertEqual(asset.width, 800)
        self.assertEqual(asset.height, 600)
        self.assertGreater(asset.original_size, asset.variants["full"]["size"])
        self.assertEqual(asset.checksum, sha256(png_bytes(800, 600)).hexdigest())
        self.assertEqual(asset.visibility, "private")
        self.assertEqual(asset.status, "ready")

    def test_delete_asset_removes_objects_and_row(self):
        asset = services.upload_image(company=self.company, upload=upload(), module=MediaAsset.Module.PRODUCTS)
        keys = [variant["key"] for variant in asset.variants.values()]
        services.delete_asset(asset)
        self.assertFalse(MediaAsset.objects.filter(pk=asset.pk).exists())
        for key in keys:
            self.assertFalse(get_storage("private").exists(key))

    def test_storage_failure_compensates_without_orphan_rows(self):
        class FailingStorage:
            def put(self, *args, **kwargs):
                raise StorageError("R2 caído")

            def delete(self, *args, **kwargs):
                pass

        original = services.get_storage
        services.get_storage = lambda visibility="private": FailingStorage()
        try:
            with self.assertRaises(services.MediaStorageUnavailable):
                services.upload_image(company=self.company, upload=upload(), module=MediaAsset.Module.PRODUCTS)
        finally:
            services.get_storage = original
        self.assertEqual(MediaAsset.objects.count(), 0)

    def test_signed_url_is_hmac_and_ttl_scoped(self):
        asset = services.upload_image(company=self.company, upload=upload(), module=MediaAsset.Module.PRODUCTS)
        signed = services.signed_url(asset, "medium", ttl=120)
        self.assertIsNotNone(signed)
        parsed = urlparse(signed["url"])
        self.assertEqual(parsed.scheme, "https")
        self.assertEqual(parsed.netloc, "media.nuvvi.test")
        query = parse_qs(parsed.query)
        expires = int(query["exp"][0])
        key = parsed.path.lstrip("/")
        expected = hmac.new(
            b"test-signing-secret",
            f"{key}\n{expires}\nprivate".encode(),
            sha256,
        ).hexdigest()
        self.assertEqual(query["sig"][0], expected)
        self.assertEqual(expires, signed["expires_at"])

    @override_settings(
        R2_ACCOUNT_ID="account",
        R2_ACCESS_KEY_ID="access",
        R2_SECRET_ACCESS_KEY="secret",
        R2_ENDPOINT_URL="https://account.r2.cloudflarestorage.com",
    )
    def test_r2_storage_uses_s3_compatible_api(self):
        from botocore.response import StreamingBody
        from botocore.stub import Stubber

        storage = R2Storage("nuvvi-test-private")
        client = storage._client()
        self.assertEqual(client.meta.endpoint_url, "https://account.r2.cloudflarestorage.com")
        stubber = Stubber(client)
        stubber.add_response(
            "put_object",
            {},
            {
                "Bucket": "nuvvi-test-private",
                "Key": "sandbox/private/companies/x/a.webp",
                "Body": b"data",
                "ContentType": "image/webp",
                "CacheControl": "private, no-store",
            },
        )
        stubber.add_response(
            "get_object",
            {"Body": StreamingBody(BytesIO(b"data"), 4)},
            {"Bucket": "nuvvi-test-private", "Key": "sandbox/private/companies/x/a.webp"},
        )
        stubber.add_response(
            "delete_object",
            {},
            {"Bucket": "nuvvi-test-private", "Key": "sandbox/private/companies/x/a.webp"},
        )
        with stubber:
            storage.put("sandbox/private/companies/x/a.webp", b"data", content_type="image/webp")
            self.assertEqual(storage.get("sandbox/private/companies/x/a.webp"), b"data")
            storage.delete("sandbox/private/companies/x/a.webp")
