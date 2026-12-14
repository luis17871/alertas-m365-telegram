#!/usr/bin/env python3
"""Monitoreo de incidencias de Microsoft 365 y Azure con alertas a Telegram.

Fuentes (cada alerta se cataloga por CATEGORIA y SEVERIDAD):

1) Pagina oficial https://status.cloud.microsoft/ (scraping headless). Mantiene
   el estado actual de Microsoft 365 y Azure como maquina de estados:
   alerta al aparecer, recordatorio "EL INCIDENTE CONTINUA" cada RECORDAR_MIN
   minutos mientras siga, y "RESTABLECIDO" al resolverse.

2) RSS oficial de Azure Status  -> capta caidas publicas de Azure que la pagina
   agregada a veces no refleja.

3) RSS del Centro de mensajes/estado de Microsoft 365 (admin center).

4) (Opcional, se activa solo con credenciales) Microsoft Graph Service
   Communications API -> incidentes de TU tenant y avisos del Centro de
   mensajes / seguridad (p.ej. una brecha tipo Entra Connect Health). Requiere
   registrar una app en Entra con permisos de aplicacion ServiceHealth.Read.All
   y ServiceMessage.Read.All, y cargar GRAPH_TENANT_ID / GRAPH_CLIENT_ID /
   GRAPH_CLIENT_SECRET como secretos del repositorio. Sin esas variables, este
   bloque no se ejecuta.

6) Alertas de Service Health del tenant recibidas por correo (o365mc@microsoft.com
   / mspowerplatform@microsoft.com). Tina las lee del buzon de Luis y las sube a
   data/service-health-alerts.json; este script publica en Telegram las que aun
   no se hayan publicado (dedupe en state.json, clave id|estado|actualizacion).
   (Ademas: espejo publico del Service Health y sondeo directo de endpoints.)

Catalogacion:
- Categoria: 🔧 Servicio  |  🔐 Seguridad
- Severidad: 🔴 critica  |  🟡 media  |  🟢 restablecido  |  ℹ️ informativa

Reglas (pedidas por Luis): solo Microsoft 365 y Azure, tono formal, horas en
hora de Ecuador (UTC-5) etiquetadas, se envian todas las alertas criticas y
medias. Cada fuente de eventos (RSS/Graph) deduplica por id para no repetir.

Variables de entorno:
- TELEGRAM_BOT_TOKEN (secreto del repositorio)
- TELEGRAM_CHAT_ID (por defecto -5566320217, grupo "Alertas 365")
- TEST_POST=true: envia un mensaje de prueba sin tocar state.json
- RECORDAR_MIN: minutos entre recordatorios de incidente activo (def. 60)
- GRAPH_TENANT_ID / GRAPH_CLIENT_ID / GRAPH_CLIENT_SECRET: activan el bloque 4
"""

import hashlib
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import requests
from playwright.sync_api import sync_playwright

try:
    import feedparser
except Exception:  # noqa: BLE001
    feedparser = None

STATUS_URL = "https://status.cloud.microsoft/"
# RSS oficiales (verificados nov-2026). Se intentan en orden hasta que uno responda.
AZURE_RSS = [
    "https://rssfeed.azure.status.microsoft/en-us/status/feed/",
    "https://azure.status.microsoft/en-us/status/feed/",
    "https://azure.microsoft.com/en-us/status/feed/",
]
M365_RSS = [
    "https://status.cloud.microsoft/api/feed/mac",
]

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
# STATE_FILE permite guardar el estado fuera del repo (p. ej. en Linux con systemd).
STATE_FILE = os.environ.get("STATE_FILE") or os.path.join(BASE_DIR, "state.json")
SERVICE_HEALTH_FILE = os.path.join(BASE_DIR, "data", "service-health-alerts.json")
ECUADOR = ZoneInfo("America/Guayaquil")

TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "-5566320217")
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TEST_POST = os.environ.get("TEST_POST", "false").lower() == "true"
RECORDAR_MIN = int(os.environ.get("RECORDAR_MIN", "60"))
# Revision real cada ~30 min (pedido de Luis, 14/12/2026): el workflow de
# Actions despierta el script cada 5 min, pero las vueltas intermedias se
# omiten sin revisar nada. El margen de 25 min absorbe lo que tarda cada
# revision para que la siguiente caiga cerca de los 30 min, no a los 35.
REVISION_MIN_GAP_SEG = int(os.environ.get("REVISION_MIN_GAP_SEG", str(25 * 60)))

GRAPH_TENANT_ID = os.environ.get("GRAPH_TENANT_ID", "")
GRAPH_CLIENT_ID = os.environ.get("GRAPH_CLIENT_ID", "")
GRAPH_CLIENT_SECRET = os.environ.get("GRAPH_CLIENT_SECRET", "")

# Region de Azure de la empresa: solo se alerta lo que la afecta (o lo global).
AZURE_REGION = os.environ.get("AZURE_REGION", "eastus2")
_REGION_PROPIA = re.compile(r"east\s*us\s*2\b|eastus2|us\s*east\s*2\b", re.I)
_REGION_GLOBAL = re.compile(r"\bglobal(ly)?\b|all regions|multiple regions|several regions|"
                            r"worldwide|\bamericas\b|united states|\bus regions\b|north america", re.I)
_REGION_CUALQUIERA = re.compile(
    r"\b(?:east|west|central|north|south|southeast|northeast|west central|north central|"
    r"south central|east central)\s+(?:us|europe|asia|india|japan|australia|uk|canada|brazil|"
    r"france|germany|norway|switzerland|uae|korea|africa|china)\b|"
    r"\b(?:brazil|canada|uk|uae|japan|korea|qatar|israel|italy|poland|spain|sweden|mexico|"
    r"new zealand|indonesia|malaysia|chile|austria|belgium|denmark|australia|france|germany|"
    r"switzerland|norway|south africa|india|taiwan)\s+(?:south|central|east|west|north|southeast|"
    r"northeast|southwest)\b|\b[a-z]+(?:us|europe|asia)\d?\b(?<!status)", re.I)


def afecta_region(texto):
    """True si el texto afecta a East US 2, es global, o no nombra ninguna region."""
    t = texto or ""
    if _REGION_PROPIA.search(t) or _REGION_GLOBAL.search(t):
        return True
    return not _REGION_CUALQUIERA.search(t)


ACTIVE_STATUSES = ("interruption", "degradation", "incident")
SEEN_MAX = 300  # ids recordados para no repetir alertas de eventos (RSS/Graph)

# Deteccion de caidas por sondeo directo (estilo "down detector" propio):
# endpoints publicos de los servicios Microsoft que usa la empresa. Un endpoint
# cuenta como ARRIBA si responde cualquier codigo < 500 (incluye 401/403/redirect,
# que significan "esta vivo"); cuenta como CAIDO ante error de conexion, timeout
# o 5xx, confirmado con reintentos.
ENDPOINTS = [
    ("Entra ID / Login", "https://login.microsoftonline.com/", "m365"),
    ("Exchange Online", "https://outlook.office365.com/", "m365"),
    ("Microsoft Graph", "https://graph.microsoft.com/", "m365"),
    ("Teams", "https://teams.microsoft.com/", "m365"),
    ("Portal de Azure", "https://portal.azure.com/", "azure"),
    ("Azure Resource Manager", "https://management.azure.com/", "azure"),
]

MONTHS = {
    "January": 1, "February": 2, "March": 3, "April": 4, "May": 5, "June": 6,
    "July": 7, "August": 8, "September": 9, "October": 10, "November": 11,
    "December": 12,
}

STATUS_LABEL = {
    "degradation": "DEGRADACIÓN DEL SERVICIO",
    "interruption": "INTERRUPCIÓN DEL SERVICIO",
    "incident": "INCIDENCIA ACTIVA",
    "restored": "RESTABLECIDO",
    "ok": "SIN INCIDENTES",
    "info": "AVISO",
}
# 🔴 critica (interrupcion/incidencia), 🟡 media (degradacion),
# 🟢 restablecido/sin incidentes, ℹ️ informativa.
SEVERITY = {
    "degradation": ("🟡", "MEDIA"),
    "interruption": ("🔴", "CRÍTICA"),
    "incident": ("🔴", "CRÍTICA"),
    "restored": ("🟢", None),
    "ok": ("🟢", None),
    "info": ("ℹ️", "INFORMATIVA"),
}
CATEGORY_LABEL = {
    "servicio": "🔧 Servicio",
    "seguridad": "🔐 Seguridad",
}


def load_state():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (FileNotFoundError, json.JSONDecodeError):
        data = {}
    data.setdefault("seen", [])
    return data


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=2, ensure_ascii=False)
        fh.write("\n")


def clean(text):
    return re.sub(r"\s+", " ", text or "").strip()


def strip_html(text):
    text = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", text or "")
    return clean(re.sub(r"<[^>]+>", " ", text))


def now_ec():
    return datetime.now(ECUADOR).strftime("%H:%M")


def fetch_page_text(url, limit=700):
    """Lee la pagina publica del incidente y devuelve un resumen legible.

    Prefiere la meta-descripcion; si no, toma el texto visible del body.
    Best-effort: ante cualquier fallo devuelve cadena vacia (no rompe la alerta).
    """
    try:
        r = requests.get(url, timeout=20, headers={"User-Agent": "alertas-m365"})
        r.raise_for_status()
        html = r.text
        m = re.search(
            r'<meta[^>]+(?:name|property)=["\'](?:og:)?description["\'][^>]+content=["\']([^"\']+)',
            html, re.IGNORECASE,
        )
        if m and len(clean(m.group(1))) >= 40:
            return clean(m.group(1))[:limit]
        body = re.search(r"(?is)<body[^>]*>(.*)</body>", html)
        text = strip_html(body.group(1) if body else html)
        return text[:limit]
    except Exception as exc:  # noqa: BLE001
        print(f"No se pudo leer la pagina del incidente {url}: {exc}", flush=True)
        return ""


# --------------------------------------------------------------------------- #
# Fuente 1: scraping de la pagina oficial (maquina de estados)                 #
# --------------------------------------------------------------------------- #

def fetch_status_page():
    last_error = None
    for attempt in range(2):
        try:
            with sync_playwright() as p:
                browser = p.chromium.launch()
                page = browser.new_page()
                page.goto(STATUS_URL, timeout=60000)
                page.wait_for_selector("text=Service Health Status", timeout=60000)
                page.wait_for_timeout(5000)
                try:
                    btn = page.get_by_text("Show details", exact=False).first
                    if btn and btn.is_visible(timeout=5000):
                        btn.click(timeout=5000)
                        page.wait_for_timeout(3000)
                except Exception:
                    pass
                body = page.inner_text("body")
                browser.close()
                return body
        except Exception as exc:  # noqa: BLE001
            last_error = exc
            print(f"Intento {attempt + 1} fallido: {exc}", flush=True)
    raise RuntimeError(f"No se pudo leer la pagina oficial: {last_error}")


def section(body, start, ends):
    i = body.find(start)
    if i < 0:
        return ""
    j = len(body)
    for marker in ends:
        k = body.find(marker, i + len(start))
        if 0 < k < j:
            j = k
    return body[i:j]


def parse_utc_times(text):
    found = []
    pattern = re.compile(
        r"(?:(January|February|March|April|May|June|July|August|September|"
        r"October|November|December)\s+(\d{1,2}),\s+(\d{4})\s+)?"
        r"(\d{1,2}):(\d{2})\s*(AM|PM)?\s*UTC",
        re.IGNORECASE,
    )
    for m in pattern.finditer(text):
        month_name, day, year, hour, minute, ampm = m.groups()
        hour = int(hour)
        minute = int(minute)
        if ampm:
            ampm = ampm.upper()
            if ampm == "PM" and hour != 12:
                hour += 12
            if ampm == "AM" and hour == 12:
                hour = 0
        now = datetime.now(timezone.utc)
        year = int(year) if year else now.year
        month = MONTHS.get((month_name or "").capitalize(), now.month)
        day = int(day) if day else now.day
        try:
            found.append(datetime(year, month, day, hour, minute, tzinfo=timezone.utc))
        except ValueError:
            continue
    return found


def to_ecuador(dt_utc):
    return dt_utc.astimezone(ECUADOR).strftime("%H:%M")


def find_next_update(text):
    m = re.search(r"[Nn]ext update[^.]{0,120}?(\d{1,2}:\d{2}\s*(?:AM|PM)?\s*UTC)", text)
    if not m:
        m = re.search(r"[Uu]pdate by[^.]{0,120}?(\d{1,2}:\d{2}\s*(?:AM|PM)?\s*UTC)", text)
    if not m:
        return None
    times = parse_utc_times(m.group(0))
    return to_ecuador(times[0]) if times else None


def detect_status(text):
    if "Service interruption" in text:
        return "interruption"
    if "Service degradation" in text:
        return "degradation"
    return "ok"


def extract_title(text, status):
    if status == "ok":
        return ""
    m = re.search(r"Users may (?:be unable to|be experiencing|experience)[^.]*", text)
    if not m:
        return ""
    title = clean(m.group(0))
    if "Service Health" in title or "RSS" in title:
        return ""
    return title


def parse_service(body, service):
    if service == "m365":
        text = section(
            body,
            "Microsoft 365 (Business or Enterprise)",
            ["Microsoft Azure", "Power Platform Admin Center"],
        )
    else:
        text = section(body, "Microsoft Azure", ["Power Platform Admin Center"])
    text = clean(text)
    status = detect_status(text)
    title = extract_title(text, status)
    times = parse_utc_times(text)
    last_update = to_ecuador(times[0]) if times else None
    next_update = find_next_update(text)
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return {
        "status": status,
        "title": title,
        "last_update_ec": last_update,
        "next_update_ec": next_update,
        "details_hash": digest,
        "excerpt": clean(text[:600]),
    }


def compose(service, effective_status, info, prev, reminder=False, category="servicio"):
    name = "MICROSOFT 365" if service == "m365" else "MICROSOFT AZURE"
    icon, severity = SEVERITY[effective_status]
    if reminder and severity:
        headline = f"{icon} EL INCIDENTE CONTINÚA — {name} — {STATUS_LABEL[effective_status]}"
    elif severity:
        headline = f"{icon} ALERTA {severity} — {name} — {STATUS_LABEL[effective_status]}"
    else:
        headline = f"{icon} {STATUS_LABEL[effective_status]} — {name}"
    lines = [
        headline,
        f"🏷 Categoría: {CATEGORY_LABEL[category]}",
        f"🕐 Hora Ecuador: {now_ec()} (UTC-5)",
    ]
    lines.append(f"📋 Corresponde a: {info['title'] or 'revise el detalle en la página oficial.'}")
    if info.get("excerpt"):
        lines.append(f"📝 De qué se trata: {info['excerpt'][:600]}")
    if info["last_update_ec"]:
        lines.append(f"🕔 Última actualización oficial: {info['last_update_ec']} hora Ecuador (UTC-5)")
    else:
        lines.append("🕔 Última actualización oficial: ver detalle en la página oficial.")
    nxt = info["next_update_ec"]
    lines.append(f"⏭ Próxima actualización prevista: {nxt + ' hora Ecuador (UTC-5)' if nxt else 'no indicada'}")
    lines.append("🔗 Fuente: https://status.cloud.microsoft/")
    return "\n".join(lines)


def decide(info, prev, now_epoch):
    baseline = "details_hash" not in prev
    status_changed = info["status"] != prev.get("status")
    title_changed = info["title"] != prev.get("title", "")
    active = info["status"] in ACTIVE_STATUSES
    if baseline and not status_changed and not title_changed:
        return "base", info["status"], False
    if status_changed or title_changed:
        effective = info["status"]
        if prev.get("status") in ACTIVE_STATUSES and info["status"] == "ok":
            effective = "restored"
        return "send", effective, False
    if active:
        last = prev.get("last_alert_epoch", 0)
        if now_epoch - last >= RECORDAR_MIN * 60:
            return "send", info["status"], True
    return "none", info["status"], False


# --------------------------------------------------------------------------- #
# Fuentes 2 y 3: feeds RSS                                                     #
# --------------------------------------------------------------------------- #

def classify_event(title, summary):
    """Devuelve (severidad, categoria) a partir del texto de un item de feed."""
    t = f"{title} {summary}".lower()
    category = "seguridad" if any(k in t for k in (
        "security", "breach", "vulnerab", "advisory", "compromis", "exposed", "exploit",
    )) else "servicio"
    if any(k in t for k in ("resolved", "mitigated", "post incident", "pir ", "recovered",
                            "has been restored", "restored", "healthy")):
        return "restored", category
    if any(k in t for k in ("interruption", "unavailable", "outage", " down", "not able",
                            "unable to", "failure", "failing", "error rate")):
        return "interruption", category
    if any(k in t for k in ("degrad", "latency", "intermittent", "slow", "delays", "impacted",
                            "investigating", "experiencing")):
        return "degradation", category
    return "info", category


def fetch_feed(urls):
    """Primer feed de la lista que responda; devuelve objeto feedparser o None."""
    if feedparser is None:
        print("feedparser no disponible; se omiten los feeds RSS.", flush=True)
        return None
    # Navegadores reales reciben el feed; un User-Agent tipo navegador evita
    # respuestas vacias o HTML de algunos CDN de Microsoft.
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
        "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, */*",
    }
    for url in urls:
        try:
            resp = requests.get(url, timeout=30, headers=headers)
            status = resp.status_code
            ctype = resp.headers.get("content-type", "")
            parsed = feedparser.parse(resp.content)
            feed_title = parsed.feed.get("title", "") if getattr(parsed, "feed", None) else ""
            print(
                f"Feed {url}: HTTP {status}, {len(resp.content)} bytes, "
                f"ctype={ctype!r}, version={getattr(parsed, 'version', '')!r}, "
                f"bozo={getattr(parsed, 'bozo', '')}, entradas={len(parsed.entries)}, "
                f"title={feed_title!r}",
                flush=True,
            )
            resp.raise_for_status()
            if parsed.entries:
                return parsed
            # Feed valido pero vacio (sin incidente activo): no probar mas URLs.
            if feed_title or getattr(parsed, "version", ""):
                return None
        except Exception as exc:  # noqa: BLE001
            print(f"Feed fallido {url}: {exc}", flush=True)
    return None


def entry_id(entry):
    raw = entry.get("id") or entry.get("guid") or entry.get("link") or entry.get("title", "")
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def entry_time_ec(entry):
    tm = entry.get("published_parsed") or entry.get("updated_parsed")
    if not tm:
        return None
    dt = datetime(*tm[:6], tzinfo=timezone.utc)
    return dt.astimezone(ECUADOR).strftime("%Y-%m-%d %H:%M")


def compose_feed(name, severity, category, title, summary, link, when_ec):
    icon, sev = SEVERITY[severity]
    if sev:
        headline = f"{icon} ALERTA {sev} — {name} — {STATUS_LABEL[severity]}"
    else:
        headline = f"{icon} {STATUS_LABEL[severity]} — {name}"
    lines = [
        headline,
        f"🏷 Categoría: {CATEGORY_LABEL[category]}",
        f"🕐 Hora Ecuador: {now_ec()} (UTC-5)",
        f"📋 {clean(title)}",
    ]
    if summary:
        lines.append(f"📝 De qué se trata: {clean(summary)[:700]}")
    else:
        lines.append("📝 De qué se trata: ver el detalle en la fuente.")
    if when_ec:
        lines.append(f"🕔 Publicado: {when_ec} hora Ecuador (UTC-5)")
    lines.append(f"🔗 Fuente: {link}")
    return "\n".join(lines)


def process_feed(urls, name, state, send, filtro=None):
    parsed = fetch_feed(urls)
    if not parsed:
        return
    seen = state["seen"]
    # Procesa de mas antiguo a mas nuevo para respetar el orden cronologico.
    for entry in reversed(parsed.entries[:30]):
        eid = entry_id(entry)
        if eid in seen:
            continue
        title = entry.get("title", "")
        summary = strip_html(entry.get("summary", "") or entry.get("description", ""))
        link = entry.get("link", "") or urls[0]
        # Si la descripcion del feed viene corta, lee la pagina del incidente.
        if len(summary) < 80 and link.startswith("http"):
            page_text = fetch_page_text(link)
            if len(page_text) > len(summary):
                summary = page_text
        if filtro and not filtro(f"{title} {summary}"):
            print(f"{name} [feed]: fuera de la region {AZURE_REGION}, se omite: {clean(title)[:100]}")
            seen.append(eid)
            continue
        severity, category = classify_event(title, summary)
        when_ec = entry_time_ec(entry)
        msg = compose_feed(name, severity, category, title, summary, link, when_ec)
        print(f"{name} [feed]: nuevo item, publicando. ({severity}/{category})")
        send(msg)
        seen.append(eid)
    # Limita el tamano del historial de ids.
    if len(seen) > SEEN_MAX:
        del seen[:-SEEN_MAX]


# --------------------------------------------------------------------------- #
# Fuente 4 (opcional): Microsoft Graph Service Communications API              #
# --------------------------------------------------------------------------- #

def graph_enabled():
    return bool(GRAPH_TENANT_ID and GRAPH_CLIENT_ID and GRAPH_CLIENT_SECRET)


def graph_token():
    url = f"https://login.microsoftonline.com/{GRAPH_TENANT_ID}/oauth2/v2.0/token"
    data = {
        "client_id": GRAPH_CLIENT_ID,
        "client_secret": GRAPH_CLIENT_SECRET,
        "scope": "https://graph.microsoft.com/.default",
        "grant_type": "client_credentials",
    }
    r = requests.post(url, data=data, timeout=30)
    r.raise_for_status()
    return r.json()["access_token"]


def check_endpoint(url):
    """Devuelve (arriba, detalle). Reintenta hasta 3 veces antes de declarar caida."""
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    }
    detail = ""
    for attempt in range(3):
        try:
            r = requests.get(url, timeout=15, headers=headers, allow_redirects=True)
            if r.status_code < 500:
                return True, f"HTTP {r.status_code}"
            detail = f"HTTP {r.status_code}"
        except Exception as exc:  # noqa: BLE001
            detail = type(exc).__name__
        if attempt < 2:
            time.sleep(2)
    return False, detail or "sin respuesta"


def compose_down(name, url, grp, effective, detail, reminder):
    svc = "MICROSOFT 365" if grp == "m365" else "MICROSOFT AZURE"
    if effective == "restored":
        head = f"🟢 RESTABLECIDO — {svc} — {name}"
    else:
        label = "EL SERVICIO SIGUE CAÍDO" if reminder else "CAÍDA DETECTADA"
        head = f"🔴 {label} — {svc} — {name}"
    lines = [
        head,
        "🏷 Categoría: 🔧 Servicio (detección por sondeo)",
        f"🕐 Hora Ecuador: {now_ec()} (UTC-5)",
        f"📋 Endpoint: {url}",
        f"📝 Resultado del sondeo: {detail}",
        "🔗 Verifica: https://status.cloud.microsoft/",
    ]
    return "\n".join(lines)


def process_endpoints(state, send, now_epoch):
    """Sondea los endpoints y alerta en la transicion arriba->caido y caido->arriba.

    Mantiene el estado por endpoint (maquina de estados) y reenvia "sigue caido"
    cada RECORDAR_MIN minutos mientras persista. Devuelve True si cambio el estado.
    """
    eps = state.setdefault("endpoints", {})
    changed = False
    for name, url, grp in ENDPOINTS:
        up, detail = check_endpoint(url)
        cur = "up" if up else "down"
        prev = eps.get(name, {})
        prev_status = prev.get("status")
        print(f"endpoint {name}: {cur} ({detail})", flush=True)

        send_now = False
        effective = None
        reminder = False
        if prev_status is None:  # primera vez
            if cur == "down":
                send_now, effective = True, "down"
        elif cur != prev_status:
            send_now = True
            effective = "restored" if cur == "up" else "down"
        elif cur == "down":
            if now_epoch - prev.get("last_alert_epoch", 0) >= RECORDAR_MIN * 60:
                send_now, effective, reminder = True, "down", True

        if send_now:
            send(compose_down(name, url, grp, effective, detail, reminder))
            eps[name] = {"status": cur, "last_alert_epoch": now_epoch}
            changed = True
        elif prev_status != cur:
            eps[name] = {**prev, "status": cur}
            changed = True
    return changed


def _graph_get_all(url, headers):
    items = []
    while url:
        r = requests.get(url, headers=headers, timeout=30)
        r.raise_for_status()
        d = r.json()
        items.extend(d.get("value", []))
        url = d.get("@odata.nextLink")
    return items


GRAPH_STATUS_ES = {
    "investigating": "Investigando", "serviceDegradation": "Degradación del servicio",
    "serviceInterruption": "Interrupción del servicio", "restoringService": "Restaurando el servicio",
    "extendedRecovery": "Recuperación extendida", "verifyingService": "Verificando el servicio",
    "serviceRestored": "Servicio restablecido", "postIncidentReviewPublished": "Revisión post-incidente publicada",
    "falsePositive": "Falso positivo", "mitigated": "Mitigado", "resolved": "Resuelto",
}


def _graph_issue(item):
    posts = item.get("posts") or []
    ultimo = ""
    if posts:
        desc = (posts[-1].get("description") or {}).get("content", "")
        ultimo = clean(re.sub(r"<[^>]+>", " ", desc))
    inicio = item.get("startDateTime") or ""
    return {"titulo": clean(item.get("title", "")), "servicio": item.get("service", ""),
            "estado": item.get("status", ""), "tipo": item.get("classification", ""),
            "impacto": clean(item.get("impactDescription", "")), "ultimo": ultimo[:700],
            "inicio": inicio[:16].replace("T", " ") + " UTC" if inicio else ""}


def compose_graph(iid, e, evento):
    estado = GRAPH_STATUS_ES.get(e.get("estado"), e.get("estado"))
    tipo = "Incidente" if e.get("tipo") == "incident" else "Aviso"
    if evento == "resuelta":
        lines = [f"🟢 RESTABLECIDO — MICROSOFT 365 (TENANT) — {iid}"]
    else:
        severity = ("interruption" if e.get("estado") == "serviceInterruption" or e.get("tipo") == "incident"
                    else "degradation")
        icon, sev = SEVERITY[severity]
        pre = "ACTUALIZACIÓN" if evento == "cambio" else f"ALERTA {sev}"
        lines = [f"{icon} {pre} — MICROSOFT 365 (TENANT) — {tipo.upper()}"]
    lines += [f"🕐 Hora Ecuador: {now_ec()} (UTC-5)",
              f"🆔 {iid} — {e.get('titulo', '')}",
              f"🧩 Servicio: {e.get('servicio', '')} | Tipo: {tipo}"
              + ("" if evento == "resuelta" else f" | Estado: {estado}")]
    if evento != "resuelta":
        if e.get("impacto"):
            lines.append(f"📝 Impacto: {e['impacto'][:500]}")
        if e.get("ultimo"):
            lines.append(f"📰 Última actualización de Microsoft: {e['ultimo'][:600]}")
        if e.get("inicio"):
            lines.append(f"🕔 Inicio: {_inicio_ec(e['inicio'])} hora Ecuador (UTC-5)")
    lines.append(f"🔗 https://admin.microsoft.com/#/servicehealth/:/alerts/{iid}")
    return "\n".join(lines)


def process_graph(state, send):
    """Incidencias del Service Health de TU tenant (Graph).

    Devuelve True si se consulto con exito (asi se omite el espejo publico).
    Alerta incidencias nuevas, cambios de estado y resoluciones. La primera vez
    manda un solo resumen. Requiere permiso de aplicacion ServiceHealth.Read.All.
    """
    if not graph_enabled():
        return False
    try:
        token = graph_token()
        headers = {"Authorization": f"Bearer {token}"}
        items = _graph_get_all(
            "https://graph.microsoft.com/v1.0/admin/serviceAnnouncement/issues"
            "?$filter=isResolved eq false", headers)
    except Exception as exc:  # noqa: BLE001
        print(f"Graph no disponible ({exc}); se usa el espejo publico.", flush=True)
        return False
    actual = {it["id"]: _graph_issue(it) for it in items if it.get("id") and not it.get("isResolved")}
    print(f"Graph: {len(actual)} incidencias activas en el tenant.", flush=True)
    previo = state.get("graph_issues")
    if previo is None:
        if actual:
            lineas = [f"📊 ESTADO ACTUAL — MICROSOFT 365 (TENANT) — {len(actual)} incidencias activas",
                      f"🕐 Hora Ecuador: {now_ec()} (UTC-5)"]
            for iid, e in sorted(actual.items(), key=lambda x: x[1]["inicio"], reverse=True):
                lineas.append(f"• {iid} — {e['titulo']} ({e['servicio']}, "
                              f"{GRAPH_STATUS_ES.get(e['estado'], e['estado'])})")
            send("\n".join(lineas)[:4000])
        state["graph_issues"] = actual
        return True
    for iid, e in sorted(actual.items(), key=lambda x: x[1]["inicio"]):
        if iid not in previo:
            print(f"Graph: nueva incidencia {iid}, publicando.")
            send(compose_graph(iid, e, "nueva"))
        elif previo[iid].get("estado") != e["estado"]:
            print(f"Graph: {iid} cambio de estado, publicando.")
            send(compose_graph(iid, e, "cambio"))
    for iid, e in previo.items():
        if iid not in actual:
            print(f"Graph: {iid} resuelta, publicando.")
            send(compose_graph(iid, e, "resuelta"))
    state["graph_issues"] = actual
    return True


# --------------------------------------------------------------------------- #
# Fuente 6: alertas de Service Health subidas por correo (data/*.json)         #
# --------------------------------------------------------------------------- #

# Estado declarado en el JSON -> severidad interna (icono/etiqueta existentes).
SERVICE_HEALTH_SEVERITY = {
    "investigando": "degradation",
    "degradado": "degradation",
    "interrupcion": "interruption",
    "restablecido": "restored",
    "informativo": "info",
}
SERVICE_HEALTH_LABEL = {
    "investigando": "INVESTIGANDO",
    "degradado": "DEGRADACIÓN DEL SERVICIO",
    "interrupcion": "INTERRUPCIÓN DEL SERVICIO",
    "restablecido": "RESTABLECIDO",
    "informativo": "AVISO",
}


def parse_iso_ec(value):
    """ISO 8601 UTC (p. ej. 2026-12-13T18:33:00Z) -> 'YYYY-MM-DD HH:MM' Ecuador."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(ECUADOR).strftime("%Y-%m-%d %H:%M")


def compose_service_health(alert):
    status = str(alert.get("status", "informativo")).lower()
    severity = SERVICE_HEALTH_SEVERITY.get(status, "info")
    icon, sev = SEVERITY[severity]
    label = SERVICE_HEALTH_LABEL.get(status, "AVISO")
    service = clean(alert.get("service", "Microsoft 365")) or "Microsoft 365"
    if sev:
        headline = f"{icon} ALERTA {sev} — {service.upper()} — {label}"
    else:
        headline = f"{icon} {label} — {service.upper()}"
    lines = [
        headline,
        f"🏷 Categoría: {CATEGORY_LABEL['servicio']}",
        f"🕐 Hora Ecuador: {now_ec()} (UTC-5)",
    ]
    if alert.get("id"):
        lines.append(f"🆔 Incidente: {clean(alert['id'])}")
    if alert.get("title"):
        lines.append(f"📋 {clean(alert['title'])}")
    if alert.get("impact"):
        lines.append(f"📝 De qué se trata: {clean(alert['impact'])[:700]}")
    started = parse_iso_ec(alert.get("started_at_utc"))
    if started:
        lines.append(f"🕔 Inicio: {started} hora Ecuador (UTC-5)")
    updated = parse_iso_ec(alert.get("updated_at_utc"))
    if updated:
        lines.append(f"🕔 Última actualización: {updated} hora Ecuador (UTC-5)")
    if alert.get("source"):
        lines.append(f"✉️ Fuente: correo de Service Health ({clean(alert['source'])})")
    lines.append("🔗 Estado oficial: https://status.cloud.microsoft/")
    return "\n".join(lines)


def process_service_health_alerts(state, send):
    """Publica las alertas de data/service-health-alerts.json no publicadas.

    Dedupe persistente en state["service_health_published"] con clave
    id|status|updated_at_utc: una actualizacion nueva del mismo incidente
    (otro estado u otra hora) se publica; la misma alerta repetida, no.
    Devuelve True si publico algo (para guardar state.json).
    """
    # La ejecucion de Actions vigila ~55 min con un solo checkout en HEAD
    # desprendido (detached HEAD): ahi "git pull" no funciona y una alerta
    # subida al JSON durante esa ventana no se veria hasta la siguiente
    # ejecucion. Por eso se trae la rama main del remoto y se lee el JSON
    # directo de origin/main, sin tocar el checkout. Cualquier error (sin
    # red, sin git, sin remoto) se silencia y se sigue con el archivo local.
    data = None
    try:
        subprocess.run(
            ["git", "fetch", "--quiet", "origin", "main"],
            cwd=BASE_DIR, timeout=30,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            check=False,
        )
        shown = subprocess.run(
            ["git", "show", "origin/main:data/service-health-alerts.json"],
            cwd=BASE_DIR, timeout=30,
            capture_output=True, text=True,
            check=False,
        )
        if shown.returncode == 0 and shown.stdout.strip():
            data = json.loads(shown.stdout)
    except Exception:  # noqa: BLE001
        data = None
    if data is None:
        try:
            with open(SERVICE_HEALTH_FILE, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except FileNotFoundError:
            return False
        except (json.JSONDecodeError, OSError) as exc:
            print(f"service-health-alerts.json ilegible, se omite: {exc}", flush=True)
            return False
    alerts = data.get("alerts", []) if isinstance(data, dict) else []
    published = state.setdefault("service_health_published", [])
    changed = False
    # De mas antigua a mas nueva para respetar el orden cronologico.
    for alert in sorted(alerts, key=lambda a: str(a.get("updated_at_utc", ""))):
        if not isinstance(alert, dict) or not alert.get("id"):
            continue
        key = "|".join([
            str(alert["id"]).strip(),
            str(alert.get("status", "")).strip().lower(),
            str(alert.get("updated_at_utc", "")).strip(),
        ])
        if key in published:
            continue
        print(f"Service Health [correo]: alerta {key} nueva, publicando.")
        send(compose_service_health(alert))
        published.append(key)
        changed = True
    if len(published) > SEEN_MAX:
        del published[:-SEEN_MAX]
        changed = True
    return changed


# --------------------------------------------------------------------------- #
# Telegram                                                                     #
# --------------------------------------------------------------------------- #

# --------------------------------------------------------------------------- #
# Espejo publico del Service Health (Microsoft Graph de otro tenant)  #
# --------------------------------------------------------------------------- #
# Earlham College publica cada pocos minutos el Service Health de su tenant
# (Graph Service Communications API) con los mismos IDs del Admin Center
# (EX..., SP..., TM..., OD...). Trae incidencias que la pagina publica de
# Microsoft no muestra. Solo cubre lo que afecta a ese tenant.
PUBLIC_MIRROR_URL = "https://status.earlham.edu/ms/"

_CARD_RE = re.compile(
    r'<div class="card (\w+)">\s*<div class="title">(.*?)</div>(.*?)(?=<div class="card |</main>)', re.S)
_ISSUE_RE = re.compile(
    r"<li><strong>([A-Z]{2,4}\d{5,9})</strong>\s*—\s*(.*?)\s*<em>\((.*?)\)</em>(?:<br/><small>(.*?)</small>)?</li>",
    re.S)


def fetch_public_mirror():
    """Devuelve {id: {titulo, detalle, inicio, servicios[], color}} o None si falla."""
    try:
        resp = requests.get(PUBLIC_MIRROR_URL, timeout=30, headers={"User-Agent": "alertas-m365"})
        resp.raise_for_status()
    except Exception as exc:  # noqa: BLE001
        print(f"Espejo publico no disponible: {exc}", flush=True)
        return None
    cards = _CARD_RE.findall(resp.text)
    if len(cards) < 5:  # pagina rara o cambiada: no concluir nada
        print(f"Espejo publico: formato inesperado ({len(cards)} servicios).", flush=True)
        return None
    issues = {}
    for color, title, body in cards:
        servicio = clean(strip_html(title).lstrip("🟢🟡🔴 "))
        for iid, titulo, inicio, detalle in _ISSUE_RE.findall(body):
            e = issues.setdefault(iid, {"titulo": clean(strip_html(titulo)),
                                        "detalle": clean(strip_html(detalle or "")),
                                        "inicio": inicio.strip(), "servicios": [], "color": color})
            if servicio not in e["servicios"]:
                e["servicios"].append(servicio)
            if color == "red":
                e["color"] = "red"
    print(f"Espejo publico: {len(cards)} servicios, {len(issues)} incidencias activas.", flush=True)
    return issues


def _inicio_ec(texto):
    try:
        dt = datetime.strptime(texto.replace(" UTC", ""), "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
        return dt.astimezone(ECUADOR).strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return texto


def compose_mirror(iid, e, resuelta=False):
    servicios = ", ".join(e.get("servicios", []))
    if resuelta:
        lines = [f"🟢 RESTABLECIDO — MICROSOFT 365 — {iid}",
                 f"🕐 Hora Ecuador: {now_ec()} (UTC-5)",
                 f"📋 {e.get('titulo', '')}",
                 f"🧩 Servicio: {servicios}",
                 "✅ La incidencia ya no figura como activa en el Service Health."]
    else:
        severity = "interruption" if e.get("color") == "red" else "degradation"
        icon, sev = SEVERITY[severity]
        lines = [f"{icon} ALERTA {sev} — MICROSOFT 365 — {STATUS_LABEL[severity]}",
                 f"🏷 Categoría: {CATEGORY_LABEL['servicio']}",
                 f"🕐 Hora Ecuador: {now_ec()} (UTC-5)",
                 f"🆔 {iid} — {e['titulo']}",
                 f"🧩 Servicio: {servicios}"]
        if e.get("detalle") and e["detalle"] != e["titulo"]:
            lines.append(f"📝 De qué se trata: {e['detalle'][:700]}")
        lines.append(f"🕔 Inicio: {_inicio_ec(e['inicio'])} hora Ecuador (UTC-5)")
        lines.append(f"🔎 Detalle en el Admin Center: Estado del servicio > buscar {iid}")
    lines.append(f"🔗 Fuente: {PUBLIC_MIRROR_URL} (espejo publico del Service Health de Microsoft)")
    return "\n".join(lines)


def process_public_mirror(state, send):
    """Alerta incidencias nuevas y avisa cuando se resuelven. Devuelve True si cambio el estado."""
    actual = fetch_public_mirror()
    if actual is None:
        return False
    previo = state.get("espejo_m365")
    if previo is None:
        # Primera vez: un resumen de lo activo, sin inundar el grupo.
        if actual:
            lineas = [f"📊 ESTADO ACTUAL — MICROSOFT 365 ({len(actual)} incidencias activas)",
                      f"🕐 Hora Ecuador: {now_ec()} (UTC-5)"]
            for iid, e in sorted(actual.items(), key=lambda x: x[1]["inicio"], reverse=True):
                lineas.append(f"• {iid} — {e['titulo']} ({', '.join(e['servicios'])})")
            lineas.append(f"🔗 Fuente: {PUBLIC_MIRROR_URL}")
            send("\n".join(lineas)[:4000])
        state["espejo_m365"] = actual
        return True
    cambio = False
    for iid, e in sorted(actual.items(), key=lambda x: x[1]["inicio"]):
        if iid not in previo:
            print(f"Espejo publico: nueva incidencia {iid}, publicando.")
            send(compose_mirror(iid, e))
            cambio = True
    for iid, e in previo.items():
        if iid not in actual:
            print(f"Espejo publico: {iid} resuelta, publicando.")
            send(compose_mirror(iid, e, resuelta=True))
            cambio = True
    if cambio or actual != previo:
        state["espejo_m365"] = actual
        return True
    return False


def send_telegram(text):
    if not TELEGRAM_BOT_TOKEN:
        print("ERROR: falta el secreto TELEGRAM_BOT_TOKEN en el repositorio.", file=sys.stderr)
        sys.exit(1)
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    try:
        resp = requests.post(url, json={"chat_id": TELEGRAM_CHAT_ID, "text": text}, timeout=30)
        resp.raise_for_status()
    except requests.HTTPError:
        # No exponer la URL (contiene el token) en los logs publicos de Actions.
        raise RuntimeError(f"Telegram respondió HTTP {resp.status_code} al enviar el mensaje.")
    data = resp.json()
    if not data.get("ok"):
        raise RuntimeError(f"Telegram devolvió error: {data.get('description', data)}")
    print(f"Mensaje enviado a Telegram (message_id {data['result']['message_id']}).")
    return data


# --------------------------------------------------------------------------- #
# Main                                                                         #
# --------------------------------------------------------------------------- #

def revision_debida(state, now_epoch):
    """True si ya toca revisar: pasaron ~30 min desde la ultima revision."""
    try:
        last = int(state.get("last_check_epoch") or 0)
    except (TypeError, ValueError):
        last = 0
    return now_epoch - last >= REVISION_MIN_GAP_SEG


def main():
    state = load_state()

    if TEST_POST:
        send_telegram(
            "🔧 PRUEBA DEL MONITOREO — MICROSOFT 365 / AZURE\n"
            f"🕐 Hora Ecuador: {now_ec()} (UTC-5)\n"
            "Mensaje de prueba del monitoreo automático (GitHub Actions). "
            "Fuentes: página oficial, RSS de Azure Status, RSS de M365 admin "
            "center, espejo publico del Service Health (IDs del Admin Center)" + (" y Microsoft Graph (tenant)" if graph_enabled() else "") + ". "
            "Las alertas reales llegan solo cuando hay una novedad, con el detalle "
            "de qué se trata y el enlace a la fuente."
        )
        # Muestra el formato real de una alerta. Si hay un incidente publicado
        # en Azure, usa ese; si no, envia un SIMULACRO claramente etiquetado.
        parsed = fetch_feed(AZURE_RSS)
        if parsed and parsed.entries:
            e = parsed.entries[0]
            title = e.get("title", "")
            summary = strip_html(e.get("summary", "") or e.get("description", ""))
            link = e.get("link", "") or AZURE_RSS[0]
            if len(summary) < 80 and link.startswith("http"):
                pt = fetch_page_text(link)
                if len(pt) > len(summary):
                    summary = pt
            sev, cat = classify_event(title, summary)
            sample = compose_feed("MICROSOFT AZURE (EJEMPLO)", sev, cat, title, summary, link, entry_time_ec(e))
            send_telegram("🔎 Ejemplo con el último incidente publicado en Azure Status:\n\n" + sample)
        else:
            demo_title = "Virtual Machines - East US 2 - Degradación del servicio (SIMULACRO)"
            demo_summary = (
                "A partir de las 16:40 UTC, un subconjunto de clientes puede experimentar "
                "latencia y fallos intermitentes al conectarse a Virtual Machines y Storage "
                "en la región East US 2. La causa probable es un dispositivo de red; los "
                "ingenieros están redirigiendo el tráfico. Próxima actualización en 60 min."
            )
            sev, cat = classify_event(demo_title, demo_summary)
            sample = compose_feed(
                "MICROSOFT AZURE (SIMULACRO)", sev, cat, demo_title, demo_summary,
                "https://status.cloud.microsoft/", entry_time_ec({}) or None,
            )
            send_telegram(
                "🧪 SIMULACRO — así se ve una alerta real (no es un incidente real):\n\n" + sample
            )
        print("Prueba enviada. state.json no se modificó.")
        return 0

    now_epoch0 = int(datetime.now(timezone.utc).timestamp())
    if not revision_debida(state, now_epoch0):
        print("Revision omitida: aun no pasan ~30 min desde la anterior.")
        return 0
    state["last_check_epoch"] = now_epoch0
    changed = True

    # Fuente 1: pagina oficial (maquina de estados). No es fatal si falla.
    try:
        body = fetch_status_page()
        now_epoch = int(datetime.now(timezone.utc).timestamp())
        for service in ("m365", "azure"):
            info = parse_service(body, service)
            if (service == "azure" and info["status"] in ACTIVE_STATUSES
                    and not afecta_region(f"{info.get('title', '')} {info.get('excerpt', '')}")):
                print(f"azure: incidente fuera de la region {AZURE_REGION}, se ignora.")
                info["status"] = "ok"
            prev = state.get(service, {})
            action, effective, reminder = decide(info, prev, now_epoch)
            if action == "base":
                print(f"{service}: base inicial establecida, sin publicar.")
                state[service] = {**prev, **info}
                changed = True
                continue
            if action == "send":
                msg = compose(service, effective, info, prev, reminder=reminder, category="servicio")
                print(f"{service}: {'recordatorio' if reminder else 'novedad'} detectada, publicando.")
                send_telegram(msg)
                stored = {**prev, **info}
                stored["status"] = info["status"]
                stored["last_alert_epoch"] = now_epoch
                if effective == "restored":
                    stored["title"] = ""
                state[service] = stored
                changed = True
            else:
                print(f"{service}: sin novedad.")
                merged = {**prev, **info}
                merged["status"] = info["status"]
                if merged != prev:
                    state[service] = merged
                    changed = True
    except Exception as exc:  # noqa: BLE001
        print(f"Fuente pagina oficial fallida (se continua con los feeds): {exc}", flush=True)

    before = len(state["seen"])

    # Fuentes 2 y 3: feeds RSS.
    process_feed(AZURE_RSS, "MICROSOFT AZURE", state, send_telegram, filtro=afecta_region)
    process_feed(M365_RSS, "MICROSOFT 365", state, send_telegram)

    # Fuente 4: Graph (solo si hay credenciales).
    graph_ok = False
    try:
        prev_graph = json.dumps(state.get("graph_issues"), sort_keys=True)
        graph_ok = process_graph(state, send_telegram)
        if json.dumps(state.get("graph_issues"), sort_keys=True) != prev_graph:
            changed = True
    except Exception as exc:  # noqa: BLE001
        print(f"Fuente Graph fallida: {exc}", flush=True)

    # Espejo publico del Service Health. Solo si Graph no esta
    # disponible (con Graph ya se tienen las incidencias del propio tenant).
    if graph_ok:
        # Mantiene el espejo al dia en silencio, para no enviar ruido si Graph falla luego.
        espejo = fetch_public_mirror()
        if espejo is not None and espejo != state.get("espejo_m365"):
            state["espejo_m365"] = espejo
            changed = True
    else:
        try:
            if process_public_mirror(state, send_telegram):
                changed = True
        except Exception as exc:  # noqa: BLE001
            print(f"Fuente espejo publico fallida: {exc}", flush=True)

    # Fuente 5: deteccion de caidas por sondeo directo de endpoints.
    now_epoch2 = int(datetime.now(timezone.utc).timestamp())
    if process_endpoints(state, send_telegram, now_epoch2):
        changed = True

    # Fuente 6: alertas de Service Health subidas por correo (JSON en el repo).
    try:
        if process_service_health_alerts(state, send_telegram):
            changed = True
    except Exception as exc:  # noqa: BLE001
        print(f"Fuente Service Health (correo) fallida: {exc}", flush=True)

    if len(state["seen"]) != before:
        changed = True

    if changed:
        save_state(state)
        print("state.json actualizado.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
