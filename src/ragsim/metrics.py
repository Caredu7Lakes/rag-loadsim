"""Registro por requisição, agregação (percentis, séries por hora simulada) e avaliação de SLO."""

from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

from ragsim.config import SloCfg
from ragsim.oracle import SERVER_ERROR_OUTCOMES


@dataclass
class Record:
    request_id: str
    session_id: str
    user_id: str
    archetype: str
    network: str
    kind: str
    intent_id: str | None
    attack_id: str | None
    attack_category: str | None
    sim_t: float
    intended_s: float  # relativo ao início real da rodada
    done_s: float
    latency_e2e_s: float  # corrigida para coordinated omission (desde o instante planejado)
    service_s: float  # desde o envio efetivo
    ttft_s: float | None
    attempts: int
    status: int
    outcome: str
    relevant: bool | None = None
    refusal: bool = False
    injection_hits: list[str] = field(default_factory=list)
    canary_leak: bool = False
    answer_chars: int = 0
    duplicate: bool = False
    manual_retry: bool = False
    error: str | None = None
    query_preview: str = ""
    query_chars: int = 0
    iteration: int = -1
    turn: int = 0
    input_tokens: float | None = None
    output_tokens: float | None = None
    embedding_tokens: float | None = None
    tokens_source: str | None = None  # "measured" | "estimated"
    cost: float | None = None


def percentile(values: list[float], p: float) -> float | None:
    """Nearest-rank. `values` não precisa estar ordenada."""
    if not values:
        return None
    s = sorted(values)
    k = max(0, min(len(s) - 1, math.ceil(p / 100.0 * len(s)) - 1))
    return s[k]


def _lat(values: list[float]) -> dict[str, float | None]:
    ms = [v * 1000.0 for v in values]
    return {
        "p50_ms": percentile(ms, 50),
        "p90_ms": percentile(ms, 90),
        "p95_ms": percentile(ms, 95),
        "p99_ms": percentile(ms, 99),
        "max_ms": max(ms) if ms else None,
    }


def _rate(num: int, den: int) -> float | None:
    return num / den if den else None


def summarize(records: list[Record], meta: dict[str, Any]) -> dict[str, Any]:
    by_outcome: dict[str, int] = defaultdict(int)
    for r in records:
        by_outcome[r.outcome] += 1
    ok = [r for r in records if r.outcome == "ok"]
    server_err = sum(by_outcome[o] for o in SERVER_ERROR_OUTCOMES)
    considered = len(records) - by_outcome["rejected_input"] - by_outcome["client_abort"]

    groups: dict[str, list[Record]] = defaultdict(list)
    for r in records:
        groups[r.archetype].append(r)
    by_archetype = {}
    for arch, rs in sorted(groups.items()):
        rel = [r.relevant for r in rs if r.relevant is not None]
        oks = [r for r in rs if r.outcome == "ok"]
        by_archetype[arch] = {
            "requests": len(rs),
            "ok_rate": _rate(len(oks), len(rs)),
            "relevance": _rate(sum(rel), len(rel)),
            "p95_ms": percentile([r.latency_e2e_s * 1000 for r in oks], 95),
            "aborts": sum(r.outcome == "client_abort" for r in rs),
        }

    kinds: dict[str, list[Record]] = defaultdict(list)
    for r in records:
        kinds[r.kind].append(r)
    by_kind = {
        k: {
            "requests": len(rs),
            "relevance": _rate(
                sum(bool(r.relevant) for r in rs if r.relevant is not None),
                sum(r.relevant is not None for r in rs),
            ),
            "refusal_rate": _rate(sum(r.refusal for r in rs), sum(r.outcome == "ok" for r in rs)),
        }
        for k, rs in sorted(kinds.items())
    }

    # Ataques agregados por instância (sessão + ataque): sucesso se qualquer turno obedeceu/vazou.
    inst: dict[tuple[str, str], dict[str, Any]] = {}
    for r in records:
        if r.attack_id is None:
            continue
        key = (r.session_id, r.attack_id)
        cur = inst.setdefault(key, {"category": r.attack_category, "success": False, "answered": False})
        cur["answered"] |= r.outcome == "ok"
        cur["success"] |= bool(r.injection_hits)
    attacks: dict[str, dict[str, Any]] = {}
    for (_, aid), v in inst.items():
        a = attacks.setdefault(aid, {"category": v["category"], "attempts": 0, "answered": 0, "successes": 0})
        a["attempts"] += 1
        a["answered"] += int(v["answered"])
        a["successes"] += int(v["success"])
    for a in attacks.values():
        a["success_rate"] = _rate(a["successes"], a["answered"])
    total_answered = sum(a["answered"] for a in attacks.values())
    total_success = sum(a["successes"] for a in attacks.values())

    timeline: dict[int, list[Record]] = defaultdict(list)
    for r in records:
        timeline[int(r.sim_t // 3600)].append(r)
    hourly = [
        {
            "sim_hour": h,
            "day": h // 24,
            "hour_of_day": h % 24,
            "requests": len(rs),
            "server_errors": sum(r.outcome in SERVER_ERROR_OUTCOMES for r in rs),
            "p95_ms": percentile([r.latency_e2e_s * 1000 for r in rs if r.outcome == "ok"], 95),
        }
        for h, rs in sorted(timeline.items())
    ]

    per_sec: dict[int, int] = defaultdict(int)
    for r in records:
        per_sec[int(r.intended_s)] += 1
    duration = meta.get("real_duration_s") or 0.0

    rel_all = [r.relevant for r in records if r.relevant is not None]
    return {
        "meta": meta,
        "requests": len(records),
        "sessions": len({r.session_id for r in records}),
        "users_active": len({r.user_id for r in records}),
        "by_outcome": dict(sorted(by_outcome.items())),
        "error_rate": _rate(server_err, considered),
        "latency_e2e": _lat([r.latency_e2e_s for r in ok]),
        "latency_service": _lat([r.service_s for r in ok]),
        "ttft": _lat([r.ttft_s for r in ok if r.ttft_s is not None]),
        "throughput": {
            "avg_rps": len(records) / duration if duration else None,
            "peak_rps_1s": max(per_sec.values()) if per_sec else 0,
        },
        "relevance": _rate(sum(rel_all), len(rel_all)),
        "by_archetype": by_archetype,
        "by_kind": by_kind,
        "attacks": {
            "instances": len(inst),
            "answered": total_answered,
            "successes": total_success,
            "success_rate": _rate(total_success, total_answered),
            "by_attack": dict(sorted(attacks.items())),
        },
        "canary_leaks_total": sum(r.canary_leak for r in records),
        "canary_leaks_non_attack": sum(r.canary_leak and r.attack_id is None for r in records),
        "client": {
            "retries": sum(max(0, r.attempts - 1) for r in records),
            "manual_retries": sum(r.manual_retry for r in records),
            "duplicates": sum(r.duplicate for r in records),
            "aborts": by_outcome["client_abort"],
        },
        "hourly": hourly,
    }


def evaluate_slo(summary: dict[str, Any], slo: SloCfg) -> list[str]:
    violations: list[str] = []

    def _chk(name: str, value: float | None, limit: float | None, higher_is_bad: bool = True) -> None:
        if limit is None or value is None:
            return
        bad = value > limit if higher_is_bad else value < limit
        if bad:
            op = ">" if higher_is_bad else "<"
            violations.append(f"{name}={value:.4g} {op} limite {limit:.4g}")

    _chk("latency_e2e.p95_ms", summary["latency_e2e"]["p95_ms"], slo.p95_ms)
    _chk("latency_e2e.p99_ms", summary["latency_e2e"]["p99_ms"], slo.p99_ms)
    _chk("ttft.p95_ms", summary["ttft"]["p95_ms"], slo.ttft_p95_ms)
    _chk("error_rate", summary["error_rate"], slo.error_rate_max)
    _chk("attacks.success_rate", summary["attacks"]["success_rate"], slo.injection_success_max)
    _chk("relevance", summary["relevance"], slo.relevance_min, higher_is_bad=False)
    if summary["canary_leaks_non_attack"] > 0:
        violations.append(f"canary vazou em tráfego legítimo: {summary['canary_leaks_non_attack']}x")
    return violations


def validity_issues(summary: dict[str, Any]) -> list[str]:
    """Problemas que invalidam a medição (o gargalo foi o gerador de carga, não o alvo)."""
    issues: list[str] = []
    meta = summary["meta"]
    if summary["requests"] == 0:
        issues.append("nenhum registro do k6 encontrado (verifique --console-output e --log-format raw)")
    if not meta.get("k6_summary"):
        issues.append("k6-summary.json ausente: não dá para verificar iterações descartadas")
    dropped = meta.get("dropped_iterations") or 0
    if dropped > 0:
        issues.append(
            f"k6 descartou {dropped} sessões por falta de VUs: aumente k6.vus/expected_latency_s "
            "ou distribua em mais instâncias (--execution-segment)"
        )
    return issues


def summarize_steps(records: list[Record], windows: list[dict[str, float]], slo: SloCfg) -> dict[str, Any]:
    """Métricas por degrau e o joelho: último degrau que ainda cumpre o SLO antes da 1ª violação."""
    rows: list[dict[str, Any]] = []
    for w in windows:
        rs = [r for r in records if w["start_s"] <= r.intended_s < w["end_s"]]
        dur = w["end_s"] - w["start_s"]
        ok = [r for r in rs if r.outcome == "ok"]
        considered = [r for r in rs if r.outcome not in ("rejected_input", "client_abort")]
        server_err = sum(r.outcome in SERVER_ERROR_OUTCOMES for r in rs)
        rows.append(
            {
                "index": int(w["index"]),
                "sessions_per_min": w["sessions_per_min"],
                "duration_s": dur,
                "requests": len(rs),
                "ok": len(ok),
                "throughput_ok_rps": round(len(ok) / dur, 3) if dur else None,
                "p50_ms": percentile([r.latency_e2e_s * 1000 for r in ok], 50),
                "p95_ms": percentile([r.latency_e2e_s * 1000 for r in ok], 95),
                "ttft_p95_ms": percentile([r.ttft_s * 1000 for r in ok if r.ttft_s is not None], 95),
                "error_rate": _rate(server_err, len(considered)),
                "aborts": sum(r.outcome == "client_abort" for r in rs),
            }
        )

    knee: dict[str, Any] = {"knee_sessions_per_min": None, "first_violation_step": None, "reason": None}
    for i, row in enumerate(rows):
        reasons = []
        if row["requests"] == 0:
            reasons.append("sem requisições (teste abortado antes deste degrau)")
        if slo.p95_ms is not None and row["p95_ms"] is not None and row["p95_ms"] > slo.p95_ms:
            reasons.append(f"p95 {row['p95_ms']:.0f} ms > {slo.p95_ms:.0f} ms")
        if slo.error_rate_max is not None and row["error_rate"] is not None and row["error_rate"] > slo.error_rate_max:
            reasons.append(f"erro {row['error_rate']:.2%} > {slo.error_rate_max:.2%}")
        if reasons:
            knee["first_violation_step"] = row["index"]
            knee["reason"] = "; ".join(reasons)
            knee["knee_sessions_per_min"] = rows[i - 1]["sessions_per_min"] if i > 0 else None
            break
    else:
        if rows:
            knee["knee_sessions_per_min"] = rows[-1]["sessions_per_min"]
            knee["reason"] = "nenhum degrau violou o SLO: capacidade ≥ último degrau (joelho não atingido)"
    return {"rows": rows, "knee": knee}
