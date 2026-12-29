from decimal import Decimal, ROUND_HALF_UP

CENT = Decimal("0.01")
FX_SCALE = Decimal("0.00000001")


def quantize_money(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def quantize_fx(rate: Decimal) -> Decimal:
    return rate.quantize(FX_SCALE, rounding=ROUND_HALF_UP)


def convert_to_base(amount_orig: Decimal, fx_rate_to_base: Decimal) -> Decimal:
    if amount_orig < Decimal("0.00"):
        raise ValueError("Expense amount cannot be negative.")
    if fx_rate_to_base <= Decimal("0.00"):
        raise ValueError("FX rate must be greater than zero.")
    return quantize_money(amount_orig * fx_rate_to_base)