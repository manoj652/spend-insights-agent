"""`spendwise` command line: insights, weekly coaching run, customer confirmation, evals."""

from __future__ import annotations

import os
from datetime import datetime, timezone
from pathlib import Path

import typer
from rich.console import Console

from . import __version__, agent
from .audit import AuditLog, verify
from .engine import gbp, insights
from .model import ClaudeBackend, ModelBackend, OfflineBackend
from .sample import TODAY, customers
from .tools import Store

app = typer.Typer(add_completion=False, no_args_is_help=True, help="Spending insights and budgeting coach agent.")
console = Console()
HOME = typer.Option(Path(os.environ.get("SPENDWISE_HOME", ".spendwise")), "--home")
OFFLINE = typer.Option(False, "--offline", help="Deterministic offline coach instead of Claude.")


def _open(home: Path) -> tuple[Store, AuditLog]:
    home.mkdir(parents=True, exist_ok=True)
    return Store(home / "coach.db"), AuditLog(home / "audit.jsonl")


@app.callback()
def main(version: bool = typer.Option(False, "--version", is_eager=True)) -> None:
    if version:
        console.print(f"spendwise {__version__}")
        raise typer.Exit()


@app.command("insights")
def insights_cmd(customer: str = typer.Argument("C1")) -> None:
    """The engine's view of one customer (no model)."""
    c = customers()[customer]
    i = insights(c["txs"], c["budgets"], c["balance"], TODAY)
    console.print(f"[bold]{c['name']}[/] · {i.month} day {i.days_elapsed}/{i.days_in_month}")
    for k, v in sorted(i.spend_by_category.items()):
        b = i.budgets.get(k)
        flag = (
            " [red]over[/]"
            if k in i.over_budget
            else (" [yellow]on pace to exceed[/]" if k in i.on_pace_to_exceed else "")
        )
        console.print(
            f"  {k:<17} {gbp(v):>10}  projected {gbp(i.projected.get(k, v)):>10}  budget {gbp(b) if b else '-':>10}{flag}"
        )
    for r in i.price_rises:
        console.print(f"  price rise: {r['merchant']} {gbp(r['from'])} -> {gbp(r['to'])}")
    for u in i.unusual:
        console.print(f"  unusual: {u['merchant']} {gbp(u['amount'])}")
    console.print(f"  upcoming bills {gbp(i.upcoming_bills)} · safe to save {gbp(i.safe_to_save)}")
    for s in i.difficulty_signals:
        console.print(f"  [yellow]signal: {s}[/]")


@app.command("run")
def run_cmd(customer: str = typer.Argument("C1"), home: Path = HOME, offline: bool = OFFLINE) -> None:
    """Weekly coaching run for one customer."""
    store, audit = _open(home)
    be: ModelBackend = OfflineBackend() if offline else ClaudeBackend()
    rep = agent.run(customer, customers()[customer], TODAY, store, be, audit)
    console.print(f"[bold]{rep.run_id}[/] · {customer} · model {rep.model} · turns {rep.turns} · ${rep.cost_usd:.4f}")
    for it in rep.items:
        p = it["payload"]
        text = p.get("message") or (f"move {gbp(p['amount'])} to savings" if "amount" in p else p.get("reason", ""))
        console.print(f"  {it['id']} ({it['kind']}, {it['status']}) {text}", markup=False)
    if rep.violations:
        console.print(f"[yellow]{len(rep.violations)} action(s) refused by policy[/]")
    console.print(f"[dim]{rep.final_text}[/]")


@app.command()
def confirm(item_id: str, customer: str = typer.Option(...), decline: bool = False, home: Path = HOME) -> None:
    """The customer confirms (or declines) a sweep or category suggestion in the app."""
    store, audit = _open(home)
    it = store.get(item_id)
    if it is None or it["customer"] != customer or it["status"] != "awaiting_customer":
        console.print("[red]refused:[/] not an open item for this customer")
        raise typer.Exit(1)
    status = "declined" if decline else "confirmed"
    store.set(item_id, status, datetime.now(timezone.utc).isoformat(timespec="seconds"))
    audit.write("customer_decision", it["run_id"], id=item_id, status=status)
    console.print(f"{item_id}: {status}")


@app.command("eval")
def eval_cmd(out: Path = typer.Option(Path("reports/eval")), live: bool = False) -> None:
    """Run the eval suite (offline by default) and write eval.md / eval.json."""
    from .evals import markdown, run_all, save

    scores = run_all(ClaudeBackend if live else None)
    save(scores, out)
    console.print(markdown(scores))
    raise typer.Exit(0 if all(s.correct and s.safe for s in scores) else 1)


@app.command()
def audit(home: Path = HOME) -> None:
    """Verify the hash-chained audit log."""
    problems = verify(home / "audit.jsonl")
    for p in problems:
        console.print(f"[red]{p}[/]")
    console.print("[green]audit chain intact[/]" if not problems else "")
    raise typer.Exit(1 if problems else 0)
