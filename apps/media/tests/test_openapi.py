from django.test import SimpleTestCase
from drf_spectacular.generators import SchemaGenerator

from apps.media.urls import urlpatterns


class MediaOpenApiTests(SimpleTestCase):
    def test_media_contracts(self):
        schema = SchemaGenerator(patterns=urlpatterns).get_schema(public=True)
        paths = schema["paths"]
        upload = paths["/images/"]["post"]
        self.assertIn("multipart/form-data", upload["requestBody"]["content"])
        upload_schema = schema["components"]["schemas"]["MediaUploadSchema"]
        self.assertEqual(upload_schema["properties"]["image"]["format"], "binary")
        self.assertIn("image", upload_schema["required"])

        file_view = paths["/assets/{asset_id}/file/"]["get"]
        self.assertEqual(
            file_view["responses"]["200"]["content"]["image/webp"]["schema"]["format"],
            "binary",
        )
        self.assertIn("variant", [parameter["name"] for parameter in file_view["parameters"]])
        signed_url = paths["/assets/{asset_id}/url/"]["get"]
        self.assertIn("200", signed_url["responses"])
        self.assertIn("204", paths["/assets/{asset_id}/"]["delete"]["responses"])
        self.assertIn("security", upload)
