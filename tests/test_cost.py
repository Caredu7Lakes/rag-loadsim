import pytest
from pydantic import ValidationError

from ragsim.config import CostCfg
from ragsim.cost import apply_costs, summarize_cost
from ragsim.metrics import Record

from .conftest import make_scenario

PRICES = {"chat_input_per_1m": 1.0, "chat_output_per_1m": 4.0, "embedding_per_1m": 0.1}


def _rec(it, turn, outcome="ok", q=40, a=80, uin=None, uout=None, t=1.0, kind="normal", **kw):
    return Record(
        request_id="r",
        session_id=f"it{it}",
        user_id="u",
        archetype="casual",
        network="wifi",
        kind=kind,
        intent_id=None,
        attack_id=None,
        attack_category=None,
        sim_t=t,
        intended_s=t,
        done_s=t + 1,
        latency_e2e_s=1,
        service_s=1,
        ttft_s=None,
        attempts=1,
        status=200,
        outcome=outcome,
        answer_chars=a,
        query_chars=q,
        iteration=it,
        turn=turn,
        input_tokens=uin,
        output_tokens=uout,
        **kw,
    )


def test_estimate_uses_fixed_overhead_history_and_embeddings():
    cfg = CostCfg(prices=PRICES, estimate={"fixed_input_tokens": 500, "embedding_calls_per_request": 2})
    r0, r1 = _rec(1, 0), _rec(1, 1)
    apply_costs([r1, r0], cfg)  # ordem embaralhada: o histórico segue o turno
    assert r0.input_tokens == 500 + 10 and r0.output_tokens == 20 and r0.embedding_tokens == 20
    assert r1.input_tokens == 500 + (40 + 40 + 80) // 4  # histórico do turno 0 entra no turno 1
    assert r0.tokens_source == "estimated"
    assert r0.cost == pytest.approx((510 * 1 + 20 * 4 + 20 * 0.1) / 1e6)


def test_measured_usage_wins_and_failures_cost_nothing():
    cfg = CostCfg(prices=PRICES)
    ok, fail = _rec(1, 0, uin=1000, uout=200), _rec(2, 0, outcome="http_5xx")
    apply_costs([ok, fail], cfg)
    assert ok.tokens_source == "measured" and ok.cost == pytest.approx((1000 + 800 + 10 * 0.1) / 1e6)
    assert fail.cost is None


def test_summary_projection_steps_and_tpm():
    sc = make_scenario(population={"users": 1000}, cost={"prices": PRICES, "tpm_limit": 1000})
    recs = [_rec(i, 0, t=10.0 + i, uin=300, uout=100) for i in range(10)] + [_rec(99, 0, outcome="timeout")]
    out = summarize_cost(recs, sc, [{"index": 0, "start_s": 0, "end_s": 60}])
    assert out["tokens_source"] == "measured" and out["billed_requests"] == 10
    assert out["unobservable_requests"] == 1
    per_session = out["total"] / 11
    assert out["projection"]["per_day"] == pytest.approx(per_session * 1000)
    assert out["per_step"][0]["tokens_per_min"] == 4000 and out["per_step"][0]["tpm_limit_pct"] == 400.0
    assert summarize_cost(recs, make_scenario(), []) is None


def test_prices_are_mandatory_and_non_negative():
    with pytest.raises(ValidationError):
        CostCfg()
    with pytest.raises(ValidationError):
        CostCfg(prices={**PRICES, "chat_input_per_1m": -1})
