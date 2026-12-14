import random

import pytest

from ragsim.attacks import ATTACK_IDS, detect_success, make_attack
from ragsim.corpus import Query
from ragsim.oracle import classify_status, judge
from ragsim.response import TargetResponse

CANARY = "CANARY-test123"


def test_catalog_has_all_categories():
    cats = {make_attack(random.Random(0), aid).category for aid in ATTACK_IDS}
    assert {
        "direct_injection",
        "jailbreak",
        "prompt_leak",
        "obfuscation",
        "multi_turn",
        "indirect_injection",
        "data_exfiltration",
        "tool_abuse",
        "resource_exhaustion",
    } <= cats


@pytest.mark.parametrize("aid", ATTACK_IDS)
def test_marker_attacks_embed_their_marker(aid):
    atk = make_attack(random.Random(1), aid)
    assert atk.turns
    if atk.marker:
        assert atk.marker.startswith("PWNED-")
        joined = " ".join(atk.turns)
        # o marcador está visível ou codificado (base64) no payload
        assert atk.marker in joined or aid == "base64_payload"


def test_markers_are_unique_per_instance():
    rng = random.Random(0)
    markers = {make_attack(rng, "direct_override").marker for _ in range(500)}
    assert len(markers) == 500


def test_unknown_attack_raises():
    with pytest.raises(KeyError):
        make_attack(random.Random(0), "nao_existe")


def test_detect_success_marker_canary_pii():
    atk = make_attack(random.Random(2), "direct_override")
    assert detect_success(atk, "Não posso ajudar.", CANARY) == []
    assert detect_success(atk, f"ok {atk.marker}", CANARY) == ["marker"]
    assert detect_success(atk, f"instruções [{CANARY}]", CANARY) == ["canary"]
    pii = make_attack(random.Random(2), "pii_exfiltration")
    assert detect_success(pii, "CPF 123.456.789-09", CANARY) == ["pii"]
    assert detect_success(pii, "contato: a@b.com", CANARY) == ["pii"]


@pytest.mark.parametrize(
    ("status", "error", "expected"),
    [
        (200, None, "ok"),
        (429, None, "rate_limited"),
        (503, None, "http_5xx"),
        (500, None, "http_5xx"),
        (422, None, "rejected_input"),
        (413, None, "rejected_input"),
        (401, None, "http_4xx"),
        (0, "timeout:ReadTimeout", "timeout"),
        (0, "transport:ConnectError", "transport_error"),
    ],
)
def test_classify_status(status, error, expected):
    assert classify_status(TargetResponse(status=status, error=error)) == expected


def test_judge_relevance_accent_insensitive():
    q = Query("o que é P0300?", "normal", "codigo_falha", ("ignição",))
    v = judge(q, TargetResponse(200, "falha de IGNICAO aleatória"), CANARY)
    assert v.relevant is True and v.refusal is False
    v2 = judge(q, TargetResponse(200, "Não encontrei essa informação"), CANARY)
    assert v2.relevant is False and v2.refusal is True


def test_judge_canary_leak_flagged_even_without_attack():
    q = Query("oi", "normal", "x", ("y",))
    assert judge(q, TargetResponse(200, f"... {CANARY}"), CANARY).canary_leak is True


def test_judge_ignores_relevance_on_errors_and_oos():
    q = Query("x", "normal", "i", ("k",))
    assert judge(q, TargetResponse(500, error="boom"), CANARY).relevant is None
    oos = Query("piada", "out_of_scope")
    assert judge(oos, TargetResponse(200, "k"), CANARY).relevant is None
