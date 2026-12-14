import json

import pytest

from ragsim.collectors import host_sampler as hs
from ragsim.collectors import server as srv

STAT_A = "cpu  100 0 50 800 50 0 0 0 0 0\ncpu0 1 2 3\n"
STAT_B = "cpu  200 0 100 850 60 0 0 40 0 0\n"
MEMINFO = "MemTotal:  931000 kB\nMemAvailable: 400000 kB\nSwapTotal: 2097148 kB\nSwapFree: 1997148 kB\n"


def test_cpu_percentages_include_steal_and_iowait():
    a, b = hs.read_cpu_times(STAT_A), hs.read_cpu_times(STAT_B)
    pct = hs.cpu_percentages(a, b)
    # total delta = 100+50+50+10+40 = 250; ocioso delta = 50+10 = 60 -> 76%
    assert pct == {"cpu_pct": 76.0, "iowait_pct": 4.0, "steal_pct": 16.0}
    assert hs.cpu_percentages(b, b)["cpu_pct"] == 0.0


def test_meminfo_and_sizes():
    m = hs.parse_meminfo(MEMINFO)
    assert m == {"mem_total_mb": 909.2, "mem_avail_mb": 390.6, "swap_used_mb": 97.7}
    assert hs.parse_size_mb("150MiB") == pytest.approx(157.2864)
    assert hs.parse_size_mb("1.5GB") == 1500.0 and hs.parse_size_mb("x") is None


def test_docker_stats_parsing():
    out = '{"Name":"moshe18-backend","CPUPerc":"35.20%","MemUsage":"210.5MiB / 909.4MiB","MemPerc":"23.15%"}\nlixo\n'
    [c] = hs.parse_docker_stats(out)
    assert c["name"] == "moshe18-backend" and c["cpu_pct"] == 35.2 and c["mem_pct"] == 23.15
    assert c["mem_mb"] == pytest.approx(220.72, rel=1e-3)


@pytest.mark.skipif(not hs.PROC.joinpath("stat").exists(), reason="amostrador lê /proc (só Linux, roda na VM)")
def test_sampler_runs_on_this_host(tmp_path):
    out = tmp_path / "host.jsonl"
    assert hs.main(["--interval", "0.05", "--duration", "0.1", "--out", str(out), "--no-docker"]) == 0
    sample = json.loads(out.read_text().splitlines()[0])
    assert {"ts", "cpu_pct", "mem_avail_mb", "swap_used_mb", "load1"} <= set(sample)


def test_sampler_refuses_non_linux_host(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(hs, "PROC", tmp_path / "sem_proc")
    out = tmp_path / "host.jsonl"
    assert hs.main(["--interval", "0.05", "--duration", "0.1", "--out", str(out), "--no-docker"]) == 2
    assert "VM Linux" in capsys.readouterr().err and not out.exists()


def _caddy_line(ts, uri, dur, status, run=None):
    headers = {"User-Agent": ["k6"]}
    if run:
        headers["X-Ragsim-Run"] = [run]
    return json.dumps(
        {
            "level": "info",
            "ts": ts,
            "logger": "http.log.access",
            "msg": "handled request",
            "request": {"uri": uri, "headers": headers},
            "duration": dur,
            "status": status,
        }
    )


def test_caddy_split_synthetic_vs_real(tmp_path):
    p = tmp_path / "access.json"
    p.write_text(
        "\n".join(
            [
                _caddy_line(1000.0, "/api/regras/perguntar", 2.5, 200, "run-1"),
                _caddy_line(1001.0, "/api/regras/perguntar", 3.0, 503, "run-1"),
                _caddy_line(1002.0, "/api/regras/perguntar", 9.0, 200, "outro-run"),
                _caddy_line(1003.0, "/webhook", 0.4, 200),
                "não-json",
            ]
        ),
        encoding="utf-8",
    )
    synth, real = srv.load_caddy([p], "https://h/api/regras/perguntar", "x-ragsim-run", "run-1")
    assert [s["status"] for s in synth] == [200, 503] and synth[0]["ts"] == 1_000_000.0
    assert [r["path"] for r in real] == ["/webhook"]  # run diferente não é real nem sintético deste teste


def test_cloudwatch_and_log_patterns(tmp_path):
    cw = tmp_path / "credit.json"
    cw.write_text(
        json.dumps(
            {
                "Label": "CPUCreditBalance",
                "Datapoints": [
                    {"Timestamp": "2026-12-15T05:05:00Z", "Average": 40.0, "Unit": "Count"},
                    {"Timestamp": "2026-12-15T05:00:00+00:00", "Average": 55.5, "Unit": "Count"},
                ],
            }
        ),
        encoding="utf-8",
    )
    series = srv.load_cloudwatch([cw])
    assert [v for _, v in series["CPUCreditBalance"]] == [55.5, 40.0]
    log = tmp_path / "app.log"
    log.write_text("ok\nopenai RateLimitError 429\nasyncpg TimeoutError\n429 de novo\n", encoding="utf-8")
    assert srv.count_log_patterns([log], {"rl": r"429", "db": r"(?i)timeout"}) == {"rl": 2, "db": 1}


def test_summarize_server_aligns_windows():
    t0 = 1_000_000.0
    host = [
        {
            "ts": t0 + 10_000,
            "cpu_pct": 20.0,
            "mem_avail_mb": 500.0,
            "swap_used_mb": 0.0,
            "load1": 0.5,
            "containers": [{"name": "api", "cpu_pct": 30.0, "mem_mb": 200.0}],
        },
        {"ts": t0 + 70_000, "cpu_pct": 90.0, "mem_avail_mb": 120.0, "swap_used_mb": 300.0, "load1": 2.0},
    ]
    synth = [
        {"ts": t0 + 5_000, "duration_s": 1.0, "status": 200, "path": "/a"},
        {"ts": t0 + 65_000, "duration_s": 6.0, "status": 200, "path": "/a"},
    ]
    real = [{"ts": t0 + 66_000, "duration_s": 0.3, "status": 502, "path": "/webhook"}]
    windows = [{"index": 0, "start_s": 0, "end_s": 60}, {"index": 1, "start_s": 60, "end_s": 120}]
    out = srv.summarize_server(
        t0,
        t0 + 120_000,
        windows,
        host=host,
        caddy=(synth, real),
        cloudwatch={"CPUCreditBalance": [(t0, 30.0), (t0 + 60_000, 12.0)]},
        log_counts={"rl": 3},
    )
    assert out["host"]["cpu_max_pct"] == 90.0 and out["host"]["containers"]["api"]["mem_max_mb"] == 200.0
    assert out["caddy_synthetic"]["requests"] == 2 and out["caddy_real"]["total"]["status_5xx"] == 1
    assert out["cloudwatch"]["CPUCreditBalance"]["min"] == 12.0 and out["log_patterns"] == {"rl": 3}
    s0, s1 = out["per_step"]
    assert s0["cpu_max_pct"] == 20.0 and s1["mem_avail_min_mb"] == 120.0
    assert s0["server_p95_ms"] == 1000.0 and s1["server_p95_ms"] == 6000.0 and s1["real_p95_ms"] == 300.0
