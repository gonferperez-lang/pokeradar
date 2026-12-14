"""Idioma de la edición de un producto sellado, para no agrupar ni comparar ediciones distintas.

Muchas tiendas no dicen el idioma en el título. Se deduce, de más a menos fiable:
1. El título lo dice: «(JP)», «Inglés», «Japonais», «TCHN»… (`filters.match_tokens`).
2. Un código de expansión que solo usan las ediciones asiáticas («SV2a», «S1W», «M1L», «CSV7C»…) o una
   colección que solo existe en Japón («Clay Burst», «Eevee Heroes», «VSTAR Universe»…).
3. El nombre de la colección está en un solo idioma según TCGdex: «Nebel der Sagen» → alemán,
   «Caos Creciente» → español, «Destined Rivals» → inglés.
4. El enlace del producto: «…-booster-box-japans», «…-sword-shield-s1w-booster-box», «…-journey-together-en».
5. El idioma por defecto de la tienda (`default_lang`; las tiendas españolas no tienen).

Algunas colecciones inglesas se llaman igual que una japonesa («Forbidden Light», «Black Bolt», «151»…) y las
tiendas llaman a veces «Sword & Shield» o «Scarlet & Violet» a las primeras cajas japonesas de esas series.
Si nada más dice el idioma, la caja o el sobre suelto podrían ser japoneses: no se comparan con Cardmarket.
"""
from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import unquote, urlsplit

from .filters import ASIAN, LANG_PREFIX, fold, match_tokens

# Códigos de expansión de las ediciones japonesa y coreana: letra al final («sv2a», «sv4k», «sv11b», «s1w», «s12a»,
# «sm8a», «m1l», «m6a»). Los ingleses no la llevan («sv10», «sv3pt5», «swsh12pt5», «me02»).
_JP_CODE = re.compile(r"\b(?:sv|sm|s|m)\d{1,2}[a-z]\b")
# Ediciones chinas: terminan en «c» («CSV7C», «CS2aC», «CBB4C», «S4aC», «CSV9.5C», «151C»)
_CN_CODE = re.compile(r"\b(?:csv|cs|cbb|s)\d{1,2}(?:\.\d)?[a-z]?c\b|\b151 ?c\b")

# Colecciones que solo existen en Japón (y Corea), con el nombre con que las venden las tiendas europeas
JP_ONLY = """
collection sun|collection moon|islands await you|alolan moonlight|to have seen the battle rainbow
|darkness that consumes light|awakened heroes|ultradimensional beasts|ultra sun|ultra moon|gx ultra shiny
|ultra force|champion road|dragon storm|thunderclap spark|fairy rise|sky legends|explosive impact
|super burst impact|full metal wall|fullmetal wall|double blaze|gg end|tag bolt|night unison|miracle twins?
|remix bout|dream league|alter genesis|tag all stars|dark order|rebellion crash|explosive walker
|explosion walker|infinity zone|legendary heartbeat|amazing volt tackle|shiny star v|single strike master
|rapid strike master|matchless fighters|peerless fighters|jet black spirit|jet black poltergeist|silver lance
|eevee heroes|skyscraping perfection|towering perfection|blue sky stream|fusion arts|vmax climax|vmax rising
|star birth|battle region|time gazer|space juggler|dark phantasma|lost abyss|incandescent arcana
|paradigm trigger|vstar universe|scarlet ex|violet ex|triplet beat|triple beat|snow hazard|clay burst
|shiny treasure|ruler of the black flame|raging surf|ancient roar|future flash|wild force|cyber judge
|crimson haze|mask of change|night wanderer|stellar miracle|paradise dragona|super electric breaker
|terastal festival|terastal fest|battle partners|heat wave arena|glory of (the )?team rocket|mega brave
|mega symphonia|inferno x|mega dream ex|nihil zero|munikis zero|abyss eye|ninja spinner|aura seeker
|storm emeralda?|25th anniversary collection|space time creation
"""
_JP_ONLY = re.compile(r"(?<![a-z0-9])(?:" + JP_ONLY.replace("\n", "").strip() + r")(?![a-z0-9])")

# Colecciones inglesas que se llaman igual que una japonesa
JP_SHARED = frozenset({"forbidden light", "shining legends", "black bolt", "white flare", "151", "pokemon go",
                       "30th celebration", "30th anniversary"})
# Formatos que también tiene la edición japonesa (ETB, Booster Bundle, blísteres… son solo occidentales)
JP_FORMATS = frozenset({"display", "sobre"})

NameLang = Callable[[str], "tuple[str | None, bool]"]


def _words(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9&. ]+", " ", fold(text))).strip()


def asian_hint(text: str) -> str | None:
    """«l_jp»/«l_cn» si el texto trae un código de expansión asiático o una colección solo japonesa."""
    t = _words(text)
    if _CN_CODE.search(t):
        return "l_cn"
    if _JP_CODE.search(t) or _JP_ONLY.search(t):
        return "l_jp"
    return None


def _slug(url: str) -> str:
    """Última parte de la dirección del producto, sin la versión ni números finales («…-jp-823792»)."""
    try:
        path = urlsplit(url or "").path
    except ValueError:
        return ""
    last = unquote(path.rstrip("/").rsplit("/", 1)[-1])
    last = re.sub(r"\.(html?|php)$", "", last)
    return re.sub(r"(?:[-_]\d+)+$", "", last)


@dataclass(frozen=True)
class Edition:
    langs: frozenset[str]   # {"l_en"}, {"l_jp"}… (vacío: no se sabe; varios: lote con varios idiomas)
    source: str = ""        # titulo · codigo · coleccion · enlace · tienda
    shared: bool = False    # la colección se llama igual en Japón (ver JP_SHARED)

    @property
    def lang(self) -> str | None:
        return next(iter(self.langs)) if len(self.langs) == 1 else None

    @property
    def asian(self) -> bool:
        return bool(self.langs & ASIAN)

    @property
    def known(self) -> bool:
        """El idioma sale del propio producto (no del idioma por defecto de la tienda)."""
        return bool(self.langs) and self.source != "tienda"

    def cardmarket(self, kind: str | None) -> bool:
        """¿Se puede comparar con Cardmarket, que cotiza la edición inglesa?"""
        if self.lang != "l_en":
            return False
        return not (self.shared and self.source == "tienda" and kind in JP_FORMATS)


def resolve(title: str, url: str = "", default: str | None = None, names: NameLang | None = None) -> Edition:
    """Idioma de la edición (ver el principio del módulo). `names`: idioma por el nombre de la colección
    (`CardValue.name_lang`); `default`: idioma por defecto de la tienda («l_en», «l_fr»…)."""
    explicit = frozenset(w for w in match_tokens(title) if w.startswith(LANG_PREFIX))
    if explicit:
        return Edition(explicit, "titulo")
    hint = asian_hint(title)
    if hint:
        return Edition(frozenset({hint}), "codigo")
    shared = False
    if names:
        lang, shared = names(title)
        if lang:
            return Edition(frozenset({lang}), "coleccion", shared)
    slug = _slug(url)
    if slug:
        in_url = frozenset(w for w in match_tokens(slug) if w.startswith(LANG_PREFIX))
        hint = asian_hint(slug)
        if len(in_url) == 1 or (not in_url and hint):
            return Edition(in_url or frozenset({hint}), "enlace", shared)
    if default:
        return Edition(frozenset({default}), "tienda", shared)
    return Edition(frozenset(), "", shared)
