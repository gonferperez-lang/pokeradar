"""Avisos push al iPhone: ntfy (app gratuita) y, opcionalmente, Telegram."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field, replace
from typing import Any

from .cardvalue import verdict_text
from .deals import describe as describe_deal
from .focus import names as focus_names
from .filters import matches_any
from .http import PoliteClient, RateLimited

ICON = {"new": "🆕", "restock": "🔁", "price_drop": "💸", "news": "📰", "preorder": "📅", "preorder_open": "🔓",
        "chollo": "🔥", "objetivo": "🎯"}
LABEL = {"new": "Nuevo", "restock": "Vuelve a stock", "price_drop": "Baja de precio", "news": "Noticia",
         "preorder": "Preventa", "preorder_open": "Ya se puede reservar", "chollo": "Chollo",
         "objetivo": "Precio objetivo"}
MESES = ["", "ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic"]


def fecha_salida(salida: str | None) -> str:
    """'2026-11-14' → 'sale el 14 nov 2026' · '2026-11' → 'sale en nov 2026'."""
    if not salida:
        return ""
    p = salida.split("-")
    if len(p) == 3:
        return f"sale el {int(p[2])} {MESES[int(p[1])]} {p[0]}"
    return f"sale en {MESES[int(p[1])]} {p[0]}"


@dataclass
class Message:
    title: str
    body: str
    url: str = ""
    image: str | None = None
    priority: int = 3
    tags: list[str] = field(default_factory=list)
    retries: int = 0          # pasadas en las que ntfy lo rechazó por exceso de avisos (HTTP 429)
    ntfy_only: bool = False   # reintento de un aviso que Telegram ya recibió


def _price(e: dict[str, Any]) -> str:
    if e.get("price") is None:
        return ""
    txt = f"{e['price']:.2f} €".replace(".", ",")
    if e.get("old_price"):
        txt += f" (antes {e['old_price']:.2f} €)".replace(".", ",")
    return txt


def select(events: list[dict[str, Any]], cfg: dict[str, Any]) -> list[tuple[dict[str, Any], bool]]:
    """Devuelve [(evento, es_prioritario)] según la configuración de avisos."""
    n = cfg.get("notifications", {})
    pre = n.get("notify_preorders", True)
    enabled = {"new": n.get("notify_new", True), "restock": n.get("notify_restock", True),
               "price_drop": bool(n.get("notify_price_drop_pct")), "news": n.get("notify_news", True),
               "preorder": pre, "preorder_open": pre, "chollo": n.get("notify_chollos", True)}
    cats = set(n.get("categories", ["sellado"]))
    watch = n.get("watchlist", [])
    chosen = []
    for e in events:
        deal = bool(e.get("chollo")) and n.get("notify_chollos", True)
        focus = bool(e.get("focus")) and e["type"] != "news"
        follow = bool(e.get("follow"))   # productos que sigues desde la app: siempre
        if not enabled.get(e["type"]) and not deal and not focus and not follow:
            continue
        # preventas, chollos, colecciones vigiladas y productos seguidos: siempre prioritarios
        hot = (e["type"] in ("preorder", "preorder_open") or deal or focus or follow
               or (matches_any(e["title"], watch) if watch else False))
        if e["type"] == "news" or hot or e.get("category") in cats:
            chosen.append((e, hot))
    chosen.sort(key=lambda t: not t[1])  # prioritarios primero
    return chosen


def build(events: list[dict[str, Any]], cfg: dict[str, Any], store_names: dict[str, str]) -> list[Message]:
    chosen = select(events, cfg)
    fnames = focus_names(cfg)
    limit = max(1, int(cfg.get("notifications", {}).get("max_per_run", 8)))
    msgs: list[Message] = []
    show = chosen if len(chosen) <= limit else chosen[: limit - 1]
    for e, hot in show:
        store = store_names.get(e["store"], e["store"])
        head = f"{ICON[e['type']]} {LABEL[e['type']]} · {store}"
        if e.get("chollo") and e["type"] != "chollo":
            head = f"🔥 Chollo · {LABEL[e['type']]} · {store}"
        if e.get("focus"):   # «⭐ 151 · 💸 Baja de precio · Cardzone»
            head = f"⭐ {fnames.get(e['focus'], e['focus'])} · {head}"
        if e.get("follow") and e["type"] != "objetivo":
            head = f"👁️ Seguido · {head}"
        if e["type"] == "news" and e.get("source"):
            head += f" ({e['source']})"
        body = e["title"]
        if e["type"] == "objetivo" and e.get("target"):
            body += f"\n🎯 Tu objetivo: {e['target']:.2f} €".replace(".", ",")
        extra = " · ".join(x for x in [_price(e), fecha_salida(e.get("salida")),
                                        "sin stock" if e.get("available") is False and e["type"] != "preorder" else ""] if x)
        if extra:
            body += f"\n{extra}"
        ch = e.get("chollo")
        if ch and ch.get("vs") != "cm":   # el de Cardmarket ya lo dice la línea 🏷️
            body += f"\n{describe_deal(ch)}"
        elif ch and not (e.get("valor") or {}).get("market"):
            body += f"\n{describe_deal(ch)}"
        for line in verdict_text(e.get("valor")):  # cartas más caras + si compensa abrirlo
            body += f"\n{line}"
        msgs.append(Message(title=head, body=body, url=e.get("url", ""), image=e.get("image"),
                            priority=5 if hot else (4 if e["type"] != "news" else 3),
                            tags=["fire"] if hot else []))
    rest = chosen[len(show):]
    if rest:
        stores = sorted({store_names.get(e["store"], e["store"]) for e, _ in rest})
        msgs.append(Message(
            title=f"📦 {len(rest)} novedades más",
            body="En: " + ", ".join(stores) + "\nÁbrelas en PokéRadar.",
            url=(os.environ.get("APP_URL") or "").strip(), priority=3, tags=["package"]))
    return msgs


def _eur(v: float) -> str:
    return f"{v:.2f} €".replace(".", ",")


def digest(events: list[dict[str, Any]], products: list[Any], day: str, store_names: dict[str, str]) -> Message:
    """Resumen del día en un solo aviso: qué ha pasado hoy y lo mejor que hay ahora."""
    today = [e for e in events if (e.get("at") or "").startswith(day)]
    count = lambda *kinds: sum(1 for e in today if e["type"] in kinds)  # noqa: E731
    parts = [f"🆕 {count('new')} nuevos", f"🔁 {count('restock', 'preorder_open')} repuestos",
             f"📅 {count('preorder')} preventas", f"🔥 {count('chollo') + sum(1 for e in today if e.get('chollo') and e['type'] != 'chollo')} chollos"]
    lines = [" · ".join(parts)]
    live = [p for p in products if p.kind == "product" and p.available is True and not (p.extra or {}).get("unseen")]
    deals = sorted((p for p in live if (p.extra or {}).get("chollo")), key=lambda p: -p.extra["chollo"]["pct"])[:3]
    if deals:
        lines.append("\nChollos ahora:")
        lines += [f"🔥 {p.title[:60]} · {_eur(p.price)} (−{round(p.extra['chollo']['pct'] * 100)} %) · "
                  f"{store_names.get(p.store, p.store)}" for p in deals]
    drops = sorted((p for p in live if (p.extra or {}).get("baja7")), key=lambda p: -p.extra["baja7"]["pct"])[:3]
    if drops:
        lines.append("\nBajadas de la semana:")
        lines += [f"💸 {p.title[:60]} · {_eur(p.price)} (antes {_eur(p.extra['baja7']['de'])}) · "
                  f"{store_names.get(p.store, p.store)}" for p in drops]
    return Message(title="📋 Resumen del día · PokéRadar", body="\n".join(lines)[:3500],
                   url=(os.environ.get("APP_URL") or "").strip(), priority=3, tags=["newspaper"])


def send(messages: list[Message], client: PoliteClient,
         retry_later: list[Message] | None = None) -> list[str]:
    """Envía por los canales configurados. Devuelve la lista de errores (vacía si todo ok).

    `retry_later`: aquí se guardan los avisos que ntfy rechaza por exceso de avisos (HTTP 429), para
    reintentarlos en la pasada siguiente en vez de perderlos. Tras el primer 429 no se insiste con los
    demás avisos de la pasada: se guardan también."""
    errors: list[str] = []
    ntfy_limited = False
    # GitHub pasa los secrets inexistentes como texto vacío: se tratan como "no definido"
    env = lambda k: (os.environ.get(k) or "").strip()  # noqa: E731
    topic = env("NTFY_TOPIC")
    server = (env("NTFY_SERVER") or "https://ntfy.sh").rstrip("/")
    tg_token, tg_chat = env("TELEGRAM_BOT_TOKEN"), env("TELEGRAM_CHAT_ID")
    if not topic and not (tg_token and tg_chat):
        return ["No hay canal de avisos: crea el secret NTFY_TOPIC en GitHub "
                "(Settings → Secrets and variables → Actions → pestaña Secrets)."]
    if topic and not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", topic):
        return [f"El tema de ntfy («{topic[:3]}…», {len(topic)} caracteres) no es válido: usa solo letras sin "
                "acentos ni ñ, números, guiones (-) y guiones bajos (_), sin espacios y con 64 caracteres como máximo."]
    if not server.startswith(("http://", "https://")):
        return ["NTFY_SERVER debe empezar por https:// (o bórralo para usar https://ntfy.sh)."]
    headers = {}
    if env("NTFY_TOKEN"):
        headers["Authorization"] = f"Bearer {env('NTFY_TOKEN')}"
    for m in messages:
        if topic and ntfy_limited and retry_later is not None:
            retry_later.append(replace(m, ntfy_only=True))   # ntfy ya ha pedido esperar en esta pasada
        elif topic:
            payload: dict[str, Any] = {"topic": topic, "title": m.title, "message": m.body,
                                       "priority": m.priority, "tags": m.tags}
            if m.url:
                payload["click"] = m.url
                payload["actions"] = [{"action": "view", "label": "Abrir", "url": m.url}]
            if m.image:
                payload["attach"] = m.image
            try:
                client.post_json(server + "/", payload, headers=headers, check_robots=False)
            except RateLimited as e:
                if retry_later is None:
                    errors.append(f"ntfy: {e}")
                else:
                    ntfy_limited = True
                    retry_later.append(replace(m, ntfy_only=True))
            except Exception as e:
                errors.append(f"ntfy: {e}")
        if tg_token and tg_chat and not m.ntfy_only:
            text = f"<b>{_esc(m.title)}</b>\n{_esc(m.body)}"
            if m.url:
                text += f'\n<a href="{_esc(m.url)}">Abrir</a>'
            try:
                client.post_json(f"https://api.telegram.org/bot{tg_token}/sendMessage",
                                 {"chat_id": tg_chat, "text": text, "parse_mode": "HTML"},
                                 check_robots=False)
            except Exception as e:
                errors.append(f"telegram: {type(e).__name__}")  # sin token en el mensaje
    return errors


def _esc(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")
