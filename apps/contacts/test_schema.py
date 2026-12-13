from unittest.mock import patch

from django.test import SimpleTestCase
from drf_spectacular.generators import SchemaGenerator

from .urls import urlpatterns


class ContactSchemaTests(SimpleTestCase):
    def test_schema_documents_contacts_without_resolving_company(self):
        with patch("apps.contacts.views.resolve_portal_company") as resolve:
            schema = SchemaGenerator(patterns=urlpatterns).get_schema(public=True)

        resolve.assert_not_called()
        operation = schema["paths"]["/portal/catalogs/"]["get"]
        self.assertTrue(operation["security"])
        response = operation["responses"]["200"]["content"]["application/json"]["schema"]
        self.assertEqual(response["type"], "object")
        fields = schema["components"]["schemas"]["CommercialContact"]["properties"]
        self.assertEqual(fields["type_organization_label"]["type"], "string")
        self.assertEqual(fields["matias_customer_preview"]["type"], "object")
