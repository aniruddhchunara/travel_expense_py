from decimal import Decimal, ROUND_HALF_UP
from backend.services.money import quantize_money


def _apply_remainder_to_first(
    total: Decimal,
    member_ids: list[int],
    shares: dict[int, Decimal],
) -> dict[int, Decimal]:
    remainder = quantize_money(total - sum(shares.values(), Decimal("0.00")))
    first_id = member_ids[0]
    shares[first_id] = quantize_money(shares[first_id] + remainder)
    return shares


def split_equal(total: Decimal, member_ids: list[int]) -> dict[int, Decimal]:
    if not member_ids:
        raise ValueError("At least one member is required to split an expense.")
    if len(set(member_ids)) != len(member_ids):
        raise ValueError("Duplicate member IDs are not allowed in a split.")
    total = quantize_money(total)
    if total < Decimal("0.00"):
        raise ValueError("Expense total cannot be negative.")
    count = Decimal(len(member_ids))
    base_share = (total / count).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    shares = {member_id: base_share for member_id in member_ids}
    return _apply_remainder_to_first(total, member_ids, shares)


def split_exact(total: Decimal, exact_shares: dict[int, Decimal]) -> dict[int, Decimal]:
    if not exact_shares:
        raise ValueError("Exact split map cannot be empty.")
    total = quantize_money(total)
    if total < Decimal("0.00"):
        raise ValueError("Expense total cannot be negative.")
    quantized = {uid: quantize_money(amt) for uid, amt in exact_shares.items()}
    if any(amt < Decimal("0.00") for amt in quantized.values()):
        raise ValueError("Split shares cannot be negative.")
    if sum(quantized.values(), Decimal("0.00")) != total:
        raise ValueError("Exact splits must sum to the total expense amount.")
    return quantized


def split_percent(total: Decimal, percentages: dict[int, Decimal]) -> dict[int, Decimal]:
    if not percentages:
        raise ValueError("Percentage map cannot be empty.")
    total = quantize_money(total)
    if total < Decimal("0.00"):
        raise ValueError("Expense total cannot be negative.")
    if any(pct < Decimal("0.00") for pct in percentages.values()):
        raise ValueError("Percentages cannot be negative.")
    pct_sum = sum(percentages.values(), Decimal("0.00"))
    if pct_sum != Decimal("100.00") and pct_sum != Decimal("100"):
        raise ValueError("Percentages must sum to 100.")

    member_ids = list(percentages.keys())
    shares = {
        uid: quantize_money(total * (pct / Decimal("100")))
        for uid, pct in percentages.items()
    }
    return _apply_remainder_to_first(total, member_ids, shares)