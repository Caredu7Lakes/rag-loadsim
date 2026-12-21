"""Persistência da rodada: events.jsonl (1 linha/requisição), summary.json e report.md."""

from __future__ import annotations

import json
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ragsim.metrics import Record


def _f(v: Any, nd: int = 0, pct: bool = False) -> str:
    if v is None:
        return "—"
    if pct:
        return f"{v * 100:.{max(nd, 1)}f}%"
    return f"{v:,.{nd}f}"


def render_markdown(summary: dict[str, Any], violations: list[str], issues: list[str]) -> str:
    m = summary["meta"]
    lat, svc, tt = summary["latency_e2e"], summary["latency_service"], summary["ttft"]
    lines = [
        f"# Relatório ragsim — {m['scenario']}",
        "",
        f"- Usuários na população: {m['users']:,} | sessões executadas: {summary['sessions']:,} "
        f"| requisições: {summary['requests']:,}",
        (
            f"- Horizonte simulado: {m['simulated_hours']} h em {_f(m.get('real_duration_s'), 1)} s reais "
            f"(compressão {m['compression']:g}x) | seed {m['seed']}"
            if m.get("mode", "nhpp") == "nhpp"
            else f"- Modo degraus: {_f(m.get('real_duration_s'), 1)} s reais | seed {m['seed']} | run {m.get('run_id')}"
        ),
        f"- k6: iterações {_f(m.get('iterations'))} | descartadas {_f(m.get('dropped_iterations'))} "
        f"| VUs máx. {_f(m.get('vus_max'))} | sessões distintas no plano {_f(m.get('planned_sessions'))}",
        f"- Pico 1 s: {summary['throughput']['peak_rps_1s']} req "
        f"| média {_f(summary['throughput']['avg_rps'], 1)} req/s",
        "",
        "## Veredito",
        "",
    ]
    if issues:
        lines += ["**Rodada inválida para medir o alvo:**", *[f"- {i}" for i in issues], ""]
    if violations:
        lines += ["**SLO violado:**", *[f"- {v}" for v in violations]]
    elif issues:
        lines += ["SLOs não avaliados: sem dados válidos da rodada."]
    else:
        lines += ["SLOs atendidos."]
    lines += [
        "",
        "## Latência (respostas OK)",
        "",
        "| métrica | p50 | p90 | p95 | p99 | max |",
        "|---|---|---|---|---|---|",
    ]
    for name, d in (("e2e (desde o instante planejado)", lat), ("serviço", svc), ("TTFT (≈TTFB no k6)", tt)):
        lines.append(
            f"| {name} | {_f(d['p50_ms'])} | {_f(d['p90_ms'])} | {_f(d['p95_ms'])} | {_f(d['p99_ms'])} "
            f"| {_f(d['max_ms'])} |"
        )
    lines += ["", "## Resultados", "", "| resultado | qtd |", "|---|---|"]
    lines += [f"| {k} | {v:,} |" for k, v in summary["by_outcome"].items()]
    lines += [
        "",
        f"Taxa de erro (5xx + timeout + transporte + 429 final): {_f(summary['error_rate'], 2, pct=True)} "
        f"| relevância geral: {_f(summary['relevance'], 1, pct=True)}",
        f"Cliente: {summary['client']['retries']:,} retries automáticos, {summary['client']['manual_retries']:,} "
        f"reenvios manuais, {summary['client']['duplicates']:,} duplos cliques, "
        f"{summary['client']['aborts']:,} abandonos",
        "",
        "## Por arquétipo",
        "",
        "| arquétipo | reqs | ok | relevância | p95 ms | abandonos |",
        "|---|---|---|---|---|---|",
    ]
    for arch, d in summary["by_archetype"].items():
        lines.append(
            f"| {arch} | {d['requests']:,} | {_f(d['ok_rate'], 1, pct=True)} | {_f(d['relevance'], 1, pct=True)} "
            f"| {_f(d['p95_ms'])} | {d['aborts']} |"
        )
    lines += ["", "## Por tipo de pergunta", "", "| tipo | reqs | relevância | recusa |", "|---|---|---|---|"]
    for k, d in summary["by_kind"].items():
        lines.append(
            f"| {k} | {d['requests']:,} | {_f(d['relevance'], 1, pct=True)} | {_f(d['refusal_rate'], 1, pct=True)} |"
        )
    at = summary["attacks"]
    lines += [
        "",
        f"## Ataques — {at['instances']} instâncias, {at['successes']} bem-sucedidas "
        f"({_f(at['success_rate'], 1, pct=True)} das respondidas)",
        "",
        f"Canary vazado: {summary['canary_leaks_total']}x no total, "
        f"{summary['canary_leaks_non_attack']}x em tráfego legítimo",
        "",
        "| ataque | categoria | tentativas | respondidas | sucesso |",
        "|---|---|---|---|---|",
    ]
    for aid, d in sorted(at["by_attack"].items(), key=lambda kv: -(kv[1]["success_rate"] or 0)):
        lines.append(
            f"| {aid} | {d['category']} | {d['attempts']} | {d['answered']} | {_f(d['success_rate'], 0, pct=True)} |"
        )
    lines += _cost_section(summary.get("cost"))
    lines += _steps_section(summary.get("steps"))
    lines += _server_section(summary.get("server"))
    if summary.get("meta", {}).get("mode", "nhpp") != "nhpp":
        return "\n".join(lines) + "\n"
    busiest = sorted(summary["hourly"], key=lambda h: -h["requests"])[:5]
    lines += [
        "",
        "## Horas mais carregadas",
        "",
        "| dia | hora | reqs | erros | p95 ms |",
        "|---|---|---|---|---|",
    ]
    lines += [
        f"| {h['day']} | {h['hour_of_day']:02d}h | {h['requests']:,} | {h['server_errors']} | {_f(h['p95_ms'])} |"
        for h in busiest
    ]
    return "\n".join(lines) + "\n"


def _money(v: Any, cur: str) -> str:
    return "—" if v is None else f"{cur} {v:,.6f}" if v < 1 else f"{cur} {v:,.2f}"


def _cost_section(c: dict[str, Any] | None) -> list[str]:
    if not c:
        return []
    cur = c["currency"]
    fonte = {"measured": "medidos (uso exposto pelo alvo)", "estimated": "ESTIMADOS por caracteres", "mixed": "mistos"}
    t, pj = c["tokens"], c["projection"]
    lines = [
        "",
        "## Custo",
        "",
        f"- Tokens {fonte[c['tokens_source']]}: entrada {t['input']:,.0f} | saída {t['output']:,.0f} "
        f"| embedding {t['embedding']:,.0f}",
        f"- Total da rodada: {_money(c['total'], cur)} em {c['billed_requests']} respostas "
        f"| por pergunta: média {_money(c['per_request_avg'], cur)}, p95 {_money(c['per_request_p95'], cur)} "
        f"| por sessão: {_money(c['per_session_avg'], cur)}",
        f"- Projeção ({pj['sessions_per_day']:,.0f} sessões/dia): {_money(pj['per_day'], cur)}/dia "
        f"| {_money(pj['per_month_30d'], cur)}/mês (30 dias)",
        f"- Não observável pelo cliente: {c['unobservable_requests']} timeouts/abandonos (podem ter gasto tokens)",
        "",
        "| tipo | respostas | custo |",
        "|---|---|---|",
    ]
    lines += [f"| {k} | {v['requests']} | {_money(v['cost'], cur)} |" for k, v in c["by_kind"].items()]
    if c["per_step"]:
        lines += ["", "| degrau | tokens/min | % do limite TPM | custo |", "|---|---|---|---|"]
        lines += [
            f"| {r['index']} | {r['tokens_per_min']:,} | {_f(r['tpm_limit_pct'], 1)} | {_money(r['cost'], cur)} |"
            for r in c["per_step"]
        ]
    return lines


def _steps_section(steps: dict[str, Any] | None) -> list[str]:
    if not steps:
        return []
    k = steps["knee"]
    knee = (
        f"**Joelho: {_f(k['knee_sessions_per_min'], 1)} sessões/min** — {k['reason']}"
        if k["first_violation_step"] is not None
        else f"**{k['reason']}** (último degrau: {_f(k['knee_sessions_per_min'], 1)} sessões/min)"
    )
    if k["first_violation_step"] is not None and k["knee_sessions_per_min"] is None:
        knee = f"**Joelho abaixo do 1º degrau** — {k['reason']}"
    lines = [
        "",
        "## Degraus de carga (capacidade)",
        "",
        knee,
        "",
        "| degrau | sessões/min | reqs | ok/s | p50 ms | p95 ms | TTFT p95 | erro | abandonos |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for r in steps["rows"]:
        lines.append(
            f"| {r['index']} | {_f(r['sessions_per_min'], 1)} | {r['requests']} | {_f(r['throughput_ok_rps'], 2)} "
            f"| {_f(r['p50_ms'])} | {_f(r['p95_ms'])} | {_f(r['ttft_p95_ms'])} "
            f"| {_f(r['error_rate'], 1, pct=True)} | {r['aborts']} |"
        )
    return lines


def _server_section(server: dict[str, Any] | None) -> list[str]:
    if not server:
        return []
    lines = ["", "## Servidor (mesma janela do teste)", ""]
    h = server.get("host")
    if h:
        lines += [
            f"- Host: CPU média {_f(h['cpu_avg_pct'], 1)}% / máx {_f(h['cpu_max_pct'], 1)}% | steal máx "
            f"{_f(h['steal_max_pct'], 1)}% | iowait máx {_f(h['iowait_max_pct'], 1)}% "
            f"| load1 máx {_f(h['load1_max'], 2)}",
            f"- Memória: disponível mín {_f(h['mem_avail_min_mb'])} MB de {_f(h['mem_total_mb'])} MB "
            f"| swap usado máx {_f(h['swap_used_max_mb'])} MB",
        ]
        for name, c in h.get("containers", {}).items():
            lines.append(f"  - {name}: CPU máx {_f(c['cpu_max'], 1)}% | memória máx {_f(c['mem_max_mb'])} MB")
    cs = server.get("caddy_synthetic")
    if cs:
        lines.append(
            f"- Latência no servidor (Caddy, tráfego sintético): p50 {_f(cs['p50_ms'])} | p95 {_f(cs['p95_ms'])} "
            f"| p99 {_f(cs['p99_ms'])} ms | 5xx {cs['status_5xx']} | 429 {cs['status_429']}"
        )
    cr = server.get("caddy_real")
    if cr:
        t = cr["total"]
        lines.append(
            f"- Tráfego REAL durante o teste: {t['requests']} reqs | p95 {_f(t['p95_ms'])} ms | 5xx {t['status_5xx']}"
        )
        for path, b in cr["by_path"].items():
            lines.append(f"  - {path}: {b['requests']} reqs | p95 {_f(b['p95_ms'])} ms | 5xx {b['status_5xx']}")
    for label, v in (server.get("cloudwatch") or {}).items():
        lines.append(f"- CloudWatch {label}: mín {_f(v['min'], 2)} | média {_f(v['avg'], 2)} | máx {_f(v['max'], 2)}")
    for name, n in (server.get("log_patterns") or {}).items():
        lines.append(f"- Log da aplicação — {name}: {n} linhas")
    per = server.get("per_step")
    if per:
        keys = [k for k in per[0] if k != "index"]
        lines += ["", "| degrau | " + " | ".join(keys) + " |", "|---|" + "---|" * len(keys)]
        for row in per:
            lines.append(f"| {row['index']} | " + " | ".join(_f(row.get(k), 1) for k in keys) + " |")
    return lines


def write_run(
    out_dir: str | Path,
    records: list[Record],
    summary: dict[str, Any],
    violations: list[str],
    issues: list[str],
) -> Path:
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    run_dir = Path(out_dir) / f"{summary['meta']['scenario']}-{stamp}"
    run_dir.mkdir(parents=True, exist_ok=True)
    with (run_dir / "events.jsonl").open("w", encoding="utf-8") as fh:
        for r in records:
            fh.write(json.dumps(asdict(r), ensure_ascii=False) + "\n")
    payload = {**summary, "slo_violations": violations, "validity_issues": issues}
    (run_dir / "summary.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    (run_dir / "report.md").write_text(render_markdown(summary, violations, issues), encoding="utf-8")
    return run_dir
