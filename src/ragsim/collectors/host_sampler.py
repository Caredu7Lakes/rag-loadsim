#!/usr/bin/env python3
"""Amostrador de host para a janela do teste de carga — SÓ stdlib (roda direto no python3 da VM).

Grava 1 linha JSON por amostra: CPU (total, iowait, steal), memória, swap, load e, se houver Docker,
CPU/memória por container. Pare com Ctrl+C (ou --duration).

    python3 host_sampler.py --interval 5 --out host.jsonl
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

_UNITS = {
    "b": 1, "kb": 1e3, "mb": 1e6, "gb": 1e9, "tb": 1e12,
    "kib": 1024, "mib": 1024**2, "gib": 1024**3, "tib": 1024**4,
}  # fmt: skip
_SIZE_RE = re.compile(r"^\s*([\d.]+)\s*([a-zA-Z]+)\s*$")
PROC = Path("/proc")  # só existe em Linux: o amostrador é para a VM, não para o PC Windows


def parse_size_mb(text: str) -> float | None:
    """'150.2MiB' -> 157.5 (MB decimais). Retorna None se não reconhecer."""
    m = _SIZE_RE.match(text or "")
    if not m:
        return None
    factor = _UNITS.get(m.group(2).lower())
    return None if factor is None else float(m.group(1)) * factor / 1e6


def parse_pct(text: str) -> float | None:
    try:
        return float((text or "").strip().rstrip("%"))
    except ValueError:
        return None


def read_cpu_times(stat_text: str) -> tuple[int, int, int, int]:
    """(total, ocioso, iowait, steal) da linha agregada 'cpu' de /proc/stat."""
    first = stat_text.splitlines()[0].split()
    values = [int(x) for x in first[1:9]] + [0] * max(0, 8 - len(first[1:9]))
    user, nice, system, idle, iowait, irq, softirq, steal = values[:8]
    total = user + nice + system + idle + iowait + irq + softirq + steal
    return total, idle + iowait, iowait, steal


def cpu_percentages(prev: tuple[int, int, int, int], cur: tuple[int, int, int, int]) -> dict[str, float]:
    dt = cur[0] - prev[0]
    if dt <= 0:
        return {"cpu_pct": 0.0, "iowait_pct": 0.0, "steal_pct": 0.0}
    return {
        "cpu_pct": round(100.0 * (dt - (cur[1] - prev[1])) / dt, 2),
        "iowait_pct": round(100.0 * (cur[2] - prev[2]) / dt, 2),
        "steal_pct": round(100.0 * (cur[3] - prev[3]) / dt, 2),
    }


def parse_meminfo(text: str) -> dict[str, float]:
    kb: dict[str, int] = {}
    for line in text.splitlines():
        parts = line.replace(":", " ").split()
        if len(parts) >= 2 and parts[1].isdigit():
            kb[parts[0]] = int(parts[1])
    total, avail = kb.get("MemTotal", 0), kb.get("MemAvailable", 0)
    swap_total, swap_free = kb.get("SwapTotal", 0), kb.get("SwapFree", 0)
    return {
        "mem_total_mb": round(total / 1024, 1),
        "mem_avail_mb": round(avail / 1024, 1),
        "swap_used_mb": round((swap_total - swap_free) / 1024, 1),
    }


def parse_docker_stats(output: str) -> list[dict]:
    out = []
    for line in output.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            d = json.loads(line)
        except json.JSONDecodeError:
            continue
        used = (d.get("MemUsage") or "").split("/")[0]
        out.append(
            {
                "name": d.get("Name") or d.get("Container"),
                "cpu_pct": parse_pct(d.get("CPUPerc", "")),
                "mem_mb": parse_size_mb(used),
                "mem_pct": parse_pct(d.get("MemPerc", "")),
            }
        )
    return out


def _docker_sample() -> list[dict]:
    try:
        proc = subprocess.run(
            ["docker", "stats", "--no-stream", "--format", "{{json .}}"],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    return parse_docker_stats(proc.stdout) if proc.returncode == 0 else []


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--interval", type=float, default=5.0)
    ap.add_argument("--out", required=True)
    ap.add_argument("--duration", type=float, default=0.0, help="segundos (0 = até Ctrl+C)")
    ap.add_argument("--no-docker", action="store_true")
    args = ap.parse_args(argv)
    if not (PROC / "stat").exists():
        print(f"host_sampler: {PROC / 'stat'} não existe — rode este script na VM Linux, não no PC.", file=sys.stderr)
        return 2
    use_docker = not args.no_docker and shutil.which("docker") is not None
    stop = {"flag": False}

    def _stop(*_a: object) -> None:
        stop["flag"] = True

    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)
    proc_stat = PROC / "stat"
    prev = read_cpu_times(proc_stat.read_text())
    started = time.time()
    with open(args.out, "a", encoding="utf-8") as fh:
        while not stop["flag"]:
            time.sleep(args.interval)
            cur = read_cpu_times(proc_stat.read_text())
            sample = {"ts": int(time.time() * 1000), **cpu_percentages(prev, cur)}
            prev = cur
            sample.update(parse_meminfo((PROC / "meminfo").read_text()))
            sample["load1"] = float((PROC / "loadavg").read_text().split()[0])
            if use_docker:
                sample["containers"] = _docker_sample()
            fh.write(json.dumps(sample) + "\n")
            fh.flush()
            if args.duration and time.time() - started >= args.duration:
                break
    print(f"amostras gravadas em {args.out}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
