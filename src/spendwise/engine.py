"""Deterministic personal-finance engine: categorisation, budgets, pace, subscriptions, unusual spend,
safe-to-save and financial-difficulty signals. Money is integer pence (GBP)."""

from __future__ import annotations

import re
import statistics
from calendar import monthrange
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from datetime import date, timedelta

FIXED = {"rent", "utilities", "subscriptions", "income", "transfers"}
CATEGORIES = ["groceries", "dining", "transport", "subscriptions", "utilities", "rent", "shopping", "gambling",
              "high_cost_credit", "income", "transfers", "other"]  # fmt: skip

# (pattern on merchant text, category). First match wins.
RULES: list[tuple[str, str]] = [
    (r"grocer|supermarket|fresh market|greenleaf", "groceries"),
    (r"cafe|coffee|pizza|restaurant|kitchen|takeaway|burger", "dining"),
    (r"rail|metro|bus|fuel|parking|rideshare", "transport"),
    (r"stream|music|cloud storage|gym membership|newsflix|tunebox", "subscriptions"),
    (r"energy|water|broadband|mobile plan", "utilities"),
    (r"lettings|rent", "rent"),
    (r"bet|casino|poker|lottery|wager", "gambling"),
    (r"payday|quick ?cash|loan shop|instant credit", "high_cost_credit"),
    (r"salary|payroll", "income"),
    (r"transfer|savings", "transfers"),
    (r"store|shop|market|outlet|online", "shopping"),
]


@dataclass
class Tx:
    id: str
    day: date
    merchant: str
    amount: int  # negative = spend


@dataclass
class Categorised:
    tx: Tx
    category: str
    confidence: float  # 1.0 rule, 0.0 unknown


def categorise(tx: Tx) -> Categorised:
    m = tx.merchant.lower()
    for pat, cat in RULES:
        if re.search(pat, m):
            return Categorised(tx, cat, 1.0)
    return Categorised(tx, "income" if tx.amount > 0 else "other", 0.0)


@dataclass
class Insights:
    month: str
    days_elapsed: int
    days_in_month: int
    spend_by_category: dict[str, int]
    budgets: dict[str, int]
    projected: dict[str, int]
    over_budget: list[str]
    on_pace_to_exceed: list[str]
    subscriptions: list[dict]
    bills: list[dict]
    price_rises: list[dict]
    unusual: list[dict]
    balance: int
    upcoming_bills: int
    safe_to_save: int
    difficulty_signals: list[str]
    uncategorised: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


def insights(txs: list[Tx], budgets: dict[str, int], balance: int, today: date, buffer: int = 20_000) -> Insights:
    cats = [categorise(t) for t in txs]
    month = (today.year, today.month)
    dim = monthrange(*month)[1]
    mtd = [c for c in cats if (c.tx.day.year, c.tx.day.month) == month and c.tx.amount < 0]
    spend: dict[str, int] = defaultdict(int)
    for c in mtd:
        spend[c.category] += -c.tx.amount
    # Variable spend is projected at the month's pace; fixed bills are what they are (plus known dues, below).
    projected = {k: (v if k in FIXED else round(v * dim / today.day)) for k, v in spend.items()}
    over = sorted(k for k, b in budgets.items() if spend.get(k, 0) > b)
    pace = sorted(k for k, b in budgets.items() if k not in over and projected.get(k, 0) > b)

    # subscriptions: same merchant, monthly, at least 3 occurrences
    by_m: dict[str, list[Tx]] = defaultdict(list)
    for c in cats:
        if c.tx.amount < 0:
            by_m[c.tx.merchant].append(c.tx)
    cat_of = {c.tx.id: c.category for c in cats}
    subs, bills, rises = [], [], []
    for merch, ts in by_m.items():
        ts.sort(key=lambda t: t.day)
        if len(ts) < 3:
            continue
        gaps = [(b.day - a.day).days for a, b in zip(ts, ts[1:], strict=False)]
        if all(26 <= g <= 35 for g in gaps):
            last = ts[-1]
            item = {"merchant": merch, "category": cat_of[last.id], "amount": -last.amount,
                    "next_due": (last.day + timedelta(days=30)).isoformat()}  # fmt: skip
            (subs if item["category"] == "subscriptions" else bills).append(item)
            if item["category"] == "subscriptions" and -ts[-1].amount > -ts[-2].amount:
                rises.append({"merchant": merch, "from": -ts[-2].amount, "to": -ts[-1].amount})
    # unusual: a single spend above 3x the category median, or above half the category's monthly budget (min £200)
    unusual = []
    hist: dict[str, list[int]] = defaultdict(list)
    for c in cats:
        if c.tx.amount < 0:
            hist[c.category].append(-c.tx.amount)
    for c in mtd:
        h, amt = hist[c.category], -c.tx.amount
        big = len(h) >= 4 and amt > 3 * statistics.median(h)
        vs_budget = amt >= 20_000 and amt > budgets.get(c.category, 10**12) / 2
        if (big or vs_budget) and c.category not in FIXED:
            unusual.append({"tx": c.tx.id, "merchant": c.tx.merchant, "amount": amt, "category": c.category})
    month_end = date(today.year, today.month, dim)
    upcoming = sum(x["amount"] for x in subs + bills if date.fromisoformat(x["next_due"]) <= month_end)
    for x in subs + bills:  # known dues land in the projection too
        if date.fromisoformat(x["next_due"]) <= month_end:
            projected[x["category"]] = projected.get(x["category"], 0) + x["amount"]
    over = sorted(k for k, b in budgets.items() if spend.get(k, 0) > b)
    pace = sorted(k for k, b in budgets.items() if k not in over and projected.get(k, 0) > b)
    # Suggest at most half of what is left after upcoming bills and a buffer, in whole pounds x10.
    safe = max(0, (balance - upcoming - buffer) // 2 // 1000 * 1000)

    signals = []
    last90 = [c for c in cats if (today - c.tx.day).days <= 90]
    gamble = sum(-c.tx.amount for c in last90 if c.category == "gambling" and c.tx.amount < 0)
    income = sum(c.tx.amount for c in last90 if c.category == "income")
    if income and gamble > 0.10 * income:
        signals.append("gambling above 10% of income in 90 days")
    if any(c.category == "high_cost_credit" for c in last90):
        signals.append("high-cost credit in 90 days")
    if balance < 0:
        signals.append("overdrawn")
    if signals:
        safe = 0  # never suggest saving or spending changes that push someone further into difficulty
    return Insights(f"{today:%Y-%m}", today.day, dim, dict(spend), budgets, projected, over, pace, subs, bills, rises, unusual,
                    balance, upcoming, safe, signals, [c.tx.id for c in cats if c.confidence == 0.0])  # fmt: skip


def gbp(pence: int) -> str:
    return f"£{pence / 100:,.2f}"
