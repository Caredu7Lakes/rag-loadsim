import random

from ragsim.language import (
    ABBREVIATIONS,
    abbreviate,
    strip_accents,
    stylize,
    typo,
    voice_to_text,
)

TEXT = "Você sabe por que o scanner não está funcionando hoje?"
STYLES = ["formal", "casual", "girias", "digitacao_ruim", "power_user", "impaciente"]


def test_stylize_is_deterministic_per_seed():
    for style in STYLES:
        a = stylize(TEXT, style, random.Random(10))
        b = stylize(TEXT, style, random.Random(10))
        assert a == b


def test_stylize_never_returns_empty():
    rng = random.Random(0)
    for _ in range(500):
        for style in STYLES:
            assert stylize(TEXT, style, rng).strip()


def test_stylize_produces_variety():
    rng = random.Random(1)
    outs = {stylize(TEXT, "girias", rng) for _ in range(200)}
    assert len(outs) > 50


def test_unknown_style_is_identity():
    assert stylize(TEXT, "nao_existe", random.Random(0)) == TEXT


def test_abbreviate_full_probability_replaces_known_words():
    out = abbreviate("você não está aqui", random.Random(0), prob=1.0)
    assert "você" not in out and "aqui" not in out
    assert any(opt in out.split() for opt in ABBREVIATIONS["você"])


def test_abbreviate_respects_word_boundaries():
    # "que" não pode ser abreviado dentro de "queijo"
    assert abbreviate("queijo", random.Random(0), prob=1.0) == "queijo"


def test_typo_rate_zero_is_identity_and_high_rate_changes_text():
    assert typo(TEXT, random.Random(0), rate=0.0) == TEXT
    assert typo(TEXT, random.Random(0), rate=0.5) != TEXT


def test_typo_bounded_distance():
    rng = random.Random(3)
    for _ in range(200):
        out = typo(TEXT, rng, rate=0.05)
        assert abs(len(out) - len(TEXT)) < len(TEXT) * 0.3


def test_voice_to_text_removes_punctuation():
    out = voice_to_text("Olá, tudo bem? Sim!", random.Random(0))
    assert not set("?,!.") & set(out)


def test_strip_accents():
    assert strip_accents("ação é ótima") == "acao e otima"
