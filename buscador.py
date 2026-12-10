"""
Bot de alertas de vuelos baratos Buenos Aires -> Nordeste de Brasil.

Fuentes (cada una se puede apagar en config.json -> "fuentes"):
  1. Google Flights (librería faster-flights): precios en vivo. Busca tramos de
     solo ida y de solo vuelta por día y los combina. Es la fuente principal.
  2. Aviasales / Travelpayouts Data API: precios en caché (lo que buscaron
     otros usuarios en las últimas 48 h). Gratis con cuenta de afiliado.
     Necesita el secret TRAVELPAYOUTS_TOKEN (y opcional TRAVELPAYOUTS_MARKER).
  3. RSS de promociones-aereas.com.ar: promos de bancos, ventas flash y
     paquetes que Google Flights no muestra.
  4. Ignav (opcional): antes de avisar una oferta de Google, la verifica como
     ida y vuelta real. 1.000 consultas gratis; el bot usa muy pocas.
     Necesita el secret IGNAV_API_KEY.

Regla de vacaciones: el viaje tiene que entrar entre el viernes a la noche
previo a un "lunes de inicio" y el domingo anterior a volver a trabajar.

Avisos (Telegram y/o WhatsApp):
  ✈️ ofertas bajo umbral · 📉 nuevo mínimo por destino · 🏷️ promos del RSS
  📊 resumen diario con tendencia · ⚠️ errores de fuentes

Uso:
  python buscador.py                 # corrida normal
  python buscador.py --dry-run       # busca e imprime, no manda ni guarda estado
  python buscador.py --test          # solo manda un mensaje de prueba
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

BASE = Path(__file__).parent
CONFIG_PATH = BASE / "config.json"
STATE_PATH = BASE / "state.json"

ARG = timezone(timedelta(hours=-3))   # hora de Buenos Aires (y del Nordeste)
DIAS = ["lun", "mar", "mié", "jue", "vie", "sáb", "dom"]
UA = "Mozilla/5.0 (bot-vuelos-brasil; +https://github.com)"


# ---------------------------------------------------------------------------
# Modelo
# ---------------------------------------------------------------------------

@dataclass
class Tramo:
    origen: str
    destino: str
    salida: datetime          # hora local
    llegada: datetime
    precio_usd: int           # por persona
    aerolineas: list[str]
    escalas: int

    @property
    def directo(self) -> bool:
        return self.escalas == 0

    @property
    def duracion_min(self) -> int:
        return int((self.llegada - self.salida).total_seconds() // 60)


@dataclass
class Ventana:
    lunes: date
    desde: datetime           # viernes previo a la hora configurada
    hasta: datetime           # domingo anterior a volver a trabajar, 23:59

    @property
    def etiqueta(self) -> str:
        return f"vacaciones {self.lunes:%d/%m}–{self.hasta:%d/%m}"

    @property
    def dias_max(self) -> int:
        return (self.hasta.date() - self.desde.date()).days


@dataclass
class Oferta:
    fuente: str               # "Google Flights" | "Aviasales"
    destino: str
    precio_pp: int
    directo: bool
    ida: Tramo
    vuelta: Tramo | None      # Aviasales no siempre trae el detalle de la vuelta
    vuelta_salida: datetime
    vuelta_llegada: datetime | None
    ventana: Ventana | None = None
    link: str = ""
    verificacion: str = ""
    extra: dict = field(default_factory=dict)

    @property
    def dias_viaje(self) -> int:
        return (self.vuelta_salida.date() - self.ida.salida.date()).days

    @property
    def clave(self) -> str:
        return (f"{self.fuente}|{self.destino}|{self.ida.origen}|{self.ida.salida:%Y-%m-%d}|"
                f"{self.vuelta_salida:%Y-%m-%d}")


def ventana_preferida(salida: datetime) -> str | None:
    wd, h = salida.weekday(), salida.hour
    if (wd == 4 and h >= 21) or (wd == 5 and h < 6):
        return "⭐ sale viernes noche"
    if (wd == 5 and h >= 21) or (wd == 6 and h < 6):
        return "⭐ sale sábado noche"
    return None


def armar_ventanas(cfg: dict) -> list[Ventana]:
    v = cfg["vacaciones"]
    out = []
    for s in v["lunes_de_inicio_posibles"]:
        lunes = date.fromisoformat(s)
        viernes = lunes - timedelta(days=3)
        domingo = lunes + timedelta(days=v["dias_corridos"] - 1)
        out.append(Ventana(
            lunes=lunes,
            desde=datetime(viernes.year, viernes.month, viernes.day, v["salida_viernes_desde_hora"]),
            hasta=datetime(domingo.year, domingo.month, domingo.day, 23, 59),
        ))
    return out


def ventana_que_entra(salida_ida: datetime, salida_vuelta: datetime,
                      llegada_vuelta: datetime | None, ventanas: list[Ventana],
                      min_dias: int) -> Ventana | None:
    """Devuelve la ventana de vacaciones en la que entra el viaje, o None."""
    if (salida_vuelta.date() - salida_ida.date()).days < min_dias:
        return None
    fin = llegada_vuelta or (salida_vuelta + timedelta(hours=8))   # si no sabemos, asumimos 8 h
    candidatas = [w for w in ventanas if w.desde <= salida_ida and fin <= w.hasta]
    # Si entra en más de una (viaje corto), la que menos días de vacaciones desperdicia
    return min(candidatas, key=lambda w: (salida_ida - w.desde), default=None)


def umbral(o: Oferta, cfg: dict) -> int:
    return (cfg["umbral_usd_por_persona_directo"] if o.directo
            else cfg["umbral_usd_por_persona_con_escala"])


# ---------------------------------------------------------------------------
# Fuente 1: Google Flights
# ---------------------------------------------------------------------------

class Bloqueado(Exception):
    pass


def _dt(sd) -> datetime:
    # Google a veces manda la hora como [5] (5:00), [5, 30] o [None, 30] (00:30)
    y, m, d = sd.date
    t = list(sd.time or [])
    hh = t[0] if len(t) > 0 and t[0] is not None else 0
    mm = t[1] if len(t) > 1 and t[1] is not None else 0
    return datetime(y, m, d, hh, mm)


def buscar_tramos(origen: str, destino: str, dia: date, cfg: dict) -> list[Tramo]:
    from fast_flights import FlightQuery, Passengers, create_query, get_flights

    q = create_query(
        flights=[FlightQuery(date=dia.isoformat(), from_airport=origen, to_airport=destino)],
        trip="one-way", passengers=Passengers(adults=1), currency="USD", language="es",
        max_stops=cfg["max_escalas"],
    )
    resultado = get_flights(q)
    diag = getattr(resultado, "diagnostics", None)
    if diag is not None and diag.status in ("blocked", "http_error"):
        raise Bloqueado(f"{origen}->{destino} {dia}: {diag.status} {diag.http_status}")

    tramos = []
    for f in resultado:
        if not f.flights or not f.price:
            continue
        p, u = f.flights[0], f.flights[-1]
        t = Tramo(origen=p.from_airport.code or origen, destino=u.to_airport.code or destino,
                  salida=_dt(p.departure), llegada=_dt(u.arrival), precio_usd=int(f.price),
                  aerolineas=list(f.airlines), escalas=len(f.flights) - 1)
        if t.escalas <= cfg["max_escalas"] and t.duracion_min <= cfg["max_horas_por_tramo"] * 60:
            tramos.append(t)
    return tramos


def buscar_con_reintento(origen: str, destino: str, dia: date, cfg: dict, intentos: int = 3):
    for i in range(intentos):
        try:
            return buscar_tramos(origen, destino, dia, cfg)
        except ValueError:
            if i == intentos - 1:
                raise
            time.sleep(3 * (i + 1))
    return []


def rango(desde: date, hasta: date):
    d = desde
    while d <= hasta:
        yield d
        d += timedelta(days=1)


def mejores_por_dia(tramos: list[Tramo]) -> dict[date, list[Tramo]]:
    """Por día: el más barato, el más barato en horario ⭐ y el directo más barato."""
    por_dia: dict[date, list[Tramo]] = {}
    for t in tramos:
        por_dia.setdefault(t.salida.date(), []).append(t)
    out = {}
    for d, ts in por_dia.items():
        ts.sort(key=lambda t: t.precio_usd)
        elegidos = [ts[0]]
        for extra in ([t for t in ts if ventana_preferida(t.salida)][:1] +
                      [t for t in ts if t.directo][:1]):
            if extra not in elegidos:
                elegidos.append(extra)
        out[d] = elegidos
    return out


def link_google(o: Oferta, pasajeros: int) -> str:
    from fast_flights import FlightQuery, Passengers, create_query
    q = create_query(
        flights=[
            FlightQuery(date=o.ida.salida.date().isoformat(), from_airport=o.ida.origen, to_airport=o.ida.destino),
            FlightQuery(date=o.vuelta.salida.date().isoformat(), from_airport=o.vuelta.origen, to_airport=o.vuelta.destino),
        ],
        trip="round-trip", passengers=Passengers(adults=pasajeros), currency="USD", language="es",
    )
    return q.url()


def fuente_google(cfg: dict, ventanas: list[Ventana], stats: dict) -> list[Oferta]:
    hoy = date.today()
    min_dias = cfg["vacaciones"]["min_dias_de_viaje"]
    ida_desde = max(min(w.desde for w in ventanas).date(), hoy + timedelta(days=1))
    ida_hasta = max(w.hasta for w in ventanas).date() - timedelta(days=min_dias)
    vta_desde = ida_desde + timedelta(days=min_dias)
    vta_hasta = max(w.hasta for w in ventanas).date()
    if ida_desde > ida_hasta:
        print("Google: las ventanas de vacaciones ya pasaron.")
        return []

    ofertas: list[Oferta] = []
    for destino in cfg["destinos"]:
        idas, vueltas = [], []
        for origen in cfg["origenes"]:
            for lista, a, b, d0, d1 in ((idas, origen, destino, ida_desde, ida_hasta),
                                        (vueltas, destino, origen, vta_desde, vta_hasta)):
                for d in rango(d0, d1):
                    stats["busquedas"] += 1
                    try:
                        lista += buscar_con_reintento(a, b, d, cfg)
                    except Bloqueado as e:
                        stats["bloqueos"] += 1
                        print("BLOQUEADO", e)
                    except Exception as e:
                        stats["errores"] += 1
                        print("ERROR", a, b, d, type(e).__name__, e)
                    time.sleep(cfg["pausa_entre_busquedas_seg"])

        n = 0
        bi, bv = mejores_por_dia(idas), mejores_por_dia(vueltas)
        for ts_ida in bi.values():
            for ts_vta in bv.values():
                for a in ts_ida:
                    for b in ts_vta:
                        if b.salida <= a.llegada:
                            continue
                        w = ventana_que_entra(a.salida, b.salida, b.llegada, ventanas, min_dias)
                        if not w:
                            continue
                        o = Oferta(fuente="Google Flights", destino=destino,
                                   precio_pp=a.precio_usd + b.precio_usd,
                                   directo=a.directo and b.directo, ida=a, vuelta=b,
                                   vuelta_salida=b.salida, vuelta_llegada=b.llegada, ventana=w)
                        ofertas.append(o)
                        n += 1
        print(f"Google {destino}: {len(idas)} idas, {len(vueltas)} vueltas, {n} combinaciones válidas")
    return ofertas


# ---------------------------------------------------------------------------
# Fuente 2: Aviasales / Travelpayouts (precios en caché, gratis)
# ---------------------------------------------------------------------------

def _get_json(url: str, headers: dict | None = None, timeout: int = 30):
    req = urllib.request.Request(url, headers={"User-Agent": UA, **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def _iso(s: str) -> datetime:
    # "2027-02-20T05:30:00-03:00" -> datetime local sin tz (Brasil NE y BA son UTC-3)
    d = datetime.fromisoformat(s.replace("Z", "+00:00"))
    if d.tzinfo:
        d = d.astimezone(ARG).replace(tzinfo=None)
    return d


def fuente_aviasales(cfg: dict, ventanas: list[Ventana], stats: dict) -> list[Oferta]:
    token = os.environ.get("TRAVELPAYOUTS_TOKEN")
    if not token:
        print("Aviasales: sin TRAVELPAYOUTS_TOKEN, se saltea.")
        stats["fuentes"]["Aviasales"] = "sin configurar"
        return []
    marker = os.environ.get("TRAVELPAYOUTS_MARKER", "")
    min_dias = cfg["vacaciones"]["min_dias_de_viaje"]
    meses = sorted({w.desde.strftime("%Y-%m") for w in ventanas} | {w.hasta.strftime("%Y-%m") for w in ventanas})
    pares = [(a, b) for a in meses for b in meses if a <= b]

    ofertas, errores = [], 0
    for destino in cfg["destinos"]:
        for mes_ida, mes_vta in pares:
            params = {
                "origin": cfg.get("aviasales_origen", "BUE"), "destination": destino,
                "departure_at": mes_ida, "return_at": mes_vta, "one_way": "false",
                "sorting": "price", "direct": "false", "currency": "usd", "limit": 1000,
                "market": cfg.get("aviasales_market", "ar"), "token": token,
            }
            url = "https://api.travelpayouts.com/aviasales/v3/prices_for_dates?" + urllib.parse.urlencode(params)
            try:
                data = _get_json(url).get("data", [])
            except Exception as e:
                errores += 1
                print("ERROR Aviasales", destino, mes_ida, mes_vta, type(e).__name__, e)
                continue
            for it in data:
                if destino not in (it.get("destination"), it.get("destination_airport")):
                    continue
                try:
                    ida_sal = _iso(it["departure_at"])
                    vta_sal = _iso(it["return_at"])
                    dur_back = it.get("duration_back")
                    vta_lleg = vta_sal + timedelta(minutes=dur_back) if dur_back else None
                    w = ventana_que_entra(ida_sal, vta_sal, vta_lleg, ventanas, min_dias)
                    if not w:
                        continue
                    dur_to = it.get("duration_to") or 0
                    ida = Tramo(origen=it.get("origin_airport") or it.get("origin", "BUE"),
                                destino=it.get("destination_airport") or destino,
                                salida=ida_sal, llegada=ida_sal + timedelta(minutes=dur_to),
                                precio_usd=int(it["price"]), aerolineas=[it.get("airline", "?")],
                                escalas=int(it.get("transfers", 0)))
                    link = it.get("link", "")
                    if link:
                        link = "https://www.aviasales.com" + link
                        if marker:
                            link += ("&" if "?" in link else "?") + f"marker={marker}"
                    ofertas.append(Oferta(
                        fuente="Aviasales", destino=destino, precio_pp=int(it["price"]),
                        directo=int(it.get("transfers", 0)) == 0 and int(it.get("return_transfers", 0)) == 0,
                        ida=ida, vuelta=None, vuelta_salida=vta_sal, vuelta_llegada=vta_lleg,
                        ventana=w, link=link,
                        extra={"escalas_vuelta": int(it.get("return_transfers", 0))}))
                except (KeyError, ValueError, TypeError):
                    continue
            time.sleep(0.5)
    stats["fuentes"]["Aviasales"] = "con errores" if errores else "ok"
    print(f"Aviasales: {len(ofertas)} combinaciones válidas en caché")
    return ofertas


# ---------------------------------------------------------------------------
# Fuente 3: RSS de promos
# ---------------------------------------------------------------------------

def _normalizar(s: str) -> str:
    s = unicodedata.normalize("NFKD", s.lower())
    return "".join(c for c in s if not unicodedata.combining(c))


def fuente_promos(cfg: dict, estado: dict, stats: dict) -> list[dict]:
    vistas = set(estado.setdefault("promos_vistas", []))
    palabras = [_normalizar(p) for p in cfg["promos_palabras"]]
    limite = datetime.now(timezone.utc) - timedelta(hours=cfg["promos_max_horas_antiguedad"])
    nuevas, ok = [], True
    for url in cfg["promos_rss"]:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=30) as r:
                raiz = ET.fromstring(r.read())
        except Exception as e:
            ok = False
            print("ERROR RSS", url, type(e).__name__, e)
            continue
        for item in raiz.iter("item"):
            titulo = (item.findtext("title") or "").strip()
            link = (item.findtext("link") or "").strip()
            desc = re.sub(r"<[^>]+>", " ", item.findtext("description") or "")
            cats = " ".join(c.text or "" for c in item.findall("category"))
            if not link or link in vistas:
                continue
            try:
                pub = parsedate_to_datetime(item.findtext("pubDate") or "")
                if pub.tzinfo is None:
                    pub = pub.replace(tzinfo=timezone.utc)
            except (TypeError, ValueError):
                pub = datetime.now(timezone.utc)
            if pub < limite:
                continue
            texto = _normalizar(f"{titulo} {desc} {cats}")
            if any(p in texto for p in palabras):
                nuevas.append({"titulo": titulo, "link": link, "fecha": pub})
    stats["fuentes"]["Promos RSS"] = "ok" if ok else "sin respuesta"
    print(f"Promos RSS: {len(nuevas)} nuevas que mencionan Brasil")
    return nuevas


# ---------------------------------------------------------------------------
# Fuente 4: verificación con Ignav (opcional)
# ---------------------------------------------------------------------------

def estado_ignav(cfg: dict) -> str:
    """Dice si Ignav va a poder verificar y lo deja en el log y en el resumen."""
    if not cfg.get("fuentes", {}).get("ignav_verificacion", True):
        print("Ignav: desactivado en config.json, se saltea.")
        return "desactivado"
    if not os.environ.get("IGNAV_API_KEY"):
        print("Ignav: sin IGNAV_API_KEY, se saltea.")
        return "sin configurar"
    print("Ignav: listo (solo verifica ofertas de Google que pasen el umbral).")
    return "listo, sin ofertas para verificar"


def verificar_ignav(o: Oferta, cfg: dict) -> str:
    key = os.environ.get("IGNAV_API_KEY")
    if not key or o.vuelta is None:
        return ""
    body = json.dumps({
        "origin": o.ida.origen, "destination": o.ida.destino,
        "departure_date": o.ida.salida.date().isoformat(),
        "return_date": o.vuelta.salida.date().isoformat(),
        "adults": 1, "max_stops": cfg["max_escalas"],
    }).encode()
    req = urllib.request.Request("https://ignav.com/api/fares/round-trip", data=body,
                                 headers={"X-Api-Key": key, "Content-Type": "application/json",
                                          "User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            data = json.loads(r.read().decode())
    except Exception as e:
        print("ERROR Ignav", type(e).__name__, e)
        return ""
    precios = [(it.get("price") or {}) for it in data.get("itineraries", [])]
    precios = [(p.get("amount"), p.get("currency", "")) for p in precios if p.get("amount")]
    if not precios:
        return "Ignav: no encontró ese ida y vuelta (verificá a mano)"
    monto, moneda = min(precios, key=lambda x: x[0])
    return f"Ignav (ida y vuelta real): {moneda} {monto:,.0f} por persona".replace(",", ".")


# ---------------------------------------------------------------------------
# Notificaciones: Telegram y/o WhatsApp
# ---------------------------------------------------------------------------

def _telegram(texto: str) -> None:
    token, chat_id = os.environ["TELEGRAM_BOT_TOKEN"], os.environ["TELEGRAM_CHAT_ID"]
    # Telegram corta en 4096 caracteres: partimos por bloques
    for trozo in _partir(texto, 3900):
        data = urllib.parse.urlencode({"chat_id": chat_id, "text": trozo, "parse_mode": "HTML",
                                       "disable_web_page_preview": "true"}).encode()
        req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=data)
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                if r.status != 200:
                    raise RuntimeError(f"Telegram respondió {r.status}")
        except urllib.error.HTTPError as e:
            detalle = e.read().decode(errors="replace")
            if e.code in (401, 404):
                raise RuntimeError("Telegram rechazó el TOKEN: revisá TELEGRAM_BOT_TOKEN.")
            if e.code == 400 and "chat not found" in detalle:
                raise RuntimeError("Telegram no encuentra el chat: revisá TELEGRAM_CHAT_ID.")
            raise RuntimeError(f"Error de Telegram {e.code}: {detalle}")


def _html_a_whatsapp(texto: str) -> str:
    t = re.sub(r'<a href="([^"]+)">([^<]+)</a>', lambda m: f"{m.group(2)}: {html.unescape(m.group(1))}", texto)
    t = re.sub(r"</?b>", "*", t)
    t = re.sub(r"</?i>", "_", t)
    t = re.sub(r"<[^>]+>", "", t)
    return html.unescape(t)


def _partir(texto: str, maximo: int) -> list[str]:
    trozos, actual = [], ""
    for bloque in texto.split("\n\n"):
        if actual and len(actual) + len(bloque) + 2 > maximo:
            trozos.append(actual)
            actual = bloque
        else:
            actual = f"{actual}\n\n{bloque}" if actual else bloque
    if actual:
        trozos.append(actual)
    return trozos


def _whatsapp(texto: str) -> None:
    phone, apikey = os.environ["WHATSAPP_PHONE"], os.environ["CALLMEBOT_APIKEY"]
    trozos = _partir(_html_a_whatsapp(texto), 1000)
    for i, trozo in enumerate(trozos):
        url = "https://api.callmebot.com/whatsapp.php?" + urllib.parse.urlencode(
            {"phone": phone, "text": trozo, "apikey": apikey})
        with urllib.request.urlopen(url, timeout=60) as r:
            cuerpo = r.read().decode(errors="replace")
            if r.status != 200 or "apikey is invalid" in cuerpo.lower():
                raise RuntimeError(f"CallMeBot respondió {r.status}: {cuerpo[:300]}")
        if i < len(trozos) - 1:
            time.sleep(5)


def notificar(texto: str, dry_run: bool = False) -> None:
    if dry_run:
        print("\n----- MENSAJE (dry-run) -----\n" + texto + "\n-----------------------------\n")
        return
    canales = []
    if os.environ.get("TELEGRAM_BOT_TOKEN") and os.environ.get("TELEGRAM_CHAT_ID"):
        canales.append(("Telegram", _telegram))
    if os.environ.get("WHATSAPP_PHONE") and os.environ.get("CALLMEBOT_APIKEY"):
        canales.append(("WhatsApp", _whatsapp))
    if not canales:
        sys.exit("No hay ningún canal configurado (Telegram y/o WhatsApp).")
    fallos = 0
    for nombre, enviar in canales:
        try:
            enviar(texto)
            print(f"Mensaje enviado por {nombre}")
        except Exception as e:
            fallos += 1
            print(f"FALLÓ el envío por {nombre}: {e}")
    if fallos == len(canales):
        sys.exit("No se pudo mandar el mensaje por ningún canal.")


# ---------------------------------------------------------------------------
# Formato de mensajes
# ---------------------------------------------------------------------------

def fmt_tramo(t: Tramo) -> str:
    tipo = "directo" if t.directo else f"{t.escalas} escala"
    return (f"{DIAS[t.salida.weekday()]} {t.salida:%d/%m %H:%M} {t.origen}→{t.destino} "
            f"({', '.join(t.aerolineas)}, {tipo}, {t.duracion_min // 60}h{t.duracion_min % 60:02d})")


def fmt_oferta(o: Oferta, cfg: dict) -> str:
    n = cfg["pasajeros"]
    nombre = cfg["destinos"].get(o.destino, o.destino)
    estrella = ventana_preferida(o.ida.salida)
    lineas = [f"<b>{html.escape(nombre)}</b> — <b>US${o.precio_pp}</b> por persona "
              f"(US${o.precio_pp * n} los {n})" + (f"  {estrella}" if estrella else "")]
    lineas.append(f"Ida: {html.escape(fmt_tramo(o.ida))}")
    if o.vuelta is not None:
        lineas.append(f"Vuelta: {html.escape(fmt_tramo(o.vuelta))}")
    else:
        esc = o.extra.get("escalas_vuelta", 0)
        lineas.append(f"Vuelta: {DIAS[o.vuelta_salida.weekday()]} {o.vuelta_salida:%d/%m %H:%M} "
                      f"({'directo' if esc == 0 else f'{esc} escala'})")
    if o.ventana:
        lineas.append(f"🗓️ {o.dias_viaje} de {o.ventana.dias_max} días · {o.ventana.etiqueta}")
    if o.verificacion:
        lineas.append(f"✔️ {html.escape(o.verificacion)}")
    if o.fuente == "Google Flights":
        lineas.append(f'<a href="{html.escape(link_google(o, n))}">Ver en Google Flights</a>')
    elif o.link:
        lineas.append(f'<a href="{html.escape(o.link)}">Ver en Aviasales (precio en caché)</a>')
    return "\n".join(lineas)


# ---------------------------------------------------------------------------
# Estado
# ---------------------------------------------------------------------------

def cargar_estado() -> dict:
    base = {"avisados": {}, "ultimo_resumen": None, "ultimo_aviso_bloqueo": None,
            "minimos": {}, "ayer": {}, "promos_vistas": []}
    if STATE_PATH.exists():
        base.update(json.loads(STATE_PATH.read_text(encoding="utf-8")))
    return base


def guardar_estado(estado: dict) -> None:
    estado["promos_vistas"] = estado.get("promos_vistas", [])[-300:]
    STATE_PATH.write_text(json.dumps(estado, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--test", "--test-telegram", dest="test", action="store_true")
    args = ap.parse_args()

    if args.test:
        notificar("✅ Bot de vuelos a Brasil conectado. Te aviso cuando aparezca algo barato.", args.dry_run)
        return

    cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    fuentes = cfg.get("fuentes", {})
    estado = cargar_estado()
    ventanas = armar_ventanas(cfg)
    hoy = date.today()
    ahora_arg = datetime.now(ARG)
    stats = {"busquedas": 0, "bloqueos": 0, "errores": 0, "fuentes": {}}

    # --- Recolectar ---------------------------------------------------------
    todas: list[Oferta] = []
    if fuentes.get("google_flights", True):
        todas += fuente_google(cfg, ventanas, stats)
        fallidas = stats["bloqueos"] + stats["errores"]
        stats["fuentes"]["Google Flights"] = ("ok" if not stats["busquedas"] or fallidas / stats["busquedas"] < 0.2
                                              else f"{fallidas}/{stats['busquedas']} fallidas")
    if fuentes.get("aviasales", True):
        todas += fuente_aviasales(cfg, ventanas, stats)
    promos = fuente_promos(cfg, estado, stats) if fuentes.get("promos_rss", True) else []
    print(f"Google: {stats['busquedas']} búsquedas, {stats['bloqueos']} bloqueadas, {stats['errores']} con error")
    stats["fuentes"]["Ignav"] = estado_ignav(cfg)

    # Aviso de bloqueo de Google (una vez por día)
    if stats["busquedas"] and (stats["bloqueos"] + stats["errores"]) / stats["busquedas"] > 0.5:
        if estado.get("ultimo_aviso_bloqueo") != hoy.isoformat():
            notificar(f"⚠️ Fallaron {stats['bloqueos'] + stats['errores']} de {stats['busquedas']} "
                      "búsquedas en Google Flights. Si sigue pasando, hay que actualizar faster-flights.",
                      args.dry_run)
            estado["ultimo_aviso_bloqueo"] = hoy.isoformat()

    # --- 1) Ofertas bajo umbral --------------------------------------------
    mejores: dict[str, Oferta] = {}
    for o in todas:
        if o.precio_pp > umbral(o, cfg):
            continue
        grupo = f"{o.fuente}|{o.destino}|{ventana_preferida(o.ida.salida) or 'general'}"
        actual = mejores.get(grupo)
        if actual is None or (o.precio_pp, -o.dias_viaje) < (actual.precio_pp, -actual.dias_viaje):
            mejores[grupo] = o

    nuevas: list[tuple[str, Oferta]] = []
    for grupo, o in mejores.items():
        previo = estado["avisados"].get(grupo)
        if previo:
            bajo = o.precio_pp <= previo["precio"] - cfg["rebaja_minima_para_reavisar_usd"]
            viejo = (hoy - date.fromisoformat(previo["fecha"])).days >= 7
            if not (bajo or viejo):
                continue
        nuevas.append((grupo, o))
    nuevas.sort(key=lambda go: (ventana_preferida(go[1].ida.salida) is None,
                                go[1].fuente != "Google Flights", go[1].precio_pp))
    nuevas = nuevas[: cfg["max_ofertas_por_mensaje"]]

    if nuevas:
        verificadas = intentos = 0
        if stats["fuentes"]["Ignav"].startswith("listo"):
            for _, o in nuevas:
                if o.fuente == "Google Flights" and intentos < cfg["ignav_max_verificaciones_por_corrida"]:
                    intentos += 1
                    o.verificacion = verificar_ignav(o, cfg)
                    verificadas += 1 if o.verificacion else 0
                    print(f"Ignav {o.ida.origen}-{o.destino} {o.ida.salida:%d/%m}: {o.verificacion or 'sin respuesta'}")
            if intentos:
                stats["fuentes"]["Ignav"] = (f"{verificadas}/{intentos} verificadas" if verificadas
                                             else "con errores")
            print(f"Ignav: {verificadas} de {intentos} ofertas verificadas")
        cuerpo = "\n\n".join(fmt_oferta(o, cfg) for _, o in nuevas)
        notificar(f"✈️ <b>Ofertas a Brasil</b>\n\n{cuerpo}\n\n<i>Precios en USD sumando ida + vuelta, "
                  "sin equipaje. Verificá el total antes de comprar.</i>", args.dry_run)
        for grupo, o in nuevas:
            estado["avisados"][grupo] = {"precio": o.precio_pp, "fecha": hoy.isoformat(), "viaje": o.clave}

    # --- 2) Nuevo mínimo por destino (aunque no llegue al umbral) -----------
    mejor_por_destino: dict[str, Oferta] = {}
    for o in todas:
        m = mejor_por_destino.get(o.destino)
        if m is None or o.precio_pp < m.precio_pp:
            mejor_por_destino[o.destino] = o
    avisadas = {o.destino for _, o in nuevas}
    bajas = []
    for dest, o in mejor_por_destino.items():
        previo = estado["minimos"].get(dest)
        if previo is None:
            estado["minimos"][dest] = o.precio_pp          # primera vez: solo registra
        elif o.precio_pp <= previo * (1 - cfg["baja_minima_historico_pct"] / 100):
            estado["minimos"][dest] = o.precio_pp
            if cfg.get("aviso_minimo_historico") and dest not in avisadas:
                bajas.append((o, previo))
    if bajas:
        cuerpo = "\n\n".join(f"Antes: US${previo} → ahora US${o.precio_pp}\n" + fmt_oferta(o, cfg)
                             for o, previo in bajas)
        notificar(f"📉 <b>Bajó el mínimo</b>\n\n{cuerpo}", args.dry_run)

    # --- 3) Promos del RSS --------------------------------------------------
    if promos:
        cuerpo = "\n\n".join(f'🏷️ <a href="{html.escape(p["link"])}">{html.escape(p["titulo"])}</a>'
                             for p in promos[:8])
        notificar(f"🏷️ <b>Promos nuevas que mencionan Brasil</b>\n\n{cuerpo}\n\n"
                  "<i>Revisá si las fechas entran en tus vacaciones.</i>", args.dry_run)
        estado["promos_vistas"] = estado.get("promos_vistas", []) + [p["link"] for p in promos]

    # --- 4) Resumen diario --------------------------------------------------
    if (cfg.get("resumen_diario") and estado.get("ultimo_resumen") != ahora_arg.date().isoformat()
            and ahora_arg.hour >= cfg.get("resumen_desde_hora_arg", 8)):
        lineas = []
        for dest, nombre in cfg["destinos"].items():
            o = mejor_por_destino.get(dest)
            if o is None:
                lineas.append(f"• {nombre}: sin vuelos que entren en tus vacaciones")
                continue
            ayer = estado["ayer"].get(dest)
            tend = ""
            if ayer:
                dif = o.precio_pp - ayer
                tend = " (=)" if dif == 0 else (f" (▼{-dif})" if dif < 0 else f" (▲{dif})")
            est = " ⭐" if ventana_preferida(o.ida.salida) else ""
            est += "" if o.fuente == "Google Flights" else f" ({o.fuente})"
            lineas.append(f"• {nombre}: <b>US${o.precio_pp}</b>{tend} — {DIAS[o.ida.salida.weekday()]} "
                          f"{o.ida.salida:%d/%m} → {o.vuelta_salida:%d/%m}, {o.dias_viaje} días{est}")
            estado["ayer"][dest] = o.precio_pp
        pref = [o for o in todas if ventana_preferida(o.ida.salida)]
        texto = ("📊 <b>Resumen del día</b> (precio por persona, ida y vuelta)\n\n" + "\n".join(lineas))
        if pref:
            texto += "\n\n<b>Lo mejor saliendo viernes/sábado a la noche:</b>\n" + \
                     fmt_oferta(min(pref, key=lambda o: o.precio_pp), cfg)
        texto += "\n\nFuentes: " + " · ".join(f"{k}: {v}" for k, v in stats["fuentes"].items())
        notificar(texto, args.dry_run)
        estado["ultimo_resumen"] = ahora_arg.date().isoformat()

    if not args.dry_run:   # las pruebas no marcan nada como avisado
        guardar_estado(estado)
    print("Listo", datetime.now(timezone.utc).isoformat())


if __name__ == "__main__":
    main()
