"""
Bot de alertas de vuelos baratos Buenos Aires -> Nordeste de Brasil.

Cómo funciona:
  1. Para cada destino busca en Google Flights (vía la librería faster-flights)
     los vuelos de SOLO IDA de cada día del rango, y los de SOLO VUELTA.
  2. Combina ida + vuelta respetando la estadía mínima/máxima y calcula el
     precio total por persona (suma de los dos tramos).
  3. Si alguna combinación queda bajo el umbral, manda un mensaje a Telegram.
  4. Guarda en state.json lo que ya avisó, para no repetir la misma oferta
     salvo que baje más.

Por qué tramos de solo ida y no ida y vuelta: con N días de ida y M de vuelta,
buscar ida y vuelta serían N*M búsquedas (cientos por destino); por tramos son
N+M. Las low cost (JetSMART, GOL) cobran por tramo, así que la suma es fiel.
Con LATAM/Aerolíneas a veces el ida y vuelta sale algo distinto: por eso cada
aviso trae el link de Google Flights para verificar el precio real.

Uso:
  python buscador.py                 # búsqueda normal
  python buscador.py --dry-run       # busca pero imprime en vez de mandar a Telegram
  python buscador.py --test          # solo manda un mensaje de prueba (Telegram y/o WhatsApp)
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

BASE = Path(__file__).parent
CONFIG_PATH = BASE / "config.json"
STATE_PATH = BASE / "state.json"

DIAS = ["lun", "mar", "mié", "jue", "vie", "sáb", "dom"]


# ---------------------------------------------------------------------------
# Modelo
# ---------------------------------------------------------------------------

@dataclass
class Tramo:
    origen: str
    destino: str
    salida: datetime          # hora local del aeropuerto de salida
    llegada: datetime
    precio_usd: int           # por persona
    aerolineas: list[str]
    escalas: int
    duracion_min: int

    @property
    def directo(self) -> bool:
        return self.escalas == 0


@dataclass
class Combo:
    destino: str
    ida: Tramo
    vuelta: Tramo

    @property
    def precio_pp(self) -> int:
        return self.ida.precio_usd + self.vuelta.precio_usd

    @property
    def directo(self) -> bool:
        return self.ida.directo and self.vuelta.directo

    @property
    def clave(self) -> str:
        return (f"{self.destino}|{self.ida.origen}|{self.ida.salida:%Y-%m-%d}|"
                f"{self.vuelta.destino}|{self.vuelta.salida:%Y-%m-%d}")


def ventana_preferida(salida: datetime) -> str | None:
    """Devuelve la etiqueta si la ida sale en el horario ideal de Piero."""
    wd, h = salida.weekday(), salida.hour   # lunes=0 ... domingo=6
    if (wd == 4 and h >= 21) or (wd == 5 and h < 6):
        return "⭐ sale viernes noche"
    if (wd == 5 and h >= 21) or (wd == 6 and h < 6):
        return "⭐ sale sábado noche"
    return None


# ---------------------------------------------------------------------------
# Búsqueda en Google Flights
# ---------------------------------------------------------------------------

class Bloqueado(Exception):
    pass


def buscar_tramos(origen: str, destino: str, dia: date, cfg: dict) -> list[Tramo]:
    """Busca vuelos de solo ida para 1 adulto en USD. Devuelve tramos válidos."""
    from fast_flights import FlightQuery, Passengers, create_query, get_flights

    q = create_query(
        flights=[FlightQuery(date=dia.isoformat(), from_airport=origen, to_airport=destino)],
        trip="one-way",
        passengers=Passengers(adults=1),
        currency="USD",
        language="es",
        max_stops=cfg["max_escalas"],
    )
    resultado = get_flights(q)

    diag = getattr(resultado, "diagnostics", None)
    if diag is not None and diag.status in ("blocked", "http_error"):
        raise Bloqueado(f"{origen}->{destino} {dia}: {diag.status} {diag.http_status}")

    tramos: list[Tramo] = []
    for f in resultado:
        if not f.flights or not f.price:
            continue
        p, u = f.flights[0], f.flights[-1]
        escalas = len(f.flights) - 1
        duracion = int((_dt(u.arrival) - _dt(p.departure)).total_seconds() // 60)
        if escalas > cfg["max_escalas"]:
            continue
        if duracion > cfg["max_horas_por_tramo"] * 60:
            continue
        tramos.append(Tramo(
            origen=p.from_airport.code or origen,
            destino=u.to_airport.code or destino,
            salida=_dt(p.departure),
            llegada=_dt(u.arrival),
            precio_usd=int(f.price),
            aerolineas=list(f.airlines),
            escalas=escalas,
            duracion_min=duracion,
        ))
    return tramos


def buscar_con_reintento(origen: str, destino: str, dia: date, cfg: dict,
                         intentos: int = 3) -> list[Tramo]:
    """Google a veces devuelve una página sin datos (~5% de las veces).
    Reintentamos con una pausa creciente antes de darlo por perdido."""
    for i in range(intentos):
        try:
            return buscar_tramos(origen, destino, dia, cfg)
        except ValueError:
            if i == intentos - 1:
                raise
            time.sleep(3 * (i + 1))
    return []


def _dt(sd) -> datetime:
    # Google a veces manda la hora como [5] (5:00), [5, 30] o [None, 30] (00:30)
    y, m, d = sd.date
    t = list(sd.time or [])
    hh = t[0] if len(t) > 0 and t[0] is not None else 0
    mm = t[1] if len(t) > 1 and t[1] is not None else 0
    return datetime(y, m, d, hh, mm)


def rango(desde: date, hasta: date):
    d = desde
    while d <= hasta:
        yield d
        d += timedelta(days=1)


def mejores_por_dia(tramos: list[Tramo]) -> dict[date, list[Tramo]]:
    """Por cada día guarda el más barato y el más barato en horario preferido."""
    por_dia: dict[date, list[Tramo]] = {}
    for t in tramos:
        por_dia.setdefault(t.salida.date(), []).append(t)
    out: dict[date, list[Tramo]] = {}
    for d, ts in por_dia.items():
        ts.sort(key=lambda t: t.precio_usd)
        elegidos = [ts[0]]
        pref = [t for t in ts if ventana_preferida(t.salida)]
        if pref and pref[0] is not ts[0]:
            elegidos.append(pref[0])
        directos = [t for t in ts if t.directo]
        if directos and directos[0] not in elegidos:
            elegidos.append(directos[0])
        out[d] = elegidos
    return out


def armar_combos(destino: str, idas: dict[date, list[Tramo]],
                 vueltas: dict[date, list[Tramo]], cfg: dict) -> list[Combo]:
    combos: list[Combo] = []
    tope = date.fromisoformat(cfg["vuelta_hasta"])
    for d_ida, ts_ida in idas.items():
        for d_vta, ts_vta in vueltas.items():
            estadia = (d_vta - d_ida).days
            if not (cfg["estadia_min_dias"] <= estadia <= cfg["estadia_max_dias"]):
                continue
            if d_vta > tope:
                continue
            for a in ts_ida:
                for b in ts_vta:
                    if b.salida <= a.llegada:
                        continue
                    combos.append(Combo(destino, a, b))
    return combos


def pasa_umbral(c: Combo, cfg: dict) -> bool:
    limite = (cfg["umbral_usd_por_persona_directo"] if c.directo
              else cfg["umbral_usd_por_persona_con_escala"])
    return c.precio_pp <= limite


# ---------------------------------------------------------------------------
# Telegram
# ---------------------------------------------------------------------------

def _telegram(texto: str) -> None:
    token = os.environ["TELEGRAM_BOT_TOKEN"]
    chat_id = os.environ["TELEGRAM_CHAT_ID"]
    data = urllib.parse.urlencode({
        "chat_id": chat_id,
        "text": texto,
        "parse_mode": "HTML",
        "disable_web_page_preview": "true",
    }).encode()
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=data)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            if r.status != 200:
                raise RuntimeError(f"Telegram respondió {r.status}")
    except urllib.error.HTTPError as e:
        detalle = e.read().decode(errors="replace")
        if e.code in (401, 404):
            raise RuntimeError("Telegram rechazó el TOKEN (404/401): revisá TELEGRAM_BOT_TOKEN, "
                               "tiene que ser el que te dio @BotFather, completo.")
        if e.code == 400 and "chat not found" in detalle:
            raise RuntimeError("Telegram no encuentra el chat: revisá TELEGRAM_CHAT_ID y asegurate "
                               "de haberle mandado un mensaje a tu bot primero.")
        raise RuntimeError(f"Error de Telegram {e.code}: {detalle}")


def _html_a_whatsapp(texto: str) -> str:
    """WhatsApp no entiende HTML: <b>x</b> -> *x*, <i>x</i> -> _x_, links -> URL suelta."""
    t = re.sub(r'<a href="([^"]+)">([^<]+)</a>', lambda m: f"{m.group(2)}: {html.unescape(m.group(1))}", texto)
    t = re.sub(r"</?b>", "*", t)
    t = re.sub(r"</?i>", "_", t)
    t = re.sub(r"<[^>]+>", "", t)
    return html.unescape(t)


def _whatsapp(texto: str) -> None:
    """WhatsApp vía CallMeBot (gratis, uso personal). Manda trozos de hasta 1000 caracteres."""
    phone = os.environ["WHATSAPP_PHONE"]
    apikey = os.environ["CALLMEBOT_APIKEY"]
    plano = _html_a_whatsapp(texto)
    trozos, actual = [], ""
    for bloque in plano.split("\n\n"):
        if actual and len(actual) + len(bloque) + 2 > 1000:
            trozos.append(actual)
            actual = bloque
        else:
            actual = f"{actual}\n\n{bloque}" if actual else bloque
    if actual:
        trozos.append(actual)
    for i, trozo in enumerate(trozos):
        url = ("https://api.callmebot.com/whatsapp.php?"
               + urllib.parse.urlencode({"phone": phone, "text": trozo, "apikey": apikey}))
        with urllib.request.urlopen(url, timeout=60) as r:
            cuerpo = r.read().decode(errors="replace")
            if r.status != 200 or "apikey is invalid" in cuerpo.lower():
                raise RuntimeError(f"CallMeBot respondió {r.status}: {cuerpo[:300]}")
        if i < len(trozos) - 1:
            time.sleep(5)   # CallMeBot no quiere mensajes muy seguidos


def notificar(texto: str, dry_run: bool = False) -> None:
    """Manda el mensaje por todos los canales configurados (Telegram y/o WhatsApp)."""
    if dry_run:
        print("\n----- MENSAJE (dry-run) -----\n" + texto + "\n-----------------------------\n")
        return
    canales = []
    if os.environ.get("TELEGRAM_BOT_TOKEN") and os.environ.get("TELEGRAM_CHAT_ID"):
        canales.append(("Telegram", _telegram))
    if os.environ.get("WHATSAPP_PHONE") and os.environ.get("CALLMEBOT_APIKEY"):
        canales.append(("WhatsApp", _whatsapp))
    if not canales:
        sys.exit("No hay ningún canal configurado: cargá TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID "
                 "y/o WHATSAPP_PHONE + CALLMEBOT_APIKEY.")
    errores = []
    for nombre, enviar in canales:
        try:
            enviar(texto)
            print(f"Mensaje enviado por {nombre}")
        except Exception as e:
            print(f"FALLÓ el envío por {nombre}: {e}")
            errores.append(nombre)
    if len(errores) == len(canales):
        sys.exit("No se pudo mandar el mensaje por ningún canal.")


def link_google(c: Combo, pasajeros: int) -> str:
    from fast_flights import FlightQuery, Passengers, create_query
    q = create_query(
        flights=[
            FlightQuery(date=c.ida.salida.date().isoformat(), from_airport=c.ida.origen, to_airport=c.ida.destino),
            FlightQuery(date=c.vuelta.salida.date().isoformat(), from_airport=c.vuelta.origen, to_airport=c.vuelta.destino),
        ],
        trip="round-trip",
        passengers=Passengers(adults=pasajeros),
        currency="USD",
        language="es",
    )
    return q.url()


def fmt_tramo(t: Tramo) -> str:
    tipo = "directo" if t.directo else f"{t.escalas} escala"
    return (f"{DIAS[t.salida.weekday()]} {t.salida:%d/%m %H:%M} {t.origen}→{t.destino} "
            f"({', '.join(t.aerolineas)}, {tipo}, {t.duracion_min // 60}h{t.duracion_min % 60:02d})")


def fmt_combo(c: Combo, cfg: dict, nombres: dict) -> str:
    n = cfg["pasajeros"]
    estrella = ventana_preferida(c.ida.salida)
    lineas = [
        f"<b>{html.escape(nombres.get(c.destino, c.destino))}</b> — "
        f"<b>US${c.precio_pp}</b> por persona (US${c.precio_pp * n} los {n})"
        + (f"  {estrella}" if estrella else ""),
        f"Ida: {html.escape(fmt_tramo(c.ida))}",
        f"Vuelta: {html.escape(fmt_tramo(c.vuelta))}",
        f'<a href="{html.escape(link_google(c, n))}">Ver en Google Flights</a>',
    ]
    return "\n".join(lineas)


# ---------------------------------------------------------------------------
# Estado (para no repetir avisos)
# ---------------------------------------------------------------------------

def cargar_estado() -> dict:
    if STATE_PATH.exists():
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    return {"avisados": {}, "ultimo_resumen": None, "ultimo_aviso_bloqueo": None}


def guardar_estado(estado: dict) -> None:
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
    estado = cargar_estado()
    nombres = cfg["destinos"]

    hoy = date.today()
    ida_desde = max(date.fromisoformat(cfg["ida_desde"]), hoy + timedelta(days=1))
    ida_hasta = date.fromisoformat(cfg["ida_hasta"])
    vta_desde = ida_desde + timedelta(days=cfg["estadia_min_dias"])
    vta_hasta = date.fromisoformat(cfg["vuelta_hasta"])
    if ida_desde > ida_hasta:
        print("El rango de fechas ya pasó. Actualizá config.json.")
        return

    todos: list[Combo] = []
    busquedas = bloqueos = errores = 0
    for destino in nombres:
        idas: list[Tramo] = []
        vueltas: list[Tramo] = []
        for origen in cfg["origenes"]:
            for d in rango(ida_desde, ida_hasta):
                busquedas += 1
                try:
                    idas += buscar_con_reintento(origen, destino, d, cfg)
                except Bloqueado as e:
                    bloqueos += 1
                    print("BLOQUEADO", e)
                except Exception as e:  # red, parseo, etc.: seguimos con el resto
                    errores += 1
                    print("ERROR", origen, destino, d, type(e).__name__, e)
                time.sleep(cfg["pausa_entre_busquedas_seg"])
            for d in rango(vta_desde, vta_hasta):
                busquedas += 1
                try:
                    vueltas += buscar_con_reintento(destino, origen, d, cfg)
                except Bloqueado as e:
                    bloqueos += 1
                    print("BLOQUEADO", e)
                except Exception as e:
                    errores += 1
                    print("ERROR", destino, origen, d, type(e).__name__, e)
                time.sleep(cfg["pausa_entre_busquedas_seg"])

        combos = armar_combos(destino, mejores_por_dia(idas), mejores_por_dia(vueltas), cfg)
        print(f"{destino}: {len(idas)} idas, {len(vueltas)} vueltas, {len(combos)} combinaciones")
        todos += combos

    print(f"Búsquedas: {busquedas}, bloqueadas: {bloqueos}, con error: {errores}")

    # Si Google bloqueó la mayoría, avisar (una vez por día) y cortar
    if busquedas and (bloqueos + errores) / busquedas > 0.5:
        if estado.get("ultimo_aviso_bloqueo") != hoy.isoformat():
            notificar(f"⚠️ Fallaron {bloqueos + errores} de {busquedas} búsquedas en Google Flights. "
                     "Si sigue pasando, puede que haya que actualizar la librería faster-flights.",
                     args.dry_run)
            estado["ultimo_aviso_bloqueo"] = hoy.isoformat()
        if not args.dry_run:  # las pruebas no marcan nada como avisado
            guardar_estado(estado)
        return

    # Agrupa por destino y tipo de salida ("⭐ viernes noche", "⭐ sábado noche"
    # o "general") y se queda con la oferta más barata de cada grupo. Así no te
    # llegan 50 combinaciones casi iguales: te llega "Maceió bajó a US$X".
    mejores: dict[str, Combo] = {}
    for c in todos:
        if not pasa_umbral(c, cfg):
            continue
        grupo = f"{c.destino}|{ventana_preferida(c.ida.salida) or 'general'}"
        if grupo not in mejores or c.precio_pp < mejores[grupo].precio_pp:
            mejores[grupo] = c

    # Avisa si es nueva, si bajó al menos X dólares, o si pasaron 7 días desde
    # el último aviso de ese grupo y sigue bajo el umbral.
    nuevas: list[tuple[str, Combo]] = []
    for grupo, c in mejores.items():
        previo = estado["avisados"].get(grupo)
        if previo:
            bajo = c.precio_pp <= previo["precio"] - cfg["rebaja_minima_para_reavisar_usd"]
            viejo = (hoy - date.fromisoformat(previo["fecha"])).days >= 7
            if not (bajo or viejo):
                continue
        nuevas.append((grupo, c))

    # Primero las de horario preferido, después el resto; cada grupo por precio
    nuevas.sort(key=lambda gc: (ventana_preferida(gc[1].ida.salida) is None, gc[1].precio_pp))
    nuevas = nuevas[: cfg["max_ofertas_por_mensaje"]]

    if nuevas:
        cuerpo = "\n\n".join(fmt_combo(c, cfg, nombres) for _, c in nuevas)
        notificar(f"✈️ <b>Ofertas a Brasil</b>\n\n{cuerpo}\n\n"
                 "<i>Precio sumando ida + vuelta en Google Flights. Verificá el total y el equipaje antes de comprar.</i>",
                 args.dry_run)
        for grupo, c in nuevas:
            estado["avisados"][grupo] = {"precio": c.precio_pp, "fecha": hoy.isoformat(),
                                         "viaje": c.clave}

    # Resumen diario (aunque no haya ofertas), para saber que el bot sigue vivo
    elif cfg.get("resumen_diario") and estado.get("ultimo_resumen") != hoy.isoformat() and not todos:
        notificar(f"📊 <b>Resumen del día</b>\n\nNo encontré ninguna combinación de ida y vuelta "
                  f"({busquedas} búsquedas, {bloqueos + errores} con error). Revisá el log en GitHub Actions.",
                  args.dry_run)
        estado["ultimo_resumen"] = hoy.isoformat()

    elif cfg.get("resumen_diario") and estado.get("ultimo_resumen") != hoy.isoformat() and todos:
        mas_barato = min(todos, key=lambda c: c.precio_pp)
        pref = [c for c in todos if ventana_preferida(c.ida.salida)]
        texto = ("📊 <b>Resumen del día</b> (nada bajo el umbral)\n\n"
                 "Lo más barato:\n" + fmt_combo(mas_barato, cfg, nombres))
        if pref:
            texto += "\n\nLo más barato saliendo viernes/sábado a la noche:\n" + \
                     fmt_combo(min(pref, key=lambda c: c.precio_pp), cfg, nombres)
        notificar(texto, args.dry_run)
        estado["ultimo_resumen"] = hoy.isoformat()

    if not args.dry_run:  # las pruebas no marcan nada como avisado
        guardar_estado(estado)
    print("Listo", datetime.now(timezone.utc).isoformat())


if __name__ == "__main__":
    main()
