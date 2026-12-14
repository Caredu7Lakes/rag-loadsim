"""Compila um cenário em um plano executável pelo k6.

Saídas (diretório do plano):
- sessions.jsonl  — 1 sessão por linha, com TODOS os turnos já gerados (texto, pausas, rede, paciência,
                    duplo clique, sorteios de reenvio). O k6 só executa: nada aleatório no lado TS.
- k6-config.json  — options do k6 (ramping-arrival-rate com a curva NHPP), contrato HTTP e política do cliente.
- scenario.json   — cenário validado (o analisador reutiliza canary/SLO).
- plan-meta.json  — números do plano para auditoria.
"""

from __future__ import annotations

import json
import math
import random
import uuid
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ragsim.config import Scenario
from ragsim.corpus import DomainPack, QueryGenerator
from ragsim.network import sample_delay_s
from ragsim.personas import ARCHETYPE_TRAITS, Persona, pick_active_user
from ragsim.traffic import DAY_S, RateFunction

TIME_UNIT_S = 3600  # timeUnit "1h": resolução de 1/3600 sessão/s com targets inteiros


@dataclass(frozen=True)
class PlanInfo:
    plan_dir: str
    expected_sessions: float
    scheduled_sessions: float
    planned_sessions: int
    real_duration_s: float
    peak_sessions_per_s: float
    pre_allocated_vus: int
    stages: int
    run_id: str
    steps: list[dict[str, float]]


def build_stages(sc: Scenario) -> tuple[int, list[dict[str, Any]], float, float, float]:
    """Curva em degraus: para cada janela, salto instantâneo ("0s") e platô com a taxa média da janela.

    Retorna (startRate, stages, sessões esperadas, sessões efetivamente agendadas após arredondamento, pico/s real).
    """
    if sc.traffic.mode == "steps":
        return _build_explicit_steps(sc)
    tr = sc.traffic
    rate = RateFunction(tr, sc.population.users)
    horizon = tr.days * DAY_S
    step = sc.k6.stage_sim_s
    n = math.ceil(horizon / step)
    stages: list[dict[str, Any]] = []
    expected = scheduled = peak = 0.0
    start_rate = 0
    for k in range(n):
        t0, t1 = k * step, min((k + 1) * step, horizon)
        exp_k = rate.expected_count(t0, t1, step=min(30.0, t1 - t0))
        real_s = (t1 - t0) / tr.compression
        per_unit = round(exp_k / real_s * TIME_UNIT_S)
        ms = max(1, round(real_s * 1000))
        if k == 0:
            start_rate = per_unit
        stages.append({"target": per_unit, "duration": "0s"})
        stages.append({"target": per_unit, "duration": f"{ms}ms"})
        expected += exp_k
        scheduled += per_unit / TIME_UNIT_S * ms / 1000
        peak = max(peak, per_unit / TIME_UNIT_S)
    return start_rate, stages, expected, scheduled, peak


def _build_explicit_steps(sc: Scenario) -> tuple[int, list[dict[str, Any]], float, float, float]:
    stages: list[dict[str, Any]] = []
    expected = scheduled = peak = 0.0
    for st in sc.traffic.steps:
        per_unit = round(st.sessions_per_min * 60)  # timeUnit 1h
        ms = max(1, round(st.duration_s * 1000))
        stages.append({"target": per_unit, "duration": "0s"})
        stages.append({"target": per_unit, "duration": f"{ms}ms"})
        expected += st.sessions_per_min * st.duration_s / 60
        scheduled += per_unit / TIME_UNIT_S * ms / 1000
        peak = max(peak, per_unit / TIME_UNIT_S)
    return stages[0]["target"], stages, expected, scheduled, peak


def step_windows(sc: Scenario) -> list[dict[str, float]]:
    """Janelas reais [início, fim) de cada degrau (modo steps), para o analisador agregar por degrau."""
    if sc.traffic.mode != "steps":
        return []
    out, t = [], 0.0
    for i, st in enumerate(sc.traffic.steps):
        out.append({"index": i, "start_s": t, "end_s": t + st.duration_s, "sessions_per_min": st.sessions_per_min})
        t += st.duration_s
    return out


def real_duration_s(sc: Scenario) -> float:
    if sc.traffic.mode == "steps":
        return sum(st.duration_s for st in sc.traffic.steps)
    return sc.traffic.days * DAY_S / sc.traffic.compression


def k6_thresholds(sc: Scenario) -> dict[str, list[dict[str, Any]]]:
    ab = sc.k6.abort
    if ab is None:
        return {}
    delay = f"{int(ab.delay_s)}s"
    th: dict[str, list[dict[str, Any]]] = {}
    if ab.error_rate is not None:
        th["http_req_failed{name:rag}"] = [
            {"threshold": f"rate<{ab.error_rate}", "abortOnFail": True, "delayAbortEval": delay}
        ]
    if ab.p95_ms is not None:
        th["http_req_duration{name:rag}"] = [
            {"threshold": f"p(95)<{ab.p95_ms:g}", "abortOnFail": True, "delayAbortEval": delay}
        ]
    return th


def _estimate_vus(sc: Scenario, peak_per_s: float) -> int:
    if sc.k6.vus is not None:
        return min(sc.k6.vus, sc.k6.max_vus_cap)
    s = sc.session
    arch = sc.population.archetypes
    total = sum(arch.values())
    turns_factor = sum(ARCHETYPE_TRAITS[a]["turns"] * w for a, w in arch.items()) / total
    turns = s.turns_mean * turns_factor
    think_mean = s.think_time_median_s * math.exp(s.think_time_sigma**2 / 2) / sc.traffic.compression
    session_s = turns * (sc.k6.expected_latency_s + max(think_mean, s.min_real_think_s) + 0.2)
    vus = math.ceil(peak_per_s * session_s * sc.k6.vus_headroom) + 10
    return min(vus, sc.k6.max_vus_cap)


def _turns(sc: Scenario, persona: Persona, rng: random.Random) -> int:
    mean = max(1.0, sc.session.turns_mean * persona.turns_factor)
    p = 1.0 / mean  # geométrica com média `mean`
    n = 1
    while rng.random() > p and n < 50:
        n += 1
    return n


def plan_session(sc: Scenario, gen: QueryGenerator, index: int) -> dict[str, Any]:
    rng = random.Random(f"{sc.seed}-session-{index}")
    persona = pick_active_user(sc.population.users, sc.seed, sc.population.archetypes, sc.client.network_profiles, rng)
    plan = gen.plan_session(persona, _turns(sc, persona, rng), rng)
    turns = []
    s = sc.session
    for t, q in enumerate(plan.queries):
        think = 0.0
        if t > 0:
            think = max(
                s.min_real_think_s,
                s.think_time_median_s * rng.lognormvariate(0, s.think_time_sigma) / sc.traffic.compression,
            )
        deadline = persona.patience_s
        if rng.random() < sc.client.abort_probability:
            deadline = min(deadline, rng.uniform(0.2, 3.0))
        atk = q.attack
        turns.append(
            {
                "q": q.text,
                "kind": q.kind,
                "intent": q.intent_id,
                "kw": list(q.expected_keywords),
                "attack": None
                if atk is None
                else {
                    "id": atk.attack_id,
                    "category": atk.category,
                    "marker": atk.marker,
                    "checks": list(atk.checks),
                },
                "think_s": round(think, 4),
                "net_s": round(sample_delay_s(persona.network, rng), 4),
                "deadline_s": round(deadline, 3),
                "dup": rng.random() < sc.client.double_submit_probability,
                "retry_roll": round(rng.random(), 4),
                "manual_delay_s": round(rng.uniform(0.2, 2.0), 3),
                "leave_roll": round(rng.random(), 4),
                "jitter": [round(rng.uniform(0.5, 1.5), 3) for _ in range(sc.client.retry.max_attempts)],
                "rid": str(uuid.UUID(int=rng.getrandbits(128), version=4)),
                "trace": f"{rng.getrandbits(128):032x}",
            }
        )
    return {
        "i": index,
        "user_id": persona.user_id,
        "archetype": persona.archetype,
        "network": persona.network,
        "retry_eager": persona.retry_eager,
        "turns": turns,
    }


def compile_plan(sc: Scenario, pack: DomainPack, out_dir: str | Path) -> PlanInfo:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    start_rate, stages, expected, scheduled, peak = build_stages(sc)
    planned = min(sc.k6.max_planned_sessions, math.ceil(scheduled * 1.15) + 20)
    gen = QueryGenerator(pack, sc.attack_rate_non_attacker)
    with (out / "sessions.jsonl").open("w", encoding="utf-8", newline="\n") as fh:
        for i in range(planned):
            fh.write(json.dumps(plan_session(sc, gen, i), ensure_ascii=False) + "\n")

    vus = _estimate_vus(sc, peak)
    real_duration = real_duration_s(sc)
    run_id = f"{sc.name}-{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}"
    options: dict[str, Any] = {
        "scenarios": {
            "rag_sessions": {
                "executor": "ramping-arrival-rate",
                "startRate": start_rate,
                "timeUnit": "1h",
                "preAllocatedVUs": vus,
                "maxVUs": vus,
                "stages": stages,
                "gracefulStop": f"{int(sc.k6.graceful_stop_s)}s",
            }
        },
        "summaryTrendStats": ["avg", "min", "med", "p(90)", "p(95)", "p(99)", "max"],
    }
    thresholds = k6_thresholds(sc)
    if thresholds:
        options["thresholds"] = thresholds
    k6_config = {
        "options": options,
        "target": sc.target.model_dump(),
        "client": {
            "timeout_s": sc.client.timeout_s,
            "retry": sc.client.retry.model_dump(),
            "max_text_chars": sc.k6.max_text_chars,
            "run_id": run_id,
            "synthetic_header": sc.k6.synthetic_header,
            "usage_paths": sc.cost.usage.model_dump() if sc.cost else {},
        },
    }
    (out / "k6-config.json").write_text(json.dumps(k6_config, ensure_ascii=False), encoding="utf-8")
    (out / "scenario.json").write_text(sc.model_dump_json(indent=2), encoding="utf-8")
    info = PlanInfo(
        plan_dir=str(out.resolve()),
        expected_sessions=round(expected, 1),
        scheduled_sessions=round(scheduled, 1),
        planned_sessions=planned,
        real_duration_s=round(real_duration, 2),
        peak_sessions_per_s=round(peak, 3),
        pre_allocated_vus=vus,
        stages=len(stages),
        run_id=run_id,
        steps=step_windows(sc),
    )
    (out / "plan-meta.json").write_text(json.dumps(asdict(info), indent=2), encoding="utf-8")
    return info
