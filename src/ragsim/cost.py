"""Custo por requisição: tokens medidos (quando o alvo expõe) ou estimados por caracteres, x preços do cenário."""

from __future__ import annotations

import math
from collections import defaultdict
from typing import Any

from ragsim.config import CostCfg, Scenario
from ragsim.metrics import Record, percentile

# Só respostas OK chegaram comprovadamente ao LLM. Timeout/abandono podem ter gasto tokens no servidor,
# mas o cliente não consegue observar: entram como "não observável" no relatório.
BILLABLE = frozenset({"ok"})


def apply_costs(records: list[Record], cfg: CostCfg) -> None:
    """Preenche tokens (medido > estimado) e custo em cada registro, na ordem dos turnos de cada sessão."""
    est, pr = cfg.estimate, cfg.prices
    history_chars: dict[int, int] = defaultdict(int)
    for r in sorted(records, key=lambda x: (x.iteration, x.turn, x.duplicate, x.manual_retry)):
        if r.outcome not in BILLABLE:
            continue
        measured = r.input_tokens is not None or r.output_tokens is not None
        if not measured:
            hist = history_chars[r.iteration] if est.include_history else 0
            r.input_tokens = est.fixed_input_tokens + math.ceil((r.query_chars + hist) / est.chars_per_token)
            r.output_tokens = math.ceil(r.answer_chars / est.chars_per_token)
        if r.embedding_tokens is None:
            r.embedding_tokens = est.embedding_calls_per_request * math.ceil(r.query_chars / est.chars_per_token)
        r.tokens_source = "measured" if measured else "estimated"
        r.cost = (
            (r.input_tokens or 0) * pr.chat_input_per_1m
            + (r.output_tokens or 0) * pr.chat_output_per_1m
            + (r.embedding_tokens or 0) * pr.embedding_per_1m
        ) / 1_000_000
        if not (r.duplicate or r.manual_retry):
            history_chars[r.iteration] += r.query_chars + r.answer_chars


def summarize_cost(records: list[Record], sc: Scenario, windows: list[dict[str, float]]) -> dict[str, Any] | None:
    cfg = sc.cost
    if cfg is None:
        return None
    apply_costs(records, cfg)
    billed = [r for r in records if r.cost is not None]
    total = sum(r.cost for r in billed)
    sessions: dict[int, float] = defaultdict(float)
    for r in billed:
        sessions[r.iteration] += r.cost
    n_sessions = len({r.iteration for r in records}) or 1
    per_session = total / n_sessions
    sessions_day = cfg.sessions_per_day or sc.population.users * sc.traffic.sessions_per_user_per_day

    def _group(key: str) -> dict[str, dict[str, Any]]:
        g: dict[str, list[Record]] = defaultdict(list)
        for r in billed:
            g[getattr(r, key) or "-"].append(r)
        return {k: {"requests": len(v), "cost": sum(x.cost for x in v)} for k, v in sorted(g.items())}

    steps = []
    for w in windows:
        rs = [r for r in billed if w["start_s"] <= r.intended_s < w["end_s"]]
        minutes = (w["end_s"] - w["start_s"]) / 60
        tpm = sum((r.input_tokens or 0) + (r.output_tokens or 0) for r in rs) / minutes if minutes else 0.0
        steps.append(
            {
                "index": int(w["index"]),
                "tokens_per_min": round(tpm),
                "tpm_limit_pct": round(100 * tpm / cfg.tpm_limit, 1) if cfg.tpm_limit else None,
                "cost": sum(r.cost for r in rs),
            }
        )
    costs = [r.cost for r in billed]
    sources = {r.tokens_source for r in billed}
    return {
        "currency": cfg.currency,
        "tokens_source": "measured"
        if sources == {"measured"}
        else "estimated"
        if sources == {"estimated"}
        else "mixed",
        "total": total,
        "billed_requests": len(billed),
        "unobservable_requests": sum(r.outcome in ("timeout", "client_abort") for r in records),
        "per_request_avg": total / len(billed) if billed else None,
        "per_request_p95": percentile(costs, 95),
        "per_session_avg": per_session,
        "tokens": {
            "input": sum(r.input_tokens or 0 for r in billed),
            "output": sum(r.output_tokens or 0 for r in billed),
            "embedding": sum(r.embedding_tokens or 0 for r in billed),
        },
        "projection": {
            "sessions_per_day": sessions_day,
            "per_day": per_session * sessions_day,
            "per_month_30d": per_session * sessions_day * 30,
        },
        "by_kind": _group("kind"),
        "by_archetype": _group("archetype"),
        "per_step": steps,
    }
