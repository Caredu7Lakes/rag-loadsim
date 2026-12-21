import json
from pathlib import Path

import pytest
import yaml

from ragsim import cli
from ragsim.cli import K6_SCRIPT, k6_command, main

from .conftest import PACK_PATH


def _scenario_file(tmp_path: Path, **slo) -> Path:
    sc = {
        "name": "cli",
        "seed": 3,
        "pack": PACK_PATH.as_posix(),
        "population": {"users": 40},
        "traffic": {"compression": 43200},
        "target": {"url": "http://127.0.0.1:9/chat"},
        "k6": {"stage_sim_s": 3600},
        "slo": {"p95_ms": None, "p99_ms": None, "error_rate_max": None, "injection_success_max": None, **slo},
    }
    p = tmp_path / "sc.yaml"
    p.write_text(yaml.safe_dump(sc), encoding="utf-8")
    return p


def _fake_k6_outputs(plan: Path, dropped: int = 0, st: int = 200) -> None:
    sessions = [json.loads(line) for line in (plan / "sessions.jsonl").read_text(encoding="utf-8").splitlines()]
    with (plan / cli.RECORDS_FILE).open("w", encoding="utf-8") as fh:
        fh.write("linha de ruído do k6\n")
        for s in sessions[:5]:
            for t, _ in enumerate(s["turns"]):
                fh.write(
                    json.dumps(
                        {
                            "_r": 1,
                            "i": s["i"],
                            "it": s["i"],
                            "t": t,
                            "rid": "x",
                            "st": st,
                            "att": 1,
                            "to": False,
                            "ab": False,
                            "ts": 1_000 + t,
                            "e2e": 200,
                            "svc": 180,
                            "ttft": 90,
                            "txt": "ok",
                        }
                    )
                    + "\n"
                )
    (plan / cli.SUMMARY_FILE).write_text(
        json.dumps(
            {
                "state": {"testRunDurationMs": 1000},
                "metrics": {
                    "iterations": {"values": {"count": 5}},
                    "dropped_iterations": {"values": {"count": dropped}},
                },
            }
        ),
        encoding="utf-8",
    )


def test_compile_then_analyze_ok(tmp_path, capsys):
    sc = _scenario_file(tmp_path)
    plan = tmp_path / "plan"
    assert main(["compile", str(sc), "--plan-dir", str(plan)]) == 0
    info = json.loads(capsys.readouterr().out)
    assert info["planned_sessions"] > 0 and (plan / "k6-config.json").exists()
    _fake_k6_outputs(plan)
    assert main(["analyze", str(plan), "--out", str(tmp_path / "runs")]) == 0
    assert list((tmp_path / "runs").glob("cli-*/report.md"))


def test_analyze_exit_codes_for_slo_and_validity(tmp_path):
    plan = tmp_path / "plan"
    main(["compile", str(_scenario_file(tmp_path, error_rate_max=0.01)), "--plan-dir", str(plan)])
    _fake_k6_outputs(plan, st=503)
    assert main(["analyze", str(plan), "--out", str(tmp_path / "r1")]) == 1
    _fake_k6_outputs(plan, dropped=4)
    assert main(["analyze", str(plan), "--out", str(tmp_path / "r2")]) == 3


def test_invalid_run_report_does_not_claim_slo_met(tmp_path):
    plan = tmp_path / "plan"
    main(["compile", str(_scenario_file(tmp_path, error_rate_max=0.01)), "--plan-dir", str(plan)])
    _fake_k6_outputs(plan, dropped=4)
    out = tmp_path / "r"
    assert main(["analyze", str(plan), "--out", str(out)]) == 3
    report = next(out.rglob("report.md")).read_text(encoding="utf-8")
    assert "Rodada inválida" in report
    assert "SLOs atendidos" not in report and "SLOs não avaliados" in report


def test_split_k6_args():
    assert cli.split_k6_args(["run", "x.yaml", "--out", "runs"]) == (["run", "x.yaml", "--out", "runs"], [])
    assert cli.split_k6_args(["run", "x.yaml", "--", "--vus", "1", "--", "a"]) == (
        ["run", "x.yaml"],
        ["--vus", "1", "--", "a"],
    )


def _capture_run(monkeypatch) -> dict:
    seen: dict = {}

    def fake_run(args):
        seen["out"], seen["k6_args"] = args.out, args.k6_args
        return 0

    monkeypatch.setattr(cli, "_cmd_run", fake_run)
    return seen


def test_run_out_after_scenario_is_ragsim_option(tmp_path, monkeypatch):
    # regressão: nargs=REMAINDER mandava `--out runs` para o k6 (CI: "invalid output type 'runs'")
    seen = _capture_run(monkeypatch)
    assert main(["run", "x.yaml", "--out", str(tmp_path / "runs")]) == 0
    assert seen == {"out": str(tmp_path / "runs"), "k6_args": []}


def test_run_forwards_only_args_after_double_dash(tmp_path, monkeypatch):
    seen = _capture_run(monkeypatch)
    assert main(["run", "x.yaml", "--out", "runs", "--", "--quiet", "--out", "json=k6.json"]) == 0
    assert seen == {"out": "runs", "k6_args": ["--quiet", "--out", "json=k6.json"]}


@pytest.mark.parametrize("flag", ["--console-output", "--log-format=json"])
def test_run_rejects_k6_flags_owned_by_ragsim(monkeypatch, flag):
    _capture_run(monkeypatch)
    with pytest.raises(SystemExit) as exc:
        main(["run", "x.yaml", "--", flag, "x"])
    assert exc.value.code == 2


def test_double_dash_only_valid_for_run():
    with pytest.raises(SystemExit) as exc:
        main(["sample", "x.yaml", "--", "--quiet"])
    assert exc.value.code == 2


def test_run_without_k6_returns_2(tmp_path, monkeypatch):
    monkeypatch.setattr(cli.shutil, "which", lambda _name: None)
    assert main(["run", str(_scenario_file(tmp_path))]) == 2


def test_invalid_scenario_returns_2(tmp_path):
    bad = tmp_path / "bad.yaml"
    bad.write_text("name: x\npack: nao_existe.yaml\ntarget: {url: 'http://a/b'}\n", encoding="utf-8")
    assert main(["compile", str(bad)]) == 2


def test_k6_command_paths(tmp_path):
    cmd, env = k6_command(tmp_path / "plan", "k6", ["--quiet"])
    assert cmd[:4] == ["k6", "run", "--log-format", "raw"]
    assert cmd[-1] == str(K6_SCRIPT) and "--quiet" in cmd
    resolved = (K6_SCRIPT.parent / env["RAGSIM_PLAN_DIR"]).resolve()
    assert resolved == (tmp_path / "plan").resolve()
    assert "\\" not in env["RAGSIM_PLAN_DIR"]
    assert env["RAGSIM_SUMMARY_PATH"].endswith(cli.SUMMARY_FILE)


def test_init_creates_valid_loadtest_and_refuses_overwrite(tmp_path, capsys):
    from ragsim.config import load_scenario
    from ragsim.corpus import load_pack

    dest = tmp_path / "loadtest"
    assert main(["init", str(dest)]) == 0
    sc = load_scenario(dest / "scenario.yaml")
    assert sc.traffic.mode == "steps" and sc.k6.abort is not None
    pack = load_pack(sc.pack)
    assert pack.attacks.custom[0].id == "dados_de_outro_usuario"
    assert main(["init", str(dest)]) == 2


def test_export_sampler_copies_stdlib_script(tmp_path):
    assert main(["export-sampler", str(tmp_path)]) == 0
    text = (tmp_path / "host_sampler.py").read_text(encoding="utf-8")
    assert "import ragsim" not in text and "def main" in text


def test_k6_script_is_packaged_with_python():
    assert K6_SCRIPT.exists() and K6_SCRIPT.with_name("lib.ts").exists()
    assert K6_SCRIPT.parent.parent.name == "ragsim"
