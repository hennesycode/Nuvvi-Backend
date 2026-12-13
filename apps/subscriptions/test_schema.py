from django.test import SimpleTestCase
from drf_spectacular.generators import SchemaGenerator

from .urls import urlpatterns


class SubscriptionSchemaTests(SimpleTestCase):
    def test_computed_fields_have_their_actual_json_types(self):
        schema = SchemaGenerator(patterns=urlpatterns).get_schema(public=True)
        components = schema["components"]["schemas"]
        fields = components["Subscription"]["properties"]
        for name in ("tenant_detail", "permissions", "effective_limits", "pricing_breakdown",
                     "matias_quota", "pending_plan_change"):
            self.assertEqual(fields[name]["type"], "object", name)
        self.assertTrue(fields["pending_plan_change"]["nullable"])
        self.assertEqual(fields["usage"]["type"], "array")
        self.assertEqual(fields["usage"]["items"]["type"], "object")
        payment = components["SubscriptionPayment"]["properties"]
        self.assertEqual(payment["subscription_detail"]["type"], "object")
