"""Leitura e agregação das fontes do servidor, alinhadas ao relógio do teste (epoch ms).

Fontes (todas opcionais):
- host.jsonl   — saída do host_sampler.py rodado na VM
- Caddy        — log de acesso em JSON (campos ts, duration, status, request.uri, request.headers)
- CloudWatch   — saída JSON de `aws cloudwatch get-metric-statistics` (Label + Datapoints)
- log da app   — texto exportado da janela do teste; contamos linhas por regex do cenário
"""

from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ragsim.metrics import percentile


def _jsonl(path: Path) -> Iterable[dict[str, Any]]:
    with path.open(encoding="utf-8-sig", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if line.startswith("{"):
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict):
                    yield obj


# --------------------------------------------------------------------------- host
def load_host(paths: Iterable[Path]) -> list[dict[str, Any]]:
    samples = [s for p in paths for s in _jsonl(p) if isinstance(s.get("ts"), int | float)]
    return sorted(samples, key=lambda s: s["ts"])


def _host_stats(samples: list[dict[str, Any]]) -> dict[str, Any]:
    if not samples:
        return {}
    cpu = [s.get("cpu_pct", 0.0) for s in samples]
    containers: dict[str, dict[str, float]] = defaultdict(lambda: {"cpu_max": 0.0, "mem_max_mb": 0.0})
    for s in samples:
        for c in s.get("containers") or []:
            cur = containers[c.get("name") or "?"]
            cur["cpu_max"] = max(cur["cpu_max"], c.get("cpu_pct") or 0.0)
            cur["mem_max_mb"] = max(cur["mem_max_mb"], c.get("mem_mb") or 0.0)
    return {
        "samples": len(samples),
        "cpu_avg_pct": round(sum(cpu) / len(cpu), 1),
        "cpu_max_pct": max(cpu),
        "steal_max_pct": max(s.get("steal_pct", 0.0) for s in samples),
        "iowait_max_pct": max(s.get("iowait_pct", 0.0) for s in samples),
        "mem_avail_min_mb": min(s.get("mem_avail_mb", 0.0) for s in samples),
        "mem_total_mb": samples[0].get("mem_total_mb"),
        "swap_used_max_mb": max(s.get("swap_used_mb", 0.0) for s in samples),
        "load1_max": max(s.get("load1", 0.0) for s in samples),
        "containers": {k: {kk: round(vv, 1) for kk, vv in v.items()} for k, v in sorted(containers.items())},
    }


# --------------------------------------------------------------------------- caddy
def _header(headers: dict[str, Any], name: str) -> list[str]:
    lname = name.lower()
    for k, v in (headers or {}).items():
        if k.lower() == lname:
            return v if isinstance(v, list) else [str(v)]
    return []


def load_caddy(
    paths: Iterable[Path], target_url: str, header_name: str, run_id: str | None
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Separa (sintético, real). Sintético = traz o header do teste (com o run_id) e casa a rota do alvo."""
    target_path = urlsplit(target_url).path or "/"
    synthetic, real = [], []
    for e in (x for p in paths for x in _jsonl(p)):
        req = e.get("request") or {}
        if "ts" not in e or "duration" not in e:
            continue
        item = {
            "ts": float(e["ts"]) * 1000.0,
            "duration_s": float(e.get("duration") or 0.0),
            "status": int(e.get("status") or 0),
            "path": urlsplit(req.get("uri", "")).path,
        }
        values = _header(req.get("headers") or {}, header_name)
        if not values:
            real.append(item)  # sem o header do simulador = tráfego de usuário real
        elif (run_id is None or run_id in values) and item["path"].startswith(target_path):
            synthetic.append(item)
        # header de outra rodada / outra rota: sintético, mas fora desta análise — descartado
    return synthetic, real


def _latency_block(items: list[dict[str, Any]]) -> dict[str, Any]:
    ms = [i["duration_s"] * 1000 for i in items]
    statuses = Counter(i["status"] for i in items)
    return {
        "requests": len(items),
        "p50_ms": percentile(ms, 50),
        "p95_ms": percentile(ms, 95),
        "p99_ms": percentile(ms, 99),
        "max_ms": max(ms) if ms else None,
        "status_5xx": sum(v for k, v in statuses.items() if k >= 500),
        "status_429": statuses.get(429, 0),
    }


# --------------------------------------------------------------------------- cloudwatch
def _parse_ts(value: Any) -> float | None:
    if isinstance(value, int | float):
        return float(value) * (1000.0 if value < 1e12 else 1.0)
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp() * 1000.0
    except ValueError:
        return None


def load_cloudwatch(paths: Iterable[Path]) -> dict[str, list[tuple[float, float]]]:
    series: dict[str, list[tuple[float, float]]] = defaultdict(list)
    for p in paths:
        data = json.loads(p.read_text(encoding="utf-8-sig"))
        label = data.get("Label") or p.stem
        for dp in data.get("Datapoints") or []:
            ts = _parse_ts(dp.get("Timestamp"))
            value = next((dp[k] for k in ("Average", "Maximum", "Minimum", "Sum") if k in dp), None)
            if ts is not None and value is not None:
                series[label].append((ts, float(value)))
    return {k: sorted(v) for k, v in series.items()}


# --------------------------------------------------------------------------- log da aplicação
def count_log_patterns(paths: Iterable[Path], patterns: dict[str, str]) -> dict[str, int]:
    compiled = {name: re.compile(rx) for name, rx in patterns.items()}
    counts = dict.fromkeys(compiled, 0)
    for p in paths:
        with p.open(encoding="utf-8-sig", errors="replace") as fh:
            for line in fh:
                for name, rx in compiled.items():
                    if rx.search(line):
                        counts[name] += 1
    return counts


# --------------------------------------------------------------------------- agregação
def _between(items: list[dict[str, Any]], t0: float, t1: float) -> list[dict[str, Any]]:
    return [i for i in items if t0 <= i["ts"] < t1]


def summarize_server(
    t_start_ms: float,
    t_end_ms: float,
    windows: list[dict[str, float]],
    host: list[dict[str, Any]] | None = None,
    caddy: tuple[list[dict[str, Any]], list[dict[str, Any]]] | None = None,
    cloudwatch: dict[str, list[tuple[float, float]]] | None = None,
    log_counts: dict[str, int] | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {"window_ms": [t_start_ms, t_end_ms]}
    if host:
        out["host"] = _host_stats(_between(host, t_start_ms, t_end_ms))
    if caddy:
        synth, real = caddy
        out["caddy_synthetic"] = _latency_block(_between(synth, t_start_ms, t_end_ms))
        real_in = _between(real, t_start_ms, t_end_ms)
        by_path: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for i in real_in:
            by_path[i["path"]].append(i)
        out["caddy_real"] = {
            "total": _latency_block(real_in),
            "by_path": {k: _latency_block(v) for k, v in sorted(by_path.items(), key=lambda kv: -len(kv[1]))[:8]},
        }
    if cloudwatch:
        cw = {}
        for label, pts in cloudwatch.items():
            vals = [v for ts, v in pts if t_start_ms - 300_000 <= ts <= t_end_ms]
            if vals:
                cw[label] = {"min": min(vals), "avg": round(sum(vals) / len(vals), 2), "max": max(vals), "n": len(vals)}
        out["cloudwatch"] = cw
    if log_counts is not None:
        out["log_patterns"] = log_counts

    per_step = []
    for w in windows:
        a, b = t_start_ms + w["start_s"] * 1000, t_start_ms + w["end_s"] * 1000
        row: dict[str, Any] = {"index": w["index"]}
        if host:
            hs = _between(host, a, b)
            if hs:
                row["cpu_avg_pct"] = round(sum(s.get("cpu_pct", 0.0) for s in hs) / len(hs), 1)
                row["cpu_max_pct"] = max(s.get("cpu_pct", 0.0) for s in hs)
                row["mem_avail_min_mb"] = min(s.get("mem_avail_mb", 0.0) for s in hs)
                row["swap_used_max_mb"] = max(s.get("swap_used_mb", 0.0) for s in hs)
        if caddy:
            row["server_p95_ms"] = _latency_block(_between(caddy[0], a, b))["p95_ms"]
            row["real_p95_ms"] = _latency_block(_between(caddy[1], a, b))["p95_ms"]
        if cloudwatch:
            for label, pts in cloudwatch.items():
                vals = [v for ts, v in pts if a - 300_000 <= ts < b]
                if vals:
                    row[f"cw_{label}_min"] = min(vals)
        per_step.append(row)
    if per_step:
        out["per_step"] = per_step
    return out
