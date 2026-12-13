from django.test import SimpleTestCase
from drf_spectacular.generators import SchemaGenerator

from .urls import urlpatterns


class AccountsSchemaTests(SimpleTestCase):
    def test_login_schema_describes_credentials_and_tokens_without_authentication(self):
        schema = SchemaGenerator(patterns=urlpatterns).get_schema(public=True)
        login = schema["paths"]["/auth/token/"]["post"]
        self.assertEqual(
            login["requestBody"]["content"]["application/json"]["schema"]["$ref"],
            "#/components/schemas/LoginRequest",
        )
        self.assertEqual(
            login["responses"]["200"]["content"]["application/json"]["schema"]["$ref"],
            "#/components/schemas/LoginResponse",
        )
        self.assertIn({}, login.get("security", [{}]))
        fields = schema["components"]["schemas"]["LoginRequest"]["properties"]
        self.assertTrue(fields["password"]["writeOnly"])
        self.assertIn("email", fields)
        rate_limit = login["responses"]["429"]["content"]["application/json"]["schema"]
        self.assertEqual(rate_limit["$ref"], "#/components/schemas/LoginRateLimitResponse")
        rate_limit_schema = schema["components"]["schemas"]["LoginRateLimitResponse"]
        self.assertEqual(rate_limit_schema["properties"]["retry_after_seconds"]["type"], "integer")
        self.assertCountEqual(rate_limit_schema["required"], ["detail", "retry_after_seconds"])

    def test_profile_and_portal_schemas_describe_responses(self):
        schema = SchemaGenerator(patterns=urlpatterns).get_schema(public=True)
        profile = schema["paths"]["/auth/profile/"]["patch"]
        response = profile["responses"]["200"]["content"]["application/json"]["schema"]
        self.assertEqual(response["$ref"], "#/components/schemas/User")
        portal = schema["paths"]["/auth/portal-context/"]["get"]
        self.assertTrue(any(param["name"] == "company_id" for param in portal["parameters"]))
        self.assertIn("403", portal["responses"])
