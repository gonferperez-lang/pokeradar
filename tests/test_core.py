import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from pokeradar import analysis, notify
from pokeradar.filters import categorize, is_relevant, match_tokens, similarity
from pokeradar.models import Product, parse_iso
from pokeradar.sources import news, shopify, woo_rss, woocommerce
from pokeradar.state import State

FIX = Path(__file__).parent / "fixtures"
CFG = {
    "general": {"currency": "EUR", "new_max_age_days": 30},
    "filters": {"include": ["pokemon", "pikachu"], "exclude": ["peluche", "one piece", "panini"]},
    "notifications": {"notify_new": True, "notify_restock": True, "notify_price_drop_pct": 10,
                      "notify_news": True, "categories": ["sellado"],
                      "watchlist": ["elite trainer", "etb"], "max_per_run": 3},
}


class FakeClient:
    def __init__(self, payloads):
        self.payloads = list(payloads)
        self.urls = []

    def get_json(self, url, **_):
        self.urls.append(url)
        return self.payloads.pop(0)

    def get(self, url, **_):
        self.urls.append(url)
        return self.payloads.pop(0)


def iso(days_ago=0):
    return (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat()


def prod(pid, title="Pokémon ETB Héroes Ascendentes", price=59.9, available=True, created=None, store="t"):
    return Product(id=f"{store}:{pid}", store=store, title=title, url=f"https://x/{pid}", price=price,
                   available=available, created=created, category=categorize(title))


class FiltersTest(unittest.TestCase):
    def test_relevance(self):
        self.assertTrue(is_relevant("Caja Élite Pokémon", ["pokemon"], []))
        self.assertFalse(is_relevant("Peluche Pikachu", ["pikachu"], ["peluche"]))
        self.assertFalse(is_relevant("One Piece OP09 booster", ["pokemon"], []))
        # "pokemon go" no debe excluir "Pokémon Gold"
        self.assertTrue(is_relevant("Pokémon Gold promo", ["pokemon"], ["pokemon go"]))

    def test_categories(self):
        self.assertEqual(categorize("ETB Pitch Black – Pokémon TCG inglés"), "sellado")
        self.assertEqual(categorize("Charizard ex 199/165 NM"), "carta suelta")
        self.assertEqual(categorize("MEGA CHARIZARD X EX M2A 223 MA - JAPONES"), "carta suelta")
        self.assertEqual(categorize("Fundas Ultra Pro Pikachu (65)"), "accesorio")
        self.assertEqual(categorize("Booster Box 151 Japonés"), "sellado")
        self.assertEqual(categorize("TINS - MINI TINS 30TH CELEBRATION [EN]"), "sellado")
        self.assertEqual(categorize("PREMIUM COLLECTION - ÁLBUM CELEBRACIÓN 30º ANIVERSARIO [ES]"), "sellado")
        self.assertEqual(categorize("Álbum 9 bolsillos Pikachu"), "accesorio")
        self.assertEqual(categorize("PKM- 30th Celebration Sylveon Card Frame Display"), "accesorio")
        self.assertEqual(categorize("Heimdall® Pokémon PET Protector – Booster Bundle"), "accesorio")

    def test_matching(self):
        a = match_tokens("ETB Heroes Ascendentes – Pokémon TCG español")
        b = match_tokens("ETB POKEMON CAJA DE ENTRENADOR ELITE HEROES ASCENDENTES - ESPAÑOL")
        c = match_tokens("Booster Box Heroes Ascendentes – Pokémon TCG español")
        d = match_tokens("ETB Heroes Ascendentes – Pokémon TCG inglés")
        self.assertGreaterEqual(similarity(a, b), 0.72)
        self.assertEqual(similarity(a, c), 0.0)   # distinto tipo de producto
        self.assertEqual(similarity(a, d), 0.0)   # distinto idioma
        one = match_tokens("BOOSTER PACK - BLACK BOLT [JP]")
        box = match_tokens("Pokemon Black Bolt Caja 20 sobres – Japonés")
        five = match_tokens("Pack 5 Sobres Pokemon Black Bolt - Japones")
        self.assertEqual(similarity(one, box), 0.0)
        self.assertEqual(similarity(one, five), 0.0)


class SourcesTest(unittest.TestCase):
    def test_shopify(self):
        payload = json.loads((FIX / "shopify.json").read_text())
        client = FakeClient([payload])
        items = shopify.fetch(client, {"id": "s", "url": "https://shop.test", "max_pages": 2}, CFG)
        self.assertEqual([p.title for p in items], ["Caja de Entrenador Élite Pokémon Destinos de Paldea"])
        p = items[0]
        self.assertEqual(p.price, 54.95)
        self.assertTrue(p.available)
        self.assertEqual(p.url, "https://shop.test/products/etb-paldea")
        self.assertEqual(len(client.urls), 1)  # menos de 250 → no pide la página 2

    def test_shopify_pokemon_only_store(self):
        payload = {"products": [
            {"id": 1, "title": "BOOSTER BUNDLE - CELEBRACIÓN 30º ANIVERSARIO [ES]", "handle": "bb", "product_type": "Booster bundles",
             "tags": ["Español"], "variants": [{"price": "59.95", "available": False}], "images": []},
            {"id": 2, "title": "One Piece OP10 Display", "handle": "op", "product_type": "", "tags": [],
             "variants": [{"price": "99", "available": True}], "images": []}]}
        items = shopify.fetch(FakeClient([payload]), {"id": "u", "url": "https://u.test", "pokemon_only": True}, CFG)
        self.assertEqual([p.title for p in items], ["BOOSTER BUNDLE - CELEBRACIÓN 30º ANIVERSARIO [ES]"])

    def test_woo_rss_with_product_pages(self):
        feed = (FIX / "woo_feed.xml").read_bytes()
        page = (FIX / "woo_product.html").read_bytes()
        client = FakeClient([feed, page])
        store = {"id": "f", "url": "https://f.test", "max_pages": 3}
        items = woo_rss.fetch(client, store, CFG, known={})
        self.assertEqual([p.title for p in items], ["White Flare Jumbo Box"])   # One Piece fuera
        self.assertEqual(items[0].price, 67.9)
        self.assertTrue(items[0].available)
        self.assertEqual(items[0].image, "https://f.test/img/3.jpg")
        self.assertEqual(client.urls, ["https://f.test/feed/?post_type=product", "https://f.test/producto/white-flare-jumbo-box/"])
        # en la siguiente pasada no vuelve a pedir la ficha (ya revisada) si refresh_per_run = 0
        client2 = FakeClient([feed])
        again = woo_rss.fetch(client2, {**store, "refresh_per_run": 0}, CFG, known={p.id: p for p in items})
        self.assertEqual(again[0].price, 67.9)
        self.assertEqual(len(client2.urls), 1)

    def test_woocommerce(self):
        payload = json.loads((FIX / "woocommerce.json").read_text())
        items = woocommerce.fetch(FakeClient([payload]), {"id": "w", "url": "https://w.test"}, CFG)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].price, 34.99)
        self.assertEqual(items[0].title, "30th Celebration Mini Tin Pokémon TCG en Inglés")

    def test_news_bing(self):
        body = (FIX / "bing.xml").read_bytes()
        entries = news.parse_feed(body)
        self.assertEqual(entries[0]["link"], "https://www.nintenderos.com/2026/10/pokemon-center/")
        self.assertEqual(entries[0]["source"], "Nintenderos")
        store = {"id": "pc", "feeds": ["https://feed"], "must_include": ["pokemon center"],
                 "must_include_any": ["tcg", "cartas"], "exclude": ["pocket"], "max_age_days": 100000}
        items = news.fetch(FakeClient([body]), store, CFG)
        self.assertEqual([i.title for i in items], ["Pokémon Center abre preventas de cartas TCG"])


class StateTest(unittest.TestCase):
    def test_seed_then_new_restock_drop(self):
        with tempfile.TemporaryDirectory() as d:
            st = State(d)
            self.assertEqual(st.merge("t", [prod(1, available=False, price=60)], CFG), [])  # siembra silenciosa
            ev = st.merge("t", [prod(1, available=True, price=60), prod(2, created=iso(1))], CFG)
            self.assertEqual(sorted(e["type"] for e in ev), ["new", "restock"])
            ev = st.merge("t", [prod(1, price=50), prod(2, created=iso(1))], CFG)
            self.assertEqual([e["type"] for e in ev], ["price_drop"])
            self.assertEqual(ev[0]["old_price"], 60)
            # un producto re-publicado pero creado hace meses no es novedad
            ev = st.merge("t", [prod(3, created=iso(200))], CFG)
            self.assertEqual(ev, [])
            st.save({})
            again = State(d)
            self.assertEqual(len(again.products()), 3)
            self.assertTrue(again.store_state["t"]["seeded"])


class MoreStoresTest(unittest.TestCase):
    def test_silent_merge_after_filter_change(self):
        with tempfile.TemporaryDirectory() as d:
            st = State(d)
            st.merge("t", [prod(1)], CFG)
            self.assertEqual(st.merge("t", [prod(1), prod(2, created=iso(1))], CFG, silent=True), [])
            self.assertEqual(len(st.merge("t", [prod(1), prod(2), prod(3, created=iso(1))], CFG)), 1)

    def test_eu_store_defaults_to_english(self):
        es = prod(1, "30th Celebration Sylveon ex Tin (Español)", 32, store="es")
        eu = prod(2, "30th Celebration Sylveon ex Tin", 60, store="eu")
        en = prod(3, "30th Celebration Sylveon ex Tin - EN", 55, store="es2")
        stores = [{"id": "es", "name": "ES", "url": "", "platform": "shopify", "country": "ES"},
                  {"id": "es2", "name": "ES2", "url": "", "platform": "shopify", "country": "ES"},
                  {"id": "eu", "name": "EU", "url": "", "platform": "shopify", "country": "NL"}]
        rep = analysis.analyse([es, eu, en], stores)
        self.assertEqual(len(rep["comparisons"]), 1)
        self.assertEqual({o["store"] for o in rep["comparisons"][0]["offers"]}, {"eu", "es2"})

    def test_volume_numbers_matter(self):
        self.assertLess(similarity(match_tokens("Gem Pack Vol. 6 Booster Box Chino"),
                                   match_tokens("Gem Pack Vol. 2 Booster Box Chino")), 0.72)


class PreorderTest(unittest.TestCase):
    TODAY = datetime(2026, 11, 2).date()

    def test_release_dates(self):
        from pokeradar.preorder import release_date as rd
        t = self.TODAY
        self.assertEqual(rd("Idioma: japonés. Fecha de lanzamiento: 27 de junio de 2026.", t), "2026-06-27")
        self.assertEqual(rd("Language: English · Release date: March 27, 2026 · Condition: new", t), "2026-03-27")
        self.assertEqual(rd("Précommande – Expédition 06/11/2026 – Pack ETB", t), "2026-11-06")
        self.assertEqual(rd("Lanzamiento previsto para noviembre de 2026", t), "2026-11")
        self.assertEqual(rd("Salida: 14 de enero", t), "2027-01-14")      # sin año → el próximo enero
        self.assertIsNone(rd("1 dado para lanzamiento de moneda válido para torneos", t))
        self.assertIsNone(rd("Envío en 24/48 horas a toda la península", t))

    def test_detect(self):
        from pokeradar.preorder import detect
        t = self.TODAY
        self.assertEqual(detect("ETB Destined Rivals Preventa", "", t), {"preventa": True})
        self.assertEqual(detect("Booster Bundle 30th Celebration pre-order-Q42026", "", t), {"preventa": True})
        self.assertEqual(detect("Caja Ascended Heroes", "Fecha de salida: 14/11/2026", t),
                         {"preventa": True, "salida": "2026-11-14"})
        # ya salió (aunque siga con la etiqueta "Preventa") → no es preventa
        self.assertEqual(detect("Blister Preventa", "Fecha de lanzamiento: 27 de junio de 2026", t), {})
        self.assertEqual(detect("ETB 151 Inglés", "1 dado para lanzamiento de moneda", t), {})
        self.assertEqual(detect("Case de ETB Delta Reign Disponible para reserva", "", t), {"preventa": True})

    def test_date_is_not_card_number(self):
        self.assertEqual(categorize("Précommande – Expédition 06/11/2026 – Pack ETB Pokémon ME06 Règne Delta FR"), "sellado")
        self.assertEqual(categorize("Charizard ex 199/165"), "carta suelta")

    def test_preorder_events(self):
        with tempfile.TemporaryDirectory() as d:
            st = State(d)
            st.merge("t", [prod(1)], CFG)
            p2 = prod(2, "ETB Aura Seeker", available=False, created=iso(0))
            p2.extra = {"preventa": True, "salida": "2026-12-05"}
            ev = st.merge("t", [prod(1), p2], CFG)
            self.assertEqual([e["type"] for e in ev], ["preorder"])
            self.assertEqual(ev[0]["salida"], "2026-12-05")
            p2b = prod(2, "ETB Aura Seeker", available=True, created=iso(0))
            p2b.extra = {"preventa": True, "salida": "2026-12-05"}
            self.assertEqual([e["type"] for e in st.merge("t", [prod(1), p2b], CFG)], ["preorder_open"])
            msgs = notify.build(ev, CFG, {"t": "Tienda"})
            self.assertEqual(msgs[0].priority, 5)
            self.assertIn("sale el 5 dic 2026", msgs[0].body)


class CardValueTest(unittest.TestCase):
    def fake_client(self):
        sets = [{"id": "me05", "name": "Pitch Black"}, {"id": "sv10", "name": "Destined Rivals"},
                {"id": "me01", "name": "Mega Evolution"}, {"id": "sm6", "name": "Forbidden Light"},
                {"id": "sv01", "name": "Scarlet & Violet"}]
        sets_es = [{"id": "me05", "name": "Oscuridad Absoluta"}, {"id": "sv10", "name": "Rivales Predestinados"},
                   {"id": "sm6", "name": "Luz Prohibida"}]
        sets_fr = [{"id": "me05", "name": "Nuit Noire"}, {"id": "sv10", "name": "Rivalités Destinées"},
                   {"id": "me01", "name": "Méga-Évolution"}]
        sets_de = [{"id": "sv10", "name": "Ewige Rivalen"}, {"id": "sv01", "name": "Karmesin & Purpur"},
                   {"id": "xy12", "name": "Evolution"}]
        cm_pg = {"priceGuides": [{"idProduct": i, "trend": t} for i, t in
                                 [(1, 168.0), (2, 128.0), (3, 47.0), (4, 2.0), (5, 1.0), (10, 68.85), (11, 5.0), (12, 0.31),
                                  (20, 2137.5), (21, 837.0)]]}
        singles = {"products": [{"idProduct": 1, "name": "Mega Darkrai ex [Dusk Raid | Abyss Eye]", "idExpansion": 77},
                                {"idProduct": 2, "name": "Mega Darkrai ex [Dusk Raid | Abyss Eye]", "idExpansion": 77},
                                {"idProduct": 3, "name": "Morpeko ex [Wheely Draw]", "idExpansion": 77},
                                {"idProduct": 4, "name": "Mega Darkrai ex [Dusk Raid | Abyss Eye]", "idExpansion": 77},
                                {"idProduct": 5, "name": "Morpeko ex [Wheely Draw]", "idExpansion": 77}]}
        sealed = {"products": [{"idProduct": 10, "name": "Pitch Black Elite Trainer Box", "idExpansion": 77},
                               {"idProduct": 11, "name": "Pitch Black Booster", "idExpansion": 77},
                               {"idProduct": 12, "name": "Pitch Black: Elite Trainer Box Coin", "idExpansion": 77},
                               {"idProduct": 20, "name": "Forbidden Light Booster Box", "idExpansion": 88},
                               {"idProduct": 21, "name": "Forbidden Light Elite Trainer Box", "idExpansion": 88}]}
        rar = {"Special illustration rare": [{"name": "Mega Darkrai ex"}, {"name": "Morpeko ex"}],
               "Mega Hyper Rare": [{"name": "Mega Darkrai ex"}],
               "Double rare": [{"name": "Mega Darkrai ex"}, {"name": "Morpeko ex"}]}

        def get_json(url, **_):
            if url.endswith("/en/sets"):
                return sets
            if url.endswith("/es/sets"):
                return sets_es
            if url.endswith("/fr/sets"):
                return sets_fr
            if url.endswith("/de/sets"):
                return sets_de
            if url.endswith("/it/sets"):
                return []
            if "price_guide" in url:
                return cm_pg
            if "products_singles" in url:
                return singles
            if "products_nonsingles" in url:
                return sealed
            if "/en/cards?" in url:
                import urllib.parse
                q = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
                return rar.get(q["rarity"][0].removeprefix("eq:"), [])
            raise AssertionError(url)
        return mock.Mock(get_json=get_json)

    def test_match_and_evaluate(self):
        from pokeradar.cardvalue import CardValue, packs_in, verdict_text
        with tempfile.TemporaryDirectory() as d:
            cv = CardValue("t", d, client=self.fake_client())
            self.assertEqual(cv.match_set("Booster Bundle Oscuridad Absoluta - Español"), "me05")
            self.assertEqual(cv.match_set("Mega Evolution - ETB Rivales Predestinados"), "sv10")  # serie ≠ colección
            self.assertIsNone(cv.match_set("Booster Box Inferno X Japonés"))
            v = cv.evaluate("Elite Trainer Box Pitch Black (Inglés)", 79.0)
            self.assertEqual(v["top"][0]["name"], "Mega Darkrai ex")
            self.assertEqual(v["top"][0]["r"], "SIR")           # la versión más cara = ilustración especial
            self.assertEqual(v["market"], 68.85)                 # la moneda de 0,31 € no cuenta como ETB
            self.assertEqual(v["packs"], 9)
            self.assertEqual(v["verdict"], "no_rentable")
            text = "\n".join(verdict_text(v))
            self.assertIn("💎 Top cartas: Mega Darkrai ex (SIR) 168 €", text)
            self.assertIn("15% más caro", text)
            # en español no se compara con Cardmarket (cotiza distinto que la edición inglesa)
            self.assertNotIn("market", cv.evaluate("Caja de Entrenador Élite Oscuridad Absoluta (Español)", 50.0))
            self.assertEqual(packs_in("Blister 3 sobres Caos Creciente"), 3)
            self.assertIsNone(packs_in("Ultra Premium Collection Charizard"))
            self.assertIsNone(packs_in("Scarlet & Violet 151 Mini Tin Display – 10 Mini Tins"))
            self.assertIsNone(cv.match_set("Pokémon - Pitch Black Booster Display - KOR"))
            self.assertIsNone(cv.match_set("Display Pokémon Japonais – Pitch Black"))
            self.assertIsNone(cv.match_set("BOOSTER BOX - PITCH BLACK [KR]"))
            self.assertIsNone(packs_in("Sobre 3 cartas Oscuridad Absoluta | Fun Pack"))


class NotifyTest(unittest.TestCase):
    def test_build_limits_and_priority(self):
        evs = [State._event("new", prod(i, title=f"Sobre Pokémon {i}"), iso()) for i in range(4)]
        evs.append(State._event("new", prod(9, title="Pokémon Elite Trainer Box Paldea"), iso()))
        evs.append(State._event("new", prod(8, title="Fundas Pokémon"), iso()))  # accesorio: no avisa
        msgs = notify.build(evs, CFG, {"t": "Tienda"})
        self.assertEqual(len(msgs), 3)                    # 2 avisos + 1 resumen
        self.assertEqual(msgs[0].priority, 5)             # watchlist primero
        self.assertIn("Elite Trainer", msgs[0].body)
        self.assertIn("3 novedades más", msgs[-1].title)

    def test_send_ntfy_payload(self):
        sent = []
        client = mock.Mock()
        client.post_json.side_effect = lambda url, payload, **kw: sent.append((url, payload))
        with mock.patch.dict(os.environ, {"NTFY_TOPIC": "mi-tema-secreto"}, clear=False):
            errs = notify.send([notify.Message("t", "b", url="https://x", image="https://i")], client)
        self.assertEqual(errs, [])
        self.assertEqual(sent[0][0], "https://ntfy.sh/")
        self.assertEqual(sent[0][1]["topic"], "mi-tema-secreto")
        self.assertEqual(sent[0][1]["click"], "https://x")

    def test_empty_optional_secrets_use_defaults(self):
        # GitHub Actions define como "" los secrets que no existen
        sent = []
        client = mock.Mock()
        client.post_json.side_effect = lambda url, payload, **kw: sent.append(url)
        env = {"NTFY_TOPIC": " mi-tema_1 \n", "NTFY_SERVER": "", "NTFY_TOKEN": "", "TELEGRAM_BOT_TOKEN": ""}
        with mock.patch.dict(os.environ, env):
            self.assertEqual(notify.send([notify.Message("t", "b")], client), [])
        self.assertEqual(sent, ["https://ntfy.sh/"])

    def test_invalid_topic_is_explained(self):
        with mock.patch.dict(os.environ, {"NTFY_TOPIC": "pokéradar mío", "NTFY_SERVER": ""}):
            errs = notify.send([notify.Message("t", "b")], mock.Mock())
        self.assertEqual(len(errs), 1)
        self.assertIn("no es válido", errs[0])


class AnalysisTest(unittest.TestCase):
    def test_reliability(self):
        self.assertEqual(analysis.reliability({"tier": "oficial"}), 95)
        big = analysis.reliability({"tier": "especializada", "trustpilot": {"score": 4.6, "reviews": 2599}})
        small = analysis.reliability({"tier": "especializada", "trustpilot": {"score": 4.9, "reviews": 7}})
        self.assertGreater(big, small)   # muchas reseñas pesan más que una media alta con pocas

    def test_price_index(self):
        ps = [prod(1, "ETB Heroes Ascendentes español", 50, store="a"),
              prod(2, "Caja de Entrenador Élite Héroes Ascendentes (Español)", 60, store="b")]
        rep = analysis.analyse(ps, [{"id": "a", "name": "A", "url": "", "platform": "shopify", "tier": "especializada"},
                                    {"id": "b", "name": "B", "url": "", "platform": "shopify", "tier": "especializada"}])
        self.assertEqual(len(rep["comparisons"]), 1)
        self.assertEqual(rep["comparisons"][0]["offers"][0]["store"], "a")


if __name__ == "__main__":
    unittest.main()


class ScheduleTest(unittest.TestCase):
    """Las pasadas de respaldo de GitHub no repiten el trabajo si el reloj acaba de revisar."""

    def _run(self, data_dir, *extra):
        from pokeradar import __main__ as main_mod
        cfg = Path(data_dir) / "config.toml"
        cfg.write_text('stores = []\n[general]\nuser_agent = "test"\ncard_values = false\n'
                       '[filters]\ninclude = ["pokemon"]\nexclude = []\n', encoding="utf-8")
        with mock.patch.dict(os.environ, {"POKERADAR_TRIGGER": "reloj"}):
            return main_mod.main(["--config", str(cfg), "--data-dir", str(data_dir), "--dry-run", *extra])

    def test_backup_run_skips_when_recent(self):
        with tempfile.TemporaryDirectory() as tmp:
            status = Path(tmp) / "status.json"
            status.write_text(json.dumps({"generated": iso(0)}), encoding="utf-8")
            before = status.read_text(encoding="utf-8")
            self.assertEqual(self._run(tmp, "--min-gap", "12"), 0)
            self.assertEqual(status.read_text(encoding="utf-8"), before)   # no ha tocado nada
            self.assertFalse((Path(tmp) / "products.json").exists())

    def test_backup_run_works_when_clock_failed_and_keeps_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            old = (datetime.now(timezone.utc) - timedelta(minutes=40)).isoformat()
            status = Path(tmp) / "status.json"
            status.write_text(json.dumps({"generated": old, "history": [{"at": old, "by": "schedule"}]}),
                              encoding="utf-8")
            self.assertEqual(self._run(tmp, "--min-gap", "12"), 0)
            st = json.loads(status.read_text(encoding="utf-8"))
            self.assertGreater(st["generated"], old)
            self.assertEqual([h["by"] for h in st["history"]], ["reloj", "schedule"])



class DealsTest(unittest.TestCase):
    """🔥 Chollos: referencias, umbrales y avisos sin repeticiones."""

    def _p(self, pid, store, price, available=True, valor=None, title="ETB Destined Rivals Inglés"):
        return Product(id=pid, store=store, title=title, url=f"https://{store}.test/{pid}", price=price,
                       available=available, category="sellado", extra={"valor": valor} if valor else {})

    def test_find(self):
        from pokeradar import deals
        cheap = self._p("a", "s1", 50.0)
        group = [cheap, self._p("b", "s2", 60.0), self._p("c", "s3", 62.0, available=False)]
        cm = self._p("d", "s4", 80.0, valor={"m": 100.0, "vm": -0.2})
        pricey_cm = self._p("e", "s5", 50.0, valor={"m": 40.0, "vm": 0.25})
        group2 = [pricey_cm, self._p("f", "s6", 60.0), self._p("g", "s7", 61.0)]
        crazy = self._p("h", "s8", 5.0, valor={"m": 100.0, "vm": -0.95})
        soldout = self._p("i", "s9", 70.0, available=False, valor={"m": 100.0, "vm": -0.3})
        found = deals.find([*group, cm, *group2, crazy, soldout], [group, group2])
        self.assertEqual(found["a"]["vs"], "tiendas")
        self.assertEqual(found["a"]["n"], 2)
        self.assertAlmostEqual(found["a"]["ref"], 61.0)
        self.assertEqual(found["d"], {"pct": 0.2, "ref": 100.0, "vs": "cm"})
        self.assertNotIn("e", found)      # más barato que otras tiendas, pero más caro que Cardmarket
        self.assertNotIn("h", found)      # demasiado bueno para ser verdad
        self.assertNotIn("i", found)      # sin stock
        self.assertIn("otras 2 tiendas", deals.describe(found["a"]))

    def test_notified_once_unless_cheaper(self):
        from pokeradar.__main__ import mark_deals
        with tempfile.TemporaryDirectory() as tmp:
            state = State(Path(tmp))
            state.store_state = {s: {"seeded": True} for s in ("s1", "s2", "s3")}
            a, b, c = self._p("a", "s1", 50.0), self._p("b", "s2", 60.0), self._p("c", "s3", 62.0)
            state.items = {p.id: p for p in (a, b, c)}
            groups = [[a, b, c]]
            first = mark_deals(state, groups, [], silent=False)
            self.assertEqual([e["type"] for e in first], ["chollo"])
            self.assertIsNotNone(a.extra.get("g"))
            self.assertEqual(mark_deals(state, groups, [], silent=False), [])   # mismo precio: no repite
            # la siguiente pasada vuelve a descargar el producto: no debe olvidar que ya se avisó
            state.merge("s1", [self._p("a", "s1", 50.0)], CFG)
            a = state.items["a"]
            groups = [[a, b, c]]
            self.assertEqual(mark_deals(state, groups, [], silent=False), [])
            a.price = 47.0
            self.assertEqual(len(mark_deals(state, groups, [], silent=False)), 1)  # ha bajado más
            a.available = False
            mark_deals(state, groups, [], silent=False)
            self.assertNotIn("chollo", a.extra)
            a.available = True
            restock = {"type": "restock", "id": "a", "title": a.title, "store": "s1"}
            self.assertEqual(mark_deals(state, groups, [restock], silent=False), [])
            self.assertIn("chollo", restock)                  # se añade al aviso de reposición
            # el aviso sale como chollo y prioritario
            msg = notify.build([restock], CFG, {"s1": "Tienda 1"})[0]
            self.assertTrue(msg.title.startswith("🔥 Chollo · Vuelve a stock"))
            self.assertEqual(msg.priority, 5)
            self.assertIn("más barato que en otras 2 tiendas", msg.body)


class ShopifyCollectionsTest(unittest.TestCase):
    def test_reads_collections_once_each(self):
        prod = lambda i, title: {"id": i, "title": title, "handle": f"h{i}", "variants": [{"price": "10.00", "available": True}]}
        client = FakeClient([
            {"products": [prod(1, "Pokémon ETB Destined Rivals"), prod(2, "Funda Dragon Shield")]},  # /products.json
            {"products": [prod(1, "Pokémon ETB Destined Rivals"), prod(3, "Pokémon Booster Bundle 151")]},
        ])
        store = {"id": "sun", "url": "https://sun.test", "max_pages": 1, "collections": ["pokemon"]}
        items = shopify.fetch(client, store, CFG)
        self.assertEqual([p.id for p in items], ["sun:1", "sun:3"])   # sin repetidos ni lo que no es Pokémon
        self.assertEqual(client.urls, ["https://sun.test/products.json?limit=250&page=1",
                                       "https://sun.test/collections/pokemon/products.json?limit=250&page=1"])

    def test_store_config_change_is_detected(self):
        from pokeradar.__main__ import fetch_hash
        a = {"id": "x", "url": "https://x.test", "max_pages": 1, "trustpilot": {"score": 4}}
        b = {**a, "trustpilot": {"score": 5}}             # cambiar la nota no cambia lo que se lee
        c = {**a, "collections": ["pokemon"]}
        self.assertEqual(fetch_hash(a), fetch_hash(b))
        self.assertNotEqual(fetch_hash(a), fetch_hash(c))



class FocusTest(unittest.TestCase):
    """Colecciones vigiladas de cerca (151, Evoluciones Prismáticas)."""
    FCFG = {**CFG, "notifications": {**CFG["notifications"], "notify_price_drop_pct": 0, "focus_drop_pct": 5},
            "focus": [
                {"id": "151", "name": "151", "match": [r"(?<![\d/.,#])151(?![\d/])", r"\bsv ?0?3[.,]5\b", r"\bsv2a\b"], "search": "151"},
                {"id": "prismaticas", "name": "Evoluciones Prismáticas",
                 "match": ["prismati", r"\bev ?0?8[.,]5\b", "terastal fest"], "search": "prism"},
            ]}

    def test_match(self):
        from pokeradar.focus import match
        cases = {
            "ETB Pokémon 151 (Inglés)": "151", "Booster Bundle Escarlata y Púrpura 151": "151",
            "Pokemon Card 151 SV2a Booster Box - Japonés": "151",
            "Caja de Entrenador Élite Evoluciones Prismáticas": "prismaticas",
            "Coffret Dresseur d'Élite EV08.5 Évolutions Prismatiques": "prismaticas",
            "Terastal Festival ex Booster Box (Japonés)": "prismaticas",
            "Pikachu 025/151 Promo": None, "Mew #151": None, "ETB Destined Rivals": None,
        }
        for title, fid in cases.items():
            self.assertEqual(match(title, self.FCFG), fid, title)

    def test_events(self):
        with tempfile.TemporaryDirectory() as tmp:
            st = State(Path(tmp))
            old = iso(400)
            mk = lambda pid, title, price, cat="sellado": Product(
                id=pid, store="s", title=title, url="u", price=price, available=True, category=cat, created=old)
            st.merge("s", [mk("a", "ETB 151 Inglés", 100.0), mk("b", "ETB Destined Rivals", 100.0)], self.FCFG)
            ev = st.merge("s", [mk("a", "ETB 151 Inglés", 94.0), mk("b", "ETB Destined Rivals", 94.0),
                                mk("c", "Booster Bundle Evoluciones Prismáticas", 60.0),   # antiguo, pero vigilado
                                mk("d", "Charizard ex 199/165 151", 300.0, "carta suelta")], self.FCFG)
            got = {(e["id"], e["type"], e.get("focus")) for e in ev}
            self.assertEqual(got, {("a", "price_drop", "151"), ("c", "new", "prismaticas")})
            self.assertEqual(st.items["a"].extra.get("focus"), "151")
            msgs = notify.build(ev, self.FCFG, {"s": "Tienda"})
            heads = sorted(m.title for m in msgs)
            self.assertIn("⭐ 151 · 💸 Baja de precio · Tienda", heads)
            self.assertTrue(all(m.priority == 5 for m in msgs))

    def test_woocommerce_searches_watched_sets(self):
        item = lambda i, name: {"id": i, "name": name, "permalink": f"https://w.test/{i}",
                                "prices": {"price": "1000", "currency_minor_unit": 2}, "is_in_stock": True}
        client = FakeClient([[item(1, "Pokémon ETB Destined Rivals")],
                             [item(2, "Pokémon ETB 151"), item(1, "Pokémon ETB Destined Rivals")],
                             [item(3, "Pokémon Booster Bundle Evoluciones Prismáticas")]])
        items = woocommerce.fetch(client, {"id": "w", "url": "https://w.test", "max_pages": 1}, self.FCFG)
        self.assertEqual([p.id for p in items], ["w:1", "w:2", "w:3"])
        self.assertTrue(client.urls[1].endswith("search=151&per_page=50"))


class ConnectivityTest(unittest.TestCase):
    """Pausas progresivas, tiendas consultadas con menos frecuencia y fuentes de noticias parciales."""

    def _cfg(self, tmp, extra=""):
        cfg = Path(tmp) / "config.toml"
        cfg.write_text('[general]\nuser_agent = "test"\ncard_values = false\n'
                       '[filters]\ninclude = ["pokemon"]\nexclude = []\n'
                       f'[[stores]]\nid = "x"\nname = "X"\nplatform = "fake"\nurl = "https://x.test"\n{extra}',
                       encoding="utf-8")
        return str(cfg)

    def _run(self, tmp, cfg):
        from pokeradar import __main__ as m
        return m.main(["--config", cfg, "--data-dir", tmp, "--dry-run"])

    def _state(self, tmp):
        return json.loads((Path(tmp) / "state.json").read_text(encoding="utf-8"))["stores"]["x"]

    def test_progressive_pause_and_recovery(self):
        from pokeradar.http import Blocked
        from pokeradar.sources import PLATFORMS
        calls = []
        mode = {"block": True}
        def fake(client, store, cfg):
            calls.append(1)
            if mode["block"]:
                raise Blocked("HTTP 403")
            return [Product(id="x:1", store="x", title="Pokémon ETB", url="u", price=50.0, category="sellado")]
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(PLATFORMS, {"fake": fake}):
            cfg = self._cfg(tmp)
            self._run(tmp, cfg)
            st = self._state(tmp)
            first = parse_iso(st["retry_after"]) - datetime.now(timezone.utc)
            self.assertEqual(st["fails"], 1)
            self.assertTrue(timedelta(minutes=55) < first <= timedelta(hours=1))     # 1.ª pausa: 1 h
            self._run(tmp, cfg)                                                   # en pausa: no se consulta
            self.assertEqual(len(calls), 1)
            status = json.loads((Path(tmp) / "status.json").read_text(encoding="utf-8"))
            self.assertIn("En pausa hasta las", status["stores"][0]["message"])
            # pasa la pausa y vuelve a bloquear: la siguiente es de 2 h
            raw = json.loads((Path(tmp) / "state.json").read_text(encoding="utf-8"))
            raw["stores"]["x"]["retry_after"] = iso(1)
            (Path(tmp) / "state.json").write_text(json.dumps(raw), encoding="utf-8")
            self._run(tmp, cfg)
            st = self._state(tmp)
            self.assertEqual(st["fails"], 2)
            self.assertGreater(parse_iso(st["retry_after"]) - datetime.now(timezone.utc), timedelta(minutes=115))
            # se recupera: sin pausa y contador a cero
            raw = json.loads((Path(tmp) / "state.json").read_text(encoding="utf-8"))
            raw["stores"]["x"]["retry_after"] = iso(1)
            (Path(tmp) / "state.json").write_text(json.dumps(raw), encoding="utf-8")
            mode["block"] = False
            self._run(tmp, cfg)
            st = self._state(tmp)
            self.assertNotIn("fails", st)
            self.assertNotIn("retry_after", st)
            self.assertIn("last_ok", st)

    def test_every_minutes(self):
        from pokeradar.sources import PLATFORMS
        calls = []
        def fake(client, store, cfg):
            calls.append(1)
            return [Product(id="x:1", store="x", title="Pokémon ETB", url="u", price=50.0, category="sellado")]
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(PLATFORMS, {"fake": fake}):
            cfg = self._cfg(tmp, "every_minutes = 30\n")
            self._run(tmp, cfg)
            self._run(tmp, cfg)                  # 2.ª pasada a los pocos segundos: no se consulta
            self.assertEqual(len(calls), 1)
            status = json.loads((Path(tmp) / "status.json").read_text(encoding="utf-8"))
            self.assertEqual(status["stores"][0]["status"], "ok")
            self.assertEqual(status["stores"][0]["items"], 1)

    def test_news_source_ok_if_any_feed_works(self):
        rss = (FIX / "bing.xml").read_bytes()
        client = FakeClient([b"<!DOCTYPE html><html>bot check</html>", rss])
        store = {"id": "pc", "platform": "news", "feeds": ["https://a.test/rss", "https://b.test/rss"],
                 "must_include": ["texto que no sale en ningun titular"]}
        self.assertEqual(news.fetch(client, store, CFG), [])   # sin noticias, pero sin «bloqueada»

    def test_real_config_patterns(self):
        """Los patrones de config.toml reconocen cada colección en varios idiomas y no se confunden."""
        import tomllib
        from pokeradar.focus import match
        cfg = tomllib.loads((Path(__file__).parent.parent / "config.toml").read_text(encoding="utf-8"))
        cases = {
            "ETB POKEMON 30TH CELEBRACIONES ELITE TRAINER BOX (ESPAÑOL)": "30aniversario",
            "Pokémon - Coffret Dresseur d'Élite (ETB) 30ᵉ Anniversaire ME05.5 : Pikachu": "30aniversario",
            "TINS - CELEBRACIÓN 30º ANIVERSARIO [ES]": "30aniversario",
            "Pokémon 30° Anniversario Collezione Ultra Premium": "30aniversario",
            "Pokémon 30th Celebration Umbreon ex Battle Deck [30C]": "30aniversario",
            "Pokémon - Mega Brave 30er Display (Ohne Folie) - JPN": None,
            "Caja 30 Sobres Storm Emerald M6": None,
            "Celebrations 25th Anniversary Elite Trainer Box": None,
            "Elite Trainer Box Escarlata y Púrpura 151": "151",
            "Caja de Entrenador Élite Evoluciones Prismáticas": "prismaticas",
        }
        for title, fid in cases.items():
            self.assertEqual(match(title, cfg), fid, title)



class AvailabilityTest(unittest.TestCase):
    """Que «En stock» signifique de verdad que se puede comprar."""

    def test_shopify_versions_are_separate_offers(self):
        v = lambda i, t, price, ok: {"id": i, "title": t, "price": price, "available": ok}
        data = {"products": [
            {"id": 1, "title": "Pokémon Super Premium Collection Prismáticas", "handle": "spc",
             "variants": [v(11, "Ingles", "129.98", True), v(12, "Español", "139.98", False)]},
            {"id": 2, "title": "Pokémon ETB 151", "handle": "etb", "variants": [v(21, "Default Title", "59.90", True)]},
        ]}
        items = shopify.fetch(FakeClient([data]), {"id": "s", "url": "https://s.test", "max_pages": 1}, CFG)
        got = {p.id: (p.title, p.price, p.available, p.url) for p in items}
        self.assertEqual(got["s:1:11"], ("Pokémon Super Premium Collection Prismáticas – Ingles", 129.98, True,
                                         "https://s.test/products/spc?variant=11"))
        self.assertEqual(got["s:1:12"][2], False)                  # la versión en español, agotada
        self.assertEqual(got["s:2"][:3], ("Pokémon ETB 151", 59.9, True))  # una sola versión: igual que antes

    def test_split_parent_replaced_and_unseen_marked(self):
        with tempfile.TemporaryDirectory() as tmp:
            st = State(Path(tmp))
            mk = lambda pid, ok=True: Product(id=pid, store="s", title="Pokémon ETB", url="u", price=10.0,
                                              available=ok, category="sellado")
            st.merge("s", [mk("s:1"), mk("s:2")], CFG)
            st.merge("s", [mk("s:1:11"), mk("s:1:12", False)], CFG)    # «s:1» llega separado por versiones
            self.assertNotIn("s:1", st.items)
            self.assertTrue(st.items["s:2"].extra.get("unseen"))        # ya no aparece: sin confirmar
            st.merge("s", [mk("s:1:11"), mk("s:1:12", False), mk("s:2")], CFG)
            self.assertNotIn("unseen", st.items["s:2"].extra)           # vuelve a aparecer: confirmado

    def test_unconfirmed_is_never_a_deal(self):
        from pokeradar import deals
        a = Product(id="a", store="s1", title="ETB", url="u", price=50.0, available=True, category="sellado",
                    extra={"unseen": iso(0)})
        b = Product(id="b", store="s2", title="ETB", url="u", price=60.0, available=True, category="sellado")
        c = Product(id="c", store="s3", title="ETB", url="u", price=62.0, available=True, category="sellado")
        self.assertNotIn("a", deals.find([a, b, c], [[a, b, c]]))

    def test_woocommerce_backorder_is_not_in_stock(self):
        base = {"prices": {"price": "5999", "currency_minor_unit": 2}, "is_in_stock": True, "is_on_backorder": True,
                "stock_availability": {"text": "", "class": "available-on-backorder"}}
        released = {**base, "id": 1, "name": "Pokémon ETB Caos Creciente", "permalink": "https://w.test/1",
                    "description": "Fecha de lanzamiento: 23 de mayo de 2025"}
        pre = {**base, "id": 2, "name": "Pokémon ETB Héroes Ascendentes", "permalink": "https://w.test/2",
               "categories": [{"name": "Preventa"}]}
        items = {p.id: p for p in woocommerce.fetch(FakeClient([[released, pre]]),
                                                     {"id": "w", "url": "https://w.test", "max_pages": 1}, CFG)}
        self.assertFalse(items["w:1"].available)                 # ya salió: «bajo pedido», no «en stock»
        self.assertTrue(items["w:1"].extra.get("backorder"))
        self.assertTrue(items["w:2"].available)                  # preventa: se puede reservar
        self.assertTrue(items["w:2"].extra.get("preventa"))


class BelowAverageTest(unittest.TestCase):
    def test_scan_levels(self):
        from pokeradar import deals
        mk = lambda pid, store, price, valor=None: Product(
            id=pid, store=store, title="ETB", url="u", price=price, available=True, category="sellado",
            extra={"valor": valor} if valor else {})
        ref = lambda tag: [mk(f"b{tag}", "s2", 60.0), mk(f"c{tag}", "s3", 62.0)]
        low, same = mk("a", "s1", 58.0), mk("e", "s5", 60.5)          # a: 4,7 % bajo la media de 60,5/60/62
        cheap = mk("d", "s4", 50.0)                                   # 18 % bajo la mediana → chollo
        pricey = mk("f", "s6", 58.0, valor={"m": 50.0, "vm": 0.16})   # más caro que Cardmarket: nada
        cm = mk("g", "s7", 92.0, valor={"m": 100.0, "vm": -0.08})     # 8 % bajo Cardmarket
        groups = [[low, same, *ref(1)], [cheap, *ref(2)], [pricey, *ref(3)]]
        chollos, bajos = deals.scan([p for g in groups for p in g] + [cm], groups)
        self.assertIn("d", chollos)
        self.assertEqual(bajos["a"]["vs"], "media")
        self.assertNotIn("a", chollos)
        self.assertNotIn("e", bajos)
        self.assertNotIn("f", bajos)
        self.assertEqual(bajos["g"], {"pct": 0.08, "ref": 100.0, "vs": "cm"})


class SoldOutTest(unittest.TestCase):
    def test_records_how_long_it_lasted(self):
        with tempfile.TemporaryDirectory() as tmp:
            st = State(Path(tmp))
            mk = lambda ok: Product(id="s:1", store="s", title="Pokémon ETB 151", url="u", price=60.0,
                                    available=ok, category="sellado")
            st.merge("s", [mk(False)], CFG)               # siembra: agotado
            st.merge("s", [mk(True)], CFG)                # se repone
            self.assertIn("avail_since", st.items["s:1"].extra)
            raw = st.items["s:1"].extra
            raw["avail_since"] = (datetime.now(timezone.utc) - timedelta(minutes=12)).isoformat()
            st.merge("s", [mk(False)], CFG)               # se agota a los 12 min
            ag = st.items["s:1"].extra["agotado"]
            self.assertTrue(11 * 60 <= ag["s"] <= 13 * 60)
            self.assertNotIn("avail_since", st.items["s:1"].extra)
            st.merge("s", [mk(False)], CFG)               # sigue agotado: se conserva el dato
            self.assertIn("agotado", st.items["s:1"].extra)
            st.merge("s", [mk(True)], CFG)                # vuelve: empieza otra cuenta
            self.assertNotIn("agotado", st.items["s:1"].extra)


class HistoryFollowDigestTest(unittest.TestCase):
    def test_history_points_and_weekly_drop(self):
        from pokeradar.history import History
        with tempfile.TemporaryDirectory() as tmp:
            h = History(Path(tmp))
            mk = lambda price, ok=True: Product(id="s:1", store="s", title="ETB", url="u", price=price,
                                                available=ok, category="sellado")
            h.record([mk(60.0)], "2026-11-01")
            h.record([mk(60.0)], "2026-11-02")          # igual: no añade punto
            h.record([mk(55.0, False)], "2026-11-05")
            h.record([mk(57.0, True)], "2026-11-05")    # mismo día: precio mínimo y «hubo stock»
            self.assertEqual(h.items["s:1"], [["2026-11-01", 60.0, 1], ["2026-11-05", 55.0, 1]])
            self.assertEqual(h.drop("s:1", 54.0, "2026-11-06"), {"pct": 0.1, "de": 60.0})
            self.assertIsNone(h.drop("s:1", 59.0, "2026-11-06"))
            self.assertTrue(h.save())
            self.assertEqual(History(Path(tmp)).items, h.items)
            h.prune(set(), "2026-11-06")
            self.assertEqual(h.items, {})

    def test_follow_target_price_any_store(self):
        from pokeradar.__main__ import follow_events, load_follows
        with tempfile.TemporaryDirectory() as tmp:
            st = State(Path(tmp))
            a = Product(id="a", store="s1", title="ETB 151", url="u", price=70.0, available=True, category="sellado")
            b = Product(id="b", store="s2", title="ETB 151", url="u", price=58.0, available=True, category="sellado")
            st.items = {"a": a, "b": b}
            with mock.patch.dict(os.environ, {"POKERADAR_FOLLOWS": json.dumps([{"id": "a", "t": 60}])}):
                load_follows(st)
            ev = follow_events(st, [[a, b]], [], silent=False)
            self.assertEqual([(e["type"], e["id"], e["target"]) for e in ev], [("objetivo", "b", 60.0)])
            self.assertEqual(follow_events(st, [[a, b]], [], silent=False), [])     # no repite
            b.price = 65.0
            follow_events(st, [[a, b]], [], silent=False)                            # deja de cumplirse
            b.price = 59.0
            self.assertEqual(len(follow_events(st, [[a, b]], [], silent=False)), 1)  # vuelve a cumplirse
            restock = {"type": "restock", "id": "b", "title": "ETB 151", "store": "s2", "category": "sellado"}
            follow_events(st, [[a, b]], [restock], silent=False)
            self.assertTrue(restock["follow"])
            msg = notify.build([restock], CFG, {"s2": "Tienda 2"})[0]
            self.assertTrue(msg.title.startswith("👁️ Seguido"))
            self.assertEqual(msg.priority, 5)

    def test_digest(self):
        day = datetime.now(timezone.utc).date().isoformat()
        p = Product(id="a", store="s", title="ETB Vol.6", url="u", price=50.0, available=True, category="sellado",
                    extra={"chollo": {"pct": 0.2, "ref": 62.5, "vs": "tiendas", "n": 3}})
        ev = [{"type": "new", "at": f"{day}T10:00:00+00:00"}, {"type": "chollo", "at": f"{day}T11:00:00+00:00"}]
        msg = notify.digest(ev, [p], day, {"s": "Tienda"})
        self.assertIn("🆕 1 nuevos", msg.body)
        self.assertIn("🔥 1 chollos", msg.body)
        self.assertIn("ETB Vol.6 · 50,00 € (−20 %) · Tienda", msg.body)


class CatalogCoverageTest(unittest.TestCase):
    """Que se lea el catálogo Pokémon entero de cada tienda y no se arrastren datos viejos."""

    def test_collection_products_need_not_say_pokemon(self):
        prod = lambda i, title: {"id": i, "title": title, "handle": f"h{i}", "variants": [{"price": "30.00", "available": True}]}
        jp = "Caja Aura Seeker M7 Booster Box - Japones"           # solo el nombre de la expansión
        client = FakeClient([
            {"products": [prod(1, jp)]},                                          # /products.json (toda la tienda)
            {"products": [prod(1, jp), prod(2, "One Piece OP-10 Booster Box")]},  # colección Pokémon
        ])
        store = {"id": "cz", "url": "https://cz.test", "max_pages": 1, "collections": ["cartas-pokemon-tcg"]}
        items = shopify.fetch(client, store, CFG)
        self.assertEqual([p.id for p in items], ["cz:1"])   # entra por la colección; las exclusiones se aplican igual

    def test_html_in_title_is_cleaned(self):
        data = {"products": [{"id": 7, "title": "Pokemon <br> Sun &amp; Moon <br> Theme Deck", "handle": "td",
                              "variants": [{"price": "49.95", "available": True}]}]}
        items = shopify.fetch(FakeClient([data]), {"id": "g", "url": "https://g.test", "max_pages": 1}, CFG)
        self.assertEqual(items[0].title, "Pokemon Sun & Moon Theme Deck")

    def test_unseen_singles_are_forgotten_sooner_than_sealed(self):
        with tempfile.TemporaryDirectory() as tmp:
            st = State(Path(tmp))
            today = datetime.now(timezone.utc).date().isoformat()
            mk = lambda pid, cat, days: Product(id=pid, store="s", title="Pokémon", url="u", price=5.0, available=True,
                                                category=cat, last_seen=today, extra={"unseen": iso(days)})
            for p in (mk("s:single-old", "carta suelta", 5), mk("s:single-new", "carta suelta", 1),
                      mk("s:sealed-old", "sellado", 5)):
                st.items[p.id] = p
            st.prune(21, {"s"}, 3)
            self.assertEqual(sorted(st.items), ["s:sealed-old", "s:single-new"])

    def test_dutch_language_words(self):
        self.assertIn("l_kr", match_tokens("Pokémon Eevee Heroes Koreaans Booster Box"))
        self.assertIn("l_jp", match_tokens("Pokémon 30th Celebration Booster Box JAPANS"))
        self.assertIn("l_cn", match_tokens("Pokemon Collect 151 Coin Set S-Chinesisch"))
        self.assertIn("l_en", match_tokens("Pokémon Booster Box Engelse versie"))


class WeeklyReviewFixesTest(unittest.TestCase):
    """Arreglos de la revisión semanal del 14 dic 2026."""

    # 1 · un robots.txt que no se puede leer no es un bloqueo
    def _client(self, answers):
        import urllib.error
        from pokeradar.http import PoliteClient
        client = PoliteClient("PokeRadar/test", delay=0)
        calls = []

        def raw(method, url, data=None, headers=None):
            calls.append(url)
            a = answers.pop(0)
            if isinstance(a, int):
                raise urllib.error.HTTPError(url, a, "x", {}, None)
            if isinstance(a, Exception):
                raise a
            return 200, a
        client._raw = raw
        return client, calls

    def test_robots_unavailable_is_temporary(self):
        from pokeradar.http import Blocked, FetchError, RobotsUnavailable
        with mock.patch("time.sleep"):
            client, calls = self._client([503, TimeoutError("timed out")])
            with self.assertRaises(RobotsUnavailable) as ctx:
                client.get("https://shop.test/wp-json/x")
            self.assertIsInstance(ctx.exception, FetchError)
            self.assertNotIsInstance(ctx.exception, Blocked)        # no es un bloqueo: no hay pausa de 1 h
            self.assertEqual(calls, ["https://shop.test/robots.txt"] * 2)   # se reintenta una vez
            # en la siguiente consulta se vuelve a pedir (no se queda guardado «todo prohibido»)
            client, calls = self._client([503, b"User-agent: *\nDisallow:\n", b'{"ok": 1}'])
            self.assertEqual(client.get_json("https://shop.test/wp-json/x"), {"ok": 1})
            # un robots.txt que sí prohíbe sigue siendo un bloqueo
            client, _ = self._client([b"User-agent: *\nDisallow: /wp-json/\n"])
            with self.assertRaises(Blocked):
                client.get("https://shop.test/wp-json/x")
            client, _ = self._client([404, b"ok"])                    # sin robots.txt: se permite
            self.assertEqual(client.get("https://shop.test/x"), b"ok")

    def test_robots_error_does_not_pause_store(self):
        from pokeradar.http import RobotsUnavailable
        from pokeradar.sources import PLATFORMS

        def fake(client, store, cfg):
            raise RobotsUnavailable("robots.txt no disponible (HTTP 503) en https://x.test")
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(PLATFORMS, {"fake": fake}):
            t = ConnectivityTest()
            t._run(tmp, t._cfg(tmp))
            st = json.loads((Path(tmp) / "state.json").read_text(encoding="utf-8"))["stores"].get("x", {})
            self.assertNotIn("retry_after", st)
            status = json.loads((Path(tmp) / "status.json").read_text(encoding="utf-8"))
            self.assertEqual(status["stores"][0]["status"], "error")

    # 3 · Graciano Cards y Pokewoke: sin búsquedas repetidas
    def test_full_catalog_woo_stores_skip_focus_searches(self):
        import tomllib
        cfg = tomllib.loads((Path(__file__).parent.parent / "config.toml").read_text(encoding="utf-8"))
        stores = {s["id"]: s for s in cfg["stores"]}
        for sid in ("gracianocards", "pokewoke"):
            self.assertIs(stores[sid].get("focus_search"), False, sid)
            client = FakeClient([[{"id": i, "name": f"Pokémon ETB {i}"} for i in range(5)]])
            woocommerce.fetch(client, {**stores[sid], "max_pages": 3}, cfg)
            self.assertEqual(len(client.urls), 1)        # 1 página corta y ninguna búsqueda

    # 4 · medias cajas (18 sobres) frente a cajas de 36
    def test_half_boxes(self):
        from pokeradar.cardvalue import _product_kind, packs_in
        halves = ["Pokemon Gewalten der Zeit 18er Display", "Demi Display – Forces Temporelles – EV05 – Français",
                  "Pokemon Fusion Strike Booster Box Half (18 pack)", "Caja Dominio Delta español | 18 sobres",
                  "Pokemon Stellar Crown Booster Box (18 Boosters)", "Pokémon - Box 18 Buste Rivali Predestinati (ITA)"]
        for t in halves:
            self.assertEqual(packs_in(t), 18, t)
            self.assertIsNone(_product_kind(t), t)       # no se compara con la caja de 36 de Cardmarket
            self.assertIn("t_half", match_tokens(t), t)
        self.assertEqual(packs_in("Pokémon - Booster Box 36 Buste Rivali Predestinati (IT)"), 36)
        self.assertEqual(packs_in("Pokemon Journey Together 36er Display"), 36)
        self.assertEqual(_product_kind("Booster Box Destined Rivals (Inglés)"), "display")
        half = match_tokens("Caja Dominio Delta español | 18 sobres")
        full = match_tokens("Caja de sobres Dominio Delta español")
        self.assertEqual(similarity(half, full), 0.0)    # no se agrupan entre tiendas
        self.assertGreater(similarity(half, match_tokens("Dominio Delta Caja 18 sobres - Español")), 0.72)
        # las cajas asiáticas tienen otros formatos: no se separan
        self.assertNotIn("t_half", match_tokens("Gem Pack Vol. 6 Booster Box en Chino Simplificado – 18 Sobres"))

    # 5 · ediciones en francés, alemán e italiano
    def test_european_languages(self):
        cases = {"Display Pokémon – Lumière Interdite – SL06 – Français": "l_fr",
                 "Pokemon Evolution Celeste Display – EB07 FR": "l_fr",
                 "Pokémon - Booster Box 36 Buste Rivali Predestinati (IT)": "l_it",
                 "Pokèmon Lucentezza Siderale Box da 36 Bustine Italiano": "l_it",
                 "Pokémon - Fatale Flammen 18er Booster Box - DE": "l_de",
                 "Pokémon TCG Celebrations Elite Trainer Box – Anglais": "l_en",
                 "Display Pokémon Alter Genesis SM12 – Booster Box Japonaise 30 Boosters": "l_jp",
                 "Pokemon Paradise Dragona sv7a Display Box 30 Buste JAP": "l_jp"}
        for title, lang in cases.items():
            self.assertEqual({w for w in match_tokens(title) if w.startswith("l_")}, {lang}, title)
        # «de» suelto es una preposición, no alemán
        self.assertNotIn("l_de", match_tokens("Caja de 36 sobres Destined Rivals"))
        stores = [{"id": "fr", "country": "FR", "default_lang": "fr"}, {"id": "nl", "country": "NL"},
                  {"id": "es", "country": "ES"}]
        self.assertEqual(analysis.default_langs(stores), {"fr": "l_fr", "nl": "l_en"})
        a = prod(1, "Coffret Dresseur d'Élite Héros Transcendants", 50, store="fr")
        b = prod(2, "Coffret Dresseur d'Élite Héros Transcendants", 70, store="nl")
        self.assertEqual(analysis.group_offers([a, b], analysis.default_langs(stores)), [])

    def test_european_editions_not_compared_with_cardmarket(self):
        from pokeradar.cardvalue import CardValue
        with tempfile.TemporaryDirectory() as d:
            cv = CardValue("t", d, client=CardValueTest().fake_client())
            self.assertIn("market", cv.evaluate("Elite Trainer Box Pitch Black", 60.0, "l_en"))
            self.assertNotIn("market", cv.evaluate("Elite Trainer Box Nuit Noire", 60.0, "l_fr"))
            self.assertNotIn("market", cv.evaluate("Elite Trainer Box Pitch Black FR", 60.0, "l_en"))
            # el nombre de la colección dice la edición aunque la tienda sea de otro país (ver lang.py):
            # «Nuit Noire» es la francesa en una tienda neerlandesa; «Pitch Black», la inglesa en una francesa
            self.assertNotIn("market", cv.evaluate("Elite Trainer Box Nuit Noire", 60.0, "l_en"))
            self.assertIn("market", cv.evaluate("Elite Trainer Box Pitch Black", 60.0, "l_fr"))

    # 6 · folletos y fichas como accesorios
    def test_leaflets_are_accessories(self):
        for t in ("Guides des joueurs ETB EV10 Rivalités Destinées", "Carnet de collection Pokémon",
                  "Jetons de dégâts Pokémon ETB", "Séparateurs ETB Pokémon Prismatiques", "Marqueurs ETB Pokémon",
                  "Cartes codes ETB Pokémon Évolutions Prismatiques"):
            self.assertEqual(categorize(t), "accesorio", t)
        self.assertEqual(categorize("Coffret Dresseur d'Élite Évolutions Prismatiques"), "sellado")
        self.assertEqual(categorize("Pokébox - Poké Ball Tin (3 boosters + 1 jeton)"), "sellado")   # trae sobres
        self.assertEqual(categorize("Pokemon Victory Star Guide (CS6.5C) 20er Display S-Chinesisch"), "sellado")

    # 7 · tiendas en pausa fuera de los chollos
    def test_paused_stores_are_not_deals_nor_reference(self):
        from pokeradar import deals
        mk = lambda pid, store, price: Product(id=pid, store=store, title="ETB Destined Rivals Inglés", url="u",
                                               price=price, available=True, category="sellado")
        a, b, c, d = mk("a", "s1", 50.0), mk("b", "s2", 60.0), mk("c", "s3", 62.0), mk("d", "s4", 61.0)
        self.assertIn("a", deals.find([a, b, c, d], [[a, b, c, d]]))
        self.assertNotIn("a", deals.find([a, b, c, d], [[a, b, c, d]], paused={"s1"}))
        found = deals.find([a, b, c, d], [[a, b, c, d]], paused={"s2"})
        self.assertEqual(found["a"]["n"], 2)                          # s2 no cuenta como referencia
        from pokeradar.__main__ import mark_deals
        with tempfile.TemporaryDirectory() as tmp:
            state = State(Path(tmp))
            state.items = {p.id: p for p in (a, b, c, d)}
            state.store_state = {s: {"seeded": True} for s in ("s1", "s2", "s3", "s4")}
            state.store_state["s1"].update(fails=1, retry_after=(datetime.now(timezone.utc)
                                                                 + timedelta(hours=1)).isoformat())
            self.assertEqual(mark_deals(state, [[a, b, c, d]], [], silent=False), [])
            self.assertNotIn("chollo", a.extra)

    # 8 · variante «sobre» de una caja en Shopify
    def test_single_pack_variant_of_a_box(self):
        from pokeradar.cardvalue import _product_kind, packs_in
        v = lambda i, t, price: {"id": i, "title": t, "price": price, "available": True}
        data = {"products": [{"id": 1, "title": "Caja de 36 Sobres Pokémon Llamas Obsidianas", "handle": "caja",
                              "variants": [v(11, "CAJA", "179.95"), v(12, "SOBRE", "5.49")]}]}
        items = {p.id: p for p in shopify.fetch(FakeClient([data]), {"id": "s", "url": "https://s.test",
                                                                     "max_pages": 1}, CFG)}
        sobre, caja = items["s:1:12"], items["s:1:11"]
        self.assertEqual(packs_in(sobre.title), 1)
        self.assertEqual(_product_kind(sobre.title), "sobre")
        self.assertEqual(packs_in(caja.title), 36)
        self.assertEqual(packs_in("Caja de 36 Sobres Llamas Obsidianas – Español / Sobre"), 1)
        self.assertEqual(packs_in("Pokémon Llamas Obsidianas – Pack 3 sobres"), 3)
        self.assertEqual(packs_in("Pokémon Llamas Obsidianas – Booster Bundle"), 6)

    # 9 · avisos rechazados por ntfy (HTTP 429)
    def test_ntfy_429_is_retried_next_run(self):
        from pokeradar.http import RateLimited
        tried, tg = [], []

        def post(url, payload, **kw):
            if "telegram" in url:
                tg.append(payload)
                return {}
            tried.append(payload["title"])
            raise RateLimited("HTTP 429 (demasiadas peticiones) en https://ntfy.sh/")
        client = mock.Mock()
        client.post_json.side_effect = post
        later = []
        env = {"NTFY_TOPIC": "tema", "TELEGRAM_BOT_TOKEN": "x", "TELEGRAM_CHAT_ID": "1"}
        with mock.patch.dict(os.environ, env):
            errs = notify.send([notify.Message("a", "b"), notify.Message("c", "d")], client, retry_later=later)
        self.assertEqual(errs, [])
        self.assertEqual(tried, ["a"])                       # tras el 429 no se insiste en esta pasada
        self.assertEqual([m.title for m in later], ["a", "c"])
        self.assertEqual(len(tg), 2)                          # Telegram sí los recibe…
        with mock.patch.dict(os.environ, env):
            notify.send(later, client)
        self.assertEqual(len(tg), 2)                          # …y no se le repiten al reintentar

    def test_ntfy_pending_survives_between_runs(self):
        from pokeradar.http import RateLimited, PoliteClient
        from pokeradar.sources import PLATFORMS
        n = {"i": 0}
        def fake(client, store, cfg):
            n["i"] += 1
            return [Product(id=f"x:{i}", store="x", title=f"Pokémon ETB {i}", url="u", price=50.0,
                            available=True, category="sellado") for i in range(n["i"])]
        sent, mode = [], {"limit": True}
        def post(self, url, payload, **kw):
            if mode["limit"]:
                raise RateLimited("HTTP 429")
            sent.append(payload["title"])
            return {}
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(PLATFORMS, {"fake": fake}), \
                mock.patch.object(PoliteClient, "post_json", post), \
                mock.patch.dict(os.environ, {"NTFY_TOPIC": "tema", "TELEGRAM_BOT_TOKEN": ""}):
            t = ConnectivityTest()
            cfg = t._cfg(tmp)
            from pokeradar import __main__ as m
            m.main(["--config", cfg, "--data-dir", tmp])             # 1.ª pasada: catálogo sin avisos
            m.main(["--config", cfg, "--data-dir", tmp])             # producto nuevo → ntfy dice 429
            raw = json.loads((Path(tmp) / "state.json").read_text(encoding="utf-8"))
            self.assertEqual(len(raw["ntfy_pending"]), 1)
            status = json.loads((Path(tmp) / "status.json").read_text(encoding="utf-8"))
            self.assertIn("se reintentan en la próxima pasada", status["notify_errors"][-1])
            self.assertEqual(status["notifications_sent"], 0)
            mode["limit"] = False
            m.main(["--config", cfg, "--data-dir", tmp])             # se reenvía el pendiente + el nuevo
            self.assertEqual(len(sent), 2)
            raw = json.loads((Path(tmp) / "state.json").read_text(encoding="utf-8"))
            self.assertNotIn("ntfy_pending", raw)


class RepeatedAlertTest(unittest.TestCase):
    """Un producto excluido (p. ej. la versión «Solo Figura» de una caja) no puede avisar en cada pasada."""

    def test_shopify_drops_excluded_versions(self):
        v = lambda i, t, price, ok: {"id": i, "title": t, "price": price, "available": ok}
        data = {"products": [
            {"id": 1, "title": "Reshiram & Charizard-GX Premium Collection", "handle": "rc", "tags": ["Pokémon"],
             "variants": [v(11, "Inglés", "569.90", False), v(12, "Solo Figura", "29.90", False)]},
            {"id": 2, "title": "Pokémon Fundas Pikachu", "handle": "fundas",
             "variants": [v(21, "65 fundas", "8.90", True), v(22, "Figura", "4.90", True)]},
            {"id": 3, "title": "Pokémon Premium Collection Mew", "handle": "mew",
             "variants": [v(31, "Solo Figura", "19.90", True), v(32, "Figura y caja", "29.90", True)]},
        ]}
        cfg = {**CFG, "filters": {**CFG["filters"], "exclude": [*CFG["filters"]["exclude"], "figura"]}}
        items = shopify.fetch(FakeClient([data]), {"id": "s", "url": "https://s.test", "max_pages": 1}, cfg)
        got = {p.id: (p.title, p.price) for p in items}
        # la versión en inglés conserva su id (no parece un producto nuevo); la figura no entra
        self.assertEqual(got["s:1:11"], ("Reshiram & Charizard-GX Premium Collection – Inglés", 569.9))
        self.assertNotIn("s:1:12", got)
        # sin versiones separadas: el precio es el de las fundas, no el de la figura suelta
        self.assertEqual(got["s:2"][1], 8.9)
        self.assertFalse(any(i.startswith("s:3") for i in got))   # todas sus versiones son figuras

    def test_excluded_product_never_alerts_and_old_alerts_are_cleaned(self):
        from pokeradar.sources import PLATFORMS
        def fake(client, store, cfg):
            mk = lambda pid, title: Product(id=pid, store="x", title=title, url="u", price=29.9, available=False,
                                            created=iso(5), category="sellado")
            return [mk("x:1:11", "Reshiram & Charizard-GX Premium Collection – Inglés"),
                    mk("x:1:12", "Reshiram & Charizard-GX Premium Collection – Solo Figura")]
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(PLATFORMS, {"fake": fake}):
            t = ConnectivityTest()
            cfg = t._cfg(tmp)
            Path(cfg).write_text(Path(cfg).read_text(encoding="utf-8").replace(
                'exclude = []', 'exclude = ["figura"]').replace('include = ["pokemon"]', 'include = ["charizard"]'),
                encoding="utf-8")
            from pokeradar import __main__ as m
            m.main(["--config", cfg, "--data-dir", tmp, "--dry-run"])   # 1.ª pasada: catálogo sin avisos
            # avisos repetidos que dejó la versión anterior en la lista de la app
            ev = Path(tmp) / "events.json"
            old = {"type": "new", "at": iso(0), "id": "x:1:12", "store": "x",
                   "title": "Reshiram & Charizard-GX Premium Collection – Solo Figura"}
            ev.write_text(json.dumps({"items": [old, old]}), encoding="utf-8")
            for _ in range(3):
                m.main(["--config", cfg, "--data-dir", tmp, "--dry-run"])
                status = json.loads((Path(tmp) / "status.json").read_text(encoding="utf-8"))
                self.assertEqual(status["events_this_run"], 0)
            self.assertEqual(json.loads(ev.read_text(encoding="utf-8"))["items"], [])
            products = json.loads((Path(tmp) / "products.json").read_text(encoding="utf-8"))["items"]
            self.assertEqual([p["id"] for p in products], ["x:1:11"])

    def test_new_is_announced_once_even_if_it_leaves_the_catalog(self):
        with tempfile.TemporaryDirectory() as tmp:
            st = State(Path(tmp))
            st.merge("t", [prod("1")], CFG)                       # siembra
            self.assertEqual([e["type"] for e in st.merge("t", [prod("1"), prod("2")], CFG)], ["new"])
            st.items.pop("t:2")                                   # sale del catálogo por lo que sea…
            self.assertEqual(st.merge("t", [prod("1"), prod("2")], CFG), [])   # …y al volver no repite
            self.assertEqual([e["type"] for e in st.merge("t", [prod("1"), prod("2"), prod("3")], CFG)], ["new"])


class EditionLanguageTest(unittest.TestCase):
    """Idioma de la edición cuando el título no lo dice (lang.py)."""

    def cv(self, d):
        from pokeradar.cardvalue import CardValue
        return CardValue("t", d, client=CardValueTest().fake_client())

    def test_asian_set_codes_and_japan_only_sets(self):
        from pokeradar.lang import resolve
        cases = {"Pokémon 151 sv2a Booster Box": "l_jp",                       # Pokeca, sin «japonés»
                 "Pokemon Scarlet Ex Box 30 buste": "l_jp",                     # tienda italiana
                 "Pokémon Clay Burst Booster Box": "l_jp",
                 "DISPLAY POKÉMON TAG BOLT (SM9)": "l_jp",
                 "Pokémon Black Bolt Booster Box [SV11B]": "l_jp",
                 "Caja 10 Sobres Terastal Gathering CSV9.5C": "l_cn",
                 "Pokémon Blade Awakening Booster Box [CSV7C]": "l_cn",
                 "Blister 1 Sobre Nine Colors Gathering S4aC Friends": "l_cn",
                 "Pokémon - 30th Anniversary Celebration Booster Pack - TCHN": "l_cn",   # chino tradicional
                 "Long Card Box — 30th Celebration - Thaï": "l_th",
                 "Caja Pokémon Heat Wave Arena KR – 30 sobres": "l_kr",                 # no es japonesa
                 "Booster Box Sellada – Abyss Eye – Koreano – Cartas Pokemon": "l_kr",
                 "Caja Shiny Treasure EX - Corea": "l_kr",
                 "Booster Box Nihil Zero (CH)": "l_cn",
                 "Pokémon TCG: Delta Reign Booster Display (36 packs) – Portuguese (Brazil)": "l_pt"}
        for title, lang in cases.items():
            self.assertEqual(resolve(title, default="l_en").lang, lang, title)
        # los códigos ingleses no llevan letra al final
        for title in ("SV10 Destined Rivals - Elite Trainer Box", "SV10.5 White Flare - Elite Trainer Box",
                      "Pokemon ME2.5 - Ascended Heroes Elite Trainer Box", "Pokémon Crown Zenith SS12.5 V Box",
                      "Pokémon Shrouded Fable Elite Trainer Box"):
            self.assertEqual(resolve(title, default="l_en").lang, "l_en", title)
            self.assertEqual(resolve(title, default="l_en").source, "tienda", title)

    def test_language_from_product_link(self):
        from pokeradar.lang import resolve
        jp = resolve("Pokémon Sword & Shield Booster Box", "https://pokeca.nl/products/pokemon-sword-shield-s1w-booster-box",
                     "l_en")
        self.assertEqual((jp.lang, jp.source), ("l_jp", "enlace"))
        self.assertEqual(resolve("Pokémon Black Bolt Booster Box",
                                 "https://e.test/products/black-bolt-booster-box-black-bolt-jp-823792").lang, "l_jp")
        self.assertEqual(resolve("Blister de 3 Sobres Journey Together",
                                 "https://p.test/products/blister-3-sobres-journey-together-en?variant=1").lang, "l_en")
        self.assertEqual(resolve("Pokémon 151 Booster Pack",
                                 "https://p.test/products/pokemon-151-sv2a-booster-packs-japans").lang, "l_jp")
        # el título manda sobre el enlace
        self.assertEqual(resolve("Booster Box Destined Rivals (Inglés)", "https://p.test/products/caja-japones").lang,
                         "l_en")
        self.assertEqual(resolve("Pokemon Destined Rivals Booster Box", "https://p.test/products/123", "l_en").source,
                         "tienda")

    def test_collection_name_language(self):
        with tempfile.TemporaryDirectory() as d:
            cv = self.cv(d)
            self.assertEqual(cv.name_lang("Pokemon Ewige Rivalen 36er Display"), ("l_de", False))
            self.assertEqual(cv.name_lang("Booster 36 Rivales Predestinados | Cartas Pokémon"), ("l_es", False))
            self.assertEqual(cv.name_lang("Pokémon Destined Rivals Elite Trainer Box"), ("l_en", False))
            self.assertEqual(cv.name_lang("Pokemon Karmesin & Purpur 36er Display"), ("l_de", False))
            # mismo nombre en inglés y francés: no dice nada
            self.assertEqual(cv.name_lang("Booster Pokémon - Méga-Évolution - ME01"), (None, False))
            # una sola palabra corriente («Evolution» es el nombre alemán de XY Evolutions) tampoco
            self.assertEqual(cv.name_lang("Pokemon XY Evolution Booster Pack"), (None, False))
            # se llama igual en Japón, o es el nombre de la serie: tampoco prueba que sea la inglesa
            self.assertEqual(cv.name_lang("Pokémon Forbidden Light Booster Box"), (None, True))
            self.assertEqual(cv.name_lang("Pokémon Scarlet & Violet Booster Box"), (None, True))
            # tienda alemana que asume el inglés: la caja con el nombre alemán no se compara con Cardmarket
            ed = cv.edition("Pokemon Ewige Rivalen 36er Display", "", "l_en")
            self.assertEqual((ed.lang, ed.source), ("l_de", "coleccion"))
            self.assertIsNone(cv.evaluate("Pokemon Destined Rivals 36er Display Japanisch", 100.0, "l_en"))

    def test_japanese_named_like_english_is_not_a_cardmarket_deal(self):
        # Pokeca vendía a 699,99 € una «Forbidden Light Booster Box» sin idioma: −67 % frente a la caja inglesa
        # de Cardmarket (2.137,50 €). Con ese nombre también hay una caja japonesa: no se compara.
        with tempfile.TemporaryDirectory() as d:
            cv = self.cv(d)
            v = cv.evaluate("Pokémon Forbidden Light Booster Box", 699.99, "l_en",
                            "https://pokeca.nl/products/pokemon-forbidden-light-booster-box")
            self.assertEqual(v["set"], "sm6")
            self.assertNotIn("market", v)
            # el ETB es un formato solo occidental: ese sí es el inglés
            self.assertEqual(cv.evaluate("Pokémon Forbidden Light Elite Trainer Box", 500.0, "l_en")["market"], 837.0)
            # si el título dice inglés, se compara
            self.assertIn("market", cv.evaluate("Forbidden Light Booster Box (EN)", 1900.0, "l_en"))
            # japonesa por el enlace: ni colección ni Cardmarket
            self.assertIsNone(cv.evaluate("Pokémon Forbidden Light Booster Box", 699.99, "l_en",
                                          "https://x.test/products/forbidden-light-sm6-booster-box-japans"))

    def test_grouping_uses_the_edition_language(self):
        from pokeradar.__main__ import mark_langs
        stores = [{"id": "nl", "country": "NL"}, {"id": "de", "country": "DE"}, {"id": "es", "country": "ES"},
                  {"id": "es2", "country": "ES"}]
        defaults = analysis.default_langs(stores)
        jp = [prod(1, "Pokémon 151 sv2a Booster Box", 90, store="nl"),
              prod(2, "Pokémon 151 Booster Box (JP)", 110, store="es"),
              prod(3, "Pokémon 151 Booster Box Japonés", 120, store="es2")]
        en = [prod(4, "Pokémon Clay Burst Booster Box", 70, store="nl"),
              prod(5, "Pokémon Clay Burst Booster Box - English", 100, store="es")]
        with tempfile.TemporaryDirectory() as d:
            mark_langs(jp + en, defaults, self.cv(d))
        self.assertEqual(jp[0].extra["lang"], "jp")
        self.assertEqual(en[0].extra["lang"], "jp")
        self.assertEqual(en[1].extra["lang"], "en")
        groups = analysis.group_offers(jp + en, defaults)
        self.assertEqual([sorted(p.id for p in g) for g in groups], [["es2:3", "es:2", "nl:1"]])

    def test_pokemon_center_etb_and_cases_are_other_products(self):
        etb = match_tokens("Pokémon Destined Rivals Elite Trainer Box - EN")
        self.assertEqual(similarity(etb, match_tokens("ETB Destined Rivals Pokémon Center - Inglés")), 0.0)
        self.assertEqual(similarity(match_tokens("Pokémon Inferno X Booster Box (JP)"),
                                    match_tokens("Pokémon Inferno X Booster Box Case (JP)")), 0.0)
        self.assertNotIn("t_case", match_tokens("Pokémon TCG: Ultra Premium Case – Terapagos ex – Español"))
        self.assertNotIn("t_case", match_tokens("Pokémon Back To School Pencil Case 2024"))


class WeeklyReview21DecTest(unittest.TestCase):
    """Arreglos de la revisión semanal del 21 dic. 2026."""

    # 1 · «30th Celebrations» es la colección del 30 aniversario, no Celebrations (2021)
    def test_30th_celebrations_is_not_the_2021_set(self):
        from pokeradar.cardvalue import CardValue
        sets = {"en": [{"id": "cel25", "name": "Celebrations"},
                       {"id": "cel25cc", "name": "Celebrations Classic Collection"},
                       {"id": "30th", "name": "30th Celebration"},
                       {"id": "30th-c", "name": "30th Classic Collection"}],
                "es": [{"id": "cel25", "name": "Celebraciones"}, {"id": "30th", "name": "Celebración 30.º Aniversario"}],
                "fr": [{"id": "cel25", "name": "Célébrations"}], "it": [], "de": []}
        client = mock.Mock(get_json=lambda url, **_: sets[url.rstrip("/").split("/")[-2]])
        with tempfile.TemporaryDirectory() as d:
            cv = CardValue("t", d, client=client)
            for title in ("Pokémon TCG 30th Celebrations Elite Trainer Box ETB - Inglés",
                          "ETB POKEMON 30TH CELEBRACIONES ELITE TRAINER BOX (ESPAÑOL)",
                          "UPC POKEMON ULTRA PREMIUM COLLECTION 30TH CELEBRATIONS (INGLÉS) – UPC ESPEON DAY",
                          "Celebraciones Caja 10 Mini Latas 30th Aniversario | 30 Anniversary Celebrations",
                          "Pokémon Center ETB Celebrations 30th",
                          "Celebraciones 30th Ultra Premium Collection Espeon",
                          "Pokémon 30th Celebration Elite Trainer Box - EN"):
                self.assertEqual(cv.match_set(title), "30th", title)
            # la de 2021 sigue siendo la de 2021, también si dice «25th» o lleva otros números
            for title in ("Pokémon TCG Celebrations Elite Trainer Box – Anglais",
                          "Álbum 30 Cartas Jumbo 25th Celebraciones",
                          "Pokemon: 25th Anniversary Celebrations Elite Trainer Box",
                          "Coffret Dresseur d'Elite - Célébrations - ETB EB7.5"):
                self.assertEqual(cv.match_set(title), "cel25", title)
            self.assertEqual(cv.match_set("Celebrations Classic Collection"), "cel25cc")
            self.assertEqual(cv.match_set("Pokémon 30th Classic Collection"), "30th-c")

    # 4 · si falla la conexión, el error dice qué pasó con cada dirección de la web
    def test_connection_error_lists_every_address(self):
        import errno
        import socket
        from pokeradar import http as phttp
        addrs = [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2001:db8::1", 443, 0, 0)),
                 (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.1", 443))]
        fails = {"2001:db8::1": OSError(errno.ENETUNREACH, "Network is unreachable"),
                 "192.0.2.1": TimeoutError("timed out")}

        class FakeSocket:
            def __init__(self, *a):
                pass

            def settimeout(self, t):
                pass

            def connect(self, addr):
                raise fails[addr[0]]

            def close(self):
                pass

        with mock.patch.object(phttp.socket, "getaddrinfo", return_value=addrs), \
                mock.patch.object(phttp.socket, "socket", FakeSocket):
            with self.assertRaises(OSError) as cm:
                phttp._connect(("tienda.test", 443), timeout=5)
        msg = str(cm.exception)
        self.assertIn("2001:db8::1 → Network is unreachable", msg)
        self.assertIn("192.0.2.1 → timed out", msg)
        self.assertEqual(cm.exception.errno, errno.ENETUNREACH)
        # con una sola dirección, el error de siempre
        fails["192.0.2.1"] = ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused")
        with mock.patch.object(phttp.socket, "getaddrinfo", return_value=addrs[1:]), \
                mock.patch.object(phttp.socket, "socket", FakeSocket):
            with self.assertRaises(ConnectionRefusedError):
                phttp._connect(("tienda.test", 443), timeout=5)
        # el cliente usa esa conexión en HTTP y en HTTPS
        self.assertIs(phttp._HTTPSConnection("tienda.test")._create_connection, phttp._connect)
        self.assertIs(phttp._HTTPConnection("tienda.test")._create_connection, phttp._connect)

    # 3 · un fallo pasajero de GitHub no para el reloj
    def test_clock_survives_github_hiccups(self):
        text = (Path(__file__).resolve().parent.parent / ".github" / "workflows" / "reloj.yml").read_text(
            encoding="utf-8")
        self.assertIn("newer=$(retry gh run list", text)
        self.assertIn("newer=0", text)
        self.assertIn('created=$(retry gh api', text)


class DirectoryStoresTest(unittest.TestCase):
    """Tiendas añadidas el 21 dic. 2026: PrestaShop, tiendas leídas por su mapa de productos
    y colecciones de Shopify que mezclan juegos."""

    def test_prestashop_category_json(self):
        from pokeradar.sources import prestashop
        url = lambda n: f"https://ps.test/9755-cartas/{n}-producto.html"
        data = {
            "products": [
                {"id_product": 1, "name": "Pokémon Elite Trainer Box Llamas Fantasmales", "price_amount": 54.95,
                 "url": url(1), "add_to_cart_url": "https://ps.test/carrito?add=1", "category_name": "Cartas",
                 "cover": {"large": {"url": "https://ps.test/1-large.jpg"}}},
                {"id_product": 2, "name": "Sobre Pokémon Megaevolución", "price_amount": 5.5,
                 "url": url(2), "add_to_cart_url": None, "category_name": "Cartas"},
                {"id_product": 3, "name": "Caja de sobres Pokémon Héroes Ascendentes", "price_amount": 180,
                 "url": url(3), "add_to_cart_url": "https://ps.test/carrito?add=3", "category_name": "Cartas"},
                {"id_product": 4, "name": "Sobre One Piece OP-12", "price_amount": 6, "url": url(4),
                 "add_to_cart_url": "https://ps.test/carrito?add=4", "category_name": "Cartas"},
            ],
            "rendered_products": (f'<a href="{url(1)}">ETB</a><span>En stock</span>'
                                  f'<a href="{url(2)}">Sobre</a><span class="product-unavailable">Agotado</span>'
                                  f'<a href="{url(3)}">Caja</a><span>Preventa</span>'
                                  f'<a href="{url(4)}">OP</a>'),
            "pagination": {"pages_count": 1},
        }
        client = FakeClient([data])
        store = {"id": "ps", "url": "https://ps.test", "categories": ["9755-cartas"]}
        got = {p.id: p for p in prestashop.fetch(client, store, CFG)}
        self.assertEqual(client.urls, ["https://ps.test/9755-cartas?page=1&resultsPerPage=100"])
        self.assertEqual(set(got), {"ps:1", "ps:2", "ps:3"})          # One Piece fuera
        self.assertTrue(got["ps:1"].available)
        self.assertEqual(got["ps:1"].price, 54.95)
        self.assertEqual(got["ps:1"].image, "https://ps.test/1-large.jpg")
        self.assertEqual(got["ps:1"].url, url(1))
        self.assertFalse(got["ps:2"].available)                         # sin botón de compra
        self.assertTrue(got["ps:3"].extra.get("preventa"))

    def test_parse_sitemap(self):
        body = (b'<?xml version="1.0"?><urlset><url><loc>https://s.test/</loc></url>'
                b'<url><loc><![CDATA[https://s.test/producto/etb-pokemon-151/]]></loc>'
                b'<lastmod>2026-12-20T10:00:00+00:00</lastmod></url>'
                b'<url><loc>https://s.test/producto/caja-&amp;-sobres/</loc></url></urlset>')
        self.assertEqual(woo_rss.parse_sitemap(body), [
            ("https://s.test/", ""),
            ("https://s.test/producto/etb-pokemon-151/", "2026-12-20T10:00:00+00:00"),
            ("https://s.test/producto/caja-&-sobres/", "")])

    @staticmethod
    def _page(name, price, stock="InStock"):
        ld = {"@context": "https://schema.org", "@type": "Product", "name": name,
              "offers": {"@type": "Offer", "price": price, "priceCurrency": "EUR",
                         "availability": f"https://schema.org/{stock}"}}
        return f'<script type="application/ld+json">{json.dumps(ld)}</script>'.encode()

    def test_sitemap_store_reads_product_pages_and_stays_quiet_until_then(self):
        loc = lambda slug, lm: f"<url><loc>https://fk.test/producto/{slug}/</loc><lastmod>{lm}</lastmod></url>"
        sitemap = ("<urlset>" + loc("etb-pokemon-llamas", "2026-12-01") + loc("sobre-pokemon-151", "2026-12-02")
                   + loc("figura-pokemon-pikachu", "2026-12-03") + loc("pokemon-carta-suelta-charizard-4-102", "2026-12-04")
                   + "</urlset>").encode()
        store = {"id": "fk", "name": "Friki Test", "url": "https://fk.test", "listing": "sitemap",
                 "sitemap": "https://fk.test/product-sitemap.xml", "sealed_only": True,
                 "details_per_run": 1, "refresh_per_run": 0}
        cfg = {**CFG, "filters": {**CFG["filters"], "exclude": [*CFG["filters"]["exclude"], "figura"]}}
        # 1.ª pasada: la figura y la carta suelta ni se miran; de las dos cajas solo cabe una ficha
        # (la más reciente del mapa), y su nombre de verdad sale de la ficha, sin el de la tienda
        client = FakeClient([sitemap, self._page("Sobre Pokémon 151 (Español) - Friki Test", 4.95)])
        items = woo_rss.fetch(client, store, cfg, known={})
        self.assertEqual(client.urls, ["https://fk.test/product-sitemap.xml", "https://fk.test/producto/sobre-pokemon-151/"])
        got = {p.id: p for p in items}
        self.assertEqual(set(got), {"fk:etb-pokemon-llamas", "fk:sobre-pokemon-151"})
        self.assertEqual(got["fk:sobre-pokemon-151"].title, "Sobre Pokémon 151 (Español)")
        self.assertEqual(got["fk:sobre-pokemon-151"].price, 4.95)
        self.assertNotIn("pending", got["fk:sobre-pokemon-151"].extra)
        self.assertTrue(got["fk:etb-pokemon-llamas"].extra["pending"])
        with tempfile.TemporaryDirectory() as d:
            st = State(d)
            self.assertEqual(st.merge("fk", items, cfg), [])            # primera pasada: callada
            # en la app solo está lo que tiene ficha, pero el fichero lo guarda todo (es la memoria)
            self.assertEqual([p.id for p in st.products()], ["fk:sobre-pokemon-151"])
            st.save({})
            saved = json.loads((Path(d) / "products.json").read_text())["items"]
            self.assertEqual(len(saved), 2)
            st = State(d)
            # 2.ª pasada: se lee la ficha que faltaba; ya era conocida, así que no es «nuevo»
            client = FakeClient([sitemap, self._page("Elite Trainer Box Pokémon Llamas", 54.9)])
            items = woo_rss.fetch(client, store, cfg, known=st.known("fk"))
            self.assertEqual(client.urls[1], "https://fk.test/producto/etb-pokemon-llamas/")
            got = {p.id: p for p in items}
            self.assertEqual(got["fk:etb-pokemon-llamas"].title, "Elite Trainer Box Pokémon Llamas")
            self.assertEqual(got["fk:sobre-pokemon-151"].title, "Sobre Pokémon 151 (Español)")   # lo leído se conserva
            self.assertEqual(st.merge("fk", items, cfg), [])
            self.assertEqual(len(st.products()), 2)
            # 3.ª pasada: aparece un producto nuevo y otro que, leída la ficha, es un peluche (excluido)
            sitemap2 = sitemap.replace(b"</urlset>", (loc("caja-sobres-pokemon-megaevolucion", "2026-12-21")
                                                      + loc("pokemon-y-mas-lote-sorpresa", "2026-12-20")).encode() + b"</urlset>")
            st.store_state["fk"]["seeded_at"] = iso(1)
            known = st.known("fk")
            client = FakeClient([sitemap2])
            items = woo_rss.fetch(client, {**store, "details_per_run": 0}, cfg, known=known)
            self.assertEqual(st.merge("fk", items, cfg), [])            # sin ficha todavía: sin aviso
            client = FakeClient([sitemap2, self._page("Caja de sobres Megaevolución", 160),
                                 self._page("Peluche Pikachu 30 cm", 20)])
            items = woo_rss.fetch(client, {**store, "details_per_run": 2}, cfg, known=st.known("fk"))
            events = st.merge("fk", items, cfg)
            self.assertEqual([(e["type"], e["title"], e["price"]) for e in events],
                             [("new", "Caja de sobres Megaevolución", 160.0)])
            self.assertNotIn("fk:pokemon-y-mas-lote-sorpresa", {p.id for p in st.products()})
        # una ficha con el nombre de otro producto (dirección «…-chino», nombre «(Coreano)»): oculta
        sm = (b"<urlset>" + loc("white-flare-slim-booster-box-chino", "2026-12-21").encode() + b"</urlset>")
        client = FakeClient([sm, self._page("Caja Pokémon Black Bolt SV11B (Coreano) - 20 sobres", 39.9)])
        (p,) = woo_rss.fetch(client, {**store, "pokemon_only": True}, cfg, known={})
        self.assertTrue(p.extra.get("hidden"))

    def test_shopify_mixed_collection_needs_pokemon_in_the_title(self):
        prod = lambda i, title: {"id": i, "title": title, "handle": f"h{i}", "tags": ["Pokemon"],
                                 "variants": [{"price": "30", "available": True}]}
        page = {"products": [prod(1, "Pokémon TCG Mega Forces Tin"), prod(2, "Kill Team: Armageddon (Español)")]}
        store = {"id": "e", "url": "https://e.test", "max_pages": 1, "collections": ["pokemon"]}
        got = shopify.fetch(FakeClient([{"products": []}, page]), store, CFG)
        self.assertEqual(len(got), 2)                                   # colección de solo Pokémon
        got = shopify.fetch(FakeClient([{"products": []}, page]), {**store, "collections_mixed": True}, CFG)
        self.assertEqual([p.title for p in got], ["Pokémon TCG Mega Forces Tin"])

    def test_few_bad_reviews_never_beat_no_reviews(self):
        none = analysis.reliability({"tier": "especializada"})
        bad = analysis.reliability({"tier": "especializada", "trustpilot": {"score": 2.6, "reviews": 4}})
        ok = analysis.reliability({"tier": "especializada", "trustpilot": {"score": 4.6, "reviews": 2599}})
        self.assertEqual(none, 50)
        self.assertLessEqual(bad, none)
        self.assertEqual(ok, 92)          # las tiendas con buena nota no cambian
