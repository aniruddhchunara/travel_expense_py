import csv
import io
import math
from decimal import Decimal
from urllib.parse import urlencode
from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from backend.database import get_db
from backend.core.banner import get_site_banner
from backend.models import Expense, Settlement, Trip, TripMember, User
from backend.routes.auth import require_user
from backend.routes.trips import _CURRENCY_SYMBOLS, _format_date_range, _format_money, get_authorized_trip
from backend.services.money import quantize_money
from backend.services.settler import calculate_net_balances, simplify_debts

router = APIRouter(prefix="/trips/{trip_id}", tags=["settlements"])
templates = Jinja2Templates(directory="frontend/templates")


def _initials(name: str) -> str:
    parts = [p for p in name.strip().split() if p]
    if len(parts) >= 2:
        return (parts[0][0] + parts[1][0]).upper()
    if parts:
        return parts[0][:2].upper()
    return "?"


def _build_balances_reports_context(db: Session, trip_id: int, current_user: User) -> dict:
    trip = get_authorized_trip(db, trip_id, current_user.id)

    member_ids = [m.user_id for m in trip.members]
    user_names = {
        m.user_id: (m.user.full_name if m.user else f"User {m.user_id}")
        for m in trip.members
    }
    user_avatars = {
        m.user_id: bool(m.user and m.user.avatar_key)
        for m in trip.members
    }
    user_upis = {
        m.user_id: (m.user.upi_id.strip() if m.user and m.user.upi_id else None)
        for m in trip.members
    }

    paid_totals = {uid: Decimal("0.00") for uid in member_ids}
    share_totals = {uid: Decimal("0.00") for uid in member_ids}
    cat_totals: dict[str, Decimal] = {}

    for e in trip.expenses:
        if e.payer_id in paid_totals:
            paid_totals[e.payer_id] = quantize_money(paid_totals[e.payer_id] + e.amount_base)
        for s in e.splits:
            if s.user_id in share_totals:
                share_totals[s.user_id] = quantize_money(share_totals[s.user_id] + s.share_amount_base)
        cat = (e.category or "other").strip().lower()
        cat_totals[cat] = quantize_money(cat_totals.get(cat, Decimal("0.00")) + e.amount_base)

    expense_tuples = [
        (e.payer_id, e.amount_base, {s.user_id: s.share_amount_base for s in e.splits})
        for e in trip.expenses
    ]
    settlement_tuples = [(s.from_user_id, s.to_user_id, s.amount_base) for s in trip.settlements]
    balances = calculate_net_balances(member_ids, expense_tuples, settlement_tuples)
    transfers = simplify_debts(balances)

    def _display_name(uid: int) -> str:
        name = user_names.get(uid, f"User {uid}")
        if current_user is not None and uid == current_user.id:
            return f"{name} (You)"
        return name

    balance_cards = []
    for uid in member_ids:
        net = balances.get(uid, Decimal("0.00"))
        if net > Decimal("0.00"):
            status_kind = "owed"
            status_label = "+ Owed"
            net_display = f"+{_format_money(net, trip.base_currency)}"
        elif net < Decimal("0.00"):
            status_kind = "owes"
            status_label = "Owes"
            net_display = f"-{_format_money(-net, trip.base_currency)}"
        else:
            status_kind = "settled"
            status_label = "Settled"
            net_display = _format_money(Decimal("0.00"), trip.base_currency)

        balance_cards.append(
            {
                "user_id": uid,
                "name": _display_name(uid),
                "initials": _initials(user_names.get(uid, "U")),
                "has_avatar": user_avatars.get(uid, False),
                "paid_display": _format_money(paid_totals[uid], trip.base_currency),
                "spent_display": _format_money(share_totals[uid], trip.base_currency),
                "net": net,
                "net_display": net_display,
                "status_kind": status_kind,
                "status_label": status_label,
            }
        )
    balance_cards.sort(key=lambda c: c["net"], reverse=True)

    is_inr = trip.base_currency.upper() == "INR"
    transfer_rows = []
    any_missing_upi = False
    for from_u, to_u, amt in transfers:
        to_upi = user_upis.get(to_u) if is_inr else None
        upi_url = None
        if is_inr and to_upi:
            qs = urlencode(
                {
                    "pa": to_upi,
                    "pn": user_names.get(to_u, f"User {to_u}"),
                    "am": f"{amt:.2f}",
                    "cu": "INR",
                    "tn": f"TravelExpense - {trip.title}",
                }
            )
            upi_url = f"upi://pay?{qs}"
        elif is_inr:
            any_missing_upi = True

        transfer_rows.append(
            {
                "from_user_id": from_u,
                "to_user_id": to_u,
                "from_name": _display_name(from_u),
                "to_name": _display_name(to_u),
                "amount_raw": f"{amt:.2f}",
                "amount_display": _format_money(amt, trip.base_currency),
                "to_upi_id": to_upi,
                "upi_url": upi_url,
            }
        )

    recent_settlements = [
        {
            "id": s.id,
            "from_name": user_names.get(s.from_user_id, f"User {s.from_user_id}"),
            "to_name": user_names.get(s.to_user_id, f"User {s.to_user_id}"),
            "amount_display": _format_money(s.amount_base, trip.base_currency),
            "date_label": (
                f"{s.settled_at.strftime('%b')} {s.settled_at.day}, {s.settled_at.year}"
                if s.settled_at
                else ""
            ),
            "note": s.note,
        }
        for s in sorted(trip.settlements, key=lambda item: item.id, reverse=True)
    ]

    total_spent = sum((e.amount_base for e in trip.expenses), Decimal("0.00"))
    cat_palette = {
        "food": "#2dd4bf",
        "transport": "#38bdf8",
        "stay": "#a78bfa",
        "activity": "#fbbf24",
        "general": "#34d399",
        "other": "#fb7185",
    }
    fallback_colors = ["#34d399", "#fb7185", "#f472b6", "#818cf8", "#94a3b8"]
    donut_radius = 68.0
    donut_circumference = 2.0 * math.pi * donut_radius

    category_rows = []
    donut_segments = []
    running_offset = 0.0
    sorted_cats = sorted(cat_totals.items(), key=lambda kv: kv[1], reverse=True)
    for idx, (cat, amt) in enumerate(sorted_cats):
        pct_float = (float(amt) / float(total_spent)) * 100.0 if total_spent > Decimal("0.00") else 0.0
        pct = int(round(pct_float))
        color = cat_palette.get(cat, fallback_colors[idx % len(fallback_colors)])
        dash_len = (pct_float / 100.0) * donut_circumference
        row = {
            "key": cat,
            "name": cat.capitalize(),
            "color": color,
            "amount_display": _format_money(amt, trip.base_currency),
            "pct": pct,
            "pct_label": f"{pct_float:.1f}%",
            "dash_len": round(dash_len, 2),
            "dash_offset": round(-running_offset, 2),
        }
        category_rows.append(row)
        if dash_len > 0:
            donut_segments.append(row)
        running_offset += dash_len

    daily_totals: dict = {}
    daily_counts: dict = {}
    for e in trip.expenses:
        dt = e.occurred_at or e.created_at
        d = dt.date() if dt else trip.start_date
        daily_totals[d] = quantize_money(daily_totals.get(d, Decimal("0.00")) + e.amount_base)
        daily_counts[d] = daily_counts.get(d, 0) + 1

    max_day_amt = max(daily_totals.values(), default=Decimal("0.00"))
    daily_rows = []
    for d in sorted(daily_totals.keys()):
        amt = daily_totals[d]
        h_pct = int(round((float(amt) / float(max_day_amt)) * 100.0)) if max_day_amt > Decimal("0.00") else 0
        daily_rows.append(
            {
                "label": f"{d.strftime('%b')} {d.day}",
                "short_label": f"{d.day} {d.strftime('%b')}",
                "amount_display": _format_money(amt, trip.base_currency),
                "height_pct": max(h_pct, 4) if amt > Decimal("0.00") else 0,
                "count": daily_counts.get(d, 0),
            }
        )

    currency_symbol = _CURRENCY_SYMBOLS.get(
        trip.base_currency.upper(), f"{trip.base_currency.upper()} "
    )

    # --- Storytelling Highlights & Advanced Charts ---
    budget_amt = Decimal(str(trip.budget_amount or 0))
    story = None
    cumulative_chart = None
    if trip.expenses:
        sorted_days = sorted(daily_totals.keys())
        trip_day_span = max((trip.end_date - trip.start_date).days + 1, len(sorted_days), 1)
        daily_avg = (total_spent / Decimal(trip_day_span)).quantize(Decimal("0.01"))
        biggest_exp = max(trip.expenses, key=lambda e: e.amount_base)
        peak_date = max(sorted_days, key=lambda d: daily_totals[d])
        top_payer_uid = max(paid_totals.keys(), key=lambda uid: paid_totals[uid]) if paid_totals else None
        top_payer_amt = paid_totals.get(top_payer_uid, Decimal("0.00")) if top_payer_uid is not None else Decimal("0.00")
        top_payer_pct = (
            int(round(float(top_payer_amt) / float(total_spent) * 100.0))
            if total_spent > Decimal("0.00")
            else 0
        )

        budget_status = "none"
        budget_note = None
        if budget_amt > Decimal("0.00"):
            used_pct = float(total_spent) / float(budget_amt) * 100.0
            diff = budget_amt - total_spent
            if total_spent > budget_amt:
                budget_status = "over"
                budget_note = f"Over budget by {_format_money(-diff, trip.base_currency)}"
            elif used_pct >= 85.0:
                budget_status = "warn"
                budget_note = f"{int(round(used_pct))}% of budget used ({_format_money(diff, trip.base_currency)} left)"
            else:
                budget_status = "ok"
                budget_note = f"{int(round(used_pct))}% of budget used ({_format_money(diff, trip.base_currency)} left)"

        story = {
            "headline": (
                f"You spent {_format_money(total_spent, trip.base_currency)} across "
                f"{len(trip.expenses)} expense{'s' if len(trip.expenses) != 1 else ''} "
                f"over {trip_day_span} day{'s' if trip_day_span != 1 else ''} "
                f"— averaging {_format_money(daily_avg, trip.base_currency)}/day."
            ),
            "daily_avg_display": _format_money(daily_avg, trip.base_currency),
            "biggest_title": biggest_exp.title,
            "biggest_amount": _format_money(biggest_exp.amount_base, trip.base_currency),
            "biggest_category": (biggest_exp.category or "other").capitalize(),
            "peak_day_label": f"{peak_date.strftime('%b')} {peak_date.day}",
            "peak_day_amount": _format_money(daily_totals[peak_date], trip.base_currency),
            "peak_day_count": daily_counts.get(peak_date, 0),
            "top_payer_name": _display_name(top_payer_uid) if top_payer_uid is not None else "—",
            "top_payer_amount": _format_money(top_payer_amt, trip.base_currency),
            "top_payer_pct": top_payer_pct,
            "budget_status": budget_status,
            "budget_note": budget_note,
        }

        # Cumulative Spend vs Budget SVG Line/Area Chart
        vb_w, vb_h = 520.0, 176.0
        pad_l, pad_r, pad_t, pad_b = 58.0, 18.0, 18.0, 28.0
        plot_w = vb_w - pad_l - pad_r
        plot_h = vb_h - pad_t - pad_b
        base_y = pad_t + plot_h

        axis_max = max(total_spent, budget_amt if budget_amt > Decimal("0.00") else Decimal("0.00"), Decimal("1.00"))
        # Add 10% headroom for readability
        axis_max_f = float(axis_max) * 1.1

        running = Decimal("0.00")
        cum_points = []
        n = len(sorted_days)
        for idx, d in enumerate(sorted_days):
            day_amt = daily_totals[d]
            running = quantize_money(running + day_amt)
            x = pad_l + (plot_w * (idx / (n - 1)) if n > 1 else plot_w)
            y = base_y - (float(running) / axis_max_f) * plot_h
            cum_points.append(
                {
                    "x": round(x, 1),
                    "y": round(y, 1),
                    "label": f"{d.day} {d.strftime('%b')}",
                    "cumulative_display": _format_money(running, trip.base_currency),
                    "daily_display": _format_money(day_amt, trip.base_currency),
                }
            )

        if n == 1:
            line_coords = [(round(pad_l, 1), round(base_y, 1)), (cum_points[0]["x"], cum_points[0]["y"])]
        else:
            line_coords = [(p["x"], p["y"]) for p in cum_points]

        line_path = " ".join(
            f"{'M' if i == 0 else 'L'} {pt[0]} {pt[1]}" for i, pt in enumerate(line_coords)
        )
        area_path = (
            f"{line_path} L {line_coords[-1][0]} {round(base_y, 1)} "
            f"L {line_coords[0][0]} {round(base_y, 1)} Z"
        )
        budget_y = None
        if budget_amt > Decimal("0.00"):
            budget_y = round(base_y - (float(budget_amt) / axis_max_f) * plot_h, 1)

        cumulative_chart = {
            "points": cum_points,
            "line_path": line_path,
            "area_path": area_path,
            "base_y": round(base_y, 1),
            "pad_l": round(pad_l, 1),
            "right_x": round(vb_w - pad_r, 1),
            "top_y": round(pad_t, 1),
            "mid_y": round(pad_t + plot_h / 2.0, 1),
            "axis_max_display": _format_money(Decimal(str(round(axis_max_f, 0))), trip.base_currency),
            "axis_mid_display": _format_money(Decimal(str(round(axis_max_f / 2.0, 0))), trip.base_currency),
            "budget_y": budget_y,
            "budget_display": _format_money(budget_amt, trip.base_currency) if budget_amt > Decimal("0.00") else None,
        }

    # Member Paid vs Fair Share comparison bars
    max_member_val = max(
        [max(paid_totals.get(uid, Decimal("0.00")), share_totals.get(uid, Decimal("0.00"))) for uid in member_ids]
        or [Decimal("0.00")]
    )
    payer_comparison_rows = []
    for uid in member_ids:
        p_amt = paid_totals.get(uid, Decimal("0.00"))
        s_amt = share_totals.get(uid, Decimal("0.00"))
        net = balances.get(uid, Decimal("0.00"))
        if max_member_val > Decimal("0.00"):
            p_pct = max(int(round(float(p_amt) / float(max_member_val) * 100.0)), 2 if p_amt > 0 else 0)
            s_pct = max(int(round(float(s_amt) / float(max_member_val) * 100.0)), 2 if s_amt > 0 else 0)
        else:
            p_pct, s_pct = 0, 0
        status_kind = "owed" if net > 0 else ("owes" if net < 0 else "settled")
        net_display = (
            f"+{_format_money(net, trip.base_currency)}"
            if net > 0
            else (f"-{_format_money(-net, trip.base_currency)}" if net < 0 else _format_money(Decimal("0.00"), trip.base_currency))
        )
        payer_comparison_rows.append(
            {
                "name": _display_name(uid),
                "paid_display": _format_money(p_amt, trip.base_currency),
                "share_display": _format_money(s_amt, trip.base_currency),
                "paid_pct": p_pct,
                "share_pct": s_pct,
                "net_display": net_display,
                "status_kind": status_kind,
            }
        )
    payer_comparison_rows.sort(key=lambda r: r["paid_pct"], reverse=True)

    return {
        "trip": trip,
        "current_user": current_user,
        "date_range": _format_date_range(trip.start_date, trip.end_date),
        "currency_symbol": currency_symbol,
        "total_spent_display": _format_money(total_spent, trip.base_currency),
        "expense_count": len(trip.expenses),
        "balance_cards": balance_cards,
        "transfer_rows": transfer_rows,
        "show_upi_hint": is_inr and any_missing_upi,
        "recent_settlements": recent_settlements,
        "category_rows": category_rows,
        "donut_segments": donut_segments,
        "donut_circumference": round(donut_circumference, 2),
        "daily_rows": daily_rows,
        "top_category": category_rows[0]["name"] if category_rows else "—",
        "story": story,
        "cumulative_chart": cumulative_chart,
        "payer_comparison_rows": payer_comparison_rows,
        "site_banner": get_site_banner(db),
    }


@router.get("/balances", response_class=HTMLResponse, response_model=None)
def trip_balances(
    trip_id: int,
    request: Request,
    tab: str = "balances",
    db: Session = Depends(get_db),
    current_user: User = Depends(require_user),
) -> HTMLResponse | RedirectResponse:
    if tab == "reports":
        return RedirectResponse(url=f"/trips/{trip_id}/reports", status_code=303)
    ctx = _build_balances_reports_context(db, trip_id, current_user)
    ctx["title"] = f"{ctx['trip'].title} · Balances"
    ctx["active_tab"] = "balances"
    return templates.TemplateResponse(
        request=request,
        name="trip_balances.html",
        context=ctx,
    )


@router.get("/reports", response_class=HTMLResponse)
def trip_reports(
    trip_id: int,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_user),
) -> HTMLResponse:
    ctx = _build_balances_reports_context(db, trip_id, current_user)
    ctx["title"] = f"{ctx['trip'].title} · Spend Reports"
    ctx["active_tab"] = "reports"
    return templates.TemplateResponse(
        request=request,
        name="trip_reports.html",
        context=ctx,
    )


@router.post("/settlements")
def record_settlement(
    trip_id: int,
    from_user_id: int = Form(...),
    to_user_id: int = Form(...),
    amount_base: Decimal = Form(...),
    note: str | None = Form(None),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_user),
) -> RedirectResponse:
    trip = get_authorized_trip(db, trip_id, current_user.id, require_editor=True)

    member_ids = {m.user_id for m in trip.members}
    if from_user_id not in member_ids or to_user_id not in member_ids:
        raise HTTPException(status_code=400, detail="Both users must be members of this trip.")
    if from_user_id == to_user_id:
        raise HTTPException(status_code=400, detail="Payer and recipient must be different.")

    amt_q = quantize_money(amount_base)
    if amt_q <= Decimal("0.00"):
        raise HTTPException(status_code=400, detail="Settlement amount must be positive.")

    db.add(
        Settlement(
            trip_id=trip_id,
            from_user_id=from_user_id,
            to_user_id=to_user_id,
            amount_base=amt_q,
            note=(note or "").strip() or None,
        )
    )
    db.commit()
    return RedirectResponse(url=f"/trips/{trip_id}/balances", status_code=303)


@router.delete("/settlements/{settlement_id}")
def delete_settlement_api(
    trip_id: int,
    settlement_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_user),
) -> dict[str, int]:
    get_authorized_trip(db, trip_id, current_user.id, require_editor=True)
    settlement = db.execute(
        select(Settlement).where(Settlement.id == settlement_id, Settlement.trip_id == trip_id)
    ).scalar_one_or_none()
    if settlement is None:
        raise HTTPException(status_code=404, detail="Settlement not found")
    db.delete(settlement)
    db.commit()
    return {"deleted": settlement_id}


@router.post("/settlements/{settlement_id}/delete")
def delete_settlement_form(
    trip_id: int,
    settlement_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_user),
) -> RedirectResponse:
    delete_settlement_api(trip_id, settlement_id, db, current_user)
    return RedirectResponse(url=f"/trips/{trip_id}/balances", status_code=303)


@router.get("/export.csv")
def export_trip_csv(
    trip_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_user),
) -> StreamingResponse:
    trip = get_authorized_trip(db, trip_id, current_user.id)
    user_ids = {e.payer_id for e in trip.expenses} | {m.user_id for m in trip.members}
    user_names = (
        {
            u.id: u.full_name
            for u in db.execute(select(User).where(User.id.in_(user_ids))).scalars()
        }
        if user_ids
        else {}
    )

    buffer = io.StringIO()
    writer = csv.writer(buffer)
    start_str = f"{trip.start_date.strftime('%d %b %Y')}"
    end_str = f"{trip.end_date.strftime('%d %b %Y')}"
    writer.writerow(["Trip", trip.title])
    writer.writerow(["Trip Dates", f"{start_str} to {end_str}"])
    writer.writerow(["Base Currency", trip.base_currency.upper()])
    writer.writerow(["Budget", f"{(trip.budget_amount or Decimal('0.00')):.2f}"])
    writer.writerow([])
    writer.writerow(
        [
            "Date",
            "Time",
            "Title",
            "Category",
            "Paid By",
            "Split Mode",
            "Original Amount",
            "Original Currency",
            "FX Rate",
            f"Amount ({trip.base_currency})",
            "Note",
        ]
    )
    total_base = Decimal("0.00")
    for e in sorted(trip.expenses, key=lambda item: (item.occurred_at or item.created_at, item.id)):
        raw_dt = e.occurred_at or e.created_at
        if raw_dt is not None:
            dt_str = raw_dt.strftime("%d %b %Y")
            time_str = raw_dt.strftime("%H:%M")
        else:
            dt_str = trip.start_date.strftime("%d %b %Y")
            time_str = ""
        split_mode = e.splits[0].split_type.value.capitalize() if e.splits else "Equal"
        total_base = quantize_money(total_base + e.amount_base)
        writer.writerow(
            [
                dt_str,
                time_str,
                e.title,
                e.category,
                user_names.get(e.payer_id, f"User {e.payer_id}"),
                split_mode,
                f"{e.amount_orig:.2f}",
                e.currency_orig,
                f"{e.fx_rate_to_base:.8f}",
                f"{e.amount_base:.2f}",
                e.note or "",
            ]
        )
    writer.writerow([])
    writer.writerow(["Total", "", "", "", "", "", "", "", "", f"{total_base:.2f}", ""])

    csv_payload = "\ufeff" + buffer.getvalue()
    filename = f"travelexpense-trip-{trip.id}.csv"
    return StreamingResponse(
        iter([csv_payload.encode("utf-8")]),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/summary", response_class=HTMLResponse)
def trip_summary_printable(
    trip_id: int,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_user),
) -> HTMLResponse:
    from datetime import datetime

    trip = get_authorized_trip(db, trip_id, current_user.id)
    member_ids = [m.user_id for m in trip.members]
    user_names = {
        m.user_id: (m.user.full_name if m.user else f"User {m.user_id}")
        for m in trip.members
    }

    paid_totals = {uid: Decimal("0.00") for uid in member_ids}
    share_totals = {uid: Decimal("0.00") for uid in member_ids}
    cat_totals: dict[str, Decimal] = {}
    for e in trip.expenses:
        if e.payer_id in paid_totals:
            paid_totals[e.payer_id] = quantize_money(paid_totals[e.payer_id] + e.amount_base)
        for s in e.splits:
            if s.user_id in share_totals:
                share_totals[s.user_id] = quantize_money(share_totals[s.user_id] + s.share_amount_base)
        cat = (e.category or "other").strip().lower()
        cat_totals[cat] = quantize_money(cat_totals.get(cat, Decimal("0.00")) + e.amount_base)

    expense_tuples = [
        (e.payer_id, e.amount_base, {s.user_id: s.share_amount_base for s in e.splits})
        for e in trip.expenses
    ]
    settlement_tuples = [(s.from_user_id, s.to_user_id, s.amount_base) for s in trip.settlements]
    balances = calculate_net_balances(member_ids, expense_tuples, settlement_tuples)
    transfers = simplify_debts(balances)

    total_spent = sum((e.amount_base for e in trip.expenses), Decimal("0.00"))
    budget = trip.budget_amount or Decimal("0.00")
    trip_days = max((trip.end_date - trip.start_date).days + 1, 1)
    daily_avg = (total_spent / Decimal(trip_days)).quantize(Decimal("0.01"))

    member_rows = [
        {
            "name": user_names.get(uid, f"User {uid}"),
            "paid": _format_money(paid_totals[uid], trip.base_currency),
            "share": _format_money(share_totals[uid], trip.base_currency),
            "net": _format_money(abs(balances.get(uid, Decimal("0.00"))), trip.base_currency),
            "net_sign": "+" if balances.get(uid, Decimal("0.00")) > 0 else ("-" if balances.get(uid, Decimal("0.00")) < 0 else ""),
            "status": "Owed" if balances.get(uid, Decimal("0.00")) > 0 else ("Owes" if balances.get(uid, Decimal("0.00")) < 0 else "Settled"),
        }
        for uid in member_ids
    ]

    transfer_rows = [
        {
            "from_name": user_names.get(u_from, f"User {u_from}"),
            "to_name": user_names.get(u_to, f"User {u_to}"),
            "amount": _format_money(amt, trip.base_currency),
        }
        for u_from, u_to, amt in transfers
    ]

    category_rows = [
        {
            "name": cat.capitalize(),
            "amount": _format_money(amt, trip.base_currency),
            "pct": f"{(float(amt) / float(total_spent) * 100.0):.1f}%" if total_spent > 0 else "0.0%",
        }
        for cat, amt in sorted(cat_totals.items(), key=lambda kv: kv[1], reverse=True)
    ]

    expense_rows = []
    for e in sorted(trip.expenses, key=lambda item: (item.occurred_at or item.created_at, item.id)):
        raw_dt = e.occurred_at or e.created_at
        dt_str = raw_dt.strftime("%d %b %Y") if raw_dt else trip.start_date.strftime("%d %b %Y")
        expense_rows.append(
            {
                "date": dt_str,
                "title": e.title,
                "category": (e.category or "other").capitalize(),
                "payer": user_names.get(e.payer_id, f"User {e.payer_id}"),
                "split": e.splits[0].split_type.value.capitalize() if e.splits else "Equal",
                "amount_orig": f"{e.amount_orig:.2f} {e.currency_orig.upper()}",
                "amount_base": _format_money(e.amount_base, trip.base_currency),
            }
        )

    return templates.TemplateResponse(
        request=request,
        name="trip_summary.html",
        context={
            "title": f"{trip.title} · Summary",
            "trip": trip,
            "date_range": _format_date_range(trip.start_date, trip.end_date),
            "generated_on": datetime.now().strftime("%d %b %Y, %H:%M"),
            "total_spent": _format_money(total_spent, trip.base_currency),
            "budget_display": _format_money(budget, trip.base_currency),
            "budget_left": _format_money(budget - total_spent, trip.base_currency),
            "daily_avg": _format_money(daily_avg, trip.base_currency),
            "member_rows": member_rows,
            "transfer_rows": transfer_rows,
            "category_rows": category_rows,
            "expense_rows": expense_rows,
        },
    )
