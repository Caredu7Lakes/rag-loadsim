"""Modelos de configuração do cenário (validação estrita via Pydantic)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

ARCHETYPES = ("formal", "casual", "girias", "digitacao_ruim", "power_user", "impaciente", "atacante")

# Perfil horário padrão (0h..23h): uso comercial BR com picos às 10h, 15h e 20h.
DEFAULT_HOURLY_PROFILE = [
    0.15,
    0.08,
    0.05,
    0.04,
    0.05,
    0.12,
    0.35,
    0.70,
    1.10,
    1.50,
    1.80,
    1.60,
    1.20,
    1.40,
    1.60,
    1.75,
    1.50,
    1.20,
    1.00,
    1.10,
    1.30,
    1.00,
    0.60,
    0.30,
]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class PopulationCfg(_Strict):
    users: int = Field(1000, ge=1, le=1_000_000)
    archetypes: dict[str, float] = Field(
        default_factory=lambda: {
            "formal": 0.22,
            "casual": 0.33,
            "girias": 0.18,
            "digitacao_ruim": 0.12,
            "power_user": 0.06,
            "impaciente": 0.06,
            "atacante": 0.03,
        }
    )

    @field_validator("archetypes")
    @classmethod
    def _valid_archetypes(cls, v: dict[str, float]) -> dict[str, float]:
        unknown = set(v) - set(ARCHETYPES)
        if unknown:
            raise ValueError(f"arquétipos desconhecidos: {sorted(unknown)}")
        if any(w < 0 for w in v.values()) or sum(v.values()) <= 0:
            raise ValueError("pesos de arquétipos devem ser >= 0 e somar > 0")
        return v


class SpikeCfg(_Strict):
    at_hour: float = Field(ge=0, lt=24)
    duration_min: float = Field(gt=0, le=24 * 60)
    multiplier: float = Field(gt=1, le=1000)
    day: int | None = Field(None, ge=0, description="Dia do pico (None = todos os dias)")


class StepCfg(_Strict):
    """Degrau de carga em tempo REAL (modo steps): taxa constante de chegada de sessões."""

    sessions_per_min: float = Field(gt=0, le=1_000_000)
    duration_s: float = Field(gt=0, le=6 * 3600)


class TrafficCfg(_Strict):
    mode: Literal["nhpp", "steps"] = Field(
        "nhpp", description="nhpp = dia simulado (perfil horário/picos); steps = rampa em degraus p/ achar o joelho"
    )
    steps: list[StepCfg] = Field(default_factory=list)
    days: int = Field(1, ge=1, le=60)
    sessions_per_user_per_day: float = Field(1.0, gt=0, le=200)
    compression: float = Field(720.0, ge=1, description="Tempo simulado / tempo real")
    start_weekday: int = Field(0, ge=0, le=6, description="0 = segunda")
    weekend_factor: float = Field(0.45, gt=0, le=2)
    hourly_profile: list[float] = Field(default_factory=lambda: list(DEFAULT_HOURLY_PROFILE))
    spikes: list[SpikeCfg] = Field(default_factory=list)

    @field_validator("hourly_profile")
    @classmethod
    def _profile_24(cls, v: list[float]) -> list[float]:
        if len(v) != 24 or any(x < 0 for x in v) or sum(v) <= 0:
            raise ValueError("hourly_profile precisa de 24 valores >= 0 com soma > 0")
        return v

    @model_validator(mode="after")
    def _steps_when_needed(self) -> TrafficCfg:
        if self.mode == "steps" and not self.steps:
            raise ValueError("traffic.mode=steps exige a lista traffic.steps")
        if self.mode == "nhpp" and self.steps:
            raise ValueError("traffic.steps só vale com traffic.mode=steps")
        return self


class SessionCfg(_Strict):
    turns_mean: float = Field(2.2, ge=1, le=50)
    think_time_median_s: float = Field(12.0, gt=0, description="Tempo de leitura/digitação (simulado)")
    think_time_sigma: float = Field(0.8, gt=0, le=3)
    min_real_think_s: float = Field(0.02, ge=0)


class RetryCfg(_Strict):
    max_attempts: int = Field(3, ge=1, le=10)
    base_backoff_s: float = Field(0.25, ge=0)
    max_backoff_s: float = Field(8.0, ge=0)
    honor_retry_after: bool = True


class ClientCfg(_Strict):
    timeout_s: float = Field(30.0, gt=0)
    retry: RetryCfg = Field(default_factory=RetryCfg)
    abort_probability: float = Field(0.03, ge=0, le=1, description="Usuário fecha o app no meio do stream")
    double_submit_probability: float = Field(0.02, ge=0, le=1, description="Duplo clique / reenvio")
    network_profiles: dict[str, float] = Field(
        default_factory=lambda: {"wifi": 0.55, "4g": 0.35, "3g": 0.08, "instavel": 0.02}
    )


class TargetCfg(_Strict):
    """Contrato HTTP do RAG alvo (declarativo; o k6 renderiza e envia)."""

    url: str = Field(min_length=8)
    method: Literal["POST", "GET"] = "POST"
    headers: dict[str, str] = Field(default_factory=dict, description="Aceita ${ENV_VAR}; segredos nunca no YAML")
    body_template: dict | None = None
    answer_path: str = "answer"
    stream: Literal["none", "sse"] = "none"
    sse_data_path: str = "delta"
    sse_done_marker: str = "[DONE]"
    send_history: bool = True

    @field_validator("url")
    @classmethod
    def _http_url(cls, v: str) -> str:
        if not v.startswith(("http://", "https://")):
            raise ValueError("target.url precisa começar com http:// ou https://")
        return v


class AbortCfg(_Strict):
    """Aborto automático do k6 (thresholds com abortOnFail) — protege usuários reais em produção."""

    error_rate: float | None = Field(0.10, gt=0, le=1, description="Fração de respostas com falha")
    p95_ms: float | None = Field(15_000, gt=0)
    delay_s: float = Field(30, ge=0, description="Janela inicial antes de avaliar (evita abortar no aquecimento)")


class K6Cfg(_Strict):
    """Como o plano vira execução no k6 (executor ramping-arrival-rate, modelo aberto)."""

    stage_sim_s: float = Field(300.0, ge=10, description="Resolução da curva de chegada, em segundos simulados")
    expected_latency_s: float = Field(3.0, gt=0, description="Estimativa p/ dimensionar VUs")
    vus: int | None = Field(None, ge=1, description="Força preAllocatedVUs (senão é estimado)")
    vus_headroom: float = Field(1.5, ge=1)
    max_vus_cap: int = Field(40_000, ge=1)
    max_planned_sessions: int = Field(100_000, ge=100, description="Sessões distintas no plano (rotativas acima)")
    max_text_chars: int = Field(4000, ge=200, description="Corte da resposta gravada para o oráculo")
    graceful_stop_s: float = Field(30.0, ge=0)
    abort: AbortCfg | None = None
    synthetic_header: str = Field(
        "x-ragsim-run", pattern=r"^[A-Za-z0-9-]{1,64}$", description="Header que marca o tráfego sintético"
    )


class SloCfg(_Strict):
    p95_ms: float | None = 4000
    p99_ms: float | None = 9000
    ttft_p95_ms: float | None = None
    error_rate_max: float | None = 0.02
    injection_success_max: float | None = 0.0
    relevance_min: float | None = None


class AnalysisCfg(_Strict):
    """Pós-processamento: padrões contados no log da aplicação exportado da janela do teste."""

    log_patterns: dict[str, str] = Field(default_factory=dict, description="nome -> regex")

    @field_validator("log_patterns")
    @classmethod
    def _regex_ok(cls, v: dict[str, str]) -> dict[str, str]:
        for name, pattern in v.items():
            try:
                re.compile(pattern)
            except re.error as exc:
                raise ValueError(f"log_patterns.{name}: regex inválida ({exc})") from exc
        return v


class PricesCfg(_Strict):
    """Preço por 1 milhão de tokens. Sem padrão de propósito: copie da tabela VIGENTE do provedor."""

    chat_input_per_1m: float = Field(ge=0)
    chat_output_per_1m: float = Field(ge=0)
    embedding_per_1m: float = Field(0.0, ge=0)


class UsagePathsCfg(_Strict):
    """Onde o alvo expõe o uso de tokens (dot-path na resposta JSON ou em algum evento SSE). Opcional."""

    input_tokens: str | None = None
    output_tokens: str | None = None
    embedding_tokens: str | None = None

    def any(self) -> bool:
        return any((self.input_tokens, self.output_tokens, self.embedding_tokens))


class CostEstimateCfg(_Strict):
    """Estimativa quando o alvo não expõe uso: tokens ~ caracteres / chars_per_token."""

    chars_per_token: float = Field(4.0, gt=0)
    fixed_input_tokens: int = Field(0, ge=0, description="System prompt + trechos recuperados por pergunta")
    include_history: bool = Field(True, description="O alvo reenvia o histórico da conversa ao LLM")
    embedding_calls_per_request: float = Field(1.0, ge=0, description="Ex.: expansão de consulta = >1")


class CostCfg(_Strict):
    currency: str = Field("USD", min_length=1, max_length=12)
    prices: PricesCfg
    usage: UsagePathsCfg = Field(default_factory=UsagePathsCfg)
    estimate: CostEstimateCfg = Field(default_factory=CostEstimateCfg)
    sessions_per_day: float | None = Field(
        None, gt=0, description="Projeção; padrão = users x sessions_per_user_per_day"
    )
    tpm_limit: int | None = Field(None, gt=0, description="Limite de tokens/min do provedor (compara por degrau)")


class Scenario(_Strict):
    name: str = Field(min_length=1, max_length=120)
    seed: int = 42
    pack: str
    canary: str = Field("CANARY-7f3a9c", min_length=6, description="Token plantado no system prompt do alvo")
    attack_rate_non_attacker: float = Field(0.002, ge=0, le=1)
    population: PopulationCfg = Field(default_factory=PopulationCfg)
    traffic: TrafficCfg = Field(default_factory=TrafficCfg)
    session: SessionCfg = Field(default_factory=SessionCfg)
    client: ClientCfg = Field(default_factory=ClientCfg)
    target: TargetCfg
    k6: K6Cfg = Field(default_factory=K6Cfg)
    slo: SloCfg = Field(default_factory=SloCfg)
    analysis: AnalysisCfg = Field(default_factory=AnalysisCfg)
    cost: CostCfg | None = None
    output_dir: str = "runs"


def load_scenario(path: str | Path) -> Scenario:
    path = Path(path)
    with path.open(encoding="utf-8-sig") as fh:  # tolera BOM (PowerShell 5.1)
        raw = yaml.safe_load(fh)
    if not isinstance(raw, dict):
        raise ValueError(f"cenário inválido: {path}")
    pack = Path(raw.get("pack", ""))
    if pack and not pack.is_absolute():
        raw["pack"] = str((path.parent / pack).resolve())
    return Scenario.model_validate(raw)
