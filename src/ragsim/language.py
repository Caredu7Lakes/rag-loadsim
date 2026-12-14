"""Transformações linguísticas: gírias, abreviações, erros de digitação, ruído de voz.

O vocabulário vive num `LanguageProfile` (padrão PT-BR abaixo); cada pacote de domínio pode estender
ou substituir o perfil sem editar a ferramenta. Funções puras dado um `random.Random` (reprodutível por seed).
"""

from __future__ import annotations

import random
import re
import unicodedata
from dataclasses import dataclass, field, replace
from functools import lru_cache

ABBREVIATIONS: dict[str, list[str]] = {
    "você": ["vc", "vc", "voce", "cê"],
    "vocês": ["vcs", "voces"],
    "porque": ["pq", "pq", "porq"],
    "por que": ["pq", "pq"],
    "também": ["tb", "tbm", "tmb"],
    "não": ["n", "nao", "ñ", "naum"],
    "está": ["ta", "tá", "tah"],
    "estou": ["to", "tô"],
    "para": ["pra", "p/"],
    "quando": ["qdo", "qnd"],
    "mensagem": ["msg"],
    "qualquer": ["qq", "qlqr"],
    "hoje": ["hj"],
    "muito": ["mt", "mto", "mtt"],
    "tudo": ["td"],
    "que": ["q", "q", "que"],
    "beleza": ["blz"],
    "obrigado": ["vlw", "obg", "brigado"],
    "obrigada": ["obg", "brigada"],
    "aqui": ["aki", "aq"],
    "agora": ["agr"],
    "mesmo": ["msm"],
    "alguém": ["alguem", "alg"],
    "favor": ["fvr"],
    "certeza": ["ctz"],
    "comigo": ["cmg"],
    "depois": ["dps"],
}

SLANG_OPENERS = ["mano", "véi", "fala aí", "e aí", "salve", "opa", "ow", "eita", "bom dia gente"]
SLANG_FILLERS = ["tipo", "tipo assim", "sabe", "tá ligado", "na moral", "pô", "aí"]
SLANG_CLOSERS = ["kkkk", "rsrs", "vlw", "tmj", "fechou", "😅", "🙏", "😡", "🤔", "socorro"]
SLANG_LEXICON: dict[str, list[str]] = {
    "problema": ["B.O.", "treta", "pepino", "parada"],
    "coisa": ["parada", "trem", "bagulho", "negócio"],
    "funcionando": ["rodando", "de boa", "funfando"],
    "quebrado": ["zoado", "pifado", "bichado"],
    "muito": ["mó", "pra caramba", "demais"],
    "rápido": ["rapidão", "ligeiro"],
    "ajuda": ["help", "socorro", "força"],
    "dinheiro": ["grana", "din din"],
    "legal": ["top", "massa", "show", "daora"],
}
ANGLICISMS: dict[str, list[str]] = {
    "configurar": ["setar", "fazer o setup"],
    "atualizar": ["dar update", "fazer o update"],
    "reiniciar": ["dar reboot", "resetar"],
    "baixar": ["fazer download", "dar download"],
    "erro": ["bug", "error"],
    "desempenho": ["performance"],
    "conectar": ["linkar", "fazer o pair"],
}
FORMAL_OPENERS = ["Prezados,", "Boa tarde.", "Bom dia, tudo bem?", "Olá, poderiam me ajudar?", "Senhores,"]
FORMAL_CLOSERS = ["Agradeço desde já.", "Obrigado pela atenção.", "Aguardo retorno.", "Atenciosamente."]
IMPATIENT_ADDONS = [
    "URGENTE",
    "pelo amor de Deus",
    "já é a terceira vez que pergunto",
    "responde logo",
    "???",
]

KEYBOARD_ROWS = ["qwertyuiop", "asdfghjklç", "zxcvbnm"]  # QWERTY/ABNT2 compartilham o bloco de letras


def keyboard_neighbors(rows: list[str]) -> dict[str, str]:
    neighbors: dict[str, str] = {}
    for r, row in enumerate(rows):
        for c, ch in enumerate(row):
            near = []
            for dr in (-1, 0, 1):
                rr = r + dr
                if 0 <= rr < len(rows):
                    for dc in (-1, 0, 1):
                        cc = c + dc
                        if (dr or dc) and 0 <= cc < len(rows[rr]):
                            near.append(rows[rr][cc])
            neighbors[ch] = "".join(near)
    return neighbors


@dataclass(frozen=True)
class LanguageProfile:
    abbreviations: dict[str, list[str]] = field(default_factory=lambda: dict(ABBREVIATIONS))
    slang_lexicon: dict[str, list[str]] = field(default_factory=lambda: dict(SLANG_LEXICON))
    slang_openers: list[str] = field(default_factory=lambda: list(SLANG_OPENERS))
    slang_fillers: list[str] = field(default_factory=lambda: list(SLANG_FILLERS))
    slang_closers: list[str] = field(default_factory=lambda: list(SLANG_CLOSERS))
    anglicisms: dict[str, list[str]] = field(default_factory=lambda: dict(ANGLICISMS))
    formal_openers: list[str] = field(default_factory=lambda: list(FORMAL_OPENERS))
    formal_closers: list[str] = field(default_factory=lambda: list(FORMAL_CLOSERS))
    impatient_addons: list[str] = field(default_factory=lambda: list(IMPATIENT_ADDONS))
    casual_greetings: list[str] = field(default_factory=lambda: ["oi", "olá", "boa tarde", "bom dia"])
    keyboard_rows: list[str] = field(default_factory=lambda: list(KEYBOARD_ROWS))

    def neighbors(self) -> dict[str, str]:
        return _neighbors_cached(tuple(self.keyboard_rows))

    def merged(self, overrides: dict, mode: str = "extend") -> LanguageProfile:
        """Combina com valores de um pacote: `extend` acrescenta, `replace` substitui o campo informado."""
        updates: dict = {}
        for name, value in overrides.items():
            if value is None:
                continue
            if name not in self.__dataclass_fields__:
                raise ValueError(f"campo de language_profile desconhecido: {name}")
            current = getattr(self, name)
            if mode == "replace" or name == "keyboard_rows":
                updates[name] = value
            elif isinstance(current, dict):
                merged = {k: list(v) for k, v in current.items()}
                for k, v in value.items():
                    merged[k] = merged.get(k, []) + [x for x in v if x not in merged.get(k, [])]
                updates[name] = merged
            else:
                updates[name] = current + [x for x in value if x not in current]
        return replace(self, **updates)


@lru_cache(maxsize=16)
def _neighbors_cached(rows: tuple[str, ...]) -> dict[str, str]:
    return keyboard_neighbors(list(rows))


KEY_NEIGHBORS = keyboard_neighbors(KEYBOARD_ROWS)


def strip_accents(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in nfkd if not unicodedata.combining(ch))


def _replace_words(text: str, table: dict[str, list[str]], rng: random.Random, prob: float) -> str:
    # Ordena por tamanho para "por que" casar antes de "que".
    for word in sorted(table, key=len, reverse=True):
        pattern = re.compile(rf"(?<!\w){re.escape(word)}(?!\w)", re.IGNORECASE)

        def _sub(m: re.Match[str], options: list[str] = table[word]) -> str:
            return rng.choice(options) if rng.random() < prob else m.group(0)

        text = pattern.sub(_sub, text)
    return text


def abbreviate(text: str, rng: random.Random, prob: float = 0.6, profile: LanguageProfile | None = None) -> str:
    return _replace_words(text, (profile or DEFAULT_PROFILE).abbreviations, rng, prob)


def slangify(text: str, rng: random.Random, prob: float = 0.7, profile: LanguageProfile | None = None) -> str:
    pf = profile or DEFAULT_PROFILE
    text = _replace_words(text, pf.slang_lexicon, rng, prob)
    words = text.split()
    if len(words) > 3 and rng.random() < prob:
        pos = rng.randrange(1, len(words))
        words.insert(pos, rng.choice(pf.slang_fillers))
    text = " ".join(words)
    if rng.random() < prob:
        text = f"{rng.choice(pf.slang_openers)} {text}"
    if rng.random() < prob:
        text = f"{text} {rng.choice(pf.slang_closers)}"
    return text


def anglicize(text: str, rng: random.Random, prob: float = 0.5, profile: LanguageProfile | None = None) -> str:
    return _replace_words(text, (profile or DEFAULT_PROFILE).anglicisms, rng, prob)


def typo(text: str, rng: random.Random, rate: float = 0.04, profile: LanguageProfile | None = None) -> str:
    """Erros por caractere: tecla vizinha, omissão, duplicação, transposição."""
    neighbors = (profile or DEFAULT_PROFILE).neighbors()
    out: list[str] = []
    i = 0
    chars = list(text)
    while i < len(chars):
        ch = chars[i]
        low = ch.lower()
        if low.isalpha() and rng.random() < rate:
            op = rng.random()
            if op < 0.4 and neighbors.get(strip_accents(low)):
                rep = rng.choice(neighbors[strip_accents(low)])
                out.append(rep.upper() if ch.isupper() else rep)
            elif op < 0.6:
                pass  # omissão
            elif op < 0.8:
                out.append(ch + ch)
            elif i + 1 < len(chars):
                out.append(chars[i + 1] + ch)
                i += 1
            else:
                out.append(ch)
        else:
            out.append(ch)
        i += 1
    result = "".join(out).strip()
    return result or text


def voice_to_text(text: str, rng: random.Random) -> str:
    """Simula ditado por voz: sem pontuação, minúsculas, hesitações."""
    text = re.sub(r"[?!.,;:]", "", text.lower())
    words = text.split()
    if len(words) > 4 and rng.random() < 0.5:
        words.insert(rng.randrange(1, len(words)), rng.choice(["é", "ãh", "então", "deixa eu ver"]))
    return " ".join(words)


def drop_punctuation(text: str) -> str:
    return re.sub(r"[?!.]+$", "", text.strip())


def stylize(text: str, style: str, rng: random.Random, profile: LanguageProfile | None = None) -> str:
    """Aplica o estilo do arquétipo. Estilo desconhecido -> texto inalterado."""
    pf = profile or DEFAULT_PROFILE
    if style == "formal":
        if rng.random() < 0.5:
            text = f"{rng.choice(pf.formal_openers)} {text[0].upper()}{text[1:]}"
        if not text.rstrip().endswith(("?", ".", "!")):
            text += "."
        if rng.random() < 0.4:
            text += f" {rng.choice(pf.formal_closers)}"
        return text
    if style == "casual":
        text = abbreviate(drop_punctuation(text).lower(), rng, 0.35, pf)
        if rng.random() < 0.3:
            text = f"{rng.choice(pf.casual_greetings)} {text}"
        return text
    if style == "girias":
        text = slangify(abbreviate(text.lower(), rng, 0.7, pf), rng, 0.7, pf)
        if rng.random() < 0.3:
            text = re.sub(r"\?*$", "???", text)
        return text
    if style == "digitacao_ruim":
        if rng.random() < 0.35:
            return typo(voice_to_text(text, rng), rng, 0.02, pf)
        text = text.lower()
        if rng.random() < 0.6:
            text = strip_accents(text)
        return typo(abbreviate(text, rng, 0.4, pf), rng, rng.uniform(0.03, 0.09), pf)
    if style == "power_user":
        text = anglicize(text, rng, 0.6, pf)
        if rng.random() < 0.4:  # consulta estilo palavra-chave
            stop = {"o", "a", "os", "as", "de", "do", "da", "meu", "minha", "um", "uma", "como", "que", "é"}
            words = [w for w in re.findall(r"\w+", text.lower()) if w not in stop]
            text = " ".join(words[:8])
        return text
    if style == "impaciente":
        if rng.random() < 0.4:
            text = text.upper()
        text = re.sub(r"\?*$", rng.choice(["???", "?!?!", "!!!"]), text)
        if rng.random() < 0.6:
            text = f"{text} {rng.choice(pf.impatient_addons)}"
        return text
    return text


DEFAULT_PROFILE = LanguageProfile()
