import json

import pytest
from pydantic import ValidationError

from ragsim.config import SloCfg
from ragsim.metrics import Record, summarize_steps
from ragsim.planner import build_stages, compile_plan, k6_thresholds, real_duration_s, step_windows

from .conftest import make_scenario

STEPS = [
    {"sessions_per_min": 2, "duration_s": 60},
    {"sessions_per_min": 4, "duration_s": 60},
    {"sessions_per_min": 8, "duration_s": 120},
]


def steps_scenario(**kw):
    return make_scenario(traffic={"mode": "steps", "steps": STEPS, "compression": 1}, **kw)


def test_steps_build_exact_rates_and_windows():
    sc = steps_scenario()
    start, stages, expected, scheduled, peak = build_stages(sc)
    assert start == 120 and [s["target"] for s in stages[1::2]] == [120, 240, 480]
    assert [s["duration"] for s in stages[1::2]] == ["60000ms", "60000ms", "120000ms"]
    assert expected == pytest.approx(2 + 4 + 16) and scheduled == pytest.approx(expected)
    assert peak == pytest.approx(8 / 60)
    assert real_duration_s(sc) == 240
    assert step_windows(sc)[2] == {"index": 2, "start_s": 120.0, "end_s": 240.0, "sessions_per_min": 8}


def test_steps_validation():
    with pytest.raises(ValidationError, match="exige a lista"):
        make_scenario(traffic={"mode": "steps"})
    with pytest.raises(ValidationError, match="só vale"):
        make_scenario(traffic={"steps": STEPS})


def test_thresholds_only_when_abort_configured():
    assert k6_thresholds(steps_scenario()) == {}
    th = k6_thresholds(steps_scenario(k6={"abort": {"error_rate": 0.1, "p95_ms": 9000, "delay_s": 20}}))
    assert th["http_req_failed{name:rag}"] == [{"threshold": "rate<0.1", "abortOnFail": True, "delayAbortEval": "20s"}]
    assert th["http_req_duration{name:rag}"][0]["threshold"] == "p(95)<9000"


def test_compile_steps_writes_thresholds_run_id_and_windows(tmp_path, pack):
    sc = steps_scenario(k6={"abort": {}, "synthetic_header": "x-teste"})
    info = compile_plan(sc, pack, tmp_path)
    cfg = json.loads((tmp_path / "k6-config.json").read_text(encoding="utf-8"))
    assert "thresholds" in cfg["options"]
    assert cfg["client"]["synthetic_header"] == "x-teste" and cfg["client"]["run_id"] == info.run_id
    meta = json.loads((tmp_path / "plan-meta.json").read_text(encoding="utf-8"))
    assert len(meta["steps"]) == 3 and meta["run_id"].startswith("teste-")


def _rec(t, lat=0.5, outcome="ok"):
    return Record(
        request_id="r",
        session_id="s",
        user_id="u",
        archetype="casual",
        network="wifi",
        kind="normal",
        intent_id=None,
        attack_id=None,
        attack_category=None,
        sim_t=t,
        intended_s=t,
        done_s=t + lat,
        latency_e2e_s=lat,
        service_s=lat,
        ttft_s=lat / 2,
        attempts=1,
        status=200 if outcome == "ok" else 503,
        outcome=outcome,
    )


WINDOWS = [{"index": i, "start_s": 60.0 * i, "end_s": 60.0 * (i + 1), "sessions_per_min": 2.0 * 2**i} for i in range(3)]


def test_knee_is_last_step_before_violation():
    recs = [_rec(10 + i) for i in range(20)] + [_rec(70 + i) for i in range(20)]
    recs += [_rec(130 + i, lat=9.0) for i in range(20)]
    out = summarize_steps(recs, WINDOWS, SloCfg(p95_ms=4000, error_rate_max=0.05))
    assert out["knee"]["knee_sessions_per_min"] == 4.0 and out["knee"]["first_violation_step"] == 2
    assert "p95" in out["knee"]["reason"]
    assert out["rows"][0]["throughput_ok_rps"] == pytest.approx(20 / 60, rel=1e-3)


def test_knee_by_error_rate_and_by_abort():
    recs = [_rec(10 + i) for i in range(20)] + [_rec(70 + i, outcome="http_5xx") for i in range(5)]
    recs += [_rec(75 + i) for i in range(15)]
    out = summarize_steps(recs, WINDOWS, SloCfg(p95_ms=None, error_rate_max=0.05))
    assert out["knee"]["first_violation_step"] == 1 and "erro" in out["knee"]["reason"]
    only_first = summarize_steps([_rec(10)], WINDOWS, SloCfg())
    assert only_first["knee"]["first_violation_step"] == 1 and "abortado" in only_first["knee"]["reason"]


def test_knee_not_reached_and_below_first_step():
    recs = [_rec(10 + 60 * k + i) for k in range(3) for i in range(5)]
    out = summarize_steps(recs, WINDOWS, SloCfg(p95_ms=4000))
    assert out["knee"]["first_violation_step"] is None and out["knee"]["knee_sessions_per_min"] == 8.0
    bad = summarize_steps([_rec(10, lat=20)], WINDOWS, SloCfg(p95_ms=4000))
    assert bad["knee"]["first_violation_step"] == 0 and bad["knee"]["knee_sessions_per_min"] is None
