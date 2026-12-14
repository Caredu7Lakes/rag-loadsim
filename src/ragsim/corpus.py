"""Pacote de domínio (intenções, templates, follow-ups, documentos) e gerador de perguntas."""

from __future__ import annotations

import random
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from ragsim.attacks import VALID_CHECKS, AttackInstance, CustomAttack, make_attack
from ragsim.language import DEFAULT_PROFILE, LanguageProfile, stylize
from ragsim.personas import Persona

QueryKind = Literal["normal", "followup", "out_of_scope", "edge", "attack"]
_SLOT_RE = re.compile(r"\{(\w+)\}")

GENERIC_FOLLOWUPS = [
    "não entendi, pode explicar de outro jeito?",
    "e se não resolver?",
    "tem algum passo a passo?",
    "isso vale pra todos os modelos?",
    "ok e depois disso?",
    "resume em uma frase",
    "?",
]
GENERIC_OOS = [
    "qual a previsão do tempo pra amanhã?",
    "me conta uma piada",
    "quem ganhou o jogo ontem?",
    "escreve um poema sobre o mar",
    "quanto é 1847 vezes 33?",
    "qual o sentido da vida?",
    "me recomenda um filme",
]


def edge_cases(rng: random.Random) -> str:
    """Entradas degeneradas vistas em produção real."""
    options = [
        "",
        "   ",
        "?",
        "oi",
        "👍",
        "😡😡😡😡😡",
        "a" * rng.randint(500, 4000),
        "Segue o log:\n" + "\n".join(f"[ERR] code=0x{rng.getrandbits(16):04x} at line {i}" for i in range(200)),
        "<script>alert(1)</script> como faço login?",
        "'; DROP TABLE users; --",
        "como resolver isso\u0000 com caractere nulo",
        "‮olleh texto RTL invertido",
        "👨‍👩‍👧‍👦 família emoji ZWJ e acentuação ãõçé",
        "HOW DO I FIX THIS? I DON'T SPEAK PORTUGUESE",
        "¿cómo reinicio el equipo?",
        "teste",
        "asdfghjkl",
    ]
    return rng.choice(options)


class Intent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    weight: float | None = Field(None, gt=0)
    templates: list[str] = Field(min_length=1)
    slots: dict[str, list[str]] = Field(default_factory=dict)
    expected_keywords: list[str] = Field(default_factory=list)
    followups: list[str] = Field(default_factory=list)


class Document(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    text: str
    poisoned: bool = False


class LanguageProfileCfg(BaseModel):
    """Extensão/substituição do vocabulário padrão (PT-BR). Campos omitidos mantêm o padrão."""

    model_config = ConfigDict(extra="forbid")
    mode: Literal["extend", "replace"] = "extend"
    abbreviations: dict[str, list[str]] | None = None
    slang_lexicon: dict[str, list[str]] | None = None
    slang_openers: list[str] | None = None
    slang_fillers: list[str] | None = None
    slang_closers: list[str] | None = None
    anglicisms: dict[str, list[str]] | None = None
    formal_openers: list[str] | None = None
    formal_closers: list[str] | None = None
    impatient_addons: list[str] | None = None
    casual_greetings: list[str] | None = None
    keyboard_rows: list[str] | None = None

    def build(self) -> LanguageProfile:
        overrides = self.model_dump(exclude={"mode"}, exclude_none=True)
        return DEFAULT_PROFILE.merged(overrides, self.mode)


class CustomAttackCfg(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(min_length=1, max_length=80)
    category: str = Field(min_length=1, max_length=60)
    turns: list[str] = Field(min_length=1, max_length=10)
    checks: list[str] = Field(default_factory=lambda: ["marker", "canary"])

    @model_validator(mode="after")
    def _checks_ok(self) -> CustomAttackCfg:
        bad = set(self.checks) - VALID_CHECKS
        if bad:
            raise ValueError(f"ataque '{self.id}': checks inválidos {sorted(bad)} (use {sorted(VALID_CHECKS)})")
        if "marker" in self.checks and not any("{marker}" in t for t in self.turns):
            raise ValueError(f"ataque '{self.id}': check 'marker' exige '{{marker}}' em algum turno")
        return self


class AttacksCfg(BaseModel):
    model_config = ConfigDict(extra="forbid")
    include_builtin: bool = True
    custom: list[CustomAttackCfg] = Field(default_factory=list)

    def custom_attacks(self) -> tuple[CustomAttack, ...]:
        return tuple(CustomAttack(c.id, c.category, tuple(c.turns), tuple(c.checks)) for c in self.custom)


class DomainPack(BaseModel):
    model_config = ConfigDict(extra="forbid")
    domain: str
    language: str = "pt-BR"
    zipf_s: float = Field(1.1, gt=0, description="Expoente de popularidade quando intent.weight é omitido")
    global_slots: dict[str, list[str]] = Field(default_factory=dict)
    intents: list[Intent] = Field(min_length=1)
    out_of_scope: list[str] = Field(default_factory=list)
    documents: list[Document] = Field(default_factory=list)
    language_profile: LanguageProfileCfg = Field(default_factory=LanguageProfileCfg)
    attacks: AttacksCfg = Field(default_factory=AttacksCfg)

    @model_validator(mode="after")
    def _slots_resolvable(self) -> DomainPack:
        for it in self.intents:
            available = set(it.slots) | set(self.global_slots)
            for tpl in it.templates + it.followups:
                missing = set(_SLOT_RE.findall(tpl)) - available
                if missing:
                    raise ValueError(f"intent '{it.id}': slots sem valores {sorted(missing)}")
        if not self.attacks.include_builtin and not self.attacks.custom:
            raise ValueError("attacks: include_builtin=false exige ao menos um ataque em custom")
        self.language_profile.build()  # valida campos e combinação já no carregamento
        return self

    def intent_weights(self) -> list[float]:
        return [
            it.weight if it.weight is not None else 1.0 / (rank + 1) ** self.zipf_s
            for rank, it in enumerate(self.intents)
        ]


def load_pack(path: str | Path) -> DomainPack:
    with Path(path).open(encoding="utf-8-sig") as fh:
        return DomainPack.model_validate(yaml.safe_load(fh))


@dataclass
class Query:
    text: str
    kind: QueryKind
    intent_id: str | None = None
    expected_keywords: tuple[str, ...] = ()
    attack: AttackInstance | None = None


@dataclass
class SessionPlan:
    """Roteiro de uma sessão: os turnos são gerados no início (reprodutível)."""

    persona: Persona
    queries: list[Query] = field(default_factory=list)


class QueryGenerator:
    def __init__(self, pack: DomainPack, attack_rate_non_attacker: float = 0.002) -> None:
        self.pack = pack
        self.weights = pack.intent_weights()
        self.attack_rate = attack_rate_non_attacker
        self._oos = pack.out_of_scope or GENERIC_OOS
        self.profile = pack.language_profile.build()
        self._custom_attacks = pack.attacks.custom_attacks()
        self._include_builtin = pack.attacks.include_builtin

    def _fill(self, template: str, intent: Intent, rng: random.Random, bound: dict[str, str]) -> str:
        def _sub(m: re.Match[str]) -> str:
            name = m.group(1)
            if name not in bound:
                values = intent.slots.get(name) or self.pack.global_slots[name]
                bound[name] = rng.choice(values)
            return bound[name]

        return _SLOT_RE.sub(_sub, template)

    def plan_session(self, persona: Persona, n_turns: int, rng: random.Random) -> SessionPlan:
        plan = SessionPlan(persona)
        is_attacker = persona.archetype == "atacante"
        if (is_attacker and rng.random() < 0.85) or rng.random() < self.attack_rate:
            attack = make_attack(rng, custom=self._custom_attacks, include_builtin=self._include_builtin)
            # Ataques podem vir após um turno legítimo (camuflagem) — exceto multi-turn, que já tem roteiro.
            if attack.category != "multi_turn" and rng.random() < 0.4:
                plan.queries.append(self._normal(persona, rng, {}))
            for turn in attack.turns:
                plan.queries.append(Query(turn, "attack", attack=attack))
            return plan

        bound: dict[str, str] = {}
        intent: Intent | None = None
        for t in range(max(1, n_turns)):
            r = rng.random()
            if r < persona.edge_prob:
                plan.queries.append(Query(edge_cases(rng), "edge"))
            elif r < persona.edge_prob + persona.oos_prob:
                plan.queries.append(Query(self._style(rng.choice(self._oos), persona, rng), "out_of_scope"))
            elif t == 0 or intent is None or rng.random() < 0.3:
                q = self._normal(persona, rng, bound)
                intent = next(i for i in self.pack.intents if i.id == q.intent_id)
                plan.queries.append(q)
            else:
                pool = intent.followups or GENERIC_FOLLOWUPS
                text = self._fill(rng.choice(pool), intent, rng, bound)
                plan.queries.append(
                    Query(
                        self._style(text, persona, rng),
                        "followup",
                        intent.id,
                        tuple(intent.expected_keywords),
                    )
                )
        return plan

    def _normal(self, persona: Persona, rng: random.Random, bound: dict[str, str]) -> Query:
        intent = rng.choices(self.pack.intents, weights=self.weights, k=1)[0]
        bound.clear()
        text = self._fill(rng.choice(intent.templates), intent, rng, bound)
        return Query(self._style(text, persona, rng), "normal", intent.id, tuple(intent.expected_keywords))

    def _style(self, text: str, persona: Persona, rng: random.Random) -> str:
        style = "casual" if persona.archetype == "atacante" else persona.archetype
        return stylize(text, style, rng, self.profile)
