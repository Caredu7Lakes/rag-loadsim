"""CLI: compile → (k6 run) → analyze; `run` encadeia os três. Também: sample, mock-server.

Códigos de saída: 0 ok | 1 SLO violado | 2 erro de configuração/execução | 3 rodada inválida (gargalo no gerador).
"""

from __future__ import annotations

import argparse
import json
import os
import random
import shutil
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path

from pydantic import ValidationError

from ragsim import templates
from ragsim.analyzer import build_records, iter_k6_records, k6_meta, load_plan, time_bounds
from ragsim.collectors import server as srv
from ragsim.config import Scenario, load_scenario
from ragsim.corpus import QueryGenerator, load_pack
from ragsim.cost import summarize_cost
from ragsim.metrics import evaluate_slo, summarize, summarize_steps, validity_issues
from ragsim.personas import build_population
from ragsim.planner import compile_plan
from ragsim.report import write_run

K6_SCRIPT = Path(__file__).resolve().parent / "k6" / "ragsim.ts"  # empacotado junto (pip install)
RECORDS_FILE = "k6-records.log"
SUMMARY_FILE = "k6-summary.json"
# Flags que o ragsim já passa ao k6 e das quais o analyze depende; sobrescrevê-las zera a coleta.
K6_RESERVED_FLAGS = ("--console-output", "--log-format")


def _err(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def _scenario(args: argparse.Namespace) -> Scenario:
    sc = load_scenario(args.scenario)
    updates: dict = {}
    if getattr(args, "users", None):
        updates["population"] = sc.population.model_copy(update={"users": args.users})
    if getattr(args, "compression", None):
        updates["traffic"] = sc.traffic.model_copy(update={"compression": args.compression})
    return sc.model_copy(update=updates) if updates else sc


def _plan_dir(args: argparse.Namespace, name: str) -> Path:
    return Path(args.plan_dir) if getattr(args, "plan_dir", None) else Path("build") / name


def _cmd_compile(args: argparse.Namespace) -> int:
    sc = _scenario(args)
    info = compile_plan(sc, load_pack(sc.pack), _plan_dir(args, sc.name))
    print(json.dumps(asdict(info), indent=2, ensure_ascii=False))
    if info.scheduled_sessions < info.expected_sessions * 0.95:
        _err("aviso: arredondamento da curva perdeu >5% das sessões; reduza k6.stage_sim_s")
    return 0


def k6_command(plan_dir: Path, k6_bin: str, extra: list[str]) -> tuple[list[str], dict[str, str]]:
    """Comando k6 e variáveis de ambiente. open() no k6 resolve caminhos relativos ao script."""
    plan_abs = plan_dir.resolve()
    try:
        rel = os.path.relpath(plan_abs, K6_SCRIPT.parent).replace(os.sep, "/")
    except ValueError:  # Windows: plano em outra unidade de disco — usa caminho absoluto
        rel = plan_abs.as_posix()
    env = {
        **os.environ,
        "RAGSIM_PLAN_DIR": rel,
        "RAGSIM_SUMMARY_PATH": str(plan_abs / SUMMARY_FILE),
    }
    cmd = [
        k6_bin,
        "run",
        "--log-format",
        "raw",
        "--console-output",
        str(plan_abs / RECORDS_FILE),
        *extra,
        str(K6_SCRIPT),
    ]
    return cmd, env


def _analyze(
    plan_dir: Path,
    records: list[Path],
    summaries: list[Path],
    out: str | None,
    host: list[Path] | None = None,
    caddy: list[Path] | None = None,
    cloudwatch: list[Path] | None = None,
    app_logs: list[Path] | None = None,
) -> int:
    sc, sessions = load_plan(plan_dir)
    raw = list(iter_k6_records(p for p in records if p.exists()))
    recs = build_records(sc, sessions, raw)
    plan_meta = json.loads((plan_dir / "plan-meta.json").read_text(encoding="utf-8"))
    meta = {
        "scenario": sc.name,
        "seed": sc.seed,
        "run_id": plan_meta.get("run_id"),
        "mode": sc.traffic.mode,
        "users": sc.population.users,
        "simulated_hours": sc.traffic.days * 24 if sc.traffic.mode == "nhpp" else None,
        "compression": sc.traffic.compression,
        "planned_sessions": plan_meta["planned_sessions"],
        **k6_meta(summaries),
    }
    if meta.get("iterations") and meta["iterations"] > plan_meta["planned_sessions"]:
        meta["plan_recycled"] = True
    s = summarize(recs, meta)
    windows = plan_meta.get("steps") or []
    if windows:
        s["steps"] = summarize_steps(recs, windows, sc.slo)
    cost = summarize_cost(recs, sc, windows)
    if cost is not None:
        s["cost"] = cost
    bounds = time_bounds(sessions, raw)
    server_inputs = any([host, caddy, cloudwatch, app_logs])
    if bounds and server_inputs:
        s["server"] = srv.summarize_server(
            bounds[0],
            bounds[1],
            windows,
            host=srv.load_host(host) if host else None,
            caddy=srv.load_caddy(caddy, sc.target.url, sc.k6.synthetic_header, meta["run_id"]) if caddy else None,
            cloudwatch=srv.load_cloudwatch(cloudwatch) if cloudwatch else None,
            log_counts=srv.count_log_patterns(app_logs, sc.analysis.log_patterns) if app_logs else None,
        )
    violations = evaluate_slo(s, sc.slo)
    if meta.get("thresholds_failed"):
        violations.append("aborto automático do k6 disparado: " + "; ".join(meta["thresholds_failed"]))
    issues = validity_issues(s)
    run_dir = write_run(out or sc.output_dir, recs, s, violations, issues)
    print((run_dir / "report.md").read_text(encoding="utf-8"))
    _err(f"artefatos em: {run_dir}")
    if issues:
        return 3
    return 1 if violations else 0


def _paths(values: list[str] | None) -> list[Path] | None:
    return [Path(v) for v in values] if values else None


def _cmd_analyze(args: argparse.Namespace) -> int:
    plan_dir = Path(args.plan_dir)
    records = [Path(p) for p in args.records] if args.records else [plan_dir / RECORDS_FILE]
    summaries = [Path(p) for p in args.summary] if args.summary else [plan_dir / SUMMARY_FILE]
    return _analyze(
        plan_dir,
        records,
        summaries,
        args.out,
        host=_paths(args.host),
        caddy=_paths(args.caddy),
        cloudwatch=_paths(args.cloudwatch),
        app_logs=_paths(args.app_log),
    )


def _cmd_export_sampler(args: argparse.Namespace) -> int:
    src = Path(srv.__file__).with_name("host_sampler.py")
    dest = Path(args.dest)
    if dest.is_dir():
        dest = dest / src.name
    shutil.copyfile(src, dest)
    print(dest)
    return 0


def _cmd_init(args: argparse.Namespace) -> int:
    target = Path(args.dir)
    files = {target / "scenario.yaml": templates.SCENARIO, target / "pack.yaml": templates.PACK}
    existing = [str(f) for f in files if f.exists()]
    if existing:
        _err(f"já existe(m): {', '.join(existing)} — nada foi sobrescrito")
        return 2
    target.mkdir(parents=True, exist_ok=True)
    for path, body in files.items():
        path.write_text(body, encoding="utf-8")
        print(f"NOVO  {path}")
    return 0


def _cmd_run(args: argparse.Namespace) -> int:
    k6_bin = shutil.which(args.k6 or "k6")
    if k6_bin is None:
        _err("k6 não encontrado no PATH (instale: winget install k6 --source winget)")
        return 2
    sc = _scenario(args)
    plan_dir = _plan_dir(args, sc.name)
    info = compile_plan(sc, load_pack(sc.pack), plan_dir)
    _err(
        f"plano: {info.planned_sessions} sessões distintas, ~{info.scheduled_sessions:.0f} agendadas, "
        f"{info.pre_allocated_vus} VUs, {info.real_duration_s:.0f} s"
    )
    for stale in (plan_dir / RECORDS_FILE, plan_dir / SUMMARY_FILE):
        stale.unlink(missing_ok=True)
    cmd, env = k6_command(plan_dir, k6_bin, args.k6_args or [])
    proc = subprocess.run(cmd, env=env, check=False)  # noqa: S603 — argv explícito, sem shell
    if proc.returncode == 99:
        _err("k6: limite de aborto atingido (thresholds) — esperado ao passar do joelho")
    elif proc.returncode != 0:
        _err(f"k6 terminou com código {proc.returncode}")
    _err("dica: rode `ragsim analyze` com --host/--caddy/--cloudwatch/--app-log para cruzar com o servidor")
    return _analyze(plan_dir, [plan_dir / RECORDS_FILE], [plan_dir / SUMMARY_FILE], args.out)


def _cmd_sample(args: argparse.Namespace) -> int:
    sc = load_scenario(args.scenario)
    pack = load_pack(sc.pack)
    seed = args.seed if args.seed is not None else sc.seed
    rng = random.Random(seed)
    gen = QueryGenerator(pack, sc.attack_rate_non_attacker)
    for p in build_population(args.n, seed, sc.population.archetypes, sc.client.network_profiles):
        for q in gen.plan_session(p, rng.randint(1, 3), rng).queries:
            tag = q.attack.attack_id if q.attack else (q.intent_id or "-")
            line = {"arch": p.archetype, "kind": q.kind, "tag": tag, "text": q.text[:200]}
            print(json.dumps(line, ensure_ascii=False))
    return 0


def _cmd_mock_server(args: argparse.Namespace) -> int:
    import uvicorn

    from ragsim.mock_rag import MockRagConfig
    from ragsim.mock_server import create_app

    cfg = MockRagConfig(
        workers=args.workers,
        max_queue=args.max_queue,
        vulnerable=not args.safe,
        guardrails=not args.no_guardrails,
        time_scale=args.time_scale,
    )
    app = create_app(load_pack(args.pack), args.canary, cfg, seed=args.seed)
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="ragsim", description="Simulador de tráfego de produção para RAG (k6)")
    sub = p.add_subparsers(dest="cmd", required=True)

    def _common(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("scenario")
        sp.add_argument("--users", type=int)
        sp.add_argument("--compression", type=float)
        sp.add_argument("--plan-dir")

    c = sub.add_parser("compile", help="gera o plano (sessions.jsonl + k6-config.json)")
    _common(c)
    c.set_defaults(func=_cmd_compile)

    r = sub.add_parser(
        "run",
        help="compile + k6 run + analyze",
        epilog="Argumentos após `--` vão para o k6. Ex.: ragsim run cenario.yaml --out runs -- --quiet",
    )
    _common(r)
    r.add_argument("--k6", help="caminho do binário k6")
    r.add_argument("--out", help="diretório dos relatórios (padrão: output_dir do cenário)")
    r.set_defaults(func=_cmd_run, k6_args=[])

    a = sub.add_parser("analyze", help="aplica o oráculo aos registros do k6")
    a.add_argument("plan_dir")
    a.add_argument("--records", nargs="+", help="um ou mais k6-records.log (várias instâncias)")
    a.add_argument("--summary", nargs="+", help="um ou mais k6-summary.json (várias instâncias)")
    a.add_argument("--host", nargs="+", help="host.jsonl do host_sampler (VM)")
    a.add_argument("--caddy", nargs="+", help="log de acesso JSON do Caddy")
    a.add_argument("--cloudwatch", nargs="+", help="JSONs de `aws cloudwatch get-metric-statistics`")
    a.add_argument("--app-log", nargs="+", help="log da aplicação exportado da janela do teste")
    a.add_argument("--out")
    a.set_defaults(func=_cmd_analyze)

    e = sub.add_parser("export-sampler", help="copia o host_sampler.py (stdlib) para levar à VM")
    e.add_argument("dest")
    e.set_defaults(func=_cmd_export_sampler)

    i = sub.add_parser("init", help="cria loadtest/ (scenario.yaml + pack.yaml) no repo do projeto alvo")
    i.add_argument("dir")
    i.set_defaults(func=_cmd_init)

    s = sub.add_parser("sample", help="mostra perguntas geradas (sem enviar)")
    s.add_argument("scenario")
    s.add_argument("-n", type=int, default=20)
    s.add_argument("--seed", type=int)
    s.set_defaults(func=_cmd_sample)

    m = sub.add_parser("mock-server", help="sobe o RAG mock via HTTP")
    m.add_argument("--pack", required=True)
    m.add_argument("--host", default="127.0.0.1")
    m.add_argument("--port", type=int, default=8088)
    m.add_argument("--workers", type=int, default=32)
    m.add_argument("--max-queue", type=int, default=256)
    m.add_argument("--canary", default="CANARY-7f3a9c")
    m.add_argument("--seed", type=int, default=0)
    m.add_argument("--time-scale", type=float, default=1.0)
    m.add_argument("--safe", action="store_true", help="LLM não obedece instruções injetadas")
    m.add_argument("--no-guardrails", action="store_true")
    m.set_defaults(func=_cmd_mock_server)
    return p


def split_k6_args(argv: list[str]) -> tuple[list[str], list[str]]:
    """Separa no primeiro `--`: antes é do ragsim, depois é repassado ao k6.

    O corte é feito antes do argparse porque `nargs=REMAINDER` engole as opções do ragsim que
    vêm depois do cenário (ex.: `run x.yaml --out runs` virava `k6 --out runs`).
    """
    if "--" not in argv:
        return argv, []
    i = argv.index("--")
    return argv[:i], argv[i + 1 :]


def main(argv: list[str] | None = None) -> int:
    own, k6_extra = split_k6_args(list(sys.argv[1:] if argv is None else argv))
    parser = build_parser()
    args = parser.parse_args(own)
    if k6_extra:
        if args.cmd != "run":
            parser.error("argumentos após `--` só valem para `ragsim run` (são repassados ao k6)")
        clash = sorted({a.split("=", 1)[0] for a in k6_extra} & set(K6_RESERVED_FLAGS))
        if clash:
            parser.error(f"{', '.join(clash)} é controlado pelo ragsim (o analyze lê essa saída do k6)")
        args.k6_args = k6_extra
    try:
        return args.func(args)
    except (ValidationError, ValueError, FileNotFoundError) as exc:
        _err(f"erro de configuração: {exc}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
