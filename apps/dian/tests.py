from datetime import timedelta
from types import SimpleNamespace
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone
from unittest.mock import Mock, patch

from .matias_service import CATALOG_ENDPOINTS, dian_acceptance, encrypt_secret, extract_generated_pat, extract_membership, get_records, get_records_total, has_data_records, normalize_base_url, query_document_operation, require_paid_subscription_access, revoke_current_pat, sync_catalogs, validate_preparation_payload
from .models import MatiasCatalogSync, MatiasConnection
from .serializers import MatiasConnectionSerializer, MatiasDocumentPreparationSerializer, MatiasGeneratePatSerializer, validate_matias_token_name


class MatiasDocumentationContractTests(SimpleTestCase):
    databases = {"default"}
    def test_only_exact_dian_acceptance_flags_are_success(self):
        self.assertTrue(dian_acceptance({"success": True, "response": {"IsValid": "true", "StatusCode": "00"}}))
        self.assertFalse(dian_acceptance({"success": True, "response": {"IsValid": "false", "StatusCode": "99"}}))
        self.assertFalse(dian_acceptance({"success": True, "response": {"IsValid": "true", "StatusCode": "98"}}))
        self.assertFalse(dian_acceptance({"success": True}))
        self.assertFalse(dian_acceptance({"response": {"IsValid": True, "StatusCode": "00"}}))
        self.assertFalse(dian_acceptance({"response": {"IsValid": "true", "StatusCode": 0}}))

    @patch("apps.billing.services.record_verified_dian_usage")
    def test_nonaccepted_dian_response_never_records_usage(self, usage_mock):
        from .matias_service import persist_dian_response
        operation = SimpleNamespace(
            status="PREPARED", dian_status="", last_error_code="", last_error_message="",
            response_payload={}, save=Mock(),
        )
        persist_dian_response(operation, {"success": True, "response": {"IsValid": "false", "StatusCode": "99", "StatusMessage": "Rechazado"}})
        self.assertEqual(operation.status, "REJECTED")
        self.assertEqual(operation.last_error_message, "Rechazado")
        usage_mock.assert_not_called()

    @patch("apps.billing.services.record_verified_dian_usage")
    def test_only_exact_dian_acceptance_records_usage(self, usage_mock):
        from .matias_service import persist_dian_response
        operation = SimpleNamespace(
            balance_id=9, balance=SimpleNamespace(tenant_id=4, company_nit_snapshot="900123456"),
            document_type="invoice", pk=12, status="PREPARED", dian_status="",
            dian_document_key="", matias_uuid="", last_error_code="", last_error_message="",
            response_payload={}, save=Mock(),
        )
        persist_dian_response(operation, {"response": {"IsValid": "true", "StatusCode": "00", "XmlDocumentKey": "DIAN-1"}})
        self.assertEqual(operation.status, "ACCEPTED")
        usage_mock.assert_called_once_with(
            operation_id=12,
            dian_response={"response": {"IsValid": "true", "StatusCode": "00", "XmlDocumentKey": "DIAN-1"}},
        )

    @patch("apps.billing.services.record_verified_dian_usage")
    @patch("apps.dian.matias_service.matias_request")
    @patch("apps.dian.matias_service.decrypt_secret", return_value="mock-sandbox-pat")
    @patch("apps.dian.matias_service.get_connection")
    def test_http_200_dian_rejection_is_not_accepted_or_reemitted(self, connection_mock, _token_mock, request_mock, usage_mock):
        connection_mock.return_value = SimpleNamespace(
            environment="sandbox", base_url="https://sandbox-api.matias-api.com/api/ubl2.1",
            encrypted_access_token="encrypted", enabled=True, token_expires_at=None,
        )
        request_mock.return_value = {
            "ok": True, "status_code": 200,
            "data": {"success": True, "dataRecord": {"shipping_history": {
                "response": {"IsValid": "false", "StatusCode": "99", "StatusMessage": "Rechazado"},
            }}},
        }
        operation = SimpleNamespace(
            matias_uuid="123e4567-e89b-12d3-a456-426614174000", document_uuid=None,
            status="PREPARED", dian_document_key="",
            provider_link=SimpleNamespace(provider="MATIAS", environment="sandbox", provider_status="REGISTERED", enabled_in_provider=True, matias_client_uuid="sandbox-client-uuid", company=SimpleNamespace(environment="sandbox")),
            save=Mock(),
        )

        response = query_document_operation(operation, client_uuid="sandbox-client-uuid")

        self.assertTrue(response["ok"])
        self.assertFalse(dian_acceptance(response["data"]))
        self.assertIn("/documents/123e4567-e89b-12d3-a456-426614174000?client_uuid=sandbox-client-uuid", request_mock.call_args.args[1])
        self.assertEqual(request_mock.call_count, 1)
        self.assertEqual(operation.status, "REJECTED")
        usage_mock.assert_not_called()

    @patch("apps.billing.services.record_verified_dian_usage")
    @patch("apps.dian.matias_service.matias_request")
    @patch("apps.dian.matias_service.decrypt_secret", return_value="mock-sandbox-pat")
    @patch("apps.dian.matias_service.get_connection")
    def test_query_timeout_does_not_trigger_an_emission_retry(self, connection_mock, _token_mock, request_mock, usage_mock):
        connection_mock.return_value = SimpleNamespace(
            environment="sandbox", base_url="https://sandbox-api.matias-api.com/api/ubl2.1",
            encrypted_access_token="encrypted", enabled=True, token_expires_at=None,
        )
        request_mock.return_value = {
            "ok": False, "status_code": 0, "error_type": "TIMEOUT", "error": "timed out",
        }
        operation = SimpleNamespace(
            matias_uuid="123e4567-e89b-12d3-a456-426614174000", document_uuid=None,
            status="PREPARED", dian_document_key="",
            provider_link=SimpleNamespace(provider="MATIAS", environment="sandbox", provider_status="REGISTERED", enabled_in_provider=True, matias_client_uuid="sandbox-client-uuid", company=SimpleNamespace(environment="sandbox")),
            save=Mock(),
        )

        response = query_document_operation(operation, client_uuid="sandbox-client-uuid")

        self.assertEqual(response["error_type"], "TIMEOUT")
        self.assertEqual(request_mock.call_count, 1)
        self.assertNotIn("method", request_mock.call_args.kwargs)
        self.assertEqual(operation.status, "PENDING_QUERY")
        operation.save.assert_called_once()
        usage_mock.assert_not_called()

    def test_document_preparation_only_accepts_published_operation_families(self):
        serializer = MatiasDocumentPreparationSerializer(data={
            "company_id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
            "client_uuid": "sandbox-company-uuid",
            "idempotency_key": "local-operation-1",
            "document_type": "credit_note",
            "payload": {"type_document_id": 5},
        })
        self.assertTrue(serializer.is_valid(), serializer.errors)
        unsupported = MatiasDocumentPreparationSerializer(data={
            "company_id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
            "client_uuid": "sandbox-company-uuid",
            "idempotency_key": "local-operation-2",
            "document_type": "radian_event",
            "payload": {"code": "030"},
        })
        self.assertFalse(unsupported.is_valid())
        self.assertIn("document_type", unsupported.errors)

    def test_preparation_requires_client_uuid_per_request(self):
        serializer = MatiasDocumentPreparationSerializer(data={
            "company_id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
            "idempotency_key": "local-operation-1",
            "document_type": "invoice",
            "payload": {"type_document_id": 1},
        })
        self.assertFalse(serializer.is_valid())
        self.assertIn("client_uuid", serializer.errors)

    def test_pat_preview_never_exposes_token_material(self):
        preview = MatiasConnectionSerializer().get_token_preview(SimpleNamespace(encrypted_access_token="sensitive-pat"))
        self.assertEqual(preview, "Configurado")
        self.assertNotIn("sensitive", preview)

    def test_preparation_fails_closed_without_verified_ubl_contract(self):
        with self.assertRaisesMessage(ValueError, "falta verificar el esquema UBL"):
            validate_preparation_payload("invoice", {"type_document_id": 1})

    @override_settings(MATIAS_SANDBOX_DOCUMENT_SCHEMA_VERIFIED=True)
    def test_preparation_validates_invoice_shape_and_blocks_unverified_payroll(self):
        with self.assertRaisesMessage(ValueError, "Faltan campos obligatorios"):
            validate_preparation_payload("invoice", {"type_document_id": 1})
        payload = {
            "type_document_id": 7, "customer": {"dni": "1"},
            "payments": [{"payment_method_id": 1, "means_payment_id": 10, "value_paid": "100.00"}],
            "legal_monetary_totals": {}, "lines": [{"id": 1}],
        }
        validate_preparation_payload("invoice", payload)
        with self.assertRaisesMessage(ValueError, "nómina está bloqueada"):
            validate_preparation_payload("payroll", payload)

    def test_preparation_requires_paid_access_contract_for_company_and_module(self):
        subscription = Mock()
        subscription.has_paid_access_at.return_value = True
        company = SimpleNamespace(tenant_id=17)
        at = timezone.now()
        require_paid_subscription_access(subscription, at=at, company=company, module="invoicing")
        subscription.has_paid_access_at.assert_called_once_with(at=at, company=company, module="invoicing")
        subscription.has_paid_access_at.return_value = False
        with self.assertRaisesMessage(ValueError, "cobertura de pago vigente"):
            require_paid_subscription_access(subscription, at=at, company=company, module="invoicing")

    @patch("apps.dian.matias_service.matias_request")
    @patch("apps.dian.matias_service.decrypt_secret", return_value="mock-sandbox-pat")
    @patch("apps.dian.matias_service.get_connection")
    def test_query_rejects_wrong_client_uuid_without_remote_call(self, connection_mock, _token_mock, request_mock):
        connection_mock.return_value = SimpleNamespace(
            environment="sandbox", base_url="https://sandbox-api.matias-api.com/api/ubl2.1",
            encrypted_access_token="encrypted", enabled=True, token_expires_at=None,
        )
        operation = SimpleNamespace(
            provider_link=SimpleNamespace(
                provider="MATIAS", environment="sandbox", provider_status="REGISTERED",
                enabled_in_provider=True, matias_client_uuid="expected-client", company=SimpleNamespace(environment="sandbox"),
            ),
        )
        with self.assertRaisesMessage(ValueError, "no corresponde"):
            query_document_operation(operation, client_uuid="different-client")
        request_mock.assert_not_called()

    @patch("apps.dian.matias_service.matias_request")
    @patch("apps.dian.matias_service.decrypt_secret", return_value="mock-sandbox-pat")
    @patch("apps.dian.matias_service.get_connection")
    def test_query_of_final_operation_is_idempotent(self, connection_mock, _token_mock, request_mock):
        connection_mock.return_value = SimpleNamespace(
            environment="sandbox", base_url="https://sandbox-api.matias-api.com/api/ubl2.1",
            encrypted_access_token="encrypted", enabled=True, token_expires_at=None,
        )
        operation = SimpleNamespace(
            matias_uuid="matias-uuid", document_uuid=None, status="ACCEPTED", response_payload={"final": True},
            provider_link=SimpleNamespace(
                provider="MATIAS", environment="sandbox", provider_status="REGISTERED",
                enabled_in_provider=True, matias_client_uuid="expected-client", company=SimpleNamespace(environment="sandbox"),
            ),
        )
        first = query_document_operation(operation, client_uuid="expected-client")
        second = query_document_operation(operation, client_uuid="expected-client")
        self.assertTrue(first["already_final"])
        self.assertEqual(first, second)
        request_mock.assert_not_called()

    @patch("apps.billing.services.record_verified_dian_usage")
    @patch("apps.dian.matias_service.matias_request")
    @patch("apps.dian.matias_service.decrypt_secret", return_value="mock-sandbox-pat")
    @patch("apps.dian.matias_service.get_connection")
    def test_query_success_without_exact_dian_tuple_remains_pending(self, connection_mock, _token_mock, request_mock, usage_mock):
        connection_mock.return_value = SimpleNamespace(
            environment="sandbox", base_url="https://sandbox-api.matias-api.com/api/ubl2.1",
            encrypted_access_token="encrypted", enabled=True, token_expires_at=None,
        )
        request_mock.return_value = {"ok": True, "status_code": 200, "data": {
            "success": True,
            "dataRecord": {"uuid": "matias-uuid", "shipping_history": {"is_valid": True, "validation_state": "valid"}},
        }}
        operation = SimpleNamespace(
            matias_uuid="matias-uuid", document_uuid=None, status="PREPARED", dian_document_key="",
            provider_link=SimpleNamespace(
                provider="MATIAS", environment="sandbox", provider_status="REGISTERED",
                enabled_in_provider=True, matias_client_uuid="expected-client", company=SimpleNamespace(environment="sandbox"),
            ),
            save=Mock(),
        )
        response = query_document_operation(operation, client_uuid="expected-client")
        self.assertTrue(response["ok"])
        self.assertEqual(operation.status, "PENDING_QUERY")
        operation.save.assert_called_once()
        usage_mock.assert_not_called()

    @patch("apps.billing.services.record_verified_dian_usage")
    @patch("apps.dian.matias_service.matias_request")
    @patch("apps.dian.matias_service.decrypt_secret", return_value="mock-sandbox-pat")
    @patch("apps.dian.matias_service.get_connection")
    def test_query_uses_only_exact_dian_acceptance_and_records_once(self, connection_mock, _token_mock, request_mock, usage_mock):
        connection_mock.return_value = SimpleNamespace(
            environment="sandbox", base_url="https://sandbox-api.matias-api.com/api/ubl2.1",
            encrypted_access_token="encrypted", enabled=True, token_expires_at=None,
        )
        request_mock.return_value = {"ok": True, "status_code": 200, "data": {
            "success": True,
            "dataRecord": {"shipping_history": {"response": {"IsValid": "true", "StatusCode": "00"}}},
        }}
        operation = SimpleNamespace(
            pk=712, matias_uuid="matias-uuid", document_uuid=None, status="PREPARED",
            response_payload={}, last_error_code="", last_error_message="", dian_status="",
            dian_document_key="",
            provider_link=SimpleNamespace(
                provider="MATIAS", environment="sandbox", provider_status="REGISTERED",
                enabled_in_provider=True, matias_client_uuid="expected-client", company=SimpleNamespace(environment="sandbox"),
            ),
            save=Mock(),
        )
        query_document_operation(operation, client_uuid="expected-client")
        query_document_operation(operation, client_uuid="expected-client")
        usage_mock.assert_called_once_with(
            operation_id=712,
            dian_response={"response": {"IsValid": "true", "StatusCode": "00"}},
        )
        self.assertEqual(request_mock.call_count, 1)

    def test_standard_catalog_envelope_is_readable(self):
        payload = {"dataRecords": {"data": [{"id": 7, "name": "Factura"}]}, "success": True}

        self.assertTrue(has_data_records(payload))
        self.assertEqual(get_records(payload), [{"id": 7, "name": "Factura"}])

    def test_membership_summary_maps_the_documented_contract(self):
        summary = extract_membership({"data": {
            "type": "developer",
            "plan_name": "PLAN CASA DE SOFTWARE",
            "is_unlimited": False,
            "valid_until": "2027-10-13",
            "limit": 10000,
            "consumed": 3254,
            "assigned_quotas": {"total": 3},
            "daily_limit": {"limit": 10, "consumed": 3, "remaining": 7, "next_reset": "2026-10-22T00:00:00-05:00"},
        }})

        self.assertEqual(summary["plan"], "PLAN CASA DE SOFTWARE")
        self.assertEqual(summary["status"], "Resumen disponible")
        self.assertEqual(summary["documents_available"], 6746)
        self.assertEqual(summary["documents_consumed"], 3254)
        self.assertEqual(summary["company_limit"], None)
        self.assertEqual(summary["raw"]["assigned_quotas"]["total"], 3)
        self.assertEqual(summary["raw"]["daily_limit"]["remaining"], 7)
        self.assertNotIn("data", summary["raw"]["assigned_quotas"])
        self.assertIsNotNone(summary["expires_at"])

    def test_customer_total_uses_paginated_total_not_page_length(self):
        payload = {"dataRecords": {"data": [{"uuid": "client-1"}], "total": 37, "per_page": 15}}

        self.assertEqual(get_records_total(payload), 37)
        self.assertIsNone(get_records_total({"dataRecords": {"data": []}}))

    def test_unlimited_membership_does_not_report_a_finite_balance(self):
        summary = extract_membership({"data": {
            "type": "developer",
            "plan_name": "ILIMITADO",
            "is_unlimited": True,
            "valid_until": "2027-10-13",
            "limit": 0,
            "consumed": 3254,
        }})

        self.assertTrue(summary["is_unlimited"])
        self.assertIsNone(summary["documents_available"])

    def test_malformed_catalog_envelopes_do_not_crash(self):
        self.assertFalse(has_data_records({"dataRecords": []}))
        self.assertEqual(get_records({"dataRecords": "invalid"}), [])

    def test_list_envelopes_are_extracted_for_company_sync(self):
        payload = {"success": True, "data": {"customers": [{"client_uuid": "client-1"}]}}

        self.assertTrue(has_data_records(payload))
        self.assertEqual(get_records(payload), [{"client_uuid": "client-1"}])

    def test_base_url_is_normalized_to_matias_api_root(self):
        self.assertEqual(
            normalize_base_url("https://sandbox-api.matias-api.com/api/ubl2.1/invoices/"),
            "https://sandbox-api.matias-api.com/api/ubl2.1",
        )

    def test_documented_invoice_catalogs_are_included(self):
        endpoints = {endpoint for endpoint, _ in CATALOG_ENDPOINTS}

        self.assertEqual(len(CATALOG_ENDPOINTS), 20)
        self.assertTrue({"organization-type", "type-item-identifications", "taxes", "quantity-units"}.issubset(endpoints))

    def test_pat_expiration_defaults_to_90_days_and_rejects_more(self):
        self.assertEqual(validate_matias_token_name("  Nuvvi Sandbox  "), "Nuvvi Sandbox")
        default_serializer = MatiasGeneratePatSerializer(data={
            "email": "admin@example.com",
            "password": "not-saved",
            "token_name": "Nuvvi Sandbox",
        })
        self.assertTrue(default_serializer.is_valid(), default_serializer.errors)
        self.assertEqual(default_serializer.validated_data["expires_in_days"], 90)

        maximum_serializer = MatiasGeneratePatSerializer(data={
            "email": "admin@example.com",
            "password": "not-saved",
            "token_name": "Nuvvi Sandbox",
            "expires_in_days": 90,
        })
        self.assertTrue(maximum_serializer.is_valid(), maximum_serializer.errors)

        out_of_range_serializer = MatiasGeneratePatSerializer(data={
            "email": "admin@example.com",
            "password": "not-saved",
            "token_name": "Nuvvi Sandbox",
            "expires_in_days": 91,
        })

        self.assertFalse(out_of_range_serializer.is_valid())
        self.assertIn("expires_in_days", out_of_range_serializer.errors)

    def test_pat_extraction_matches_sandbox_quickstart_response(self):
        payload = {
            "success": True,
            "token": "1|sandbox-pat-value",
            "data": {"name": "Nuvvi Sandbox", "expires_at": "2026-11-01T00:00:00Z"},
        }

        self.assertEqual(extract_generated_pat(payload), "1|sandbox-pat-value")

    def test_pat_extraction_handles_nested_token_envelopes(self):
        payload = {"success": True, "data": {"token": {"plainTextToken": "nested-pat-value"}}}

        self.assertEqual(extract_generated_pat(payload), "nested-pat-value")

    def test_pat_extraction_never_uses_non_string_metadata_as_token(self):
        self.assertEqual(extract_generated_pat({"success": True, "data": {"token": {"id": 12}}}), "")


class MatiasConnectionConfigurationTests(TestCase):
    def test_sandbox_url_cannot_be_changed_to_an_unofficial_host(self):
        serializer = MatiasConnectionSerializer(data={
            "environment": "sandbox",
            "base_url": "https://example.invalid/api/ubl2.1",
            "enabled": True,
        })

        self.assertFalse(serializer.is_valid())
        self.assertIn("base_url", serializer.errors)

    def test_production_rejects_sandbox_endpoint(self):
        serializer = MatiasConnectionSerializer(data={
            "environment": "production",
            "base_url": "https://sandbox-api.matias-api.com/api/ubl2.1",
            "enabled": True,
        })

        self.assertFalse(serializer.is_valid())
        self.assertIn("base_url", serializer.errors)


class MatiasCatalogSynchronizationTests(TestCase):
    @patch("apps.dian.matias_service.matias_request")
    def test_sync_persists_catalog_records_per_environment(self, request_mock):
        request_mock.return_value = {
            "ok": True,
            "status_code": 200,
            "headers": {},
            "data": {"dataRecords": {"data": [{"id": 1, "name": "Demo"}]}, "success": True},
            "response_time_ms": 12,
            "error": "",
        }
        connection = MatiasConnection.objects.create(
            environment=MatiasConnection.ENVIRONMENT_SANDBOX,
            base_url="https://sandbox-api.matias-api.com/api/ubl2.1",
        )

        synced = sync_catalogs(connection)

        self.assertEqual(synced.catalogs_status, MatiasConnection.CATALOGS_SYNCED)
        self.assertEqual(synced.catalogs_synced_count, 20)
        first_catalog = MatiasCatalogSync.objects.get(connection=synced, endpoint="/destination-environment")
        self.assertEqual(first_catalog.catalog_data, [{"id": 1, "name": "Demo"}])

    @patch("apps.dian.matias_service.matias_request")
    def test_failed_sync_keeps_previous_successful_catalog_data(self, request_mock):
        request_mock.return_value = {
            "ok": False,
            "status_code": 503,
            "headers": {},
            "data": {},
            "response_time_ms": 12,
            "error": "Service unavailable",
        }
        connection = MatiasConnection.objects.create(
            environment=MatiasConnection.ENVIRONMENT_SANDBOX,
            base_url="https://sandbox-api.matias-api.com/api/ubl2.1",
        )
        previous_data = [{"id": 45, "name": "Colombia"}]
        MatiasCatalogSync.objects.create(
            connection=connection,
            endpoint="/countries",
            catalog_name="Paises",
            status=MatiasConnection.CATALOGS_SYNCED,
            catalog_data=previous_data,
            records_count=1,
        )

        sync_catalogs(connection)

        countries = MatiasCatalogSync.objects.get(connection=connection, endpoint="/countries")
        self.assertEqual(countries.status, MatiasConnection.CATALOGS_ERROR)
        self.assertEqual(countries.catalog_data, previous_data)
        self.assertEqual(countries.records_count, 1)


class MatiasTokenRevocationTests(TestCase):
    @patch("apps.dian.matias_service.matias_request")
    def test_resolves_missing_external_id_from_documented_token_list(self, request_mock):
        created_at = timezone.now()
        connection = MatiasConnection.objects.create(
            environment=MatiasConnection.ENVIRONMENT_SANDBOX,
            base_url="https://sandbox-api.matias-api.com/api/ubl2.1",
            encrypted_access_token=encrypt_secret("active-pat"),
            token_name="Nuvvi Sandbox",
            token_created_at=created_at,
        )
        request_mock.side_effect = [
            {
                "ok": True,
                "data": {"success": True, "data": [
                    {"id": "other-token", "name": "Nuvvi Sandbox", "created_at": (created_at - timedelta(days=1)).isoformat()},
                    {"id": "current-token", "name": "Nuvvi Sandbox", "created_at": (created_at - timedelta(seconds=5)).isoformat()},
                ]},
            },
            {"ok": True, "status_code": 200, "data": {"success": True}},
        ]

        revoke_current_pat(connection)

        self.assertEqual(request_mock.call_args_list[0].args[1], "/tokens")
        self.assertEqual(request_mock.call_args_list[1].args[1], "/tokens/current-token")
        connection.refresh_from_db()
        self.assertFalse(connection.encrypted_access_token)

    @patch("apps.dian.matias_service.matias_request")
    def test_refuses_to_revoke_when_token_identity_is_ambiguous(self, request_mock):
        created_at = timezone.now()
        connection = MatiasConnection.objects.create(
            environment=MatiasConnection.ENVIRONMENT_SANDBOX,
            base_url="https://sandbox-api.matias-api.com/api/ubl2.1",
            encrypted_access_token=encrypt_secret("active-pat"),
            token_name="Nuvvi Sandbox",
            token_created_at=created_at,
        )
        request_mock.return_value = {
            "ok": True,
            "data": {"success": True, "data": [
                {"id": "token-a", "name": "Nuvvi Sandbox", "created_at": created_at.isoformat()},
                {"id": "token-b", "name": "Nuvvi Sandbox", "created_at": created_at.isoformat()},
            ]},
        }

        with self.assertRaisesRegex(ValueError, "de forma única"):
            revoke_current_pat(connection)

        self.assertEqual(request_mock.call_count, 1)
