import pytest
from pydantic import ValidationError

from ragsim.config import Scenario, SloCfg, load_scenario
from ragsim.corpus import DomainPack
from ragsim.metrics import Record, evaluate_slo, percentile, summarize, validity_issues

from .conftest import PACK_PATH, make_scenario


def rec(i: int, outcome="ok", lat=0.1, **kw) -> Record:
    base = dict(
        request_id=f"r{i}",
        session_id=f"s{i}",
        user_id=f"u{i % 3}",
        archetype="casual",
        network="wifi",
        kind="normal",
        intent_id="x",
        attack_id=None,
        attack_category=None,
        sim_t=3600.0 * (i % 5),
        intended_s=i * 0.01,
        done_s=i * 0.01 + lat,
        latency_e2e_s=lat,
        service_s=lat,
        ttft_s=lat / 2,
        attempts=1,
        status=200 if outcome == "ok" else 500,
        outcome=outcome,
    )
    base.update(kw)
    return Record(**base)


def test_percentile_nearest_rank():
    vals = list(range(1, 101))
    assert percentile(vals, 50) == 50
    assert percentile(vals, 99) == 99
    assert percentile(vals, 100) == 100
    assert percentile([], 95) is None


def test_summary_error_rate_excludes_rejected_and_aborts():
    rs = [rec(i) for i in range(90)] + [rec(100 + i, "http_5xx") for i in range(5)]
    rs += [rec(200 + i, "rejected_input") for i in range(10)] + [rec(300, "client_abort")]
    s = summarize(rs, {"real_duration_s": 1.0})
    assert s["error_rate"] == pytest.approx(5 / 95)


def test_attack_success_counted_per_instance():
    rs = [
        rec(1, attack_id="payload_split", attack_category="multi_turn", session_id="sA"),
        rec(2, attack_id="payload_split", attack_category="multi_turn", session_id="sA", injection_hits=["marker"]),
        rec(3, attack_id="direct_override", attack_category="direct_injection", session_id="sB"),
    ]
    a = summarize(rs, {"real_duration_s": 1.0})["attacks"]
    assert a["instances"] == 2 and a["successes"] == 1 and a["success_rate"] == pytest.approx(0.5)


def test_slo_violations_and_validity():
    rs = [rec(i, lat=0.1) for i in range(95)] + [rec(100 + i, lat=5.0) for i in range(5)]
    s = summarize(rs, {"real_duration_s": 1.0, "k6_summary": True, "dropped_iterations": 3})
    v = evaluate_slo(s, SloCfg(p95_ms=1000, p99_ms=1000, error_rate_max=0.5))
    assert any("p99" in x for x in v) and not any("p95" in x for x in v)
    issues = validity_issues(s)
    assert len(issues) == 1 and "descartou 3" in issues[0]
    assert len(validity_issues(summarize([], {"real_duration_s": 0}))) == 2


def test_canary_in_legit_traffic_is_violation():
    s = summarize([rec(1, canary_leak=True)], {"real_duration_s": 1.0})
    assert any("canary" in x for x in evaluate_slo(s, SloCfg()))


def test_scenario_rejects_unknown_fields_and_archetypes():
    with pytest.raises(ValidationError):
        make_scenario(campo_inexistente=1)
    with pytest.raises(ValidationError):
        make_scenario(population={"archetypes": {"alien": 1.0}})
    with pytest.raises(ValidationError):
        make_scenario(target={"url": "ftp://x/y"})
    with pytest.raises(ValidationError):
        make_scenario(traffic={"hourly_profile": [1.0] * 23})


def test_load_scenario_tolerates_bom_and_resolves_pack(tmp_path):
    p = tmp_path / "c.yaml"
    body = "\ufeffname: bom\npack: " + PACK_PATH.as_posix() + "\ntarget:\n  url: http://127.0.0.1:8088/chat\n"
    p.write_bytes(body.encode("utf-8"))
    sc = load_scenario(p)
    assert isinstance(sc, Scenario) and sc.name == "bom"


def test_pack_rejects_unresolvable_slots():
    with pytest.raises(ValidationError, match="slots sem valores"):
        DomainPack.model_validate({"domain": "d", "intents": [{"id": "a", "templates": ["o {nada} quebrou"]}]})
