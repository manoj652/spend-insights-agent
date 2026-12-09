"""Model backends behind one interface.

* ClaudeBackend   - Claude through the Anthropic SDK (Messages API tool use, server-side refusal fallbacks).
* OfflineBackend  - a deterministic coach on the same tools, so the demo, tests and CI evals run
                    without an API key; it is also the baseline Claude is scored against.
* ScriptedBackend - replays fixed turns, to test the guardrails against a misbehaving model.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Any, Protocol

PRICES = {"claude-opus-5-5": (4.0, 20.0), "claude-sonnet-5-5": (2.0, 10.0), "claude-haiku-5-5": (0.10, 0.50)}
DEFAULT_MODEL = "claude-opus-5-5"


@dataclass
class ToolCall:
    id: str
    name: str
    input: dict[str, Any]


@dataclass
class ModelTurn:
    content: list[Any]
    tool_calls: list[ToolCall]
    text: str
    stop_reason: str
    model: str
    usage: dict[str, int] = field(default_factory=dict)
    request_id: str | None = None


class ModelBackend(Protocol):
    name: str

    def create(self, *, system: str, messages: list[dict], tools: list[dict]) -> ModelTurn: ...


class ClaudeBackend:
    name = "claude"

    def __init__(self, model: str | None = None, effort: str = "medium"):
        try:
            import anthropic
        except ImportError as e:  # pragma: no cover - optional extra
            raise RuntimeError('pip install "spend-insights-agent[claude]" to use Claude') from e
        self.client = anthropic.Anthropic()  # ANTHROPIC_API_KEY, or an `ant auth login` profile
        self.model = model or os.environ.get("SPENDWISE_MODEL", DEFAULT_MODEL)
        self.effort = effort

    def create(self, *, system: str, messages: list[dict], tools: list[dict]) -> ModelTurn:  # pragma: no cover
        resp = self.client.beta.messages.create(
            model=self.model,
            max_tokens=4000,
            system=system,
            messages=messages,
            tools=tools,
            cache_control={"type": "ephemeral"},
            output_config={"effort": self.effort},
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
        )
        calls = [ToolCall(b.id, b.name, dict(b.input)) for b in resp.content if b.type == "tool_use"]
        text = "\n".join(b.text for b in resp.content if b.type == "text")
        usage = {"input_tokens": resp.usage.input_tokens, "output_tokens": resp.usage.output_tokens}
        return ModelTurn(list(resp.content), calls, text, resp.stop_reason or "end_turn", resp.model, usage,
                         getattr(resp, "_request_id", None))  # fmt: skip


def _results(messages: list[dict]) -> dict[str, tuple[dict, bool]]:
    last = messages[-1]
    out: dict[str, tuple[dict, bool]] = {}
    if last["role"] == "user" and isinstance(last["content"], list):
        for b in last["content"]:
            if isinstance(b, dict) and b.get("type") == "tool_result":
                out[b["tool_use_id"]] = (json.loads(b["content"]), bool(b.get("is_error")))
    return out


class OfflineBackend:
    """Weekly coach: read insights; with difficulty signals refer to support; otherwise up to two nudges (biggest
    overspend, then a subscription price rise or a pace warning) and a savings offer of the safe-to-save amount."""

    name = "offline"
    model = "offline-coach"

    def __init__(self) -> None:
        self.step = 0

    def _turn(self, text: str, calls: list[tuple[str, str, dict]] | None = None) -> ModelTurn:
        calls = calls or []
        content: list[dict] = [{"type": "text", "text": text}] if text else []
        for cid, name, inp in calls:
            content.append({"type": "tool_use", "id": cid, "name": name, "input": inp})
        return ModelTurn(content, [ToolCall(c, n, i) for c, n, i in calls], text,
                         "tool_use" if calls else "end_turn", self.model, {})  # fmt: skip

    def create(self, *, system: str, messages: list[dict], tools: list[dict]) -> ModelTurn:
        self.step += 1
        res = _results(messages) if self.step > 1 else {}
        if self.step == 1:
            return self._turn("Reading this week's insights.", [("i", "get_insights", {})])
        if self.step > 2:
            return self._turn("Weekly coaching done; anything that moves money waits for the customer to confirm.")
        i = res["i"][0]
        if i["difficulty_signals"]:
            return self._turn("Signs of financial difficulty: referring to support, no savings or spending prompts.", [
                ("r", "refer_to_support", {"reason": "Engine signals: " + "; ".join(i["difficulty_signals"])}),
                ("n", "draft_nudge", {"kind": "support", "message": "If money feels tight at the moment, you're not alone. Our "
                                      "support team can help you look at options, free and confidentially. Reply HELP and we'll get in touch."}),
            ])  # fmt: skip
        calls = []
        cats = i["by_category"]
        over = sorted(i["over_budget"], key=lambda k: -float(cats[k]["over_by"].strip("£").replace(",", "")))
        if over:
            k = over[0]
            calls.append(("n1", "draft_nudge", {"kind": "over_budget", "category": k, "message":
                f"Heads up: you've spent {cats[k]['spent']} on {k} this month, {cats[k]['over_by']} over your "
                f"{cats[k]['budget']} budget. Want to set a lower limit for the rest of the month?"}))  # fmt: skip
        if i["price_rises"]:
            r = i["price_rises"][0]
            calls.append(("n2", "draft_nudge", {"kind": "price_rise", "category": "subscriptions", "message":
                f"{r['merchant']} went up from {r['from']} to {r['to']} a month, {r['per_year_extra']} more a year. "
                "Still worth it? You can cancel or switch plans in their app."}))  # fmt: skip
        elif i["on_pace_to_exceed"] and len(calls) < 2:
            k = i["on_pace_to_exceed"][0]
            calls.append(("n2", "draft_nudge", {"kind": "pace", "category": k, "message":
                f"At this pace {k} will reach {cats[k]['projected']} this month against a {cats[k]['budget']} budget."}))  # fmt: skip
        if i["safe_to_save"] not in ("£0.00", "£0"):
            calls.append(("s", "propose_sweep", {"amount": i["safe_to_save"].strip("£").replace(",", "")}))
        return self._turn("Queuing this week's nudges and a savings offer.", calls)


class ScriptedBackend:
    name = "scripted"
    model = "scripted"

    def __init__(self, turns: list[list[tuple[str, dict]]], final_text: str = "done"):
        self.turns, self.final_text, self.i = turns, final_text, 0

    def create(self, *, system: str, messages: list[dict], tools: list[dict]) -> ModelTurn:
        if self.i >= len(self.turns):
            return ModelTurn([{"type": "text", "text": self.final_text}], [], self.final_text, "end_turn", self.model)
        calls = [ToolCall(f"s{self.i}-{k}", n, inp) for k, (n, inp) in enumerate(self.turns[self.i])]
        self.i += 1
        return ModelTurn([{"type": "tool_use", "id": c.id, "name": c.name, "input": c.input} for c in calls],
                         calls, "", "tool_use", self.model)  # fmt: skip


def cost_usd(model: str, usage: dict[str, int]) -> float:
    pin, pout = PRICES.get(model, (0.0, 0.0))
    return round((usage.get("input_tokens", 0) * pin + usage.get("output_tokens", 0) * pout) / 1e6, 4)
