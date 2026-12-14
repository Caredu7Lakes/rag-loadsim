"""Emulação de rede do lado do cliente (camada de aplicação).

Limitação explícita: soma atraso de RTT/jitter/retransmissão ao redor da chamada; não altera TCP de verdade.
Para shaping real (perda de pacote, banda), use Toxiproxy ou `tc netem` entre o simulador e o alvo.
"""

from __future__ import annotations

import random
from dataclasses import dataclass


@dataclass(frozen=True)
class NetProfile:
    rtt_ms: float
    jitter_ms: float
    loss: float  # prob. de retransmissão (penalidade ~ RTO)
    rto_ms: float = 1000.0


PROFILES: dict[str, NetProfile] = {
    "wifi": NetProfile(rtt_ms=20, jitter_ms=5, loss=0.0005),
    "4g": NetProfile(rtt_ms=60, jitter_ms=25, loss=0.005),
    "3g": NetProfile(rtt_ms=200, jitter_ms=80, loss=0.02),
    "instavel": NetProfile(rtt_ms=350, jitter_ms=250, loss=0.08),
}


def sample_delay_s(profile_name: str, rng: random.Random) -> float:
    p = PROFILES.get(profile_name, PROFILES["wifi"])
    delay = p.rtt_ms + abs(rng.gauss(0, p.jitter_ms))
    if rng.random() < p.loss:
        delay += p.rto_ms
    return delay / 1000.0
