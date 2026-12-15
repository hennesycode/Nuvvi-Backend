from decimal import Decimal

from django.test import SimpleTestCase

from .money import MoneyError, build_matias_money, compute_document


def line(quantity, price, rate=19, discount_type="", discount_value="0", includes=False, behavior="taxed"):
    taxes = [{"tax_id": "1", "code": "01", "name": "IVA", "rate": rate}] if rate else []
    return {
        "quantity": quantity,
        "unit_price": price,
        "price_includes_tax": includes,
        "taxes": taxes,
        "tax_behavior": behavior,
        "discount_type": discount_type,
        "discount_value": discount_value,
    }


class MoneyEngineTests(SimpleTestCase):
    def test_line_discount_and_tax_on_net_base(self):
        result = compute_document([line("2", "50000", 19, "percent", "10")])
        self.assertEqual(result["subtotal_gross"], Decimal("100000.00"))
        self.assertEqual(result["line_discount_total"], Decimal("10000.00"))
        self.assertEqual(result["subtotal_net"], Decimal("90000.00"))
        self.assertEqual(result["tax_total"], Decimal("17100.00"))
        self.assertEqual(result["total"], Decimal("107100.00"))
        self.assertEqual(result["tax_groups"][0]["taxable_base"], Decimal("90000.00"))

    def test_user_example_mixed_rates_and_excluded(self):
        result = compute_document(
            [
                line("2", "50000", 19, "percent", "10"),
                line("1", "30000", 5),
                {**line("1", "20000", 0, behavior="excluded"), "taxes": []},
            ]
        )
        self.assertEqual(result["subtotal_gross"], Decimal("150000.00"))
        self.assertEqual(result["line_discount_total"], Decimal("10000.00"))
        self.assertEqual(result["subtotal_net"], Decimal("140000.00"))
        self.assertEqual(result["tax_total"], Decimal("18600.00"))
        self.assertEqual(result["total"], Decimal("158600.00"))
        self.assertEqual(result["tax_exclusive_amount"], Decimal("120000.00"))
        self.assertEqual(result["tax_inclusive_amount"], Decimal("158600.00"))
        rates = sorted(group["rate"] for group in result["tax_groups"])
        self.assertEqual(rates, [Decimal("5.0000"), Decimal("19.0000")])

    def test_tax_exclusive_is_not_line_sum_with_excluded_items(self):
        result = compute_document(
            [line("1", "100000", 19), {**line("1", "50000", 0, behavior="excluded"), "taxes": []}]
        )
        self.assertEqual(result["subtotal_net"], Decimal("150000.00"))
        self.assertEqual(result["tax_exclusive_amount"], Decimal("100000.00"))
        self.assertEqual(result["total"], Decimal("169000.00"))

    def test_price_including_tax_is_not_charged_twice(self):
        result = compute_document([line("1", "119000", 19, includes=True)])
        self.assertEqual(result["subtotal_net"], Decimal("100000.00"))
        self.assertEqual(result["tax_total"], Decimal("19000.00"))
        self.assertEqual(result["total"], Decimal("119000.00"))
        self.assertEqual(result["lines"][0]["net_unit_price"], Decimal("100000.0000"))

    def test_global_discount_distributes_exactly(self):
        result = compute_document(
            [line("1", "10000", 0, behavior="excluded"), line("1", "10000", 0, behavior="excluded")],
            {"type": "amount", "value": "1"},
        )
        shares = [item["global_discount_amount"] for item in result["lines"]]
        self.assertEqual(sum(shares), Decimal("1.00"))
        self.assertEqual(result["global_discount_total"], Decimal("1.00"))
        self.assertEqual(result["subtotal_net"], Decimal("19999.00"))
        self.assertEqual(result["total"], Decimal("19999.00"))

    def test_percent_global_discount_uses_half_up(self):
        result = compute_document(
            [line("1", "10000", 0, behavior="excluded"), line("1", "5000", 0, behavior="excluded")],
            {"type": "percent", "value": "10"},
        )
        self.assertEqual(result["global_discount_total"], Decimal("1500.00"))
        self.assertEqual(result["subtotal_net"], Decimal("13500.00"))

    def test_rounding_is_half_up_at_cents(self):
        result = compute_document([line("1", "0.05", 19)])
        self.assertEqual(result["subtotal_net"], Decimal("0.05"))
        self.assertEqual(result["tax_total"], Decimal("0.01"))
        self.assertEqual(result["total"], Decimal("0.06"))

    def test_fixed_tax_uses_quantity(self):
        item = line("2", "1000", 0)
        item["taxes"] = [{"tax_id": "18", "code": "18", "name": "Bolsas", "rate": "0", "fixed_amount": "500"}]
        result = compute_document([item])
        self.assertEqual(result["subtotal_net"], Decimal("2000.00"))
        self.assertEqual(result["tax_total"], Decimal("1000.00"))
        self.assertEqual(result["total"], Decimal("3000.00"))
        self.assertEqual(result["tax_groups"][0]["taxable_base"], Decimal("0.00"))

    def test_rejects_discount_above_base(self):
        with self.assertRaises(MoneyError):
            compute_document([line("1", "1000", 19, "amount", "1001")])

    def test_matias_adapter_uses_verified_contract(self):
        result = compute_document([line("2", "50000", 19, "percent", "10")])
        payload = build_matias_money(
            result,
            [{"product_name": "Camiseta", "variant_sku": "CAM-N", "unit_code": "1093", "description": "Camiseta"}],
        )
        item = payload["lines"][0]
        self.assertEqual(item["line_extension_amount"], "90000.00")
        self.assertEqual(item["allowance_charges"][0]["amount"], "10000.00")
        self.assertEqual(item["allowance_charges"][0]["base_amount"], "100000.00")
        self.assertEqual(item["allowance_charges"][0]["charge_indicator"], False)
        self.assertEqual(item["tax_totals"][0]["taxable_amount"], "90000.00")
        self.assertEqual(payload["legal_monetary_totals"]["line_extension_amount"], "90000.00")
        self.assertEqual(payload["legal_monetary_totals"]["tax_exclusive_amount"], "90000.00")
        self.assertEqual(payload["legal_monetary_totals"]["payable_amount"], "107100.00")
