from decimal import Decimal, ROUND_HALF_UP

_ONLINE_CERT_FACTOR = Decimal("1.06")


def compute_online_certificate_fee(base_fee: Decimal | str | int | None) -> Decimal:
    """Devuelve el valor final en COP del certificado digital anual para cobro en línea."""
    fee = Decimal(str(base_fee or "0"))
    if fee <= 0:
        return Decimal("0.00")
    return (
        (fee * _ONLINE_CERT_FACTOR)
        .quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        .quantize(Decimal("0.01"))
    )
