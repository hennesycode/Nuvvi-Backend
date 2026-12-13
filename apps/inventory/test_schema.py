from unittest.mock import patch

from django.test import SimpleTestCase
from drf_spectacular.generators import SchemaGenerator

from .urls import urlpatterns


class InventorySchemaTests(SimpleTestCase):
    def test_schema_documents_inventory_without_resolving_a_company(self):
        with patch("apps.inventory.views.resolve_portal_company") as resolve:
            schema = SchemaGenerator(patterns=urlpatterns).get_schema(public=True)

        resolve.assert_not_called()
        paths = schema["paths"]
        self.assertIn("/settings/", paths)
        self.assertIn("/settings/initialize/", paths)
        self.assertIn("/catalogs/", paths)
        self.assertIn("/validate/", paths)
        self.assertIn("/products/", paths)
        operation = paths["/products/"]["post"]
        request_schema = operation["requestBody"]["content"]["application/json"]["schema"]
        response_schema = operation["responses"]["201"]["content"]["application/json"]["schema"]
        self.assertEqual(request_schema["$ref"], "#/components/schemas/ProductWrite")
        self.assertEqual(response_schema["$ref"], "#/components/schemas/ProductDetail")

        patch_operation = paths["/products/{id}/"]["patch"]
        patch_request = patch_operation["requestBody"]["content"]["application/json"]["schema"]
        patch_response = patch_operation["responses"]["200"]["content"]["application/json"]["schema"]
        self.assertEqual(patch_request["$ref"], "#/components/schemas/PatchedProductWrite")
        self.assertEqual(patch_response["$ref"], "#/components/schemas/ProductDetail")
        self.assertNotIn("required", schema["components"]["schemas"]["PatchedProductWrite"])

        fields = schema["components"]["schemas"]["ProductList"]["properties"]
        self.assertEqual(fields["has_variants"]["type"], "boolean")
        self.assertEqual(fields["variant_count"]["type"], "integer")
        self.assertTrue(fields["primary_image_id"]["nullable"])
