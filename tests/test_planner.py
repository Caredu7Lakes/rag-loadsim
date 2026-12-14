import json

import pytest

from ragsim.corpus import QueryGenerator
from ragsim.personas import ARCHETYPE_TRAITS, persona_for, pick_active_user
from ragsim.planner import TIME_UNIT_S, build_stages, compile_plan, plan_session

from .conftest import make_scenario


def test_stages_are_piecewise_constant_and_cover_horizon():
    sc = make_scenario(traffic={"compression": 720})
    start, stages, expected, scheduled, peak = build_stages(sc)
    assert len(stages) == 2 * (86400 // 600)
    assert all(s["duration"] == "0s" for s in stages[::2])
    assert [s["target"] for s in stages[::2]] == [s["target"] for s in stages[1::2]]
    total_ms = sum(int(s["duration"][:-2]) for s in stages[1::2])
    assert total_ms == pytest.approx(86400 / 720 * 1000, abs=len(stages))
    assert scheduled == pytest.approx(expected, rel=0.02)
    assert start == stages[0]["target"] and peak > 0


def test_spike_appears_in_curve():
    sc = make_scenario(traffic={"compression": 720, "spikes": [{"at_hour": 10, "duration_min": 20, "multiplier": 6}]})
    _, stages, *_ = build_stages(sc)
    targets = [s["target"] for s in stages[1::2]]
    at_10h = targets[10 * 3600 // 600]
    at_11h = targets[11 * 3600 // 600]
    assert at_10h > 4 * at_11h


def test_rate_units_are_sessions_per_hour_of_real_time():
    sc = make_scenario(population={"users": 3600}, traffic={"compression": 1, "hourly_profile": [1.0] * 24})
    _, stages, *_ = build_stages(sc)
    # 3600 sessões/dia uniformes = 150 sessões por hora real
    assert all(s["target"] == 150 for s in stages)
    assert TIME_UNIT_S == 3600


def test_session_plan_is_deterministic_and_complete(pack):
    sc = make_scenario()
    gen = QueryGenerator(pack)
    a, b = plan_session(sc, gen, 17), plan_session(sc, gen, 17)
    assert a == b
    assert a["turns"] and all(t["rid"] and len(t["trace"]) == 32 for t in a["turns"])
    assert a["turns"][0]["think_s"] == 0
    assert all(len(t["jitter"]) == sc.client.retry.max_attempts for t in a["turns"])
    assert plan_session(sc, gen, 18) != a


def test_abort_probability_one_caps_deadline(pack):
    sc = make_scenario(client={"abort_probability": 1.0})
    s = plan_session(sc, QueryGenerator(pack), 3)
    assert all(t["deadline_s"] <= 3.0 for t in s["turns"])


def test_compile_plan_writes_artifacts(tmp_path, pack):
    sc = make_scenario()
    info = compile_plan(sc, pack, tmp_path)
    lines = (tmp_path / "sessions.jsonl").read_text(encoding="utf-8").strip().split("\n")
    assert len(lines) == info.planned_sessions >= info.scheduled_sessions
    cfg = json.loads((tmp_path / "k6-config.json").read_text(encoding="utf-8"))
    scen = cfg["options"]["scenarios"]["rag_sessions"]
    assert scen["executor"] == "ramping-arrival-rate" and scen["timeUnit"] == "1h"
    assert scen["preAllocatedVUs"] == scen["maxVUs"] == info.pre_allocated_vus
    assert cfg["target"]["stream"] == "sse"
    assert (tmp_path / "scenario.json").exists() and (tmp_path / "plan-meta.json").exists()


def test_planned_sessions_capped(tmp_path, pack):
    sc = make_scenario(population={"users": 50_000}, k6={"max_planned_sessions": 150})
    assert compile_plan(sc, pack, tmp_path).planned_sessions == 150


def test_vus_override_and_cap(tmp_path, pack):
    assert compile_plan(make_scenario(k6={"vus": 77}), pack, tmp_path).pre_allocated_vus == 77
    sc = make_scenario(population={"users": 1_000_000}, k6={"max_vus_cap": 500, "max_planned_sessions": 100})
    assert compile_plan(sc, pack, tmp_path).pre_allocated_vus == 500


def test_persona_for_is_deterministic():
    arch = {"formal": 1.0, "girias": 1.0}
    net = {"wifi": 1.0}
    assert persona_for(5, 1, arch, net) == persona_for(5, 1, arch, net)
    assert persona_for(5, 1, arch, net) != persona_for(6, 1, arch, net)


def test_active_users_weighted_by_activity():
    import random

    arch = {"power_user": 0.5, "formal": 0.5}
    rng = random.Random(0)
    picks = [pick_active_user(10_000, 3, arch, {"wifi": 1.0}, rng).archetype for _ in range(4000)]
    share = picks.count("power_user") / len(picks)
    ratio = ARCHETYPE_TRAITS["power_user"]["activity"] / ARCHETYPE_TRAITS["formal"]["activity"]
    assert share == pytest.approx(ratio / (ratio + 1), abs=0.04)
