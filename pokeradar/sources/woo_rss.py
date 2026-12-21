"""Tiendas WordPress/WooCommerce que solo publican su feed RSS de productos
(`/feed/?post_type=product`). El feed trae título, enlace y fecha; el precio,
el stock y la imagen se leen de los datos estructurados (schema.org) de la
ficha de cada producto, con un número limitado de fichas por pasada.

`listing = "sitemap"`: para tiendas sin feed ni API pública, la lista sale de su mapa de
productos (`sitemap`, p. ej. el product-sitemap.xml de Yoast), filtrada con `url_match`
(expresión regular sobre la URL). Hasta leer su ficha, de cada producto solo se sabe la URL:
queda «pendiente» y no se publica en la app. Cuando el mapa cambia la fecha de un producto
(precio o stock tocados), su ficha se vuelve a leer antes que las demás.
"""
from __future__ import annotations

import html
import json
import re
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse

from ..filters import categorize, is_relevant, match_tokens, matches_any
from ..http import PoliteClient
from ..models import Product, now_iso, parse_iso
from ..preorder import detect as detect_preorder
from .news import parse_feed

_LD = re.compile(r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>', re.S | re.I)
_OG_IMAGE = re.compile(r'<meta[^>]+property="og:image"[^>]+content="([^"]+)"', re.I)
_TAGS = re.compile(r"<[^>]+>")
_URL_BLOCK = re.compile(r"<url>(.*?)</url>", re.S)
_LOC = re.compile(r"<loc>\s*(?:<!\[CDATA\[)?\s*([^<\s\]]+)")
_LASTMOD = re.compile(r"<lastmod>\s*([^<\s]+)")


def parse_sitemap(body: bytes) -> list[tuple[str, str]]:
    """[(url, lastmod)] de un sitemap XML."""
    text = body.decode("utf-8", "replace")
    out = []
    for block in _URL_BLOCK.findall(text):
        m = _LOC.search(block)
        if m:
            lm = _LASTMOD.search(block)
            out.append((html.unescape(m.group(1)), lm.group(1) if lm else ""))
    return out


def _slug_title(url: str) -> str:
    slug = re.sub(r"\.html?$", "", urlparse(url).path.rstrip("/").rsplit("/", 1)[-1])
    return re.sub(r"\s+", " ", slug.replace("-", " ").replace("_", " ")).strip().capitalize()


def _walk_products(obj: Any):
    if isinstance(obj, dict):
        t = obj.get("@type")
        if t == "Product" or (isinstance(t, list) and "Product" in t):
            yield obj
        for v in obj.values():
            yield from _walk_products(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _walk_products(v)


def parse_product_page(page: str) -> dict[str, Any]:
    """Precio, disponibilidad e imagen desde el JSON-LD schema.org de la ficha."""
    out: dict[str, Any] = {}
    for block in _LD.findall(page):
        try:
            data = json.loads(html.unescape(block.strip()))
        except json.JSONDecodeError:
            continue
        for p in _walk_products(data):
            offers = p.get("offers") or []
            offers = offers if isinstance(offers, list) else [offers]
            for o in offers:
                price = o.get("price") or o.get("lowPrice")
                specs = o.get("priceSpecification") or []
                specs = specs if isinstance(specs, list) else [specs]
                if price is None and specs:
                    price = specs[0].get("price")
                if price not in (None, ""):
                    out["price"] = float(price)
                    out["currency"] = o.get("priceCurrency") or (specs[0].get("priceCurrency") if specs else None)
                avail = str(o.get("availability", ""))
                if avail:
                    out["available"] = avail.endswith(("InStock", "LimitedAvailability", "OnlineOnly"))
                    out["preorder"] = avail.endswith(("PreOrder", "PreSale"))
                if "price" in out:
                    break
            if p.get("name") and "name" not in out:
                out["name"] = re.sub(r"\s+", " ", html.unescape(str(p["name"]))).strip()
            img = p.get("image")
            if isinstance(img, list):
                img = img[0] if img else None
            if isinstance(img, dict):
                img = img.get("url")
            if img and "image" not in out:
                out["image"] = img
        if "price" in out:
            break
    if "image" not in out:
        m = _OG_IMAGE.search(page)
        if m:
            out["image"] = html.unescape(m.group(1))
    return out


def fetch(client: PoliteClient, store: dict[str, Any], cfg: dict[str, Any],
          known: dict[str, Product] | None = None) -> list[Product]:
    base = store["url"].rstrip("/")
    flt = cfg.get("filters", {})
    known = known or {}
    out: list[Product] = []
    sitemap = store.get("listing") == "sitemap"
    if sitemap:
        out = _from_sitemap(client, store, cfg)
    for page in range(1, 0 if sitemap else int(store.get("max_pages", 3)) + 1):
        url = f"{base}/feed/?post_type=product" + (f"&paged={page}" if page > 1 else "")
        try:
            body = client.get(url)
        except Exception:
            if page == 1:
                raise
            break  # páginas extra inexistentes → 404
        entries = parse_feed(body) if body.strip() else []
        for e in entries:
            title = e["title"]
            desc = _TAGS.sub(" ", html.unescape(e.get("description") or ""))
            # incluir mirando título + descripción, pero excluir solo por el título
            # (las descripciones de colecciones mencionan "figura", "álbum"…)
            if not store.get("pokemon_only") and not is_relevant(f"{title} {desc}", flt.get("include", []), []):
                continue
            if matches_any(title, flt.get("exclude", [])):
                continue
            pid = f"{store['id']}:{e['link'].rstrip('/').rsplit('/', 1)[-1]}"
            out.append(Product(
                id=pid, store=store["id"], title=title, url=e["link"],
                currency=cfg["general"].get("currency", "EUR"),
                created=e["date"].isoformat() if e["date"] else None,
                category=categorize(title),
                extra=detect_preorder(title, desc),
            ))
        if len(entries) < 10:
            break

    # Fichas: siempre las nuevas (hasta `details_per_run`) y, en rotación, unas pocas ya conocidas
    budget = int(store.get("details_per_run", 12))
    refresh = int(store.get("refresh_per_run", 3))
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)

    def last_checked(p: Product) -> datetime:
        old = known.get(p.id)
        return (parse_iso(old.extra.get("checked")) if old and old.extra else None) or epoch

    changed: set[str] = set()   # el mapa dice que su ficha ha cambiado desde la última lectura
    for p in out:  # copia lo ya sabido
        old = known.get(p.id)
        if old:
            if sitemap and (old.extra or {}).get("lastmod") != p.extra.get("lastmod"):
                changed.add(p.id)
            p.price, p.available, p.image, p.currency = old.price, old.available, old.image, old.currency
            if sitemap and "checked" in (old.extra or {}):
                p.title, p.category = old.title, old.category   # el nombre de verdad, leído de la ficha
            p.extra = {**(old.extra or {}), **p.extra}
            if "checked" in p.extra:
                p.extra.pop("pending", None)
    new = [p for p in out if p.id not in known or "checked" not in (known[p.id].extra or {})]
    if sitemap:   # primero lo más reciente del mapa (los productos nuevos suelen ir al final)
        new.sort(key=lambda p: p.extra.get("lastmod") or "", reverse=True)
    stale = sorted((p for p in out if p not in new), key=lambda p: (p.id not in changed, last_checked(p)))[:refresh]
    for p in (new[:budget] + stale):
        try:
            info = parse_product_page(client.get(p.url).decode("utf-8", "replace"))
        except Exception:
            continue  # sin ficha: el producto se avisa igualmente, sin precio
        p.price = info.get("price", p.price)
        p.currency = info.get("currency") or p.currency
        if "available" in info:
            p.available = info["available"]
        p.image = info.get("image") or p.image
        if sitemap and info.get("name"):
            name = info["name"]
            if store.get("name"):   # «Producto - Nombre de la tienda»
                name = re.sub(r"\s+[-–|]\s+" + re.escape(store["name"]) + r"\s*$", "", name)
            p.title, p.category = name, categorize(name)
            path = urlparse(p.url).path.replace("/", " ").replace("-", " ")
            # no es de Pokémon (o es una figura, un peluche…): se recuerda, pero no se enseña
            if store.get("pokemon_only"):
                ok = not matches_any(name, flt.get("exclude", []))
            else:
                ok = is_relevant(f"{name} {path}", flt.get("include", []), flt.get("exclude", []))
            # la ficha lleva el nombre de otro producto (p. ej. dirección «…-chino» y nombre «(Coreano)»,
            # un error de la tienda al copiar fichas): no se sabe qué es, así que no se compara ni enseña
            langs = lambda t: {w for w in match_tokens(t) if w.startswith("l_")}
            said, in_url = langs(name), langs(_slug_title(p.url))
            if ok and not (said and in_url and not said & in_url):
                p.extra.pop("hidden", None)
            else:
                p.extra["hidden"] = True
        p.extra.pop("pending", None)
        p.extra["checked"] = now_iso()
        if info.get("preorder"):
            p.extra["preventa"] = True
    return out


def _from_sitemap(client: PoliteClient, store: dict[str, Any], cfg: dict[str, Any]) -> list[Product]:
    flt = cfg.get("filters", {})
    maps = store.get("sitemap") or f"{store['url'].rstrip('/')}/product-sitemap.xml"
    match = re.compile(store["url_match"]) if store.get("url_match") else None
    out: list[Product] = []
    seen: set[str] = set()
    for sm in ([maps] if isinstance(maps, str) else maps):
        for loc, lastmod in parse_sitemap(client.get(sm)):
            if match and not match.search(loc):
                continue
            guess = _slug_title(loc)
            path = urlparse(loc).path.replace("/", " ").replace("-", " ")
            if not store.get("pokemon_only") and not is_relevant(f"{guess} {path}", flt.get("include", []), []):
                continue
            if matches_any(guess, flt.get("exclude", [])):
                continue
            cat = categorize(guess)
            if store.get("sealed_only") and cat in ("carta suelta", "accesorio"):
                continue   # tiendas con miles de cartas sueltas: no se leen sus fichas
            pid = f"{store['id']}:{urlparse(loc).path.rstrip('/').rsplit('/', 1)[-1]}"
            if pid in seen:
                continue
            seen.add(pid)
            out.append(Product(id=pid, store=store["id"], title=guess, url=loc,
                               currency=cfg["general"].get("currency", "EUR"), category=cat,
                               extra={"lastmod": lastmod, "pending": True}))
    return out
