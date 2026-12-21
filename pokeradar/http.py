"""Cliente HTTP educado: respeta robots.txt, se identifica con un User-Agent
honesto, espacia las peticiones por dominio y no reintenta de forma agresiva.

Si una web bloquea el acceso (403, captcha, robots.txt) el monitor simplemente
la omite y lo registra: nunca intenta saltarse protecciones anti-bot.
"""
from __future__ import annotations

import http.client
import json
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import urllib.robotparser
from typing import Any


class Blocked(Exception):
    """La web no permite el acceso automatizado (robots.txt o bloqueo explícito)."""


class FetchError(Exception):
    pass


class RateLimited(Blocked):
    """La web pide bajar el ritmo (HTTP 429): se hace una pausa más corta que un bloqueo."""


class SourceSkipped(Exception):
    """El conector no puede ejecutarse (p. ej. faltan credenciales). No es un error."""


class RobotsUnavailable(FetchError):
    """robots.txt no se ha podido leer (error del servidor o de red). No es un bloqueo: esa pasada
    no se consulta la tienda y en la siguiente se vuelve a probar."""


def _connect(address: tuple[str, int], timeout: Any = socket._GLOBAL_DEFAULT_TIMEOUT,
             source_address: tuple[str, int] | None = None) -> socket.socket:
    """Como socket.create_connection, pero si fallan todas las direcciones de la web el error dice
    qué pasó con cada una. Python solo informa de la primera: en GitHub, el «Network is unreachable»
    de la dirección IPv6 tapaba el fallo real de la IPv4 (conexión rechazada, tiempo agotado…)."""
    host, port = address
    errors: list[tuple[str, OSError]] = []
    for family, socktype, proto, _, addr in socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM):
        sock = None
        try:
            sock = socket.socket(family, socktype, proto)
            if timeout is not socket._GLOBAL_DEFAULT_TIMEOUT:
                sock.settimeout(timeout)
            if source_address:
                sock.bind(source_address)
            sock.connect(addr)
            return sock
        except OSError as e:
            if sock is not None:
                sock.close()
            errors.append((addr[0], e))
    if not errors:
        raise OSError(f"{host} no tiene direcciones")
    if len(errors) == 1:
        raise errors[0][1]
    first = errors[0][1]
    detail = "; ".join(f"{ip} → {e.strerror or e or type(e).__name__}" for ip, e in errors)
    raise (type(first)(first.errno, detail) if first.errno else type(first)(detail)) from first


class _HTTPConnection(http.client.HTTPConnection):
    def __init__(self, *a: Any, **kw: Any) -> None:
        super().__init__(*a, **kw)
        self._create_connection = _connect


class _HTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, *a: Any, **kw: Any) -> None:
        super().__init__(*a, **kw)
        self._create_connection = _connect


class _HTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req: urllib.request.Request) -> Any:
        return self.do_open(_HTTPConnection, req)


class _HTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req: urllib.request.Request) -> Any:
        return self.do_open(_HTTPSConnection, req, context=self._context)


_OPENER = urllib.request.build_opener(_HTTPHandler, _HTTPSHandler)


class PoliteClient:
    def __init__(self, user_agent: str, delay: float = 2.0, timeout: float = 25.0,
                 respect_robots: bool = True):
        self.user_agent = user_agent
        self.delay = delay
        self.timeout = timeout
        self.respect_robots = respect_robots
        self._robots: dict[str, urllib.robotparser.RobotFileParser | None] = {}
        self._last_hit: dict[str, float] = {}
        # Se consultan varias tiendas a la vez: un candado por dominio mantiene
        # la pausa mínima entre peticiones al mismo sitio.
        self._locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()

    def _lock(self, key: str) -> threading.Lock:
        with self._locks_guard:
            return self._locks.setdefault(key, threading.Lock())

    # ── robots.txt ──────────────────────────────────────────────────────────
    def _robots_for(self, url: str) -> urllib.robotparser.RobotFileParser | None:
        parts = urllib.parse.urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        with self._lock("robots:" + origin):
            if origin not in self._robots:
                # si no se puede leer, RobotsUnavailable sube y no se guarda nada: se vuelve a pedir
                self._robots[origin] = self._load_robots(origin)
            return self._robots[origin]

    def _load_robots(self, origin: str) -> urllib.robotparser.RobotFileParser | None:
        """robots.txt de la web. Un error del servidor o de red no se toma como «todo prohibido»
        (eso dejaba la tienda 1 h en pausa como si fuera un bloqueo): se reintenta una vez, como el
        resto de peticiones, y si sigue fallando no se accede a la web en esta pasada."""
        err = ""
        for attempt in (1, 2):
            try:
                body = self._raw("GET", origin + "/robots.txt")[1]
            except urllib.error.HTTPError as e:
                if 400 <= e.code < 500:
                    return None  # RFC 9309: robots.txt inexistente → acceso permitido
                err = f"HTTP {e.code}"
            except Exception as e:  # tiempo agotado, conexión cortada…
                err = f"{type(e).__name__}: {e}"
            else:
                rp = urllib.robotparser.RobotFileParser()
                rp.parse(body.decode("utf-8", "replace").splitlines())
                return rp
            if attempt == 1:
                time.sleep(5)
        raise RobotsUnavailable(f"robots.txt no disponible ({err}) en {origin}: "
                                "no se consulta en esta pasada y se reintenta en la siguiente")

    def allowed(self, url: str) -> bool:
        if not self.respect_robots:
            return True
        rp = self._robots_for(url)
        return True if rp is None else rp.can_fetch(self.user_agent, url)

    # ── peticiones ──────────────────────────────────────────────────────────
    def _throttle(self, url: str) -> None:
        host = urllib.parse.urlsplit(url).netloc
        with self._lock("host:" + host):
            wait = self._last_hit.get(host, 0) + self.delay - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self._last_hit[host] = time.monotonic()

    def _raw(self, method: str, url: str, data: bytes | None = None,
             headers: dict[str, str] | None = None) -> tuple[int, bytes]:
        self._throttle(url)
        h = {"User-Agent": self.user_agent, "Accept-Encoding": "identity"}
        h.update(headers or {})
        req = urllib.request.Request(url, data=data, headers=h, method=method)
        with _OPENER.open(req, timeout=self.timeout) as resp:
            return resp.status, resp.read()

    def request(self, method: str, url: str, *, data: bytes | None = None,
                headers: dict[str, str] | None = None, check_robots: bool = True) -> bytes:
        if check_robots and not self.allowed(url):
            raise Blocked(f"robots.txt no permite {url}")
        for attempt in (1, 2):
            try:
                return self._raw(method, url, data, headers)[1]
            except urllib.error.HTTPError as e:
                if e.code in (401, 403):
                    raise Blocked(f"HTTP {e.code} en {url}") from e
                if e.code == 429 and attempt == 2:
                    raise RateLimited(f"HTTP 429 (demasiadas peticiones) en {url}") from e
                if e.code == 429 and attempt == 1:
                    retry = e.headers.get("Retry-After", "")
                    secs = int(retry) if retry.isdigit() else 30
                    if secs <= 60:
                        time.sleep(secs)
                        continue
                    err = RateLimited(f"HTTP 429 (pide esperar {secs}s) en {url}")
                    err.wait_seconds = secs
                    raise err from e
                if 500 <= e.code < 600 and attempt == 1:
                    time.sleep(5)
                    continue
                raise FetchError(f"HTTP {e.code} en {url}") from e
            except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
                if attempt == 1:
                    time.sleep(5)
                    continue
                raise FetchError(f"{type(e).__name__}: {e} en {url}") from e
        raise FetchError(f"Sin respuesta de {url}")

    def get(self, url: str, **kw: Any) -> bytes:
        return self.request("GET", url, **kw)

    def get_json(self, url: str, **kw: Any) -> Any:
        body = self.get(url, headers={"Accept": "application/json"}, **kw)
        try:
            return json.loads(body)
        except json.JSONDecodeError as e:
            # Las páginas de "verificación" de los anti-bots devuelven HTML en vez de JSON
            raise Blocked(f"Respuesta no-JSON (posible protección anti-bot) en {url}") from e

    def post_json(self, url: str, payload: Any, headers: dict[str, str] | None = None,
                  **kw: Any) -> Any:
        h = {"Content-Type": "application/json", "Accept": "application/json"}
        h.update(headers or {})
        body = self.request("POST", url, data=json.dumps(payload).encode(), headers=h, **kw)
        return json.loads(body) if body.strip() else {}

    def post_form(self, url: str, form: dict[str, str], headers: dict[str, str] | None = None,
                  **kw: Any) -> Any:
        h = {"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"}
        h.update(headers or {})
        body = self.request("POST", url, data=urllib.parse.urlencode(form).encode(), headers=h, **kw)
        return json.loads(body)
