#!/usr/bin/env python3
"""
Webhook de WhatsApp Cloud API para el bot de Grupo Roma.

Identifica al cliente por barrio + nombre y apellido (padron en clientes.py) y le
responde el avance de SU obra (datos en vivo del panel, panel_sync.py). Sin
frameworks: el server HTTP que trae Python.

Variables de entorno:
    WHATSAPP_TOKEN       Access token de la app de Meta
    WHATSAPP_PHONE_ID    Phone Number ID
    VERIFY_TOKEN         Token que elegis vos, igual al que pongas en Meta

Local (PowerShell):
    $env:WHATSAPP_TOKEN="..."; $env:WHATSAPP_PHONE_ID="..."; $env:VERIFY_TOKEN="miclave"
    python wsp_bot.py
    # exponer el puerto 8000 con: ngrok http 8000
"""
import json
import logging
import os
import random
import re
import sys
import time
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse

# Render no usa TTY: sin esto los logs quedan en buffer y no aparecen en los logs.
sys.stdout.reconfigure(line_buffering=True)

# Configurar logging: archivo + stdout
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(message)s",
    handlers=[
        logging.FileHandler("chatbot.log", encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ],
)
logger = logging.getLogger("chatbot")

import requests

import clientes
import panel_sync

# Cache en memoria del proceso. La fuente de verdad, si hay Redis configurado, es
# Redis (Render free borra el disco y la RAM al dormirse o redesplegar).
historial: dict[str, dict] = {}

# Deduplicación de webhooks: Meta a veces reenvía el mismo mensaje. Cada mensaje
# trae su propio id (wamid) que se repite en los reenvíos, así que dedupeamos por
# ese id: un cliente que escribe dos veces "hola" son dos wamid distintos.
# Guardamos solo los últimos N para que no crezca sin límite.
webhooks_procesados: "OrderedDict[str, None]" = OrderedDict()
DEDUP_MAX = 2000


def _ya_procesado(msg_id: str) -> bool:
    """True si ese wamid ya llegó antes (reenvío de Meta). Si no, lo registra."""
    if not msg_id:
        return False  # sin id no podemos saber, mejor responder
    if msg_id in webhooks_procesados:
        return True
    webhooks_procesados[msg_id] = None
    if len(webhooks_procesados) > DEDUP_MAX:
        webhooks_procesados.popitem(last=False)
    return False

VERIFY_TOKEN = os.environ.get("VERIFY_TOKEN", "")
WHATSAPP_TOKEN = os.environ.get("WHATSAPP_TOKEN", "")
WHATSAPP_PHONE_ID = os.environ.get("WHATSAPP_PHONE_ID", "")
GRAPH_URL = f"https://graph.facebook.com/v20.0/{WHATSAPP_PHONE_ID}/messages"

# Persistencia opcional del historial via Upstash Redis (REST, sin dependencias).
# Si estas dos env vars no estan, el bot funciona igual pero en memoria (el estado
# de la charla se pierde cuando Render duerme el servicio a los ~15 min).
UPSTASH_URL = os.environ.get("UPSTASH_REDIS_REST_URL", "").rstrip("/")
UPSTASH_TOKEN = os.environ.get("UPSTASH_REDIS_REST_TOKEN", "")
ESTADO_TTL = 3 * 24 * 3600  # la charla no necesita vivir mas que unos dias

REENGANCHE_GAP = 30 * 60  # si vuelve a escribir tras esta pausa, el bot se re-presenta
RESET_FALLOS_GAP = 5 * 60  # si pasan 5 min sin intentos, reset de fallos (nueva oportunidad)


def _estado_nuevo() -> dict:
    return {
        "fallos": 0,
        "proyectos": {},
        "cliente": None,
        "ident": {"proyectos": [], "texto": "", "pedi_nombre": False},
        "visto": 0.0,          # timestamp del ultimo mensaje del cliente
        "ofreci_detalle": False,  # ya le ofrecimos "te paso el detalle completo?"
        "baja": False,         # pidio no ser contactado
    }


def _redis(*cmd) -> object:
    r = requests.post(UPSTASH_URL, headers={"Authorization": f"Bearer {UPSTASH_TOKEN}"},
                      json=list(cmd), timeout=5)
    r.raise_for_status()
    return r.json().get("result")


def cargar_estado(numero: str) -> dict | None:
    if not (UPSTASH_URL and UPSTASH_TOKEN):
        return None
    try:
        raw = _redis("GET", f"hist:{numero}")
        return json.loads(raw) if raw else None
    except Exception as e:
        logger.error(f"Redis GET fallo: {e}")
        return None


def guardar_estado(numero: str, estado: dict):
    if not (UPSTASH_URL and UPSTASH_TOKEN):
        return
    try:
        _redis("SET", f"hist:{numero}", json.dumps(estado), "EX", str(ESTADO_TTL))
    except Exception as e:
        logger.error(f"Redis SET fallo: {e}")

# Varias variantes asi el primer mensaje no siempre responde igual.
PREGUNTA_PROYECTO = [
    "¡Hola! Te ayudo. Pasame tu nombre, apellido y el barrio.",
    "¡Hola! Para ubicarte, necesito tu nombre, apellido y el barrio.",
    "¡Buenas! Decime tu nombre, apellido y en qué barrio está tu lote, y te cuento cómo viene.",
]
PREGUNTA_NOMBRE = [
    "Perfecto. Ahora pasame tu nombre y apellido.",
    "Bien. Me falta tu nombre y apellido, tal como figuran en el boleto.",
    "Dale. Decime tu nombre y apellido para que te pueda ubicar.",
]
PREGUNTA_NOMBRE_COMPLETO = ("En ese barrio hay más de una persona con ese nombre. Pasame tu "
                            "nombre completo, con segundo nombre o segundo apellido.")
NO_ENCONTRADO = ("No te encuentro como titular en {proyecto}. Pasame tu nombre y apellido "
                 "tal como figuran en el boleto, o revisá el barrio.")
SIN_PANEL = ("Ya te ubiqué, pero todavía no tengo cargado el avance de obra de tu "
             "proyecto. Apenas lo tenga, te aviso por acá.")
PANEL_CAIDO = "Ahora no puedo traer el avance. Probá de nuevo en un rato."


def verify_challenge(query_params: dict, token: str):
    """Verificacion GET que pide Meta al configurar el Webhook."""
    if query_params.get("hub.verify_token", [""])[0] == token:
        return query_params.get("hub.challenge", [""])[0]
    return None


def parse_incoming(body: dict):
    """(numero_remitente, texto, id_mensaje) de un payload de webhook, o None si
    no es un mensaje."""
    try:
        entry = body["entry"][0]["changes"][0]["value"]
        message = entry["messages"][0]
        return message["from"], message.get("text", {}).get("body", ""), message.get("id", "")
    except (KeyError, IndexError):
        return None


def _enumerar(xs: list) -> str:
    """'a, b y c' en vez de 'a, b, c'."""
    xs = [x for x in xs if x]
    return xs[0] if len(xs) == 1 else ", ".join(xs[:-1]) + " y " + xs[-1] if xs else ""


_SIN_OBRA = ("Las obras todavía no arrancaron: por ahora se está avanzando con la "
             "gestión y los trámites, que son el paso previo.")


def format_postventa_reply(p: dict) -> str:
    """Respuesta de cara al cliente, en tono charla: sin bullets, sin direcciones,
    sin jerga interna, sin sugerir reuniones. Todo se resuelve por este chat."""
    partes = [
        f"Te cuento cómo viene {p['nombre']}: la gestión y los trámites están "
        f"al {p.get('avanceGestion', '?')}%, y la obra en sí, al {p.get('avanceObra', '?')}%."
    ]
    rubros = p.get("obra", [])
    completos = [r.get("r", "") for r in rubros if r.get("p") == 100]
    en_curso = [r.get("r", "") for r in rubros if r.get("p") != 100]
    if completos:
        verbo = "Ya se terminó" if len(completos) == 1 else "Ya se terminaron"
        partes.append(f"{verbo}: {_enumerar(completos)}.")
    if en_curso:
        partes.append(f"Todavía en curso: {_enumerar(en_curso)}.")
    if not rubros and not p.get("avanceObra"):
        partes.append(_SIN_OBRA)
    partes.append("Cualquier cosa, me decís y seguimos por acá.")
    return " ".join(partes)


def _proyecto_lindo(proyecto_excel: str) -> str:
    return clientes.panel_nombre(proyecto_excel) or proyecto_excel.split("- ")[0].strip().title()


def _nombre(cliente: dict) -> str:
    nom = (cliente.get("Nombre") or "").strip().split()
    return nom[0].title() if nom else ""


# Al cliente solo le nombramos el barrio, nunca lote/manzana: esos datos pueden
# cambiar internamente y no queremos comprometernos con un numero por chat.
def _barrio(cliente: dict) -> str:
    return _proyecto_lindo(cliente.get('Proyecto'))


def _saludo(cliente: dict) -> str:
    nom = _nombre(cliente)
    hola = f"¡Hola, {nom}!" if nom else "¡Hola!"
    return f"{hola} Ya te ubiqué en {_barrio(cliente)}."


# Variantes asi el reenganche (cliente que vuelve tras una pausa o un redeploy) no
# suena siempre igual. {n} = nombre con coma adelante si hay, {b} = barrio.
_REHOLA = [
    "¡Hola de nuevo{n}! Seguimos con lo de {b}.",
    "¡Hola{n}! Te tengo ubicado en {b}.",
    "¡Buenas de nuevo{n}! Estamos con lo de {b}.",
    "¡Hola{n}! Retomamos con {b}.",
]


def _rehola(cliente: dict) -> str:
    nom = _nombre(cliente)
    return random.choice(_REHOLA).format(n=(f", {nom}" if nom else ""), b=_barrio(cliente))


def _preguntar(estado: dict, texto: str, progreso: bool):
    """Cuenta como 'fallo' solo si el cliente no aporto ningun dato nuevo. Tras
    varios mensajes sin avanzar, dejamos de responder."""
    estado["fallos"] = 0 if progreso else estado["fallos"] + 1
    if estado["fallos"] > 3:
        return None, None
    return None, texto


def _identificar(text_in: str, estado: dict):
    """(fila, None)  -> cliente identificado.
    (None, texto)   -> falta un dato, hay que preguntar.
    (None, None)    -> varios intentos sin progreso, no responder."""
    ident = estado["ident"]
    antes = tuple(ident.get("proyectos", []))

    pr = clientes.match_proyectos(text_in)
    if pr:
        ident["proyectos"] = pr
    # El nombre puede llegar en un mensaje y el barrio en otro: buscamos el
    # nombre sobre los ultimos mensajes juntos.
    ident["texto"] = (ident.get("texto", "") + " | " + text_in)[-300:]

    progreso = tuple(ident["proyectos"]) != antes

    if not ident["proyectos"]:
        return _preguntar(estado, random.choice(PREGUNTA_PROYECTO), progreso)

    filas = clientes.buscar_por_nombre(ident["proyectos"], ident["texto"])
    if not filas:
        if not ident.get("pedi_nombre"):
            ident["pedi_nombre"] = True
            return _preguntar(estado, random.choice(PREGUNTA_NOMBRE), progreso)
        msg = NO_ENCONTRADO.format(proyecto=_proyecto_lindo(ident["proyectos"][0]))
        return _preguntar(estado, msg, progreso)
    if not clientes.misma_persona(filas):
        return _preguntar(estado, PREGUNTA_NOMBRE_COMPLETO, progreso)

    estado["fallos"] = 0
    return _cliente_de(filas), None


# Lo unico que guardamos del titular. El estado va a Redis y al dashboard: nada de
# DNI, CUIT, domicilio, email ni fecha de nacimiento.
_CAMPOS_CLIENTE = ("Apellido", "Nombre", "Proyecto", "Lote", "Manzana")


def _recortar(cliente: dict) -> dict:
    return {k: cliente.get(k, "") for k in _CAMPOS_CLIENTE}


def _cliente_de(filas: list) -> dict:
    cliente = _recortar(filas[0])
    if len(filas) > 1:  # mismo titular con varios lotes en el barrio
        cliente["Lote"] = " y ".join(dict.fromkeys(r.get("Lote", "") for r in filas))
        if len({r.get("Manzana") for r in filas}) > 1:
            cliente["Manzana"] = ""
    return cliente


# Variantes del "no hubo novedades" para que no sea siempre el mismo renglon.
_SIN_NOVEDAD = [
    "Sigue todo igual que la última vez; no hubo novedades. Si querés, te paso el detalle completo igual.",
    "No hay cambios desde la última vez que te conté. Si querés que te lo detalle de nuevo, decime.",
    "Por ahora no hay novedades; sigue como la última vez. Si querés, te paso el detalle completo.",
    "Todo sigue igual; todavía no se movió nada. Avisame si querés el detalle completo otra vez.",
]

# Cuando ya ofrecimos "te paso el detalle?", un "dale/si/porfa" alcanza para forzarlo.
# A proposito NO incluye "quiero"/"contame" y demas: son pedidos nuevos, no un "si".
_AFIRMA = re.compile(
    r"\b(s[ií]+|sip|dale|okey?|okay|oka|bueno|de una|obv[io]o|porfa|por ?favor|"
    r"mandale?|pasa(la|me))\b", re.I,
)
_PIDE_DETALLE = re.compile(r"repet|detalle|complet|de nuevo|otra vez|todo|"
                           r"^\W*(pas[aá]|mand[aá])(me|mela|melo)?\W*$", re.I)


def _n(s: str) -> str:
    return clientes._norm(s)  # minusculas, sin tildes


def _panel_de(cliente: dict):
    """(proyecto_del_panel, None) o (None, mensaje_de_error)."""
    panel_name = clientes.panel_nombre(cliente.get("Proyecto"))
    if not panel_name:
        return None, SIN_PANEL
    try:
        proyectos = panel_sync.get_projects()
    except Exception as e:
        logger.error(f"panel_sync fallo: {e}")
        return None, PANEL_CAIDO
    p = next((x for x in proyectos if x.get("nombre") == panel_name), None)
    if p is None:
        return None, PANEL_CAIDO
    return p, None


def _snapshot(p: dict) -> dict:
    """Foto del avance para comparar contra la ultima vez que le contamos algo."""
    return {
        "gestion": p.get("avanceGestion"),
        "obra": p.get("avanceObra"),
        "rubros": {r.get("r", ""): r.get("p") for r in p.get("obra", [])},
    }


def _lista(xs: list) -> str:
    return _enumerar(xs) if len(xs) <= 3 else ", ".join(xs[:3]) + f" y {len(xs) - 3} más"


def _cambios(viejo: dict, nuevo: dict) -> list:
    """Que se movio entre dos snapshots. Lista vacia = nada cambio. Solo cuenta
    un rubro como cambiado si antes teniamos su valor (numerico) y era menor."""
    ch = []
    if viejo.get("obra") != nuevo.get("obra"):
        ch.append(f"la obra pasó del {viejo.get('obra', '?')}% al {nuevo.get('obra', '?')}%")
    if viejo.get("gestion") != nuevo.get("gestion"):
        ch.append(f"la gestión pasó del {viejo.get('gestion', '?')}% al {nuevo.get('gestion', '?')}%")
    rv, rn = viejo.get("rubros", {}), nuevo.get("rubros", {})

    def prev(k):
        x = rv.get(k)
        return x if isinstance(x, (int, float)) else None

    term = [k for k, v in rn.items() if v == 100 and prev(k) is not None and prev(k) < 100]
    avz = [k for k, v in rn.items() if v != 100 and prev(k) is not None and prev(k) < v]
    if term:
        ch.append(("se terminó " if len(term) == 1 else "se terminaron ") + _lista(term))
    if avz:
        ch.append(("avanzó " if len(avz) == 1 else "avanzaron ") + _lista(avz))
    return ch


def _avance_para(cliente: dict, estado: dict, forzar: bool) -> str:
    p, err = _panel_de(cliente)
    if err:
        return err
    nuevo = _snapshot(p)
    viejo = estado["proyectos"].get(p["nombre"])
    if not isinstance(viejo, dict):  # primera vez o formato viejo -> contamos todo
        viejo = None
    estado["proyectos"][p["nombre"]] = nuevo

    if forzar or viejo is None:
        estado["ofreci_detalle"] = False
        return format_postventa_reply(p)

    ch = _cambios(viejo, nuevo)
    if not ch:
        estado["ofreci_detalle"] = True
        return random.choice(_SIN_NOVEDAD)
    estado["ofreci_detalle"] = False
    return "Novedades desde la última vez que te conté: " + "; ".join(ch) + ". El resto sigue igual."


# ------------------- temas de atencion al cliente -------------------
# Router por palabras clave. No "entiende", matchea; cubre el grueso de lo que
# le llega a un bot de postventa de una desarrolladora. Orden = prioridad.
_TEMAS = [
    ("reclamo", re.compile(
        r"verguenza|cansad[oa]|hart[oa]|podrid[oa]|reclam|abogad|denunci|estafa|"
        r"tomada?\s+de\s+pelo|tomadura|falta\s+de\s+respeto|defensa\s+del\s+consumidor|"
        r"carta\s+documento|un\s+desastre|siempre\s+lo\s+mismo|una\s+falta\s+de|"
        r"no\s+puede\s+ser|nadie\s+(me\s+)?(responde|contesta|atiende)|"
        r"nunca\s+(contestan|responden)|me\s+tienen\s+(cansad|hart|podrid|de)|"
        r"hace\s+((un|dos|tres|cuatro|cinco|\d+|mucho|muchos|varios)\s+)?"
        r"(a[nñ]?os?|meses?|semanas?|tiempo)\s+que")),
    ("humano", re.compile(
        r"hablar\s+con\s+(alguien|una\s+persona|un\s+humano|un\s+asesor|un\s+encargado|un\s+responsable)|"
        r"atenci[o]n\s+humana|una\s+persona\s+real|pas[a]me\s+(un|el)\s+(numero|telefono|contacto)|"
        r"quiero\s+un\s+asesor|un\s+ejecutivo|derivame|"
        r"pas(a|ale|ales)\s+(mi\s+|la\s+)?consulta|consult(a|alo)\s+con\s+el\s+equipo")),
    ("pagos", re.compile(
        r"\bcuota|\bpag(o|ar|ue|os)\b|cuanto\s+debo|mi\s+deuda|estado\s+de\s+cuenta|"
        r"cup[o]n|factura|comprobante|transferenc|adelantar\s+cuota|\bsaldo\b|expensas?|"
        r"donde\s+pago|como\s+pago")),
    ("escritura", re.compile(
        r"escritur|posesi[o]n|\bboleto\b|dominio|mensura|\btitulo\b|papele|documentaci[o]n")),
    ("comercial", re.compile(
        r"quiero\s+comprar|comprar\s+(un|otro)\s+lote|quiero\s+otro\s+lote|lotes?\s+disponible|"
        r"tienen\s+lotes|\bprecio|financiaci[o]n|invertir|cuanto\s+(sale|cuesta|vale)|"
        r"quiero\s+cambiar|se\s+puede\s+modificar|puedo\s+cambiar")),
    ("garantia", re.compile(
        r"garantia|garantizado|esta\s+cubierto|cobertura|que\s+cubre")),
    ("visita", re.compile(
        r"visitar|ir\s+a\s+ver|conocer\s+el\s+(lote|barrio|predio)|puedo\s+ir|"
        r"como\s+llego|donde\s+queda|ubicaci[o]n\s+exacta|dar\s+una\s+vuelta")),
    # Gestion y tramites: se contesta por etapas (hitos del panel). Va antes que
    # "motivo" y "que_falta" para que "que falta de gestion?" no mire la obra.
    ("gestion", re.compile(
        r"\bgestion|\btramite|\bhabilitaci|\bpermisos?\b|\baprobaci")),
    # "por que no hay obras?": el bot no conoce los motivos, los explica el equipo.
    ("motivo", re.compile(
        r"^\W*por\s*que\b|\bpor\s+que\s+(no|todavia|tarda|tardan|esta|estan|hay|sigue|siguen)\b|"
        r"^\W*porque\s+(no|todavia|tarda|tardan)\b|\bmotivo|\brazon\b|a\s+que\s+se\s+debe")),
    ("que_falta", re.compile(
        r"que\s+falta|que\s+queda|que\s+resta|en\s+que\s+estan|que\s+estan\s+haciendo|"
        r"que\s+obras?\s+(falta|quedan|restan)|donde\s+(estan|esta|estamos)|cual\s+es\s+el\s+siguiente|"
        r"proxim[oa]|siguiente\s+paso|algo\s+(debe|tiene\s+que|va\s+a)\s+faltar|debe\s+faltar|"
        r"falta\s+algo|no\s+(esta|llega)\s+al\s+100")),
    ("fecha", re.compile(
        r"cuando|para\s+cuando|\bfecha\b|cuanto\s+falta|en\s+cuanto\s+tiempo|"
        r"falta\s+mucho|falta\s+poco|se\s+entrega|la\s+entrega|terminan|termina\s+la\s+obra")),
    ("gracias", re.compile(
        r"^(gracias|muchas\s+gracias|mil\s+gracias|genial|buenisimo|perfecto|joya|"
        r"de\s+diez|barbaro|excelente|ok\s+gracias|dale\s+gracias)[\s!.]*$")),
]

# palabra del cliente -> (gatillos en el mensaje, fragmentos del nombre del rubro en el panel)
# Los gatillos son comienzos de palabra ("paviment" -> pavimento, pavimentacion),
# no texto suelto: asi "aguardo" no es agua ni "gastos" es gas. Los que terminan
# en "=" tienen que ser la palabra entera (con plural). No usar "cerca": casi
# siempre es "cerca de" (distancia), no un cerco.
_RUBROS = {
    "agua":      (["agua="], ["agua"]),
    "luz":       (["luz=", "luces=", "electri", "alumbrad", "energia", "clesa"],
                  ["electric", "alumbrad", "clesa", "transformador"]),
    "gas":       (["gas="], ["gas"]),
    "cloacas":   (["cloaca"], ["cloacal", "cloaca"]),
    "calles":    (["calle", "asfalt", "paviment", "camino", "ripio", "cordon", "cuneta"],
                  ["calzad", "paviment", "asfalt", "cordon", "cuneta", "enripi"]),
    "pluviales": (["pluvial", "desague", "drenaje", "zanjeo", "inundac"],
                  ["pluvial", "desague", "drenaje", "hidraulic"]),
    "verde":     (["plaza", "espacio verde", "arbol", "forestac", "parque"],
                  ["plaza", "espacio verde", "forestac", "parquiz"]),
    "señales":   (["cartel", "senializ", "senaliz", "nomenclatura"],
                  ["senaliz", "cartel", "nomenclatura"]),
    "cerramientos": (["cerco", "alambr", "reja", "cerramiento", "valla"],
                     ["alambr", "reja", "cerco", "cerramiento", "valla"]),
    "conexiones": (["conexion", "cañeria", "desague interno", "tuber", "instalacion hidra"],
                   ["conexion", "cañeria", "tuber", "instalacion"]),
}


def _gatillo_rx(g: str) -> str:
    if g.endswith("="):
        return r"\b" + re.escape(_n(g[:-1])) + r"(e?s)?\b"
    return r"\b" + re.escape(_n(g))


# (regex de gatillos, fragmentos normalizados) por rubro, compilado una sola vez.
_RUBROS_RX = [
    (re.compile("|".join(_gatillo_rx(g) for g in gatillos)), [_n(f) for f in frags])
    for gatillos, frags in _RUBROS.values()
]


def _grupos_rubro(text: str) -> list:
    """Fragmentos de rubros del panel que corresponden a lo que menciona el mensaje."""
    t = _n(text)
    return [frags for rx, frags in _RUBROS_RX if rx.search(t)]

_SIN_FECHA = [
    "Sobre fechas de entrega no te puedo confirmar nada desde acá: no las manejo y no quiero pasarte una incorrecta. Lo que sí te cuento es cómo viene: {resumen}. Apenas el equipo tenga una fecha firme, te la pasan por este mismo medio.",
    "No te doy una fecha exacta porque no la tengo. El estado de hoy es el siguiente: {resumen}. Cuando el equipo defina la entrega, te avisan por acá.",
    "Te soy sincero: no confirmo fechas desde el chat. Hoy está así: {resumen}. El equipo te confirma la fecha cuando esté cerrada.",
]
_RECLAMO = [
    "Te entiendo, y lamento la demora. Le paso tu mensaje al equipo ahora mismo. Tu número de ticket es {ticket}.",
    "Entiendo tu reclamo y tenés razón. Ya lo derivo al equipo. Tu número de ticket es {ticket}.",
    "Lamento que estés pasando por esto. Le paso tu mensaje al equipo. Tu número de ticket es {ticket}.",
]
_HUMANO = [
    "Dale, le paso tu consulta al equipo para que te contacte una persona. Tu número de ticket es {ticket}.",
    "Sin problema, esto lo sigue una persona del equipo. Tu número de ticket es {ticket}.",
]
_PAGOS = [
    "Con las cuotas y los pagos te ayuda el área de administración. Ya les paso tu consulta. Tu número de ticket es {ticket}.",
    "Los temas de pagos los maneja el área de administración. Ya les paso tu consulta. Tu número de ticket es {ticket}.",
]
_ESCRITURA = [
    "Los trámites de escritura los lleva el equipo de legales. La gestión va al {gestion}%. Tu número de ticket es {ticket}.",
    "La escritura y la posesión las ve el equipo de legales. Ya les paso tu consulta. Tu número de ticket es {ticket}.",
]
_COMERCIAL = [
    "Para comprar otro lote o hacer cambios, te va a contactar el equipo comercial. Tu número de ticket es {ticket}.",
    "Eso lo ve el equipo comercial. Ya les paso tu consulta. Tu número de ticket es {ticket}.",
]
_GARANTIA = [
    "Los temas de garantía los maneja el equipo. Ya les paso tu consulta. Tu número de ticket es {ticket}.",
    "La garantía es algo que tiene que aclararte el equipo. Ya les paso tu consulta. Tu número de ticket es {ticket}.",
]
_VISITA = [
    "Las visitas las coordina el equipo. Ya les paso tu consulta. Tu número de ticket es {ticket}.",
    "Para ir a ver el lote, la visita la coordina el equipo. Ya les paso tu consulta. Tu número de ticket es {ticket}.",
]
_MOTIVO = [
    "Los motivos no los tengo desde acá, y no quiero decirte algo que no sea así. Le paso tu consulta al equipo para que te lo expliquen. Tu número de ticket es {ticket}.",
    "Eso te lo tiene que explicar el equipo, que sabe el detalle. Ya les paso tu consulta. Tu número de ticket es {ticket}.",
]
_NO_ENTENDI = [
    "No te entendí bien. Puedo contarte cómo viene la obra, el estado de algo puntual (agua, luz, calles, plazas…) o pasarle tu consulta al equipo. ¿Qué necesitás?",
    "Perdón, no me quedó claro. ¿Querés saber cómo viene la obra, cómo está algo puntual como el agua o la luz, o que le pase tu consulta al equipo?",
]
_GRACIAS = [
    "¡De nada! Cualquier cosa, me escribís.",
    "Gracias a vos. Acá estoy para lo que necesites.",
    "Un gusto. Si necesitás algo más sobre el avance, me decís.",
]


def _clasificar(text: str):
    t = _n(text)
    for label, rx in _TEMAS:
        if rx.search(t):
            return label
    return None


def _rubros_mencionados(text: str, cliente: dict):
    """Rubros del panel por los que pregunta el cliente (agua, luz, calles...).
    Devuelve (lista de (nombre, pct), None), (None, mensaje_de_error) o
    (None, None) si no menciona ninguno."""
    grupos = _grupos_rubro(text)
    if not grupos:
        return None, None
    p, err = _panel_de(cliente)
    if err:
        return None, err
    items = {}
    for frags in grupos:
        for r in p.get("obra", []):
            if any(f in _n(r.get("r", "")) for f in frags):
                items[r.get("r")] = r.get("p")
    return (list(items.items()) or None), None


def _estado_rubro(nombre: str, pct) -> str:
    estado_r = ("ya se terminó" if pct == 100
                else "todavía no arrancó" if pct == 0
                else f"va al {pct}%")
    return f"{nombre}: {estado_r}"


def _rubro_reply(items: list) -> str:
    dichos = "; ".join(_estado_rubro(n, p) for n, p in items)
    return "Así viene lo que me preguntás. " + dichos + ". Cualquier otra cosa, me decís."


_SIN_FECHA_RUBRO = [
    "No tengo una fecha confirmada para eso, y no quiero pasarte una incorrecta. Así está hoy. {estado}. Cuando el equipo la defina, te avisan por acá.",
    "Todavía no tengo una fecha exacta. Lo que sí te puedo contar es cómo está hoy. {estado}. Apenas el equipo tenga una fecha firme, te la pasan por este mismo medio.",
]


def _fecha_rubro_reply(items: list) -> str:
    """'¿Para cuándo las plazas?': sin fecha, pero con el estado de ESE rubro."""
    if all(p == 100 for _, p in items):
        nombres = _enumerar([n for n, _ in items])
        verbo = "ya se terminó" if len(items) == 1 else "ya se terminaron"
        return f"¡Buena noticia! {nombres} {verbo}. Cualquier otra cosa, me decís."
    estado = "; ".join(_estado_rubro(n, p) for n, p in items)
    return random.choice(_SIN_FECHA_RUBRO).format(estado=estado)


def _fecha_reply(cliente: dict) -> str:
    p, err = _panel_de(cliente)
    if err:
        return err
    resumen = (f"la gestión y los trámites están al {p.get('avanceGestion', '?')}%, "
               f"y la obra, al {p.get('avanceObra', '?')}%")
    return random.choice(_SIN_FECHA).format(resumen=resumen)


# Etapa de gestion del panel -> como se la nombramos al cliente ("las etapas
# ambiental, hidrica y de cierre"). Las que no esten aca van como "de <etapa>".
_ETAPA_CLIENTE = {
    "admisibilidad": "de admisibilidad", "ambiental": "ambiental", "hidrico": "hídrica",
    "electrico": "eléctrica", "convenio": "de convenio urbanístico", "urbanismo": "urbanística",
    "vial": "vial", "gas": "de gas", "cierre": "de cierre",
}


def _etapa(nombre: str) -> str:
    return _ETAPA_CLIENTE.get(_n(nombre), "de " + (nombre or "").strip().lower())


def _etapas(etapas: list, singular: str, plural: str) -> str:
    """'Ya se completó la etapa ambiental.' / 'Ya se completaron las etapas ambiental y de cierre.'"""
    if len(etapas) == 1:
        return f"{singular} la etapa {etapas[0]}."
    return f"{plural} las etapas {_enumerar(etapas)}."


def _gestion_reply(cliente: dict, p: dict = None) -> str:
    """Estado de la gestion por etapas, a partir de los hitos del panel. Una etapa
    esta completa si todos sus tramites estan 'done' (o 'na' = no corresponde), en
    tramite si alguno esta 'proc'/'urgent', y programada si solo le quedan 'prog'.
    Nunca se muestran siglas, expedientes ni 'pendientes' (son notas internas)."""
    if p is None:
        p, err = _panel_de(cliente)
        if err:
            return err
    pct = p.get("avanceGestion", "?")
    partes = [f"La gestión y los trámites de {p['nombre']} están al {pct}%."]

    estados = {}  # etapa -> estados de sus tramites, en el orden del panel
    for h in p.get("hitos") or []:
        if h.get("est") != "na":
            estados.setdefault(_etapa(h.get("etapa")), []).append(h.get("est"))
    hechas = [e for e, ss in estados.items() if all(s == "done" for s in ss)]
    en_tramite = [e for e, ss in estados.items() if any(s in ("proc", "urgent") for s in ss)]
    programadas = [e for e, ss in estados.items() if e not in hechas and e not in en_tramite]

    if not estados:
        partes.append("Todavía no tengo cargado el detalle de los trámites de este barrio.")
    if hechas:
        partes.append(_etapas(hechas, "Ya se completó", "Ya se completaron"))
    if en_tramite:
        partes.append(_etapas(en_tramite, "Está en trámite", "Están en trámite"))
    if programadas:
        partes.append(_etapas(programadas, "Está programada", "Están programadas"))
    if estados and not en_tramite and not programadas and pct != 100:
        partes.append("Las etapas principales ya están completas; lo que resta es el cierre "
                      "administrativo final.")
    if pct != 100:
        partes.append("Si querés más detalle, pedime que le pase tu consulta al equipo.")
    return " ".join(partes)


def _que_falta(cliente: dict) -> str:
    p, err = _panel_de(cliente)
    if err:
        return err
    if not p.get("obra"):  # el panel no tiene rubros cargados para este barrio
        if not p.get("avanceObra"):
            return _SIN_OBRA + " " + _gestion_reply(cliente, p)
        return ("Todavía no tengo cargado el detalle de la obra por rubro. Si querés, "
                "le paso tu consulta al equipo.")
    en_curso = [r.get("r", "") for r in p.get("obra", []) if r.get("p") != 100]
    if not en_curso and p.get("avanceGestion") != 100:
        # la obra esta terminada: lo que falta es gestion
        return "La obra ya está terminada. " + _gestion_reply(cliente, p)
    if not en_curso:
        return ("Por lo que tengo, ya está todo terminado. Si falta algo puntual, "
                "me decís y lo consulto con el equipo.")
    verbo = "está" if len(en_curso) == 1 else "están"
    return (f"Ahora {verbo} en curso: " + _enumerar(en_curso) +
            ". El resto de los rubros ya están terminados.")


def _generar_ticket_id() -> str:
    """Genera ID único: 3 letras + 6 dígitos (sin repetir)."""
    import random
    import string
    while True:
        codigo = ''.join(random.choices(string.ascii_uppercase, k=3)) + str(random.randint(100000, 999999))
        # Verificar que no existe en Redis
        try:
            if not (UPSTASH_URL and UPSTASH_TOKEN):
                return codigo  # Sin Redis, no validar
            existe = _redis("SISMEMBER", "tickets_asignados", codigo)
            if not existe:
                _redis("SADD", "tickets_asignados", codigo)
                return codigo
        except Exception:
            return codigo  # Si falla Redis, devolver igual


def _registrar(numero: str, cliente: dict, categoria: str, texto: str) -> str:
    """Crea mini-ticket y lo guarda en Redis para que el equipo lo procese.
    Asigna token único al cliente. Retorna el ticket_id."""
    quien = f"{cliente.get('Apellido', '')} {cliente.get('Nombre', '')}".strip() or "sin identificar"
    ticket_id = _generar_ticket_id()

    logger.info(f"DERIVACION [{categoria}] {ticket_id} | {numero} ({quien} - {cliente.get('Proyecto', '?')} "
          f"lote {cliente.get('Lote', '?')} mz {cliente.get('Manzana', '?')}): {texto!r}")

    if UPSTASH_URL and UPSTASH_TOKEN:
        # Una línea con todo: ticket-categoria, cliente, ubicación, teléfono, motivo
        proyecto = cliente.get('Proyecto', '?')
        lote = cliente.get('Lote', '?')
        manzana = cliente.get('Manzana', '?')
        resumen = f"[{ticket_id}-{categoria.upper()}] {quien} ({proyecto}, lote {lote}, mz {manzana}) {numero} → {texto}"
        try:
            _redis("RPUSH", "derivaciones", resumen)
        except Exception as e:
            logger.error(f"Redis RPUSH fallo: {e}")

    return ticket_id


_DERIVA = {
    "reclamo": _RECLAMO, "humano": _HUMANO, "pagos": _PAGOS,
    "escritura": _ESCRITURA, "comercial": _COMERCIAL, "visita": _VISITA, "garantia": _GARANTIA,
    "motivo": _MOTIVO,
}

# Pide explicitamente el avance. Lo que no entra aca ni en ningun tema recibe
# _NO_ENTENDI en vez de un "sigue todo igual" que no tiene nada que ver.
_PIDE_AVANCE = re.compile(
    r"novedad|avance|avanz|como\s+(viene|va|anda|esta|estan|sigue|siguen|vamos)|\bobras?\b|"
    r"\bestado\b|que\s+hay|contame|actualiz|progreso|\binfo|quiero\s+saber|saber\s+(de|del|como)")

# Cliente ya identificado que quiere consultar por otro lote suyo.
_OTRO_LOTE = re.compile(
    r"tengo\s+(otro|otros|mas\s+de\s+un|dos|tres|varios)\s+lotes?|(mi|el)\s+otro\s+lote|"
    r"otro\s+de\s+mis\s+lotes|tambien\s+tengo\s+(un\s+)?lote|(consultar|preguntar)\s+por\s+otro\s+lote")

# Opt-out: el cliente pide no ser contactado. Politica de WhatsApp Business.
_BAJA = re.compile(
    r"^\s*baja\s*$|^\s*stop\s*$|dar(me)?\s+de\s+baja|pedir\s+la\s+baja|desuscri|unsubscribe|"
    r"no\s+me\s+(contacten|escrib\w*|manden|molesten|hablen)|"
    r"no\s+quiero\s+que\s+me\s+(contacten|escriban|hablen|manden)|"
    r"dejen\s+de\s+(escribir|contactar|molestar|mandar)|sacame\s+de\s+la\s+lista|"
    r"no\s+me\s+manden\s+mas", re.I)
# Volver despues de una baja: intencion clara de retomar.
_VUELVE = re.compile(r"^\s*(hola|buenas|buen\s?dia|alta|volver|reactiv|quiero\s+(saber|consultar)|consulta)\b", re.I)


def _entendible(text_in: str) -> bool:
    """El mensaje trae algo que el bot sabe contestar (tema, rubro o avance)."""
    t = _n(text_in)
    return bool(_clasificar(text_in) or _grupos_rubro(text_in) or _PIDE_AVANCE.search(t)
                or _PIDE_DETALLE.search(text_in))


def _cambio_de_lote(text_in: str, estado: dict):
    """Cliente ya identificado que pregunta por OTRO barrio/lote ("quiero saber de
    cepe", "tengo otro lote"). Si en ese barrio hay un titular con un nombre que
    dijo en los ultimos mensajes, pasa a ese lote. Devuelve el texto a responder,
    o None si el mensaje no es un cambio de lote (se sigue con el flujo normal).
    estado["cambio"]: None = nada pendiente, [] = falta el barrio, [..] = barrios
    esperando el nombre del titular."""
    cliente = estado["cliente"]
    pendiente = estado.get("cambio")
    nombrados = clientes.match_proyectos(text_in)
    if cliente.get("Proyecto") in nombrados:  # nombro su propio barrio: no es un cambio
        estado["cambio"] = None
        return None
    pr = nombrados

    if not pr and pendiente is None:
        if _OTRO_LOTE.search(_n(text_in)):
            estado["cambio"] = []
            return ("¡Dale! ¿En qué barrio está el otro lote? Pasame el barrio y el nombre "
                    "y apellido del titular.")
        return None

    proyectos = pr or pendiente
    if not proyectos:  # esperabamos el barrio y no vino: seguimos normal
        estado["cambio"] = None
        return None

    filas = clientes.buscar_por_nombre(proyectos, estado.get("recientes", ""))
    if filas and clientes.misma_persona(filas):
        estado["cambio"] = None
        nuevo = _cliente_de(filas)
        estado["cliente"] = nuevo
        nom = _nombre(nuevo)
        hola = f"¡Listo, {nom}!" if nom else "¡Listo!"
        return (f"{hola} Ahora te ubiqué en {_barrio(nuevo)}.\n\n"
                + _avance_para(nuevo, estado, forzar=True))

    barrio = _proyecto_lindo(proyectos[0])
    if pendiente and not pr:
        # ya le pedimos el nombre y no aparece: cancelamos y, si el mensaje era solo
        # el nombre, se lo decimos; si traia otra consulta, la contestamos normal.
        estado["cambio"] = None
        if _entendible(text_in):
            return None
        return (f"No encuentro a ese titular en {barrio}. Si querés, probá de nuevo con "
                f"el barrio y el nombre completo. Mientras tanto, seguimos con lo de "
                f"{_barrio(cliente)}.")

    estado["cambio"] = proyectos
    if filas:
        return PREGUNTA_NOMBRE_COMPLETO
    return f"Para consultar por {barrio}, pasame el nombre y apellido del titular de ese lote."


def _responder(text_in: str, estado: dict, numero: str, reengancha: bool = False):
    if _BAJA.search(_n(text_in)):
        estado["baja"] = True
        return ("Listo, no te escribo más por acá. Si más adelante necesitás algo sobre el "
                "avance de tu lote, mandame un «hola» y seguimos.")
    if estado.get("baja"):
        if not _VUELVE.search(_n(text_in)):
            return None  # pidio no ser contactado: silencio total
        estado["baja"] = False
        reengancha = bool(estado.get("cliente"))  # lo tratamos como que vuelve

    if estado["cliente"] is None:
        cliente, pregunta = _identificar(text_in, estado)
        if cliente is None:
            if pregunta and _clasificar(text_in) == "reclamo":
                _registrar(numero, {}, "reclamo", text_in)
                return ("Te entiendo, y lamento la situación. Para derivarlo bien, necesito "
                        "ubicarte: pasame tu nombre, apellido y el barrio.")
            return pregunta  # texto a preguntar, o None para no responder
        estado["cliente"] = cliente
        estado["recientes"] = estado["ident"].get("texto", "")
        return _saludo(cliente) + "\n\n" + _avance_para(estado["cliente"], estado, forzar=True)

    # Ultimos mensajes juntos: el nombre del titular de otro lote puede venir en un
    # mensaje y el barrio en otro.
    estado["recientes"] = (estado.get("recientes", "") + " | " + text_in)[-300:]
    cambio = _cambio_de_lote(text_in, estado)
    if cambio:
        return cambio

    cliente = estado["cliente"]
    # El "te paso el detalle?" vale solo para el mensaje siguiente. _avance_para lo
    # vuelve a activar si corresponde.
    ofrecido = estado.get("ofreci_detalle", False)
    estado["ofreci_detalle"] = False

    # Si vuelve tras una pausa larga (o un redeploy), se re-presenta y le cuenta
    # SOLO lo que cambio desde la ultima vez (o que no hubo novedades), sin repetir
    # todo el detalle.
    if reengancha:
        return _rehola(cliente) + "\n\n" + _avance_para(cliente, estado, forzar=False)

    # "dale/si/porfa" despues de que ofrecimos pasar el detalle
    if ofrecido and _AFIRMA.search(text_in) and not _PIDE_DETALLE.search(text_in):
        return _avance_para(cliente, estado, forzar=True)

    # Primero lo que se deriva al equipo (reclamo, pagos, etc.): "hace un año que
    # espero el agua" es un reclamo aunque nombre un rubro.
    tema = _clasificar(text_in)
    if tema in _DERIVA:
        ticket_id = _registrar(numero, cliente, tema, text_in)
        msg = random.choice(_DERIVA[tema])
        if tema == "escritura":
            p, _ = _panel_de(cliente)
            msg = msg.format(gestion=p.get("avanceGestion", "?") if p else "?", ticket=ticket_id)
        else:
            msg = msg.format(ticket=ticket_id)
        return msg

    if tema == "gestion":
        return _gestion_reply(cliente)

    # Pregunta por un rubro puntual. Si ademas pregunta "cuando", combinamos: sin
    # fecha, pero con el estado de ESE rubro (no el resumen general).
    items, err = _rubros_mencionados(text_in, cliente)
    if err:
        return err
    if items:
        return _fecha_rubro_reply(items) if tema == "fecha" else _rubro_reply(items)

    if tema == "fecha":
        return _fecha_reply(cliente)
    if tema == "que_falta":
        return _que_falta(cliente)
    if tema == "gracias":
        return random.choice(_GRACIAS)

    # Nombrar su propio barrio ("quiero saber de cepe") es pedir el detalle de ese barrio.
    propio = cliente.get("Proyecto") in clientes.match_proyectos(text_in)
    forzar = bool(_PIDE_DETALLE.search(text_in)) or propio
    if forzar or _PIDE_AVANCE.search(_n(text_in)):
        return _avance_para(cliente, estado, forzar=forzar)
    return random.choice(_NO_ENTENDI)


def build_reply(text_in: str, from_number: str):
    """None significa que el bot no contesta nada esta vez."""
    ahora = time.time()
    estado = historial.get(from_number) or cargar_estado(from_number) or _estado_nuevo()
    if estado.get("cliente"):  # estados viejos en Redis guardaban la fila entera
        estado["cliente"] = _recortar(estado["cliente"])
    # Reenganche: cliente ya identificado que vuelve a escribir despues de un rato.
    # Se mide por tiempo, no por memoria del proceso, asi funciona igual tras un
    # redeploy o cuando Render duerme el servicio.
    reengancha = bool(estado.get("cliente")) and (ahora - estado.get("visto", 0) > REENGANCHE_GAP)
    # Reset de fallos: si pasan 5 min sin intentos, le damos una nueva oportunidad
    if ahora - estado.get("visto", 0) > RESET_FALLOS_GAP:
        estado["fallos"] = 0
    estado["visto"] = ahora
    historial[from_number] = estado

    respuesta = _responder(text_in, estado, from_number, reengancha)

    # Loguear mensaje en historial
    if "_chat_log" not in estado:
        estado["_chat_log"] = []
    estado["_chat_log"].append({"tipo": "cliente", "texto": text_in})
    if respuesta:
        estado["_chat_log"].append({"tipo": "bot", "texto": respuesta})

    guardar_estado(from_number, estado)
    return respuesta


def send_whatsapp_message(to: str, text: str):
    resp = requests.post(
        GRAPH_URL,
        headers={"Authorization": f"Bearer {WHATSAPP_TOKEN}"},
        json={"messaging_product": "whatsapp", "to": to, "text": {"body": text}},
        timeout=15,
    )
    if resp.status_code >= 400:
        logger.error(f"ERROR al enviar a WhatsApp ({resp.status_code}): {resp.text}")
    else:
        logger.info(f"Mensaje enviado a {to}")


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        params = parse_qs(urlparse(self.path).query)
        challenge = verify_challenge(params, VERIFY_TOKEN)
        if challenge is not None:
            self.send_response(200)
            self.end_headers()
            self.wfile.write(challenge.encode())
        else:
            self.send_response(403)
            self.end_headers()

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(length) or b"{}")
        self.send_response(200)
        self.end_headers()

        parsed = parse_incoming(body)
        if parsed is None:
            return  # eventos que no son mensajes de texto (status, entregado, etc.)
        from_number, text_in, msg_id = parsed

        if _ya_procesado(msg_id):
            logger.info(f"Webhook duplicado ignorado: {from_number} ({msg_id})")
            return

        logger.info(f"Mensaje recibido de {from_number}: {text_in!r}")
        reply = build_reply(text_in, from_number)
        if reply is None:
            logger.info(f"Sin respuesta para {from_number} (ya se intento varias veces)")
            return
        time.sleep(random.uniform(4, 9))  # ponytail: delay fijo random, no simula "escribiendo..." real
        send_whatsapp_message(from_number, reply)

    def log_message(self, format, *args):
        pass  # silencia el log de acceso por request


def run(port: int = None):
    port = port or int(os.environ.get("PORT", 8000))  # Render/Railway asignan el puerto via $PORT
    logger.info(f"Escuchando en el puerto {port}... (Ctrl+C para cortar)")
    HTTPServer(("0.0.0.0", port), Handler).serve_forever()


def selftest():
    fake = [
        {"Apellido": "Gomez", "Nombre": "Ana Maria", "Proyecto": "CAMPO MADERO - IBARLUCEA", "Lote": "45", "Manzana": "G"},
        {"Apellido": "Perez", "Nombre": "Juan Carlos", "Proyecto": "CAMPO MADERO - IBARLUCEA", "Lote": "45", "Manzana": "G"},
        {"Apellido": "Ruiz", "Nombre": "Sol", "Proyecto": "VITTA URBANO", "Lote": "3", "Manzana": "B"},
        {"Apellido": "Martinez", "Nombre": "Mariano", "Proyecto": "COMUNIDAD EVOLUTIVA - PUEBLO ESTHER",
         "Lote": "9", "Manzana": "C", "DNI": "123", "Email": "x@x.com", "Domicilio": "Calle 1"},
        {"Apellido": "Perez", "Nombre": "Juan Carlos", "Proyecto": "COMUNIDAD EVOLUTIVA - PUEBLO ESTHER",
         "Lote": "7", "Manzana": "B"},
        {"Apellido": "Suarez", "Nombre": "Luisina", "Proyecto": "TIERRA DE AUTORES - PUEBLO ESTHER",
         "Lote": "5", "Manzana": "A"},
    ]
    orig_padron = clientes._padron
    orig_projs = panel_sync.get_projects
    clientes._padron = lambda: fake
    panel_sync.get_projects = lambda: [{
        "nombre": "Campo Madero", "loc": "Ybarlucea", "avanceGestion": 100, "avanceObra": 97,
        "obra": [{"r": "Redes", "p": 100}, {"r": "Pavimento", "p": 40}],
    }, {
        "nombre": "CEPE", "loc": "Pueblo Esther", "avanceGestion": 4, "avanceObra": 0, "obra": [],
        "hitos": [
            {"etapa": "Ambiental", "nombre": "CAT", "est": "done", "exp": "EX-123"},
            {"etapa": "Hídrico", "nombre": "CH1", "est": "done", "exp": "01801"},
            {"etapa": "Hídrico", "nombre": "CH2", "est": "urgent", "exp": "01802"},
            {"etapa": "Cierre", "nombre": "Inscripción Catastro", "est": "prog"},
            {"etapa": "Gas", "nombre": "Factibilidad", "est": "na"},
        ],
        "pendientes": [{"titulo": "NOTA INTERNA SECRETA"}],
    }, {
        "nombre": "Tierra de Autores", "avanceGestion": 99, "avanceObra": 100,
        "obra": [{"r": "Calzadas", "p": 100}, {"r": "Red de Agua", "p": 100}],
        "hitos": [{"etapa": "Ambiental", "nombre": "EIA", "est": "done"},
                  {"etapa": "Hídrico", "nombre": "CH1", "est": "na"},
                  {"etapa": "Cierre", "nombre": "Inscripción Catastro", "est": "done"}],
    }]
    try:
        n = "5493410000001"
        historial.pop(n, None)
        assert "barrio" in build_reply("hola", n).lower()
        assert "apellido" in build_reply("soy de campo madero 1", n).lower()
        r = build_reply("juan perez", n)
        assert "Juan" in r and "97" in r
        assert r.startswith("¡Hola, Juan! Ya te ubiqué en Campo Madero.")
        assert "lote" not in r.lower() and "manzana" not in r.lower()  # nunca se le dice
        assert build_reply("hay alguna novedad?", n) in _SIN_NOVEDAD
        # tras el "te paso el detalle?", un "dale" solo alcanza para forzarlo
        assert "97" in build_reply("dale porfa", n)
        assert build_reply("y, como viene?", n) in _SIN_NOVEDAD
        assert "97" in build_reply("me pasas el detalle completo?", n)  # palabra clave

        n2 = "5493410000002"
        historial.pop(n2, None)
        build_reply("vitta urbano", n2)
        assert "todavía no tengo" in build_reply("sol ruiz", n2).lower()

        # nombre primero, barrio despues (en otro mensaje)
        n5 = "5493410000005"
        historial.pop(n5, None)
        assert "barrio" in build_reply("hola, soy Ana Gómez", n5).lower()
        assert "Ana" in build_reply("campo madero 1", n5)

        # un lote ya no alcanza para identificarse
        n6 = "5493410000006"
        historial.pop(n6, None)
        build_reply("campo madero 1 lote 45 mz G", n6)
        assert historial[n6]["cliente"] is None

        n3 = "5493410000003"
        historial.pop(n3, None)
        respuestas = [build_reply("no se, cualquier cosa rara", n3) for _ in range(6)]
        assert respuestas[-1] is None

        n4 = "5493410000004"
        historial.pop(n4, None)
        build_reply("campo madero 1", n4)
        assert "no te encuentro" in build_reply("pedro gonzalez", n4).lower()

        # el estado tiene que sobrevivir un round-trip por JSON (asi se persiste en
        # Redis). Si el snapshot volviera como tupla vs lista, "sigue igual" se
        # rompe y siempre repetiria el detalle completo.
        historial.pop(n, None)
        for m in ["campo madero 1", "juan perez"]:
            build_reply(m, n)
        revivido = json.loads(json.dumps(historial[n]))
        historial[n] = revivido
        assert build_reply("novedades?", n) in _SIN_NOVEDAD

        # Reenganche SIN cambios: se re-presenta y dice que no hubo novedades,
        # NO repite todo el detalle.
        guardado = json.loads(json.dumps(historial[n]))
        guardado["visto"] = 0            # ultima charla hace rato
        historial.pop(n, None)
        orig_cargar = cargar_estado
        globals()["cargar_estado"] = lambda num, _g=guardado: json.loads(json.dumps(_g)) if num == n else None
        try:
            r = build_reply("hola, alguna novedad?", n)
        finally:
            globals()["cargar_estado"] = orig_cargar
        assert r.startswith(("¡Hola", "¡Buenas")) and "Campo Madero" in r
        assert "lote" not in r.lower()
        assert r.split("\n\n", 1)[1] in _SIN_NOVEDAD   # no repitio el detalle
        # ya en RAM y recien visto: el siguiente mensaje no vuelve a presentarse
        assert not build_reply("y ahora?", n).startswith(("¡Hola", "¡Buenas"))

        # Reenganche CON cambios: dice que se movio, no repite todo.
        guardado2 = json.loads(json.dumps(historial[n]))
        guardado2["visto"] = 0
        guardado2["proyectos"]["Campo Madero"] = {
            "gestion": 90, "obra": 80, "rubros": {"Redes": 100, "Pavimento": 20}}
        historial.pop(n, None)
        globals()["cargar_estado"] = lambda num, _g=guardado2: json.loads(json.dumps(_g)) if num == n else None
        try:
            r2 = build_reply("hola, hay novedades?", n)
        finally:
            globals()["cargar_estado"] = orig_cargar
        assert "80%" in r2 and "97%" in r2          # obra 80 -> 97
        assert "avanzó Pavimento" in r2             # rubro 20 -> 40

        # --- temas de atencion al cliente ---
        assert _clasificar("para cuando estaria todo?") == "fecha"
        assert _clasificar("hace 2 años que vienen pedaleando la entrega") == "reclamo"
        assert _clasificar("esto es una verguenza") == "reclamo"
        assert _clasificar("hace meses que espero las plazas") == "reclamo"
        assert _clasificar("hace tiempo que nadie hace nada") == "reclamo"
        assert _clasificar("quiero hablar con una persona") == "humano"
        assert _clasificar("cuando puedo escriturar?") == "escritura"
        assert _clasificar("cuanto debo de cuotas?") == "pagos"
        assert _clasificar("tienen otros lotes disponibles?") == "comercial"
        assert _clasificar("puedo ir a ver el lote?") == "visita"
        assert _clasificar("que falta por hacer?") == "que_falta"
        assert _clasificar("donde estan?") == "que_falta"
        assert _clasificar("gracias!") == "gracias"
        assert _clasificar("tiene garantia?") == "garantia"
        assert _clasificar("puedo cambiar el color?") == "comercial"
        assert _clasificar("como viene la obra?") is None

        nc = "5493410000009"
        historial.pop(nc, None)
        build_reply("campo madero 1, soy juan carlos perez", nc)  # identificado
        assert "fecha" in build_reply("para cuando entregan?", nc).lower()
        assert "97" in build_reply("para cuando entregan?", nc)  # da el avance, nunca la fecha
        assert "40%" in build_reply("como viene el pavimento?", nc)  # rubro puntual
        assert "equipo" in build_reply("tiene garantia?", nc).lower()  # derivacion a garantia

        # rubro + "cuando": no repite el estado a secas, aclara que no hay fecha
        r_como = build_reply("las calles que tal estan?", nc)
        r_cuando = build_reply("alguna idea de cuando estarian las calles?", nc)
        assert "40%" in r_como and "40%" in r_cuando and r_como != r_cuando
        assert "fecha" in r_cuando.lower()
        # rubros: palabra entera o comienzo de palabra, nunca texto suelto
        assert _grupos_rubro("queda cerca de rosario?") == []
        assert _grupos_rubro("aguardo respuesta") == []
        assert _grupos_rubro("tengo muchos gastos") == []
        assert _grupos_rubro("como viene el agua?") == [["agua"]]
        assert _grupos_rubro("no hay luces en la calle")          # luz y calles
        assert _grupos_rubro("y la cañería?") == [["conexion", "caneria", "tuber", "instalacion"]]
        assert _grupos_rubro("los cercos perimetrales")
        assert _fecha_rubro_reply([("Red de Agua", 100)]).startswith("¡Buena noticia! Red de Agua ya se terminó")
        # reclamo que nombra un rubro: se deriva con ticket, no se contesta el %
        r_rec = build_reply("hace un año que espero el pavimento", nc)
        assert "ticket" in r_rec and "40%" not in r_rec

        grabado = []
        orig_url, orig_tok, orig_redis = UPSTASH_URL, UPSTASH_TOKEN, _redis
        globals().update(UPSTASH_URL="http://x", UPSTASH_TOKEN="x",
                         _redis=lambda *c: grabado.append(c))
        try:
            rr = build_reply("hace un año que espero, es una verguenza", nc)
        finally:
            globals().update(UPSTASH_URL=orig_url, UPSTASH_TOKEN=orig_tok, _redis=orig_redis)
        assert "equipo" in rr.lower()
        assert any(c[0] == "RPUSH" and c[1] == "derivaciones" for c in grabado)

        # --- opt-out ---
        nb = "5493410000010"
        historial.pop(nb, None)
        build_reply("juan perez de campo madero 1", nb)  # identificado
        assert "no te escribo más" in build_reply("no me contacten mas por favor", nb).lower()
        assert build_reply("hay novedades?", nb) is None       # silencio
        assert build_reply("gracias igual", nb) is None
        r = build_reply("hola, quiero saber de mi lote", nb)    # vuelve
        assert r is not None and "Campo Madero" in r
        assert build_reply("BAJA", nb).lower().startswith("listo")  # una sola palabra tambien

        # --- conversacion real reportada: otro barrio, otro lote, "por que", etc. ---
        nm = "5493410000011"
        historial.pop(nm, None)
        build_reply("hola, campo madero 1 juan perez", nm)
        assert "ticket" in build_reply("por qué no hay obras?", nm)            # motivo -> equipo
        assert build_reply("es la primera vez que hablo", nm) in _NO_ENTENDI   # no "sigue igual"
        r = build_reply("tengo otro lote", nm)
        assert "barrio" in r and "ticket" not in r                             # no es comercial
        r = build_reply("cepe", nm)                                            # su nombre ya lo dijo
        assert r.startswith("¡Listo, Juan! Ahora te ubiqué en CEPE.") and "todavía no arrancaron" in r
        assert historial[nm]["cliente"]["Proyecto"] == "COMUNIDAD EVOLUTIVA - PUEBLO ESTHER"
        assert "no arrancaron" in build_reply("que falta?", nm)               # sin rubros: no "todo terminado"
        # vuelve a su barrio original nombrandolo
        assert "Ahora te ubiqué en Campo Madero" in build_reply("y campo madero 1?", nm)

        # otro titular en otro barrio: nombre y barrio en mensajes separados
        nx = "5493410000012"
        historial.pop(nx, None)
        build_reply("ana gomez, campo madero 1", nx)   # Ana no tiene lote en CEPE
        assert "pasame el nombre y apellido" in build_reply("quiero saber de cepe", nx)
        r = build_reply("mariano martinez", nx)
        assert "Mariano" in r and "CEPE" in r
        # solo se guardan los datos necesarios del titular (nada de DNI, email, etc.)
        assert set(historial[nx]["cliente"]) == set(_CAMPOS_CLIENTE)
        # nombre que no existe en ese barrio: avisa y sigue con el barrio actual
        assert "pasame el nombre" in build_reply("quiero saber de campo madero 2", nx)
        assert "No encuentro a ese titular" in build_reply("pedro gonzalez", nx)
        assert historial[nx]["cliente"]["Nombre"] == "Mariano"
        assert "CEPE" in build_reply("quiero saber de cepe", nx)   # su propio barrio: detalle
        assert build_reply("pasame", nx) not in _NO_ENTENDI

        # --- gestion por etapas (conversacion real reportada) ---
        ng = "5493410000013"
        historial.pop(ng, None)
        build_reply("luisina suarez, tierra de autores", ng)
        r = build_reply("que falta de gestion?", ng)
        assert "99%" in r and "ya está todo terminado" not in r.lower()
        assert "Ya se completaron las etapas ambiental y de cierre." in r
        assert "hídrica" not in r                                   # solo tenia 'na'
        assert "cierre administrativo" in r
        r = build_reply("esta al 99, algo debe faltar", ng)
        assert r.startswith("La obra ya está terminada.") and "99%" in r
        assert "99%" in build_reply("la gestion y tramites quiero saber", ng)
        assert "ticket" in build_reply("pasale mi consulta al equipo", ng)

        historial.pop(ng, None)
        build_reply("mariano martinez, cepe", ng)
        r = build_reply("como vienen los tramites?", ng)
        assert "Ya se completó la etapa ambiental." in r
        assert "Está en trámite la etapa hídrica." in r               # 'urgent' -> en tramite
        assert "Está programada la etapa de cierre." in r
        assert "gas" not in r                                        # 'na' no se muestra
        for interno in ("CAT", "CH2", "EX-123", "01802", "SECRETA", "urgent"):
            assert interno not in r                                  # nada interno al cliente
        assert "hídrica" in build_reply("que falta?", ng)             # sin rubros: gestion

        # --- deduplicacion por id de mensaje (wamid) ---
        def payload(wamid, texto):
            return {"entry": [{"id": "WABA_ID", "changes": [{"value": {"messages": [
                {"from": "549341", "id": wamid, "text": {"body": texto}}]}}]}]}
        assert parse_incoming(payload("wamid.A", "hola")) == ("549341", "hola", "wamid.A")
        assert parse_incoming({"entry": [{"changes": [{"value": {"statuses": []}}]}]}) is None
        webhooks_procesados.clear()
        assert not _ya_procesado("wamid.A")   # primera vez
        assert _ya_procesado("wamid.A")       # reenvio de Meta
        assert not _ya_procesado("wamid.B")   # mismo texto otro dia = otro wamid
        assert not _ya_procesado("")          # sin id: se responde
        for i in range(DEDUP_MAX + 10):
            _ya_procesado(f"wamid.{i}")
        assert len(webhooks_procesados) == DEDUP_MAX
        assert not _ya_procesado("wamid.A")   # el mas viejo ya salio de la lista
    finally:
        webhooks_procesados.clear()
        clientes._padron = orig_padron
        panel_sync.get_projects = orig_projs
        historial.clear()
    logger.info("selftest OK")


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--selftest":
        selftest()
        sys.exit(0)
    if not VERIFY_TOKEN:
        raise SystemExit("Falta la variable de entorno VERIFY_TOKEN")
    run()
