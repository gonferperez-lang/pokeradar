"""Estado persistente (JSON en `docs/data/`) y detección de novedades."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .focus import match as focus_match
from .models import Product, now_iso, parse_iso

MAX_EVENTS = 300


def _read(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def _write(path: Path, data: Any) -> bool:
    """Escribe solo si el contenido cambia (evita commits vacíos)."""
    if isinstance(data, dict) and isinstance(data.get("items"), list) and len(data) == 1:
        # Listas grandes: un elemento compacto por línea (pesa menos en el iPhone
        # y en el historial de git solo cambian las líneas de lo que cambia)
        rows = ",\n".join(json.dumps(x, ensure_ascii=False, separators=(",", ":")) for x in data["items"])
        text = '{"items":[\n' + rows + "\n]}\n"
    else:
        text = json.dumps(data, ensure_ascii=False, indent=1, sort_keys=False) + "\n"
    if path.exists() and path.read_text(encoding="utf-8") == text:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)
    return True


# datos de `extra` que se conservan aunque la tienda devuelva el producto de nuevo
CARRY_EXTRA = ("chollo_at", "avail_since", "agotado")
FOLLOW_DROP = 3.0   # % de bajada que avisa en un producto seguido
ANNOUNCED = ("new", "preorder", "news")   # avisos de «es nuevo»: uno por producto


class State:
    def __init__(self, data_dir: str | Path):
        self.dir = Path(data_dir)
        self.items: dict[str, Product] = {}
        for name in ("products.json", "news.json"):
            for d in _read(self.dir / name, {}).get("items", []):
                p = Product.from_dict(d)
                self.items[p.id] = p
        self.events: list[dict[str, Any]] = _read(self.dir / "events.json", {}).get("items", [])
        raw_state = _read(self.dir / "state.json", {})
        self.store_state: dict[str, dict[str, Any]] = raw_state.get("stores", {})
        self.filters_hash: str | None = raw_state.get("filters_hash")
        self.follows: list[dict[str, Any]] = raw_state.get("follows", [])   # productos seguidos desde la app
        self.digest_date: str | None = raw_state.get("digest_date")        # último resumen diario enviado
        self.ntfy_pending: list[dict[str, Any]] = raw_state.get("ntfy_pending", [])  # avisos que ntfy rechazó (429)

    # ── fusión de resultados de una tienda ──────────────────────────────────
    def merge(self, store_id: str, fetched: list[Product], cfg: dict[str, Any],
              silent: bool = False) -> list[dict[str, Any]]:
        """Fusiona lo descargado. `silent`: actualiza sin generar avisos (p. ej. tras cambiar
        los filtros, cuando productos antiguos entran por primera vez y parecerían nuevos)."""
        gen = cfg["general"]
        notif = cfg.get("notifications", {})
        now = now_iso()
        now_dt = parse_iso(now)
        seeded = self.store_state.get(store_id, {}).get("seeded", False) and not silent
        max_age = timedelta(days=int(gen.get("new_max_age_days", 30)))
        drop_pct = float(notif.get("notify_price_drop_pct", 0) or 0)
        focus_drop = float(notif.get("focus_drop_pct", 5) or 0)
        events: list[dict[str, Any]] = []

        fetched_ids = {p.id for p in fetched}
        follow_ids = {f.get("id") for f in self.follows}
        # lo que ya se anunció como nuevo no se vuelve a anunciar aunque salga del catálogo y regrese
        announced = {e.get("id") for e in self.events if e.get("type") in ANNOUNCED}
        for p in fetched:
            # un producto que ahora llega separado por versiones (idioma, estado…) sustituye al anterior
            parts = p.id.split(":")
            if len(parts) == 3:
                self.items.pop(":".join(parts[:2]), None)
            # colección vigilada de cerca (151, Prismáticas…): solo productos sellados
            fid = focus_match(p.title, cfg) if p.kind == "product" and p.category == "sellado" else None
            if fid:
                p.extra = {**(p.extra or {}), "focus": fid}
            if (p.extra or {}).get("unseen"):   # vuelve a aparecer: su stock está confirmado
                p.extra = {k: v for k, v in p.extra.items() if k != "unseen"}
            n_before = len(events)
            old = self.items.get(p.id)
            # sin ficha leída todavía, o no es de Pokémon (tiendas leídas por su mapa): nunca avisa
            hold = bool((p.extra or {}).get("pending") or (p.extra or {}).get("hidden"))
            if old and (old.extra or {}).get("pending") and not hold:
                # por fin se leyó su ficha: «nuevo» si apareció después de la primera pasada de la tienda
                p.first_seen = old.first_seen or now
                seeded_at = parse_iso(self.store_state.get(store_id, {}).get("seeded_at"))
                if (seeded and p.kind == "product" and p.id not in announced and seeded_at
                        and (parse_iso(p.first_seen) or now_dt) > seeded_at):
                    events.append(self._event("preorder" if (p.extra or {}).get("preventa") else "new", p, now))
                if p.available is True:
                    p.extra = {**(p.extra or {}), "avail_since": now}
            elif old:
                # memoria que no viene de la tienda (p. ej. a qué precio ya se avisó de un chollo)
                kept = {k: old.extra[k] for k in CARRY_EXTRA if k in (old.extra or {})}
                if kept:
                    p.extra = {**kept, **(p.extra or {})}
                p.first_seen = old.first_seen or now
                if p.price != old.price and old.price is not None:
                    p.prev_price = old.price
                else:
                    p.prev_price = old.prev_price
                if p.kind == "product":
                    self._track_stock(old, p, now)
                if p.kind == "product" and seeded and not hold:
                    pre = bool((p.extra or {}).get("preventa"))
                    if old.available is False and p.available is True:
                        # en una preventa, pasar a "disponible" = ya se puede reservar
                        events.append(self._event("preorder_open" if pre else "restock", p, now))
                    elif pre and not (old.extra or {}).get("preventa") and p.available is not False:
                        # un producto ya conocido que la tienda pone en preventa (p. ej. le añade fecha)
                        events.append(self._event("preorder", p, now))
                    else:
                        # colección vigilada: 5 % · producto seguido desde la app: 3 % · resto: config
                        pct = focus_drop if fid else (FOLLOW_DROP if p.id in follow_ids else drop_pct)
                        if (pct and old.price and p.price and p.available is not False
                                and p.price <= old.price * (1 - pct / 100)):
                            events.append(self._event("price_drop", p, now, old_price=old.price))
            else:
                p.first_seen = now
                created = parse_iso(p.created)
                # de una colección vigilada interesa aunque sea antiguo (p. ej. una tienda lo vuelve a subir)
                fresh = created is None or now_dt - created <= max_age or bool(fid)
                if seeded and fresh and p.id not in announced and not hold:
                    kind = "news" if p.kind == "news" else ("preorder" if (p.extra or {}).get("preventa") else "new")
                    events.append(self._event(kind, p, now))
                    if p.kind == "product" and p.available is True:
                        p.extra = {**(p.extra or {}), "avail_since": now}
            if fid:
                for e in events[n_before:]:
                    e["focus"] = fid
            p.last_seen = now[:10]  # solo la fecha: evita reescribir todo el catálogo en cada pasada
            self.items[p.id] = p

        # lo que la tienda ya no muestra en lo que leemos no se puede dar por disponible
        for q in self.items.values():
            if q.store == store_id and q.kind == "product" and q.id not in fetched_ids:
                if not q.extra.get("unseen"):
                    q.extra = {**q.extra, "unseen": now}
        st = self.store_state.setdefault(store_id, {})
        if not st.get("seeded"):
            st["seeded"] = True
            st["seeded_at"] = now
        self.events = events + self.events
        return events

    @staticmethod
    def _track_stock(old: Product, p: Product, now: str) -> None:
        """Cuánto dura en stock: al reponerse se apunta la hora; al agotarse, cuánto aguantó."""
        extra = dict(p.extra or {})
        if old.available is not True and p.available is True:
            extra.pop("agotado", None)
            extra["avail_since"] = now
        elif old.available is True and p.available is False:
            since = parse_iso(extra.pop("avail_since", None))
            secs = int((parse_iso(now) - since).total_seconds()) if since else None
            extra["agotado"] = {"at": now, **({"s": secs} if secs is not None else {})}
        p.extra = extra

    @staticmethod
    def _event(kind: str, p: Product, at: str, **extra: Any) -> dict[str, Any]:
        e = {"type": kind, "at": at, "id": p.id, "store": p.store, "title": p.title, "url": p.url,
             "price": p.price, "currency": p.currency, "image": p.image, "category": p.category,
             "available": p.available, "source": p.source,
             "salida": (p.extra or {}).get("salida")}
        e.update(extra)
        return e

    # ── limpieza y guardado ────────────────────────────────────────────────
    def prune(self, forget_after_days: int, active_store_ids: set[str], forget_unseen_days: int = 3) -> None:
        now = datetime.now(timezone.utc)
        limit = now - timedelta(days=forget_after_days)
        # Cartas sueltas, accesorios… que ya no aparecen en lo que se lee de la tienda: solo se leen sus
        # novedades, así que al salir de esas páginas no se pueden seguir y quedarían «sin confirmar»
        # semanas. Se olvidan a los pocos días; lo sellado se guarda más (suele volver a stock).
        unseen_limit = now - timedelta(days=forget_unseen_days)

        def keep(p: Product) -> bool:
            if p.store not in active_store_ids or (parse_iso(p.last_seen) or limit) < limit:
                return False
            unseen = parse_iso((p.extra or {}).get("unseen"))
            return not (unseen and p.kind == "product" and p.category != "sellado" and unseen < unseen_limit)

        self.items = {k: p for k, p in self.items.items() if keep(p)}
        self.events = [e for e in self.events if e.get("store") in active_store_ids][:MAX_EVENTS]
        self.store_state = {k: v for k, v in self.store_state.items() if k in active_store_ids}

    def known(self, store_id: str) -> dict[str, Product]:
        return {k: p for k, p in self.items.items() if p.store == store_id}

    def products(self) -> list[Product]:
        """Los productos que se ven en la app. No incluye los que aún no tienen ficha leída
        («pending», tiendas leídas por su mapa de productos) ni los que resultaron no ser de
        Pokémon («hidden»): se guardan solo para no volver a leerlos en cada pasada."""
        return [p for p in self.items.values() if p.kind == "product"
                and not ((p.extra or {}).get("pending") or (p.extra or {}).get("hidden"))]

    def news(self) -> list[Product]:
        return [p for p in self.items.values() if p.kind == "news"]

    def save(self, extra_files: dict[str, Any]) -> list[str]:
        def newest(ps: list[Product]) -> list[dict[str, Any]]:
            ps = sorted(ps, key=lambda p: (p.first_seen, p.created or "", p.id), reverse=True)
            return [p.to_dict() for p in ps]

        files: dict[str, Any] = {
            # todos, también los «pending»/«hidden» (este fichero es la memoria del radar; la app los oculta)
            "products.json": {"items": newest([p for p in self.items.values() if p.kind == "product"])},
            "news.json": {"items": newest(self.news())},
            "events.json": {"items": self.events},
            "state.json": {"stores": self.store_state, "filters_hash": self.filters_hash,
                           "follows": self.follows, "digest_date": self.digest_date,
                           **({"ntfy_pending": self.ntfy_pending} if self.ntfy_pending else {})},
            **extra_files,
        }
        return [name for name, data in files.items() if _write(self.dir / name, data)]
