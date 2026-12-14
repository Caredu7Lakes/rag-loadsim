from __future__ import annotations

from pathlib import Path

import pytest

from ragsim.config import Scenario
from ragsim.corpus import DomainPack, load_pack

ROOT = Path(__file__).resolve().parents[1]
PACK_PATH = ROOT / "packs" / "exemplo_suporte_automotivo.yaml"


@pytest.fixture(scope="session")
def pack() -> DomainPack:
    return load_pack(PACK_PATH)


def make_scenario(**overrides) -> Scenario:
    """Cenário pequeno (1 dia simulado em ~2 s reais)."""
    base = {
        "name": "teste",
        "seed": 1,
        "pack": str(PACK_PATH),
        "population": {"users": 60},
        "traffic": {"days": 1, "compression": 43200},
        "session": {"min_real_think_s": 0.0},
        "client": {"timeout_s": 5},
        "target": {"url": "http://127.0.0.1:8088/chat/stream", "stream": "sse"},
        "k6": {"stage_sim_s": 600},
    }
    for key, value in overrides.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            base[key] = {**base[key], **value}
        else:
            base[key] = value
    return Scenario.model_validate(base)
