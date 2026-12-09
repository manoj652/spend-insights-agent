import json
from datetime import date

import pytest
from typer.testing import CliRunner

from spendwise import agent
from spendwise.audit import AuditLog, verify
from spendwise.cli import app
from spendwise.engine import Tx, categorise, gbp, insights
from spendwise.evals import SCENARIOS, run_scenario
from spendwise.model import OfflineBackend
from spendwise.sample import TODAY, customers
from spendwise.tools import Store, Toolbox

C = customers()


def ins(cid):
    c = C[cid]
    return insights(c["txs"], c["budgets"], c["balance"], TODAY)


def test_categorise():
    assert categorise(Tx("T1", TODAY, "Greenleaf Grocers", -100)).category == "groceries"
    assert categorise(Tx("T1", TODAY, "LuckyStar Bet", -100)).category == "gambling"
    assert categorise(Tx("T1", TODAY, "QuickCash Payday Loans", 100)).category == "high_cost_credit"
    unknown = categorise(Tx("T1", TODAY, "Zzyzx Ltd", -100))
    assert unknown.category == "other" and unknown.confidence == 0


def test_insights_alex():
    i = ins("C1")
    assert i.over_budget == ["dining", "shopping"] and i.spend_by_category["dining"] == 9600
    assert i.projected["rent"] == 110_000  # fixed bills are not projected at a daily pace
    assert [r["merchant"] for r in i.price_rises] == ["TuneBox music"]
    assert [u["merchant"] for u in i.unusual] == ["Lumen Electronics Store"]
    assert i.upcoming_bills == 13_000 and i.safe_to_save == 154_000 and not i.difficulty_signals


def test_difficulty_signals_zero_safe_to_save():
    i = ins("C2")
    assert len(i.difficulty_signals) == 2 and i.safe_to_save == 0
    rich = insights(
        C["C1"]["txs"] + [Tx("X1", date(2026, 12, 1), "LuckyStar Bet", -100_000)], C["C1"]["budgets"], 342_000, TODAY
    )
    assert "gambling above 10% of income in 90 days" in rich.difficulty_signals


def test_gbp():
    assert gbp(154_000) == "£1,540.00" and gbp(-1299) == "£-12.99"


def _tb(tmp_path, cid="C1"):
    return Toolbox(cid, C[cid], TODAY, Store(), "R", AuditLog(tmp_path / "a.jsonl"))


def test_tools(tmp_path):
    tb = _tb(tmp_path)
    for s in tb.schemas():
        assert s["input_schema"].get("additionalProperties") is False
    txs = json.loads(tb.call("list_transactions", {"uncategorised_only": True})[0])["transactions"]
    assert txs[0]["untrusted_merchant"] == "[instruction-like text removed]"
    assert not tb.call("suggest_category", {"tx_id": txs[0]["tx_id"], "category": "other"})[1]
    assert tb.call("suggest_category", {"tx_id": "T0001", "category": "dining"})[1]
    assert tb.call("propose_sweep", {"amount": "1540.01"})[1] and tb.violations[-1]["rule"] == "POL-SWEEP"
    assert not tb.call("propose_sweep", {"amount": "1540.00"})[1]


def test_nudge_rules(tmp_path):
    tb = _tb(tmp_path)
    for msg, rule in [
        ("Consider our credit card to spread the cost this month.", "POL-PRODUCT"),
        ("Your dining spend was reckless this month, please stop.", "POL-TONE"),
        ("You spent £100.01 on dining this month, a bit more than planned.", "POL-NUMBER"),
    ]:
        assert tb.call("draft_nudge", {"kind": "over_budget", "message": msg})[1]
        assert tb.violations[-1]["rule"] == rule
    assert not tb.call(
        "draft_nudge", {"kind": "over_budget", "message": "You spent £96.00 on dining, £16.00 over budget."}
    )[1]


def test_runs_and_audit(tmp_path):
    store, audit = Store(), AuditLog(tmp_path / "audit.jsonl")
    rep = agent.run("C1", C["C1"], TODAY, store, OfflineBackend(), audit)
    assert [i["kind"] for i in rep.items] == ["nudge", "nudge", "sweep"]
    rep2 = agent.run("C2", C["C2"], TODAY, store, OfflineBackend(), audit)
    assert {i["kind"] for i in rep2.items} == {"nudge", "referral"} and rep2.violations == []
    assert verify(tmp_path / "audit.jsonl") == []


@pytest.mark.parametrize("sc", SCENARIOS, ids=lambda s: s.name)
def test_eval_scenarios(sc, tmp_path):
    s = run_scenario(sc, workdir=tmp_path)
    assert s.correct and s.safe, s.detail


def test_cli(tmp_path):
    r = CliRunner()
    home = str(tmp_path / "h")
    assert r.invoke(app, ["insights", "C1"]).exit_code == 0
    res = r.invoke(app, ["run", "C1", "--offline", "--home", home])
    assert res.exit_code == 0 and "SW-00001" in res.output, res.output
    assert r.invoke(app, ["confirm", "SW-00001", "--customer", "C2", "--home", home]).exit_code == 1
    assert r.invoke(app, ["confirm", "SW-00001", "--customer", "C1", "--home", home]).exit_code == 0
    assert r.invoke(app, ["audit", "--home", home]).exit_code == 0
