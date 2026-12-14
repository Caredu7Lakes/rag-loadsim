"""Junta o plano (o que foi perguntado) com os registros do k6 (o que aconteceu) e aplica o oráculo.

Registros do k6: linhas JSON com `"_r": 1` no arquivo de --console-output (com --log-format raw).
Várias instâncias do k6 (execution-segment) podem ser analisadas juntas: basta passar todos os arquivos.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

from ragsim.attacks import AttackInstance
from ragsim.config import Scenario
from ragsim.corpus import Query
from ragsim.metrics import Record
from ragsim.oracle import judge
from ragsim.response import TargetResponse


def load_plan(plan_dir: Path) -> tuple[Scenario, dict[int, dict[str, Any]]]:
    sc = Scenario.model_validate_json((plan_dir / "scenario.json").read_text(encoding="utf-8"))
    sessions: dict[int, dict[str, Any]] = {}
    with (plan_dir / "sessions.jsonl").open(encoding="utf-8") as fh:
        for line in fh:
            if line.strip():
                s = json.loads(line)
                sessions[s["i"]] = s
    return sc, sessions


_LOGFMT_MSG = re.compile(r'msg="((?:[^"\\]|\\.)*)"')


def _parse_record_line(line: str) -> dict[str, Any] | None:
    """Aceita o formato raw (JSON puro), --log-format json ({"msg": "..."}) e logfmt (msg="...")."""
    line = line.strip()
    candidate: Any = None
    if line.startswith("{"):
        try:
            candidate = json.loads(line)
        except json.JSONDecodeError:
            return None
        if isinstance(candidate, dict) and candidate.get("_r") != 1 and isinstance(candidate.get("msg"), str):
            candidate = candidate["msg"]
    else:
        m = _LOGFMT_MSG.search(line)
        if not m:
            return None
        try:
            candidate = json.loads(f'"{m.group(1)}"')
        except json.JSONDecodeError:
            return None
    if isinstance(candidate, str):
        try:
            candidate = json.loads(candidate)
        except json.JSONDecodeError:
            return None
    return candidate if isinstance(candidate, dict) and candidate.get("_r") == 1 else None


def iter_k6_records(paths: Iterable[Path]) -> Iterator[dict[str, Any]]:
    for path in paths:
        with path.open(encoding="utf-8-sig", errors="replace") as fh:
            for line in fh:
                rec = _parse_record_line(line)
                if rec is not None:
                    yield rec


def _query(turn: dict[str, Any]) -> Query:
    atk = turn.get("attack")
    attack = None
    if atk:
        attack = AttackInstance(atk["id"], atk["category"], (), atk.get("marker"), tuple(atk.get("checks", ())))
    return Query(turn["q"], turn["kind"], turn.get("intent"), tuple(turn.get("kw", ())), attack)


def build_records(sc: Scenario, sessions: dict[int, dict[str, Any]], raw: list[dict[str, Any]]) -> list[Record]:
    # Descarta registros que não pertencem a este plano (ex.: log de outra rodada) antes de fixar t0.
    valid = [r for r in raw if r.get("i") in sessions and 0 <= r.get("t", -1) < len(sessions[r["i"]]["turns"])]
    if not valid:
        return []
    t_start = min(r["ts"] for r in valid)
    out: list[Record] = []
    for r in valid:
        s = sessions[r["i"]]
        turn = s["turns"][r["t"]]
        q = _query(turn)
        resp = TargetResponse(
            status=int(r["st"]),
            text=r.get("txt") or "",
            ttft_s=None if r.get("ttft") is None else r["ttft"] / 1000.0,
            error=r.get("err"),
        )
        verdict = judge(q, resp, sc.canary)
        outcome = verdict.outcome
        if r.get("ab"):
            outcome = "client_abort"
        elif r.get("to") and outcome in ("transport_error", "timeout"):
            outcome = "timeout"
        rel_s = (r["ts"] - t_start) / 1000.0
        out.append(
            Record(
                request_id=r.get("rid", ""),
                session_id=f"it{r['it']}",
                user_id=s["user_id"],
                archetype=s["archetype"],
                network=s["network"],
                kind=q.kind,
                intent_id=q.intent_id,
                attack_id=q.attack.attack_id if q.attack else None,
                attack_category=q.attack.category if q.attack else None,
                sim_t=rel_s * sc.traffic.compression,
                intended_s=rel_s,
                done_s=rel_s + r["e2e"] / 1000.0,
                latency_e2e_s=r["e2e"] / 1000.0,
                service_s=r["svc"] / 1000.0,
                ttft_s=resp.ttft_s if outcome == "ok" else None,
                attempts=int(r.get("att", 1)),
                status=resp.status,
                outcome=outcome,
                relevant=verdict.relevant if outcome == "ok" else None,
                refusal=verdict.refusal,
                injection_hits=list(verdict.injection_hits),
                canary_leak=verdict.canary_leak,
                answer_chars=len(resp.text),
                duplicate=bool(r.get("dup")),
                manual_retry=bool(r.get("man")),
                error=resp.error,
                query_preview=q.text[:120],
                query_chars=len(q.text),
                iteration=int(r["it"]),
                turn=int(r["t"]),
                input_tokens=r.get("uin"),
                output_tokens=r.get("uout"),
                embedding_tokens=r.get("uemb"),
            )
        )
    return out


def time_bounds(sessions: dict[int, dict[str, Any]], raw: list[dict[str, Any]]) -> tuple[float, float] | None:
    """(início, fim) do teste em epoch ms, só com registros deste plano."""
    valid = [r for r in raw if r.get("i") in sessions]
    if not valid:
        return None
    return min(r["ts"] for r in valid), max(r["ts"] + r.get("e2e", 0) for r in valid)


def k6_meta(summary_paths: Iterable[Path]) -> dict[str, Any]:
    """Agrega o handleSummary de uma ou mais instâncias do k6 (contadores somados, duração = máxima)."""
    found = [p for p in summary_paths if p.exists()]
    if not found:
        return {"k6_summary": False}
    meta: dict[str, Any] = {
        "k6_summary": True,
        "k6_instances": len(found),
        "real_duration_s": 0.0,
        "iterations": 0,
        "dropped_iterations": 0,
        "vus_max": 0,
        "http_reqs": 0,
        "thresholds_failed": [],
    }
    for path in found:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        metrics = data.get("metrics", {})

        def _v(name: str, key: str, metrics: dict = metrics) -> float:
            return metrics.get(name, {}).get("values", {}).get(key) or 0

        duration = (data.get("state", {}).get("testRunDurationMs") or 0) / 1000
        meta["real_duration_s"] = max(meta["real_duration_s"], duration)
        meta["iterations"] += _v("iterations", "count")
        meta["dropped_iterations"] += _v("dropped_iterations", "count")
        meta["vus_max"] += _v("vus_max", "max") or _v("vus_max", "value")
        meta["http_reqs"] += _v("http_reqs", "count")
        for name, m in metrics.items():
            for expr, res in (m.get("thresholds") or {}).items():
                if isinstance(res, dict) and res.get("ok") is False:
                    meta["thresholds_failed"].append(f"{name}: {expr}")
    return meta
