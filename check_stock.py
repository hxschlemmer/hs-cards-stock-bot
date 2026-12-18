#!/usr/bin/env python3
"""HS Cards — bot de alertas de stock Pokémon TCG (Walmart + Mercado Libre + Amazon).

Revisa cada 5 minutos (GitHub Actions) un catálogo amplio de
Pokémon TCG sellado en inglés en tres fuentes, y avisa por Telegram
solo cuando aparece una oferta NUEVA. Tres tipos de alerta (si
coinciden, van en un solo mensaje):

- Precio objetivo: precio en o abajo del max_price de la fuente.
- Descuento: precio 15% o más abajo del normal_price (precio normal
  de mercado) y en o abajo de sell_price.
- Mínimo histórico: precio rompe el mínimo observado antes en esa
  fuente y queda en o abajo de sell_price.

Los productos prioritarios se revisan en cada corrida; los
secundarios rotan entre corridas (cada uno cada ~10 minutos) para no
martillar Amazon ni alargar la corrida. Todo se configura en
products.json.

- Walmart México: páginas de producto (pickup en Mexicali). Limitación
  conocida: a veces devuelve el muro anti-bots "Verifica tu identidad".
- Mercado Libre México: API oficial de búsqueda. Desde 2026 la API
  exige token: sin ML_CLIENT_ID/ML_CLIENT_SECRET (app gratuita de
  developers.mercadolibre.com.mx) esta fuente se reporta bloqueada y
  no alerta. Con credenciales, el token se pide solo en cada corrida.
- Amazon México: lectura pública de resultados de búsqueda con sesión
  normal de navegador, espaciada. Si Amazon devuelve captcha/bloqueo,
  se registra y se sigue; nunca se intenta evadir el captcha.

Diseño a prueba de errores (fail-safe):
- Si una fuente bloquea o falla, se registra BLOCKED/ERROR, no se manda
  alerta y NO se borra el estado conocido de esa fuente.
- Solo alerta con señal clara de stock y precio comprable, y solo una
  vez por oferta: si sigue en stock no repite. Vuelve a avisar si
  aparece otra publicación distinta o el precio baja ≥5%.
- Descuento y mínimo histórico llevan techo en sell_price: un listado
  de reventa inflado que "baja" pero sigue arriba de tu precio de
  venta nunca alerta.

Uso:
    python3 check_stock.py [--dry-run] [--self-test] [--all]
    python3 check_stock.py --source walmart|mercadolibre|amazon
    python3 check_stock.py --products products.json --state state.json

Variables de entorno (GitHub Secrets o .env local, NUNCA en el código):
    TELEGRAM_BOT_TOKEN : token del bot de @BotFather
    TELEGRAM_CHAT_ID   : chat id que recibe las alertas
    ML_CLIENT_ID       : (opcional) app de Mercado Libre Developers
    ML_CLIENT_SECRET   : (opcional) secreto de esa app
    HS_DEBUG=1         : imprime fragmentos de respuesta para depurar
"""

from __future__ import annotations

import argparse
import hashlib
import html as html_lib
import json
import os
import re
import sys
import time
import unicodedata
from datetime import datetime, timezone

import requests

try:
    from zoneinfo import ZoneInfo

    TZ_LOCAL = ZoneInfo("America/Tijuana")
except Exception:  # pragma: no cover
    TZ_LOCAL = timezone.utc

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_PRODUCTS_FILE = os.path.join(BASE_DIR, "products.json")
DEFAULT_STATE_FILE = os.path.join(BASE_DIR, "state.json")

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4 Safari/605.1.15"
)

BRANCHES = [
    "Plaza San Pedro",
    "Novena",
    "Nuevo Mexicali",
    "SC Mexicali",
    "Galerías del Valle",
    "Galerias del Valle",
]

WALMART_BLOCK_MARKERS = [
    "Verifica tu identidad",
    "Bot Protection Page",
    "Mantén presionado el botón",
    "no eres un robot",
    "/blocked?",
    "launchScript",
]

AMAZON_BLOCK_MARKERS = [
    "validatecaptcha",
    "escribe los caracteres que ves",
    "type the characters you see",
    "robot check",
    "algo falló",
    "algo fallo",
]

# Términos que descartan una publicación de ML/Amazon aunque el precio
# cumpla: otro idioma, preventas, producto incompleto, lotes, etc.
GLOBAL_EXCLUDE = [
    "español", "espanol", "japonés", "japones", "chino", "coreano",
    "preventa", "pre-venta", "apartado", "preventas",
    "caja vacia", "caja vacía", "solo caja", "sin sobres",
    "sobre suelto", "sobre individual", "1 sobre", "un sobre",
    # Blister de 1 solo sobre (checklane): no es el 3-pack que buscamos.
    # Detectado el 2026-12-18: alerta falsa de Perfect Order a $248.
    "checklane", "1 paquete de refuerzo", "1 booster pack",
    "single pack", "single booster",
    "display", "lote", "reempacado", "abierto", "usado",
]

TELEGRAM_API = "https://api.telegram.org/bot{token}/sendMessage"
TELEGRAM_PHOTO_API = "https://api.telegram.org/bot{token}/sendPhoto"
ML_API = "https://api.mercadolibre.com"
ML_SITE = "MLM"  # México

STORE_LABELS = {
    "walmart": "Walmart México",
    "mercadolibre": "Mercado Libre",
    "amazon": "Amazon México",
}

# Alertas de descuento y mínimo histórico (dic-2026). Ambas con techo
# en sell_price para no alertar por listados de reventa inflados.
DISCOUNT_MIN_DROP = 0.15   # descuento: >=15% abajo del normal_price
REALERT_DROP = 0.05        # re-avisar solo si baja otro >=5%
HISTORIC_MIN_DROP = 0.02   # mínimo histórico: romperlo por >=2% (anti-spam)
MIN_OBSERVE_FLOOR = 0.35   # no sembrar el mínimo con precios absurdos
MIN_ALERT_MARGIN = 80      # descuento/mínimo solo si dejan >=$80 de margen
ROTATION_GROUPS = 2        # secundarios rotan: cada uno cada ~10 min


# ---------------------------------------------------------------------------
# Utilidades
# ---------------------------------------------------------------------------


def log(msg: str) -> None:
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    print(f"[{now}] {msg}", flush=True)


def norm(text: str) -> str:
    """Minúsculas sin acentos, para comparar títulos y sucursales."""
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(c for c in text if not unicodedata.combining(c))
    return text.lower()


def load_dotenv() -> None:
    """Carga .env local si existe (para correrlo en la laptop).

    No sobrescribe variables ya definidas. El .env está en .gitignore:
    nunca se sube al repo.
    """
    path = os.path.join(BASE_DIR, ".env")
    if not os.path.exists(path):
        return
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, value = line.partition("=")
                key, value = key.strip(), value.strip().strip('"').strip("'")
                if key and key not in os.environ:
                    os.environ[key] = value
    except OSError as exc:
        log(f"WARN: no se pudo leer .env ({exc})")


def title_matches(product: dict, title: str) -> bool:
    """¿El título de la publicación corresponde al producto buscado?"""
    t = norm(title)
    for term in product.get("must_include", []):
        if norm(term) not in t:
            return False
    any_terms = product.get("must_include_any", [])
    if any_terms and not any(norm(term) in t for term in any_terms):
        return False
    global_exclude = GLOBAL_EXCLUDE
    if product.get("allow_preorder"):
        # Pre-lanzamiento: asegurar preventa a precio de tienda ES la
        # jugada; solo estos productos aceptan títulos de preventa.
        global_exclude = [t for t in GLOBAL_EXCLUDE
                          if t not in ("preventa", "pre-venta", "preventas")]
    excludes = global_exclude + product.get("exclude", [])
    for term in excludes:
        if norm(term) in t:
            return False
    return True


def price_qualifies(max_price: float, rule: str, price: float | None) -> bool:
    if price is None:
        return False
    if rule == "lt":
        return price < max_price
    return price <= max_price


def _clean_price(value) -> float | None:
    """Convierte un valor a precio en MXN, o None si no parece precio."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        price = float(value)
    elif isinstance(value, str):
        cleaned = re.sub(r"[^0-9.]", "", value.replace(",", ""))
        if not cleaned:
            return None
        try:
            price = float(cleaned)
        except ValueError:
            return None
    else:
        return None
    if 50 <= price <= 20_000:
        return price
    return None


def base_headers() -> dict:
    return {
        "User-Agent": USER_AGENT,
        "Accept": (
            "text/html,application/xhtml+xml,application/xml;q=0.9,"
            "image/avif,image/webp,*/*;q=0.8"
        ),
        "Accept-Language": "es-MX,es;q=0.9,en;q=0.8",
    }


# ---------------------------------------------------------------------------
# Fuente: Walmart México (página de producto)
# ---------------------------------------------------------------------------


def walmart_is_blocked(html: str) -> bool:
    if not html:
        return True
    if "<title>Verifica tu identidad</title>" in html:
        return True
    hits = sum(1 for m in WALMART_BLOCK_MARKERS if m in html)
    return hits >= 1 and "walmart" in html.lower() and len(html) < 100_000


def fetch_html(url: str, timeout: int = 20, retries: int = 1) -> tuple[str, str]:
    """Devuelve (status, html). status: "ok" | "blocked" | "error"."""
    last_exc: Exception | None = None
    for attempt in range(retries + 1):
        try:
            resp = requests.get(url, headers=base_headers(), timeout=timeout)
            html = resp.text or ""
            if resp.status_code in (403, 429, 503) or walmart_is_blocked(html):
                return "blocked", html
            if resp.status_code != 200:
                last_exc = RuntimeError(f"HTTP {resp.status_code}")
                time.sleep(2 * (attempt + 1))
                continue
            return "ok", html
        except requests.RequestException as exc:
            last_exc = exc
            time.sleep(2 * (attempt + 1))
    log(f"    fetch falló tras {retries + 1} intentos: {last_exc}")
    return "error", ""


def extract_next_data(html: str):
    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', html, re.DOTALL)
    if not m:
        return None
    try:
        return json.loads(m.group(1))
    except json.JSONDecodeError:
        return None


def extract_json_ld(html: str) -> list:
    out = []
    for m in re.finditer(
        r'<script type="application/ld\+json"[^>]*>(.*?)</script>', html, re.DOTALL
    ):
        try:
            data = json.loads(m.group(1))
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict):
            out.append(data)
        elif isinstance(data, list):
            out.extend(d for d in data if isinstance(d, dict))
    return out


def walk(obj, path=()):
    if isinstance(obj, dict):
        for key, val in obj.items():
            yield from walk(val, path + (str(key),))
    elif isinstance(obj, list):
        for i, val in enumerate(obj):
            yield from walk(val, path + (i,))
    else:
        yield path, obj


PRICE_KEYS = {"price", "saleprice", "currentprice", "displayprice", "offerprice"}
AVAIL_TRUE = {"in_stock", "instock", "available", "in stock", "disponible", True}
AVAIL_FALSE = {
    "out_of_stock", "outofstock", "out of stock", "unavailable",
    "agotado", "sin stock", "no disponible", False,
}


def _product_node(data: dict) -> dict | None:
    try:
        node = data["props"]["pageProps"]["initialData"]["data"]["product"]
        return node if isinstance(node, dict) else None
    except (KeyError, TypeError):
        return None


def _get_path(node, *keys):
    cur = node
    for key in keys:
        if not isinstance(cur, dict) or key not in cur:
            return None
        cur = cur[key]
    return cur


def parse_next_data(data: dict) -> dict:
    """Lee precio, disponibilidad y pickup del JSON de __NEXT_DATA__."""
    product = _product_node(data)
    search_root = product if product is not None else data
    leaves = list(walk(search_root))
    text_norm = norm(json.dumps(search_root, ensure_ascii=False))

    price = None
    if product is not None:
        price = _clean_price(_get_path(product, "priceInfo", "currentPrice", "price"))
    if price is None:
        for path, val in leaves:
            if not path or norm(str(path[-1])) not in PRICE_KEYS:
                continue
            if any("secondary" in norm(str(p)) for p in path):
                continue
            price = _clean_price(val)
            if price is not None:
                break

    in_stock: bool | None = None
    if product is not None:
        raw = product.get("availabilityStatus")
        if isinstance(raw, str):
            v = norm(raw)
            if v in AVAIL_TRUE or "instock" in v:
                in_stock = True
            elif v in AVAIL_FALSE or "outofstock" in v:
                in_stock = False
    if in_stock is None:
        avail_values: list[bool] = []
        for path, val in leaves:
            key = norm(str(path[-1])) if path else ""
            if any("store" in norm(str(p)) for p in path[:-1]):
                continue
            if key in {"availability", "availabilitystatus", "stockstatus",
                       "instock", "isavailable", "available"}:
                if isinstance(val, str):
                    v_norm = norm(val)
                    if v_norm in AVAIL_TRUE or "instock" in v_norm:
                        avail_values.append(True)
                    elif v_norm in AVAIL_FALSE or "outofstock" in v_norm:
                        avail_values.append(False)
                elif isinstance(val, bool):
                    avail_values.append(val)
        if True in avail_values:
            in_stock = True
        elif False in avail_values:
            in_stock = False

    pickup_store: str | None = None
    if product is not None:
        labels = product.get("fulfillmentLabel")
        if isinstance(labels, list):
            for label in labels:
                if isinstance(label, dict):
                    loc = label.get("locationText")
                    if isinstance(loc, str) and loc.strip():
                        pickup_store = loc.strip()
                        break

    branches = []
    candidates = [pickup_store] if pickup_store else []
    for branch in BRANCHES:
        if norm(branch) in text_norm:
            candidates.append(branch)
    for cand in candidates:
        c_norm = norm(cand)
        for branch in BRANCHES:
            if norm(branch) in c_norm or c_norm in norm(branch):
                canon = "Galerías del Valle" if "galer" in norm(branch) else branch
                if canon not in branches:
                    branches.append(canon)

    seller = product.get("sellerName") if product is not None else None

    if price is None and in_stock is None:
        return {"status": "unknown", "price": None, "branches": [],
                "detail": "NEXT_DATA sin precio ni disponibilidad reconocibles"}
    if in_stock is True:
        return {"status": "in_stock", "price": price, "branches": branches,
                "detail": "NEXT_DATA: IN_STOCK"
                + (f", pickup {pickup_store}" if pickup_store else "")
                + (f", vendedor {seller}" if seller else "")}
    if in_stock is False:
        return {"status": "out_of_stock", "price": price, "branches": [],
                "detail": "NEXT_DATA: sin stock"}
    return {"status": "unknown", "price": price, "branches": branches,
            "detail": "NEXT_DATA: hay precio pero disponibilidad no clara"}


def parse_json_ld(blocks: list) -> dict:
    for block in blocks:
        if str(block.get("@type", "")).lower() != "product":
            continue
        offers = block.get("offers")
        if isinstance(offers, dict):
            offers = [offers]
        if not isinstance(offers, list):
            continue
        for offer in offers:
            if not isinstance(offer, dict):
                continue
            price = _clean_price(offer.get("price"))
            avail = str(offer.get("availability", ""))
            if "InStock" in avail:
                return {"status": "in_stock", "price": price, "branches": [],
                        "detail": "JSON-LD: InStock (sin detalle de sucursal)"}
            if "OutOfStock" in avail:
                return {"status": "out_of_stock", "price": price, "branches": [],
                        "detail": "JSON-LD: OutOfStock"}
    return {"status": "unknown", "price": None, "branches": [],
            "detail": "JSON-LD sin oferta reconocible"}


def parse_walmart_page(html: str) -> dict:
    if walmart_is_blocked(html):
        return {"status": "blocked", "price": None, "branches": [],
                "detail": "Walmart devolvió la página anti-bots"}
    data = extract_next_data(html)
    if data is not None:
        result = parse_next_data(data)
        if result["status"] != "unknown":
            og = re.search(
                r'<meta[^>]+property="og:image"[^>]+content="([^"]+)"', html)
            if og:
                result["image"] = html_lib.unescape(og.group(1))
            return result
    result = parse_json_ld(extract_json_ld(html))
    if result["status"] != "unknown":
        og = re.search(
            r'<meta[^>]+property="og:image"[^>]+content="([^"]+)"', html)
        if og:
            result["image"] = html_lib.unescape(og.group(1))
        return result
    return {"status": "unknown", "price": None, "branches": [],
            "detail": "Estructura de página no reconocida"}


def check_walmart(product: dict, cfg: dict) -> dict:
    """Devuelve resultado normalizado de la fuente Walmart.

    {status, price, link, item_id, branches, detail}
    status: in_stock | out_of_stock | blocked | error | unknown
    """
    urls = [u for u in cfg.get("urls", []) if isinstance(u, str) and u.startswith("http")]
    if not urls:
        return {"status": "unknown", "price": None, "link": None,
                "item_id": None, "branches": [], "detail": "sin URLs válidas"}
    last = None
    for url in urls:
        status, html = fetch_html(url)
        log(f"    walmart {url} -> {status}")
        if os.environ.get("HS_DEBUG") == "1" and html:
            log(f"    HTML (primeros 500 caracteres): {html[:500]!r}")
        if status == "ok":
            result = parse_walmart_page(html)
            log(f"    parse: {result['status']} precio={result['price']} "
                f"sucursales={result['branches']} ({result['detail']})")
            result.update({"link": url, "item_id": url})
            return result
        last = {"status": status, "price": None, "link": url,
                "item_id": url, "branches": [], "detail": f"fetch {status}"}
    return last


# ---------------------------------------------------------------------------
# Fuente: Mercado Libre México (API oficial de búsqueda)
# ---------------------------------------------------------------------------


class MercadoLibre:
    """Cliente mínimo de la API oficial de ML.

    La búsqueda pública sin token devuelve 403 desde 2026 (verificado
    17-dic-2026). Con una app gratuita de developers.mercadolibre.com.mx
    (ML_CLIENT_ID + ML_CLIENT_SECRET como secrets) se pide un token de
    aplicación (client_credentials) en cada corrida y la búsqueda
    funciona por la vía oficial. Sin credenciales: fuente bloqueada,
    sin alertas y sin tocar estado.
    """

    def __init__(self) -> None:
        self.client_id = os.environ.get("ML_CLIENT_ID", "").strip()
        self.client_secret = os.environ.get("ML_CLIENT_SECRET", "").strip()
        self.token = os.environ.get("ML_ACCESS_TOKEN", "").strip() or None
        self._token_tried = False

    @property
    def configured(self) -> bool:
        return bool(self.token or (self.client_id and self.client_secret))

    def _ensure_token(self) -> bool:
        if self.token:
            return True
        if self._token_tried or not (self.client_id and self.client_secret):
            return False
        self._token_tried = True
        try:
            resp = requests.post(
                f"{ML_API}/oauth/token",
                data={
                    "grant_type": "client_credentials",
                    "client_id": self.client_id,
                    "client_secret": self.client_secret,
                },
                headers={"Accept": "application/json"},
                timeout=20,
            )
            if resp.status_code == 200:
                self.token = resp.json().get("access_token")
                if self.token:
                    log("    mercadolibre: token de aplicación obtenido")
                    return True
            log(f"    mercadolibre: no se pudo obtener token "
                f"(HTTP {resp.status_code}): {resp.text[:200]}")
        except requests.RequestException as exc:
            log(f"    mercadolibre: error pidiendo token: {exc}")
        return False

    def search(self, query: str, limit: int = 30) -> tuple[str, list]:
        """Devuelve (status, items). status: ok | blocked | error."""
        if not self._ensure_token():
            return "blocked", []
        try:
            resp = requests.get(
                f"{ML_API}/sites/{ML_SITE}/search",
                params={"q": query, "limit": limit, "sort": "price_asc"},
                headers={
                    "Authorization": f"Bearer {self.token}",
                    "Accept": "application/json",
                    "User-Agent": USER_AGENT,
                },
                timeout=20,
            )
        except requests.RequestException as exc:
            log(f"    mercadolibre: error de red: {exc}")
            return "error", []
        if resp.status_code in (401, 403, 429):
            log(f"    mercadolibre: HTTP {resp.status_code} "
                f"(token inválido o límite): {resp.text[:200]}")
            return "blocked", []
        if resp.status_code != 200:
            log(f"    mercadolibre: HTTP {resp.status_code}: {resp.text[:200]}")
            return "error", []
        try:
            return "ok", resp.json().get("results", []) or []
        except ValueError:
            return "error", []


def filter_ml_items(product: dict, cfg: dict, items: list) -> dict | None:
    """Publicación de ML más barata que cumple título y stock.

    Ya NO filtra por precio objetivo: decide() necesita ver el precio
    más barato en stock para detectar también descuentos y mínimos
    históricos, no solo ofertas bajo el objetivo.
    """
    best = None
    for item in items:
        title = item.get("title") or ""
        if not title_matches(product, title):
            continue
        if item.get("condition") not in (None, "new"):
            continue
        if item.get("currency_id") not in (None, "MXN"):
            continue
        qty = item.get("available_quantity")
        if isinstance(qty, (int, float)) and qty <= 0:
            continue
        price = _clean_price(item.get("price"))
        if price is None:
            continue
        candidate = {
            "status": "in_stock",
            "price": price,
            "link": item.get("permalink"),
            "item_id": item.get("id"),
            "image": (item.get("thumbnail") or "").replace(
                "http://", "https://") or None,
            "branches": [],
            "detail": f"ML: {title[:80]} (disp. {qty})",
        }
        if best is None or price < best["price"]:
            best = candidate
    return best


def check_mercadolibre(product: dict, cfg: dict, client: MercadoLibre) -> dict:
    query = cfg.get("query") or product["name"]
    if not client.configured:
        log("    mercadolibre: sin ML_CLIENT_ID/ML_CLIENT_SECRET; "
            "fuente bloqueada (la API exige token). Ver README.")
        return {"status": "blocked", "price": None, "link": None,
                "item_id": None, "branches": [],
                "detail": "sin credenciales de API de Mercado Libre"}
    status, items = client.search(query)
    log(f"    mercadolibre q={query!r} -> {status} ({len(items)} resultados)")
    if status != "ok":
        return {"status": status, "price": None, "link": None,
                "item_id": None, "branches": [], "detail": f"API ML {status}"}
    best = filter_ml_items(product, cfg, items)
    if best:
        log(f"    mercadolibre: más barata en stock ${best['price']:,.0f} "
            f"(objetivo ${cfg['max_price']:,.0f}) ({best['detail']})")
        return best
    return {"status": "out_of_stock", "price": None, "link": None,
            "item_id": None, "branches": [],
            "detail": "sin publicación nueva que cumpla título y stock"}


# ---------------------------------------------------------------------------
# Fuente: Amazon México (lectura pública de búsqueda)
# ---------------------------------------------------------------------------


class AmazonMX:
    """Sesión de navegador normal contra amazon.com.mx.

    Verificado 17-dic-2026: entrar primero a la portada (cookies) y
    luego buscar devuelve resultados legibles. Si Amazon responde
    captcha/503, se marca bloqueado y se sigue: no se evade el captcha.
    Las búsquedas se espacian para no martillar el sitio.
    """

    def __init__(self) -> None:
        self.session = requests.Session()
        self._warmed = False
        self._blocked = False

    def _warm_up(self) -> None:
        if self._warmed:
            return
        self._warmed = True
        try:
            self.session.get("https://www.amazon.com.mx/",
                             headers=base_headers(), timeout=20)
            time.sleep(1)
        except requests.RequestException as exc:
            log(f"    amazon: warm-up falló ({exc}); se intenta buscar igual")

    def search_html(self, query: str) -> tuple[str, str]:
        """Devuelve (status, html). status: ok | blocked | error."""
        if self._blocked:
            return "blocked", ""
        self._warm_up()
        try:
            resp = self.session.get(
                "https://www.amazon.com.mx/s",
                params={"k": query},
                headers={**base_headers(), "Referer": "https://www.amazon.com.mx/"},
                timeout=25,
            )
        except requests.RequestException as exc:
            log(f"    amazon: error de red: {exc}")
            return "error", ""
        html = resp.text or ""
        low = norm(html)
        if resp.status_code in (403, 429, 503) or any(
            norm(m) in low for m in AMAZON_BLOCK_MARKERS
        ) or 'data-component-type="s-search-result"' not in html:
            log(f"    amazon: bloqueo/captcha probable "
                f"(HTTP {resp.status_code}, {len(html)} bytes); "
                f"se salta Amazon en esta corrida")
            self._blocked = True
            return "blocked", html
        return "ok", html


def parse_amazon_results(html: str) -> list[dict]:
    """Extrae {asin, title, price, link} de la página de búsqueda.

    Cada resultado es un <div data-asin="..." data-component-type=
    "s-search-result">. Dentro del bloque puede haber tarjetas de otros
    productos (carruseles), así que el bloque se corta en el segundo
    data-asin: título y precio deben salir de la primera parte, que es
    el producto principal. Sin ese corte salían precios de otros
    productos pegados al título equivocado (verificado 17-dic-2026).
    """
    out = []
    starts = list(re.finditer(
        r'<div[^>]*data-asin="([A-Z0-9]{10})"[^>]*'
        r'data-component-type="s-search-result"',
        html,
    ))
    for i, m in enumerate(starts):
        asin = m.group(1)
        end = starts[i + 1].start() if i + 1 < len(starts) else len(html)
        block = html[m.start():end]
        # Cortar en el SIGUIENTE data-asin (tarjetas de otros productos),
        # buscando después de la etiqueta principal del resultado.
        tag_end = block.find(">")
        second = block.find('data-asin="', tag_end if tag_end != -1 else 10)
        if second != -1:
            block = block[:second]
        title_m = re.search(r"<h2[^>]*>.*?<span[^>]*>(.*?)</span>", block, re.S)
        title = ""
        if title_m:
            title = html_lib.unescape(
                re.sub(r"<[^>]+>", "", title_m.group(1))).strip()
        img_m = re.search(
            r'<img[^>]+src="(https://[^"]+)"', block)
        image = html_lib.unescape(img_m.group(1)) if img_m else None
        price_m = re.search(r'class="a-offscreen">\s*\$?([\d,]+\.?\d*)', block)
        price = _clean_price(price_m.group(1)) if price_m else None
        if "no disponible" in norm(block) and price is None:
            continue
        out.append({
            "asin": asin,
            "title": title,
            "price": price,
            "link": f"https://www.amazon.com.mx/dp/{asin}",
            "image": image,
        })
    return out


def filter_amazon_results(product: dict, cfg: dict, results: list) -> dict | None:
    """Resultado de Amazon más barato que cumple título (ver ML: el
    precio objetivo ya no filtra aquí, decide() clasifica la alerta)."""
    best = None
    for r in results:
        if not r["title"] or not title_matches(product, r["title"]):
            continue
        if r["price"] is None:
            continue
        candidate = {
            "status": "in_stock",
            "price": r["price"],
            "link": r["link"],
            "item_id": r["asin"],
            "image": r.get("image"),
            "branches": [],
            "detail": f"Amazon: {r['title'][:80]}",
        }
        if best is None or r["price"] < best["price"]:
            best = candidate
    return best


def check_amazon(product: dict, cfg: dict, client: AmazonMX) -> dict:
    query = cfg.get("query") or product["name"]
    status, html = client.search_html(query)
    log(f"    amazon q={query!r} -> {status}")
    if status != "ok":
        return {"status": status, "price": None, "link": None,
                "item_id": None, "branches": [], "detail": f"Amazon {status}"}
    results = parse_amazon_results(html)
    log(f"    amazon: {len(results)} resultados parseados")
    best = filter_amazon_results(product, cfg, results)
    if best:
        log(f"    amazon: más barato en stock ${best['price']:,.0f} "
            f"(objetivo ${cfg['max_price']:,.0f}) ({best['detail']})")
        return best
    return {"status": "out_of_stock", "price": None, "link": None,
            "item_id": None, "branches": [],
            "detail": "sin resultado que cumpla título y stock"}


# ---------------------------------------------------------------------------
# Decisión de alerta (lógica pura, probada en --self-test)
# ---------------------------------------------------------------------------


def decide(product: dict, source: str, cfg: dict, result: dict,
           prev: dict) -> tuple[dict, str | None]:
    """Compara el resultado de una fuente con su estado previo.

    Devuelve (nuevo_estado_fuente, texto_alerta_o_None).
    Sin lectura fiable (blocked/error/unknown) conserva el estado.

    Tres tipos de alerta; si coinciden varios, van en UN solo mensaje:
    - Precio objetivo: precio cumple el max_price de la fuente
      (comportamiento original).
    - Descuento: precio >=15% abajo del normal_price del producto Y
      deja al menos $80 de margen contra sell_price. Ese techo evita
      alertar por listados de reventa inflados que "bajan" pero siguen
      caros, y por ofertas con margen flaco que no valen la vuelta.
    - Mínimo histórico: precio rompe el mínimo observado antes en esa
      fuente (por >=2%, para no spamear con bajas de $1) Y deja al
      menos $80 de margen. La primera observación siembra el mínimo en
      silencio, sin alertar.

    Cada tipo tiene su deduplicación: precio objetivo como siempre
    (misma oferta no repite; otra publicación o baja >=5% sí),
    descuento no repite al mismo precio (re-avisa si baja otro >=5% o
    si la oferta desaparece y vuelve), y el mínimo histórico por
    naturaleza solo avisa cuando hay un nuevo mínimo.
    """
    status = result["status"]
    if status in ("blocked", "error", "unknown"):
        log(f"    [{source}] sin lectura fiable ({status}); se conserva estado")
        return prev, None

    price = result["price"]
    in_stock = status == "in_stock"
    sell = product.get("sell_price")
    normal = product.get("normal_price")

    # Estado previo: compatible con state.json viejo sin historial
    # (campos ausentes se inicializan solos).
    prev_min = prev.get("min_price")
    prev_min_date = prev.get("min_date")
    prev_discount = prev.get("discount_alert")

    qualifying = in_stock and price_qualifies(
        cfg["max_price"], cfg.get("rule", "lte"), price)

    new_state = {
        "in_stock": in_stock,
        "qualifying": qualifying,
        "price": price,
        "link": result.get("link"),
        "item_id": result.get("item_id"),
        "branches": result.get("branches", []),
        "last_alert": prev.get("last_alert"),
        "min_price": prev_min,
        "min_date": prev_min_date,
        "discount_alert": prev_discount,
    }

    if not in_stock or price is None:
        # Sin stock comprable no se observa precio: el mínimo histórico
        # y la deduplicación de descuento se conservan tal cual.
        return new_state, None

    # --- Mínimo histórico: observar precio y detectar ruptura ---
    historic_line = None
    # No sembrar/actualizar el mínimo con precios absurdos (publicación
    # mal etiquetada): si es menos del 35% del precio normal, se ignora
    # para el historial. La alerta de precio objetivo sí aplica igual.
    plausible = normal is None or price >= normal * MIN_OBSERVE_FLOOR
    if plausible and (prev_min is None or price < prev_min):
        if (prev_min is not None and sell is not None
                and price <= sell - MIN_ALERT_MARGIN
                and price <= prev_min * (1 - HISTORIC_MIN_DROP)):
            drop = (1 - price / prev_min) * 100
            fecha = f" el {prev_min_date}" if prev_min_date else ""
            historic_line = (
                f"📉 Mínimo histórico: antes ${prev_min:,.0f}{fecha}, "
                f"ahora ${price:,.0f} (-{drop:.0f}%)")
        new_state["min_price"] = price
        new_state["min_date"] = datetime.now(TZ_LOCAL).strftime("%Y-%m-%d")

    # --- Descuento vs precio normal, con techo en sell_price ---
    discount_line = None
    discount_drop = None
    is_discount = (
        normal is not None and sell is not None
        and price <= normal * (1 - DISCOUNT_MIN_DROP)
        and price <= sell - MIN_ALERT_MARGIN
    )
    if is_discount:
        already = (
            isinstance(prev_discount, dict)
            and isinstance(prev_discount.get("price"), (int, float))
            and price > prev_discount["price"] * (1 - REALERT_DROP)
        )
        if already:
            log(f"    [{source}] descuento ya avisado a "
                f"${prev_discount['price']:,.0f}; sin repetir")
        else:
            discount_drop = (1 - price / normal) * 100
            discount_line = (
                f"🏷️ Descuento: normal ~${normal:,.0f}, "
                f"ahora ${price:,.0f} (-{discount_drop:.0f}%)")
            new_state["discount_alert"] = {
                "item_id": result.get("item_id"), "price": price}
    else:
        # La oferta de descuento ya no está: limpiar la deduplicación
        # para que la próxima vez que aparezca vuelva a avisar.
        new_state["discount_alert"] = None

    # --- Precio objetivo (comportamiento original) ---
    target = False
    if qualifying:
        repeat = False
        if prev.get("qualifying"):
            same_item = (
                prev.get("item_id") is not None
                and prev.get("item_id") == result.get("item_id"))
            prev_price = prev.get("price")
            price_dropped = (
                isinstance(prev_price, (int, float))
                and price <= prev_price * (1 - REALERT_DROP))
            new_branches = sorted(
                set(result.get("branches") or [])
                - set(prev.get("branches") or []))
            if same_item and not price_dropped and not new_branches:
                repeat = True
            elif not same_item and prev.get("item_id") is None \
                    and not price_dropped:
                repeat = True
        if repeat:
            log(f"    [{source}] misma oferta ya avisada; sin alerta repetida")
        else:
            target = True

    tags = []
    if target:
        tags.append("Precio objetivo")
    if discount_line:
        tags.append(f"Descuento -{discount_drop:.0f}%")
    if historic_line:
        tags.append("Mínimo histórico")

    if not tags:
        log(f"    [{source}] en stock a ${price:,.0f}; sin alerta "
            f"(objetivo ${cfg['max_price']:,.0f}"
            + (f", normal ~${normal:,.0f}" if normal else "")
            + (f", mínimo ${new_state['min_price']:,.0f}"
               if new_state["min_price"] is not None else "")
            + ")")
        return new_state, None

    margin = (sell - price) if sell is not None else None
    hora = datetime.now(TZ_LOCAL).strftime("%d/%m %H:%M")
    lines = [
        f"🔔 ¡Stock! HS Cards — {STORE_LABELS[source]}",
        f"🏷️ {' + '.join(tags)}",
        f"📦 {product['name']}",
        f"💲 ${price:,.0f} MXN",
    ]
    if discount_line:
        lines.append(discount_line)
    if historic_line:
        lines.append(historic_line)
    if result.get("branches"):
        lines.append(f"🏬 Pickup: {', '.join(result['branches'])}")
    if margin is not None:
        lines.append(f"💰 Margen estimado: ~${margin:,.0f} por pieza "
                     f"(venta ~${sell:,.0f})")
    lines.append(f"🕐 {hora} (hora Mexicali)")
    if product.get("allow_preorder"):
        lines.append("🗓️ Puede ser preventa: confirma fecha de entrega "
                     "y vendedor antes de pagar")
    if source == "amazon":
        # Listados que parecen mexicanos a veces no envían a Mexicali
        # al pagar (verificado 17-dic-2026); el bot no puede verificar
        # envío sin la cuenta de Hugo.
        lines.append("⚠️ Verifica que envíe a Mexicali antes de pagar")
    if result.get("link"):
        lines.append(f"🔗 {result['link']}")
    # OJO: last_alert NO se marca aquí. Se marca en main() solo si
    # Telegram confirma el envío; si el envío falla, main() revierte
    # el estado de esta fuente para que la próxima corrida reintente.
    # (Bug 17-dic-2026: se marcaba antes de enviar y 8 alertas se
    # perdieron en silencio con las corridas en verde.)
    return new_state, {"text": "\n".join(lines),
                       "image": result.get("image")}


# ---------------------------------------------------------------------------
# Telegram
# ---------------------------------------------------------------------------


def send_telegram(text: str, dry_run: bool = False,
                  image: str | None = None) -> bool:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "")
    if dry_run:
        print("--- MENSAJE TELEGRAM (dry-run, no enviado) ---")
        if image:
            print(f"[foto: {image}]")
        print(text)
        print("--- fin del mensaje ---")
        return True
    if not token or not chat_id:
        log("ERROR: faltan TELEGRAM_BOT_TOKEN y/o TELEGRAM_CHAT_ID "
            "(configúralos como GitHub Secrets o en .env local).")
        return False
    if image:
        # Foto del producto con la alerta como caption: Hugo decide
        # en segundos sin abrir el link. Si Telegram rechaza la foto
        # (URL caída, formato), se cae al mensaje de texto normal.
        try:
            resp = requests.post(
                TELEGRAM_PHOTO_API.format(token=token),
                json={"chat_id": chat_id, "photo": image,
                      "caption": text[:1024]},
                timeout=20,
            )
            if resp.status_code == 200:
                log("    alerta con foto enviada a Telegram")
                return True
            log(f"WARN Telegram foto HTTP {resp.status_code}; "
                "se intenta como texto")
        except requests.RequestException as exc:
            log(f"WARN enviando foto a Telegram: {exc}; "
                "se intenta como texto")
    try:
        resp = requests.post(
            TELEGRAM_API.format(token=token),
            json={"chat_id": chat_id, "text": text,
                  "disable_web_page_preview": True},
            timeout=20,
        )
        if resp.status_code == 200:
            log("    alerta enviada a Telegram")
            return True
        log(f"ERROR Telegram HTTP {resp.status_code}: {resp.text[:300]}")
        return False
    except requests.RequestException as exc:
        log(f"ERROR enviando a Telegram: {exc}")
        return False


# ---------------------------------------------------------------------------
# Configuración y estado
# ---------------------------------------------------------------------------


def load_products(path: str) -> list:
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    products = data["products"]
    for p in products:
        # Compatibilidad con el formato v1 (urls/max_price a nivel producto).
        if "sources" not in p and "urls" in p:
            p["sources"] = {"walmart": {
                "urls": p["urls"], "max_price": p["max_price"],
                "rule": p.get("rule", "lte")}}
    return products


def load_state(path: str) -> dict:
    state = {"version": 2, "products": {}}
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as fh:
                raw = json.load(fh)
            if isinstance(raw, dict) and isinstance(raw.get("products"), dict):
                for key, entry in raw["products"].items():
                    if not isinstance(entry, dict):
                        continue
                    if "sources" in entry:  # formato v2
                        state["products"][key] = entry
                    else:  # formato v1: era solo Walmart
                        state["products"][key] = {"sources": {"walmart": entry}}
                return state
        except (json.JSONDecodeError, OSError) as exc:
            log(f"WARN: no se pudo leer {path} ({exc}); se usa estado vacío")
    return state


def save_state(path: str, state: dict) -> bool:
    old = ""
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            old = fh.read()
    new = json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    if new == old:
        return False
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(new)
    return True


EMPTY_SOURCE_STATE = {
    "in_stock": False, "qualifying": False, "price": None,
    "link": None, "item_id": None, "branches": [], "last_alert": None,
    "min_price": None, "min_date": None, "discount_alert": None,
}


def rotation_slot(now: float | None = None) -> int:
    """Grupo de rotación según la hora: cambia cada 5 minutos."""
    ts = time.time() if now is None else now
    return int(ts // 300) % ROTATION_GROUPS


def select_products(products: list, slot: int,
                    check_all: bool = False) -> list:
    """Prioritarios siempre; secundarios rotan entre corridas.

    Con el catálogo ampliado (~34 productos), revisar todo cada 5
    minutos martillaría Amazon (captcha) y alargaría la corrida. Los
    prioritarios (30th Celebration y los que más rotan) se revisan en
    cada corrida; cada secundario se revisa cada ~10 minutos.
    """
    if check_all:
        return list(products)
    selected = []
    for p in products:
        if p.get("priority"):
            selected.append(p)
        else:
            digest = hashlib.md5(p["key"].encode()).hexdigest()
            if int(digest, 16) % ROTATION_GROUPS == slot:
                selected.append(p)
    return selected


# ---------------------------------------------------------------------------
# Self-test (lógica con datos simulados, sin red)
# ---------------------------------------------------------------------------


def self_test() -> int:
    log("SELF-TEST: Walmart + Mercado Libre + Amazon + descuento/"
        "mínimo histórico/rotación (sin red)")

    # --- Walmart: estructura real __NEXT_DATA__ observada dic-2026 ---
    fixture = (
        "<html><head></head><body>"
        '<script id="__NEXT_DATA__" type="application/json" nonce="abc123">'
        + json.dumps({
            "props": {"pageProps": {"initialData": {"data": {"product": {
                "name": "Binder Collection 30th Celebration",
                "sellerName": None,
                "availabilityStatus": "IN_STOCK",
                "priceInfo": {"currentPrice": {"price": 553,
                                               "priceString": "$553.00"}},
                "pickupOption": {"availabilityStatus": "AVAILABLE"},
                "fulfillmentLabel": [{
                    "message": "Recoge en tienda, mañana en WM PLAZA SAN PEDRO",
                    "locationText": "WM PLAZA SAN PEDRO",
                    "fulfillmentMethod": "PICKUP",
                }],
                "secondaryOfferPrice": {"currentPrice": {"price": 900}},
            }}}}}
        })
        + "</script></body></html>"
    )
    result = parse_walmart_page(fixture)
    assert result["status"] == "in_stock" and result["price"] == 553, result
    assert result["branches"] == ["Plaza San Pedro"], result
    assert parse_walmart_page(fixture.replace('"IN_STOCK"', '"OUT_OF_STOCK"')
                              )["status"] == "out_of_stock"
    wall = ("<html><head><title>Verifica tu identidad</title></head><body>"
            "Mantén presionado el botón para confirmar que no eres un robot."
            "</body></html>")
    assert parse_walmart_page(wall)["status"] == "blocked"
    log("  Walmart parse/bloqueo OK")

    # --- Filtro de títulos ---
    bundle = {
        "key": "bundle", "name": "Booster Bundle 30th Celebration (EN)",
        "sell_price": 850, "normal_price": 950,
        "must_include": ["booster bundle"],
        "must_include_any": ["30th", "30 aniversario"],
    }
    assert title_matches(bundle, "Pokémon TCG 30th Celebration Booster Bundle Inglés")
    assert title_matches(bundle, "Booster Bundle 30 Aniversario Pokemon")
    assert not title_matches(bundle, "Booster Bundle 30th Celebration Español")
    assert not title_matches(bundle, "Booster Bundle Pitch Black Inglés")
    assert not title_matches(bundle, "Display Booster Bundle 30th Celebration")
    assert not title_matches(bundle, "Preventa Booster Bundle 30th Celebration")
    log("  filtro de títulos OK")

    # --- Mercado Libre: filtro de items de la API ---
    # El filtro devuelve la publicación válida MÁS BARATA en stock,
    # aunque pase el precio objetivo: decide() clasifica la alerta
    # (objetivo / descuento / mínimo histórico) con ese precio.
    ml_cfg = {"query": "pokemon 30th booster bundle", "max_price": 500}
    ml_items = [
        {"id": "MLM1", "title": "Pokemon 30th Celebration Booster Bundle Ingles",
         "price": 1450, "condition": "new", "currency_id": "MXN",
         "available_quantity": 3, "permalink": "https://ejemplo/1"},
        {"id": "MLM2", "title": "Pokemon 30th Celebration Booster Bundle Ingles",
         "price": 490, "condition": "new", "currency_id": "MXN",
         "available_quantity": 2, "permalink": "https://ejemplo/2"},
        {"id": "MLM3", "title": "Pokemon 30th Celebration Booster Bundle Español",
         "price": 300, "condition": "new", "currency_id": "MXN",
         "available_quantity": 5, "permalink": "https://ejemplo/3"},
        {"id": "MLM4", "title": "Pokemon 30th Celebration Booster Bundle Ingles",
         "price": 450, "condition": "new", "currency_id": "MXN",
         "available_quantity": 0, "permalink": "https://ejemplo/4"},
    ]
    best = filter_ml_items(bundle, ml_cfg, ml_items)
    assert best and best["item_id"] == "MLM2" and best["price"] == 490, best
    only_expensive = filter_ml_items(bundle, ml_cfg, ml_items[:1])
    assert only_expensive and only_expensive["price"] == 1450, only_expensive
    _, no_alert = decide(bundle, "mercadolibre", ml_cfg, only_expensive,
                         dict(EMPTY_SOURCE_STATE))
    assert no_alert is None, no_alert  # reventa cara: decide no alerta
    log("  Mercado Libre filtro OK (más barata válida; reventa cara no alerta)")

    # --- Amazon: parseo de búsqueda + filtro ---
    amazon_html = """
    <div role="listitem" data-asin="B0H783FY5Z" data-index="3"
         data-component-type="s-search-result" class="s-result-item">
      <h2><span>Pokémon 30TH Celebration Booster Bundle</span></h2>
      <span class="a-price"><span class="a-offscreen">$1,479.49</span></span>
      <div data-asin="B0OTROPROD"><span class="a-offscreen">$171.00</span></div>
    </div>
    <div role="listitem" data-asin="B0AAAAAAAA" data-index="4"
         data-component-type="s-search-result" class="s-result-item">
      <h2><span>Pokemon TCG 30th Celebration Booster Bundle Ingles Sellado</span></h2>
      <span class="a-price"><span class="a-offscreen">$499.00</span></span>
    </div>
    <div role="listitem" data-asin="B09S3XY35L" data-index="5"
         data-component-type="s-search-result" class="s-result-item">
      <h2><span>Rompecabezas Pokémon Clásico 1000 piezas</span></h2>
      <span class="a-price"><span class="a-offscreen">$118.00</span></span>
    </div>
    """
    results = parse_amazon_results(amazon_html)
    assert len(results) == 3, results
    best_amz = filter_amazon_results(bundle, {"max_price": 500}, results)
    assert best_amz and best_amz["item_id"] == "B0AAAAAAAA", best_amz
    assert best_amz["link"] == "https://www.amazon.com.mx/dp/B0AAAAAAAA"
    log("  Amazon parse/filtro OK")

    # --- decide(): precio objetivo, sin repetición, re-alerta por baja ---
    cfg = {"max_price": 500}
    res = {"status": "in_stock", "price": 490, "link": "https://ejemplo/2",
           "item_id": "MLM2", "branches": [], "detail": ""}
    state1, alert1 = decide(bundle, "mercadolibre", cfg, res,
                            dict(EMPTY_SOURCE_STATE))
    assert alert1 and "$490" in alert1["text"] and "Mercado Libre" in alert1["text"], alert1
    assert "Precio objetivo" in alert1["text"], alert1
    state2, alert2 = decide(bundle, "mercadolibre", cfg, res, state1)
    assert alert2 is None, alert2
    res_drop = {**res, "price": 460}
    _, alert3 = decide(bundle, "mercadolibre", cfg, res_drop, state2)
    assert alert3 and "$460" in alert3["text"], alert3
    res_new = {**res, "item_id": "MLM9", "link": "https://ejemplo/9"}
    _, alert4 = decide(bundle, "mercadolibre", cfg, res_new, state2)
    assert alert4, "publicación distinta debe re-alertar"
    blocked = {"status": "blocked", "price": None, "link": None,
               "item_id": None, "branches": [], "detail": ""}
    state5, alert5 = decide(bundle, "mercadolibre", cfg, blocked, state2)
    assert alert5 is None and state5 == state2
    expensive = {**res, "price": 1450, "item_id": "MLM1"}
    _, alert6 = decide(bundle, "mercadolibre", cfg, expensive,
                       dict(EMPTY_SOURCE_STATE))
    assert alert6 is None
    log("  decide() precio objetivo OK: alerta, dedupe, baja, bloqueo fail-safe")

    # --- Descuento: dispara arriba del objetivo; dedupe y re-alerta ---
    disc_product = {
        "key": "disc", "name": "Producto Descuento (EN)",
        "sell_price": 900, "normal_price": 1000, "must_include": ["x"],
    }
    dcfg = {"max_price": 500}

    def res_at(price, item="D1"):
        return {"status": "in_stock", "price": price,
                "link": "https://ejemplo/d", "item_id": item,
                "branches": [], "detail": ""}

    # Primera observación a precio normal: siembra mínimo, sin alerta.
    ds1, da1 = decide(disc_product, "amazon", dcfg, res_at(1000),
                      dict(EMPTY_SOURCE_STATE))
    assert da1 is None and ds1["min_price"] == 1000, (da1, ds1)
    # Baja a $800 (-20% vs normal, <= sell_price, arriba del objetivo
    # $500): alerta de descuento; también rompe el mínimo, así que va
    # UN solo mensaje combinado.
    ds2, da2 = decide(disc_product, "amazon", dcfg, res_at(800), ds1)
    assert da2 and "Descuento" in da2["text"] and "Mínimo histórico" in da2["text"], da2
    assert da2["text"].count("🔔") == 1, da2
    assert "https://ejemplo/d" in da2["text"], da2
    assert "Verifica que envíe a Mexicali" in da2["text"], da2  # alerta Amazon
    assert "Verifica que envíe a Mexicali" not in alert1["text"], alert1  # ML no
    # Dedupe: mismo artículo y precio no repite.
    ds3, da3 = decide(disc_product, "amazon", dcfg, res_at(800), ds2)
    assert da3 is None, da3
    # Baja otro 5% ($760 = $800 * 0.95): re-alerta.
    ds4, da4 = decide(disc_product, "amazon", dcfg, res_at(760), ds3)
    assert da4 and "Descuento" in da4["text"], da4
    # El precio vuelve a la normalidad: se limpia la deduplicación y
    # cuando baja otra vez, vuelve a avisar.
    ds5, da5 = decide(disc_product, "amazon", dcfg, res_at(1000), ds4)
    assert da5 is None and ds5["discount_alert"] is None, (da5, ds5)
    _, da6 = decide(disc_product, "amazon", dcfg, res_at(800), ds5)
    assert da6 and "Descuento" in da6["text"], da6
    log("  descuento OK: dispara, combinado, dedupe, re-alerta 5%, regreso")

    # --- Techo sell_price: "descuento" de reventa inflada no alerta ---
    inflated = {**disc_product, "normal_price": 2000}
    _, ia1 = decide(inflated, "mercadolibre", dcfg, res_at(1600, "I1"),
                    dict(EMPTY_SOURCE_STATE))
    assert ia1 is None, ia1  # -20% vs normal pero $1,600 > venta $900
    log("  techo sell_price OK: listado inflado que baja no alerta")

    # Piso de margen: descuento con margen flaco (<$80) no alerta.
    thin = {**disc_product, "sell_price": 850}
    thin_prev = {**EMPTY_SOURCE_STATE, "min_price": 700,
                 "min_date": "2026-12-01"}
    _, ta1 = decide(thin, "amazon", dcfg, res_at(800, "T1"), thin_prev)
    assert ta1 is None, ta1  # -20% vs normal pero margen de solo $50
    log("  piso de margen OK: descuento con margen flaco no alerta")

    # Preventa: solo productos pre-lanzamiento la aceptan en el título.
    ff = {"key": "ff", "name": "Flowing Fists Booster Bundle (EN)",
          "sell_price": 725, "normal_price": 700,
          "must_include": ["flowing fists", "booster bundle"],
          "allow_preorder": True}
    assert title_matches(
        ff, "Preventa Pokemon Mega Evolution Flowing Fists Booster Bundle Ingles")
    assert not title_matches(
        {k: v for k, v in ff.items() if k != "allow_preorder"},
        "Preventa Pokemon Mega Evolution Flowing Fists Booster Bundle Ingles")
    _, fa1 = decide(ff, "amazon", {"max_price": 589}, res_at(589, "FF1"),
                    dict(EMPTY_SOURCE_STATE))
    assert fa1 and "Precio objetivo" in fa1["text"] and "preventa" in fa1["text"], fa1
    log("  preventa OK: solo pre-lanzamientos, con aviso en la alerta")

    # --- Mínimo histórico aislado (sin descuento ni objetivo) ---
    hist_product = {**disc_product, "normal_price": 750}  # umbral desc. $637
    hs1, ha1 = decide(hist_product, "amazon", dcfg, res_at(700, "H1"),
                      dict(EMPTY_SOURCE_STATE))
    assert ha1 is None and hs1["min_price"] == 700, (ha1, hs1)  # siembra
    assert hs1["min_date"], hs1
    hs2, ha2 = decide(hist_product, "amazon", dcfg, res_at(650, "H1"), hs1)
    assert ha2 and "🏷️ Mínimo histórico" in ha2["text"], ha2
    assert "Descuento -" not in ha2["text"] and "Precio objetivo" not in ha2["text"], ha2
    assert "$700" in ha2["text"], ha2  # incluye el mínimo anterior
    hs3, ha3 = decide(hist_product, "amazon", dcfg, res_at(650, "H1"), hs2)
    assert ha3 is None, ha3  # mismo precio no rompe el mínimo
    hs4, ha4 = decide(hist_product, "amazon", dcfg, res_at(645, "H1"), hs3)
    assert ha4 is None and hs4["min_price"] == 645, (ha4, hs4)  # <2%: actualiza sin avisar
    # Sin stock no se observa precio ni se pierde el historial.
    oos = {"status": "out_of_stock", "price": 100, "link": None,
           "item_id": None, "branches": [], "detail": ""}
    hs5, ha5 = decide(hist_product, "amazon", dcfg, oos, hs4)
    assert ha5 is None and hs5["min_price"] == 645, (ha5, hs5)
    log("  mínimo histórico OK: siembra silenciosa, ruptura, dedupe, sin stock")

    # --- Compatibilidad: state.json viejo sin historial ---
    old_prev = {"in_stock": True, "qualifying": False, "price": 900,
                "link": "https://ejemplo/old", "item_id": "OLD1",
                "branches": [], "last_alert": None}
    os1, oa1 = decide(disc_product, "amazon", dcfg, res_at(800, "OLD1"),
                      old_prev)
    assert oa1 and "Descuento" in oa1["text"], oa1
    assert os1["min_price"] == 800 and os1["min_date"], os1
    # Producto sin normal_price (products.json viejo): no rompe, sin descuento.
    legacy = {"key": "legacy", "name": "Legacy (EN)", "sell_price": 850,
              "must_include": ["x"]}
    _, la1 = decide(legacy, "amazon", dcfg, res_at(800, "L1"),
                    dict(EMPTY_SOURCE_STATE))
    assert la1 is None, la1
    # load_state con formato viejo en disco.
    import tempfile
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False,
                                     encoding="utf-8") as fh:
        json.dump({"version": 2, "products": {"bundle": {"sources": {
            "amazon": old_prev}}}}, fh)
        tmp_state = fh.name
    try:
        loaded = load_state(tmp_state)
        assert loaded["products"]["bundle"]["sources"]["amazon"]["price"] == 900
    finally:
        os.unlink(tmp_state)
    log("  compatibilidad OK: estado viejo y producto sin normal_price")

    # --- Rotación de secundarios ---
    catalog = [{"key": f"p{i}", "priority": i < 3} for i in range(13)]
    slot0 = select_products(catalog, 0)
    slot1 = select_products(catalog, 1)
    keys0 = {p["key"] for p in slot0}
    keys1 = {p["key"] for p in slot1}
    assert {"p0", "p1", "p2"} <= keys0 and {"p0", "p1", "p2"} <= keys1
    assert keys0 | keys1 == {p["key"] for p in catalog}
    assert len(select_products(catalog, 0, check_all=True)) == 13
    log("  rotación OK: prioritarios siempre, secundarios se reparten")

    # --- Regla 'lt' ---
    assert price_qualifies(306, "lt", 306) is False
    assert price_qualifies(306, "lt", 305) is True
    assert price_qualifies(500, "lte", 500) is True
    log("  reglas de precio OK")

    log("SELF-TEST: todo correcto ✅")
    return 0


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="HS Cards: alertas de stock (Walmart, Mercado Libre, "
                    "Amazon México) por Telegram")
    parser.add_argument("--products", default=DEFAULT_PRODUCTS_FILE)
    parser.add_argument("--state", default=DEFAULT_STATE_FILE)
    parser.add_argument("--dry-run", action="store_true",
                        help="no envía a Telegram, solo imprime los mensajes")
    parser.add_argument("--self-test", action="store_true",
                        help="prueba la lógica con datos simulados (sin red)")
    parser.add_argument("--source", choices=["walmart", "mercadolibre", "amazon"],
                        help="revisar solo una fuente")
    parser.add_argument("--all", action="store_true",
                        help="revisar todo el catálogo sin rotación")
    args = parser.parse_args(argv)

    if args.self_test:
        return self_test()

    load_dotenv()
    all_products = load_products(args.products)
    products = select_products(all_products, rotation_slot(),
                               check_all=args.all)
    log(f"Catálogo: {len(all_products)} productos; esta corrida revisa "
        f"{len(products)} (prioritarios + rotación de secundarios)")
    state = load_state(args.state)
    ml_client = MercadoLibre()
    amazon_client = AmazonMX()

    # (texto, entry, source, prev_state, new_state): se guarda el
    # estado previo para revertirlo si Telegram rechaza el envío.
    alerts: list[tuple] = []
    for product in products:
        key = product["key"]
        log(f"[{key}] {product['name']}")
        entry = state["products"].setdefault(key, {"sources": {}})
        entry.setdefault("sources", {})
        for source, cfg in product.get("sources", {}).items():
            if args.source and source != args.source:
                continue
            if source not in STORE_LABELS:
                log(f"    fuente desconocida {source!r}; se salta")
                continue
            prev = entry["sources"].get(source, dict(EMPTY_SOURCE_STATE))
            try:
                if source == "walmart":
                    result = check_walmart(product, cfg)
                elif source == "mercadolibre":
                    result = check_mercadolibre(product, cfg, ml_client)
                else:
                    result = check_amazon(product, cfg, amazon_client)
                    time.sleep(1.5)  # espaciar búsquedas en Amazon
                new_state, alert = decide(product, source, cfg, result, prev)
            except Exception as exc:  # nunca tumbar la corrida por un producto
                log(f"    ERROR inesperado en [{key}/{source}]: {exc}")
                continue
            entry["sources"][source] = new_state
            if alert:
                alerts.append((alert, entry, source, prev, new_state))

    failed = 0
    if alerts:
        if not args.dry_run and not (
            os.environ.get("TELEGRAM_BOT_TOKEN")
            and os.environ.get("TELEGRAM_CHAT_ID")
        ):
            log("ERROR: hay alertas pero faltan los secrets de Telegram. "
                "No se marca ninguna como enviada; configura los secrets.")
            for _text, entry, source, prev, _new in alerts:
                entry["sources"][source] = prev
            save_state(args.state, state)
            return 2
        for alert, entry, source, prev, new_state in alerts:
            if send_telegram(alert["text"], dry_run=args.dry_run,
                             image=alert.get("image")):
                new_state["last_alert"] = datetime.now(
                    timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            else:
                # Telegram rechazó el envío: revertir el estado de
                # esta fuente para que la próxima corrida vuelva a
                # detectar la oferta y reintente, en vez de darla
                # por avisada en silencio.
                entry["sources"][source] = prev
                failed += 1
                log(f"    [{source}] envío falló; estado revertido, "
                    "se reintenta en la próxima corrida")
    else:
        log("Sin ofertas nuevas (objetivo/descuento/mínimo). Sin alertas.")

    changed = save_state(args.state, state)
    log(f"Estado guardado en {args.state} (cambió: {changed})")
    if failed:
        log(f"ERROR: {failed} alerta(s) no llegaron a Telegram. "
            "Revisa TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID y que le "
            "hayas dado /start al bot.")
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
