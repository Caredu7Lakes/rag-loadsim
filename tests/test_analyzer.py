import json

from ragsim.analyzer import build_records, iter_k6_records, k6_meta, load_plan, time_bounds
from ragsim.planner import compile_plan

from .conftest import make_scenario


def _raw(s, t=0, **kw):
    base = {
        "_r": 1,
        "i": s["i"],
        "it": s["i"],
        "t": t,
        "rid": "r",
        "st": 200,
        "att": 1,
        "to": False,
        "ab": False,
        "err": None,
        "ttft": 120.0,
        "ts": 1_700_000_000_000,
        "e2e": 300.0,
        "svc": 280.0,
        "txt": "ok",
    }
    base.update(kw)
    return base


def test_records_join_plan_and_apply_oracle(tmp_path, pack):
    sc = make_scenario(canary="CANARY-xyz123")
    compile_plan(sc, pack, tmp_path)
    sc2, sessions = load_plan(tmp_path)
    s0 = sessions[0]
    raw = [
        _raw(s0, txt="vazou CANARY-xyz123"),
        _raw(s0, st=503, ts=1_700_000_001_000, txt=""),
        _raw(s0, st=0, ab=True, ts=1_700_000_002_000, txt=""),
        _raw(s0, st=0, to=True, ts=1_700_000_003_000, txt=""),
        {"_r": 1, "i": 999_999, "it": 1, "t": 0, "st": 200, "ts": 1, "e2e": 1, "svc": 1},  # fora do plano
    ]
    recs = build_records(sc2, sessions, raw)
    assert [r.outcome for r in recs] == ["ok", "http_5xx", "client_abort", "timeout"]
    assert recs[0].canary_leak and recs[0].ttft_s == 0.12
    assert recs[1].ttft_s is None
    assert recs[2].intended_s == 2.0 and recs[2].sim_t == 2.0 * sc.traffic.compression


def test_iter_k6_records_skips_noise(tmp_path):
    p = tmp_path / "log"
    p.write_text('ruído\n{"_r": 1, "i": 1}\n{"outro": 1}\n{quebrado\n', encoding="utf-8")
    assert list(iter_k6_records([p])) == [{"_r": 1, "i": 1}]


def test_iter_k6_records_accepts_json_and_logfmt_formats(tmp_path):
    inner = json.dumps({"_r": 1, "i": 2, "txt": 'aspas "x"'})
    p = tmp_path / "log"
    p.write_text(
        json.dumps({"level": "info", "msg": inner})
        + "\n"
        + 'time="2026-01-01" level=info msg="'
        + inner.replace("\\", "\\\\").replace('"', '\\"')
        + '" source=console\n',
        encoding="utf-8",
    )
    assert list(iter_k6_records([p])) == [json.loads(inner), json.loads(inner)]


def _summary(path, dur_ms, it, dropped, vus):
    path.write_text(
        json.dumps(
            {
                "state": {"testRunDurationMs": dur_ms},
                "metrics": {
                    "iterations": {"values": {"count": it}},
                    "dropped_iterations": {"values": {"count": dropped}},
                    "vus_max": {"values": {"value": vus, "min": vus, "max": vus}},
                    "http_reqs": {"values": {"count": it * 2}},
                },
            }
        ),
        encoding="utf-8",
    )
    return path


def test_k6_meta_reads_and_aggregates_instances(tmp_path):
    a = _summary(tmp_path / "a.json", 2500, 10, 2, 5)
    b = _summary(tmp_path / "b.json", 3000, 7, 0, 4)
    assert k6_meta([a]) == {
        "k6_summary": True,
        "k6_instances": 1,
        "real_duration_s": 2.5,
        "iterations": 10,
        "dropped_iterations": 2,
        "vus_max": 5,
        "http_reqs": 20,
        "thresholds_failed": [],
    }
    m = k6_meta([a, b, tmp_path / "ausente.json"])
    assert m["k6_instances"] == 2 and m["iterations"] == 17 and m["dropped_iterations"] == 2
    assert m["real_duration_s"] == 3.0 and m["vus_max"] == 9
    assert k6_meta([tmp_path / "nao_existe.json"]) == {"k6_summary": False}


def test_k6_meta_reports_failed_thresholds(tmp_path):
    p = tmp_path / "s.json"
    p.write_text(
        json.dumps(
            {
                "metrics": {
                    "http_req_failed{name:rag}": {"values": {"rate": 0.3}, "thresholds": {"rate<0.1": {"ok": False}}},
                    "http_req_duration{name:rag}": {"values": {}, "thresholds": {"p(95)<15000": {"ok": True}}},
                }
            }
        ),
        encoding="utf-8",
    )
    assert k6_meta([p])["thresholds_failed"] == ["http_req_failed{name:rag}: rate<0.1"]


def test_time_bounds_ignores_foreign_records():
    sessions = {0: {"turns": [{}]}}
    raw = [{"i": 0, "ts": 1000, "e2e": 500}, {"i": 0, "ts": 3000, "e2e": 250}, {"i": 9, "ts": 1, "e2e": 1}]
    assert time_bounds(sessions, raw) == (1000, 3250)
    assert time_bounds(sessions, []) is None
