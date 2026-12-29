from decimal import Decimal
from backend.services.money import quantize_money


def calculate_net_balances(
    member_ids: list[int],
    expenses: list[tuple[int, Decimal, dict[int, Decimal]]],
    settlements: list[tuple[int, int, Decimal]],
) -> dict[int, Decimal]:
    """
    expenses: [(payer_id, amount_base, {user_id: share_amount_base})]
    settlements: [(from_user_id, to_user_id, amount_base)]
    Returns positive for owed money (creditor), negative for owes money (debtor).
    """
    balances = {uid: Decimal("0.00") for uid in member_ids}

    def _require_member(uid: int) -> None:
        if uid not in balances:
            raise ValueError(f"User {uid} is not a member of this trip.")

    for payer_id, amount_base, splits in expenses:
        _require_member(payer_id)
        balances[payer_id] = quantize_money(balances[payer_id] + amount_base)
        for uid, share in splits.items():
            _require_member(uid)
            balances[uid] = quantize_money(balances[uid] - share)

    for from_uid, to_uid, amount_base in settlements:
        _require_member(from_uid)
        _require_member(to_uid)
        balances[from_uid] = quantize_money(balances[from_uid] + amount_base)
        balances[to_uid] = quantize_money(balances[to_uid] - amount_base)

    return balances


def simplify_debts(net_balances: dict[int, Decimal]) -> list[tuple[int, int, Decimal]]:
    total_balance = quantize_money(sum(net_balances.values(), Decimal("0.00")))
    if total_balance != Decimal("0.00"):
        raise ValueError(f"Net balances must sum to 0.00 (got {total_balance}).")

    debtors = [[uid, -bal] for uid, bal in net_balances.items() if bal < Decimal("0.00")]
    creditors = [[uid, bal] for uid, bal in net_balances.items() if bal > Decimal("0.00")]

    debtors.sort(key=lambda item: item[1], reverse=True)
    creditors.sort(key=lambda item: item[1], reverse=True)

    transfers: list[tuple[int, int, Decimal]] = []
    i = j = 0

    while i < len(debtors) and j < len(creditors):
        d_uid, d_amt = debtors[i]
        c_uid, c_amt = creditors[j]
        transfer_amt = quantize_money(min(d_amt, c_amt))

        if transfer_amt > Decimal("0.00"):
            transfers.append((d_uid, c_uid, transfer_amt))

        debtors[i][1] = quantize_money(d_amt - transfer_amt)
        creditors[j][1] = quantize_money(c_amt - transfer_amt)

        if debtors[i][1] == Decimal("0.00"):
            i += 1
        if creditors[j][1] == Decimal("0.00"):
            j += 1

    return transfers