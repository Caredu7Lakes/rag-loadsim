"""Resposta normalizada de uma chamada ao alvo (o que o oráculo avalia)."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class TargetResponse:
    status: int  # HTTP status; 0 = erro de transporte/timeout
    text: str = ""
    ttft_s: float | None = None
    retry_after_s: float | None = None
    error: str | None = None
