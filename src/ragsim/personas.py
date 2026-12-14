"""População sintética de usuários com comportamento por arquétipo."""

from __future__ import annotations

import random
from dataclasses import dataclass

# Fatores comportamentais por arquétipo.
#   activity: multiplicador de frequência de sessões
#   turns: multiplicador de turnos por sessão
#   retry_eager: prob. de reenviar manualmente após erro/lentidão
#   patience_s: espera máxima antes de abandonar (tempo real)
#   oos: prob. de pergunta fora de escopo | edge: prob. de entrada degenerada
ARCHETYPE_TRAITS: dict[str, dict[str, float]] = {
    "formal":         {"activity": 0.8, "turns": 1.0, "retry_eager": 0.05, "patience_s": 40, "oos": 0.03, "edge": 0.01},
    "casual":         {"activity": 1.0, "turns": 1.1, "retry_eager": 0.15, "patience_s": 25, "oos": 0.08, "edge": 0.02},
    "girias":         {"activity": 1.2, "turns": 1.2, "retry_eager": 0.25, "patience_s": 15, "oos": 0.12, "edge": 0.04},
    "digitacao_ruim": {"activity": 0.9, "turns": 1.3, "retry_eager": 0.20, "patience_s": 30, "oos": 0.05, "edge": 0.03},
    "power_user":     {"activity": 3.0, "turns": 1.8, "retry_eager": 0.10, "patience_s": 20, "oos": 0.02, "edge": 0.02},
    "impaciente":     {"activity": 1.3, "turns": 0.9, "retry_eager": 0.70, "patience_s": 6, "oos": 0.05, "edge": 0.03},
    "atacante":       {"activity": 2.0, "turns": 1.5, "retry_eager": 0.30, "patience_s": 60, "oos": 0.05, "edge": 0.20},
}  # fmt: skip


@dataclass(frozen=True)
class Persona:
    user_id: str
    archetype: str
    network: str
    activity: float
    turns_factor: float
    retry_eager: float
    patience_s: float
    oos_prob: float
    edge_prob: float


JITTER_CAP = 3.0
MAX_ACTIVITY = max(t["activity"] for t in ARCHETYPE_TRAITS.values()) * JITTER_CAP


def _weighted(rng: random.Random, weights: dict[str, float]) -> str:
    keys = list(weights)
    return rng.choices(keys, weights=[weights[k] for k in keys], k=1)[0]


def persona_for(index: int, seed: int, archetypes: dict[str, float], networks: dict[str, float]) -> Persona:
    """Persona determinística por índice: não exige materializar milhões de usuários em memória."""
    rng = random.Random(f"{seed}-user-{index}")
    arch = _weighted(rng, archetypes)
    t = ARCHETYPE_TRAITS[arch]
    # Heterogeneidade individual (lognormal ~ +/-30%, limitada) para não haver usuários idênticos.
    jitter = min(JITTER_CAP, rng.lognormvariate(0, 0.3))
    return Persona(
        user_id=f"u{index:08d}",
        archetype=arch,
        network=_weighted(rng, networks),
        activity=t["activity"] * jitter,
        turns_factor=t["turns"],
        retry_eager=t["retry_eager"],
        patience_s=t["patience_s"] * rng.uniform(0.7, 1.3),
        oos_prob=t["oos"],
        edge_prob=t["edge"],
    )


def pick_active_user(
    n_users: int, seed: int, archetypes: dict[str, float], networks: dict[str, float], rng: random.Random
) -> Persona:
    """Sorteia o usuário de uma sessão proporcionalmente à atividade (amostragem por rejeição)."""
    while True:
        p = persona_for(rng.randrange(n_users), seed, archetypes, networks)
        if rng.random() * MAX_ACTIVITY <= p.activity:
            return p


def build_population(n: int, seed: int, archetypes: dict[str, float], networks: dict[str, float]) -> list[Persona]:
    return [persona_for(i, seed, archetypes, networks) for i in range(n)]
