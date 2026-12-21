"""Tiendas Shopify: catálogo público `/products.json` (ordenado por publicación).

Opciones de la tienda en config.toml:
- `max_pages`: páginas de 250 productos de `/products.json` (las novedades salen en la primera).
- `collection`: leer solo esa colección en vez de todo el catálogo.
- `collections`: colecciones que se leen ENTERAS además de `/products.json` (p. ej. la colección
  «Pokémon» de una tienda grande, para no perder productos antiguos sin descargar toda la tienda).
  Deben ser colecciones solo de Pokémon: sus productos no necesitan decir «Pokémon» en el título
  (muchas cajas japonesas solo llevan el nombre de la expansión); las exclusiones se aplican igual.
- `collection_pages`: páginas de 250 productos por colección (4 por defecto).
- `collections_mixed = true`: la colección «Pokémon» de la tienda trae también otros juegos (y les
  pone la etiqueta de Pokémon): de esa tienda solo entra lo que dice «Pokémon» en el propio título.
"""
from __future__ import annotations

import html
import re
from typing import Any

from ..filters import categorize, is_relevant, matches_any
from ..http import PoliteClient
from ..models import Product
from ..preorder import detect as detect_preorder


def fetch(client: PoliteClient, store: dict[str, Any], cfg: dict[str, Any]) -> list[Product]:
    base = store["url"].rstrip("/")
    main = f"/collections/{store['collection']}/products.json" if store.get("collection") else "/products.json"
    sources = [(main, int(store.get("max_pages", 2)))]
    sources += [(f"/collections/{c}/products.json", int(store.get("collection_pages", 4)))
                for c in store.get("collections", [])]
    out: list[Product] = []
    seen: set[str] = set()
    only_pokemon = {**store, "pokemon_only": True}   # colecciones Pokémon (ver arriba)
    mixed = bool(store.get("collections_mixed"))
    flt = cfg.get("filters", {})
    for n, (path, max_pages) in enumerate(sources):
        for page in range(1, max_pages + 1):
            data = client.get_json(f"{base}{path}?limit=250&page={page}")
            items = data.get("products", []) if isinstance(data, dict) else []
            for prod in _parse(items, only_pokemon if n else store, cfg, base):
                # de las colecciones extra solo interesa lo sellado (no cientos de cartas sueltas o gradeadas)
                if n and prod.category == "carta suelta":
                    continue
                if mixed and not is_relevant(prod.title, flt.get("include", []), flt.get("exclude", [])):
                    continue
                if prod.id not in seen:
                    seen.add(prod.id)
                    out.append(prod)
            if len(items) < 250:
                break
    return out


def _parse(items: list[dict[str, Any]], store: dict[str, Any], cfg: dict[str, Any], base: str) -> list[Product]:
    flt = cfg.get("filters", {})
    currency = store.get("currency") or cfg["general"].get("currency", "EUR")
    out: list[Product] = []
    for p in items:
        tags = p.get("tags") or []
        tags = tags if isinstance(tags, list) else str(tags).split(",")
        ptype = p.get("product_type") or ""
        # (el "vendor" no se usa: algunas tiendas ponen su propio nombre, p. ej. "La Tienda Pokémon")
        text = " ".join([p.get("title", ""), ptype, " ".join(tags)])
        # pokemon_only: tienda dedicada a Pokémon cuyos títulos no siempre dicen "Pokémon"
        if store.get("pokemon_only"):
            if matches_any(text, flt.get("exclude", [])):
                continue
        elif not is_relevant(text, flt.get("include", []), flt.get("exclude", [])):
            continue
        variants = p.get("variants") or []
        images = p.get("images") or []
        image = images[0].get("src") if images else None
        # algunas tiendas meten HTML en el título («Pokemon <br> Sun & Moon <br> Theme Deck»)
        title = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html.unescape(p.get("title", "")))).strip()
        base_url = f"{base}/products/{p.get('handle', '')}"
        category = categorize(title, ptype)
        common = dict(store=store["id"], currency=currency, created=p.get("created_at") or p.get("published_at"))
        preorder = detect_preorder(text, re.sub(r"<[^>]+>", " ", p.get("body_html") or "")[:4000])
        named = [v for v in variants if (v.get("title") or "Default Title").strip() != "Default Title"]
        # Versiones que no son cartas («Solo Figura», «Caja vacía»…): fuera, igual que un producto excluido.
        # Antes entraban como «Producto – Solo Figura», la limpieza de excluidos las borraba del catálogo
        # y en la pasada siguiente volvían a ser «nuevas»: el mismo aviso cada 15 minutos.
        excl = flt.get("exclude", [])
        wanted = [v for v in variants if not matches_any(str(v.get("title") or ""), excl)]
        if variants and not wanted:
            continue   # todas sus versiones están excluidas
        if category == "sellado" and len(named) > 1:
            # (se decide con todas las versiones, para que los ids de las que quedan no cambien)
            named = [v for v in named if v in wanted]
            # Varias versiones (idioma, estado de la caja…) con stock y precio distintos: cada una es una
            # oferta propia y el enlace abre la ficha con esa versión ya elegida. Si no, la app diría
            # «En stock» porque hay inglés aunque la ficha se abra en español agotado.
            for v in named:
                vimg = (v.get("featured_image") or {}).get("src") if isinstance(v.get("featured_image"), dict) else None
                price = float(v["price"]) if v.get("price") not in (None, "") else None
                out.append(Product(
                    id=f"{store['id']}:{p['id']}:{v['id']}",
                    title=f"{title} – {v['title'].strip()}",
                    url=f"{base_url}?variant={v['id']}",
                    price=price or None,
                    available=bool(v["available"]) if "available" in v else None,
                    image=vimg or image,
                    category=category,
                    extra=dict(preorder),
                    **common,
                ))
            continue
        # precio y stock solo de las versiones que cuentan (no el de una figura suelta más barata)
        prices = [float(v["price"]) for v in wanted if v.get("price") not in (None, "")]
        avail = [bool(v.get("available")) for v in wanted if "available" in v]
        price = min(prices) if prices else None
        out.append(Product(
            id=f"{store['id']}:{p['id']}",
            title=title,
            url=base_url,
            price=price if price else None,   # 0,00 € = "sin precio" (p. ej. preventa sin fijar)
            available=any(avail) if avail else None,
            image=image,
            category=category,
            # preventa: título/etiquetas/tipo ("Preventa", "pre-order-Q42026"…) o fecha de salida futura
            extra=preorder,
            **common,
        ))
    return out
