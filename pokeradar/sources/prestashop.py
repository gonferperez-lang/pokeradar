"""Tiendas PrestaShop 1.7+: la lista de productos de cada categoría en JSON.

Es la misma lista que pide la propia web al cambiar de página (`Accept: application/json` sobre
la URL de la categoría). Trae nombre, precio, imagen y enlace. El stock sale del
botón de compra (`add_to_cart_url` vacío = no se puede comprar) y de lo que la web pinta junto a
cada producto («Agotado», «Preventa»…).

Config de la tienda:
- `categories`: rutas de las categorías de Pokémon (p. ej. "9755-merchandising-cartas-coleccionables").
- `max_pages` (por categoría, por defecto 3) y `per_page` (por defecto 100; la web puede dar menos).
"""
from __future__ import annotations

import html
import re
from typing import Any

from ..filters import categorize, is_relevant
from ..http import PoliteClient
from ..models import Product
from ..preorder import detect as detect_preorder

_TAGS = re.compile(r"<[^>]+>")
_SOLD_OUT = re.compile(r"\bagotad[oa]s?\b|\bsin stock\b|\bfuera de stock\b|\bno disponible\b|\bout[ -]of[ -]stock\b"
                       r"|\bproduct-unavailable\b", re.I)


def _chunks(rendered: str, products: list[dict[str, Any]]) -> dict[str, str]:
    """Trozo del HTML de la lista que corresponde a cada producto (desde su enlace hasta el siguiente)."""
    pos = []
    for p in products:
        url = str(p.get("url") or "")
        i = rendered.find(url) if url else -1
        if i >= 0:
            pos.append((i, str(p.get("id_product"))))
    pos.sort()
    out = {}
    for n, (i, pid) in enumerate(pos):
        end = pos[n + 1][0] if n + 1 < len(pos) else len(rendered)
        out[pid] = rendered[i:end]
    return out


def fetch(client: PoliteClient, store: dict[str, Any], cfg: dict[str, Any]) -> list[Product]:
    base = store["url"].rstrip("/")
    per_page = int(store.get("per_page", 100))
    out: list[Product] = []
    seen: set[str] = set()
    for cat in store.get("categories") or []:
        for page in range(1, int(store.get("max_pages", 3)) + 1):
            data = client.get_json(f"{base}/{cat.strip('/')}?page={page}&resultsPerPage={per_page}")
            items = data.get("products") if isinstance(data, dict) else None
            if not items:
                break
            for prod in _parse(items, str(data.get("rendered_products") or ""), store, cfg, base):
                if prod.id not in seen:
                    seen.add(prod.id)
                    out.append(prod)
            pag = data.get("pagination") or {}
            if page >= int(pag.get("pages_count") or 1):
                break
    return out


def _parse(items: list[dict[str, Any]], rendered: str, store: dict[str, Any], cfg: dict[str, Any],
           base: str) -> list[Product]:
    flt = cfg.get("filters", {})
    chunks = _chunks(rendered, items)
    out: list[Product] = []
    for p in items:
        name = re.sub(r"\s+", " ", html.unescape(str(p.get("name") or ""))).strip()
        cat = html.unescape(str(p.get("category_name") or ""))
        if not name or not is_relevant(f"{name} {cat}", flt.get("include", []), flt.get("exclude", [])):
            continue
        shown = re.sub(r"\s+", " ", html.unescape(_TAGS.sub(" ", chunks.get(str(p.get("id_product")), ""))))
        extra = detect_preorder(f"{name} {shown}", html.unescape(_TAGS.sub(" ", str(p.get("description_short") or ""))))
        available: bool | None = p.get("add_to_cart_url") is not None
        if _SOLD_OUT.search(shown) and not extra.get("preventa"):
            available = False
        price = p.get("price_amount")
        cover = p.get("cover") or {}
        image = ((cover.get("large") or cover.get("medium") or cover.get("bySize", {}).get("home_default") or {})
                 .get("url")) if isinstance(cover, dict) else None
        out.append(Product(
            id=f"{store['id']}:{p.get('id_product')}",
            store=store["id"],
            title=name,
            url=str(p.get("url") or p.get("link") or base),
            price=round(float(price), 2) if price not in (None, "") else None,
            currency=cfg["general"].get("currency", "EUR"),
            available=available,
            image=image,
            category=categorize(name),
            extra=extra,
        ))
    return out
