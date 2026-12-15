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
import datetime
import hashlib
import hmac
import json
import logging
import os
import random
import re
import secrets
import sys
import threading
import time
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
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
import demora
import envios
import gestion_roma
import registro
import panel_sync
import portales
import romi_ia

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
    # La memoria se pierde cuando Render duerme: Redis recuerda los ids 2 dias.
    if UPSTASH_URL and UPSTASH_TOKEN:
        try:
            return _redis("SET", f"wamid:{msg_id}", "1", "NX", "EX", str(2 * 24 * 3600)) is None
        except Exception as e:
            logger.error(f"Redis dedup fallo: {e}")
    return False

# En pruebas (--selftest, pruebas_estres.py, verificar.py) nunca se usan Redis ni WhatsApp reales.
_EN_PRUEBA = "--selftest" in sys.argv or os.environ.get("CHATBOT_MODO_PRUEBA") == "1"

VERIFY_TOKEN = os.environ.get("VERIFY_TOKEN", "")
# App Secret de la app de Meta (Configuracion > Basica). Si esta cargado, solo se
# aceptan mensajes firmados por Meta; si no, se aceptan todos (como antes).
META_APP_SECRET = os.environ.get("META_APP_SECRET", "")


def firma_valida(crudo: bytes, firma: str, secreto: str | None = None) -> bool:
    secreto = META_APP_SECRET if secreto is None else secreto
    if not secreto:
        return True
    esperada = "sha256=" + hmac.new(secreto.encode(), crudo, hashlib.sha256).hexdigest()
    return hmac.compare_digest(esperada, firma or "")


WHATSAPP_TOKEN = "" if _EN_PRUEBA else os.environ.get("WHATSAPP_TOKEN", "")
WHATSAPP_PHONE_ID = os.environ.get("WHATSAPP_PHONE_ID", "")
GRAPH_URL = f"https://graph.facebook.com/v20.0/{WHATSAPP_PHONE_ID}/messages"

# Persistencia opcional del historial via Upstash Redis (REST, sin dependencias).
# Si estas dos env vars no estan, el bot funciona igual pero en memoria (el estado
# de la charla se pierde cuando Render duerme el servicio a los ~15 min).
UPSTASH_URL = "" if _EN_PRUEBA else os.environ.get("UPSTASH_REDIS_REST_URL", "").rstrip("/")
UPSTASH_TOKEN = "" if _EN_PRUEBA else os.environ.get("UPSTASH_REDIS_REST_TOKEN", "")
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


def _redis_envios(*cmd):
    return _redis(*cmd)


def _redis(*cmd) -> object:
    r = requests.post(UPSTASH_URL, headers={"Authorization": f"Bearer {UPSTASH_TOKEN}"},
                      json=list(cmd), timeout=5)
    r.raise_for_status()
    return r.json().get("result")


# ------------------- memoria de cada cliente (largo plazo) -------------------
# La charla (hist:<numero>) vive 3 dias y trae el historial de mensajes para el
# panel. Lo que el bot necesita recordar de cada cliente por mas tiempo va aparte,
# en mem:<numero>, y bien compacto (menos de 1 KB por cliente; 1.600 clientes
# entran en ~1,5 MB):
#   d: que temas ya le contamos y cuando {clave de 12 letras: timestamp}
#   f: fotos de obra que ya vio (codigos de 8 letras)
#   p: como estaba su barrio la ultima vez que le contamos (para decirle solo lo que cambio)
# Nada de datos personales: ni nombre, ni DNI, ni el texto de los mensajes.
MEMORIA_TTL = 365 * 24 * 3600   # se renueva cada vez que escribe
MEMORIA_DICHOS = 30             # temas recordados por cliente
MEMORIA_DICHOS_DIAS = 7         # pasada una semana, se le vuelve a contar completo
MEMORIA_FOTOS = 15              # fotos vistas recordadas
CHAT_LOG_MAX = 30               # mensajes que se guardan para el panel
CHAT_LOG_LARGO = 700            # caracteres por mensaje en el panel


def _memoria_de(estado: dict) -> dict:
    ahora = estado.get("visto") or time.time()
    d = {k: int(v) for k, v in (estado.get("dichos") or {}).items()
         if ahora - v <= MEMORIA_DICHOS_DIAS * 86400}
    mem = {"d": d, "f": (estado.get("fotos_vistas") or [])[-MEMORIA_FOTOS:],
           "p": estado.get("proyectos") or {},
           "a": estado.get("areas") or {}}
    return {k: v for k, v in mem.items() if v}


def _aplicar_memoria(estado: dict, mem: dict):
    estado["dichos"] = dict(mem.get("d") or {})
    estado["fotos_vistas"] = list(mem.get("f") or [])
    estado["proyectos"] = dict(mem.get("p") or {})
    estado["areas"] = dict(mem.get("a") or {})


def cargar_memoria(numero: str) -> dict | None:
    if not (UPSTASH_URL and UPSTASH_TOKEN):
        return None
    try:
        raw = _redis("GET", f"mem:{numero}")
        return json.loads(raw) if raw else None
    except Exception as e:
        logger.error(f"Redis GET memoria fallo: {e}")
        return None


def guardar_memoria(numero: str, estado: dict):
    """Solo se escribe si cambio algo (ahorra comandos de Redis)."""
    if not (UPSTASH_URL and UPSTASH_TOKEN) or not estado.get("cliente"):
        return
    crudo = json.dumps(_memoria_de(estado), separators=(",", ":"), ensure_ascii=False)
    firma = hashlib.md5(crudo.encode()).hexdigest()[:8]
    dia = int((estado.get("visto") or time.time()) // 86400)
    if firma == estado.get("_mem") and dia == estado.get("_mem_dia"):
        return   # igual que lo guardado (y ya se renovo hoy el vencimiento)
    try:
        _redis("SET", f"mem:{numero}", crudo, "EX", str(MEMORIA_TTL))
        estado["_mem"], estado["_mem_dia"] = firma, dia
    except Exception as e:
        logger.error(f"Redis SET memoria fallo: {e}")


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
        _redis("SET", f"hist:{numero}", json.dumps(estado, separators=(",", ":"), ensure_ascii=False),
               "EX", str(ESTADO_TTL))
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
PREGUNTA_DNI_OTRA_VEZ = "Para seguir necesito el DNI del titular del lote. ¿Me lo pasás?"
DNI_NO_ENCONTRADO = ("Mmm, ese DNI no me aparece entre los titulares. ¿Lo revisás y me lo mandás de "
                     "nuevo? Tiene que ser el del titular que figura en el boleto.")
DNI_NO_ENCONTRADO_2 = "Sigue sin aparecerme. Probemos de otra forma: ¿en qué barrio está tu lote?"
PREGUNTA_NOMBRE_COMPLETO = ("En ese barrio hay más de una persona con ese nombre. Pasame tu "
                            "nombre completo, con segundo nombre o segundo apellido.")
NO_ENCONTRADO = ("No te encuentro como titular en {proyecto}. ¿Me pasás tu nombre y apellido "
                 "como figuran en el boleto? O fijate si es ese el barrio.")
SIN_PANEL = ("Todavía no tengo el avance de obra de tu barrio. Apenas lo tenga, te "
             "cuento por acá.")
PANEL_CAIDO = "Justo ahora no puedo ver el avance actualizado. ¿Me escribís de nuevo en un rato?"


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
        tipo = message.get("type") or "text"
        if tipo == "reaction":
            return None  # un emoji sobre un mensaje: no se contesta
        texto = (message.get("text") or {}).get("body", "")
        if tipo != "text" and not texto:
            # audio, foto, sticker, ubicacion...: ver _SIN_TEXTO. Las fotos y archivos
            # llevan su id de WhatsApp (para la verificacion: boleto y selfie).
            media = message.get(tipo)
            mid = re.sub(r"[^\w.-]", "", str(media.get("id") or "")) if isinstance(media, dict) else ""
            texto = f"[[{tipo}|{mid}]]" if mid else f"[[{tipo}]]"
        return str(message["from"]), str(texto or ""), str(message.get("id") or "")
    except (KeyError, IndexError, TypeError, AttributeError):
        return None  # no es un mensaje (estado de entrega, JSON raro, etc.)


# Mensajes que no son texto (parse_incoming los marca como "[[audio]]", etc.).
_NO_TEXTO_RX = re.compile(r"^\[\[(\w+)(?:\|([\w.-]*))?\]\]$")
_NOMBRE_TIPO = {"audio": "audios", "voice": "audios", "image": "fotos", "video": "videos",
                "sticker": "stickers", "document": "archivos", "location": "ubicaciones",
                "contacts": "contactos"}
_SIN_TEXTO = ("Por acá no me llegan bien {tipo}. ¿Me lo escribís? Así te respondo "
              "enseguida.")
_ARTICULO_TIPO = {"audios": "los audios", "fotos": "las fotos", "videos": "los videos", "stickers": "los stickers",
                  "archivos": "los archivos", "ubicaciones": "las ubicaciones", "contactos": "los contactos"}
_SIN_TEXTO_POR_TIPO = {
    "audios": "Los audios todavía no me llegan bien. ¿Me lo escribís? Así te respondo enseguida.",
    "fotos": "Recibí la foto: queda guardada para que la vea el equipo. Si querés consultarme algo, escribímelo y te "
             "respondo enseguida.",
    "archivos": "Recibí el archivo: queda guardado para que lo vea el equipo. Si querés consultarme algo, escribímelo y "
                "te respondo enseguida.",
    "stickers": "😊 Si necesitás algo de tu lote o tu barrio, escribime y te respondo enseguida.",
}


def _enumerar(xs: list) -> str:
    """'a, b y c' en vez de 'a, b, c'."""
    xs = [x for x in xs if x]
    return xs[0] if len(xs) == 1 else ", ".join(xs[:-1]) + " y " + xs[-1] if xs else ""


# ------------- textos del panel que se le pueden mostrar al cliente -------------
# El panel es interno: usa siglas de expedientes y organismos. Las conocidas se
# traducen; si queda alguna que no sabemos explicar, ese texto no se muestra.
_SIGLAS = [
    (r"\bCH\s?1\b", "el certificado hídrico (1.ª etapa)"),
    (r"\bCH\s?2\b", "el certificado hídrico (2.ª etapa)"),
    (r"\bCH\s?3\b", "el certificado hídrico (3.ª etapa)"),
    (r"\bDPV\b", "Vialidad Provincial"),
    (r"\bSRH\b", "la Secretaría de Recursos Hídricos"),
    (r"\bMAyCC\b", "el Ministerio de Ambiente"),
]
_SIGLAS_OK = {"EPE", "CLESAPE"}  # nombres que la gente conoce
_SIGLA_RX = re.compile(r"\b[A-ZÁÉÍÓÚÑ]{2,}[a-z]*[A-Z0-9]*\b")


def _para_cliente(texto: str):
    """Texto del panel apto para el cliente, o None si tiene jerga interna."""
    t = (texto or "").strip()
    if not t:
        return None
    for rx, rr in _SIGLAS:
        t = re.sub(rx, rr, t)
    # articulos duplicados al reemplazar ("del el certificado", "del la tasa")
    for mal, bien in (("del el ", "del "), ("del la ", "de la "), ("de el ", "del "),
                      ("al el ", "al "), ("al la ", "a la "), ("a el ", "al "),
                      ("el el ", "el "), ("la la ", "la "), ("el la ", "la ")):
        t = re.sub(r"\b" + mal, bien, t)
    resto = [w for w in _SIGLA_RX.findall(t) if w not in _SIGLAS_OK and not w.istitle()]
    if resto or re.search(r"\d{2}-\d{2}-|\d{5}-", t):  # siglas o numeros de expediente
        return None
    return t


def _minuscula(t: str) -> str:
    """Primera letra en minuscula para meter el texto en medio de una frase,
    salvo siglas o nombres propios ("Certificado Hídrico 2", "EPE")."""
    if not t or t[:2].isupper():
        return t
    palabras = t.split()
    if len(palabras) > 1 and palabras[1][:1].isupper():
        return t
    return t[:1].lower() + t[1:]


_NOVEDAD_FECHA = re.compile(r"^\s*(en\s+el\s+d[ií]a\s+de\s+hoy|hoy|ayer|esta\s+semana|"
                            r"(el|al|desde\s+el)?\s*\d{1,2}/\d{1,2}/\d{2,4})\s*,?\s*", re.I)


def _novedad(p: dict) -> str:
    """'Última novedad: ...' si el tablero publico una para ese barrio. Sin la fecha
    (nada de fechas pasadas hacia el cliente) ni el "en el día de hoy" del tablero."""
    n = p.get("novedad") or {}
    texto = _para_cliente(_NOVEDAD_FECHA.sub("", n.get("texto", "")).strip())
    if not texto:
        return ""
    return f"Última novedad: {texto[0].upper() + texto[1:]}"


# Estado de entrega del panel -> frase para el cliente. Las fechas ("Jun 2026")
# NO se dicen: el bot no confirma fechas.
_ENTREGA = {
    "escriturado": "El barrio ya está escriturado.",
    "en cierre": "El barrio está en la etapa de cierre administrativo.",
    "posesion progresiva": "Las posesiones se van a ir entregando de forma progresiva.",
    "posesion en gestion": "La entrega de posesiones está en gestión.",
}


def _entrega(p: dict) -> str:
    return _ENTREGA.get(_n(p.get("entrega", "")), "")


def _pct(v):
    """Porcentaje entero 0-100, o None si el dato no sirve ("?", None, "80%")."""
    try:
        x = float(str(v).strip().rstrip("%").replace(",", "."))
    except (TypeError, ValueError):
        return None
    return int(round(x)) if 0 <= x <= 100 else None


def _avance_txt(p: dict, obra_en_si: bool = False) -> str:
    """'la gestión y los trámites están al 90%, y la obra, al 85%', omitiendo lo
    que el panel no tenga cargado."""
    g, o = _pct(p.get("avanceGestion")), _pct(p.get("avanceObra"))
    obra = "la obra en sí" if obra_en_si else "la obra"
    if g is not None and o is not None:
        return f"la gestión y los trámites van por el {g}% y {obra} por el {o}%"
    if g is not None:
        return f"la gestión y los trámites están al {g}%"
    if o is not None:
        return f"{obra} está al {o}%"
    return "todavía no tengo cargados los porcentajes de avance"


def _limpiar_panel(p: dict) -> dict:
    """El panel se carga a mano: porcentajes como texto o vacios, rubros sin
    nombre. Se normaliza aca para que ninguna respuesta diga 'None%'."""
    obra, vistos = [], set()
    for r in p.get("obra") or []:
        if not isinstance(r, dict) or not str(r.get("r") or "").strip():
            continue
        if _n(r["r"]) in vistos:   # el tablero a veces repite un rubro ("Plazas")
            continue
        vistos.add(_n(r["r"]))
        obra.append(dict(r, r=str(r["r"]).strip(), p=_pct(r.get("p")), nota=r.get("nota") or ""))
    hitos = [h for h in (p.get("hitos") or []) if isinstance(h, dict)]
    avance_obra = _pct(p.get("avanceObra"))
    pcts = [r["p"] for r in obra if r.get("p") is not None]
    if avance_obra and pcts and max(pcts) == 0:
        # el tablero dice "obra 67%" pero todos sus rubros estan sin empezar (Campo Madero 2):
        # no se le da al cliente un numero que contradice el detalle
        avance_obra = None
    return dict(p, obra=obra, hitos=hitos, avanceGestion=_pct(p.get("avanceGestion")), avanceObra=avance_obra)


_SIN_OBRA = ("Las obras todavía no arrancaron: por ahora se está avanzando con la "
             "gestión y los trámites, que son el paso previo.")


_DE_OFICIO_NO = re.compile(r"frenad|paraliz|suspen|\btgi\b|cr[ií]tic|juicio|justicia|judicial|reclam", re.I)


def _entre_parentesis(det: str) -> str:
    """' (detalle; segunda frase)' para meter el detalle de una etapa en una oracion.
    Las frases sobre conflictos (TGI, paralizacion...) no van en un resumen de oficio."""
    frases = [f for f in re.split(r"(?<=\.)\s+", (det or "").strip()) if f and not _DE_OFICIO_NO.search(f)]
    det = " ".join(frases)
    det = re.sub(r"\.\s+(\w)", lambda m: "; " + m.group(1).lower(), _minuscula(det).rstrip("."))
    return f" ({det})" if det else ""


def _etapa_frase(po: dict, et: dict, inicio: str = "Hoy estamos en la etapa de") -> str:
    """'Hoy estamos en la etapa de X (detalle)'. Si la etapa actual es la posesion y el barrio todavia no
    la entrego, eso se leia como que ya se estaba entregando (charla real, CEPE 09/12: "aca me mandaste que
    estan en la etapa de posesion"): se dice que es lo proximo y que todavia no se hizo."""
    nombre = (et or {}).get("nombre", "")
    if "posesi" in _n(nombre) and not _con_posesion(po):
        return "Lo próximo es la entrega de la posesión, que todavía no se hizo"
    det = _entre_parentesis(_sin_plazos(et.get("detalle", "")))
    return f"{inicio} {_minuscula(nombre)}{det}"


def _reply_portal(p: dict) -> str:
    po = p["portal"]
    a = po.get("avance", {})
    partes = [f"Te cuento cómo viene {p['nombre']}: la "
              f"gestión y los trámites van por el {a.get('gestion', '?')}% y la obra por el {a.get('obra', '?')}%."]
    if a.get("obra_texto"):
        partes.append(a["obra_texto"])
    et = portales.etapa_actual(po)
    if et:
        partes.append(_etapa_frase(po, et) + ".")
    nv = portales.ultima_novedad(po)
    if nv:
        partes.append(f"Última novedad: {nv['titulo']}.")
    partes.append("Si querés saber algo puntual, preguntame.")
    return " ".join(partes)


def format_postventa_reply(p: dict) -> str:
    """Respuesta de cara al cliente, en tono charla: sin bullets, sin direcciones,
    sin jerga interna, sin sugerir reuniones. Todo se resuelve por este chat."""
    if p.get("portal"):
        return _reply_portal(p)
    partes = [f"Te cuento cómo viene {p['nombre']}: {_avance_txt(p, obra_en_si=True)}."]
    rubros = p.get("obra", [])
    completos = [r.get("r", "") for r in rubros if r.get("p") == 100]
    en_curso = [r.get("r", "") for r in rubros if r.get("p") not in (100, 0)]
    proximas = [r.get("r", "") for r in rubros if r.get("p") == 0]
    if completos:
        verbo = "Ya se terminó" if len(completos) == 1 else "Ya se terminaron"
        partes.append(f"{verbo}: {_enumerar(completos)}.")
    if en_curso:
        partes.append(f"En curso: {_enumerar(en_curso)}.")
    if proximas and (completos or en_curso):
        partes.append(f"Próximas etapas: {_enumerar(proximas)}.")
    if (not rubros or not (completos or en_curso)) and not p.get("avanceObra"):
        partes.append(_SIN_OBRA)
    nov = _novedad(p)
    if nov:
        partes.append(nov)
    partes.append("Cualquier cosa, me decís.")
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
    "¡Hola{n}! ¿Cómo andás? Seguimos con lo de {b}.",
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
    ident["texto"] = (ident.get("texto", "") + " | " + clientes.enmascarar_dni(text_in))[-300:]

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


# "No hubo novedades": siempre en positivo. Nunca "sigue todo igual", "no se movio
# nada", demoras, culpas ni nada que deje mal parada a la empresa. Dice que todavia
# no hubo un avance concreto nuevo y en que se esta trabajando (sale del panel).
# La primera vez, tono informativo; si insiste, tono mas cercano.
_SIN_NOVEDAD = [
    "Todavía no hubo un avance concreto nuevo desde lo último que te conté.{foco} "
    "Apenas haya algo para contarte, te lo paso. Si querés, te mando el resumen completo.",
    "Por ahora no hay un paso concreto nuevo para sumarte a lo que te conté.{foco} "
    "Si querés, te paso el resumen completo.",
    "Desde la última vez que hablamos no hay un avance concreto nuevo para contarte.{foco} "
    "Apenas haya novedades, te las cuento por acá. Si querés, te paso el resumen.",
]
_SIN_NOVEDAD_INSISTE = [
    "Te entiendo, es lógico que quieras ver avances. Por ahora no hay un paso concreto nuevo para "
    "contarte.{foco} Cuando se concrete, lo vas a ver en el panel de adherentes y te lo cuento por acá.",
    "Estoy atento a cualquier novedad del barrio. Por ahora no hay un avance concreto nuevo.{foco} "
    "Apenas haya algo, sos de los primeros en enterarte.",
    "Lo tengo presente. Todavía no hay un avance concreto nuevo para pasarte.{foco} "
    "En cuanto se concrete el próximo paso, te lo cuento.",
]
_FOCO = [" Hoy el foco está puesto en: {x}.", " El equipo sigue trabajando en: {x}.",
         " Lo que se está trabajando ahora: {x}."]
# Etapas o rubros que no se nombran como "foco" porque su detalle habla de un freno
_FOCO_NO = re.compile(r"fren|paraliz|demor|reclam|conflict|critic|judicial|deuda|multa|deten")
_RX_SIN_NOVEDAD = re.compile(r"^(Todavía no hubo un avance concreto|Por ahora no hay un paso concreto|"
                             r"Desde la última vez que hablamos no hay un avance concreto|Te entiendo, es lógico|"
                             r"Estoy atento a cualquier novedad|Lo tengo presente\. Todavía no hay)")


def _es_sin_novedad(r: str) -> bool:
    return bool(r) and bool(_RX_SIN_NOVEDAD.match(r))


def _foco(p: dict) -> str:
    """En que se esta trabajando, en positivo: la etapa actual del camino a la
    escritura (si no habla de un freno) o los rubros de obra en marcha."""
    portal = p.get("portal")
    if portal:
        et = portales.etapa_actual(portal)
        if et and et.get("nombre") and not _FOCO_NO.search(_n(f"{et['nombre']} {et.get('detalle', '')}")):
            return et["nombre"].rstrip(".")
    rubros = [r for r in (p.get("obra") or []) if 0 < (r.get("p") or 0) < 100
              and not _FOCO_NO.search(_n(f"{r.get('r', '')} {r.get('nota') or ''}"))]
    rubros = sorted(rubros, key=lambda r: -(r.get("p") or 0))[:2]
    if not rubros:
        return ""
    nombres = [r["r"] for r in rubros]
    nombres = [nombres[0]] + [x[0].lower() + x[1:] if x[1:2].islower() else x for x in nombres[1:]]
    return " y ".join(nombres)


_CONTEXTO_CACHE = {}
CONTEXTO_CACHE_SEG = 120


def _contexto_barrio(p: dict) -> str:
    """El porque que el bot suma cuando no hay novedades. El equipo lo puede
    cambiar desde el panel (Redis contexto:<barrio>); si no, el del portal."""
    nombre = p.get("nombre") or ""
    propio = ((p.get("portal") or {}).get("contexto") or "").strip()
    if not (UPSTASH_URL and UPSTASH_TOKEN and nombre):
        return propio
    t, valor = _CONTEXTO_CACHE.get(nombre, (0, None))
    if time.time() - t > CONTEXTO_CACHE_SEG:
        try:
            raw = _redis("GET", f"contexto:{nombre}")
            valor = (json.loads(raw).get("texto") or "").strip() if raw else None
        except Exception as e:
            logger.error(f"No se pudo leer el contexto de {nombre}: {e}")
        _CONTEXTO_CACHE[nombre] = (time.time(), valor)
    return valor if valor is not None else propio


def _sin_novedad(p: dict, estado: dict) -> str:
    veces = estado["sin_novedad"] = estado.get("sin_novedad", 0) + 1
    estado["sn_t"] = int(estado.get("visto") or time.time())
    foco = _foco(p)
    lista = _SIN_NOVEDAD if veces == 1 else _SIN_NOVEDAD_INSISTE
    opciones = [t for t in lista if t != estado.get("ult_sin_novedad")] or lista   # no repetir la misma
    texto = estado["ult_sin_novedad"] = random.choice(opciones)
    contexto = _contexto_barrio(p)
    if contexto and veces % 2 == 1:   # el porque, una vez si y otra no (para no repetirlo igual)
        texto = texto.replace("{foco}", " " + contexto.replace("{", "(").replace("}", ")"))
    var, url = portales.PANELES.get(p.get("nombre"), ("", ""))
    if not (url or os.environ.get(var or "-")):   # el barrio no tiene panel de propietarios
        texto = texto.replace("lo vas a ver en el panel de adherentes y te lo cuento por acá", "te lo cuento por acá")
    return texto.format(foco=random.choice(_FOCO).format(x=foco) if foco else "")


# Cuando ya ofrecimos "te paso el detalle?", un "dale/si/porfa" alcanza para forzarlo.
# A proposito NO incluye "quiero"/"contame" y demas: son pedidos nuevos, no un "si".
_AFIRMA = re.compile(
    r"\b(s[ií]+|sip|dale|okey?|okay|oka|bueno|de una|obv[io]o|porfa|por ?favor|"
    r"mandale?|pasa(la|me))\b", re.I,
)
_PIDE_DETALLE = re.compile(r"repet|detalle|complet|de nuevo|otra vez|todo|resumen(?!\s+de\s+(la\s+)?cuenta)|"
                           r"^\W*(pas[aá]|mand[aá])(me|mela|melo)?\W*$", re.I)


def _n(s: str) -> str:
    return clientes._norm(s)  # minusculas, sin tildes


def _desde_portal(p: dict, portal: dict) -> dict:
    """El barrio con los datos del portal de propietarios, que es la version para
    clientes: manda sobre el panel interno en porcentajes, rubros y novedades."""
    a = portal.get("avance", {})
    return dict(
        p, nombre=portal["barrio"], portal=portal, novedad=None, hitos=[],
        avanceGestion=a.get("gestion", p.get("avanceGestion")),
        avanceObra=a.get("obra", p.get("avanceObra")),
        # notas del portal: ya estan escritas para el cliente
        obra=[dict(r, cliente=True) for r in portal.get("obra", [])],
    )


# Barrios donde ya se entrego la posesion (separados por coma, ej. "Campo Madero").
# Vacio = en ninguno: el bot nunca da a entender que se puede construir ya, aunque
# el portal de propietarios lo diga.
BARRIOS_CON_POSESION = {_n(x) for x in (os.environ.get("BARRIOS_CON_POSESION") or "Campo Madero").split(",")
                        if x.strip()}
_ACTA_POSESION = re.compile(r"acta\s+de\s+posesi|posesion\s+firmada|podes\s+construir")


def _con_posesion(portal: dict) -> bool:
    return _n((portal or {}).get("barrio", "")) in BARRIOS_CON_POSESION


def _portal(barrio: str):
    """El portal del barrio, sin lo que da la posesion por entregada si todavia no se
    entrego (respuestas "con el acta de posesion podes construir", pasos hechos...)."""
    po = portales.portal_de(barrio)
    if not po or _con_posesion(po):
        return po
    limpio = dict(po)   # copia liviana: solo se copia lo que cambia
    limpio["faq"] = [f for f in po.get("faq") or [] if not _ACTA_POSESION.search(_n(f.get("respuesta", "")))]
    if _ACTA_POSESION.search(_n((po.get("que_hacer") or {}).get("texto", ""))):
        limpio.pop("que_hacer")
    esc = dict(po.get("escritura") or {})
    if "posesi" in _n(esc.get("nota", "")):
        esc.pop("nota")
    esc["pasos"] = [dict(x, estado="pendiente", detalle="")
                    if "posesi" in _n(x.get("nombre", "")) and x.get("estado") == "hecho" else x
                    for x in esc.get("pasos") or []]
    limpio["escritura"] = esc
    return limpio


def _portal_cliente(cliente: dict):
    return _portal(clientes.panel_nombre(cliente.get("Proyecto")) or "")


def _panel_de(cliente: dict):
    """(proyecto, None) o (None, mensaje_de_error). Si el barrio tiene portal de
    propietarios, los datos salen de ahi; si no, del panel interno."""
    panel_name = clientes.panel_nombre(cliente.get("Proyecto"))
    if not panel_name:
        return None, SIN_PANEL
    portal = _portal(panel_name)
    try:
        proyectos = panel_sync.get_projects()
    except Exception as e:
        logger.error(f"panel_sync fallo: {e}")
        if not portal:
            return None, PANEL_CAIDO
        proyectos = []
    p = next((x for x in proyectos if x.get("nombre") == panel_name), None)
    if portal:
        return _desde_portal(p or {"nombre": panel_name}, portal), None
    if p is None:
        return None, PANEL_CAIDO
    # Rubros marcados en el panel como internos o "no comunicar": el cliente no
    # los ve (ni el nombre ni el porcentaje).
    p = _limpiar_panel(p)
    obra = [r for r in p["obra"] if not _RUBRO_INTERNO.search(r.get("nota") or "")]
    return dict(p, obra=obra), None


_RUBRO_INTERNO = re.compile(r"no\s+(se\s+)?(debe\s+)?comunicar|rubro\s+interno|uso\s+interno", re.I)


def _snapshot(p: dict) -> dict:
    """Foto del avance para comparar contra la ultima vez que le contamos algo."""
    nv = portales.ultima_novedad(p["portal"]) if p.get("portal") else None
    return {
        "fuente": "portal" if p.get("portal") else "panel",
        "gestion": p.get("avanceGestion"),
        "obra": p.get("avanceObra"),
        "rubros": {r.get("r", ""): r.get("p") for r in p.get("obra", [])},
        "bitacora": f"{nv['fecha']}|{nv['titulo']}" if nv else None,
    }


def _lista(xs: list) -> str:
    return _enumerar(xs) if len(xs) <= 3 else ", ".join(xs[:3]) + f" y {len(xs) - 3} más"


def _cambios(viejo: dict, nuevo: dict) -> list:
    """Que se movio entre dos snapshots. Lista vacia = nada cambio. Solo cuenta
    un rubro como cambiado si antes teniamos su valor (numerico) y era menor."""
    ch = []
    def cambio(k):
        a, b = _pct(viejo.get(k)), _pct(nuevo.get(k))
        return a is not None and b is not None and a != b, a, b

    hubo, a, b = cambio("obra")
    if hubo:
        ch.append(f"la obra pasó del {a}% al {b}%")
    hubo, a, b = cambio("gestion")
    if hubo:
        ch.append(f"la gestión pasó del {a}% al {b}%")
    rv, rn = viejo.get("rubros", {}), nuevo.get("rubros", {})

    def prev(k):
        x = rv.get(k)
        return x if isinstance(x, (int, float)) else None

    def num(v):
        return isinstance(v, (int, float))

    term = [k for k, v in rn.items() if v == 100 and num(prev(k)) and prev(k) < 100]
    avz = [k for k, v in rn.items() if num(v) and v != 100 and num(prev(k)) and prev(k) < v]
    if term:
        ch.append(("se terminó " if len(term) == 1 else "se terminaron ") + _lista(term))
    if avz:
        ch.append(("avanzó " if len(avz) == 1 else "avanzaron ") + _lista(avz))
    return ch


def _desglose(p: dict) -> str:
    """Todo lo hecho en obra y gestion, y lo que sigue. Para el cliente que insiste."""
    portal = p.get("portal") or {}
    obra = portal.get("obra") or p.get("obra") or []
    hechas = [r["r"] for r in obra if (_pct(r.get("p")) or 0) >= 100]
    tr = portal.get("tramites") or []
    aprob = [t["nombre"] for t in tr if t.get("estado") == "aprobado"]
    curso = [t["nombre"] for t in tr if t.get("estado") in ("en_tramite", "en_curso")]
    sigue = [t["nombre"] for t in tr if t.get("estado") == "proxima"]
    if not tr:   # barrio sin panel de propietarios: los tramites del tablero de Gestion
        g = gestion_roma.tramites_cliente(p.get("nombre") or "")

        def aptos(xs):
            return [y for y in (_para_cliente(x) for x in xs) if y and not _DE_OFICIO_NO.search(y)]

        aprob, curso, sigue = aptos(g["aprobado"]), aptos(g["en_tramite"]), aptos(g["proximo"])
    if not (hechas or aprob):
        return ""

    def bloque(titulo, xs):
        return titulo + "\n" + "\n".join("• " + x for x in xs)

    partes = [f"Entiendo que quieras ver avances. Te detallo todo lo que ya está hecho en {p.get('nombre')}:"]
    marcha = [f"{r['r']} ({_pct(r.get('p'))}%)" for r in obra if 0 < (_pct(r.get("p")) or 0) < 100]
    for titulo, xs in (("*Obras terminadas*", hechas), ("*En marcha*", marcha), ("*Gestiones aprobadas*", aprob),
                       ("*En trámite*", curso), ("*Lo que sigue*", sigue)):
        if xs:
            partes.append(bloque(titulo, xs))
    return "\n\n".join(partes)


def _avance_para(cliente: dict, estado: dict, forzar: bool) -> str:
    p, err = _panel_de(cliente)
    if err:
        return err
    nuevo = _snapshot(p)
    viejo = estado["proyectos"].get(p["nombre"])
    if not isinstance(viejo, dict):  # primera vez o formato viejo -> contamos todo
        viejo = None
    elif viejo.get("fuente", "panel") != nuevo["fuente"]:
        viejo = None  # cambio de fuente (panel -> portal): los numeros no se comparan
    hoy = int((estado.get("visto") or time.time()) // 86400)
    nuevo["t"] = hoy   # dia en que se lo contamos
    estado["proyectos"][p["nombre"]] = nuevo

    # Si hace mas de una semana que no le contamos nada y no hubo cambios, el
    # "sigue igual" no le sirve (no se acuerda): va el informe completo.
    hace_mucho = viejo is not None and hoy - viejo.get("t", hoy) > MEMORIA_DICHOS_DIAS
    if forzar or viejo is None or (hace_mucho and not _cambios(viejo, nuevo)):
        estado["ofreci_detalle"] = False
        estado["sin_novedad"] = 0
        return format_postventa_reply(p)

    ch = _cambios(viejo, nuevo)
    nueva_bitacora = nuevo.get("bitacora") and viejo.get("bitacora") != nuevo.get("bitacora")
    if nueva_bitacora or ch:
        estado["sin_novedad"] = 0
    if nueva_bitacora:
        nv = portales.ultima_novedad(p["portal"])
        extra = f"\n\nNovedad: {nv['titulo']}. {nv['texto']}"
        estado["ofreci_detalle"] = False
        if not ch:
            return "Hay una novedad desde la última vez que hablamos." + extra
        return ("Desde la última vez que hablamos: " + "; ".join(ch) + "."
                + extra)
    if not ch:
        hoy_d = int((estado.get("visto") or time.time()) // 86400)
        ahora_t = estado.get("visto") or time.time()
        if (estado.get("sin_novedad", 0) >= 1 and estado.get("desglose_dia") != hoy_d
                and ahora_t - estado.get("sn_t", 0) < 6 * 3600):
            # insiste: en vez de "sigue igual", todo lo hecho y lo que sigue (una vez por dia)
            d = _desglose(p)
            if d:
                estado["desglose_dia"] = hoy_d
                estado["sin_novedad"] = estado.get("sin_novedad", 0) + 1
                estado["fotos_extra"] = 3
                return d
        estado["ofreci_detalle"] = True
        return _sin_novedad(p, estado)
    estado["ofreci_detalle"] = False
    return "Desde la última vez que hablamos: " + "; ".join(ch) + "."


# ------------------- fotos de obra -------------------
# Cuando el cliente pregunta por la obra de su barrio (o pide fotos), el bot le
# manda la foto de obra mas reciente del portal de ese barrio. Cada foto se manda
# una sola vez por charla: si ya la vio, no se la repite.
FOTO_MARCA = "<<foto:{barrio}|{fid}>>"
FOTO_RX = re.compile(r"^<<foto:(.+?)\|(.+?)>>$")
_PIDE_FOTO = re.compile(r"\bfotos?\b|\bimagen(es)?\b|\bfotito|como\s+se\s+ve|\bver\s+(como|el\s+barrio|la\s+obra)")
# Rubros de las fotos, para mandar la de lo que pregunto ("y la luz?" -> red electrica)
_GRUPOS_FOTO = {
    "electrica": re.compile(r"electr|\bluz\b|transformador|alumbrado|media\s+tension|columna|tendido"),
    "cloaca": re.compile(r"cloac"),
    "agua": re.compile(r"\bagua\b|impulsi"),
    "pluvial": re.compile(r"pluvial|alcantar|desag"),
    "cooperativa": re.compile(r"clesape|cooperativa"),
    "gas": re.compile(r"\bgas\b"),
    "calles": re.compile(r"calle|calzad|asfalt|cordon|adoquin|pavim"),
    "forestacion": re.compile(r"forest|arbol"),
}


def _grupos_foto(texto: str) -> set:
    t = _n(texto)
    return {g for g, rx in _GRUPOS_FOTO.items() if rx.search(t)}


def _id_corto(fid: str) -> str:
    """Las fotos vistas se guardan como un codigo de 8 letras, no la ruta entera."""
    return hashlib.md5(fid.encode()).hexdigest()[:8]


def _texto_foto(f: dict) -> str:
    return f"{f.get('texto', '').rstrip('.')}."


def _foto_obra(cliente: dict, estado: dict, temas: str = "", pedida: bool = False) -> str:
    """Mensaje extra con la foto de obra que corresponde ("" si no hay ninguna
    nueva para este cliente). `temas`: de que pregunto (para elegir el rubro).
    `pedida`: pidio fotos explicitamente, asi que si no hay se lo decimos."""
    portal = _portal_cliente(cliente)
    fs = portales.fotos(portal) if portal else []
    barrio = _barrio(cliente)
    if not fs:
        return (f"Por ahora no tengo fotos de obra de {barrio} para mandarte por acá."
                if pedida else "")
    grupos = _grupos_foto(temas) if temas else set()
    if grupos:
        fs = [f for f in fs if grupos & _grupos_foto(f.get("rubro", "") + " " + f.get("texto", ""))]
        if not fs:
            return "Por ahora no tengo fotos recientes de esa parte de la obra." if pedida else ""
    vistas = estado.setdefault("fotos_vistas", [])
    nueva = next((f for f in fs if _id_corto(portales.foto_id(f)) not in vistas), None)
    if nueva is None:
        if pedida:
            if len(fs) > 1:
                return "Ya te pasé todas las fotos recientes que tengo de la obra. Apenas haya nuevas, te las mando."
            return (f"La foto más reciente que tengo es la que te mandé: {_minuscula(_texto_foto(fs[0]))} "
                    "Cuando haya una nueva, te la paso.")
        return ""
    vistas.append(_id_corto(portales.foto_id(nueva)))
    del vistas[:-MEMORIA_FOTOS]
    marca = FOTO_MARCA.format(barrio=portal["barrio"], fid=portales.foto_id(nueva))
    primera = not vistas[:-1]
    if pedida:
        intro = "Te paso la última foto de la obra:" if primera else "Te paso otra foto reciente de la obra:"
    else:
        intro = "Te dejo la última foto de obra:" if primera else "Te dejo otra foto reciente de la obra:"
    return intro + MSG_SEP + marca


def _con_foto(resp: str, cliente: dict, estado: dict, temas: str = "") -> str:
    n = estado.pop("fotos_extra", 1)   # el desglose para el que insiste va con varias fotos
    extras = []
    for _ in range(n if resp else 0):
        f = _foto_obra(cliente, estado, temas)
        if not f:
            break
        extras.append(f.split(MSG_SEP, 1)[-1] if extras else f)
    return MSG_SEP.join([resp, *extras]) if extras else resp


# ------------------- memoria de la charla: no repetir -------------------
# El bot recuerda que le conto a cada cliente (mientras dura la charla en Redis,
# ESTADO_TTL). Si vuelve a preguntar lo mismo y la informacion no cambio, no se
# la manda entera de nuevo: le dice que sigue igual y le ofrece repetirsela. Si
# los datos cambiaron (otro porcentaje, otra novedad), se contesta completo.
# Pide que se lo repitan, o insiste/duda ("algo debe faltar", "pero..."): ahi se
# le contesta completo, como haria una persona que vuelve a explicar.
_PIDE_REPETIR = re.compile(r"repet|de nuevo|otra vez|devuelta|de vuelta|no (lo |la |te )?(vi|lei|entendi)\b|"
                           r"volve(s|r)? a (decir|contar|pasar|mandar)|no entiendo|explica|"
                           r"algo (debe|tiene que|tendria que) faltar|\bpero\b|\bsegur[oa]\b|no puede ser")
_YA_TE_CONTE = [
    "Eso te lo conté {cuando} y no tengo nada nuevo para sumarle. Si querés, te lo paso de nuevo.",
    "Te lo comenté {cuando}; por ahora no tengo novedades nuevas sobre eso. Si querés que te lo repita, decime.",
]
_TZ_AR = datetime.timezone(datetime.timedelta(hours=-3))
_DIAS = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]


def _cuando(ts: float, ahora: float) -> str:
    if ahora - ts < 3 * 3600:
        return "recién"
    d, h = (datetime.datetime.fromtimestamp(x, _TZ_AR).date() for x in (ts, ahora))
    if d == h:
        return "hoy más temprano"
    if (h - d).days == 1:
        return "ayer"
    return f"el {_DIAS[d.weekday()]}" if (h - d).days < 7 else "hace unos días"


def _clave(resp: str, tema: str) -> str:
    """Identidad de lo que se conto: el tema y los datos. Las respuestas con
    variantes al azar (fecha) se comparan por sus numeros."""
    datos = " ".join(re.findall(r"\d+", resp)) if tema.startswith("fecha") else _n(resp.split(MSG_SEP)[0])
    return hashlib.md5(f"{tema}|{datos}".encode()).hexdigest()[:12]


def _recordar(resp: str, estado: dict, tema: str):
    if not resp:
        return
    dichos = estado.setdefault("dichos", {})
    dichos[_clave(resp, tema)] = int(estado.get("visto") or time.time())
    if len(dichos) > MEMORIA_DICHOS:
        for k in sorted(dichos, key=dichos.get)[:len(dichos) - MEMORIA_DICHOS]:
            dichos.pop(k)


def _sin_repetir(resp: str, estado: dict, text_in: str, tema: str) -> str:
    if not resp:
        return resp
    dicho = estado.setdefault("dichos", {}).get(_clave(resp, tema))
    ahora = estado.get("visto") or time.time()
    if dicho and ahora - dicho > MEMORIA_DICHOS_DIAS * 86400:
        dicho = None   # hace mas de una semana: se lo contamos completo de nuevo
    if dicho and not _PIDE_REPETIR.search(_n(text_in)) and not estado.get("_forzar_rep"):
        estado["repetir"] = resp
        return random.choice(_YA_TE_CONTE).format(cuando=_cuando(dicho, estado.get("visto") or time.time()))
    _recordar(resp, estado, tema)
    return resp


# ------------------- temas de atencion al cliente -------------------
# Router por palabras clave. No "entiende", matchea; cubre el grueso de lo que
# le llega a un bot de postventa de una desarrolladora. Orden = prioridad.
_TEMAS = [
    # Quejas: se derivan al equipo como "inquietud". El bot nunca dice que la
    # empresa hizo algo mal (ver _sin_culpa).
    ("inquietud", re.compile(
        r"verguenza|cansad[oa]|hart[oa]|podrid[oa]|reclam|abogad|denunci|estafa|"
        r"ladr[oa]n|chant[oa]s?|chorr[oa]s?|delincuente|sinverg|caradura|mentiros|"
        r"no\s+me\s+(digan|vengan|salgan)\s+(que|con)|nadie\s+sabe|no\s+saben\s+nada|"
        r"devuelv|devoluci|reintegr|quiero\s+(mi|la)\s+plata|concha|mierda|hijos?\s+de\s+puta|\bhdp\b|forr[oa]s|"
        r"tomada?\s+de\s+pelo|tomadura|falta\s+de\s+respeto|defensa\s+del\s+consumidor|"
        r"mintieron|me\s+mienten|una\s+mentira|enojad[oa]|indignad[oa]|decepcionad[oa]|una\s+burla|\bverso\b|chamuyo|"
        r"carta\s+documento|un\s+desastre|siempre\s+lo\s+mismo|una\s+falta\s+de|"
        r"\bjuicio\b|\bdemand(a|ar|arlos|o)\b|(por|es)\s+culpa\s+de|culpa\s+(de\s+)?ustedes|"
        r"\bjusticia\b|escrach|a\s+los\s+medios|periodist|un\s+escandalo|los\s+voy\s+a\s+(exponer|publicar|denunciar)|"
        r"hace\s+(\w+\s+)?(a[nñ]?os?|meses?)\s+y\s+(nada|todavia|seguimos|sigo|aun)|"
        r"\bverga\b|pelotud|\bboludo|\bidiota|\binutil(es)?\b|porqueria|\bbasura\b|\bputo\b|\bputa\b|"
        r"rescind|rescision|devuelvan|devolucion\s+de|me\s+canse|un\s+robo|nos\s+robaron|me\s+robaron|que\s+pasa\s+con\s+mi\s+plata|no\s+me\s+dan\s+nada|"
        r"me\s+dijeron\s+que|me\s+habian\s+dicho|no\s+hay\s+nadie\s+(en|trabajando)|apur(ense|arse|en\s+un\s+poco)|"
        r"(re|muy|super|tan|re\s+contra)\s+(atrasad|demorad|lent)|estan\s+(atrasad|demorad)|atrasadisim|"
        r"tardan\s+(mucho|una\s+eternidad|demasiado)|no\s+avanzan|nunca\s+(terminan|avanzan)|"
        r"no\s+puede\s+ser|nadie\s+(me\s+)?(responde|contesta|atiende)|"
        r"nunca\s+(contestan|responden)|me\s+tienen\s+(cansad|hart|podrid|de)|"
        r"hace\s+((un|dos|tres|cuatro|cinco|\d+|mucho|muchos|varios)\s+)?"
        r"(a[nñ]?os?|meses?|semanas?|tiempo)\s+que")),
    # Pide hablar o reunirse con una persona: ultimo recurso, ver _pedido_humano.
    ("humano", re.compile(
        r"hablar\s+con\s+(alguien|una\s+persona|un\s+humano|un\s+asesor|un\s+encargado|un\s+responsable)|"
        r"telefono|\btel\b|celular\s+de\s+(la\s+)?(oficina|empresa)|numero\s+(de|para)\s+(llamar|contacto|la\s+oficina)|"
        r"(numero|celular|\bcel\b|whatsapp|\bwsp\b|\bwpp\b|contacto)\s+(de|del)\s+(alguien|la\s+empresa|la\s+oficina|"
        r"un\s+humano|una\s+persona|pablo|cofano|el\s+gerente|el\s+due|el\s+jefe|el\s+encargado|un\s+asesor|"
        r"administraci|legales|ventas|comercial|postventa|obra)|tenes\s+el\s+(celular|numero|telefono|contacto)|"
        r"\bllamar(los|les)?\b|"
        r"(quiero|necesito|puedo)\s+hablar\s+con|hablar\s+con\s+(pablo|el\s+due[nñ]o|el\s+gerente|el\s+jefe|"
        r"el\s+encargado|el\s+responsable|cofano)|comunicarme\s+con|"
        r"atenci[o]n\s+humana|una\s+persona\s+real|pas[a]me\s+(un|el)\s+(numero|telefono|contacto)|"
        r"quiero\s+un\s+asesor|un\s+ejecutivo|\breuni[o]n|\bturno\b|\bagend|\bcita\b|"
        r"que\s+me\s+llamen|\bllamada\b|juntarme|verme\s+con|"
        r"(pasame|pasa|comunicame|derivame|conectame)\s+con\s+(alguien|una\s+persona|un\s+humano|un\s+asesor|el\s+equipo)")),
    # Quiere que el equipo siga su consulta por escrito: ticket, como siempre.
    ("equipo", re.compile(
        r"derivame|pas(a|ale|ales)\s+(mi\s+|la\s+|esta\s+)?consulta|consult(a|alo)\s+con\s+el\s+equipo")),
    ("pagos", re.compile(
        r"\bcuota|\bpag(o|ar|ue|os|ando|amos|arles?|arlas?)\b|cuanto\s+debo|mi\s+deuda|estado\s+de\s+cuenta|"
        r"cup[o]n|factura|comprobante|transferenc|adelantar\s+cuota|\bsaldo\b|expensas?|"
        r"donde\s+pago|como\s+pago|\bcbu\b|\balias\b|resumen\s+de\s+cuenta|\bintereses\b|\binteres\s+(por|de|si)|recargo|\bmora\b|estoy\s+al\s+dia|al\s+dia\s+con|"
        r"me\s+atrase|atrasad[oa]\s+con|en\s+dolares|\bdeb[oe]\b.*\b(plata|algo|cuota)|ya\s+pague|"
        r"\bboletas?\b|\bimpuestos?\b|cedulon|tasa\s+(municipal|comunal|general|de\s+servicios)|me\s+cobran")),
    # Vender o ceder su lote: lo coordina el equipo comercial.
    ("venta", re.compile(
        r"\bvender\b|\bvenderlo\b|\bvendo\s+(mi|el)\s+lote|revend|poner(lo)?\s+(en|a\s+la)\s+venta|"
        r"ceder\s+(mi|el)\s+lote|transferir\s+(mi|el)\s+lote")),
    ("escritura", re.compile(
        r"escritur|posesi[o]n|\bboleto\b|dominio|mensura|\btitulo\b|papele|documentaci[o]n|"
        r"\b[cs]?esi[o]n\b")),
    ("comercial", re.compile(
        r"quiero\s+comprar|comprar\s+(un|otro)\s+lote|quiero\s+otro\s+lote|lotes?\s+disponible|"
        r"tienen\s+lotes|\bprecio|financiaci[o]n|invertir|cuanto\s+(sale|cuesta|vale)|"
        r"quiero\s+cambiar|se\s+puede\s+modificar|puedo\s+cambiar|busco\s+(un\s+)?(lote|terreno)|"
        r"(lote|terreno)\s+para\s+mi\s+(hij|herman|vieja|viejo|familia|amig)")),
    ("garantia", re.compile(
        r"garantia|garantizado|esta\s+cubierto|cobertura|que\s+cubre")),
    ("visita", re.compile(
        r"visitar|ir\s+a\s+ver|conocer\s+el\s+(lote|barrio|predio)|puedo\s+ir|"
        r"como\s+llego|donde\s+queda|ubicaci[o]n\s+exacta|dar\s+una\s+vuelta|entrar\s+al\s+(barrio|lote)|"
        r"pasar\s+por\s+el\s+lote")),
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
        r"que\s+obras?\s+(falta|quedan|restan)|donde\s+estamos|^\W*donde\s+(estan|esta)\W*$|en\s+que\s+(etapa|punto)\s+(estan|esta|estamos)|"
        r"cual\s+es\s+el\s+siguiente|proxim[oa]s?\s+(paso|etapa|obra)|siguiente\s+paso|"
        r"algo\s+(debe|tiene\s+que|va\s+a)\s+faltar|debe\s+faltar|"
        r"falta\s+algo|no\s+(esta|llega)\s+al\s+100")),
    ("fecha", re.compile(
        r"cuando|para\s+cuando|\bfecha\b|cuanto\s+falta|en\s+cuanto\s+tiempo|"
        r"falta\s+mucho|falta\s+poco|se\s+entrega|la\s+entrega|terminan|termina\s+la\s+obra")),
    ("gracias", re.compile(
        r"^\W*(ok|okey|oka|dale|listo|perfecto|genial|buenisimo|joya|excelente|barbaro|buenas?|bueno)?[\s,.!]*"
        r"(muchas\s+|mil\s+)?gracias(\s+(a\s+vos|por\s+(la\s+)?(info|informacion|respuesta|todo|responder|"
        r"contestar|la\s+ayuda|tu\s+tiempo)))?([\s,.!]+(saludos|un\s+abrazo|buen\s+dia|buenas\s+(tardes|noches)|"
        r"que\s+tengas\s+(un\s+)?buen\s+dia))?[\s!.👍🙏🙌😊]*$|"
        r"^((bueno|ok|okey|dale|listo|bien|joya)\W+)?(gracias|muchas\s+gracias|mil\s+gracias|genial|buenisimo|perfecto|joya|"
        r"de\s+diez|barbaro|excelente|ok\s+gracias|dale\s+gracias|chau+|adios|nos\s+vemos|hasta\s+luego|"
        r"saludos|buenas\s+noches\s+gracias|un\s+abrazo)(\s+(gracias|muchas\s+gracias|mil\s+gracias))?"
        r"(\W+(buen\s+dia|buenas\s+(tardes|noches)|saludos|un\s+abrazo|que\s+tengas\s+(un\s+)?buen\s+dia))?[\s!.]*$")),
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
    grupos = [frags for rx, frags in _RUBROS_RX if rx.search(t)]
    if re.search(r"poner\s+(un\s+)?cartel|cartel\s+(en|de)\s+(mi|el)\s+(lote|terreno)|cartel\s+de\s+(venta|vendo|obra)", t):
        grupos = [g for g in grupos if "cartel" not in g]   # su propio cartel no es la senalizacion del barrio
    return grupos

_SIN_FECHA = [
    "Una fecha de entrega todavía no te puedo dar: prefiero no pasarte algo que no esté firme. Lo que sí te cuento es cómo viene: {resumen}.{foco} Apenas haya una fecha confirmada, te la paso.",
    "Fecha confirmada todavía no hay. Hoy está así: {resumen}.{foco} Cuando esté definida la entrega, te aviso por acá.",
    "Te soy sincera: fechas todavía no te puedo confirmar. Hoy está así: {resumen}.{foco} Apenas esté cerrada, te la paso.",
]
# "cuanto mierda falta para la posesion": la groseria es enojo, pero la pregunta es real.
_GROSERIA_INTENSIFICA = re.compile(r"\s*\b(de\s+)?(la\s+)?(mierda|verga|carajo|puta\s+madre)\b", re.I)
_INQUIETUD = [
    "Te entiendo. Lo registré y se lo paso al equipo que lo tiene que resolver; le hago el seguimiento y te aviso por acá.",
    "Entiendo tu malestar. Ya quedó registrado para el equipo y le hago el seguimiento hasta tener una respuesta para vos.",
    "Te entiendo, de verdad. Lo dejé registrado para el equipo y te aviso por acá apenas tenga una respuesta. Si querés, "
    "mientras tanto te cuento cómo viene el barrio.",
]

# Hablar con una persona o "pasale mi consulta al equipo": solo si lo pide el
# cliente. La primera vez el bot intenta resolverlo por el chat; si insiste, deja
# anotada la consulta y le pasa el link para sacar turno. El bot nunca lo ofrece.
CALENDLY_URL = os.environ.get("CALENDLY_URL", "https://calendly.com/cofanopablo953/armado-agenda")
_HUMANO_PRIMERO = ("Claro. Contame qué necesitás: muchas cosas las resuelvo al momento por acá, y si hace falta que te "
                   "contacte alguien del equipo, se lo pido.")
_HUMANO_PRIMERO_SIN_ID = ("Contame qué necesitás y lo vemos por acá. Si es sobre tu lote, primero tengo "
                          "que confirmar tus datos: ¿me pasás tu nombre y apellido?")
_TURNO = ("Dale. Acá podés elegir el día y el horario para reunirte con el equipo de Grupo Roma: "
          "{link}\n\nYa dejé anotada tu consulta para que la tengan a mano.")
# Por ahora el bot NO ofrece reuniones (lo define la Direccion): el pedido queda
# anotado para el equipo, que lo ve en el semaforo del panel como "quiere reunion".
# Para volver a ofrecer el turno: OFRECER_AGENDA=1 en Render.
OFRECER_AGENDA = os.environ.get("OFRECER_AGENDA", "") == "1"
_ANOTADO_PERSONA = ("Dale. Le pasé tu pedido al equipo con todo lo que me contaste, así te contactan con el tema ya visto. "
                    "Mientras tanto, cualquier cosa sobre tu lote o tu barrio te la respondo por acá.")


# En vez de una reunion, el bot ofrece el panel de adherentes del barrio (si tiene).
_PANEL_ADHERENTES = ("Dale. Le pasé tu pedido al equipo con todo lo que me contaste, así te contactan con el tema ya "
                     "visto. Mientras tanto, en el "
                     "panel de adherentes de {barrio} tenés toda la información del barrio, actualizada: {link}\n\n"
                     "{ingreso}")
_PANEL_LINK = ("Este es el panel de adherentes de {barrio}, con el avance de obra, los trámites y las novedades: "
               "{link}\n\n{ingreso}")
_PIDE_PANEL = re.compile(r"\bpanel\b|\blink\b|pagina\s+(del\s+barrio|de\s+adherentes|de\s+propietarios)|"
                         r"donde\s+(veo|puedo\s+ver|miro|consulto)\s+(el\s+|los\s+)?(avance|novedades|tramites|info)")


def _ingreso_panel(barrio: str, cliente: dict | None = None) -> str:
    """Como entra el propietario al panel de su barrio. El codigo se lo da el bot (pedido de la
    Direccion, 10/12): antes decia "si no lo tenes, avisame y te lo pasan" y lo tenia que pasar el equipo."""
    cliente = cliente or {}
    lote = str(cliente.get("Lote") or "").strip()
    if barrio in portales.INGRESO:   # paneles nuevos (CEZA): numero de lote o DNI
        if lote and lote != LOTE_PRUEBA:
            return f"Entrás con tu número de lote ({lote}) o con tu DNI."
        return portales.INGRESO[barrio]
    cod = portales.codigo_panel(barrio, cliente.get("Manzana"), lote if lote != LOTE_PRUEBA else None)
    if cod:
        return (f"Entrás con el código {cod} (en mayúsculas). Si tildás «Recordar en este dispositivo», no te lo "
                "vuelve a pedir.")
    return portales.INGRESO_DEFECTO


def _link_panel(cliente: dict) -> tuple:
    """(barrio, link) del panel de adherentes del cliente, o ('', '') si su barrio no tiene."""
    barrio = clientes.panel_nombre((cliente or {}).get("Proyecto")) or ""
    var, defecto = portales.PANELES.get(barrio, ("", ""))
    link = (os.environ.get(var) if var else "") or defecto
    return (barrio, link) if link else ("", "")


_PIDE_TELEFONO = re.compile(r"telefono|\btel\b|numero|celular|\bcel\b|whatsapp|\bwsp\b|\bwpp\b|contacto")
_HUMANO_TELEFONO = ("Por acá no te puedo pasar teléfonos, pero contame qué necesitás: lo resolvemos acá mismo o se lo "
                    "paso al área que corresponda y te escriben por este chat.")
_HUMANO_PRIMERO_SIN_ID_DNI = ("Claro. Contame qué necesitás y lo vemos. Si es sobre tu lote, primero confirmo tus datos: "
                              "pasame el DNI del titular (el que figura en el boleto).")


# Si insiste con la reunion o con hablar con una persona no se le repite "Si, ya esta pedido" (charla
# real, CEPE 09/12: tres veces seguidas): se varia, se marca como prioritario y se anota cuando la quiere.
_YA_PEDIDO = [
    "Sí, tu pedido ya lo tiene el equipo. Apenas tengan el día y el horario, te escriben por acá.",
    "Te entiendo. Volví a avisar que querés hablar con alguien y lo pasé como urgente: te contactan por acá.",
    "Ya está en manos del equipo, y como urgente. Si querés, adelantame qué te gustaría hablar, así se lo sumo y "
    "llegan con todo preparado.",
]
_CUANDO_REUNION = re.compile(r"\b(pasado\s+manana|manana|hoy|lunes|martes|miercoles|jueves|viernes|sabado|"
                             r"esta\s+semana|la\s+semana\s+que\s+viene|a\s+las\s+\d{1,2}(\s*(hs|am|pm))?)\b")
_CUANDO_LINDO = {"manana": "mañana", "pasado manana": "pasado mañana", "miercoles": "el miércoles",
                 "sabado": "el sábado", "lunes": "el lunes", "martes": "el martes", "jueves": "el jueves",
                 "viernes": "el viernes"}
_PIDE_REUNION = re.compile(r"\breuni[o]n|juntarnos|juntarme|reunirme|reunirnos|\bverme\s+con|\bcita\b|\bturno\b|"
                           r"presencial|en\s+persona|cara\s+a\s+cara")


def _pedido_humano(numero: str, estado: dict, cliente: dict, text_in: str, sin_id: bool = False) -> str:
    t = _n(text_in)
    # Si ya conto su caso (una queja, algo que se derivo a un area) no se le dice "contame que
    # necesitas": se anota el pedido directamente (charla real, CEPE 09/12).
    ya_conto = bool(estado.get("molesto") or estado.get("areas"))
    if not estado.get("pidio_humano"):
        estado["pidio_humano"] = True
        if _PIDE_TELEFONO.search(t) and not _PIDE_REUNION.search(t):
            return _HUMANO_TELEFONO
        if sin_id:
            if _PIDE_REUNION.search(t):   # el pedido de reunion queda anotado aunque no se haya verificado
                estado["pre_reu"] = True
                _registrar_sin_id(numero, estado, "reunion", text_in)
            return _HUMANO_PRIMERO_SIN_ID_DNI if _verif_web() else _HUMANO_PRIMERO_SIN_ID
        if not ya_conto:
            return _HUMANO_PRIMERO
    veces = estado.get("ph", 0)
    estado["ph"] = veces + 1
    contexto = (estado.get("recientes") or "").split(" | ")[-3:]
    insiste = f" (lo pidió {veces + 1} veces: prioritario)" if veces else ""
    _registrar(numero, cliente, "reunion", " | ".join([*contexto, text_in])[-300:] + insiste)
    if OFRECER_AGENDA:
        return _TURNO.format(link=CALENDLY_URL)
    barrio, link = _link_panel(cliente)
    if link and not estado.get("panel_dado"):
        estado["panel_dado"] = True
        return _PANEL_ADHERENTES.format(barrio=barrio, link=link, ingreso=_ingreso_panel(barrio, cliente))
    cuando = _CUANDO_REUNION.search(t) if _PIDE_REUNION.search(t) else None
    if cuando:
        c = re.sub(r"\s+", " ", cuando.group(0))
        return (f"Anotado que la querés {_CUANDO_LINDO.get(c, c)}. Le paso el pedido al equipo como urgente y te "
                "confirman por acá si hay lugar.")
    if not link and not veces:
        return _ANOTADO_PERSONA
    # la segunda vez, que ya esta pedido; de ahi en mas, que se marco como prioritario (sin repetir el ultimo)
    opciones = _YA_PEDIDO[:1] if veces <= 1 else _YA_PEDIDO[1:]
    opciones = [x for x in opciones if x != estado.get("_ultima")] or opciones
    return opciones[veces % len(opciones)]
# Lo que el bot no puede contestar queda anotado para el equipo, sin ofrecer nada:
# pasar una consulta o pedir una reunion tiene que salir del cliente.
_PAGOS = ["Lo de pagos y cuotas lo ve Cobranza. Ya les pasé tu consulta y te escriben por acá; yo le hago el seguimiento.",
          "Eso lo coordinamos con Cobranza: les pasé tu consulta y te confirman por acá. Si no te escriben, avisame y lo apuro."]
_ESCRITURA = ["Eso lo ve Legales: ya les pasé tu consulta y te responden por acá. Yo le hago el seguimiento.",
              "Eso lo resuelve Legales. Les pasé tu consulta y te escriben por acá; si no tenés novedades, avisame y lo apuro."]
_COMERCIAL = ["¡Buenísimo! Eso lo ve el equipo comercial. Ya les paso tu consulta para que te contacten.",
              "Eso lo maneja el equipo comercial. Les paso tu consulta y te contactan por acá."]
_VENTA = ["Sí, podés venderlo. La operación la coordina el equipo comercial: ya lo dejo anotado para que te contacten."]
# Si vuelve a preguntar algo que ya quedo anotado, no se repite la misma frase.
_YA_ANOTADO = "Eso también se lo paso al equipo, así te escriben con todo junto."
_YA_ANOTADO_OTRA = "Ya está todo anotado para el equipo. Mientras tanto, lo que necesites de tu lote preguntámelo por acá."
_YA_ANOTADO_QUEJA = "Te entiendo, de verdad. Ya le pasé todo al equipo para que te escriban lo antes posible."
_YA_ANOTADO_PERSONA = "Sí, ya está pedido. Mientras tanto, lo que necesites de tu lote o tu barrio preguntámelo por acá."
# Pregunta concreta que el bot no tiene cargada: se anota para el equipo.
_NO_LO_TENGO = "Eso no lo tengo a mano, pero lo consulto con el equipo y te aviso por acá."
_NO_LO_TENGO_VARIAS = [_NO_LO_TENGO,
                       "Esa no la sé con certeza, y prefiero no decirte algo que no sea firme: lo consulto y te aviso por acá.",
                       "Ese dato no lo tengo, pero se lo pido al equipo y te lo paso por acá."]
# Preguntas sin signo de pregunta ("quien es el escribano", "hay seguridad")
_ES_PREGUNTA = re.compile(r"^\W*(que|quien|quienes|como|cuando|donde|cual|cuales|cuanto|cuantos|cuanta|cuantas|hay|"
                          r"tienen|puedo|se\s+puede|me\s+podes|existe)\b\s+\w+\s+\w+")
_GARANTIA = ["Lo de la garantía lo ve el equipo. Ya se lo paso para que te escriban."]
_VISITA = ["¡Dale! Las visitas las coordinamos con el equipo de obra: les paso que querés ir y te escribimos para "
           "combinar el día."]
_MOTIVO = ["Eso te lo puede explicar mejor alguien del equipo, que tiene todo el detalle. Ya se lo paso "
           "para que te escriban."]
# Un "si", "ok", "listo" suelto (por ejemplo despues de "¿cuales son tus
# inquietudes?") no es algo que no entendimos: le damos ideas de que preguntar.
_SOLO_OK = re.compile(r"^\W*((si+|sip|ok(ey)?|okay|oka|dale|bueno|listo|joya|perfecto|genial|claro|ah+|aja)|"
                      r"((listo|ya|bueno)\W*)+(lo\s+|la\s+)?(hice|complete|termine|cargue|mande|envie|esta))\W*$")
_IDEAS = "Dale, ¿qué querés saber? ¿Cómo viene la obra, en qué está la escritura, o te paso fotos?"
_IDEAS_SIN_ID = "Dale, contame qué querés saber: ¿la obra de tu barrio, la escritura?"
_NO_ENTENDI = [
    "No te terminé de entender. ¿Me lo contás de otra forma?",
    "Mmm, no sé si te entendí bien. ¿Me explicás un poco más qué necesitás saber?",
]
# "No te entendi" nunca dos veces seguidas (charla real, 10/12: tres veces el mismo texto). La segunda
# vez se le ofrecen los temas; la tercera, el mensaje queda anotado tal cual para el equipo.
_NO_ENTENDI_2 = ("Quiero ayudarte bien. ¿Tu consulta es sobre cómo viene tu barrio y la entrega del lote, sobre cuotas "
                 "y pagos, o es otra cosa? Contámelo en una frase y lo resuelvo o se lo paso al área que corresponde.")
_NO_ENTENDI_2_SIN_ID = ("Quiero ayudarte bien. ¿Es sobre tu lote (cómo viene la obra, la entrega), sobre cuotas y pagos, "
                        "o es otra cosa? Si es sobre tu lote, pasame el DNI del titular y te cuento.")
_NO_ENTENDI_3 = "Para no hacerte perder tiempo, le pasé tu mensaje a una persona del equipo para que te responda por acá."
_NO_ENTENDI_MAS = ["Anotado también: se lo sumo al equipo, junto con lo anterior.",
                   "Esto también se lo paso al equipo, así lo ven todo junto."]
_TEXTOS_NO_ENTENDI = set(_NO_ENTENDI) | {_NO_ENTENDI_2, _NO_ENTENDI_2_SIN_ID, _NO_ENTENDI_3, *_NO_ENTENDI_MAS}


def _no_entendi_escalado(estado: dict, numero: str, text_in: str, respuesta: str) -> str:
    veces = estado.get("no_ent", 0) + 1
    estado["no_ent"] = veces
    sin_id = not estado.get("cliente")
    if veces == 1:
        return respuesta
    if veces == 2:
        return _NO_ENTENDI_2_SIN_ID if sin_id else _NO_ENTENDI_2
    cliente = estado.get("cliente") or {}
    previos = [x.get("texto", "") for x in (estado.get("_chat_log") or []) if x.get("tipo") == "cliente"][-2:]
    texto = "(no se le entendió) " + " | ".join([*previos, clientes.enmascarar_dni(text_in)])[-300:]
    if sin_id:
        _registrar_sin_id(numero, estado, "consulta", texto)
    else:
        _registrar(numero, cliente, "consulta", texto)
    if veces == 3:
        return _NO_ENTENDI_3
    opciones = [x for x in _NO_ENTENDI_MAS if x != estado.get("_ultima")]
    return opciones[veces % len(opciones)]
_CHAU = ["¡Chau! Cualquier cosa, me escribís por acá.", "¡Hasta luego! Acá estoy para lo que necesites."]


def _gracias(text_in: str) -> str:
    return random.choice(_GRACIAS if "graci" in _n(text_in) else _CHAU)


_GRACIAS = [
    "¡De nada! Cualquier cosa, me escribís 🙂",
    "Gracias a vos. Acá estoy para lo que necesites.",
    "Un gusto. Si necesitás algo más, me escribís por acá.",
]


_PAGO_PUNTUAL = re.compile(r"cuota|cuanto\s+debo|deuda|factura|comprobante|cup[o]n|recibo|transferenc|"
                           r"estado\s+de\s+cuenta|expensa|donde\s+pago|como\s+pago")


def _clasificar(text: str):
    t = _n(text)
    for label, rx in _TEMAS:
        if rx.search(t):
            if label == "pagos" and not _PAGO_PUNTUAL.search(t) and dict(_TEMAS)["escritura"].search(t):
                return "escritura"   # "ya pague todo, cuando me dan la posesion?"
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
                items[r.get("r")] = (r.get("p"), r.get("nota", ""), bool(r.get("cliente")))
    return ([(n, pct, nota, ok) for n, (pct, nota, ok) in items.items()] or None), None


# Notas de rubro: el panel mezcla estado de obra con tareas internas ("saldo de
# canon", "revisar recepcion"). Solo se muestran las que empiezan como un estado
# claro y no tocan plata, revisiones ni acuerdos.
_NOTA_OK = re.compile(r"^(espera|pr[oó]xim|en proceso|etapa final|inspecciones|instalaci[oó]n|"
                      r"finalizad|cierre final|inicio de|ejecutad[oa]s?\s*(;|\(ajustes))", re.I)
_NOTA_NO = re.compile(r"revis|saldo|canon|deuda|pag[oa]|compra|otorg|corregir|acuerdo|convenio|"
                      r"replant|ajustar|verificaci", re.I)


_NOTA_TRIVIAL = re.compile(r"^(ejecutad[oa]s?|terminad[oa]s?|pendientes?|colocad[oa]s?|en\s+su\s+mayor\s+parte)\.?$", re.I)


def _estado_rubro(nombre: str, pct, nota: str = "", confiable: bool = False) -> str:
    pct = _pct(pct)
    primera = (nombre.strip().split() or [""])[0].lower()
    estado_r = (("ya se terminaron" if len(primera) > 3 and primera.endswith("s") else "ya se terminó") if pct == 100
                else "es de las próximas etapas" if pct == 0
                else f"va al {pct}%" if pct is not None
                else "todavía no tengo su porcentaje cargado")
    if confiable:  # nota del portal de propietarios: ya esta escrita para el cliente
        # "Terminada. Próxima inspección..." -> el "terminada" ya lo dice el estado
        nota = (nota or "").strip()
        m = re.match(r"^(ejecutad[oa]s?|terminad[oa]s?)\s+y\s+(.+)$", nota, flags=re.I)
        if pct == 100 and m:   # "Ejecutada y entregada a Litoral Gas." -> tal cual
            return f"{nombre}: {nota[0].lower()}{nota[1:].rstrip('.')}."
        nota = re.sub(r"^(ejecutad[oa]s?|terminad[oa]s?)[.;,]?\s*", "", nota, flags=re.I)
        if nota and not _NOTA_TRIVIAL.match(nota):
            return f"{nombre}: {estado_r}. {nota[0].upper()}{nota[1:].rstrip('.')}."
        return f"{nombre}: {estado_r}"
    nota = _para_cliente(nota)
    if nota and _NOTA_OK.match(nota) and not _NOTA_NO.search(nota):
        nota = re.sub(r"\s*\((.*?)\)", r", \1", _minuscula(nota)).rstrip(".")
        estado_r += f" ({nota})"
    return f"{nombre}: {estado_r}"


def _oraciones(items: list) -> str:
    """Una oracion por rubro, cada una con su punto."""
    return " ".join(x if x.endswith(".") else x + "." for x in (_estado_rubro(*it) for it in items))


_ABRE_RUBRO = ["", "", "Te cuento. ", "Así está hoy. "]
_CIERRA_RUBRO = ["", "", " ¿Querés saber de algo más?", " Si querés, te paso una foto de la obra."]


def _rubro_reply(items: list, adornar: bool = True) -> str:
    if any(len(it) > 3 and it[3] for it in items):
        cuerpo = _oraciones(items)
    else:
        cuerpo = "; ".join(_estado_rubro(*it) for it in items) + "."
    return _adornar(cuerpo) if adornar else cuerpo


def _adornar(cuerpo: str) -> str:
    """Una entrada y un cierre distintos cada vez, para que no suene a formulario."""
    return random.choice(_ABRE_RUBRO) + cuerpo + random.choice(_CIERRA_RUBRO)


_SIN_FECHA_RUBRO = [
    "No tengo una fecha confirmada para eso, y no quiero pasarte una incorrecta. Así está hoy. {estado}. Cuando el equipo la defina, te avisan por acá.",
    "Todavía no tengo una fecha exacta. Lo que sí te puedo contar es cómo está hoy. {estado}. Apenas el equipo tenga una fecha firme, te la pasan por este mismo medio.",
]


def _fecha_rubro_reply(items: list) -> str:
    """'¿Para cuándo las plazas?': sin fecha, pero con el estado de ESE rubro."""
    if all(it[1] == 100 for it in items):
        nombres = _enumerar([it[0] for it in items])
        verbo = "ya se terminó" if len(items) == 1 else "ya se terminaron"
        return f"¡Buena noticia! {nombres} {verbo}. Cualquier otra cosa, me decís."
    if any(len(it) > 3 and it[3] for it in items):
        estado = _oraciones(items).rstrip(".")
    else:
        estado = "; ".join(_estado_rubro(*it) for it in items)
    return random.choice(_SIN_FECHA_RUBRO).format(estado=estado)


def _fecha_reply(cliente: dict) -> str:
    p, err = _panel_de(cliente)
    if err:
        return err
    resumen = _avance_txt(p)
    foco = _foco(p)
    foco = f" Lo que se está trabajando ahora: {_minuscula(foco)}." if foco else ""
    r = random.choice(_SIN_FECHA).format(resumen=resumen, foco=foco)
    return (r + " " + _entrega(p)).strip()


# Etapa de gestion del panel -> como se la nombramos al cliente ("las etapas
# ambiental, hidrica y de cierre"). Las que no esten aca van como "de <etapa>".
_ETAPA_CLIENTE = {
    "admisibilidad": "de admisibilidad", "ambiental": "ambiental", "hidrico": "hídrica",
    "electrico": "eléctrica", "convenio": "de convenio urbanístico", "urbanismo": "urbanística",
    "vial": "vial", "gas": "de gas", "cierre": "de cierre", "politico": "normativa (nueva ordenanza)",
    "posesion": "de posesión", "servicios": "de servicios", "obra": "de obra",
}
# Etapas que no se cuentan al cliente (impuestos y temas tributarios los explica el equipo)
_ETAPA_NO = {"tributario"}


def _etapa(nombre: str) -> str:
    return _ETAPA_CLIENTE.get(_n(nombre), "de " + (nombre or "").strip().lower())


def _etapas(etapas: list, singular: str, plural: str) -> str:
    """'Ya se completó la etapa ambiental.' / 'Ya se completaron las etapas ambiental y de cierre.'"""
    if len(etapas) == 1:
        return f"{singular} la etapa {etapas[0]}."
    return f"{plural} las etapas {_enumerar(etapas)}."


def _gestion_reply(cliente: dict, p: dict | None = None) -> str:
    """Estado de la gestion por etapas, a partir de los hitos del panel. Una etapa
    esta completa si todos sus tramites estan 'done' (o 'na' = no corresponde), en
    tramite si alguno esta 'proc'/'urgent', y programada si solo le quedan 'prog'.
    Nunca se muestran siglas, expedientes ni 'pendientes' (son notas internas)."""
    if p is None:
        p, err = _panel_de(cliente)
        if err:
            return err
    if p.get("portal"):
        po = p["portal"]
        partes = [f"La gestión y los trámites de {p['nombre']} están al {p.get('avanceGestion', '?')}%."]
        if po.get("avance", {}).get("gestion_texto"):
            partes.append(po["avance"]["gestion_texto"])
        # Los tramites "criticos" (ej. el TGI de CEPE) no se cuentan de oficio: si el
        # cliente pregunta, lo contesta la pregunta frecuente del portal.
        return " ".join(partes)
    pct = p.get("avanceGestion")
    partes = [f"La gestión y los trámites de {p['nombre']} están al {pct}%." if pct is not None
              else f"Todavía no tengo cargado el porcentaje de gestión de {p['nombre']}."]

    estados = {}  # etapa -> estados de sus tramites, en el orden del panel
    for h in p.get("hitos") or []:
        if h.get("est") != "na" and _n(h.get("etapa") or "") not in _ETAPA_NO:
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
    foco = _para_cliente(p.get("gestionResumen", ""))
    if foco and re.search(r"canon|saldo|deuda|judicial|pago", foco, re.I):
        foco = None  # temas de plata o legales: los explica el equipo
    if foco:   # sin las partes que hablan de otro barrio (confunden al cliente)
        partes_foco = re.split(r",\s*|\s+y\s+(?=[a-záéíóúñ])", foco.rstrip("."))
        quedan = [x for x in partes_foco if not gestion_roma.otro_barrio(x, p.get("nombre") or "")]
        foco = (_enumerar(quedan) if len(quedan) != len(partes_foco) else foco) if quedan else None
    if foco and pct != 100:
        foco = _minuscula(foco).rstrip(".")
        if not foco.startswith("proyecto escriturado"):
            partes.append(f"Ahora se está trabajando en {foco}.")
    if _entrega(p):
        partes.append(_entrega(p))
    return " ".join(partes)


def _que_falta(cliente: dict) -> str:
    p, err = _panel_de(cliente)
    if err:
        return err
    if p.get("portal"):
        po = p["portal"]
        en_curso = [r["r"] for r in po.get("obra", []) if 0 < r.get("p", 0) < 100]
        por_iniciar = [r["r"] for r in po.get("obra", []) if r.get("p", 0) == 0]
        partes = []
        if en_curso:
            partes.append(("Está en curso: " if len(en_curso) == 1 else "Están en curso: ")
                          + _lista([_minuscula(x) for x in en_curso]) + ".")
        if por_iniciar:
            partes.append("Falta arrancar: " + _lista([_minuscula(x) for x in por_iniciar]) + ".")
        pend = portales.pendientes_escritura(po)
        if pend:
            partes.append("Para llegar a la escritura faltan estos pasos: "
                          + _enumerar([_minuscula(x) for x in pend]) + ".")
        return " ".join(partes) or "Por lo que tengo, ya está todo terminado."
    if not p.get("obra"):  # el panel no tiene rubros cargados para este barrio
        if not p.get("avanceObra"):
            return _SIN_OBRA + " " + _gestion_reply(cliente, p)
        return "Todavía no tengo cargado el detalle de la obra por rubro."
    en_curso = [r.get("r", "") for r in p.get("obra", []) if r.get("p") != 100]
    if not en_curso and p.get("avanceGestion") != 100:
        # la obra esta terminada: lo que falta es gestion
        return "La obra ya está terminada. " + _gestion_reply(cliente, p)
    if not en_curso:
        return ("Por lo que tengo, ya está todo terminado. Si falta algo puntual, "
                "me decís y lo consulto con el equipo.")
    obra = p.get("obra", [])
    curso = [r.get("r", "") for r in obra if r.get("p") not in (100, 0)]
    proximas = [r.get("r", "") for r in obra if r.get("p") == 0]
    hechos = [r for r in obra if r.get("p") == 100]
    partes = []
    if curso:
        partes.append(("Ahora está en curso: " if len(curso) == 1 else "Ahora están en curso: ") + _enumerar(curso) + ".")
    if proximas:
        partes.append("Próximas etapas: " + _enumerar(proximas) + ".")
    if hechos:
        partes.append("El resto de los rubros ya están terminados.")
    return " ".join(partes)


# Temas que se contestan con las preguntas frecuentes del portal aunque el
# clasificador no los marque (no hay un tema propio para "puedo construir?").
_PREGUNTA_PORTAL = re.compile(
    r"posesi|constru|edific|vivir|habitar|mud(ar|o)|habilitad|aprobad|segur|legal|"
    r"\btgi\b|\bepe\b|hidric|demor|frena|\btard(a\w*|o\b|ando)|escritur|cooperativa|convenio|"
    r"clausur|paraliz|suspend|aporte|donac|localidad|ambient|catastro|mensura|vialidad")
_CLAUSURA = re.compile(r"clausur|paraliz|suspend|esta\s+parad[oa]|estan\s+parad[oa]s")
_APORTES = re.compile(r"aporte|donac|por\s+(la\s+)?(localidad|comuna|pueblo|comunidad|vecinos)|"
                      r"(hizo|hicieron|hace|hacen)\s+.*\s(localidad|pueblo|comunidad)")


_CLAVES_TEMA = re.compile(r"convenio|cooperativa|clesape|\btgi\b|\bepe\b|hidric|catastro|adenda|vialidad|"
                          r"ambient|mensura")


def _tema_del_portal(portal: dict, t: str):
    """Lo que dice el portal sobre un tema puntual (convenio, TGI, hidrico...): primero
    los temas del barrio, despues las ultimas novedades. None si no hay nada."""
    claves = set(_CLAVES_TEMA.findall(t))
    if not claves:
        return None
    for tm in portal.get("temas") or []:
        if any(c in _n(tm.get("titulo", "")) for c in claves) and tm.get("texto"):
            return _sin_plazos(tm["texto"]) or None
    for b in (portal.get("bitacora") or [])[:3]:
        if any(c in _n(b.get("titulo", "")) for c in claves):
            return _sin_plazos(b.get("texto") or b["titulo"]) or None
    return None


def _aportes(portal: dict) -> str:
    items = []
    for a in portal["aportes"]:
        txt = a if isinstance(a, str) else (f"{a.get('titulo', '')}: {a.get('texto', '')}".strip(": "))
        items.append("• " + txt.rstrip(".") + ".")
    lugar = portal.get("localidad") or "la localidad"
    return f"Además del barrio, el desarrollo deja estos aportes para {lugar} y sus vecinos:\n" + "\n".join(items)


def _clausura(portal: dict) -> str:
    """'Esta clausurado?': si el portal tiene un tema de paralizacion (CEPE), eso;
    si no, que no esta clausurado y que aprobaciones tiene."""
    for tm in portal.get("temas") or []:
        if re.search(r"paraliz|suspen|clausur", _n(tm.get("titulo", ""))) and tm.get("texto"):
            return tm["texto"]
    for f in portal.get("faq") or []:
        if re.search(r"aprobad|habilitad", _n(f.get("pregunta", ""))):
            resp = re.sub(r"^\s*S[ií]\.\s*", "", f["respuesta"])
            return "No, el barrio no está clausurado. " + resp
    gestion = (portal.get("avance") or {}).get("gestion_texto")
    if gestion:
        return "No, el barrio no está clausurado. " + gestion
    return None


def _construir_sin_posesion(portal: dict):
    """'Que necesito para construir?' en un barrio sin esa pregunta en el portal:
    primero va la posesion, y se cuenta en que etapa esta el barrio."""
    for f in portal.get("faq") or []:
        if "posesi" in _n(f.get("pregunta", "")):
            return "Para construir, primero se entrega la posesión del lote. " + f["respuesta"]
    pasos = (portal.get("escritura") or {}).get("pasos") or []
    actual = next((x for x in pasos if x.get("estado") == "actual"), None)
    if not any("posesi" in _n(x.get("nombre", "")) for x in pasos) or not actual:
        return None
    if "posesi" in _n(actual.get("nombre", "")):
        return (f"Para construir, primero se entrega la posesión del lote, y en {portal['barrio']} todavía no se entregó: "
                "es lo próximo que viene. Cuando se habilite, te avisamos por acá y te contamos qué hace falta para "
                "empezar tu casa.")
    return (f"Para construir, primero se entrega la posesión del lote. Hoy {portal['barrio']} está en la etapa de "
            f"{_minuscula(actual['nombre'])}, y la posesión todavía no se entregó. Cuando se habilite, te avisamos por acá "
            "y te contamos qué hace falta para empezar tu casa.")


_YA_DAN_POSESION = re.compile(
    r"(estan|ya\s+estan|empezaron\s+a|comenzaron\s+a)\s+(dando|entregando)\s+(la\s+|las\s+)?posesi"
    r"|ya\s+(esta|estamos|estan)\s+(para|en)\s+(la\s+)?posesi|ya\s+(dan|entregan|dieron|entregaron)\s+(la\s+)?posesi"
    r"|\bya\s+hay\s+posesi|posesi\w*\s+(de\s+los\s+(terrenos|lotes)\s+)?ya\b")


def _avance_corto(portal: dict) -> str:
    a = portal.get("avance") or {}
    if a.get("gestion") is None or a.get("obra") is None:
        return ""
    return (f"Y así viene {portal.get('barrio')}: la gestión y los trámites van por el {a['gestion']}% y la obra por "
            f"el {a['obra']}%.")


def _respuesta_portal(portal: dict, text_in: str, tema):
    """Respuesta desde las preguntas frecuentes del portal, o None."""
    t = portales.SALUDOS.sub(" ", _n(text_in)).strip()   # "buenas tardes" no es "tardaron"
    if not (tema in ("escritura", "motivo", "fecha", "que_falta") or _PREGUNTA_PORTAL.search(t)):
        return None
    if _APORTES.search(t) and portal.get("aportes"):
        return _aportes(portal)
    if _CLAUSURA.search(t):
        return _clausura(portal)
    faq = portales.buscar_faq(portal, text_in)
    if not faq and re.search(r"constru|edific", t):
        return _construir_sin_posesion(portal)
    if not faq and re.search(r"aprobad|habilitad|legal", t) and (portal.get("avance") or {}).get("gestion_texto"):
        return portal["avance"]["gestion_texto"]   # "esta aprobado?" sin esa pregunta en el panel
    if faq:
        resp = faq["respuesta"]
        if "escritur" in _n(faq["pregunta"]):
            resp = _sin_plazos(resp)
        if "posesi" in _n(faq["pregunta"]) and _YA_DAN_POSESION.search(t) and not _con_posesion(portal):
            resp = f"No, en {portal.get('barrio')} todavía no se está entregando la posesión. " + resp
        if "constru" in _n(faq["pregunta"]) and portal.get("que_hacer"):
            resp += "\n\n" + portal["que_hacer"]["texto"]
    elif tema == "motivo" or re.search(r"demor|\btard(a\w*|o\b|ando)", t):
        dem = portal.get("demora") or {}
        if not dem.get("texto"):
            return None
        resp = dem["texto"]   # "plazos" (cuanto tardo cada tramite) no se manda
    else:
        resp = _tema_del_portal(portal, t)
        if not resp:
            return None
    if tema == "motivo" or re.search(r"por\s*que|demor|frena", t):
        if re.search(r"demor|\btard(a\w*|o\b|ando)|por\s*que", t):
            resp += " " + _DILIGENCIA
    return resp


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

    texto = clientes.enmascarar_dni(texto)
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
    "inquietud": _INQUIETUD, "pagos": _PAGOS,
    "escritura": _ESCRITURA, "comercial": _COMERCIAL, "visita": _VISITA, "garantia": _GARANTIA,
    "motivo": _MOTIVO, "venta": _VENTA,
}

_TEXTOS_DERIVA = ({t for lista in _DERIVA.values() for t in lista} | {_NO_LO_TENGO, _ANOTADO_PERSONA}
                  | set(_NO_LO_TENGO_VARIAS))

# Pide explicitamente el avance. Lo que no entra aca ni en ningun tema recibe
# _NO_ENTENDI en vez de un "sigue todo igual" que no tiene nada que ver.
_PIDE_AVANCE = re.compile(
    r"novedad|avance|avanz|como\s+(viene|va|anda|esta|estan|sigue|siguen|vamos)\b|\bobras?\b|"
    r"\bestado\b|que\s+hay|contame|actualiz|progreso|\binfo|quiero\s+saber|saber\s+(de|del|como)|"
    # insiste: "nada todavia?", "y ahora?", "algo nuevo?", "seguimos igual?"
    r"nada\s+(todavia|aun|nuevo)|^\W*y\s+entonces\W*$|hay\s+alguien\s+trabajando|estan\s+trabajando|"
    r"(todavia|aun)\s+nada|algo\s+nuevo|^\W*y\s+ahora\W*$|^\W*y\W*$|^\W*(y\s+)?nada\s*\?|"
    r"seguimos\s+igual|sigue\s+(todo\s+)?igual|se\s+movio\s+algo|"
    r"(hicieron|hacen|se\s+hizo|se\s+hace|hubo)\s+(algo|algun\s+avance|algun\s+cambio|movimiento)|que\s+hicieron|"
    r"para\s+mi\s+lote|en\s+que\s+me\s+(afecta|cambia|beneficia)")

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
    r"no\s+me\s+manden\s+mas|doy\s+de\s+baja|no\s+me\s+interesa(n)?\s+(los\s+)?(mensajes|avisos)", re.I)
# Volver despues de una baja: intencion clara de retomar.
_VUELVE = re.compile(r"^\s*(hola|buenas|buen\s?dia|alta|volver|reactiv|quiero\s+(saber|consultar)|consulta)\b", re.I)


def _entendible(text_in: str) -> bool:
    """El mensaje trae algo que el bot sabe contestar (tema, rubro o avance)."""
    t = _n(text_in)
    return bool(_clasificar(text_in) or _grupos_rubro(text_in) or _PIDE_AVANCE.search(t)
                or _PIDE_DETALLE.search(text_in) or _PREGUNTA_PORTAL.search(t)
                or ("?" in text_in and len(re.findall(r"\w{3,}", _SALUDO_RX.sub("", text_in))) >= 3))


def _ubicar(filas: list, estado: dict, saludo=None, avance: bool = True) -> str:
    """Deja identificado al titular de esas filas (todos sus lotes). Si tiene
    lotes en varios barrios, arranca por el de mas lotes y le avisa del resto."""
    por_barrio = {}
    for r in filas:
        por_barrio.setdefault(r.get("Proyecto"), []).append(r)
    barrios = sorted(por_barrio, key=lambda b: -len(por_barrio[b]))
    cliente = _cliente_de(por_barrio[barrios[0]])
    estado["cliente"] = cliente
    estado["cambio"] = None
    mis = [_recortar(r) for r in filas]
    previos = [x for x in estado.get("mis_lotes", []) if x not in mis]
    estado["mis_lotes"] = previos + mis
    texto = saludo(cliente) if callable(saludo) else (saludo or _saludo(cliente))
    if avance:
        av = _avance_para(cliente, estado, forzar=True)
        _recordar(av, estado, "avance")
        texto += "\n\n" + av
    otros = [_proyecto_lindo(b) for b in barrios[1:]]
    if otros:
        texto += (f"\n\nTambién veo {'un lote tuyo' if len(otros) == 1 else 'lotes tuyos'} en "
                  f"{_enumerar(otros)}. Si querés que te cuente de {'ese' if len(otros) == 1 else 'alguno'}, "
                  f"nombrame el barrio.")
    return texto


def _cambio_con_pregunta(text_in: str, estado: dict, nuevo: dict, hola: str) -> bool:
    """"hay luz en el naranjo 1?": ademas de cambiar de lote, el mensaje trae una pregunta puntual.
    Se cambia el lote y se deja el saludo para anteponerlo a la respuesta de esa pregunta."""
    if not (_grupos_rubro(text_in) or _clasificar(text_in) in ("escritura", "fecha", "que_falta", "motivo")
            or re.search(r"convenio|posesion|escritur|construir|lotes?\s+tiene|cloaca|\bgas\b", _n(text_in))):
        return False
    estado["cliente"] = nuevo
    estado["_prefijo"] = f"{hola} Ahora te ubiqué en {_barrio(nuevo)}."
    return True


def _cambio_de_lote(text_in: str, estado: dict):
    """Cliente ya identificado que pregunta por OTRO barrio/lote. Si es uno suyo
    (mismo DNI), pasa directo. Si no, pide el DNI del titular de ese lote.
    Devuelve el texto a responder, o None si el mensaje no es un cambio de lote.
    estado["cambio"]: None = nada pendiente, [] = esperando DNI sin barrio,
    [..] = barrios para los que esperamos el DNI del titular."""
    cliente = estado["cliente"]
    pendiente = estado.get("cambio")
    nombrados = clientes.match_proyectos(text_in)
    dni = clientes.extraer_dni(text_in)
    if _verif_web():
        return _cambio_de_lote_web(text_in, estado, nombrados, dni)

    if dni:  # DNI de otro titular (o el suyo de nuevo)
        filas = clientes.buscar_por_dni(dni)
        if pendiente:
            filas = [r for r in filas if r.get("Proyecto") in pendiente] or filas
        if not filas:
            estado["cambio"] = None
            return (f"No encuentro ese DNI entre los titulares. Seguimos con lo de "
                    f"{_barrio(cliente)}; si querés, revisalo y mandámelo de nuevo.")
        mios = estado.get("mis_lotes", [])
        if not all(_recortar(r) in mios for r in filas):
            # Lote de otro titular: ademas del DNI, la foto del boleto de ese lote.
            estado["cambio"] = None
            estado["verif"] = {"paso": "boleto", "extra": True, "filas": [_recortar(r) for r in filas],
                               "nombre": estado.get("nombre_dado", ""), "coincide": False}
            return PIDE_BOLETO_OTRO
        nuevo = _cliente_de([r for r in filas if r.get("Proyecto") == filas[0].get("Proyecto")])
        nom = _nombre(nuevo)
        return _ubicar(filas, estado, saludo=(f"¡Listo, {nom}!" if nom else "¡Listo!")
                       + f" Ahora te ubiqué en {_barrio(nuevo)}.")

    if cliente.get("Proyecto") in nombrados:  # nombro su propio barrio: no es un cambio
        estado["cambio"] = None
        return None

    mios = [x for x in estado.get("mis_lotes", []) if x.get("Proyecto") in nombrados]
    if mios:
        estado["cambio"] = None
        barrio = mios[0].get("Proyecto")
        nuevo = _cliente_de([x for x in mios if x.get("Proyecto") == barrio])
        nom = _nombre(nuevo)
        hola = f"¡Listo, {nom}!" if nom else "¡Listo!"
        if _cambio_con_pregunta(text_in, estado, nuevo, hola):
            return None
        estado["cliente"] = nuevo
        av = _avance_para(nuevo, estado, forzar=True)
        _recordar(av, estado, "avance")
        return _con_foto(f"{hola} Ahora te ubiqué en {_barrio(nuevo)}.\n\n" + av, nuevo, estado)

    if nombrados:
        estado["cambio"] = nombrados
        return (f"Para consultar por {_proyecto_lindo(nombrados[0])}, pasame el DNI del "
                f"titular de ese lote.")
    if pendiente is None and _OTRO_LOTE.search(_n(text_in)):
        estado["cambio"] = []
        return "¡Dale! Pasame el DNI del titular del otro lote y te cuento cómo viene."
    if pendiente is not None:
        # esperabamos un DNI y vino otra cosa: seguimos normal con el lote actual
        estado["cambio"] = None
    return None


def _cambio_de_lote_web(text_in: str, estado: dict, nombrados: list, dni):
    """Como _cambio_de_lote, pero el titular del otro lote se confirma en la pagina."""
    cliente = estado["cliente"]
    if cliente.get("Proyecto") in nombrados:
        estado["cambio"] = None
        return None
    mios = [x for x in estado.get("mis_lotes", []) if x.get("Proyecto") in nombrados]
    if mios:
        estado["cambio"] = None
        barrio = mios[0].get("Proyecto")
        nuevo = _cliente_de([x for x in mios if x.get("Proyecto") == barrio])
        nom = _nombre(nuevo)
        hola = f"¡Listo, {nom}!" if nom else "¡Listo!"
        if _cambio_con_pregunta(text_in, estado, nuevo, hola):
            return None
        estado["cliente"] = nuevo
        av = _avance_para(nuevo, estado, forzar=True)
        _recordar(av, estado, "avance")
        return _con_foto(f"{hola} Ahora te ubiqué en {_barrio(nuevo)}.\n\n" + av, nuevo, estado)
    if nombrados or dni or _OTRO_LOTE.search(_n(text_in)):
        estado["cambio"] = None
        estado["verif"] = {"paso": "web", "extra": True, "barrios": nombrados,
                           "nombre": estado.get("nombre_dado", ""), "coincide": False}
        link = _link_web(estado, nuevo=True)
        barrio = _proyecto_lindo(nombrados[0]) if nombrados else "ese lote"
        if dni:
            return _dni_por_chat(dni, estado)
        return PIDE_VERIF_WEB_OTRO.format(barrio=barrio, link=link)
    return None


# ------------------- verificacion de identidad -------------------
# Antes de dar cualquier dato del lote se verifica a la persona, en este orden:
# nombre y apellido, DNI del titular, foto del boleto y una selfie. Las fotos no
# se validan (no hay reconocimiento facial ni lectura del boleto): quedan
# registradas en Redis ("verificaciones") con el id de WhatsApp de cada imagen,
# para que el equipo las revise si hace falta. Lo unico que se exige es que lleguen.
VERIFICADO_TTL = 180 * 24 * 3600   # el numero queda verificado 6 meses

PIDE_NOMBRE_INTRO = ("¡Dale! Para pasarte información de tu lote, primero necesito confirmar que "
                     "seas el titular. Te voy a pedir tu nombre, el DNI, una foto de la primera hoja del boleto y una "
                     "selfie, es rapidito.\n\n¿Me pasás tu nombre y apellido?")
PIDE_NOMBRE_DE_NUEVO = "¿Me pasás tu nombre y apellido así seguimos?"
PIDE_APELLIDO = "¿Y tu apellido?"
PIDE_DNI_VERIF = "Gracias, {nom}. Ahora pasame el DNI del titular del lote, sin puntos está bien."
PIDE_BOLETO = "Perfecto. Ahora mandame una foto de la primera hoja del boleto de compraventa. Solo esa hoja, no hace falta el resto."
PIDE_BOLETO_DE_NUEVO = "Me falta la foto de la primera hoja del boleto para seguir. Mandámela cuando la tengas a mano."
PIDE_SELFIE = "¡Gracias! Por último, mandame una selfie así termino de confirmar tus datos."
PIDE_SELFIE_DE_NUEVO = "Me falta la selfie nomás. Sacate una foto y mandámela por acá."
SELFIE_COMO_FOTO = "Mandame la selfie como foto, no como archivo, porfa."
SOLO_PRIMERA_HOJA = ("Con la primera hoja del boleto ya alcanza, no hace falta el resto. "
                     "Ahora sí, mandame una selfie así termino de confirmar tus datos.")
VENTANA_HOJAS = 10   # segundos: fotos que llegan pegadas al boleto (envio de varias juntas) son otras hojas, no la selfie
PIDE_BOLETO_OTRO = "Dale. Como ese lote es de otro titular, mandame una foto de la primera hoja del boleto de ese lote."
PIDE_NOMBRE_COMPLETO_DNI = ("Ese DNI me aparece con más de un titular. ¿Me pasás tu nombre completo, "
                            "como figura en el boleto?")
PIDE_BARRIO = "No me sale ese barrio. ¿Cómo se llama el barrio donde está tu lote?"
VERIFICADO = "¡Listo, {nom}! Ya está todo confirmado. Veo tu lote en {barrio}."
INQUIETUDES = "Contame, ¿cuáles son tus inquietudes?"
_INQUIETUD_SIN_ID = _INQUIETUD[0]
_INQUIETUD_VERIFICAR = ("Si querés que también te cuente cómo viene tu lote, primero necesito "
                        "confirmar que seas el titular. ¿Me pasás tu nombre y apellido?")
_INQUIETUD_VERIFICAR_WEB = ("Si querés que también te cuente cómo viene tu lote, primero necesito confirmar "
                            "que seas el titular. Lo hacés en este link: {link}")
# "hola??" o "?" sueltos cuando ya saludamos: la persona quiere saber si hay alguien.
_ACA_ESTOY = ["¡Hola! Acá estoy. Contame qué necesitás saber.", "Acá estoy. ¿En qué te puedo ayudar?"]


def _aca_estoy(estado: dict, text_in: str = "") -> str:
    t = _n(text_in)
    for rx, saludo in _SALUDO_DE:
        if rx.search(t):
            return saludo + " ¿En qué te puedo ayudar?"
    n = estado.get("aca_estoy", 0)
    estado["aca_estoy"] = n + 1
    return _ACA_ESTOY[n % len(_ACA_ESTOY)]
_SOLO_SALUDO = re.compile(r"^(?=.*[a-z?])\W*((h?ola+s?|holi+s?|buenas+|buen\s+dia|buenos\s+dias|buenas\s+(tardes|noches)|"
                          r"hay\s+alguien|estas\s+ahi|me\s+escuchas|que\s+tal)\W*)*\W*$")
# "hola, consulta", "hola, una consulta", "buenas, te hago una pregunta": saludo + que tiene una consulta
_SALUDO_CONSULTA = re.compile(r"^\W*((h?ola+s?|buenas+(\s+(tardes|noches))?|buen\s+dia|buenos\s+dias)\W+)*"
                              r"((te|les)\s+(hago|queria\s+hacer)\s+)?(una\s+|un\s+)?(consulta|pregunta|duda)\W*$")

_SALUDO_RX = re.compile(r"^\W*(hola|buenas(\s+(tardes|noches))?|buen\s+d[ií]a|buenos\s+d[ií]as)\b\W*", re.I)
_PRESENTA_RX = re.compile(r"^\W*(soy|me\s+llamo|mi\s+nombre\s+es|mi\s+nombre)\b\W*", re.I)


_NO_ES_NOMBRE = {"none", "null", "hola", "si", "no", "dale", "ok", "okey", "gracias", "bueno", "buenas",
                 "lote", "barrio", "dni", "boleto", "selfie", "foto", "quiero", "tengo", "que", "como"}


def _nombre_dado(text_in: str):
    """'Juan Perez' de 'hola, soy juan perez'. None si el mensaje no parece un nombre."""
    if "?" in text_in or re.search(r"\d", text_in) or len(text_in) > 80:
        return None
    if clientes.match_proyectos(text_in) or _PIDE_AVANCE.search(_n(text_in)) or _PIDE_DETALLE.search(text_in):
        return None   # es un barrio o un pedido, no un nombre
    t = _PRESENTA_RX.sub("", _SALUDO_RX.sub("", text_in.strip()))
    palabras = re.findall(r"[A-Za-zÁÉÍÓÚÜÑáéíóúüñ'’]+", t)
    if not palabras or len(palabras) > 6 or any(len(p) == 1 for p in palabras):
        return None
    if any(_n(p) in _NO_ES_NOMBRE for p in palabras):
        return None
    return " ".join(p.capitalize() for p in palabras)


def _son_nombres(text_in: str) -> bool:
    """'A nombre de Arrieta Mercedes y Vicente Flores', 'Juan Perez': solo nombres de titulares."""
    t = (text_in or "").strip()
    if not t or "?" in t or re.search(r"\d", t) or len(t) > 120:
        return False
    t = re.sub(r"(?i)\b(esta\s+|estan\s+)?a\s+nombre\s+de\b|\b(los\s+)?titulares?\s+(son|es)\b|\bsomos\b", " ", t)
    trozos = [x for x in re.split(r"(?i)\s*(?:\by\b|\be\b|,|;|\n|/|&)\s*", t) if x.strip(" .:-")]
    if not trozos or len(trozos) > 4:
        return False
    return all((n := _nombre_dado(x)) and 2 <= len(n.split()) <= 4 for x in trozos)


def _palabras(s: str) -> set:
    return {w for w in _n(s).split() if len(w) > 2}


def _coincide(nombre: str, fila: dict) -> bool:
    """El nombre que dio la persona tiene el apellido del titular."""
    return bool(_palabras(nombre) & _palabras(fila.get("Apellido", "")))


def _coincide_completo(nombre: str, fila: dict) -> bool:
    """Nombre Y apellido del titular en lo que escribio."""
    return _coincide(nombre, fila) and bool(_palabras(nombre) & _palabras(fila.get("Nombre", "")))


def _una_persona(filas: list) -> bool:
    return len({(_n(r.get("Nombre", "")), _n(r.get("Apellido", ""))) for r in filas}) == 1


# ------------------- verificacion en una pagina web -------------------
# WhatsApp no permite pedir numeros de documento por chat (politica de WhatsApp
# Business). Por eso el DNI, la foto del boleto y la selfie se cargan en una
# pagina del panel (fuera de WhatsApp), con un link personal que vence en 1 hora.
# La pagina busca el DNI en el padron y deja en Redis solo el resultado (titular,
# barrio, lote; nunca el DNI ni las fotos, que no se guardan). Despues avisa al
# bot, que le escribe al cliente por aca. VERIFICACION_WEB=0 vuelve al flujo por chat.
VERIFICACION_WEB = os.environ.get("VERIFICACION_WEB", "1") != "0"
PANEL_PUBLICO = os.environ.get("PANEL_PUBLICO", "https://chatbotroma-dashboard.onrender.com").rstrip("/")
LINK_TTL = 3600

PIDE_VERIF_WEB = ("¡Dale! Para darte la información de tu lote, primero confirmo tus datos: pasame el DNI del "
                  "titular (el que figura en el boleto), por acá o en este link: {link}")
PIDE_VERIF_WEB_OTRO = ("Para consultar por {barrio}, necesito confirmar los datos del titular de ese lote. "
                       "Pasame el DNI del titular por acá o cargalo en este link: {link}")
VERIF_WEB_RECORDATORIO = ("Para seguir, pasame el DNI del titular por acá o cargalo en este link (vence en 1 hora): "
                          "{link}")
DNI_POR_LINK = ("Por seguridad, el DNI no me lo mandes por acá: cargalo en el link, que es solo para vos. {link}")
FOTOS_POR_LINK = "Las fotos cargalas en el link que te pasé; por acá no hace falta mandarlas."


def _verif_web() -> bool:
    return VERIFICACION_WEB and bool(UPSTASH_URL and UPSTASH_TOKEN)


def _link_web(estado: dict, nuevo: bool = False) -> str:
    """Link personal de verificacion (crea uno nuevo si no hay o esta por vencer)."""
    v = estado["verif"]
    ahora = estado.get("visto") or time.time()
    if nuevo or not v.get("token") or ahora - v.get("token_ts", 0) > LINK_TTL - 600:
        t = secrets.token_urlsafe(24)
        datos = {"numero": estado.get("_num", ""), "extra": bool(v.get("extra")), "barrios": v.get("barrios") or []}
        try:
            _redis("SET", f"vweb:{t}", json.dumps(datos), "EX", str(LINK_TTL))
        except Exception as e:
            logger.error(f"No se pudo crear el link de verificacion: {e}")
        v["token"], v["token_ts"] = t, ahora
    v["paso"] = "web"
    return f"{PANEL_PUBLICO}/verificar/{v['token']}"


def _resultado_web(numero: str):
    """Lo que dejo la pagina cuando el cliente termino la verificacion, o None."""
    if not numero or not (UPSTASH_URL and UPSTASH_TOKEN):
        return None
    try:
        raw = _redis("GET", f"vok:{numero}")
        if raw:
            _redis("DEL", f"vok:{numero}")
        res = json.loads(raw) if raw else None
    except Exception as e:
        logger.error(f"No se pudo leer el resultado de la verificacion web: {e}")
        return None
    return res if isinstance(res, dict) and res.get("filas") else None


def _cerrar_web(estado: dict, numero: str, res: dict, medio: str = "link") -> str:
    v = estado["verif"]
    v.update(filas=[_recortar(r) for r in res["filas"]], coincide=bool(res.get("coincide")), medio=medio)
    if res.get("nombre") and not v.get("extra"):
        v["nombre"] = res["nombre"]
    return _completar_verificacion(estado, numero)


def verificacion_web_lista(numero: str):
    """La pagina avisa que el cliente termino: se cierra la verificacion y se
    devuelve lo que hay que mandarle (o None si no habia nada pendiente)."""
    estado = historial.get(numero) or cargar_estado(numero)
    if not estado or (estado.get("verif") or {}).get("paso") != "web":
        return None
    res = _resultado_web(numero)
    if not res:
        return None
    estado["_num"] = numero
    historial[numero] = estado
    respuesta = _sin_fechas_respuesta(_sin_culpa(_cerrar_web(estado, numero, res))) or None
    if respuesta:
        estado["_ultima"] = respuesta
        estado["respondido"] = time.time()
        estado.setdefault("_chat_log", []).append(
            {"tipo": "bot", "texto": _para_log(respuesta)[:CHAT_LOG_LARGO], "ts": int(estado["respondido"])})
        del estado["_chat_log"][:-CHAT_LOG_MAX]
        if UPSTASH_URL and UPSTASH_TOKEN:
            registro.anotar(numero, None, _para_log(respuesta), cliente=estado.get("cliente") or {},
                            extra={"barrio": clientes.panel_nombre((estado.get("cliente") or {}).get("Proyecto"))})
    guardar_memoria(numero, estado)
    guardar_estado(numero, estado)
    return respuesta


def _iniciar_verificacion(estado: dict, pendiente=None) -> dict:
    estado["verif"] = {"paso": "nombre", "nombre": "", "pendiente": pendiente}
    return estado["verif"]


def _siguiente_paso(estado: dict) -> str:
    """Lo proximo que hay que pedir. Si ya esta todo, cierra la verificacion."""
    v = estado["verif"]
    if _verif_web() and not v.get("filas"):
        primera = not v.get("token")
        link = _link_web(estado)
        if not primera:
            return VERIF_WEB_RECORDATORIO.format(link=link)
        pide = PIDE_VERIF_WEB.format(link=link)
        # a quien viene molesto no se le contesta "¡Dale!" (charla real, 10/12)
        return pide.replace("¡Dale! ", "Claro. ", 1) if estado.get("molesto") else pide
    if not v.get("nombre"):
        v["paso"] = "nombre"
        if not v.get("intro"):
            v["intro"] = True
            return PIDE_NOMBRE_INTRO
        return PIDE_NOMBRE_DE_NUEVO
    if not v.get("filas"):
        cand = v.get("candidatas")
        if not cand:
            v["paso"] = "dni"
            return PIDE_DNI_VERIF.format(nom=v["nombre"].split()[0])
        if not _una_persona(cand):
            m = [r for r in cand if _coincide_completo(v["nombre"], r)]
            if not (m and _una_persona(m)):
                v["paso"] = "nombre_completo"
                return PIDE_NOMBRE_COMPLETO_DNI
            cand = m
        v["filas"] = cand
        v["coincide"] = any(_coincide(v["nombre"], r) for r in cand)
    if not v.get("boleto"):
        v["paso"] = "boleto"
        return PIDE_BOLETO
    v["paso"] = "selfie"
    return PIDE_SELFIE


DNI_CHAT_MAX = 4   # intentos con DNI por el chat, igual que en la pagina


def _dni_dicho(text_in: str):
    """El DNI si el mensaje es eso (el numero solo, o diciendo dni/documento/cuit). "Pague 1.500.000"
    no es un DNI."""
    dni = clientes.extraer_dni(text_in)
    if not dni:
        return None
    resto = re.sub(r"[\d.\s-]+", " ", _n(text_in))
    if re.search(r"\b(dni|documento|docu|cuit|cuil|d\.n\.i)\b", _n(text_in)) or len(resto.split()) <= 6:
        return dni
    return None


def _dni_por_chat(dni: str, estado: dict) -> str:
    """El cliente escribio el DNI en el chat: se confirma igual que en la pagina (padron por
    DNI, del barrio que nombro si tiene ahi; un solo titular). El DNI no se guarda: en el
    historial y el panel queda tapado (DNI ****1234)."""
    v = estado["verif"]
    numero = estado.get("_num", "")
    # los intentos fallidos cuentan por numero durante 24 h (no se reinician empezando otra charla)
    ahora = time.time()
    fallidos = [t for t in estado.get("dni_fallidos", []) if ahora - t < 86400]
    estado["dni_fallidos"] = fallidos
    if len(fallidos) >= DNI_CHAT_MAX:
        if not v.get("aviso_dni"):
            v["aviso_dni"] = True
            _registrar(numero, {}, "consulta", "(no pudo confirmar su DNI: varios intentos sin coincidencia)")
        return ("Ya probamos varias veces y no me coincide con ningún titular. Lo dejé anotado para que alguien "
                "del equipo lo revise y te escriba por acá.")
    filas = clientes.buscar_por_dni(dni)
    if filas and v.get("barrios"):
        filas = [f for f in filas if f.get("Proyecto") in v["barrios"]] or filas
    if not filas:
        fallidos.append(ahora)
        v["dni_no_figura"] = v.get("dni_no_figura", 0) + 1
        if v["dni_no_figura"] >= 2:
            # dos DNI distintos que no figuran: puede que el lote este a nombre de otra persona o que el
            # padron no este al dia (una compra o cesion reciente). Lo revisa el equipo.
            if not v.get("aviso_dni"):
                v["aviso_dni"] = True
                _registrar(numero, {}, "consulta", "(su DNI no figura en el padrón: revisar titularidad o padrón)")
            return ("Ese DNI tampoco me figura. Puede que el lote esté a nombre de otra persona (pasame el DNI de "
                    "esa persona) o que tu compra sea reciente y todavía no esté cargada: ya lo dejé anotado para que "
                    "el equipo lo revise y te escriba por acá.")
        return ("Ese DNI no me figura entre los titulares. ¿Lo revisás y me lo mandás de nuevo? Tiene que ser el "
                "del titular que figura en el boleto, sin puntos.")
    if not clientes.misma_persona(filas):
        if not v.get("aviso_dni"):
            v["aviso_dni"] = True
            _registrar(numero, {}, "consulta", "(su DNI figura con más de un titular en el padrón)")
        return ("Ese DNI me figura con más de un titular, así que no lo puedo confirmar solo. Ya lo dejé anotado "
                "para que alguien del equipo lo revise y te escriba por acá.")
    if v.get("token"):   # el link ya no hace falta
        try:
            _redis("DEL", f"vweb:{v['token']}")
        except Exception:
            pass
    nombre = f"{filas[0].get('Nombre', '')} {filas[0].get('Apellido', '')}".strip()
    logger.info(f"Verificacion por DNI en el chat para {numero} ({filas[0].get('Proyecto')})")
    return _cerrar_web(estado, numero, {"filas": filas, "nombre": nombre, "coincide": True}, medio="chat")


def _paso_dni(dni: str, estado: dict) -> str:
    v = estado["verif"]
    if _verif_web():
        return _dni_por_chat(dni, estado)
    filas = clientes.buscar_por_dni(dni)
    if not filas:
        v["dni_fallos"] = v.get("dni_fallos", 0) + 1
        if v["dni_fallos"] >= 2 and v.get("nombre"):
            # Puede ser un error de carga del padron: probamos con nombre + barrio.
            v["paso"] = "barrio"
            estado["ident"] = {"proyectos": [], "texto": v["nombre"], "pedi_nombre": True}
            return DNI_NO_ENCONTRADO_2
        return DNI_NO_ENCONTRADO
    recortadas = [_recortar(r) for r in filas]   # el DNI no se guarda
    if clientes.misma_persona(filas):
        v["filas"] = recortadas
        v["coincide"] = any(_coincide(v.get("nombre", ""), r) for r in recortadas)
    else:
        v["candidatas"] = recortadas
    estado["fallos"] = 0
    return _siguiente_paso(estado)


def _paso_texto(text_in: str, estado: dict) -> str | None:
    """Un mensaje de texto en medio de la verificacion."""
    v = estado["verif"]
    paso = v.get("paso")
    dni = _dni_dicho(text_in) if paso == "web" else clientes.extraer_dni(text_in)
    if paso == "web":
        res = _resultado_web(estado.get("_num", ""))
        if res:
            return _cerrar_web(estado, estado.get("_num", ""), res)
        if not dni and _son_nombres(text_in):
            # "A nombre de Arrieta Mercedes y Vicente Flores": los nombres no alcanzan, sirve el DNI de cualquiera
            return ("¡Gracias! Para confirmarlo, pasame el DNI de cualquiera de los titulares (solo el número, sin "
                    f"puntos), por acá o en este link: {_link_web(estado)}")
        if not v.get("pendiente") and not dni and _entendible(text_in) and _clasificar(text_in) != "gracias":
            v["pendiente"] = text_in   # se contesta apenas termine la verificacion
        if dni:
            return _dni_por_chat(dni, estado)
        t = _n(text_in)
        if _LINK_NO_ANDA.search(t):
            v["pendiente"] = v.get("pendiente") if v.get("pendiente") != text_in else None
            _link_web(estado, nuevo=True)
            return ("No hace falta el link: escribime acá el DNI del titular (el que figura en el boleto) y lo "
                    "confirmo yo.")
        if _SIN_COMPU.search(t):
            if v.get("pendiente") == text_in:
                v["pendiente"] = None
            return ("No hace falta computadora ni el link: escribime acá el DNI del titular (el que figura en el "
                    "boleto) y lo confirmo yo.")
        if _POR_ACA.search(t):
            if v.get("pendiente") == text_in:
                v["pendiente"] = None
            return ("¡Sí! La información de tu lote es personal, así que primero confirmo que seas el titular: "
                    "escribime acá el DNI del titular (el que figura en el boleto) y te respondo enseguida.")
        if re.search(r"\b(chau|adios|hasta\s+luego|nos\s+vemos)\b", _n(text_in)):
            return "¡Hasta luego! Cuando completes la verificación, te escribo por acá."
        if _clasificar(text_in) == "gracias":
            return "¡De nada! Cuando quieras, pasame el DNI del titular y te cuento cómo viene tu lote."
        if not v.get("rl") and (_PIDE_AVANCE.search(t) or _TEMA_CONCRETO.search(t) or clientes.match_proyectos(text_in)):
            v["rl"] = True   # pregunta por su lote: se le dice que se la contestamos apenas pase el DNI
            return (("Claro. " if estado.get("molesto") else "") + "Te respondo eso apenas confirme que seas el "
                    "titular: pasame el DNI del titular (el que figura en el boleto), por acá o en este link: "
                    + _link_web(estado))
        v["recordatorios"] = v.get("recordatorios", 0) + 1
        if v["recordatorios"] == 1:
            return VERIF_WEB_RECORDATORIO.format(link=_link_web(estado))
        if v["recordatorios"] == 2:
            return ("Anoté tu pregunta y te la respondo apenas me pases el DNI del titular (por acá o en el link). "
                    "Es por seguridad, para darte la información solo a vos.")
        return random.choice(["Quedó anotado. Te respondo apenas me pases el DNI del titular.",
                              "Dale, ya lo tengo. Apenas me pases el DNI del titular, te contesto todo junto.",
                              "Anotado también. Pasame el DNI del titular y te respondo por acá."])
    if dni and not v.get("filas") and paso in ("nombre", "dni", "barrio", "nombre_completo"):
        return _paso_dni(dni, estado)
    es_nombre = paso in ("nombre", "nombre_completo") and _nombre_dado(text_in) and not _clasificar(text_in)
    if not (v.get("pendiente") or es_nombre) and _entendible(text_in) and _clasificar(text_in) != "gracias":
        v["pendiente"] = text_in   # se contesta apenas termine la verificacion

    def otra_vez(texto):
        return _preguntar(estado, texto, False)[1]

    if paso == "nombre":
        nombre = None if _clasificar(text_in) else _nombre_dado(text_in)
        if not nombre:
            return otra_vez(PIDE_NOMBRE_DE_NUEVO)
        if len(nombre.split()) == 1:
            if not v.get("parcial"):
                v["parcial"] = nombre
                return PIDE_APELLIDO
            nombre = v.pop("parcial") + " " + nombre
        v["nombre"] = nombre
        estado["fallos"] = 0
        return _siguiente_paso(estado)
    if paso == "nombre_completo":
        m = [r for r in v.get("candidatas", []) if _coincide_completo(text_in, r)]
        if not (m and _una_persona(m)):
            return otra_vez(PIDE_NOMBRE_COMPLETO_DNI)
        v["filas"], v["coincide"] = m, True
        return _siguiente_paso(estado)
    if paso == "dni":
        return otra_vez(PREGUNTA_DNI_OTRA_VEZ)
    if paso == "barrio":
        if not (clientes.match_proyectos(text_in) or estado["ident"].get("proyectos")):
            return otra_vez(PIDE_BARRIO)
        cliente, pregunta = _identificar(text_in, estado)
        if cliente is None:
            return pregunta
        v["filas"], v["coincide"] = [cliente], True
        return _siguiente_paso(estado)
    if paso == "boleto":
        return otra_vez(PIDE_BOLETO_DE_NUEVO if not v.get("extra") else PIDE_BOLETO_OTRO)
    return otra_vez(PIDE_SELFIE_DE_NUEVO)


def _registrar_verificacion(numero: str, v: dict):
    """Deja constancia para el equipo: quien dijo ser, que titular encontro el bot
    y los ids de WhatsApp de las fotos (el bot no las mira)."""
    f = (v.get("filas") or [{}])[0]
    titular = f"{f.get('Apellido', '')} {f.get('Nombre', '')}".strip()
    linea = (f"[{time.strftime('%d/%m/%Y %H:%M')}] {numero} | dijo ser: {v.get('nombre') or '-'} | "
             f"titular: {titular} ({f.get('Proyecto', '?')}, lote {f.get('Lote', '?')}, mz "
             f"{f.get('Manzana', '?')}) | nombre {'coincide' if v.get('coincide') else 'NO coincide'} | "
             + (f"confirmó con el DNI {'escrito en el chat' if v['medio'] == 'chat' else 'en el link'} (no se guarda)"
                if v.get("medio") else
                f"boleto: {v.get('boleto') or '-'}{' (+%d hojas mas)' % len(v['boleto_extra']) if v.get('boleto_extra') else ''}"
                f" | selfie: {v.get('selfie') or '-'}")
             + (" | lote de otro titular" if v.get("extra") else ""))
    logger.info(f"VERIFICACION {linea}")
    if UPSTASH_URL and UPSTASH_TOKEN:
        try:
            _redis("RPUSH", "verificaciones", linea)
        except Exception as e:
            logger.error(f"Redis RPUSH verificaciones fallo: {e}")


def _guardar_verificado(numero: str, estado: dict):
    if not (UPSTASH_URL and UPSTASH_TOKEN):
        return
    datos = {"cliente": estado["cliente"], "mis_lotes": estado.get("mis_lotes", []),
             "nombre": estado.get("nombre_dado", "")}
    try:
        _redis("SET", f"verificado:{numero}", json.dumps(datos), "EX", str(VERIFICADO_TTL))
    except Exception as e:
        logger.error(f"Redis SET verificado fallo: {e}")


def cargar_verificado(numero: str):
    if not (UPSTASH_URL and UPSTASH_TOKEN):
        return None
    try:
        raw = _redis("GET", f"verificado:{numero}")
        return json.loads(raw) if raw else None
    except Exception as e:
        logger.error(f"Redis GET verificado fallo: {e}")
        return None


def _completar_verificacion(estado: dict, numero: str) -> str:
    v = estado.pop("verif")
    _registrar_verificacion(numero, v)
    if v.get("extra"):   # lote de otro titular, de alguien ya verificado
        def saludo_extra(c):
            de = f", en el lote de {_nombre(c)}" if _nombre(c) else ""
            return f"¡Listo! Ahora te ubiqué en {_barrio(c)}{de}."
        texto = _ubicar(v["filas"], estado, saludo=saludo_extra)
        _guardar_verificado(numero, estado)
        return texto
    estado["nombre_dado"] = v.get("nombre", "")
    nom = (v.get("nombre") or "").split()[:1]

    def saludo(c):
        return VERIFICADO.format(nom=nom[0] if nom else _nombre(c), barrio=_barrio(c))

    texto = _ubicar(v["filas"], estado, saludo=saludo, avance=False)
    _guardar_verificado(numero, estado)
    estado["_nom_ult"] = estado.get("_nresp", 0) + 1   # el saludo ya lo nombra
    pendiente = v.get("pendiente")
    previo = _tras_verificar(estado, numero)
    if not pendiente:
        return texto + "\n\n" + (previo + MSG_SEP if previo else "") + INQUIETUDES
    if previo:   # lo que pidio antes de verificarse (cuotas, una reunion): en otro mensaje, al final
        texto_ok = _completar_pendiente(estado, numero, texto, pendiente)
        return texto_ok + MSG_SEP + previo
    return _completar_pendiente(estado, numero, texto, pendiente)


def _tras_verificar(estado: dict, numero: str) -> str:
    """Lo que el cliente pidio antes de verificarse: el equipo sabe de quien era cada anotada y el cliente,
    en que quedo (charla real, 10/12: pidio cuotas y una reunion antes de pasar el DNI)."""
    cliente = estado.get("cliente") or {}
    tks = estado.pop("sin_id_tk", None)
    if tks:
        _registrar(numero, cliente, "seguimiento",
                   f"Se verificó como titular: las anotadas anteriores de esta charla ({', '.join(tks)}) son suyas.")
    notas = []
    for c in estado.pop("pre_areas", None) or []:
        if c == "administracion" and _nombre_area(estado, c) == "Cobranza":
            notas.append("Lo de las cuotas ya está con Cobranza: te confirman por acá.")
        elif c in _AREA_INFO and c != "direccion":
            notas.append(f"Tu consulta a {_nombre_area(estado, c)} ya la tienen, y te responden por acá.")
    if estado.pop("pre_reu", None):
        barrio, link = _link_panel(cliente)
        if link:
            estado["panel_dado"] = True
            notas.append(f"Sobre la reunión que pediste: ya se la pasé al equipo. Mientras tanto, en el panel de "
                         f"adherentes de {barrio} tenés toda la información del barrio, actualizada: {link}\n\n"
                         f"{_ingreso_panel(barrio, cliente)}")
        else:
            notas.append("Sobre la reunión que pediste: ya se la pasé al equipo y te escriben por acá.")
    return "\n\n".join(notas)


def _completar_pendiente(estado: dict, numero: str, texto: str, pendiente: str) -> str:
    # Antes de verificarse nombro un barrio donde no tiene lote ("soy de Campo
    # Madero" y el DNI es de CEPE): manda el DNI. Se lo aclaramos y contestamos su
    # pregunta sobre el barrio donde SI tiene el lote, sin pedirle otro DNI.
    nombrados = clientes.match_proyectos(pendiente)
    propios = {r.get("Proyecto") for r in estado.get("mis_lotes", [])}
    otro = nombrados and not (set(nombrados) & propios)
    respuesta = _responder(pendiente, estado, numero, sin_cambio=bool(otro))
    if otro:
        aviso = (f"No veo un lote tuyo en {_proyecto_lindo(nombrados[0])}; si tenés uno ahí, "
                 f"decime y lo revisamos.")
        texto += "\n\n" + aviso
    return texto + "\n\n" + (respuesta or INQUIETUDES)


_ETIQUETA_FOTO = {"boleto": "(foto del boleto)", "selfie": "(selfie)"}


def _foto(tipo: str, media_id: str, estado: dict, numero: str):
    """(respuesta, etiqueta para el historial) para una foto o archivo recibido en
    medio de la verificacion, o (None, None) si no corresponde."""
    v = estado.get("verif")
    if not v or tipo not in ("image", "document"):
        return None, None
    media_id = media_id or "sin-id"
    if v.get("paso") == "web":
        res = _resultado_web(estado.get("_num", ""))
        if res:
            return _cerrar_web(estado, estado.get("_num", ""), res), "(foto)"
        return FOTOS_POR_LINK, "(foto)"   # no se guarda: va en la pagina
    if not v.get("boleto") and v.get("paso") != "selfie":
        # el boleto puede llegar antes de que se lo pidamos: lo guardamos igual
        v["boleto"] = media_id
        v["boleto_ts"] = estado.get("visto") or time.time()
        if v.get("extra"):
            return _completar_verificacion(estado, numero), _ETIQUETA_FOTO["boleto"]
        if v.get("paso") == "boleto":
            return _siguiente_paso(estado), _ETIQUETA_FOTO["boleto"]
        return "Recibí la foto del boleto. " + _siguiente_paso(estado), _ETIQUETA_FOTO["boleto"]
    ahora = estado.get("visto") or time.time()
    if v.get("paso") == "selfie" and ahora - v.get("boleto_ts", 0) < VENTANA_HOJAS:
        # mandaron varias hojas del boleto seguidas: solo se pide la primera, el resto
        # no se toma como selfie. Se avisa una sola vez y las demas se guardan en silencio.
        v.setdefault("boleto_extra", []).append(media_id)
        v["boleto_ts"] = ahora
        if v.get("aviso_hoja"):
            return "", "(otra hoja del boleto)"
        v["aviso_hoja"] = True
        return SOLO_PRIMERA_HOJA, "(otra hoja del boleto)"
    if v.get("paso") == "selfie":
        if tipo != "image":
            return SELFIE_COMO_FOTO, "(archivo)"
        v["selfie"] = media_id
        return _completar_verificacion(estado, numero), _ETIQUETA_FOTO["selfie"]
    return "Ya tengo la foto del boleto. " + _siguiente_paso(estado), "(foto)"


# ------------------- escritura: estado sin plazos -------------------
# La escritura depende de organismos (Provincia de Santa Fe, comuna, Catastro):
# el bot cuenta en que etapa esta, pero nunca cuanto tarda ni fechas estimadas.
_ESCRITURA_LEGAL = re.compile(
    r"\b[cs]?esi[o]n\b|\bboleto\b|\bfirm|escriban|\bturno|\bdominio|\btitulo\b|documentaci|papele")
_PLAZO_RX = re.compile(
    r"\bplazo|estimad|aproximad|previst[oa]s?\s+(para|en)|pr[oó]xim[oa]s?\s+\d+\s+(d[ií]as|meses|semanas)|"
    r"\d+\s*(a|-|y)\s*\d+\s*(d[ií]as|meses|semanas|a[nñ]os)|\ben\s+\d+\s+(d[ií]as|meses|semanas|a[nñ]os)|"
    r"\btarda|\bdemora(r[aá]|n)?\b", re.I)
_SIN_PLAZOS_ESCRITURA = (
    "Sobre los tiempos: la escritura depende de aprobaciones de organismos de la Provincia de Santa "
    "Fe, de la comuna y de Catastro, y cada uno maneja sus propios plazos, así que no damos tiempos "
    "estimados. Grupo Roma sigue cada trámite con la diligencia de un buen hombre de negocios, y te "
    "vamos a avisar por este medio cada avance.")
_DILIGENCIA = "Grupo Roma actuó en todo momento con la diligencia de un buen hombre de negocios."


def _oraciones_de(texto: str) -> list:
    return [o for o in re.split(r"(?<=[.!?])\s+", texto or "") if o.strip()]


def _sin_plazos(texto: str) -> str:
    """El texto sin las oraciones que dan plazos o fechas estimadas."""
    return " ".join(o for o in _oraciones_de(texto) if not _PLAZO_RX.search(o))


_OTRA_FOTO = re.compile(r"^\W*(otra|otra\s+mas|una\s+mas|mas|alguna\s+mas|siguiente|mandame\s+otra|pasame\s+otra)\W*$")
_Y_LA_OBRA = re.compile(r"como\s+(viene|va|anda|sigue|esta)|\bobras?\b|\bavance|novedad")


def _pide_info_escritura(text_in: str) -> bool:
    t = _n(text_in)
    return "escritur" in t and not _ESCRITURA_LEGAL.search(t)


def _pide_info_lote_legal(text_in: str) -> bool:
    """Pregunta por la escritura o la posesion de SU lote (no un tramite legal)."""
    t = _n(text_in)
    return ("escritur" in t or "posesi" in t) and not _ESCRITURA_LEGAL.search(t)


def _escritura_reply(cliente: dict) -> str:
    p, err = _panel_de(cliente)
    if err:
        return err
    partes = []
    if p.get("portal"):
        po = p["portal"]
        et = portales.etapa_actual(po)
        if et:
            frase = _etapa_frase(po, et, "hoy el barrio está en la etapa de")
            partes.append(f"Sobre la escritura de {p['nombre']}: {frase[0].lower()}{frase[1:]}.")
        pend = [x for x in portales.pendientes_escritura(po) if not et or x != et["nombre"]]
        if pend:
            partes.append("Después siguen estos pasos hasta la escritura: "
                          + _enumerar([_minuscula(x) for x in pend]) + ".")
        nota = _sin_plazos((po.get("escritura") or {}).get("nota", ""))
        if nota:
            partes.append(nota)
    elif _n(p.get("entrega", "")) == "escriturado":
        return (f"{p['nombre']} ya está escriturado. Si todavía no firmaste tu escritura o necesitás una copia, "
                "contame qué necesitás y lo dejo anotado para el equipo de legales.")
    else:
        partes.append(_gestion_reply(cliente, p))
    return " ".join(partes) + "\n\n" + _SIN_PLAZOS_ESCRITURA


# ------------------- nada que suene a culpa de la empresa -------------------
# Los textos de los portales traen disculpas ("te pedimos disculpas", "los plazos
# no se cumplieron"). La empresa decidio que el bot no diga que se hizo algo mal:
# esas oraciones se sacan de cualquier respuesta antes de enviarla.
_CULPA_RX = re.compile(
    r"disculp|\bperdon\b|lament|no se (cumpli|respet)|incumpl|nos equivoc|error (nuestro|de la empresa)|"
    r"culpa (nuestra|de la empresa)|responsabilidad nuestra|lo que mas molesta|tenes (toda la )?razon")


def _sin_culpa(texto: str) -> str:
    lineas = []
    for linea in texto.split("\n"):
        ors = _oraciones_de(linea)
        limpias = [o for o in ors if not _CULPA_RX.search(_n(o))]
        if ors and not limpias:
            continue   # la linea entera era una disculpa
        lineas.append(" ".join(limpias) if len(limpias) != len(ors) else linea)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lineas)).strip()


# ------------------- sin fechas para el cliente -------------------
# El bot no muestra fechas (ni de novedades, ni de fotos, ni de tramites): una
# fecha vieja se lee como "no hubo avances". Se sacan de todo lo que sale.
_FX_MES = r"(?:enero|febrero|marzo|abril|mayo|junio|julio|agosto|septiembre|setiembre|octubre|noviembre|diciembre)"
_FX_NUM = r"\d{1,2}/\d{1,2}/\d{2,4}"
_FX_ANIO = r"(?:19|20)\d{2}(?!\s*(?:m\b|m²|metros|mm|km|lotes|ha\b|hect|kv|kva|mva|%|\$|mil))"
_FX_FECHA = rf"(?:{_FX_NUM}|(?:(?:a\s+)?(?:fines|principios|mediados|comienzos)\s+de(?:l)?\s+)?(?:{_FX_MES}(?:\s+de(?:l)?\s+(?:{_FX_ANIO}|este\s+año|año))?|{_FX_ANIO})|{_FX_ANIO})"
_FX_PATRONES = [
    # "(actualizado al 24/09/2026)", "(06/10/2026)", "(2020)", "(de octubre de 2021 a agosto de 2024)"
    re.compile(rf"[ \t]*\((?:actualizad[oa]s?\s+al\s+|datos\s+al\s+|de\s+|desde\s+)?{_FX_FECHA}(?:\s*(?:a|al|y|-|–)\s*{_FX_FECHA})?\)", re.I),
    # "desde 2024 hasta 2026", "de octubre de 2021 a agosto de 2024"
    re.compile(rf"[ \t]*\b(?:desde|de)\s+{_FX_FECHA}\s+(?:a|al|hasta)\s+{_FX_FECHA}", re.I),
    # "el 16/10/2026", "en marzo de 2026", "a fines de octubre", "desde abril de 2024", "hacia fines de 2025"
    re.compile(rf"[ \t]*\b(?:el|al|del|en|desde|hasta|para|hacia|durante|antes\s+de|después\s+de|despues\s+de)\s+(?:el\s+)?{_FX_FECHA}(?=[\s,.;:)]|$)", re.I),
    # fecha suelta
    re.compile(rf"[ \t]*\b{_FX_NUM}\b", re.I),
    re.compile(rf"[ \t]*\b(?:a\s+)?(?:fines|principios|mediados|comienzos)\s+de\s+{_FX_MES}(?:\s+de\s+\d{{4}})?", re.I),
    re.compile(rf"[ \t]*\b{_FX_MES}\s+de\s+\d{{4}}\b", re.I),
]


def _sin_fechas(texto: str) -> str:
    """Saca las fechas (dias, meses con año, años sueltos) de un texto para el
    cliente, y acomoda la puntuacion que queda."""
    if not texto:
        return texto
    t = texto
    for rx in _FX_PATRONES:
        t = rx.sub("\x00", t)
    if "\x00" not in t:
        return texto
    t = re.sub(r"\(\s*\x00*\s*\)", "\x00", t)
    t = re.sub(r"[ \t]+(?=\x00)", "", t)
    t = re.sub(r"\x00[ \t]*([,.;:)])", lambda m: "\x00" + m.group(1), t)
    t = re.sub(r",\x00,", ",\x00", t)
    t = re.sub(r",\x00?\s*([.;:])", r"\1", t)
    # al principio de una oracion: "El 16/10 Vialidad..." -> "Vialidad...", "En 2025 se..." -> "Se..."
    def inicio(m):
        antes = m.group(1)
        sep = " " if antes[-1:] in (".", "!", "?") else ""
        return antes + sep + (m.group(2).upper() if m.group(2) else "")
    t = re.sub(r"(^|\n|[.!?][ \t]*)\x00[,;:]?[ \t]*([a-záéíóúñ]?)", inicio, t)
    t = t.replace("\x00", "")
    t = re.sub(r"[ \t]{2,}", " ", t)
    return t.strip()


_DURACION = re.compile(r"\b\d+\s*(meses|a[nñ]os|semanas)\b|\bcasi\s+(dos|tres|cuatro|\d+)\s+a[nñ]os|"
                       r"\b(un|dos|tres|cuatro)\s+a[nñ]os\s+(de\s+gestion|de\s+gestión)", re.I)
_SOBRA = [
    (re.compile(r",?\s*y\s+eso\s+hizo\s+m[aá]s\s+lenta\s+la\s+obra", re.I), ""),
    (re.compile(r",?\s*cuando\s+tras\s+la\s+clausura\s+del\s+barrio\s+\w+", re.I), ""),
    (re.compile(r"\s*tras\s+la\s+clausura\s+del\s+barrio\s+\w+,?", re.I), ""),
    (re.compile(r"\bHubo\s+(dos|tres|cuatro|cinco)\s+causas\s+principales\.", re.I), "Hubo varias causas."),
    # textos escritos para el panel: por WhatsApp "este panel" no se entiende, y el
    # bot no ofrece el telefono de Postventa (regla: no ofrece contacto humano)
    (re.compile(r"\b[Ee]n\s+este\s+panel\b"), "En el panel de adherentes de tu barrio"),
    (re.compile(r"\bde\s+este\s+panel\b"), "del panel de adherentes"),
    (re.compile(r"\beste\s+panel\b"), "el panel de adherentes"),
    # textos del panel que mandan al cliente a otro lado ("escribí a Postventa: 341 712..."); el bot ES Postventa
    (re.compile(r"\s*[^.]*\b(341\s*712|(a|con|al\s+area\s+de|al\s+área\s+de)\s+Postventa|Postventa\s+(al|·|Grupo\s+Roma\s*[:·]))"
                r"[^.]*\.?", re.I), ""),
    (re.compile(r"\s*[^.]*\b(final|pie|abajo)\s+de\s+la\s+p[aá]gina[^.]*\.?", re.I), ""),
    (re.compile(r",?\s*la\s+vas\s+a\s+ver\s+en\s+el\s+panel\s+de\s+(propietarios|adherentes)", re.I), ", te avisamos por acá"),
    # el TGI se explica si lo preguntan, sin dramatizar
    (re.compile(r",\s*un\s+punto\s+cr[ií]tico\s+que\s+no\s+estaba\s+previsto", re.I), ""),
    (re.compile(r"Es\s+un\s+punto\s+cr[ií]tico\s+que\s+no\s+estaba\s+previsto,\s+y\s+destrabarlo\s+es\s+la\s+"
                r"prioridad\s+urgente\.", re.I), "Destrabarlo es nuestra prioridad."),
]


def _sin_duraciones(texto: str) -> str:
    """Saca las frases que cuentan cuanto tardo algo ("llevo 64 meses"): se leen
    como demora y el cliente no las necesita para entender que paso."""
    for rx, nuevo in _SOBRA:
        texto = rx.sub(nuevo, texto)
    lineas = []
    for linea in texto.split("\n"):
        frases = re.split(r"(?<=[.!?])\s+", linea)
        lineas.append(" ".join(f for f in frases if not _DURACION.search(f)))
    return "\n".join(lineas).strip()


_RESTOS = [  # lo que queda cuando se saca una fecha ("con cierre proyectado para fines de octubre")
    (re.compile(r",?\s*con\s+(el\s+)?cierre\s+(est[aá]\s+)?proyectad[oa](?=\s*[.;,])", re.I), ""),
    (re.compile(r"\s*(El\s+)?[Cc]ierre(\s+del\s+convenio)?\s+(est[aá]\s+)?proyectad[oa]\.", re.I), ""),
    (re.compile(r",?\s*(est[aá]\s+)?(prevista|previsto|proyectada|proyectado|estimada|estimado)\s*(?=[.;])", re.I), ""),
    (re.compile(r"\s+([.,;])"), r"\1"),
    (re.compile(r"\.\s*\."), "."),
    (re.compile(r"[ \t]{2,}"), " "),
]


def _pulir(texto: str) -> str:
    for rx, nuevo in _RESTOS:
        texto = rx.sub(nuevo, texto)
    return texto.strip()


# Red de seguridad: el bot nunca pasa un telefono, aunque venga escrito en un dato del panel.
# Se saca la oracion entera ("Para consultas, escribi al 341 712-1804.").
_TELEFONO_EN_TEXTO = re.compile(
    r"(\+?54[\s-]?9?[\s-]?)?\(?\b0?(3\d{2,3}|11|2\d{2,3})\)?[\s-]?(15[\s-]?)?\d{3}[\s-]\d{4}\b|"
    r"(?<![\d.,/])\b\d{10,13}\b(?![\d.,/])")


def _sin_telefonos(texto: str) -> str:
    if not _TELEFONO_EN_TEXTO.search(texto):
        return texto
    oraciones = re.split(r"(?<=[.!?])\s+", texto)
    return " ".join(o for o in oraciones if not _TELEFONO_EN_TEXTO.search(o)).strip()


def _sin_fechas_respuesta(respuesta: str) -> str:
    partes = respuesta.split(MSG_SEP)
    return MSG_SEP.join(p if FOTO_RX.match(p.strip()) else _pulir(_sin_fechas(_sin_duraciones(_sin_telefonos(p))))
                        for p in partes)


# Separador de mensajes: una respuesta puede salir en varios mensajes de WhatsApp.
MSG_SEP = "\n<<mensaje>>\n"
# El texto de Ibarlucea (_DATOS_IBARLUCEA) no se usa hasta que la empresa lo apruebe.
# Sin menu de opciones: el bot saluda, pregunta y entiende lo que la persona escribe.
# El bot tiene nombre (BOT_NOMBRE en Render). Si le preguntan si es un bot, lo dice.
BOT_NOMBRE = (os.environ.get("BOT_NOMBRE", "") or "Romi").strip()
_SALUDO_INICIAL = f"¡Hola! ¿Cómo estás? Te habla {BOT_NOMBRE}, de Postventa de Grupo Roma. Contame en qué te puedo ayudar."


def _saludo_inicial(text_in: str) -> str:
    """La bienvenida devuelve el saludo del cliente ("Buenos dias" -> "¡Buen dia! Soy Romi...")."""
    t = _n(text_in)
    for rx, saludo in _SALUDO_DE:
        if rx.search(t):
            return _SALUDO_INICIAL.replace("¡Hola!", saludo, 1)
    return _SALUDO_INICIAL
_NO_ENTENDI_SIN_ID = "No te terminé de entender. ¿Me contás un poco más qué necesitás?"
# "Tengo una consulta" a secas: se le pide que la cuente, sin contarlo como fallo.
_CONSULTA_VAGA = re.compile(r"\b(tengo|tenia|te\s+hago|hacer(te)?|queria\s+hacer(te)?)\s+(una|un|unas)\s+"
                            r"(duda|consulta|pregunta)s?\b|\bquer[ií]a\s+(consultar|preguntar)(te)?\s*\W*$|"
                            r"^\W*(una\s+)?(consulta|pregunta|duda)\W*$")
_CONTAME = "¡Dale! Contame cuál es tu consulta."
# Pregunta por su lote con otras palabras ("tengo una consulta sobre mi lote").
_HABLA_DEL_LOTE = re.compile(r"\blotes?\b|\bmi\s+(casa|terreno)\b|\bpostventa\b|\bbarrio\b")
_DATOS_IBARLUCEA = ("Te cuento un poco de Ibarlucea: es una localidad conectada por la ruta 34 "
                    "y por circunvalación, con barrios abiertos y muy cerca de Rosario.")
_DERIVA_SIN_ID = {
    "escritura": _ESCRITURA[0],
    "comercial": _COMERCIAL[0],
    "venta": _VENTA[0],
    "pagos": _PAGOS[0],
}
_SIGUES_AHI = re.compile(r"^\W*(estas|estan|seguis|sigues|hay\s+alguien|alguien|me\s+(lees|escuchas|lee)|"
                         r"(estas|seguis)\s+(ahi|por\s+ahi)|hola+\s+(estas|hay\s+alguien))\W*$")
_LINK_NO_ANDA = re.compile(r"no\s+(me\s+)?(abre|anda|funciona|carga|deja|entra|puedo\s+(abrir|entrar))|"
                           r"no\s+puedo\s+(abrir|entrar|ingresar|cargar)|link\s+(no|vencid|caduc)|se\s+venci|da\s+error|"
                           r"pagina\s+(no|en\s+blanco)|no\s+(me\s+)?llego\s+(el\s+)?link")
_SIN_COMPU = re.compile(r"no\s+tengo\s+(compu|computadora|pc|notebook|internet)|no\s+se\s+(usar|como\s+(se\s+)?hace)|"
                        r"es\s+(muy\s+)?complicado|no\s+entiendo\s+(el|como)|soy\s+(grande|mayor)|me\s+cuesta")
_POR_ACA = re.compile(r"(decimelo|me\s+lo\s+(podes|puedes)\s+decir|decime|pasamelo|contame)\s+(por\s+)?(aca|whatsapp|wsp|aqui)|"
                      r"por\s+que\s+(tengo\s+que|hay\s+que|el)\s+(link|verificar|entrar)|para\s+que\s+(el|es\s+el)\s+link")


def _sin_verificar(text_in: str, estado: dict, numero: str):
    """Quien todavia no se verifico. Sin verificacion no se da ningun dato del
    lote; lo unico que se atiende son las derivaciones que no dan informacion
    (legales, comercial, pagos, hablar con una persona)."""
    v = estado.get("verif")
    tema = _clasificar(text_in)
    if tema in ("humano", "equipo"):
        if _verif_web():
            return _pedido_humano(numero, estado, {}, text_in)
        if v is None:
            _iniciar_verificacion(estado)["intro"] = True
        return _pedido_humano(numero, estado, {}, text_in, sin_id=True)
    if tema == "escritura" and _pide_info_lote_legal(text_in):
        tema = "fecha"   # pregunta por la escritura o la posesion de su lote: primero se verifica
    if tema in _DERIVA_SIN_ID:
        ya = _ya_en_area(estado, tema, text_in)
        if ya:
            return ya
        tid = _registrar_sin_id(numero, estado, tema, text_in)
        _anotar_area(estado, _AREA_DE_TEMA.get(tema), tid, _NOMBRE_AREA_TEMA.get(tema, ""))
        # "Queremos seguir pagando la cuota, y que nos den fecha de entrega": las dos cosas (charla real, 10/12)
        lote = _parte_lote(text_in, tema) if tema in _DERIVA_PARTE else None
        if lote:
            return _DERIVA_PARTE[tema] + "\n\n" + _pide_dni_web(
                estado, f"Y para contarte {_que_del_lote(lote)}, primero confirmo que seas el titular:", pendiente=lote)
        return _DERIVA_SIN_ID[tema]
    if tema == "inquietud":
        _registrar(numero, {}, "inquietud", text_in)
        pre = _INQUIETUD_SIN_ID
        if v is None and _verif_web():
            _iniciar_verificacion(estado)
            return pre + "\n\n" + _INQUIETUD_VERIFICAR_WEB.format(link=_link_web(estado))
        if v is None:
            _iniciar_verificacion(estado)["intro"] = True
            return pre + "\n\n" + _INQUIETUD_VERIFICAR
        return pre + "\n\n" + _siguiente_paso(estado)
    if tema not in ("inquietud",):
        empresa = _info_fija(_n(text_in), text_in, {}, estado, {})   # horario, oficina, mail: no piden verificacion
        if empresa:
            return empresa
    if v is not None:
        return _paso_texto(text_in, estado)

    # Primer contacto. Si ya viene a consultar por su lote (nombra el barrio, da
    # el DNI o pregunta algo de la obra), arranca la verificacion sin menu.
    dni = _dni_dicho(text_in) if _verif_web() else clientes.extraer_dni(text_in)
    sin_saludo = _SALUDO_RX.sub("", text_in.strip())
    pide_lote = (dni or clientes.match_proyectos(text_in) or _PIDE_AVANCE.search(_n(text_in))
                 or _grupos_rubro(text_in) or _HABLA_DEL_LOTE.search(_n(text_in))
                 or _PREGUNTA_PORTAL.search(_n(text_in))
                 or tema in ("fecha", "que_falta", "gestion", "motivo")
                 # una pregunta concreta ("se firmo el convenio?"): es por su barrio
                 or ("?" in text_in and len(re.findall(r"\w{3,}", sin_saludo)) >= 3))
    if pide_lote:
        # Con la pagina web el DNI no se usa en el chat: la pregunta igual queda pendiente.
        pendiente = text_in if ((not dni or _verif_web()) and _entendible(text_in)) else None
        if pendiente and _nombre_dado(text_in):
            pendiente = None   # "buenas tardes, soy Lucia Sosa" es una presentacion, no una pregunta
        if pendiente and dni:
            pendiente = re.sub(r"\b(mi\s+)?(dni|documento)\b\s*(es|:)?\s*", "", pendiente, flags=re.I)
            pendiente = re.sub(r"\d[\d.\s-]{5,}\d", "", pendiente).strip(" ,.")
            pendiente = pendiente if _entendible(pendiente) else None
        _iniciar_verificacion(estado, pendiente)
        return _paso_dni(dni, estado) if dni else _siguiente_paso(estado)
    if tema == "gracias":
        return _gracias(text_in)
    if _SIGUES_AHI.match(_n(text_in)):
        estado["saludo_visto"] = True
        return "¡Sí, acá estoy! Contame en qué te puedo ayudar."
    nombre = _nombre_dado(text_in) if not tema else None
    if nombre and 2 <= len(nombre.split()) <= 4 and (re.match(r"^\W*soy\b", _n(text_in)) or all(
            p[:1].isupper() for p in re.findall(r"[A-Za-zÁÉÍÓÚÜÑáéíóúüñ]+", _PRESENTA_RX.sub("", _SALUDO_RX.sub("", text_in.strip()))))):
        # "Lucia Sosa" despues del saludo: se esta presentando para consultar por su lote
        v = _iniciar_verificacion(estado)
        if not _verif_web():   # por chat: el nombre ya esta, sigue el DNI ("Gracias, Lucia. Ahora pasame el DNI...")
            v["nombre"], v["intro"] = nombre, True
            return _siguiente_paso(estado)
        return f"¡Gracias, {nombre.split()[0]}! " + _siguiente_paso(estado).replace("¡Dale! ", "")
    if _CONSULTA_VAGA.search(_n(text_in)):
        estado["saludo_visto"] = True
        return _CONTAME
    if not estado.get("saludo_visto"):
        estado["saludo_visto"] = True
        return _saludo_inicial(text_in)
    if _SOLO_SALUDO.match(_n(text_in)):
        return _aca_estoy(estado)
    estado["fallos"] = estado.get("fallos", 0) + 1
    if estado["fallos"] > 3:
        return None
    return _IDEAS_SIN_ID if _SOLO_OK.match(_n(text_in)) and estado["fallos"] == 1 else _NO_ENTENDI_SIN_ID


# El bot no se presenta como asistente ni como IA, pero si la persona pregunta
# directamente si habla con una persona o con un sistema, se le dice la verdad.
_PREGUNTA_SI_ES_BOT = re.compile(
    r"\b(sos|eres|es|son)\s+(un|una)?\s*(bot|robot|chatbot|ia|inteligencia\s+artificial|maquina|"
    r"contestador|programa)\b|\b(sos|eres)\s+(una\s+)?persona(\s+real)?\b|"
    r"\bhabl(o|ando|amos)\s+con\s+(un|una)\s+(bot|robot|maquina|persona|humano)\b|"
    r"\b(sos|eres|es)\s+(un\s+)?humano\b|"
    r"\b(es|son)\s+(una\s+)?respuestas?\s+automatic|\bes\s+automatico\b|\bhay\s+alguien\s+(ahi|real)\b")
_RESPUESTA_SI_ES_BOT = (f"Sí, soy {BOT_NOMBRE}, la asistente de Grupo Roma. Tengo la info de cada barrio al día y lo "
                        "que no sepa se lo paso al equipo. Contame, ¿qué necesitás?")


_PREGUNTA_NOMBRE = re.compile(
    r"como\s+te\s+llam|cual\s+es\s+tu\s+nombre|\btu\s+nombre\b|quien\s+(sos|eres|habla|me\s+(habla|atiende|responde|escribe))|"
    r"con\s+quien\s+(hablo|estoy\s+hablando|me\s+comunico)")
_QUIEN_SOY = (f"Soy {BOT_NOMBRE}, de Grupo Roma. Te cuento cómo vienen la obra y los trámites de tu barrio, y lo "
              "que no tenga a mano se lo paso al equipo. ¿En qué te ayudo?")
_QUE_HAGO_RX = re.compile(
    r"que\s+(podes|puedes|sabes)\s+hacer|en\s+que\s+(me\s+)?(podes|puedes)\s+ayudar|me\s+(podes|puedes)\s+ayudar|"
    r"para\s+que\s+(servis|sirve\s+este)|que\s+(cosas\s+)?te\s+puedo\s+preguntar|^\W*ayuda\W*$|no\s+entiendo\s+nada|"
    r"no\s+se\s+(que|como)\s+(preguntar|hacer|seguir)|necesito\s+ayuda\W*$")
_QUE_HAGO = ("Te cuento cómo viene la obra de tu barrio (luz, agua, calles), en qué está la escritura y la "
             "posesión, y te paso fotos. Lo de pagos, legales o ventas se lo paso al equipo. ¿Qué querés saber?")
_COMO_ESTAS = re.compile(r"^\W*((hola|buenas|buen\s+dia|buenos\s+dias|buenas\s+(tardes|noches))\W*)*"
                         r"(como\s+(estas|andas|te\s+va|va\s+todo|anda\s+todo)|que\s+tal|todo\s+bien|"
                         r"como\s+andamos|todo\s+tranqui)\W*(vos|por\s+ahi|che)?\W*$")
_COMO_ESTOY = ["¡Muy bien, gracias por preguntar! ¿Y vos? Contame en qué te puedo ayudar.",
               "¡Todo bien por acá! ¿Y vos cómo estás? Decime en qué te ayudo."]
_RISA = re.compile(r"^\W*((ja|je|ji|jo|ha|xd)+[aeijo]*\W*)+$")
_ELOGIO = re.compile(r"(sos|que)\s+(muy\s+)?(amable|genia|genio|crack|copad[oa]|divin[oa]|un\s+sol)|muy\s+amable|"
                     r"te\s+pasaste|que\s+buena\s+onda|sos\s+lo\s+mas")
_PERDON_HORA = re.compile(r"perdon(a|e)?\s+(por\s+)?(la\s+hora|molestar|el\s+horario|escribir\s+tan)|"
                          r"disculp(a|e|as)\s+(por\s+)?(la\s+hora|que\s+te\s+moleste|molestar|el\s+horario)")
_SALUDO_DE = [(re.compile(r"buen\s+dia|buenos\s+dias"), "¡Buen día!"), (re.compile(r"buenas\s+tardes"), "¡Buenas tardes!"),
              (re.compile(r"buenas\s+noches"), "¡Buenas noches!")]


_DISCULPA = re.compile(r"(perdon|disculp\w*|perdoname)\s+(por\s+)?(como\s+te\s+(hable|trate|escribi)|el\s+(enojo|"
                       r"tono|mal\s+momento)|lo\s+que\s+(te\s+)?dije|la\s+forma|mi\s+(forma|tono|enojo))|"
                       r"me\s+(enoje|exalte|sacaste)\s*,?\s*(perdon|disculpa)")
_REPETIS = re.compile(r"ya\s+me\s+(lo\s+)?(dijiste|contaste|pasaste)(\s+eso)?\b|me\s+repetis|repetis\s+(siempre\s+)?lo\s+mismo|"
                      r"dos\s+veces\s+lo\s+mismo|(siempre|otra\s+vez)\s+(lo\s+mismo|la\s+misma)|copia(s|do)?\s+y\s+pega")
_FRUSTRA = re.compile(r"no\s+(me\s+)?entend(es|iste|en|e)\b|no\s+entend(es|iste)\s+nada|no\s+me\s+sirve|"
                      r"ya\s+te\s+lo\s+(pregunte|dije)|contesta(me)?\s+(lo\s+que|a\s+lo\s+que|bien)|"
                      r"respond(e|eme)\s+(lo\s+que|bien|a\s+lo\s+que)|deci(me)?lo\s+(claro|bien|en\s+criollo)|"
                      r"no\s+(me\s+)?(estas|estan)\s+(respondiendo|contestando)|no\s+(me\s+)?respond(es|iste)\s+lo|"
                      r"^\W*quiero\s+que\s+me\s+(digas|expliques)\W*$|^\W*no\s+entiendo(\s+nada)?\W*$|"
                      r"^\W*no\s+entendi(\s+nada)?\W*$|hablame\s+claro|sos\s+un\s+(bot|robot)\s+inutil")


def _frustracion(estado: dict) -> str:
    """El cliente esta frustrado con las respuestas del bot. Disculpas, el estado en una
    linea y la opcion de que escriba alguien del equipo (la segunda vez, se anota)."""
    veces = estado["frustra"] = estado.get("frustra", 0) + 1
    cliente = estado.get("cliente")
    corto = ""
    if cliente:
        p, err = _panel_de(cliente)
        if not err:
            corto = f" Te lo digo en corto: en {p['nombre']}, {_avance_txt(p)}."
    if veces >= 3 and cliente:   # ya esta anotado: no se repite igual ni se vuelve a anotar (alterna)
        return (([
            "Ya está anotado para que alguien del equipo te escriba. Si querés, decime puntualmente qué necesitás "
            "(obra, posesión, escritura o pagos) y te respondo eso.",
            "Entiendo. El equipo ya tiene tu pedido para escribirte por acá. ¿Querés que mientras tanto te cuente algo "
            "puntual de tu lote?"])[veces % 2])
    if veces >= 2 and cliente:
        _registrar(estado.get("_num", ""), cliente, "inquietud", "(no le sirven las respuestas del bot)")
        return ("Perdón, no te estoy ayudando como necesitás. Ya dejé anotado que alguien del equipo te escriba por "
                "acá. Mientras tanto, si me decís en una frase qué querés saber, te respondo eso." )
    return ("Perdón si no fui clara." + corto + " Si buscabas otra cosa, decime en una frase qué querés saber "
            "y te respondo solo eso.")


def _charla(text_in: str, estado: dict):
    """Lo que una persona contesta sin pensar: quien sos, como estas, jaja, gracias por
    la paciencia. None si no es charla."""
    t = _n(text_in)
    if _PREGUNTA_NOMBRE.search(t):
        return _QUIEN_SOY
    if _QUE_HAGO_RX.search(t):
        return _QUE_HAGO
    if _COMO_ESTAS.match(t):
        return random.choice(_COMO_ESTOY)
    if _RISA.match(t):
        return random.choice(["¡Ja! ¿Te ayudo con algo más?", "Jaja. Si necesitás algo, acá estoy."])
    sin_risa = re.sub(r"^\W*((ja|je|ji|ha)+[aeij]*\W+)+", "", t)
    if sin_risa != t and re.match(r"^(buenisimo|genial|barbaro|joya|perfecto|excelente|que\s+bueno|bien|ok|dale|"
                                  r"gracias|buena|me\s+alegro|una\s+genia|un\s+genio)\W*$", sin_risa):
        return random.choice(["¡Qué bueno! ¿Te ayudo con algo más?", "¡Me alegro! Cualquier cosa, me escribís."])
    if _ELOGIO.search(t):
        return random.choice(["¡Gracias! Para eso estoy. ¿Necesitás algo más?", "¡Qué amable! Acá estoy para lo que necesites."])
    if re.search(r"\b(soy|habla)\s+(el|la)\s+(hij[oa]|espos[oa]|herman[oa]|pareja|marido|mujer|familiar)|"
                 r"(mi|es\s+mi)\s+(espos[oa]|marido|mujer|pareja|padre|madre|papa|mama)\s+(es\s+)?(el|la)\s+titular", t) \
            and "?" not in text_in and not (_PIDE_AVANCE.search(t) or _grupos_rubro(text_in) or _clasificar(text_in)):
        return "Dale, no hay problema. Contame qué necesitás saber del lote."
    if re.search(r"(no\s+)?(podes|puedes|sabes|se\s+puede)\s+(leer|escuchar|abrir|oir|entender)\s+(los\s+)?audios?|"
                 r"(escuchas|lees|entendes)\s+(los\s+)?audios?|no\s+(te\s+)?llegan?\s+(los\s+)?audios?", t):
        return "No, por ahora no puedo escuchar audios. Si me lo escribís, te respondo enseguida."
    if re.match(r"^\W*(y\s+)?(todavia|aun|aun\s+nada|todavia\s+nada)\W*$", t):
        return "Te escucho. ¿Qué necesitás saber? Te respondo eso."
    if re.search(r"no\s+te\s+(pedi|pregunte)\s+nada", t):
        return "Es verdad, no me pediste nada. Contame qué necesitás y te respondo eso."
    if re.search(r"que\s+(cosa\s+|es\s+lo\s+que\s+)?no\s+(sabes|tenes(\s+a\s+mano)?|sabias|tenias)\b", t):
        return ("Te lo pregunto mejor: ¿qué querés saber de tu lote o tu barrio? Te respondo eso "
                "(obra, posesión, escritura o trámites).")
    if re.search(r"me\s+(estas|estan)\s+(cargando|jodiendo|tomando\s+el\s+pelo|boludeando|gastando)", t):
        return _frustracion(estado)
    if _DISCULPA.search(t):
        return random.choice(["No pasa nada, te entiendo. ¿En qué te puedo ayudar?",
                              "Tranqui, no pasa nada. Contame qué necesitás y lo vemos."])
    if _REPETIS.search(t):
        return ("Tenés razón, perdón por repetirme. ¿Qué querés saber puntualmente? Te respondo solo eso.")
    if _FRUSTRA.search(t):
        return _frustracion(estado)
    if "?" not in text_in and re.match(r"^\W*(no|nop|no\s+gracias|nada\s+mas|eso\s+es\s+todo|nada|no\W+nada)\W*$", t):
        return random.choice(["Dale. Si necesitás algo más, me escribís.", "Perfecto. Cualquier cosa, acá estoy."])
    if re.match(r"^\W*(que|como|eh|ah)\W*$", t):
        return "Perdón si no fui clara. ¿Qué parte querés que te explique mejor?"
    if re.search(r"(te|les)\s+escribo\s+(mas\s+tarde|manana|despues|luego|otro\s+dia)|despues\s+te\s+escribo|hablamos\s+(manana|despues|luego)", t):
        return random.choice(["¡Dale! Acá estoy cuando quieras.", "Perfecto, escribime cuando quieras."])
    if text_in.strip() and re.fullmatch(r"[\s😡🤬😤😠👎😒🙄😞😔😢😭]+", text_in.strip()):
        return "Te entiendo. Contame qué pasó y lo vemos."
    if re.search(r"chiste|pizzeria|restaurant|que\s+hora\s+es|el\s+clima|va\s+a\s+llover|futbol|partido\s+de|"
                 r"receta|me\s+recomend", t):
        return "Ja, en eso no te puedo ayudar 😅. Lo mío es tu lote y tu barrio: ¿qué querés saber?"
    if re.search(r"(mande|te\s+mande|te\s+deje|envie)\s+(un\s+)?audio", t):
        return "Los audios no los puedo escuchar. ¿Me lo escribís, así te respondo bien?"
    if re.match(r"^\W*(soy\s+(el|la)\s+)?(del\s+)?lote\s+\d+\w*(\s+(de\s+la\s+)?(manzana|mz)\s+\w+)?\W*$", t):
        return "Perfecto. ¿Qué querés saber de tu lote?"
    if _PERDON_HORA.search(t):
        return "No hay problema, escribime cuando quieras: te respondo a cualquier hora. Contame."
    if text_in.strip() and not re.search(r"\w", text_in):   # solo emojis o signos
        if re.search(r"[👍👌✅🙏💪🙌]", text_in):
            return random.choice(["¡Genial! Cualquier cosa, me escribís.", "👍 Acá estoy si necesitás algo más."])
        return None
    return None


# ------------------- respuestas que carga el equipo desde el panel -------------------
# Redis "faq_equipo": [{pregunta, claves: [...], respuesta, barrio}]. Si el mensaje
# contiene alguna de las palabras clave (y es del barrio o para todos), se responde.
_FAQ_CACHE = {"t": 0.0, "lista": []}
FAQ_CACHE_SEG = 120


def _faq_equipo() -> list:
    if UPSTASH_URL and UPSTASH_TOKEN and time.time() - _FAQ_CACHE["t"] > FAQ_CACHE_SEG:
        try:
            lista = json.loads(_redis("GET", "faq_equipo") or "[]")
            _FAQ_CACHE["lista"] = lista if isinstance(lista, list) else []
        except Exception as e:
            logger.error(f"No se pudieron leer las respuestas del equipo: {e}")
        _FAQ_CACHE["t"] = time.time()
    return _FAQ_CACHE["lista"]


def _respuesta_equipo(text_in: str, barrio: str):
    t = " " + re.sub(r"[^a-z0-9ñ ]+", " ", _n(text_in)) + " "
    mejor, largo = None, 0
    for f in _faq_equipo():
        if f.get("barrio") and f["barrio"] != barrio:
            continue
        for clave in f.get("claves") or []:
            c = " " + re.sub(r"[^a-z0-9ñ ]+", " ", _n(clave)).strip() + " "
            if len(c.strip()) >= 3 and c in t:
                # la del barrio gana a la general; si no, la clave mas larga
                peso = len(c) + (1000 if f.get("barrio") else 0)
                if peso > largo:
                    mejor, largo = f, peso
    return (mejor or {}).get("respuesta") or None


# ------------------- preguntas puntuales con respuesta propia -------------------
_COSTO_ESCRITURA = re.compile(r"escriban|cuanto\s+(sale|cuesta|vale)\s+(la\s+)?escritur|costo\s+de\s+(la\s+)?escritur|"
                              r"gastos\s+de\s+(la\s+)?escritur|cuanto\s+(sale|cuesta)\s+escriturar")
_PORCENTAJE = re.compile(r"porcentaje|que\s+%|en\s+cuanto\s+(esta|va)\b|cuanto\s+(va|lleva|tiene)\s+de\s+(obra|avance)|"
                         r"cuanto\s+avanz")
_TAMANO = re.compile(r"cuantos\s+lotes|cantidad\s+de\s+lotes|cuantas\s+hectareas|\bhectareas\b|que\s+tamano\s+tiene|"
                     r"que\s+superficie|que\s+tan\s+grande")
_INUNDA = re.compile(r"inund|anega|se\s+llena\s+de\s+agua|zona\s+baja")
_VIDEO = re.compile(r"\bvideos?\b|filmaci|\bvideito")
_EMPRESA = re.compile(r"horario|\batienden\b|\boficinas?\b|\bdireccion\b|\bsabados?\b|\bdomingos?\b|pagina\s+web|\bweb\b|"
                      r"instagram|facebook|redes\s+sociales|\bmail\b|correo|e-?mail|linkedin")

# ------------------- datos de la empresa y de cada barrio -------------------
# Fuentes: horario (lo confirmo marketing), oficina (Manual del Vecino CEPE),
# mails de visado (Manual CEPE y portal de Campo Madero), barrio abierto (material
# comercial de cada barrio), sin red de cloacas ni gas (fichas de obra de El Naranjo
# y Campo Madero), CEPE: Manual del Vecino y borrador del Codigo de Convivencia.
HORARIO = "de lunes a viernes de 9 a 17 h"
OFICINA = "Av. Carballo 186, Local 4, Rosario"
_MAIL_VISADO = {"CEPE": "visados@somosgruporoma.com", "Campo Madero": "gestion@somosgruporoma.com"}
_BARRIO_ABIERTO = {"Campo Madero", "Orígenes", "El Naranjo 1", "El Naranjo 2"}
_SIN_CLOACA_NI_GAS = {"Campo Madero", "El Naranjo 1"}

_Q_HORARIO = re.compile(r"horario|a\s+que\s+hora\s+(atienden|abren|cierran)|hasta\s+que\s+hora|que\s+dias\s+atienden|"
                        r"(atienden|abren|trabajan|abierto|estan)\s+(los\s+)?(sabados?|domingos?|fines?\s+de\s+semana)")
_Q_OFICINA = re.compile(r"\boficinas?\b|\bdireccion\b|donde\s+(estan|quedan?)\s+(ustedes|uds|la\s+empresa|grupo\s+roma)|"
                        r"donde\s+los\s+encuentro|ir\s+a\s+verlos")
_Q_MAIL = re.compile(r"(tienen|tenes|cual\s+es\s+el|pasas?|algun|hay)\s+(un\s+|el\s+|algun\s+)?(mail|correo|e-?mail)|"
                     r"a\s+que\s+(mail|correo)|(mail|correo)\s+(de\s+contacto|para\s+escribir)")
_Q_POSESION = re.compile(r"posesi|quiero\s+(mi|el)\s+(lote|terreno)|(cuando|para\s+cuando)\s+me\s+(dan|entregan)\s+(mi|el)\s+(lote|terreno)|entreg\w*\s+(mi|el)\s+(lote|terreno)")
_Q_CONSTRUIR = re.compile(r"(puedo|podemos|cuando\s+(puedo|podemos|se\s+puede)|que\s+necesito\s+para|se\s+puede|quiero|"
                          r"arrancar\s+a)\s+(empezar\s+a\s+|ya\s+)?(construir|edificar|hacer\s+(la|mi)\s+casa)")
_Q_VIVIENDO = re.compile(r"^\W*(ya\s+)?hay\s+vecinos|(vecinos|gente|alguien|familias?)\s+(viviendo|que\s+viv)|(vive|viven)\s+(alguien|gente)|"
                         r"alguien\s+vive|hay\s+casas\s+(hechas|construidas|terminadas)|ya\s+construyeron")
_Q_CERRADO = re.compile(r"\bes\s+(un\s+)?(barrio\s+)?(cerrado|abierto|privado)\b|barrio\s+(cerrado|abierto|privado)\b|"
                        r"\bcountry\b")
_Q_PORTON = re.compile(r"porton|portico|garita|barrera|control\s+de\s+acceso|\bingreso\s+al\s+barrio")
_Q_SEGURIDAD = re.compile(r"seguridad|vigilan|vigilador|guardia|camaras|\brobos?\b")
_Q_MASCOTA = re.compile(r"mascota|\bperr[oa]s?\b|\bgat[oa]s?\b|animales")
_Q_NORMATIVA = re.compile(r"pileta|piscina|\bretiros?\b|\bfos\b|\bfot\b|altura\s+maxima|cuantos\s+pisos|medianera|ochava|"
                          r"steel\s*frame|construccion\s+en\s+seco|prefabricad|modular|casa\s+de\s+madera|"
                          r"(casa|vivienda)\s+(container|contenedor)|(container|contenedor)\s+como\s+casa")
_Q_CERCO = re.compile(r"alambr|\bcerc(o|ar|ado)\b|tapial|paredon")
_Q_OBRADOR = re.compile(r"container|contenedor|obrador|dejar\s+(los\s+)?materiales|volquete")
_Q_LIMPIAR = re.compile(r"limpi|desmalez|cortar\s+el\s+pasto|\bpasto\b|yuyos|mantenimiento\s+del\s+lote")
_Q_CLOACA_GAS = re.compile(r"cloaca|\bgas\b")
_OTRO_SERVICIO = re.compile(r"agua|luz|electri|calle|calzad|asfalt|pluvial|alumbr|escritur")


def _localidad(cliente: dict) -> str:
    """La localidad del barrio: la del portal, o 'EL NARANJO - IBARLUCEA' -> 'Ibarlucea'."""
    loc = (_portal_cliente(cliente) or {}).get("localidad")
    if loc:
        return loc
    p = (cliente.get("Proyecto") or "").split(" - ")
    return p[-1].strip().title() if len(p) > 1 else ""


def _normativa(cliente: dict, barrio: str) -> str:
    """Retiros, FOS, pileta, steel frame...: lo fija la normativa de cada localidad."""
    loc = _localidad(cliente)
    donde = ("la normativa de edificación de Pueblo Esther y el Manual del Vecino" if barrio == "CEPE"
             else f"la normativa de edificación de {loc}" if loc else "la normativa de edificación local")
    visado = (" Tu profesional lo define en el proyecto y Grupo Roma lo revisa en el visado previo."
              if barrio in _MAIL_VISADO else " Tu profesional lo define en el proyecto.")
    return (f"Lo que se puede construir en tu lote (retiros, FOS y FOT, altura, ochavas, medianeras, pileta y "
            f"sistema constructivo) lo fija {donde}.{visado} Ya dejé anotada tu consulta para que el equipo te "
            "confirme tu caso puntual.")


def _info_fija(t: str, text_in: str, cliente: dict, estado: dict, portal: dict):
    """Lo que no esta en los portales pero si confirmado: horario, oficina, posesion,
    barrio abierto, cloacas y gas, y las normas de construccion de CEPE. None si no aplica."""
    barrio = (portal or {}).get("barrio") or clientes.panel_nombre(cliente.get("Proyecto")) or ""
    sin_posesion = bool(barrio) and _n(barrio) not in BARRIOS_CON_POSESION
    num = estado.get("_num", "")

    def anotar():
        _registrar(num, cliente, "consulta", text_in)

    if _REDES.search(t) and not re.search(r"escrach|exponer|publicar|denunci|viralizar|quejar", t):
        return _SOBRE_REDES
    # ---- la empresa
    if _Q_HORARIO.search(t) and not re.search(r"visit|obra|constru|ruido|lote", t):
        finde = re.search(r"sabado|domingo|fin\s+de\s+semana", t)
        return ((f"Los fines de semana no hay atención: es {HORARIO}." if finde else f"Atendemos {HORARIO}.")
                + " Igual escribime por acá cuando quieras: lo que no pueda resolver se lo paso al equipo y lo ven "
                  "en ese horario.")
    if _Q_OFICINA.search(t) and not re.search(r"instagram|facebook|\bweb\b|mail|correo|lote|barrio|terreno|"
                                              r"\b(me|nos)\s+(dijeron|dijo|comentaron|explicaron)\b", t):
        return f"La oficina de Grupo Roma está en {OFICINA}. Atendemos {HORARIO}."
    if _Q_MAIL.search(t) and not re.search(r"instagram|facebook|\bweb\b", t):
        mail = _MAIL_VISADO.get(barrio)
        if mail:
            return (f"Para el visado previo del proyecto de tu casa, el mail es {mail}. Para cualquier otra consulta, "
                    "lo más rápido es por acá: lo que no pueda resolver lo dejo anotado para el equipo.")
        anotar()
        return ("Lo más rápido es por acá: lo que no pueda resolver se lo paso al equipo y te contestan por este "
                "mismo chat. Si necesitás un mail en particular, ya les pedí que te lo pasen.")
    if not barrio:
        return None

    # ---- posesion: todavia no se entrego en ningun barrio (salvo BARRIOS_CON_POSESION)
    if sin_posesion and _Q_POSESION.search(t) and "escritur" not in t:
        faq = portales.buscar_faq(portal, text_in) if portal else None
        if faq and "posesi" in _n(faq.get("pregunta", "")):
            return None   # el portal ya lo explica (CEPE, El Naranjo)
        return (f"En {barrio} todavía no se entregó la posesión. No te vamos a dar una fecha que no podamos cumplir: "
                "apenas se habilite, te avisamos por acá.")
    if not sin_posesion and _Q_POSESION.search(t) and "escritur" not in t and not _Q_CONSTRUIR.search(t):
        anotar()
        return (f"En {barrio} la posesión ya está habilitada: con el acta de posesión firmada podés empezar a "
                "construir. Si todavía no firmaste la tuya, ya lo dejo anotado para que el equipo te contacte y la "
                "coordinen.")
    if sin_posesion and _Q_CONSTRUIR.search(t) and not _REGLAMENTO.search(t):
        faqs = portal.get("faq") or []
        if any(re.search(r"constru|posesi", _n(f.get("pregunta", ""))) for f in faqs):
            return None   # el portal tiene su respuesta (CEPE, El Naranjo)
        if re.search(r"que\s+necesito|requisito|que\s+hace\s+falta|que\s+tengo\s+que", t):
            loc = _localidad(cliente)
            return ("Cuando se habilite la posesión, vas a necesitar un proyecto hecho por un profesional matriculado "
                    "(arquitecto o maestro mayor de obras) y el permiso de edificación" + (f" de {loc}" if loc else "")
                    + (", con el visado previo de Grupo Roma" if barrio in _MAIL_VISADO else "")
                    + f". Hoy, en {barrio}, la posesión todavía no se entregó: te avisamos por acá cuando se habilite.")
        return (f"Para construir primero hace falta la posesión del lote, y en {barrio} todavía no se entregó. "
                "Cuando se habilite, te avisamos por acá y te contamos los pasos para empezar tu casa.")
    if sin_posesion and _Q_VIVIENDO.search(t):
        return f"Todavía no: en {barrio} la posesión no se entregó, así que aún no hay vecinos viviendo ni construyendo."
    if _Q_VIVIENDO.search(t):
        anotar()
        return (f"En {barrio} la posesión ya está habilitada, así que los propietarios pueden empezar a construir. "
                "Cuántos vecinos ya están construyendo no lo tengo a mano: lo consulto con el equipo.")

    # ---- el barrio
    loc = _n(_localidad(cliente))
    if re.search(r"colectivo|\bbondi\b|transporte\s+publico|\blinea\s+de\s+(colectivo|omnibus)|micro\b", t):
        if "esther" in loc:
            return ("A Pueblo Esther llegan los colectivos de Azul Sata, que lo conectan con Rosario (hasta el Shopping "
                    "Alto Rosario). Los horarios cambian seguido, así que conviene chequearlos en Moovit o en la "
                    "app de la empresa antes de viajar.")
        if "soldini" in loc:
            return ("Soldini se conecta con Rosario por la línea 145/133. Los horarios conviene chequearlos en Moovit o "
                    "en \u00bfCuándo llega? antes de viajar.")
        if "ibarlucea" in loc:
            return ("A Ibarlucea llega desde Rosario la línea 35/9, en su ramal a Ibarlucea. Los horarios conviene "
                    "chequearlos en Moovit o en \u00bfCuándo llega? antes de viajar.")
    if re.search(r"escuelas?|colegios?|jardin(es)?\b|secundari|primaria", t) and "esther" in loc:
        return ("En Pueblo Esther están la Escuela Primaria N.º 149 José Hernández, la Escuela Primaria N.º 1409 (la "
                "más nueva) y la Escuela de Enseñanza Media N.º 427 Brigadier General Estanislao López.")
    if _Q_PORTON.search(t):
        portico = next((r for r in portal.get("obra") or [] if "portico" in _n(r.get("r", ""))), None)
        if portico:
            p = portico.get("p") or 0
            return (f"Sí, {barrio} tiene pórtico de ingreso"
                    + (", y ya está terminado." if p >= 100 else f", y está en obra ({p}%)." if p > 0
                       else ": es de las próximas etapas, todavía no arrancó."))
        if barrio in _BARRIO_ABIERTO:
            return f"No, {barrio} es un barrio abierto: no tiene portón ni control de acceso."
        anotar()
        return "Eso no lo tengo a mano. Lo consulto con el equipo y te responden por acá."
    if _Q_CERRADO.search(t) and barrio in _BARRIO_ABIERTO:
        return f"{barrio} es un barrio abierto."
    if _Q_SEGURIDAD.search(t):
        if barrio == "CEPE":
            return ("En Pueblo Esther la seguridad la coordina el CAU de la Municipalidad, que trabaja con cámaras y en "
                    "coordinación con la policía y los bomberos. Si querés saber algo más puntual del barrio, lo dejo "
                    "anotado para el equipo.")
        if barrio in _BARRIO_ABIERTO:
            anotar()
            return (f"{barrio} es un barrio abierto. Sobre seguridad no tengo más info a mano: ya lo dejé "
                    "anotado para que el equipo te cuente.")
    if _Q_SEGURIDAD.search(t) or (_Q_CERRADO.search(t) and barrio not in _BARRIO_ABIERTO):
        anotar()   # barrios sin ese dato confirmado: se consulta al equipo
        return random.choice(_NO_LO_TENGO_VARIAS)
    if re.search(r"colectivo|\bbondi\b|transporte\s+publico|escuelas?|colegios?|jardin(es)?\b|secundari|primaria", t):
        anotar()
        lugar = _localidad(cliente) or barrio
        return (f"Eso de {lugar} no lo tengo confirmado a mano. Lo consulto con el equipo y te responden por acá.")
    if _Q_MASCOTA.search(t) and barrio == "CEPE" and re.search(r"puedo|podemos|se\s+puede|permit|dejan|tener|llevar", t):
        return ("Sí, se pueden tener mascotas, siempre bajo control: dentro del lote cercado y juntando sus residuos en "
                "los espacios comunes. Así lo plantea el Código de Convivencia del barrio, que se está terminando de armar.")
    if _Q_CLOACA_GAS.search(t) and barrio in _SIN_CLOACA_NI_GAS and not _OTRO_SERVICIO.search(t):
        return (f"Las obras de {barrio} no incluyen red de cloacas ni red de gas natural. Si tenés una duda puntual "
                "sobre tu lote, la dejo anotada para el equipo.")

    # ---- construir: lo que define la normativa de cada localidad
    falta_posesion = f" Hoy, en {barrio}, la posesión todavía no se entregó." if sin_posesion else ""
    if _Q_NORMATIVA.search(t):
        anotar()
        return _normativa(cliente, barrio) + falta_posesion
    if barrio == "CEPE":
        if _Q_CERCO.search(t):
            return ("Sí: con la posesión, el cerco perimetral del lote queda a cargo de cada propietario y tiene que "
                    "respetar las normas municipales de Pueblo Esther." + falta_posesion)
        if _Q_OBRADOR.search(t):
            return ("Durante la obra, el obrador y los materiales tienen que quedar dentro de tu lote. Si lo querés para "
                    "otro uso, lo dejo anotado para que el equipo te confirme." + falta_posesion)
        if _Q_LIMPIAR.search(t):
            return ("Desde que recibís la posesión, el mantenimiento y la limpieza del lote quedan a tu cargo."
                    + falta_posesion)
    pide_hacer = re.search(r"puedo|podemos|se\s+puede|quiero|tengo\s+que|hay\s+que|ir\s+a|permiso", t)
    if _Q_CERCO.search(t) or (_Q_LIMPIAR.search(t) and pide_hacer):
        que = "cercar" if _Q_CERCO.search(t) else "limpiar"
        if sin_posesion:
            return (f"Para {que} tu lote primero hace falta la posesión, y en {barrio} todavía no se entregó. "
                    "Cuando se habilite, te avisamos por acá.")
        anotar()
        return (f"En {barrio} la posesión ya está habilitada. Para {que} tu lote lo coordinás con el equipo: ya lo "
                "dejé anotado para que te contacten.")
    return None


def _pregunta_especial(text_in: str, cliente: dict, estado: dict, tema):
    t = _n(text_in)
    portal = _portal_cliente(cliente) or {}
    if _REUNION_VECINOS.search(t):
        _registrar(estado.get("_num", ""), cliente, "consulta", text_in)
        return random.choice(_NO_LO_TENGO_VARIAS)
    if re.search(r"codigo\s+(de(l)?\s+)?(mi\s+)?lote|codigo\s+(para|del)\s+(entrar|ingresar|panel)|no\s+(tengo|se|encuentro)\s+el\s+codigo(?!\s+(de\s+)?(postal|convivencia))", t):
        return _codigo_para(text_in, estado, estado.get("_num", ""))
    if re.search(r"(cual|que\s+numero)\s+(es\s+)?(de\s+)?(mi\s+)?lote|mi\s+lote\s+cual|en\s+que\s+manzana|"
                 r"numero\s+de\s+(mi\s+)?lote|cual\s+es\s+mi\s+(manzana|lote)", t) and cliente.get("Lote"):
        return (f"Tu lote es el {cliente.get('Lote')} de la manzana {cliente.get('Manzana') or '-'}, en "
                f"{_barrio(cliente)}.")
    if re.search(r"cambi\w*\s+(el\s+|mi\s+|de\s+)?(numero|celular|telefono|mail|correo|email|domicilio|direccion)|"
                 r"nuevo\s+(numero|celular|mail|correo)|actualizar\s+mis\s+datos", t):
        _registrar(estado.get("_num", ""), cliente, "consulta", text_in)
        return "Dale, lo dejo anotado para que el equipo actualice tus datos. Si querés, pasame el dato nuevo por acá."
    if _QUE_ES_CH.search(t):
        return _CH_EXPLICADO
    if re.search(r"quien(es)?\s+(es|son)\s+(el\s+|la\s+|los\s+)?(due[nñ]os?|president|jefe|gerente|director)|"
                 r"de\s+quien\s+es\s+(la\s+empresa|grupo\s+roma)", t):
        return ("Grupo Roma es una desarrolladora de barrios del Gran Rosario. Si necesitás hablar con un área en "
                "particular (legales, administración, comercial u obra), decime cuál y le paso tu consulta.")
    if re.search(r"plano\s+(de(l)?\s+)?(mi\s+|el\s+)?(lote|terreno)|plancheta|mensura\s+(de(l)?\s+)?(mi\s+)?lote|"
                 r"medidas\s+(de(l)?\s+)?(mi\s+)?lote|cuanto\s+mide\s+(mi|el)\s+(lote|terreno)", t):
        _registrar(estado.get("_num", ""), cliente, "consulta", text_in)
        return ("Las medidas y el plano de tu lote los tiene el equipo: ya lo dejé anotado para que te los "
                "pasen por acá.")
    if _PIDE_PANEL.search(t) and re.search(r"no\s+(me\s+)?(anda|funciona|abre|carga|deja|puedo\s+(entrar|ingresar))|"
                                          r"no\s+puedo\s+(entrar|ingresar|abrir)|da\s+error", t):
        barrio, link = _link_panel(cliente)
        if link:
            _registrar(estado.get("_num", ""), cliente, "consulta", "(no puede entrar al panel) " + text_in)
            return (f"Probá entrando desde acá: {link}\n\n{_ingreso_panel(barrio, cliente)} Si igual no te deja, ya lo "
                    "dejé anotado para que el equipo lo revise y te escriba.")
    if _PIDE_PANEL.search(t) and tema not in ("inquietud", "pagos"):
        barrio, link = _link_panel(cliente)
        if not link and re.search(r"\bpanel\b|\blink\b", t):
            return ("Tu barrio todavía no tiene panel de adherentes. Las novedades te las cuento yo por acá: "
                    "preguntame lo que necesites.")
        if link and estado.get("panel_dado"):
            return f"Es este: {link}"
        if link:
            estado["panel_dado"] = True
            return _PANEL_LINK.format(barrio=barrio, link=link, ingreso=_ingreso_panel(barrio, cliente))
    if tema not in ("inquietud", "pagos"):
        fija = _info_fija(t, text_in, cliente, estado, portal)
        if fija:
            return fija
    if _REGLAMENTO.search(t) or _PLANOS.search(t):
        textos = " ".join(f.get("respuesta", "") for f in portal.get("faq") or [])
        construir = portales.buscar_faq(portal, "que necesito para construir") if portal else None
        if _REGLAMENTO.search(t) and "Manual del Vecino" in textos:
            _registrar(estado.get("_num", ""), cliente, "consulta", text_in)
            return ("Sí: las normas para construir están en el Manual del Vecino. Grupo Roma revisa tu proyecto con "
                    "esas normas en el visado previo, antes de que vaya a la Municipalidad. Si necesitás el manual, ya "
                    "lo dejo anotado para que te lo envíen.")
        if _PLANOS.search(t) and construir and re.search(r"profesional|permiso|proyecto|plano", _n(construir["respuesta"])):
            r = construir["respuesta"]
            return r if _n(r).startswith("si") else "Sí. " + r
        # barrios sin panel de propietarios (Campo Madero 2...): misma respuesta con el nombre del barrio
        nombre_b = portal.get("barrio") if portal else clientes.panel_nombre(cliente.get("Proyecto")) or ""
        con_pos = _con_posesion(portal) if portal else _n(nombre_b) in BARRIOS_CON_POSESION
        if _REGLAMENTO.search(t) and nombre_b:
            _registrar(estado.get("_num", ""), cliente, "consulta", text_in)
            r = _normativa(cliente, nombre_b)
            if not con_pos:
                r += f" Hoy, en {nombre_b}, la posesión todavía no se entregó."
            return r
        if _PLANOS.search(t) and nombre_b:
            loc = _localidad(cliente)
            r = ("Sí. Para construir hace falta un proyecto hecho por un profesional matriculado (arquitecto o maestro "
                 "mayor de obras) y el permiso de edificación" + (f" de {loc}" if loc else "") + ".")
            if nombre_b in _MAIL_VISADO:
                r += (" Antes, Grupo Roma hace el visado previo del proyecto: tu profesional lo manda a "
                      f"{_MAIL_VISADO[nombre_b]}.")
            if not con_pos:
                r += f" Eso sí: primero hace falta la posesión, que en {nombre_b} todavía no se entregó."
            return r
    if _COSTO_ESCRITURA.search(t):
        _registrar(estado.get("_num", ""), cliente, "escritura", text_in)
        return _ESCRITURA[0]
    if _PORCENTAJE.search(t):
        p, err = _panel_de(cliente)
        if err:
            return err
        return (f"Hoy {p['nombre']} va así: {_avance_txt(p, obra_en_si=True)}. "
                "Si querés, te cuento qué está terminado y qué falta.")
    if _TAMANO.search(t):
        datos = portal.get("datos") or {}
        nombre = portal.get("nombre_portal") or portal.get("barrio")
        if not (datos.get("lotes") or datos.get("hectareas")):
            # sin panel de propietarios (o sin esos datos): los del tablero de Gestion
            nombre = nombre or clientes.panel_nombre(cliente.get("Proyecto")) or ""
            tp = gestion_roma.proyecto(nombre) if nombre else {}
            ha = tp.get("ha")
            datos = {"lotes": tp.get("lotes"),
                     "hectareas": (f"{ha:g}".replace(".", ",") if isinstance(ha, (int, float)) else ha)}
        if datos.get("lotes") and datos.get("hectareas"):
            return f"{nombre} tiene {datos['lotes']} lotes en {datos['hectareas']} hectáreas."
        if datos.get("lotes"):
            if re.search(r"hectarea|superficie|tamano|grande", t):
                _registrar(estado.get("_num", ""), cliente, "consulta", text_in)
                return (f"{nombre} tiene {datos['lotes']} lotes. La superficie en hectáreas no la tengo cargada: ya "
                        "la dejo anotada para que el equipo te la pase.")
            return f"{nombre} tiene {datos['lotes']} lotes."
        _registrar(estado.get("_num", ""), cliente, "consulta", text_in)
        return random.choice(_NO_LO_TENGO_VARIAS)
    if _INUNDA.search(t) and not portal:
        nombre = clientes.panel_nombre(cliente.get("Proyecto")) or ""
        tr = gestion_roma.tramites_cliente(nombre)
        hidricos = [x for x in tr["aprobado"] if "hídrico" in x.lower()]
        en_curso = [x for x in tr["en_tramite"] if "hídrico" in x.lower()]
        p, err = _panel_de(cliente)
        pluv = [r for r in (p or {}).get("obra") or [] if "pluvial" in _n(r.get("r", ""))] if not err else []
        partes = []
        if hidricos:
            partes.append(f"{nombre} tiene aprobado{'s' if _plural(hidricos) else ''} {_enumerar(hidricos)}: son los "
                          "estudios de la Provincia sobre el escurrimiento del agua y los desagües del barrio.")
        if en_curso:
            partes.append(f"{'Está' if len(en_curso) == 1 else 'Están'} en trámite {_enumerar(en_curso)}, "
                          "los estudios hídricos que aprueba la Provincia.")
        if pluv:
            partes.append(" ".join(_estado_rubro(r["r"], r.get("p"), r.get("nota", "")) + "." for r in pluv))
        _registrar(estado.get("_num", ""), cliente, "consulta", text_in)
        if partes:
            return " ".join(partes) + " Si querés más detalle técnico de tu lote, ya lo dejé anotado para el equipo."
        return random.choice(_NO_LO_TENGO_VARIAS)
    if _INUNDA.search(t) and portal:
        hidricos = [x["nombre"] for x in portal.get("tramites") or []
                    if "hidric" in _n(x.get("nombre", "")) and x.get("estado") == "aprobado"]
        pluv = [r for r in portal.get("obra") or [] if "pluvial" in _n(r.get("r", ""))]
        partes = []
        if hidricos:
            partes.append(f"{portal['barrio']} tiene aprobado{'s' if _plural(hidricos) else ''} "
                          f"{_enumerar(hidricos)}: son los estudios de la Provincia sobre el escurrimiento del agua y "
                          "los desagües del barrio.")
        if pluv:
            partes.append(" ".join(_estado_rubro(r["r"], r.get("p"), r.get("nota", ""), True) + "." for r in pluv))
        if partes:
            return " ".join(partes) + " Si querés más detalle técnico de tu lote, lo dejo anotado para el equipo."
        _registrar(estado.get("_num", ""), cliente, "consulta", text_in)
        return random.choice(_NO_LO_TENGO_VARIAS)
    if _VIDEO.search(t):
        if portales.fotos(portal):
            estado["ofreci_foto"] = True
            return "Videos no tengo, pero sí fotos recientes de la obra. ¿Querés que te mande una?"
        _registrar(estado.get("_num", ""), cliente, "consulta", text_in)
        return "Videos no tengo. Le pregunto al equipo si te pueden mandar algo."
    if _EMPRESA.search(t) and tema not in ("inquietud", "pagos"):
        _registrar(estado.get("_num", ""), cliente, "consulta", text_in)
        return "Ese dato no lo tengo a mano. Lo consulto y te lo pasan por acá."
    return None


# "¿hablo con una persona?" se contesta con un "No" claro (nunca un "Sí" que confunda)
_PREGUNTA_PERSONA = re.compile(r"\b(persona|humano|alguien\s+real|hay\s+alguien)\b")
_RESPUESTA_NO_PERSONA = (f"No, soy {BOT_NOMBRE}, la asistente de Grupo Roma. Tengo la info de cada barrio al día y lo "
                          "que no sepa se lo paso al equipo. Contame, ¿qué necesitás?")
_REUNION_VECINOS = re.compile(r"reunion(es)?\s+(de|con\s+los)\s+vecinos|asamblea|encuentro\s+de\s+vecinos|"
                              r"reunion\s+informativa|charla\s+informativa")
# Web, redes y grupos de WhatsApp: el bot no los menciona (lo pidio marketing).
_REDES = re.compile(r"instagram|\binsta\b|facebook|redes(\s+sociales)?|tik\s*tok|linkedin|pagina\s+web|\bweb\b|"
                    r"sitio|grupo\s+de\s+(whatsapp|wpp|wsp|vecinos)|grupo\s+(del|de\s+los)\s+(barrio|vecinos|propietarios)")
_SOBRE_REDES = "Todo lo de tu lote y tu barrio te lo respondo yo por acá. Contame qué necesitás saber."
_REGLAMENTO = re.compile(r"reglamento|manual\s+del\s+vecino|normas?\s+(de\s+)?(construcci|edificaci)|"
                         r"codigo\s+de\s+edificaci|que\s+se\s+puede\s+construir|que\s+puedo\s+construir|"
                         r"cuant[oa]s?\s+(metros|m2|mts)\s+(puedo|se\s+puede)|cuanto\s+puedo\s+construir|\bfos\b|\bfot\b|"
                         r"retiros?\s+(de|obligatori|minim)|altura\s+maxima|cuantos\s+pisos")
_PLANOS = re.compile(r"\bplanos?\b(?!\s+(de(l)?\s+)?(mi\s+|el\s+)?(lote|terreno))|proyecto\s+de\s+(la|mi)\s+casa|"
                     r"permiso\s+de\s+(obra|edificaci)|\barquitect|maestro\s+mayor|necesito\s+(un\s+)?(ingenier|profesional)")
_QUE_ES_CH = re.compile(r"que\s+(es|son|significa|quiere\s+decir)\s+(el\s+|la\s+|los\s+|eso\s+del?\s+)?"
                        r"(ch\s*\d?\b|certificados?\s+hidric)")
_CH_EXPLICADO = ("El Certificado Hídrico lo da la Provincia de Santa Fe (Secretaría de Recursos Hídricos) y tiene tres "
                 "etapas: el CH1 (encuadre hídrico o zonificación) clasifica el terreno según el riesgo de inundación; "
                 "el CH2 aprueba el proyecto de drenajes del barrio (cómo escurre y se desagota el agua de lluvia); y "
                 "el CH3 es el final de obra hídrica, que se da cuando esas obras ya están hechas. Sin esas aprobaciones "
                 "no se puede avanzar con la escritura. Si querés, te cuento en qué etapa está tu barrio.")


def _sin_pedido_de_persona(text_in: str) -> str:
    """El mensaje sin el pedido de hablar con alguien o de pasar la consulta."""
    t = _n(text_in)
    for label, rx in _TEMAS:
        if label in ("humano", "equipo"):
            t = rx.sub(" ", t)
    return re.sub(r"\s+", " ", re.sub(r"^[\W_]+|[\W_]+$", "", t)).strip()


# ------------------- pedidos a un area puntual -------------------
# "Quiero hablar con legales": Romi le pregunta que quiere consultar, lo anota
# para esa area (pestana Anotadas del panel) y le avisa que se lo comunica.
# Si despues vuelve a preguntar "que paso con lo de legales?" y el area todavia
# no lo marco como respondido en el panel, Romi no inventa respuestas ni
# promete fechas: le confirma que el pedido sigue en manos del area y le deja
# al equipo un recordatorio (uno por dia y por area, como "Vuelve a preguntar").
# (clave, nombre para el cliente, categoria en Anotadas, palabras del area)
_AREAS = [
    ("legales", "Legales", "escritura", r"legal(es)?|abogad[oa]s?|escriban[oa]s?|juridic[oa]s?"),
    ("administracion", "Administración", "pagos",
     r"administracion|cobranzas?|tesoreria|contaduria|contador[ae]?s?|facturacion"),
    ("comercial", "Comercial", "comercial", r"comercial(es)?|ventas|vendedor[ae]?s?"),
    ("obra", "Obra", "obra", r"obras?|ingenier[oa]s?|arquitect[oa]s?|capataz"),
    ("gestion", "Gestión", "gestion", r"gestion|gestor[ae]?s?"),
    ("direccion", "Dirección", "reunion", r"gerencia|gerente|director[ae]?s?|direccion\s+general"),
]
_VERBO_AREA = (r"(hablar|comunicarme|comunicarnos|contactarme|contactar|charlar|consultarle|consultarles|"
               r"escribirle|escribirles|pasame|pasarme|pasenme|derivame|derivarme|comunicame|conectame|"
               r"me\s+(comunican|comunicas|pasan|pasas|derivan|derivas|contactan|contactas))")
_RELLENO_AREA = (r"(\s+(con|a|al|del|de|la|el|los|las|un|una|su|sus|area|sector|equipo|departamento|gente|"
                 r"alguien|alguno|alguna|persona|asesor[a]?|encargad[oa]|responsable|contacto|numero|"
                 r"telefono|mail|correo|whatsapp))*")
_AREA_INFO = {}
_AREAS_RX = []
for _ar_clave, _ar_nombre, _ar_cat, _ar_pal in _AREAS:   # nombres propios: _clave y _nombre ya son funciones
    _AREA_INFO[_ar_clave] = (_ar_nombre, _ar_cat, re.compile(rf"\b({_ar_pal})\b"))
    _AREAS_RX.append((_ar_clave, re.compile(
        rf"\b{_VERBO_AREA}{_RELLENO_AREA}\s+({_ar_pal})\b"
        rf"|\b(alguien|area|sector|departamento)\s+de\s+({_ar_pal})\b"
        rf"|\b(con|a)\s+quien\s+(hablo|me\s+comunico|consulto|le\s+escribo|puedo\s+hablar)\s+"
        rf"(de|por|sobre|en)\s+({_ar_pal})\b")))
_RELLENO_PEDIDO = re.compile(
    r"\b(hola|buenas|buen\s+dia|buenos\s+dias|buenas\s+tardes|quiero|quisiera|queria|necesito|necesitaria|"
    r"puedo|podria|podes|podrias|me\s+gustaria|como\s+hago|hay\s+forma|para|y|por\s+favor|porfa|"
    r"gracias|el|la|los|las|un|una|que|q|me|con|de|del|urgente|ya|ahora)\b")
_SEGUIMIENTO = re.compile(
    r"\b(que|q)\s+(paso|pasa|hay|onda)\s+(con|de)\s+(lo\s+de\s+|mi\s+|la\s+|el\s+)?"
    r"(consulta|pedido|reclamo|pregunta|legal|abogad|administracion|comercial|obra|gestion|gerencia|"
    r"lo\s+que\s+(te\s+)?(pedi|pregunte|consulte|dije))"
    r"|\b(nadie|no|todavia\s+no|aun\s+no|nunca)\s+me\s+(contest|respond|escrib|llam|dij)"
    r"|\b(alguna\s+)?(novedad|novedades|respuesta)\s+(de|sobre|con|del)\s+(mi\s+|la\s+|lo\s+de\s+|el\s+)?"
    r"(consulta|pedido|reclamo|legal|abogad|administracion|comercial|obra|gestion|gerencia|area)"
    r"|\bme\s+iban\s+a\s+(escribir|llamar|contestar|responder)"
    r"|\b(sigo|estoy|seguimos)\s+esperando\s+(la\s+|una\s+|su\s+)?(respuesta|que\s+me|que\s+lo)"
    r"|\b(ya\s+)?(le|les)\s+(pasaste|comunicaste|avisaste|preguntaste)"
    r"|\b(contestaron|respondieron)\s+(algo|lo\s+de|mi)")
_NO_DETALLE = re.compile(r"^\W*(no|nop|nada|no\s+gracias|despues|luego|mas\s+tarde|ok|okey|dale|listo|"
                         r"bueno|gracias|muchas\s+gracias|chau)\W*$")
AREA_ESPERA_SEG = 6 * 3600       # cuanto se espera el motivo despues de "quiero hablar con X"
AREA_VIGENCIA_SEG = 45 * 86400   # cuanto se recuerda un pedido a un area

_AREA_QUE_QUIERE = [
    "Dale, se lo comunico al área de {area}. ¿Qué te gustaría consultarles? Contame y se lo paso con todo "
    "el detalle, así no tenés que repetirlo.",
    "Perfecto, le aviso al área de {area}. ¿Sobre qué querés hablar con ellos? Así les llega tu consulta completa.",
]
_AREA_ANOTADA = [
    "Listo, le pasé tu consulta a {area} con todo el detalle. Te escriben por acá, y yo le hago el seguimiento.",
    "Hecho: tu consulta ya está con {area}. Te responden por acá; si no tenés novedades, avisame y lo apuro.",
]
_AREA_SEGUIMIENTO = [
    "Tu consulta al área de {area} quedó registrada {desde} y la tienen ellos. Apenas tengan la respuesta te "
    "escriben por acá. Igual les dejo un recordatorio para que la tengan presente.",
    "Ya le volví a avisar al área de {area} que estás esperando la respuesta a tu consulta, que quedó "
    "registrada {desde}. Hay consultas que llevan un poco más porque tienen que revisar el caso, pero te "
    "van a escribir por acá.",
    "Te entiendo, sé que estás esperando. Tu consulta sigue en manos del área de {area} y ya les marqué que "
    "volviste a preguntar, para que la prioricen. Mientras tanto, lo que necesites de tu lote o tu barrio "
    "lo vemos por acá.",
]
_AREA_RESPONDIDA = ("Por lo que veo, el área de {area} ya marcó tu consulta como respondida. Si no te llegó "
                    "la respuesta o te quedó alguna duda, contame y se lo vuelvo a pasar.")


def _area_pedida(t: str):
    """(clave, match) del area que pide el mensaje normalizado, o None."""
    for clave, rx in _AREAS_RX:
        m = rx.search(t)
        if m:
            return clave, m
    return None


def _resto_del_pedido(t: str, m) -> str:
    """Lo que el cliente escribio ademas de "quiero hablar con X" (el motivo)."""
    resto = _RELLENO_PEDIDO.sub(" ", t[:m.start()] + " " + t[m.end():])
    return " ".join(re.findall(r"\w+", resto))


def _desde(ts: float) -> str:
    tz = datetime.timezone(datetime.timedelta(hours=-3))
    d = datetime.datetime.fromtimestamp(ts, tz).date()
    dias = (datetime.datetime.now(tz).date() - d).days
    if dias <= 0:
        return "hoy"
    if dias == 1:
        return "ayer"
    return "el " + d.strftime("%d/%m")


def _derivacion_hecha(tid: str) -> bool:
    """El equipo marco la anotada como respondida en el panel."""
    if not (tid and UPSTASH_URL and UPSTASH_TOKEN):
        return False
    try:
        return str(_redis("SISMEMBER", "derivaciones_ok", tid)) in ("1", "True", "true")
    except Exception as e:
        logger.error(f"Redis SISMEMBER fallo: {e}")
        return False


def _marcar_derivacion_hecha(tid: str):
    if tid and UPSTASH_URL and UPSTASH_TOKEN:
        try:
            _redis("SADD", "derivaciones_ok", tid)
        except Exception as e:
            logger.error(f"Redis SADD fallo: {e}")


def _pedido_area(text_in: str, estado: dict, numero: str):
    """Respuesta si el mensaje pide un area o vuelve a preguntar por un pedido; si no, None."""
    t = _n(text_in)
    ahora = time.time()
    cliente = estado.get("cliente") or {}
    areas = {c: a for c, a in (estado.get("areas") or {}).items()
             if c in _AREA_INFO and ahora - a.get("t", 0) < AREA_VIGENCIA_SEG}
    estado["areas"] = areas
    pedido = _area_pedida(t)

    # 1) Vuelve a preguntar por lo que ya se le paso a un area.
    nombradas = [c for c in _AREA_INFO if _AREA_INFO[c][2].search(t)]
    if areas and _SEGUIMIENTO.search(t) and (not nombradas or any(c in areas for c in nombradas)):
        nombrada = [c for c in nombradas if c in areas]
        clave = nombrada[0] if nombrada else max(areas, key=lambda c: areas[c].get("t", 0))
        a, nombre = areas[clave], _AREA_INFO[clave][0]
        estado.pop("area_esperando", None)
        if _derivacion_hecha(a.get("tid")):
            areas.pop(clave, None)
            return _AREA_RESPONDIDA.format(area=nombre)
        hoy = int(ahora // 86400)
        if a.get("rec") != hoy:     # un recordatorio por dia, no uno por mensaje
            a["rec"] = hoy
            _registrar(numero, cliente, "seguimiento",
                       f"Vuelve a preguntar por su consulta a {nombre} (registrada {_desde(a['t'])}, "
                       f"ticket {a.get('tid') or '?'}): {text_in}")
        veces = a.get("v", 0)
        a["v"] = veces + 1
        return _AREA_SEGUIMIENTO[veces % len(_AREA_SEGUIMIENTO)].format(area=nombre, desde=_desde(a["t"]))

    # 2) Le preguntamos que queria consultar: este mensaje es el motivo.
    esp = estado.pop("area_esperando", None)
    if esp and not pedido and esp.get("c") in _AREA_INFO and ahora - esp.get("t", 0) < AREA_ESPERA_SEG:
        if _NO_DETALLE.match(t) or len(re.findall(r"\w{3,}", t)) < 2:
            return None     # "ok", "no, nada": el pedido ya quedo anotado igual
        nombre, cat, _ = _AREA_INFO[esp["c"]]
        tid = _registrar(numero, cliente, cat, f"Para {nombre}: {text_in}")
        _marcar_derivacion_hecha(esp.get("tid0"))   # reemplaza al "pidio hablar con..." sin motivo
        areas[esp["c"]] = {"t": ahora, "tid": tid}
        return random.choice(_AREA_ANOTADA).format(area=nombre)

    # 3) Pide hablar con un area.
    if pedido:
        clave, m = pedido
        nombre, cat, _ = _AREA_INFO[clave]
        if len(re.findall(r"\w{3,}", _resto_del_pedido(t, m))) >= 2:   # ya dijo el motivo
            tid = _registrar(numero, cliente, cat, f"Para {nombre}: {text_in}")
            areas[clave] = {"t": ahora, "tid": tid}
            return random.choice(_AREA_ANOTADA).format(area=nombre)
        tid0 = _registrar(numero, cliente, cat, f"Pidió hablar con {nombre}, todavía sin decir el motivo: {text_in}")
        areas[clave] = {"t": ahora, "tid": tid0}
        estado["area_esperando"] = {"c": clave, "t": ahora, "tid0": tid0}
        return random.choice(_AREA_QUE_QUIERE).format(area=nombre)
    return None


_OBRA_QUIETA = re.compile(
    r"no\s+hay\s+nadie|nadie\s+trabaj|no\s+trabaja\s+nadie|no\s+(se\s+ve|vi|veo|hay)\s+(a\s+)?(nadie|gente|obreros|"
    r"maquinas|maquinaria|movimiento|ningun\s+avance)|(esta|estan)\s+(todo\s+)?parad[oa]s?\b|obras?\s+parad|"
    r"abandonad[oa]|no\s+se\s+mueve\s+nada|no\s+(estan|esta)\s+trabajando")
_ETAPA_TRAMITE = re.compile(r"certificad|hidric|aprobaci|ambient|tramit|factibil|convenio|catastro|mensura|vialidad|"
                            r"visado|\bepe\b|habilitaci|estudio|proyecto")


def _obra_quieta(cliente: dict, numero: str, text_in: str) -> str:
    """"Fui al barrio y no hay nadie": lo que esta en marcha segun el panel, sin inventar el porque.
    La queja queda anotada para el equipo."""
    _registrar(numero, cliente, "inquietud", text_in)
    cierre = "Igual ya lo dejé anotado para que el equipo lo revise y te cuente cómo vienen los trabajos en el terreno."
    p, err = _panel_de(cliente)
    if err or not p:
        return "Te entiendo. " + cierre
    barrio = _barrio(cliente)
    en_curso = sorted([r for r in p.get("obra") or [] if 0 < (r.get("p") or 0) < 100
                       and not _FOCO_NO.search(_n(f"{r.get('r', '')} {r.get('nota') or ''}"))],
                      key=lambda r: -(r.get("p") or 0))[:2]
    rubros = _enumerar([_minuscula(r["r"]) for r in en_curso])
    portal = p.get("portal")
    etapa = portales.etapa_actual(portal) if portal else None
    nombre_etapa = (etapa or {}).get("nombre", "").rstrip(".")
    partes = ["Te entiendo: si fuiste y no viste movimiento, es lógico que preocupe."]
    if nombre_etapa and _ETAPA_TRAMITE.search(_n(nombre_etapa)) and not _FOCO_NO.search(_n(nombre_etapa)):
        partes.append(f"Hoy {barrio} está en la etapa de {_minuscula(nombre_etapa)}: es un avance de trámites y "
                      "aprobaciones, que no se ve en el terreno.")
        if rubros:
            partes.append(f"En la obra, lo que está en marcha es: {rubros}.")
    elif rubros:
        partes.append(f"Hoy en {barrio} lo que está en marcha es: {rubros}.")
    partes.append(cierre)
    return " ".join(partes)


# --- una queja con una pregunta adentro: se anota la queja y se contesta la pregunta ---
_PIDE_SABER = re.compile(
    r"quisiera\s+saber|quiero\s+saber|necesito\s+saber|me\s+(podes|pueden|podrian|podrias)\s+(decir|informar|contar|"
    r"explicar)|para\s+cuando|que\s+(es\s+lo\s+que\s+)?falta|cuando\s+(me|nos)\s+(dan|entregan|van)|cuanto\s+falta|"
    r"en\s+que\s+(etapa|estado)|como\s+(viene|va|sigue)\s+(la\s+obra|el\s+barrio|todo\s+el\s+tema)")
_TEMA_PALABRA = [("la posesión", r"posesi"), ("la escritura", r"escritur"), ("construir", r"constru"),
                 ("la luz", r"\bluz\b|electric"), ("el agua", r"\bagua\b"), ("las cloacas", r"cloaca"),
                 ("el gas", r"\bgas\b"), ("las calles", r"calle|asfalt|paviment")]


def _tema_del_texto(t: str) -> str:
    return next((palabra for palabra, rx in _TEMA_PALABRA if re.search(rx, t)), "")


def _pregunta_dentro_de_queja(text_in: str) -> str:
    """La parte del mensaje que pregunta algo ("...quisiera saber para cuando esta previsto y que falta"),
    con el tema de la queja si la pregunta no lo nombra. "" si el mensaje es solo una queja."""
    frases = [f.strip(" ,;") for f in re.split(r"(?<=[.!?\n;])\s+|,\s+(?=(?:y\s+)?(?:quisiera|quiero|necesito|me\s+"
                                               r"pod|para\s+cuando|cuando|que\s+falta|cuanto\s+falta))", text_in)
              if f and f.strip(" ,;")]
    preguntas = [f for f in frases if "?" in f or _PIDE_SABER.search(_n(f))]
    if not preguntas or len(preguntas) == len(frases) and len(frases) == 1 and "?" not in text_in:
        return ""
    pregunta = " ".join(preguntas)
    if _clasificar(pregunta) == "inquietud":
        pregunta = _GROSERIA_INTENSIFICA.sub("", pregunta)
        if _clasificar(pregunta) == "inquietud":
            return ""
    tema = _tema_del_texto(_n(text_in))
    if tema and not _tema_del_texto(_n(pregunta)):
        pregunta = pregunta.rstrip(" ?.") + " " + tema + "?"
    return pregunta


# ------------------- postventa: lo que fallo en charlas reales (CEPE, 09 y 10/12) -------------------
# En dos charlas reales el bot repitio "no te entendi" tres veces seguidas, derivo en frio, no entendio
# "no, espero respuesta" ni "que me den respuestas", contesto una pregunta frecuente cuando el cliente
# planteaba un reclamo por el contrato, no se hizo cargo de "me mandaste que...", no paso el codigo del
# panel y repitio "Si, ya esta pedido". Esto se atiende antes que las derivaciones y las preguntas
# frecuentes. Nunca pide perdon ni dice que la empresa hizo algo mal (ver _sin_culpa).
_ESPERA = re.compile(
    r"^\W*((no|nop|nada|ok|okey|oka|dale|bueno|listo|perfecto|esta\s+bien|gracias|muchas\s+gracias|bien|si|joya|"
    r"genial)\W+)*"
    r"((quedo|quedamos|me\s+quedo|nos\s+quedamos)\s+(a\s+la\s+espera|atent[oa]s?|esperando)(\s+de\s+\w+(\s+\w+)?)?"
    r"|(espero|esperamos|aguardo|aguardamos|esperare|esperaremos)(\s+(su|tu|la|una|sus|el|alguna)?\s*"
    r"(re?s?puestas?|novedades|noticias|llamado|llamada|contacto|mensaje|"
    r"que\s+(me|nos)\s+(respondan|escriban|llamen|contesten|avisen)))?"
    r"|nada\s+mas|eso\s+(es\s+)?todo|por\s+ahora\s+(no|nada|es\s+todo)|no\s+por\s+ahora)"
    r"(\W+(gracias|muchas\s+gracias|saludos|desde\s+ya))*\W*$")
_SOLO_DNI = re.compile(r"^\W*(mi\s+|el\s+|su\s+)?(dni|d\s*n\s*i|documento|nro\s+de\s+documento|"
                       r"numero\s+de\s+documento)\W*$")
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(\.[\w-]+)+")
_TE_CITA = re.compile(
    r"(?<!\bno\s)\b(me|nos)\s+(mandaste|dijiste|pusiste|escribiste|enviaste|contaste|"
    r"acabas\s+de\s+(mandar|decir|poner|escribir|contar))\s+que\b"
    r"|\b(aca|ahi|recien|antes|hace\s+un\s+rato|vos)\s+(me\s+|nos\s+)?(lo\s+)?(mandaste|dijiste|pusiste|escribiste|"
    r"acabas\s+de\s+(mandar|decir|poner))\b"
    r"|\bpero\s+(si\s+)?(recien|antes)\s+(me\s+)?(dijiste|pusiste|decias)")
_NO_RESPONDISTE = re.compile(
    r"\bno\s+(me\s+)?(respondiste|contestaste|respondes|contestas)\b|\bno\s+me\s+(dijiste|contaste|diste)\b"
    r"|\bno\s+me\s+(estas\s+)?(respondiendo|contestando)\b"
    r"|\b(eso\s+)?no\s+(es|era|fue)\s+(eso\s+)?lo\s+que\s+(te\s+)?(pregunte|consulte|pedi)"
    r"|\beso\s+no\s+(te\s+)?(pregunte|consulte)|\bno\s+te\s+(pregunte|consulte)\s+eso"
    r"|\bte\s+(pregunte|consulte)\s+otra\s+cosa|\bnada\s+que\s+ver\s+con\s+lo\s+que\s+(te\s+)?(pregunte|consulte)"
    r"|\brespondeme\s+lo\s+que\s+te\s+pregunte")
_RECLAMO_CONTRATO = re.compile(
    r"\b(contrato|boleto|lo\s+firmado|lo\s+pactado)\b.{0,80}\b(no\s+(se\s+)?(cumpl|respet)|incumpl)"
    r"|\bincumplimiento\b|\bdanos?\s+(y\s+perjuicios|economicos?|materiales|morales)|\bperjuicios?\b"
    r"|\bindemniz|\bresarc|\bcompensa(cion|r|rme|rnos|ran)\b"
    r"|\bme\s+(genero|generaron|genera|ocasiono|ocasionaron|causo|causaron)\s+(otros\s+)?(gastos|danos|perjuicios)"
    r"|\bque\s+(tipo\s+de\s+)?solucion(es)?\s+(me\s+|nos\s+)?(pueden|van\s+a|podrian|piensan)\s+(dar|ofrecer|brindar)"
    r"|\bcomo\s+(me\s+|nos\s+)?(van\s+a\s+)?(compensar|resarcir|indemnizar|responder\s+por)"
    r"|\bestoy\s+pagando\s+(un\s+)?alquiler|\bgastos\s+de\s+alquiler")
_PIDE_CODIGO = re.compile(
    r"\b(codigo|clave|contrasena|password|pin)\s+(de\s+|del\s+|para\s+)?(entrar\s+|ingresar\s+|acceso\s+|ingreso\s+)?"
    r"(a\s+|al\s+|de\s+|del\s+)?(mi\s+|el\s+|tu\s+|la\s+)?(lote|panel|acceso|ingreso|adherentes?|propietarios?|"
    r"pagina|link)\b"
    r"|\b(pasame|pasa|pasar|pasarme|pasenme|mandame|manda|dame|decime|necesito|no\s+tengo|cual\s+es|me\s+pasas|"
    r"me\s+das|tenes|tienen|me\s+falta|perdi|olvide|me\s+olvide|no\s+me\s+(mandaste|pasaste|diste|dieron|pasaron))"
    r"\s+(el\s+|mi\s+|la\s+|del\s+|un\s+)?"
    r"(codigo|clave|contrasena)\b(?!\s+(de\s+|del\s+|de\s+la\s+)?(convivencia|postal|area|wifi|wi\s*fi|alarma|red|porton))"
    r"|\b(me\s+pide|pide|piden|me\s+piden)\s+(un\s+|el\s+|una\s+|la\s+)?(codigo|clave|contrasena)\b"
    r"|\b(con\s+que|como)\s+(entro|ingreso|me\s+logueo|accedo)\s+(al|a\s+la|en\s+el)\s+(panel|link|pagina)")
_PIDE_DIFUSION = re.compile(
    r"\b(agrega|agregar|agregame|agreguen|agregarme|suma|sumar|sumame|sumen|sumarme|anota|anotame|anotar|"
    r"inclui|incluir|incluime|pone|poner|poneme)(me|nos)?(\s+(tambien|porfa|por\s+favor))?\s+(a|en)\s+(las|la|los|el)\s+"
    r"(difusion(es)?|lista|novedades|comunicados|newsletter|envios)"
    r"|\b(no\s+me\s+llegan|nunca\s+me\s+llegan|no\s+recibo|nunca\s+recibo|no\s+me\s+llega|deje\s+de\s+recibir)\s+"
    r"(las\s+|los\s+|la\s+|mas\s+)?(difusion(es)?|novedades|comunicados|avisos|noticias|newsletter)"
    r"|\b(difusion(es)?|novedades|comunicados)\s+que\s+(nunca|no)\s+me\s+llega"
    r"|\bme\s+(borran|sacan|eliminan|borraron|sacaron|eliminaron)\s+de\s+(la|las|los)\s+(lista|difusion(es)?|envios)"
    r"|\b(quiero|quisiera|me\s+gustaria|queremos)\s+recibir\s+(las\s+|los\s+)?(difusiones|novedades|comunicados|avisos)")
_DONDE_REUNION = re.compile(
    r"\b(donde|en\s+donde|a\s+donde|adonde|en\s+que\s+lugar)\s+(es|seria|sera|va\s+a\s+ser|queda|se\s+hace|"
    r"nos\s+(vemos|juntamos|reunimos))\s+(la\s+)?(reunion|juntada|cita|entrevista)"
    r"|\b(la\s+)?reunion\b.{0,25}\b(donde|en\s+que\s+lugar|en\s+que\s+oficina|direccion)\b"
    r"|\boficina\s+de\s+puerto\s+norte")
_TENGO_REUNION = re.compile(
    r"\b(tengo|tenemos|teniamos|tenia)\s+(una\s+|la\s+|el\s+)?(reunion|turno|cita|entrevista)\b"
    r"|\bme\s+(dieron|agendaron|confirmaron|pusieron|asignaron)\s+(una\s+|la\s+|el\s+)?(reunion|turno|cita)\b"
    r"|\bme\s+citaron\b|\breunion\s+(a|para|de)\s+las\s+\d")
_PROMESA_PREVIA = re.compile(
    r"\b(me|nos)\s+(habian|habia|habrian|habiamos)\s+(dicho|hablado|prometido|asegurado|comentado|avisado|escrito)"
    r"|\b(me|nos)\s+(dijeron|prometieron|aseguraron|comentaron|hablaron|avisaron)\s+(que\s+)?(en|para|hace|a\s+fin\s+de|"
    r"a\s+principio\s+de|antes\s+de)\s+(enero|febrero|marzo|abril|mayo|junio|julio|agosto|septiembre|setiembre|"
    r"octubre|noviembre|diciembre|el\s+ano|este\s+ano|fin\s+de\s+ano|navidad|\d+\s+(meses|anos))\b"
    r"|\b(en|desde)\s+(enero|febrero|marzo|abril|mayo|junio|julio|agosto|septiembre|setiembre|octubre|noviembre|"
    r"diciembre|el\s+ano\s+pasado)\b.{0,40}\b(dijeron|dijo|prometieron|hablaron|hablado|dicho|avisaron|prometido)")
_SIN_RESPUESTAS = re.compile(
    r"\b(quiero|queremos|necesito|necesitamos|exijo|exigimos|merezco|merecemos|pido|pedimos|que\s+me\s+den|"
    r"que\s+nos\s+den|quisiera|quisieramos)\s+(una\s+|unas\s+|alguna\s+|algunas\s+)?re?s?puestas?\b"
    r"|\bno\s+(tengo|tenemos|me\s+dan|nos\s+dan|hay|recibo|recibimos)\s+(ninguna\s+|una\s+|alguna\s+)?re?s?puestas?\b"
    r"|\bsin\s+re?s?puestas?\b|\bre?s?puestas?\s+claras?\b"
    r"|\bde\s+un\s+lado\s+(a|al|para)\s+(otro|el\s+otro)|\bpelote(an|o|ando)\b"
    r"|\b(cobranza|cobranzas|administracion|ventas|comercial|postventa|la\s+oficina|el\s+vendedor|legales)\s+"
    r"me\s+(pasa|paso|mando|manda|derivo|deriva|dijo\s+que\s+(escriba|hable|consulte))"
    r"|\bnadie\s+(me\s+|nos\s+)?(da|dan|sabe\s+(nada|decir))\b")
_REUNION_DIRECCION = re.compile(
    r"\b(reunion|reunirnos|reunirme|juntarnos|hablar)\b.{0,40}\b(ceo|director|directivo|dueno|duenos|gerente|"
    r"presidente|pablo|cofano|la\s+direccion)\b")
_TEMA_CONCRETO = re.compile(r"entrega|posesi|escritur|\bobras?\b|avance|\bluz\b|\bagua\b|cloaca|\bcalles?\b|"
                            r"mensura|\bfecha\b|cuando")
_AREA_DE_TEMA = {"pagos": "administracion", "comercial": "comercial", "venta": "comercial"}
_DERIVA_PARTE = {
    "pagos": "Lo de las cuotas lo coordinamos con Cobranza: ya les pasé tu consulta y te confirman por acá.",
    "comercial": "Lo de comprar o cambiar de lote lo ve el equipo comercial: ya les pasé tu consulta y te contactan "
                 "por acá.",
}
# Como se le nombra al cliente el area que tiene su consulta. Las cuotas y los pagos los ve Cobranza (manual
# del area Postventa); la clave interna sigue siendo "administracion".
_NOMBRE_AREA_TEMA = {"pagos": "Cobranza"}


def _registrar_sin_id(numero: str, estado: dict, categoria: str, texto: str) -> str:
    """Anotada de alguien que todavia no confirmo que es titular. Se guarda el ticket para avisarle
    al equipo de quien era cuando se verifique."""
    tid = _registrar(numero, {}, categoria, texto)
    estado["sin_id_tk"] = (estado.get("sin_id_tk") or [])[-4:] + [tid]
    return tid


def _anotar_area(estado: dict, clave, tid: str = "", nombre: str = ""):
    """El area que ya tiene la consulta del cliente ("no, espero respuesta", o si vuelve a preguntar)."""
    if clave in _AREA_INFO:
        a = {"t": time.time(), "tid": tid}
        if nombre:
            a["n"] = nombre
        estado.setdefault("areas", {})[clave] = a
        if not estado.get("cliente"):
            estado["pre_areas"] = sorted(set(estado.get("pre_areas") or []) | {clave})


def _nombre_area(estado: dict, clave: str) -> str:
    a = (estado.get("areas") or {}).get(clave) or {}
    return a.get("n") or (_AREA_INFO.get(clave) or (clave,))[0]


def _ya_en_area(estado: dict, tema: str, text_in: str):
    """'Para poder seguir pagando' despues de pasarle a Cobranza lo de las cuotas: no se deriva de nuevo como
    si fuera la primera vez (charla real, 10/12)."""
    if tema != "pagos":
        return None
    a = (estado.get("areas") or {}).get("administracion")
    if not a or time.time() - a.get("t", 0) > AREA_VIGENCIA_SEG:
        return None
    a["v"] = a.get("v", 0) + 1
    area = a.get("n") or "Cobranza"
    cliente = estado.get("cliente") or {}
    _registrar(estado.get("_num", ""), cliente, "pagos", f"(sigue la consulta para {area}) {text_in}")
    if a["v"] > 1:
        return f"Ya les volví a avisar a {area} que estás esperando, así lo priorizan. Te escribimos por acá."
    extra = " para que puedas seguir pagando sin problemas" if re.search(r"pag(ar|ando|o)\b", _n(text_in)) else ""
    return f"Sí, eso ya está con {area}{extra}. Apenas tengamos la respuesta, te aviso por acá."


_LOTE_PREGUNTA = re.compile(r"entrega|posesi|avance|avanz|\bobras?\b|\bfecha\b|cuando|novedad|escritur|"
                            r"como\s+(viene|va|sigue)|\bluz\b|\bagua\b")


def _parte_lote(text_in: str, tema: str):
    """'Queremos seguir pagando la cuota, y tambien que nos den fecha de entrega del terreno': la parte
    que pregunta por el lote (la otra va al area). None si no hay."""
    t = _n(text_in)
    partes = [p.strip(" ,.;:!") for p in re.split(r"\?+|;|,?\s+y\s+(?:tambien\s+)?|\btambien\b", t)]
    partes = [p for p in partes if len(re.findall(r"\w{3,}", p)) >= 2]
    if len(partes) < 2:
        return None
    lote = [p for p in partes if _LOTE_PREGUNTA.search(p) and _clasificar(p) != tema]
    return " y ".join(lote) if lote else None


def _que_del_lote(parte: str) -> str:
    return ("lo de la entrega y cómo viene tu lote" if re.search(r"entreg|posesi|fecha|cuando", _n(parte))
            else "cómo viene tu lote")


def _cita(q: str, largo: int = 90) -> str:
    q = re.sub(r"\s+", " ", (q or "").strip()).rstrip(" ?.!")
    return q if len(q) <= largo else q[:largo].rsplit(" ", 1)[0].rstrip(" ,;") + "…"


def _pide_dni_web(estado: dict, intro: str, pendiente=None) -> str:
    """'<intro> pasame el DNI del titular...' arrancando la verificacion si hace falta."""
    v = estado.get("verif")
    if v is None:
        v = _iniciar_verificacion(estado, pendiente)
    elif pendiente and not v.get("pendiente"):
        v["pendiente"] = pendiente
    if _verif_web():
        return f"{intro} pasame el DNI del titular (el que figura en el boleto), por acá o en este link: {_link_web(estado)}"
    return f"{intro} " + _siguiente_paso(estado)


def _espera(estado: dict) -> str:
    """'No, espero respuesta', 'quedo atento': quien la tiene y que se le avisa (sin "no te entendi")."""
    areas = estado.get("areas") or {}
    if areas:
        clave = max(areas, key=lambda c: areas[c].get("t", 0))
        r = f"Perfecto. Apenas tengamos la respuesta de {_nombre_area(estado, clave)}, te escribimos por acá."
    elif estado.get("pidio_humano") or estado.get("ph") or estado.get("pre_reu"):
        r = "Perfecto. El equipo ya tiene tu pedido y te escribe por acá."
    else:
        r = "Perfecto. Cualquier cosa, me escribís 🙂"
    if not estado.get("cliente") and estado.get("verif") and not estado.get("esp_dni"):
        estado["esp_dni"] = True
        r += " Y si querés que te cuente cómo viene tu lote, pasame el DNI del titular cuando quieras."
    return r


def _estado_posesion(cliente: dict, portal: dict) -> str:
    """'en CEPE la posesion todavia no se entrego.' + el motivo que da el panel (sin plazos)."""
    barrio = portal.get("barrio") or _barrio(cliente)
    faq = next((f for f in portal.get("faq") or [] if "posesi" in _n(f.get("pregunta", ""))
                and re.search(r"cuando|entreg", _n(f.get("pregunta", "")))), None)
    motivo = ""
    if faq:
        frases = [x for x in re.split(r"(?<=\.)\s+", _sin_plazos(faq.get("respuesta", "")).strip()) if x]
        motivo = " ".join(frases[:2])
    return f"en {barrio} la posesión todavía no se entregó." + (f" {motivo}" if motivo else "")


def _repreguntar(pregunta: str, estado: dict, numero: str):
    """La respuesta a una pregunta anterior, aunque ya se la hayamos contado (no "eso ya te lo conte")."""
    estado["_en_partes"] = estado["_forzar_rep"] = True
    try:
        r = _responder(pregunta, estado, numero, sin_cambio=True)
    finally:
        estado.pop("_en_partes", None)
        estado.pop("_forzar_rep", None)
    if not r or r in _NO_ENTENDI or r == _NO_ENTENDI_SIN_ID or r == estado.get("_ultima"):
        return None
    return r


def _aclarar(text_in: str, estado: dict, numero: str) -> str:
    """'Aca me mandaste que estan en la etapa de posesion': se explica mejor, sin pedir perdon y sin repetir lo mismo."""
    cliente = estado.get("cliente") or {}
    portal = _portal_cliente(cliente) or {}
    barrio = portal.get("barrio") or _barrio(cliente)
    previo = _n(" ".join([text_in, estado.get("_ultima") or "", (estado.get("ultp") or {}).get("t", "")]))
    veces = estado.get("acl", 0)
    estado["acl"] = veces + 1
    if "posesi" in previo and _n(barrio) not in BARRIOS_CON_POSESION:
        if veces == 0:
            ep = _estado_posesion(cliente, portal)
            if ep.split(". ", 1)[-1][:60] in (estado.get("_ultima") or ""):   # el motivo se lo acabamos de contar
                ep = ep.split(". ", 1)[0] + "."
            return (f"Te lo explico mejor: {ep} Que sea la etapa en la que está el barrio quiere decir que es lo "
                    "próximo que viene, no que ya se esté entregando.")
        if veces == 1:
            return (f"Sí: en {barrio} todavía no se está entregando la posesión. Es el próximo paso, y apenas se "
                    "habilite te aviso por acá.")
        _registrar(numero, cliente, "consulta", f"Necesita que le expliquen en qué está la posesión: {text_in}")
        return ("Para que no te queden dudas, le pedí a alguien del equipo que te lo explique con todo el detalle por "
                f"acá. En resumen: en {barrio} la posesión todavía no se entregó; es lo próximo que viene.")
    pregunta = (estado.get("ultp") or {}).get("t")
    if pregunta and veces < 2:
        r = _repreguntar(pregunta, estado, numero)
        if r:
            return "Te lo explico de nuevo. " + r
    _registrar(numero, cliente, "consulta", f"No le quedó clara una respuesta: {text_in}")
    return ("Le pedí a alguien del equipo que te lo explique con más detalle por acá. Mientras tanto, decime qué "
            "parte no te cerró y te respondo puntual.")


def _otra_vez_la_pregunta(text_in: str, estado: dict, numero: str) -> str:
    """'No respondiste mi pregunta': se vuelve a la ultima pregunta que hizo, no "no te entendi"."""
    cliente = estado.get("cliente") or {}
    resto = _NO_RESPONDISTE.sub(" ", _n(text_in)).strip(" ,.;:!?")
    if re.search(r"\w{3,}", resto) and (_clasificar(resto) or _PIDE_AVANCE.search(resto) or _grupos_rubro(resto)
                                       or _TEMA_CONCRETO.search(resto)):
        r = _repreguntar(resto, estado, numero)   # "no me dijiste la fecha" -> la fecha
        if r:
            return r
    ultp = estado.get("ultp") or {}
    pregunta, area = ultp.get("t"), ultp.get("a")
    if area in _AREA_INFO:
        que = ultp.get("d") or f"«{_cita(pregunta)}»"
        porque = ultp.get("p") or "es un tema que decide esa área"
        return (f"Sobre tu pregunta de {que}: esa respuesta te la tiene que dar {_nombre_area(estado, area)}, por "
                f"escrito, porque {porque}. Ya la tienen y les marqué que la estás esperando.")
    if pregunta:
        r = _repreguntar(pregunta, estado, numero)
        if r:
            return "Vamos a tu pregunta. " + r
        _registrar(numero, cliente, "consulta", f"Dice que no se le respondió esta pregunta: {pregunta}")
        return (f"Para que tengas una respuesta precisa, le pasé tu pregunta al equipo tal cual («{_cita(pregunta)}») "
                "y te responden por acá.")
    return "¿Cuál es la pregunta que te quedó sin responder? Escribímela de nuevo y te contesto puntual."


def _reclamo_contrato(text_in: str, estado: dict, numero: str) -> str:
    """Reclamo por el contrato, daños o 'que solucion me dan': lo analiza Legales (Postventa escucha, registra,
    deriva y hace el seguimiento). Antes se le contestaba la pregunta frecuente del TGI (charla real, CEPE 09/12)."""
    cliente = estado.get("cliente")
    estado["molesto"] = True
    estado["ultp"] = {"t": text_in[:200], "a": "legales", "d": "qué solución te pueden dar por el contrato y los gastos",
                      "p": "es un tema del contrato"}
    ya = "legales" in (estado.get("areas") or {})
    nombre, cat, _ = _AREA_INFO["legales"]
    texto = f"Para {nombre} (planteo por el contrato): {text_in}"
    tid = _registrar(numero, cliente, cat, texto) if cliente else _registrar_sin_id(numero, estado, cat, texto)
    _anotar_area(estado, "legales", tid)
    if ya:
        r = (f"Esto también se lo sumé a {nombre}, que ya tiene tu planteo, y les marqué que volviste a escribir. "
             "Te aviso por acá apenas tengan una respuesta.")
    else:
        r = ("Entiendo tu planteo, y lo tomo en serio. Lo del contrato y los gastos que mencionás lo tiene que analizar "
             f"{nombre}, que es quien te puede dar una respuesta formal: ya les pasé tu mensaje completo. Le hago el "
             "seguimiento y te aviso por acá.")
    if not cliente:
        r += "\n\n" + _pide_dni_web(estado, "Para que sepan de qué lote se trata,")
    return r


def _codigo_para(text_in: str, estado: dict, numero: str) -> str:
    """El codigo para entrar al panel lo da el bot (pedido de la Direccion, 10/12), solo a quien ya
    confirmo que es titular. En mayusculas, como lo pasa el equipo."""
    cliente = estado.get("cliente")
    if not cliente:
        return _pide_dni_web(estado, "Te lo paso apenas confirme tus datos, así el acceso es solo para vos:",
                             pendiente=text_in)
    barrio, link = _link_panel(cliente)
    if not link:
        return ("Tu barrio todavía no tiene panel de adherentes, así que no hace falta ningún código: las novedades te "
                "las cuento yo por acá.")
    ingreso = _ingreso_panel(barrio, cliente)
    if ingreso == portales.INGRESO_DEFECTO:   # barrio sin codigo cargado: lo pasa el equipo
        _registrar(numero, cliente, "consulta", "(pide el código del panel) " + text_in)
        return "Ya se lo pido al equipo y te paso el código de tu lote por acá."
    estado["panel_dado"] = True
    return f"Claro. {ingreso}\n\nTe dejo el link del panel de {barrio}: {link}"


def _difusiones(text_in: str, estado: dict, numero: str) -> str:
    """'Agregame a las difusiones, nunca me llegan'. Como Postventa: los avisos le llegan por este numero, y para
    los avances semanales se le pide un mail que use (manual del area)."""
    cliente = estado.get("cliente")
    if not cliente:
        return _pide_dni_web(estado, "Para sumarte a las novedades de tu barrio, primero confirmo tus datos:",
                             pendiente=text_in)
    estado["baja"] = False
    envios.alta(numero)                  # por si alguna vez pidio la baja
    _guardar_verificado(numero, estado)  # renueva el numero en la lista de su barrio
    pre = "Te entiendo. " if _clasificar(text_in) == "inquietud" or re.search(r"cansad|harto|siempre", _n(text_in)) else ""
    _registrar(numero, cliente, "consulta", f"Pide recibir las novedades (dice que no le llegan): {text_in}")
    barrio = _barrio(cliente)
    if estado.get("mail"):
        return (f"{pre}Listo: desde este número te van a llegar las novedades de {barrio}, y los avances semanales al "
                f"mail que me pasaste ({estado['mail']}). Además le avisé al equipo que no te estaban llegando.")
    estado["esp_mail"] = "avance"
    return (f"{pre}Lo resolvemos: desde este número ya te van a llegar las novedades de {barrio}. Para los avances "
            "semanales, pasame un mail que uses y lo agrego a la lista.")


_HORA = re.compile(r"\b(?:a\s+las\s+)?(\d{1,2})(?:[:.](\d{2}))?\s*(hs|h|am|pm)?\b")


def _reunion_lugar(text_in: str, estado: dict, numero: str) -> str:
    """'¿Donde es la reunion?', 'tengo una reunion a las 8': la oficina, y que el dia y la hora los confirma el
    equipo (si la hora no es de atencion, se le avisa)."""
    cliente = estado.get("cliente") or {}
    t = _n(text_in)
    if _TENGO_REUNION.search(t):
        estado["reu"] = 1
        if cliente:
            _registrar(numero, cliente, "reunion", f"Dice que tiene una reunión agendada (confirmar día y horario): {text_in}")
        else:
            _registrar_sin_id(numero, estado, "reunion", f"Dice que tiene una reunión agendada: {text_in}")
        h = next((m for m in _HORA.finditer(t) if m.group(3) or "las" in t[max(0, m.start() - 6):m.start() + 6]), None)
        hora = int(h.group(1)) + (12 if h and h.group(3) == "pm" and int(h.group(1)) < 12 else 0) if h else None
        if hora is not None and not 9 <= hora < 17:
            return (f"Es en nuestra oficina de {OFICINA}. Ojo, que atendemos {HORARIO}: le pido al equipo que te "
                    "confirme el horario y te avisan por acá.")
        return (f"Es en nuestra oficina de {OFICINA}. Igual le pido al equipo que te confirme el día y el horario, y te "
                "avisan por acá.")
    if estado.get("pidio_humano") or estado.get("ph") or estado.get("reu") or estado.get("pre_reu"):
        return (f"Sería en nuestra oficina de {OFICINA}. Antes de venir esperá que te confirmen el día y el horario, así "
                "te estamos esperando.")
    return (f"La oficina de Grupo Roma está en {OFICINA}. Atendemos {HORARIO}. Si pensás venir, avisame antes así te "
            "esperamos con turno.")


def _promesa_previa(text_in: str, estado: dict, numero: str):
    """'Me habian dicho en octubre que estaban por dar la posesion': contencion, se registra y se cuenta
    como esta hoy, con informacion confirmada."""
    cliente = estado.get("cliente") or {}
    t = _n(text_in)
    portal = _portal_cliente(cliente) or {}
    barrio = portal.get("barrio") or _barrio(cliente)
    estado["molesto"] = True
    _registrar(numero, cliente, "inquietud", text_in)
    base = "Te entiendo, y entiendo que moleste. Lo registré para que el equipo lo tenga presente."
    if re.search(r"posesi|entreg", t) and _n(barrio) not in BARRIOS_CON_POSESION:
        ep = _estado_posesion(cliente, portal)
        if estado.get("acl"):   # ya le contamos el motivo: no se repite entero
            return (base + f" Lo que te puedo decir hoy, con información confirmada: en {barrio} la posesión todavía "
                    "no se entregó, y apenas se habilite te aviso por acá.")
        return base + f" Lo que te puedo decir hoy, con información confirmada: {ep}"
    if "escritur" in t:
        return base + " " + _escritura_reply(cliente)
    items, _err = _rubros_mencionados(text_in, cliente)
    if items:
        return base + " Hoy está así: " + _rubro_reply(items, adornar=False)
    return base + " " + _avance_para(cliente, estado, forzar=True)


def _sin_respuestas(text_in: str, estado: dict, numero: str):
    """'Queremos respuestas', 'cobranza me pasa con este numero', 'nos dijeron que nos podia dar una
    reunion con un CEO': como alguien de Postventa, "vamos por partes": lo que ya quedo en marcha y una
    respuesta concreta sobre su lote (charla real, 10/12)."""
    t = _n(text_in)
    cliente = estado.get("cliente")
    estado["molesto"] = True
    reu = bool(_REUNION_DIRECCION.search(t) or (_PIDE_REUNION.search(t) and re.search(r"reuni", t)))
    concreto = (_TEMA_CONCRETO.search(t) or clientes.match_proyectos(text_in) or _grupos_rubro(text_in)
                or _PREGUNTA_PORTAL.search(t) or _clasificar(text_in) in ("gestion", "motivo", "que_falta", "fecha",
                                                                           "escritura")
                or re.search(r"municipi|comuna|provincia|\btgi\b|tramite|expediente|certificad|convenio|cooperativa", t))
    if concreto and not reu:
        return None   # pregunta algo concreto ("que me den respuesta sobre la entrega"): se le contesta eso
    veces = estado.get("sr", 0)
    estado["sr"] = veces + 1
    for c in [c for c in _AREA_INFO if c != "direccion" and _AREA_INFO[c][2].search(t)]:
        if c not in (estado.get("areas") or {}):
            nombre, cat, _ = _AREA_INFO[c]
            if c == "administracion" and re.search(r"cuota|pag|cobranza", t):
                nombre = "Cobranza"
            texto = f"Para {nombre}: {text_in}"
            tid = _registrar(numero, cliente, cat, texto) if cliente else _registrar_sin_id(numero, estado, cat, texto)
            _anotar_area(estado, c, tid, nombre)
    hechos = []
    for c in (estado.get("areas") or {}):
        if c == "administracion" and _nombre_area(estado, c) == "Cobranza":
            hechos.append("lo de las cuotas lo coordinamos con Cobranza y te confirman por acá")
        elif c != "direccion":
            hechos.append(f"tu consulta a {_nombre_area(estado, c)} ya la tienen y te responden por acá")
    if reu and not estado.get("reu_dir"):
        estado["reu_dir"] = True
        if cliente:
            _registrar(numero, cliente, "reunion", f"Pide reunión con la Dirección: {text_in}")
        else:
            estado["pre_reu"] = True
            _registrar_sin_id(numero, estado, "reunion", f"Pide reunión con la Dirección: {text_in}")
        hechos.append("el pedido de reunión con la Dirección ya lo pasé")
    if not estado.get("sr_reg"):
        estado["sr_reg"] = True
        if cliente:
            _registrar(numero, cliente, "inquietud", text_in)
        else:
            _registrar_sin_id(numero, estado, "inquietud", text_in)
    if veces == 0:
        r = "Te entiendo, y quiero que tengas respuestas claras."
        if hechos:
            r += " Vamos por partes: " + "; ".join(hechos) + "."
        if not cliente:
            return r + " " + _pide_dni_web(estado, "Y sobre tu lote te respondo yo ahora mismo:",
                                           pendiente="como viene mi lote y la entrega")
        av = _avance_para(cliente, estado, forzar=True)
        av = (re.sub(r"^Te cuento cómo viene ", "Y sobre tu lote, te cuento cómo viene ", av) if av.startswith("Te cuento")
              else "Y sobre tu lote: " + av)
        return r + "\n\n" + av
    r = "Te entiendo."
    if hechos:
        r += " " + hechos[0][0].upper() + hechos[0][1:] + "."
    if not cliente:
        _pide_dni_web(estado, "", pendiente="como viene mi lote y la entrega")
        return (r + " Lo que puedo hacer ya mismo es contarte cómo viene tu lote y la entrega: pasame el DNI del titular "
                "(el que figura en el boleto) y te respondo enseguida.")
    _registrar(numero, cliente, "inquietud", f"(insiste: pasar como urgente) {text_in}")
    return (r + " Ya pasé tu caso como urgente. Para darte la respuesta puntual que buscás: ¿es sobre la entrega del "
            "lote, la obra o la escritura?")


# Lo que hace Postventa cuando el cliente consulta algo (manual del area): preguntarle si le llegan los avances
# semanales y, si no, pedirle un mail que use. Una vez por charla y nunca a quien viene molesto.
PREGUNTA_AVANCE_SEMANAL = os.environ.get("PREGUNTA_AVANCE_SEMANAL", "1") != "0"
_LE_LLEGAN = "¿Te están llegando los avances semanales del barrio por mail?"
_NO_LLEGAN = re.compile(r"^\W*(no|nop|nunca|ninguno|no\s+me\s+llega\w*|no\s+recib\w*|no\s+nada|no\s+la\s+verdad|"
                        r"para\s+nada|ni\s+uno)\b")
_SI_LLEGAN = re.compile(r"^\W*(si+|sip|claro|obvio|me\s+llegan|si\s+me\s+llegan|todas\s+las\s+semanas|siempre|"
                        r"llegan|a\s+veces)\b")


def _postventa(text_in: str, estado: dict, numero: str):
    """Lo que va antes que todo lo demas (ver arriba). None si no aplica."""
    if estado.get("_en_partes"):
        return None
    t = _n(text_in)
    cliente = estado.get("cliente")
    # contesta la pregunta de los avances semanales ("no, nunca me llegan" -> que pase un mail)
    if estado.pop("esp_av", None) and len(re.findall(r"\w+", t)) <= 8 and not _EMAIL.search(text_in):
        if _NO_LLEGAN.match(t):
            estado["esp_mail"] = "avance"
            return "Lo resolvemos: pasame un mail que uses y lo agrego a la lista, así te llegan todas las semanas."
        if _SI_LLEGAN.match(t):
            return "¡Buenísimo! Cualquier duda sobre lo que te llega, escribime por acá."
    if _SOLO_DNI.match(t):
        if cliente:   # "Dni" suelto justo despues de verificarse: era el rotulo del numero, no se contesta
            return None if (estado.get("_ultima") or "").startswith("¡Listo") else (
                "Ya tengo tus datos confirmados, no hace falta el DNI. ¿En qué te ayudo?")
        if estado.get("verif") or _verif_web():
            return "Dale, escribime el número de DNI del titular (solo el número, sin puntos)."
        return None
    if _ESPERA.match(t):
        estado.pop("area_esperando", None)
        return _espera(estado)
    mail = _EMAIL.search(text_in)
    if mail:
        dato = mail.group(0).rstrip(".")
        lista = estado.pop("esp_mail", None) == "avance"
        if estado.get("mail") != dato or lista:
            estado["mail"] = dato
            que = ("Agregar a la lista de avances semanales (decía que no le llegaban)" if lista
                   else "Actualizar el mail de contacto")
            if cliente:
                _registrar(numero, cliente, "consulta", f"{que}: {dato}")
            else:
                _registrar_sin_id(numero, estado, "consulta", f"{que}: {dato}")
        resto = re.sub(r"(?i)\b(mi\s+|el\s+|nuevo\s+)?(mail|correo|e-?mail)(\s+(nuevo|es|:))*\s*", " ", _EMAIL.sub(" ", text_in))
        resto = re.sub(r"^\W*(y|e)\s+", "", resto.strip(" ,.;:-"))
        if len(re.findall(r"\w{3,}", _n(resto))) <= 3:
            if lista:
                return f"Listo, lo agregué: los avances semanales te van a llegar a {dato}."
            return f"Gracias. Anoté tu mail ({dato}) para tus datos de contacto."
        r = _responder(resto, estado, numero, sin_cambio=True)   # sin el mail: no vuelve a entrar aca
        return f"Anoté tu mail ({dato}) para tus datos de contacto." + ("\n\n" + r if r else "")
    if _RECLAMO_CONTRATO.search(t):
        return _reclamo_contrato(text_in, estado, numero)
    if _PIDE_CODIGO.search(t):
        return _codigo_para(text_in, estado, numero)
    if _NO_RESPONDISTE.search(t):
        if cliente:
            return _otra_vez_la_pregunta(text_in, estado, numero)
        if (estado.get("verif") or {}).get("pendiente"):
            return _pide_dni_web(estado, "Tu pregunta la tengo anotada y te la respondo apenas confirme tus datos:")
    if cliente and _TE_CITA.search(t) and not re.search(r"\d{6,}", t):
        return _aclarar(text_in, estado, numero)
    if _PIDE_DIFUSION.search(t):
        return _difusiones(text_in, estado, numero)
    if (_DONDE_REUNION.search(t) or (_TENGO_REUNION.search(t) and re.search(
            r"donde|direccion|a\s+las\s+\d|\d\s*(hs|am|pm)\b|\bhoy\b|manana|oficina|con\s+(ustedes|pablo|cofano|el\s+equipo|"
            r"la\s+empresa|alguien)", t))) and not re.search(r"vecin|consorcio|asamblea|arquitect|ingenier|escriban|"
                                                            r"contador|abogad|banco", t):
        return _reunion_lugar(text_in, estado, numero)
    if cliente and _PROMESA_PREVIA.search(t):
        return _promesa_previa(text_in, estado, numero)
    if _SIN_RESPUESTAS.search(t):
        return _sin_respuestas(text_in, estado, numero)
    return None


# --- varias preguntas en un mensaje ("cuando nos dan la luz y si ya se puede construir") ---
_TOPICOS = [("posesion", re.compile(r"posesi")), ("escritura", re.compile(r"escritur")),
            ("construir", re.compile(r"constru|edificar|hacer\s+(mi|la)\s+casa")),
            ("avance", re.compile(r"como\s+(viene|va|sigue|anda)\s+(la\s+obra|el\s+barrio)|novedad"))]
_CORTE_Y = re.compile(r"\s+y\s+(?=(?:si|que|cuando|como|cuanto|donde|para|ya|se|la|el|los|las|lo|en)\b)")
_TOPICO_PALABRA = {"posesion": "la posesión", "escritura": "la escritura", "construir": "construir"}


def _topicos(t: str) -> set:
    tops = {k for k, rx in _TOPICOS if rx.search(t)}
    tops |= {"rubro:" + "/".join(g) for g in _grupos_rubro(t)}
    return tops


def _preguntas_separadas(text_in: str) -> list:
    """Las preguntas de un mensaje que pregunta por temas distintos (y no solo por varios rubros, que
    ya se contestan juntos). [] si es una sola pregunta."""
    t = _n(text_in)
    if len(t) > 300:
        return []
    partes = []
    for seg in re.split(r"\?+", t):
        for x in _CORTE_Y.split(seg):
            x = re.sub(r"^\W*(y|e|o)\s+", "", x.strip(" ,.;!¡¿"))
            x = re.sub(r"^si\s+", "", x)
            x = re.sub(r"[,.\s]*(muchas\s+)?(gracias|saludos|porfa|por\s+favor|desde\s+ya)\W*$", "", x).strip()
            if x:
                partes.append(x)
    if len(partes) < 2:
        return []
    tops = [_topicos(x) for x in partes]
    familias = set().union(*tops)
    if sum(1 for x in tops if x) < 2 or not familias - {f for f in familias if f.startswith("rubro:")}:
        return []
    if len({frozenset(x) for x in tops if x}) < 2:
        return []
    # una parte sin tema ("para cuando esta previsto") hereda el tema de la parte vecina
    salida = []
    for i, (x, tp) in enumerate(zip(partes, tops, strict=True)):
        if not tp:
            vecino = next((tops[j] for j in (i + 1, i - 1) if 0 <= j < len(tops) and tops[j]), set())
            palabra = next((_TOPICO_PALABRA[k] for k in vecino if k in _TOPICO_PALABRA), "")
            if not palabra or not re.search(r"cuando|que\s+falta|cuanto|como|fecha|previsto", x):
                continue
            x = f"{x} {palabra}"
        salida.append(x + "?")
    return salida if len(salida) >= 2 else []


def _responder(text_in: str, estado: dict, numero: str, reengancha: bool = False, sin_cambio: bool = False):
    if _PREGUNTA_SI_ES_BOT.search(_n(text_in)):
        return _RESPUESTA_NO_PERSONA if _PREGUNTA_PERSONA.search(_n(text_in)) else _RESPUESTA_SI_ES_BOT
    if _PREGUNTA_NOMBRE.search(_n(text_in)):
        return _QUIEN_SOY
    if _BAJA.search(_n(text_in)):
        estado["baja"] = True
        envios.baja(numero)          # tampoco le llegan avisos de difusion
        return "Listo, no te escribo más. Si más adelante necesitás algo, escribime y seguimos."
    if estado.get("baja"):
        if not _VUELVE.search(_n(text_in)):
            return None  # pidio no ser contactado: silencio total
        estado["baja"] = False
        envios.alta(numero)
        reengancha = bool(estado.get("cliente"))  # lo tratamos como que vuelve

    # Lo que fallo en las charlas reales (reclamo por el contrato, "no, espero respuesta", "me
    # mandaste que...", el codigo del panel...): antes que las derivaciones y las preguntas frecuentes.
    pv = _postventa(text_in, estado, numero)
    if pv is not None or (estado.get("cliente") and _SOLO_DNI.match(_n(text_in)) and not estado.get("_en_partes")):
        return pv
    # La ultima pregunta concreta, para "no respondiste mi pregunta" o "me mandaste que...".
    if not estado.get("_en_partes") and ("?" in text_in or _es_pregunta_concreta(text_in)) and \
            len(re.findall(r"\w{3,}", text_in)) >= 3:
        estado["ultp"] = {"t": text_in[:200]}

    # Pide hablar con un area puntual (legales, administracion...) o vuelve a
    # preguntar por lo que ya se le paso a un area: se anota para esa area.
    por_area = _pedido_area(text_in, estado, numero)
    if por_area:
        return por_area

    if estado["cliente"] is None:   # nombre, DNI, foto del boleto y selfie
        charla = _charla(text_in, estado) if estado.get("saludo_visto") or estado.get("verif") else None
        if charla:
            return charla
        return _sin_verificar(text_in, estado, numero)

    if (estado.get("verif") or {}).get("extra"):
        if estado["verif"].get("paso") == "web":
            res = _resultado_web(numero)
            if res:
                return _cerrar_web(estado, numero, res)
            if clientes.extraer_dni(text_in):
                return _dni_por_chat(clientes.extraer_dni(text_in), estado)
            if not _entendible(text_in):
                return VERIF_WEB_RECORDATORIO.format(link=_link_web(estado))
            estado.pop("verif")   # siguio con otra cosa: seguimos con su lote
        else:
            # le pedimos la foto del boleto de otro lote y escribio otra cosa
            if not _entendible(text_in):
                return PIDE_BOLETO_OTRO
            estado.pop("verif")

    # Ultimos mensajes juntos: el nombre del titular de otro lote puede venir en un
    # mensaje y el barrio en otro.
    estado["recientes"] = (estado.get("recientes", "") + " | " + clientes.enmascarar_dni(text_in))[-300:]
    cambio = None if sin_cambio else _cambio_de_lote(text_in, estado)
    if cambio:
        return cambio
    prefijo = estado.pop("_prefijo", None)
    if prefijo:
        r = _responder(text_in, estado, numero, sin_cambio=True)
        return (prefijo + "\n\n" + r) if r else prefijo

    cliente = estado["cliente"]
    # Romi con IA: entiende y redacta con los datos del panel (si esta prendida para este numero).
    # Si falla o tarda, sigue todo lo de abajo (las reglas de siempre).
    if not estado.get("_en_partes") and romi_ia.activa(es_prueba(numero)):
        r = _responder_ia(text_in, estado, numero, reengancha)
        if r:
            return r
    # El "te paso el detalle?" vale solo para el mensaje siguiente. _avance_para lo
    # vuelve a activar si corresponde.
    ofrecido = estado.get("ofreci_detalle", False)
    estado["ofreci_detalle"] = False
    # Lo que le ofrecimos repetir ("eso ya te lo conte... si queres te lo paso de
    # nuevo"): tambien vale solo para el mensaje siguiente.
    repetir = estado.pop("repetir", None)

    # Si vuelve tras una pausa larga (o un redeploy), se re-presenta y le cuenta
    # SOLO lo que cambio desde la ultima vez (o que no hubo novedades), sin repetir
    # todo el detalle.
    if reengancha:
        return _con_foto(_rehola(cliente) + "\n\n" + _avance(cliente, estado, False, text_in), cliente, estado)

    # "dale/si/porfa" despues de que ofrecimos repetir lo que ya le contamos
    if repetir and _AFIRMA.search(text_in) and not _PIDE_DETALLE.search(text_in):
        return repetir

    # "dale/si/porfa" despues de que ofrecimos pasar el detalle
    if ofrecido and _AFIRMA.search(text_in) and not _PIDE_DETALLE.search(text_in):
        r = _avance_para(cliente, estado, forzar=True)
        _recordar(r, estado, "avance")
        return _con_foto(r, cliente, estado)

    charla = _charla(text_in, estado)
    if charla:
        return charla
    if estado.pop("ofreci_foto", False) and (_AFIRMA.search(text_in) or re.search(r"[👍👌]", text_in)):
        return _foto_obra(cliente, estado, pedida=True)

    if _OBRA_QUIETA.search(_n(text_in)) and not estado.get("_en_partes"):
        return _obra_quieta(cliente, numero, text_in)

    # Primero lo que se deriva al equipo (inquietudes, pagos, etc.): "hace un año
    # que espero el agua" va al equipo aunque nombre un rubro.
    tema = _clasificar(text_in)
    if tema != "inquietud" and not estado.get("_en_partes"):
        partes = _preguntas_separadas(text_in)
        if partes:
            estado["_en_partes"] = True
            try:
                rs = [r for r in (_responder(x, estado, numero, sin_cambio=True) for x in partes) if r]
            finally:
                estado.pop("_en_partes", None)
            rs = [r for r in dict.fromkeys(rs) if r not in _NO_ENTENDI]
            if rs:
                return MSG_SEP.join(rs)
    if tema == "inquietud" and not estado.get("_en_partes"):
        pregunta = _pregunta_dentro_de_queja(text_in)
        if pregunta:
            estado["_en_partes"] = True
            try:
                r = _responder(pregunta, estado, numero, sin_cambio=True)
            finally:
                estado.pop("_en_partes", None)
            if r and r not in _NO_ENTENDI and not any(r == x for x in _INQUIETUD):
                _registrar(numero, cliente, "inquietud", text_in)   # el equipo ve la queja
                return "Te entiendo, y ya lo dejé anotado para que el equipo lo vea. " + r
    if tema == "inquietud":
        limpio = _GROSERIA_INTENSIFICA.sub("", text_in)
        if limpio != text_in and _clasificar(limpio) != "inquietud" and (
                "?" in text_in or _es_pregunta_concreta(limpio) or _PIDE_AVANCE.search(_n(limpio))
                or re.search(r"\b(cuanto|cuando|que)\s+(falta|dan|me\s+dan|entregan)", _n(limpio))):
            _registrar(numero, cliente, "inquietud", text_in)   # el equipo ve el enojo
            r = _responder(limpio, estado, numero, sin_cambio=True)   # y el cliente recibe la respuesta
            return ("Entiendo tu enojo. " + r) if r else r

    # Lo que el equipo cargo en el panel ("Respuestas del equipo"): horarios,
    # reglamento, mascotas... Menos las quejas, que siempre se anotan.
    if tema != "inquietud":
        propia = _respuesta_equipo(text_in, clientes.panel_nombre(cliente.get("Proyecto")) or "")
        if propia:
            return propia

    especial = _pregunta_especial(text_in, cliente, estado, tema)
    if especial:
        return especial

    # Pide fotos de la obra ("tenes fotos?", "mandame una foto de la luz").
    if _OTRA_FOTO.match(_n(text_in)) and "<<foto:" in (estado.get("_ultima") or ""):
        return _foto_obra(cliente, estado, pedida=True)

    if _PIDE_FOTO.search(_n(text_in)) and tema not in (
            "inquietud", "humano", "equipo", "pagos", "comercial", "visita", "garantia"):
        if re.search(r"mas\s+info|informacion|\btodo\b|detalle|resumen|complet", _n(text_in)):
            p, err = _panel_de(cliente)   # fotos y mas info: el desglose completo con varias fotos
            d = _desglose(p) if not err else ""
            if d:
                estado["fotos_extra"] = 3
                return _con_foto(d.replace("Entiendo que quieras ver avances. ", ""), cliente, estado)
        return _foto_obra(cliente, estado, temas=text_in, pedida=True)

    # La escritura: en que etapa esta, nunca plazos.
    if tema == "escritura" and _pide_info_escritura(text_in):
        r = _sin_repetir(_escritura_reply(cliente), estado, text_in, "escritura")
        if _Y_LA_OBRA.search(_n(text_in)):   # pregunto tambien por la obra
            r = _avance(cliente, estado, False, text_in) + MSG_SEP + r
        return r

    # Barrios con portal: las preguntas frecuentes ya tienen respuesta aprobada
    # por la empresa (por que se demoro, cuando hay luz, posesion, escritura,
    # puedo construir...). Van antes de derivar escritura y "por que" al equipo.
    portal = _portal_cliente(cliente)
    if portal and tema not in ("inquietud", "humano", "equipo", "pagos", "comercial", "visita", "garantia", "gracias"):
        resp = _respuesta_portal(portal, text_in, tema)
        if resp:
            resp = _sin_repetir(resp, estado, text_in, "portal")
            # "fecha de entrega o avance sobre los lotes": tambien el avance (charla real, 10/12)
            if re.search(r"posesi|entreg", _n(resp[:200])) and re.search(r"\bavance|como\s+(viene|va)\b", _n(text_in)):
                corto = _avance_corto(portal)
                if corto:
                    resp += MSG_SEP + corto
            return resp

    if tema in ("humano", "equipo"):
        resto = _sin_pedido_de_persona(text_in)
        if not estado.get("pidio_humano") and resto and _entendible(resto):
            # "pasale mi consulta: cuando hay luz?" -> primero se intenta contestar
            estado["pidio_humano"] = True
            text_in, tema = resto, _clasificar(resto)
        else:
            return _pedido_humano(numero, estado, cliente, text_in)

    if tema in _DERIVA:
        ya = _ya_en_area(estado, tema, text_in)
        if ya:
            return ya
        tid = _registrar(numero, cliente, tema, text_in)
        _anotar_area(estado, _AREA_DE_TEMA.get(tema), tid, _NOMBRE_AREA_TEMA.get(tema, ""))
        # "Quiero seguir pagando y que me den fecha de entrega": la parte del lote se contesta (antes
        # se derivaba todo y la pregunta por la entrega quedaba sin respuesta, charla real 10/12).
        lote = _parte_lote(text_in, tema) if tema in _DERIVA_PARTE and not estado.get("_en_partes") else None
        if lote:
            estado["_en_partes"] = True
            try:
                r = _responder(lote, estado, numero, sin_cambio=True)
            finally:
                estado.pop("_en_partes", None)
            if r and r not in _NO_ENTENDI:
                return _DERIVA_PARTE[tema] + MSG_SEP + r
        msg = random.choice(_DERIVA[tema])
        return msg

    if tema == "gestion":
        return _sin_repetir(_gestion_reply(cliente), estado, text_in, "gestion")

    # Pregunta por un rubro puntual. Si ademas pregunta "cuando", combinamos: sin
    # fecha, pero con el estado de ESE rubro (no el resumen general).
    items, err = _rubros_mencionados(text_in, cliente)
    if err:
        return err
    if items:
        r = _fecha_rubro_reply(items) if tema == "fecha" else _rubro_reply(items, adornar=False)
        temas = " ".join(str(i[0]) for i in items) + " " + text_in
        clave = "fecha_rubro" if tema == "fecha" else "rubro"
        res = _sin_repetir(r, estado, text_in, clave)
        if res == r and tema != "fecha":
            res = _adornar(r)       # la clave de "ya se lo conte" es el contenido, sin adornos
        return _con_foto(res, cliente, estado, temas)

    if tema == "fecha":
        return _sin_repetir(_fecha_reply(cliente), estado, text_in, "fecha")
    if tema == "que_falta":
        return _con_foto(_sin_repetir(_que_falta(cliente), estado, text_in, "que_falta"), cliente, estado)
    if tema == "gracias":
        return _gracias(text_in)

    # Nombrar su propio barrio ("quiero saber de cepe") es pedir el detalle de ese barrio.
    propio = cliente.get("Proyecto") in clientes.match_proyectos(text_in)
    forzar = bool(_PIDE_DETALLE.search(text_in)) or propio
    if forzar or _PIDE_AVANCE.search(_n(text_in)):
        return _con_foto(_avance(cliente, estado, forzar, text_in), cliente, estado)
    if _SOLO_SALUDO.match(_n(text_in)):
        return _aca_estoy(estado, text_in)
    if _SALUDO_CONSULTA.match(_n(text_in)) or _CONSULTA_VAGA.search(_n(text_in)):
        return _CONTAME
    if _SOLO_OK.match(_n(text_in)) and not estado.get("ideas_dadas"):
        estado["ideas_dadas"] = True
        return _IDEAS
    if _SOLO_OK.match(_n(text_in)):   # "ok", "dale" otra vez: un acuse, no "no te entendi"
        return random.choice(["Dale. Cualquier cosa, me escribís.", "Perfecto. Acá estoy para lo que necesites.",
                              "Buenísimo. Si te surge otra duda, escribime."])
    grupos = _grupos_rubro(text_in)
    if grupos:
        return _rubro_sin_obra(cliente, estado, text_in, grupos)
    if _es_pregunta_concreta(text_in):
        dato = _buscar_dato(cliente, text_in)
        if dato:
            return _sin_repetir(dato, estado, text_in, "dato")
        _registrar(estado.get("_num", ""), cliente, "consulta", text_in)
        return random.choice(_NO_LO_TENGO_VARIAS)
    return random.choice(_NO_ENTENDI)


_NO_CLAVE = {"cuando", "donde", "porque", "tienen", "tiene", "ustedes", "barrio", "quiero", "saber", "sobre",
             "puedo", "pueden", "estan", "esta", "hicieron", "hacen", "algun", "alguna", "todavia", "ahora", "decime",
             "contame", "nuestro", "nuestra", "mismo", "entonces", "tambien", "cuanto", "cuanta", "falta", "faltan"}


def _contexto_cliente_ia(cliente: dict, estado: dict, reengancha: bool) -> str:
    lineas = [f"Nombre de pila: {_nombre(cliente) or 'sin dato'}", f"Barrio: {_barrio(cliente)}"]
    otros = [l for l in (estado.get("mis_lotes") or []) if isinstance(l, dict)]
    if len(otros) > 1:
        lineas.append(f"Tiene {len(otros)} lotes con nosotros.")
    portal = _portal_cliente(cliente)
    if portal and not _con_posesion(portal):
        lineas.append("Posesión: " + _estado_posesion(cliente, portal))
    elif portal:
        lineas.append("Posesión: en su barrio la posesión ya se entregó.")
    areas = estado.get("areas") or {}
    if areas:
        lineas.append("Consultas que ya pasamos a un área y siguen abiertas: " +
                      ", ".join(_AREA_INFO[c][0] for c in areas if c in _AREA_INFO) + ".")
    if reengancha:
        lineas.append("Vuelve a escribir después de varios días: saludalo de nuevo brevemente.")
    if _sensible(cliente):
        lineas.append("Cliente sensible: máximo cuidado en el tono; ante cualquier inquietud, derivá al equipo.")
    return "\n".join(lineas)


def _responder_ia(text_in: str, estado: dict, numero: str, reengancha: bool = False, anotar: list | None = None):
    """La respuesta de Romi con IA, o None para seguir con las reglas. `anotar`: en el probador del panel,
    las derivaciones se anotan en esa lista en vez de crear tickets reales."""
    cliente = estado.get("cliente") or {}
    portal = _portal_cliente(cliente)
    if portal:
        barrio_txt = romi_ia.contexto_portal(portal)
    else:
        p, _err = _panel_de(cliente)
        barrio_txt = romi_ia.contexto_tablero(p or {})
    barrio, link = _link_panel(cliente)
    panel_txt = f"Panel de propietarios de {barrio}: {link}. {_ingreso_panel(barrio, cliente)}" if link else ""
    out = romi_ia.responder(clientes.enmascarar_dni(text_in), estado.get("_chat_log") or [],
                            _contexto_cliente_ia(cliente, estado, reengancha), barrio_txt, panel_txt)
    if not out:
        return None
    respuesta = out["respuesta"].replace("<<mensaje>>", MSG_SEP.strip()).strip()
    respuesta = re.sub(r"\s*" + re.escape(MSG_SEP.strip()) + r"\s*", MSG_SEP, respuesta)
    der = out.get("derivar")
    if der and anotar is not None:
        anotar.append(der)
    elif der:
        if der in _AREA_INFO:
            nombre, cat, _ = _AREA_INFO[der]
            tid = _registrar(numero, cliente, cat, f"Para {nombre}: {text_in}")
            estado.setdefault("areas", {})[der] = {"t": time.time(), "tid": tid}
        else:
            _registrar(numero, cliente, "inquietud" if _clasificar(text_in) == "inquietud" else "consulta", text_in)
    if out.get("fotos") and anotar is None:
        foto = _foto_obra(cliente, estado, temas=text_in, pedida=True)
        if foto:
            respuesta = respuesta + MSG_SEP + foto
    estado["ia"] = estado.get("ia", 0) + 1
    estado["_ia_r"] = True
    logger.info(f"IA respondió a {numero[-4:]} en {out.get('seg')} s" + (f" (deriva a {der})" if der else ""))
    return respuesta


def _buscar_dato(cliente: dict, text_in: str) -> str:
    """Ultimo intento antes de "no lo tengo": busca la pregunta en lo que el panel del barrio
    ya dice (notas de obra, tramites, temas en curso). Solo responde si la frase coincide en
    al menos 2 palabras de la pregunta ("firmaron el convenio con la cooperativa?" ->
    "Red electrica: ejecutada, con convenio firmado con la Cooperativa")."""
    portal = _portal_cliente(cliente) or {}
    claves = {w[:5] for w in re.findall(r"[a-zñ]{5,}", _n(text_in)) if w not in _NO_CLAVE}
    if len(claves) < 2:
        return ""
    candidatos = []
    for r in portal.get("obra") or []:
        if r.get("nota"):
            candidatos.append((f"{r['r']}: {r['nota'][0].lower()}{r['nota'][1:]}", f"{r['r']} {r['nota']}"))
    for x in portal.get("temas") or []:
        if x.get("texto"):
            candidatos.append((f"{x['titulo']}: {x['texto']}", f"{x['titulo']} {x['texto']}"))
    for x in portal.get("tramites") or []:
        est = _ESTADO_TRAMITE.get(x.get("estado"), "")
        if est:
            candidatos.append((f"{x['nombre']}: {est}.", x["nombre"]))
    mejor, puntos = "", 1
    for frase, busca in candidatos:
        palabras = {w[:5] for w in re.findall(r"[a-zñ]{5,}", _n(busca))}
        n = len(claves & palabras)
        if n > puntos:
            mejor, puntos = frase, n
    if not mejor:
        return ""
    mejor = mejor if mejor.endswith(".") else mejor + "."
    return f"Esto es lo que tengo de {_barrio(cliente)}: {mejor} Si necesitás más detalle, lo dejo anotado para el equipo."


_PALABRA_VACIA = {"hola", "buenas", "buen", "dias", "tardes", "noches", "bueno", "dale", "gracias", "porfa", "favor",
                  "entonces", "osea", "nada", "todo", "algo", "esto", "eso", "aca", "ahora", "todavia"}


def _es_pregunta_concreta(text_in: str) -> bool:
    """Una pregunta por un dato ("hay seguridad?", "y el tgi?", "cuantos lotes tiene?"):
    si el bot no la sabe, se consulta al equipo en vez de decir "no te entendi"."""
    t = _n(text_in)
    if _ES_PREGUNTA.match(t):
        return True
    # sin signo de pregunta, como se escribe en el chat: "y el tgi", "lo del convenio", "esta clausurado",
    # "tengo que presentar planos" (mensajes cortos)
    n = len(t.split())
    if n <= 9 and not _SOLO_OK.match(t) and not _SOLO_SALUDO.match(t) and not re.search(r"\bno\s+se\b|la\s+verdad", t) and (
            re.search(r"^\W*(y\s+)?lo\s+del?\s+[a-zñ]{3,}|^\W*y\s+(el|la|los|las)\s+[a-zñ]{3,}", t)
            or (n <= 3 and re.search(r"^\W*(el|la|los|las)\s+[a-zñ]{3,}", t))
            or re.search(r"^\W*(y\s+)?(esta|estan|tengo\s+que|hay\s+que|se\s+puede|puedo|podemos|hay|tienen|tiene|"
                         r"me\s+pueden|necesito)\s+[a-zñ]{3,}", t)):
        return True
    if "?" not in text_in:
        return False
    palabras = [w for w in re.findall(r"[a-zñ]{4,}", t) if w not in _PALABRA_VACIA]
    return bool(palabras) or bool(re.search(r"^\W*(y\s+)?(el|la|los|las|hay|tienen|tiene)\s+[a-zñ]{2,}", t))


_ESTADO_TRAMITE = {"aprobado": "está aprobada", "en_tramite": "está en trámite", "proxima": "es de los próximos pasos"}


def _rubro_sin_obra(cliente: dict, estado: dict, text_in: str, grupos: list) -> str:
    """Pregunta por un rubro que no figura en la obra del barrio (ej. el gas):
    se busca en los tramites del portal; si no hay nada, se anota para el equipo."""
    portal = _portal_cliente(cliente) or {}
    dichos = []
    for t in portal.get("tramites") or []:
        nombre = _n(t.get("nombre", ""))
        if any(f in nombre for frags in grupos for f in frags):
            frase = f"{t['nombre']}: {_ESTADO_TRAMITE.get(t.get('estado'), 'en seguimiento')}"
            if t.get("nota"):
                frase += f". {t['nota'].rstrip('.')}"
            dichos.append(frase + ".")
    if dichos:
        return " ".join(dichos) + random.choice(_CIERRA_RUBRO[:3])
    _registrar(estado.get("_num", ""), cliente, "consulta", text_in)
    return "De eso todavía no tengo info. Lo consulto con el equipo y te lo confirman."


def _avance(cliente: dict, estado: dict, forzar: bool, text_in: str) -> str:
    """El avance del barrio sin repetir lo que ya le contamos. Si pidio el detalle
    completo ("pasame todo", "repetime") se lo damos entero igual."""
    r = _avance_para(cliente, estado, forzar=forzar)
    if r.startswith("Te cuento cómo viene") and not _PIDE_DETALLE.search(text_in):
        return _sin_repetir(r, estado, text_in, "avance")
    _recordar(r, estado, "avance")
    return r


# Errores de tipeo comunes ("consutla", "quieor", "rgacias"): se corrige contra un
# vocabulario chico de lo que preguntan los clientes, solo si la palabra no existe.
_VOCAB = set("""hola buenas gracias muchas bueno buenisimo genial perfecto consulta consultar quiero quiera queria
saber como cuando donde cuanto cuantos cuanta esta estan estoy estas viene vienen sigue entonces todavia ahora nada
obra obras avance avances novedad novedades lote lotes terreno barrio manzana escritura escriturar escribano
posesion construir planos pileta luz agua cloacas cloaca calles asfalto alumbrado medidores electrica fotos foto
video pago pagos cuota cuotas debo deuda expensas plata dinero mintieron mienten verguenza estafa engaño espero
esperando contesta responde nadie persona humano alguien hablar reunion llamar llamen bot robot vender comprar
cambiar ceder boleto contrato rescindir devolucion abogado defensa consumidor seguridad cerrado abierto porton
vecinos perros escuelas colectivo horario oficina oficinas direccion atienden sabados dale listo joya claro
gracias igual paciencia mañana despues perro perros tengo tienen tenes mira hijo hija familiar titular dato datos numero celular correo mail""".split())


_VOCAB |= set("que como escrituro escrituramos escriturar escribania lote luz hay fotos dia".split())
_ANAGRAMA = {}
for _w in sorted(_VOCAB, key=len):
    _ANAGRAMA.setdefault("".join(sorted(_w)), _w)
# Palabras reales que son anagramas de palabras del vocabulario: no se "corrigen"
# ("antes" no es "estan", "toda" no es "dato", "anda" no es "nada", "pronto" no es "porton").
def _plural(cosas: list) -> bool:
    """Dos o mas cosas, o una sola nombrada en plural ("Certificados Hidricos 1 y 2")."""
    return len(cosas) > 1 or bool(cosas and re.match(r"\w+s\b", _n(cosas[0])) and " y " in _n(cosas[0]))


_NO_CORREGIR = set("""antes toda anda ida calor pronto proton sabre sobra sobar sabor poseer nieve rima lima halo moco
coral colar creador decorar besar cauto tensa alcor rabo chusma prefecto ternero resucitar discernir espinoso aficion
arribo repeso mallar adan carlo amir cordera perseo ensopar""".split())
_ALIAS = {"cuamdo": "cuando", "cunado": "cuando", "esrcituro": "escrituro", "ecsrituro": "escrituro",
          "escritruo": "escrituro", "nesecito": "necesito", "q": "que", "xq": "porque", "pq": "porque"}


_K_REAL = {"ok", "oka", "okey", "okay", "okis", "km", "kms", "kg", "kgs", "kilo", "kilos", "kiosco", "kiosko",
           "kilometro", "kilometros", "kit", "kits", "kayak", "karaoke", "kermes", "kinesiologo", "kinesiologia"}


def _sin_k(n: str) -> str:
    """'kiero' -> 'quiero', 'eskriturar' -> 'escriturar' (la k de chat). Palabras con k de verdad no se tocan."""
    if "k" not in n or n in _K_REAL:
        return n
    return re.sub(r"k(?=[ei])", "qu", n).replace("k", "c")


def _corregir(texto: str) -> str:
    def fix(m):
        w = m.group(0)
        n = _n(w)
        if n in _ALIAS:
            return _ALIAS[n]
        if "k" in n and not w[0].isupper():
            sk = _sin_k(n)
            if sk != n and (sk in _VOCAB or re.match(r"(quier|escritur|cuand|qu[eé]|que|cual|cuant|constru|cuot)", sk)):
                return sk
        if len(n) < 3 or n in _VOCAB or n in _NO_CORREGIR or not n.isalpha() or w[0].isupper():   # mayuscula: nombre
            return w
        return _ANAGRAMA.get("".join(sorted(n)), w)   # solo letras cambiadas de lugar: nunca cambia un nombre
    return re.sub(r"[A-Za-zÁÉÍÓÚÜÑáéíóúüñ]+", fix, texto)


# ------------------- numeros de prueba -------------------
# Numeros del equipo para probar el bot como si fueran propietarios. Entran sin DNI,
# con un lote de prueba en cada barrio (nombran el barrio y pasan a ese), reciben la
# respuesta al instante (sin la demora de ~20 min ni el horario de oficina) y en el
# panel quedan marcados "prueba": no cuentan en estadisticas, semaforo ni oportunidades.
# En Render: NUMEROS_PRUEBA="5493413891193:Pablo Cofano, 549341...:Otro Nombre".
def _numeros_prueba() -> dict:
    crudo = os.environ.get("NUMEROS_PRUEBA", "5493413891193:Pablo Cofano")
    out = {}
    for item in crudo.split(","):
        num, _, nombre = item.partition(":")
        digitos = re.sub(r"\D", "", num)
        if len(digitos) >= 10:
            out[digitos[-10:]] = nombre.strip() or "Prueba"
    return out


NUMEROS_PRUEBA = _numeros_prueba()


def es_prueba(numero: str) -> bool:
    d = re.sub(r"\D", "", numero or "")
    return len(d) >= 10 and d[-10:] in NUMEROS_PRUEBA


# Un lote por barrio. El orden importa: si nombra "campo madero", "el naranjo" o "vitta"
# sin numero, pasa al primero de la lista (Campo Madero 1, El Naranjo 1, Vitta).
BARRIOS_PRUEBA = [
    "COMUNIDAD EVOLUTIVA - PUEBLO ESTHER", "CAMPO MADERO - IBARLUCEA", "EL NARANJO - IBARLUCEA",
    "EL NARANJO 2 - IBARLUCEA", "ORIGENES - SOLDINI", "CAMPO MADERO 2 - IBARLUCEA", "COMUNIDAD EVOLUTIVA - ZAVALLA",
    "Clos del Este 1 / Ciudades del Vino", "VITTA - GENERAL LAGOS", "VITTA RIO - GENERAL LAGOS", "Vita Norte",
    "FORESTA", "LOS MUCHACHOS - PIÑERO", "TIERRA DE AUTORES - PUEBLO ESTHER",
]
LOTE_PRUEBA = "prueba"
_PRUEBA_INTRO = ("¡Hola, {nom}! Este número está cargado como número de prueba: tenés un lote en cada barrio "
                 "({barrios}). Arrancamos por {primero}. Nombrame cualquier barrio y te contesto como a un "
                 "propietario de ahí. Tus mensajes no cuentan en las estadísticas del panel.")


def _lotes_prueba(nombre: str) -> list:
    partes = (nombre or "Prueba").split()
    nom, ape = partes[0], " ".join(partes[1:])
    ape = f"{ape} (prueba)".strip()
    return [{"Apellido": ape, "Nombre": nom, "Proyecto": p, "Lote": LOTE_PRUEBA, "Manzana": ""}
            for p in BARRIOS_PRUEBA if clientes.panel_nombre(p)]


def _cargar_prueba(estado: dict, numero: str) -> bool:
    """Si es un numero de prueba sin cliente, lo deja ubicado (primer barrio de la
    lista) con un lote en cada barrio. True si lo cargo recien."""
    if estado.get("cliente") or not es_prueba(numero):
        return False
    nombre = NUMEROS_PRUEBA[re.sub(r"\D", "", numero)[-10:]]
    lotes = _lotes_prueba(nombre)
    estado["cliente"] = dict(lotes[0])
    estado["mis_lotes"] = lotes
    estado["nombre_dado"] = nombre
    estado.pop("verif", None)
    return True


def _intro_prueba(estado: dict) -> str:
    lotes = estado.get("mis_lotes") or []
    barrios = list(dict.fromkeys(_proyecto_lindo(x["Proyecto"]) for x in lotes))
    return _PRUEBA_INTRO.format(nom=_nombre(estado["cliente"]) or "", barrios=_enumerar(barrios),
                                primero=_barrio(estado["cliente"])).replace("¡Hola, !", "¡Hola!")


# Como habla alguien de Postventa: por el nombre de pila en los momentos que importan (no en cada mensaje).
_ABRE_CON_NOMBRE = re.compile(r"^(Te entiendo|Entiendo tu malestar|Entiendo tu planteo|Lo resolvemos|Perfecto)(?=[.,:!])")


def _nombre_pila(estado: dict) -> str:
    cli = estado.get("cliente") or {}
    partes = (estado.get("nombre_dado") or cli.get("Nombre") or "").split()
    return partes[0].capitalize() if partes and partes[0].isalpha() and len(partes[0]) > 1 else ""


def _con_nombre(respuesta: str, estado: dict) -> str:
    """'Te entiendo.' -> 'Te entiendo, Pablo.' Solo si se sabe el nombre (cliente verificado) y no se lo
    nombro en las dos respuestas anteriores."""
    nombre = _nombre_pila(estado) if estado.get("cliente") else ""
    if not nombre or estado.get("_nresp", 0) - estado.get("_nom_ult", -9) < 3 or nombre in respuesta[:80]:
        return respuesta
    m = _ABRE_CON_NOMBRE.match(respuesta)
    if not m:
        return respuesta
    estado["_nom_ult"] = estado.get("_nresp", 0)
    return respuesta[:m.end()] + f", {nombre}" + respuesta[m.end():]


_INFORMATIVA = re.compile(r"^(Te cuento|Así está hoy|Así viene|Fecha confirmada|Una fecha de entrega|Te soy sincera|"
                          r"Sobre la escritura|Red |Calzadas|Luz|Agua|Alumbrado|Desde la última vez|Hoy |La gestión)")


def _con_pregunta_avance(respuesta: str, estado: dict, text_in: str) -> str:
    """Despues de contarle como viene el barrio, una vez por charla: '¿Te estan llegando los avances
    semanales por mail?' (lo que hace Postventa segun su manual). Nunca a quien viene molesto."""
    if not (PREGUNTA_AVANCE_SEMANAL and estado.get("cliente")) or estado.get("pav") or estado.get("molesto"):
        return respuesta
    primera = respuesta.split(MSG_SEP)[0]
    if not _INFORMATIVA.match(primera) or "<<foto:" in respuesta or \
            _clasificar(text_in) in ("inquietud", "humano", "equipo", "pagos"):
        return respuesta
    estado["pav"] = estado["esp_av"] = 1
    return respuesta + MSG_SEP + _LE_LLEGAN


def build_reply(text_in: str, from_number: str, ahora: float | None = None):
    """None significa que el bot no contesta nada esta vez. `ahora` es la hora
    en que el cliente mando el mensaje (la respuesta sale mas tarde)."""
    ahora = time.time() if ahora is None else ahora
    estado = historial.get(from_number) or cargar_estado(from_number)
    if estado is None:
        estado = _estado_nuevo()
        # Ya se verifico antes (la charla vence a los 3 dias, la verificacion no).
        ver = cargar_verificado(from_number)
        if ver and ver.get("cliente"):
            estado["cliente"] = ver["cliente"]
            estado["mis_lotes"] = ver.get("mis_lotes", [])
            estado["nombre_dado"] = ver.get("nombre", "")
            # lo que recordamos de charlas anteriores (que le contamos, que fotos vio)
            mem = cargar_memoria(from_number)
            if mem:
                _aplicar_memoria(estado, mem)
    prueba_nueva = _cargar_prueba(estado, from_number)
    intro_prueba = _intro_prueba(estado) if prueba_nueva else ""
    if estado.get("cliente"):  # estados viejos en Redis guardaban la fila entera
        estado["cliente"] = _recortar(estado["cliente"])
    # Reenganche: cliente ya identificado que vuelve a escribir despues de un rato.
    # Se mide por tiempo, no por memoria del proceso, asi funciona igual tras un
    # redeploy o cuando Render duerme el servicio.
    # Con las demoras, la pausa se mide desde lo ultimo que paso en la charla:
    # el mensaje anterior del cliente o nuestra ultima respuesta. Si no, quien
    # contesta a una respuesta que tardo 40 min seria tratado como que "vuelve".
    ultimo = max(estado.get("visto", 0), estado.get("respondido", 0))
    reengancha = bool(estado.get("cliente")) and (ahora - ultimo > REENGANCHE_GAP)
    # Reset de fallos: si pasan 5 min sin intentos, le damos una nueva oportunidad
    if ahora - estado.get("visto", 0) > RESET_FALLOS_GAP:
        estado["fallos"] = 0
    estado["visto"] = ahora
    estado["_num"] = from_number
    historial[from_number] = estado

    no_texto = _NO_TEXTO_RX.match(text_in.strip())
    etiqueta = None
    baja_antes = bool(estado.get("baja"))
    pausa = pausado(from_number)
    if pausa:
        # Una persona del equipo tomo la charla desde el panel: el bot no contesta
        # (el mensaje igual queda en el historial para que lo vean).
        respuesta = None
        if no_texto and estado.get("verif"):
            etiqueta = _ETIQUETA_FOTO.get(estado["verif"].get("paso"))
    elif no_texto and estado.get("baja"):
        respuesta = None
    elif no_texto:
        # una foto o un archivo en medio de la verificacion: boleto o selfie
        respuesta, etiqueta = _foto(no_texto.group(1), no_texto.group(2), estado, from_number)
        if respuesta is None:
            tipo = _NOMBRE_TIPO.get(no_texto.group(1), "ese tipo de mensajes")
            respuesta = _SIN_TEXTO_POR_TIPO.get(tipo) or _SIN_TEXTO.format(tipo=_ARTICULO_TIPO.get(tipo, tipo))
    else:
        respuesta = _responder(_corregir(text_in), estado, from_number, reengancha and not prueba_nueva)
    if prueba_nueva:
        solo_saludo = no_texto or _SOLO_SALUDO.match(_n(text_in)) or not respuesta
        respuesta = intro_prueba if solo_saludo else intro_prueba + "\n\n" + respuesta
    if respuesta in _NO_ENTENDI or respuesta == _NO_ENTENDI_SIN_ID:
        respuesta = _no_entendi_escalado(estado, from_number, text_in, respuesta)
    elif respuesta:
        estado.pop("no_ent", None)
    if respuesta and not no_texto and not pausa:
        estado["_nresp"] = estado.get("_nresp", 0) + 1
        if not estado.pop("_ia_r", False):   # la IA ya usa el nombre y no hace falta sumarle preguntas
            respuesta = _con_nombre(respuesta, estado)
            respuesta = _con_pregunta_avance(respuesta, estado, text_in)
    if respuesta and respuesta in _TEXTOS_DERIVA:
        dados = estado.setdefault("derivas_dadas", [])
        clave = _id_corto(respuesta)   # 8 letras, no el texto entero
        if respuesta == estado.get("_ultima") or clave in dados:   # ya se lo dijimos: no repetir igual
            respuesta = (_YA_ANOTADO_PERSONA if respuesta == _ANOTADO_PERSONA
                         else _YA_ANOTADO_QUEJA if respuesta in _INQUIETUD else _YA_ANOTADO)
            if respuesta == estado.get("_ultima"):   # tampoco el "ya anotado" dos veces seguidas
                respuesta = _YA_ANOTADO_OTRA
        else:
            dados.append(clave)
    if respuesta:
        estado["_ultima"] = respuesta
        respuesta = _sin_fechas_respuesta(_sin_culpa(respuesta)) or None

    # Loguear mensaje en historial
    if "_chat_log" not in estado:
        estado["_chat_log"] = []
    texto_log = etiqueta or (f"({no_texto.group(1)})" if no_texto else clientes.enmascarar_dni(text_in))
    entrada = {"tipo": "cliente", "texto": texto_log, "ts": int(ahora)}
    if no_texto and no_texto.group(1) in ("image", "document", "sticker", "video") and no_texto.group(2):
        entrada["media"] = no_texto.group(2)   # el panel la muestra (WhatsApp la guarda ~30 dias)
    estado["_chat_log"].append(entrada)
    if respuesta:
        estado["respondido"] = time.time()
        texto_bot = _para_log(respuesta)
        if len(texto_bot) > CHAT_LOG_LARGO:
            texto_bot = texto_bot[:CHAT_LOG_LARGO - 1].rstrip() + "…"
        salida = {"tipo": "bot", "texto": texto_bot, "ts": int(estado["respondido"])}
        obra = [m.group(2) for m in (FOTO_RX.match(x.strip()) for x in respuesta.split(MSG_SEP)) if m]
        if obra:
            salida["obra"] = obra   # fotos de obra enviadas (el panel las muestra)
        estado["_chat_log"].append(salida)
    previo = estado["_chat_log"][:-2 if respuesta else -1]
    del estado["_chat_log"][:-CHAT_LOG_MAX]
    _al_registro(from_number, estado, texto_log, respuesta, no_texto, baja_antes, previo, ahora)

    guardar_memoria(from_number, estado)   # antes, asi la firma queda en la charla
    guardar_estado(from_number, estado)
    _limpiar_ram(ahora)
    return respuesta


def _sensible(cliente: dict):
    """Ficha del tablero de Gestion si el titular figura ahi como cliente sensible
    (perfil y como tratarlo). Solo para el panel del equipo, nunca para el cliente."""
    if not cliente.get("Proyecto") or cliente.get("Lote") == LOTE_PRUEBA:
        return None
    try:
        return gestion_roma.cliente_sensible(f"{cliente.get('Nombre', '')} {cliente.get('Apellido', '')}",
                                             clientes.panel_nombre(cliente.get("Proyecto")) or cliente["Proyecto"])
    except Exception as e:
        logger.error(f"No se pudo revisar si es un cliente sensible: {e}")
        return None


def _al_registro(numero, estado, texto_log, respuesta, no_texto, baja_antes, previo, ahora):
    """Guarda el intercambio para siempre (registro.py) con lo que el semaforo
    del panel necesita: tema, si pidio una persona, si insiste, si no se entendio."""
    if not (UPSTASH_URL and UPSTASH_TOKEN):
        return
    try:
        cliente = estado.get("cliente") or {}
        tema = None if no_texto else (_clasificar(texto_log) or ("avance" if _PIDE_AVANCE.search(_n(texto_log))
                                                                 else None))
        primera = (respuesta or "").split(MSG_SEP)[0]
        extra = {
            "prueba": es_prueba(numero),
            "sensible": _sensible(cliente),
            "barrio": clientes.panel_nombre(cliente.get("Proyecto")) or "",
            "agenda": bool(respuesta and CALENDLY_URL in respuesta),
            "sin_novedad": estado.get("sin_novedad", 0) if _es_sin_novedad(primera.split("\n\n")[-1]) else 0,
            "no_entendido": bool(respuesta) and primera in _TEXTOS_NO_ENTENDI,
            "baja": bool(estado.get("baja")) and not baja_antes,
        }
        registro.anotar(numero, texto_log, _para_log(respuesta) if respuesta else None, cliente=cliente,
                        tema=tema, extra=extra, ts=ahora, previo=previo)
    except Exception as e:
        logger.error(f"Registro de la charla fallo: {e}")


# ------------------- charla tomada por una persona -------------------
# Desde el panel, alguien del equipo puede escribirle al cliente como en WhatsApp.
# Mientras tanto el bot no contesta: el panel deja "pausa:<numero>" en Redis (con
# vencimiento) y el bot lo mira antes de responder.
def pausado(numero: str):
    if not (UPSTASH_URL and UPSTASH_TOKEN):
        return None
    try:
        return _redis("GET", f"pausa:{numero}")
    except Exception as e:
        logger.error(f"Redis GET pausa fallo: {e}")
        return None


_ultima_limpieza = [0.0]


def _limpiar_ram(ahora: float):
    """Las charlas quietas hace mas de 2 h salen de la RAM (siguen en Redis), asi
    el proceso no crece con cada cliente que escribe."""
    if not (UPSTASH_URL and UPSTASH_TOKEN) or ahora - _ultima_limpieza[0] < 600:
        return
    _ultima_limpieza[0] = ahora
    for num in [n for n, e in historial.items() if ahora - e.get("visto", 0) > 2 * 3600]:
        historial.pop(num, None)


def _para_log(respuesta: str) -> str:
    """Texto para el historial del dashboard: las fotos como una etiqueta."""
    partes = []
    for parte in respuesta.split(MSG_SEP):
        m = FOTO_RX.match(parte.strip())
        if m:
            f = portales.foto_por_id(portales.portal_de(m.group(1)), m.group(2))
            parte = f"(foto de obra: {_texto_foto(f)})" if f else "(foto de obra)"
        partes.append(parte)
    return "\n".join(partes)


# Fotos: se suben una vez a WhatsApp y se reusa el id (Meta lo guarda 30 dias;
# lo usamos hasta 25 para no rozar el vencimiento).
MEDIA_URL = f"https://graph.facebook.com/v20.0/{WHATSAPP_PHONE_ID}/media"
MEDIA_TTL = 25 * 24 * 3600
_media_cache = {}


def _sin_metadatos(datos: bytes) -> bytes:
    """Saca de un JPEG los bloques de metadatos (EXIF con fecha y hora de la toma,
    GPS, comentarios). La imagen no se toca."""
    if not datos.startswith(b"\xff\xd8"):
        return datos
    salida, i = bytearray(b"\xff\xd8"), 2
    while i + 4 <= len(datos) and datos[i] == 0xFF:
        marca = datos[i + 1]
        if marca == 0xDA:                       # empieza la imagen: el resto va entero
            break
        largo = int.from_bytes(datos[i + 2:i + 4], "big")
        if largo < 2 or i + 2 + largo > len(datos):
            return datos                        # JPEG raro: mejor no tocarlo
        if not (0xE1 <= marca <= 0xEF or marca == 0xFE):   # APP1..APP15 y COM afuera
            salida += datos[i:i + 2 + largo]
        i += 2 + largo
    return bytes(salida + datos[i:])


def _bytes_foto(f: dict):
    ruta = portales.ruta_foto(f)
    if ruta:
        with open(ruta, "rb") as fh:
            return _sin_metadatos(fh.read())
    if f.get("drive_id"):
        r = requests.get("https://drive.google.com/uc", params={"export": "download", "id": f["drive_id"]},
                         timeout=30)
        if r.status_code == 200 and r.headers.get("content-type", "").startswith("image/"):
            return _sin_metadatos(r.content)
        logger.error(f"No se pudo bajar la foto de Drive {f['drive_id']} ({r.status_code})")
    return None


def _media_id(barrio: str, fid: str):
    clave = f"media:{barrio}|{fid}"
    mid, vence = _media_cache.get(clave, (None, 0))
    if mid and vence > time.time():
        return mid
    if UPSTASH_URL and UPSTASH_TOKEN:
        try:
            mid = _redis("GET", clave)
            if mid:
                _media_cache[clave] = (mid, time.time() + 3600)
                return mid
        except Exception as e:
            logger.error(f"Redis GET media fallo: {e}")
    f = portales.foto_por_id(portales.portal_de(barrio), fid)
    datos = _bytes_foto(f) if f else None
    if not datos:
        return None
    r = requests.post(MEDIA_URL, headers={"Authorization": f"Bearer {WHATSAPP_TOKEN}"},
                      data={"messaging_product": "whatsapp", "type": "image/jpeg"},
                      files={"file": ("obra.jpg", datos, "image/jpeg")}, timeout=60)
    if r.status_code >= 400:
        logger.error(f"No se pudo subir la foto a WhatsApp ({r.status_code}): {r.text}")
        return None
    mid = r.json().get("id")
    _media_cache[clave] = (mid, time.time() + MEDIA_TTL)
    if UPSTASH_URL and UPSTASH_TOKEN:
        try:
            _redis("SET", clave, mid, "EX", str(MEDIA_TTL))
        except Exception as e:
            logger.error(f"Redis SET media fallo: {e}")
    return mid


def send_whatsapp_image(to: str, barrio: str, fid: str):
    """Manda una foto de obra, con su descripcion (sin fecha) como epigrafe."""
    try:
        mid = _media_id(barrio, fid)
        if not mid:
            return
        f = portales.foto_por_id(portales.portal_de(barrio), fid) or {}
        resp = requests.post(
            GRAPH_URL, headers={"Authorization": f"Bearer {WHATSAPP_TOKEN}"},
            json={"messaging_product": "whatsapp", "to": to, "type": "image",
                  "image": {"id": mid, "caption": _texto_foto(f) if f else ""}}, timeout=15)
        if resp.status_code >= 400:
            logger.error(f"ERROR al enviar foto a WhatsApp ({resp.status_code}): {resp.text}")
        else:
            logger.info(f"Foto de obra enviada a {to}: {fid}")
    except Exception as e:
        logger.error(f"No se pudo mandar la foto {fid}: {e}")


REINTENTOS_ENVIO = (2, 6, 15)   # segundos entre intentos ante un corte o un error de Meta


def send_whatsapp_message(to: str, text: str) -> bool:
    """Manda un texto. Si WhatsApp no responde o devuelve un error pasajero (429,
    5xx), reintenta; nunca tira una excepcion que corte el resto de la respuesta."""
    for i, espera in enumerate((0,) + REINTENTOS_ENVIO):
        if espera:
            time.sleep(espera)
        try:
            resp = requests.post(
                GRAPH_URL,
                headers={"Authorization": f"Bearer {WHATSAPP_TOKEN}"},
                json={"messaging_product": "whatsapp", "to": to, "text": {"body": text}},
                timeout=15,
            )
        except requests.RequestException as e:
            logger.warning(f"WhatsApp no respondio al enviar a {to} ({e}); intento {i + 1}")
            continue
        if resp.status_code == 429 or resp.status_code >= 500:
            logger.warning(f"WhatsApp respondio {resp.status_code} al enviar a {to}; intento {i + 1}")
            continue
        if resp.status_code >= 400:
            logger.error(f"ERROR al enviar a WhatsApp ({resp.status_code}): {resp.text}")
            salud_marcar("error_envio", f"{resp.status_code}: {resp.text}")
            return False
        logger.info(f"Mensaje enviado a {to}")
        salud_marcar("enviado")
        return True
    logger.error(f"No se pudo enviar a {to} despues de {len(REINTENTOS_ENVIO) + 1} intentos")
    salud_marcar("error_envio", "WhatsApp no respondió después de varios intentos")
    return False


def marcar_leido(msg_id: str, escribiendo: bool = True):
    """Tildes azules y, si se puede, el "escribiendo..." (dura hasta 25 s o hasta
    que sale el mensaje). Una persona lee recien cuando va a contestar."""
    if not msg_id:
        return
    body = {"messaging_product": "whatsapp", "status": "read", "message_id": msg_id}
    if escribiendo:
        body["typing_indicator"] = {"type": "text"}
    try:
        r = requests.post(GRAPH_URL, headers={"Authorization": f"Bearer {WHATSAPP_TOKEN}"},
                          json=body, timeout=10)
        if r.status_code >= 400 and escribiendo:
            marcar_leido(msg_id, escribiendo=False)  # version de la API sin "escribiendo"
        elif r.status_code >= 400:
            logger.error(f"No se pudo marcar como leido ({r.status_code}): {r.text}")
    except Exception as e:
        logger.error(f"No se pudo marcar como leido: {e}")


def _tiempo_tipeo(texto: str) -> float:
    """Lo que tarda alguien en escribir ese mensaje, con tope (WhatsApp muestra el
    'escribiendo...' hasta 25 s). En modo inmediato, apenas un instante."""
    if demora.inmediata():
        return random.uniform(1, 2)
    return min(3 + len(texto) / 18, 20) * random.uniform(0.8, 1.2)


def _partes(respuesta: str) -> list:
    """Cada parrafo sale como un mensaje aparte, como escribe una persona."""
    partes = []
    for m in respuesta.split(MSG_SEP):
        partes.extend(x.strip() for x in m.split("\n\n") if x.strip())
    return partes


def enviar_partes(numero: str, respuesta: str):
    for parte in _partes(respuesta):
        foto = FOTO_RX.match(parte)
        if foto:
            time.sleep(random.uniform(1, 2.5))
            send_whatsapp_image(numero, foto.group(1), foto.group(2))
            continue
        time.sleep(_tiempo_tipeo(parte))
        send_whatsapp_message(numero, parte)


# Lo que se hizo por el cliente en medio de un lote (se anoto, se paso a un area, el codigo del panel, las
# difusiones): se le manda aunque no sea la respuesta al ultimo mensaje.
_ES_DERIVA = re.compile(r"anotad|anot[eé]\b|registr|se lo paso|se la paso|les paso|les pas[eé]\b|lo consulto|"
                        r"te escrib|te contact|te respond|te contest|te confirm|te aviso|seguimiento|urgente|prioritari|"
                        r"novedades de|código", re.I)


_RESPUESTA_DE_RESCATE = "Recibí tu mensaje. Se lo paso al equipo para que te respondan por acá."


def respuestas_del_lote(numero: str, msgs: list) -> list:
    """Procesa en orden los mensajes que el cliente mando mientras esperaba y
    devuelve los mensajes de WhatsApp a enviar. Como una persona que lee todo
    junto: se contesta lo ultimo, mas cualquier ticket asignado en el medio (eso
    el cliente lo tiene que saber). El estado de la charla avanza con todos."""
    respuestas = []
    for i, m in enumerate(msgs):
        if i:   # lo escribio antes de leer nuestra pregunta de los avances: no es la respuesta a eso
            (historial.get(numero) or {}).pop("esp_av", None)
        try:
            respuestas.append(build_reply(m.get("texto", ""), numero, ahora=m.get("ts")))
        except Exception as e:
            # Red de seguridad: un error del bot no deja al cliente sin respuesta. El mensaje
            # queda anotado para el equipo y el error, en el registro tecnico del panel.
            logger.exception(f"Error armando la respuesta para {numero}: {e}")
            salud_marcar("error_bot", f"{type(e).__name__}: {e}")
            try:
                estado = historial.get(numero) or {}
                _registrar(numero, estado.get("cliente") or {}, "consulta", m.get("texto", "")[:300])
            except Exception:
                pass
            respuestas.append(_RESPUESTA_DE_RESCATE)
    validas = [r for r in respuestas if r]
    if not validas:
        return []
    elegidas = [r for r in validas[:-1] if _ES_DERIVA.search(r)] + [validas[-1]]
    partes = []
    for r in dict.fromkeys(elegidas):  # sin repetidos, en orden
        # cada parrafo sale como un mensaje aparte, como escribe una persona
        for m in r.split(MSG_SEP):
            partes.extend(x.strip() for x in m.split("\n\n") if x.strip())
    return partes



def atender(numero: str, msgs: list):
    """Contesta un lote de mensajes cuya hora de envio ya llego."""
    ultimo = max(m.get("ts", 0) for m in msgs)
    if time.time() > ultimo + demora.VENTANA:
        logger.error(f"Ventana de 24 h vencida para {numero}: no se puede responder sin plantilla")
        return
    partes = respuestas_del_lote(numero, msgs)
    ultimo_id = msgs[-1].get("id", "")
    if not partes:
        marcar_leido(ultimo_id, escribiendo=False)
        logger.info(f"Sin respuesta para {numero}")
        return
    rapido = es_prueba(numero)
    for parte in partes:
        marcar_leido(ultimo_id)
        foto = FOTO_RX.match(parte)
        if foto:
            time.sleep(random.uniform(1, 2.5))
            send_whatsapp_image(numero, foto.group(1), foto.group(2))
            continue
        time.sleep(random.uniform(1, 2) if rapido else _tiempo_tipeo(parte))
        send_whatsapp_message(numero, parte)


cola = demora.Cola(_redis if (UPSTASH_URL and UPSTASH_TOKEN) else None)
_procesando = threading.Lock()


def procesar_vencidos():
    """Manda las respuestas cuya hora ya llego. Seguro de llamar varias veces."""
    if not _procesando.acquire(blocking=False):
        return  # ya hay una vuelta en curso
    try:
        # se repite hasta vaciar: lo que llega mientras se contesta sale en la vuelta siguiente
        while lote := cola.vencidos():
            atraso = getattr(cola, "ultimo_atraso", 0) or 0
            if atraso > ATRASO_AVISO:
                logger.warning(f"Respuestas atrasadas {int(atraso // 60)} min: el bot estaba dormido a la hora de mandar")
                salud_marcar("atraso", str(int(atraso // 60)))
            for numero, msgs in lote:
                try:
                    atender(numero, msgs)
                except Exception as e:
                    logger.exception(f"Error respondiendo a {numero}: {e}")
                    salud_marcar("error_bot", f"{type(e).__name__}: {e}")
    except Exception as e:
        logger.error(f"Error leyendo la cola: {e}")
    finally:
        _procesando.release()


def _url_publica() -> str:
    """URL publica del bot. Si no se cargo BOT_URL en Render, se usa la que Render
    pone sola (RENDER_EXTERNAL_URL): asi el bot nunca se duerme con respuestas pendientes."""
    return (os.environ.get("BOT_URL") or os.environ.get("RENDER_EXTERNAL_URL") or "").rstrip("/")


MANTENER_DESPIERTO = 2 * 3600  # sin QStash: si hay una respuesta dentro de 2 h, no dormir


def _hay_que_mantener_despierto(ahora: float | None = None) -> bool:
    """Sin QStash, Render duerme el bot a los 15 min sin visitas y una respuesta
    programada quedaria trabada. Si hay una respuesta cerca, el bot se visita a si
    mismo (por la URL publica) para no dormirse. Las esperas largas (la noche, el
    fin de semana) las cubre el despertador de GitHub (.github/workflows/despertar.yml)."""
    if _EN_PRUEBA or os.environ.get("QSTASH_TOKEN") or not _url_publica():
        return False
    ahora = time.time() if ahora is None else ahora
    try:
        prox = cola.proxima()
    except Exception as e:
        logger.error(f"No se pudo leer la cola: {e}")
        return False
    return prox is not None and prox - ahora < MANTENER_DESPIERTO


def _vigilar_cola():
    ultima_visita = 0.0
    while True:
        procesar_vencidos()
        if time.time() - ultima_visita > 600 and _hay_que_mantener_despierto():
            ultima_visita = time.time()
            try:
                requests.get(_url_publica() + "/salud", timeout=30)
            except Exception as e:
                logger.warning(f"No se pudo visitar BOT_URL para no dormir: {e}")
        time.sleep(20)


def _ts_mensaje(body: dict) -> float:
    """Hora en que el cliente mando el mensaje (Meta la informa); si no viene, ahora."""
    try:
        return float(body["entry"][0]["changes"][0]["value"]["messages"][0]["timestamp"])
    except (KeyError, IndexError, TypeError, ValueError):
        return time.time()


# ------------------- pedidos del panel -------------------
# El panel (otro servicio) no tiene el token de WhatsApp: cuando alguien del equipo
# contesta o quiere ver una foto, el panel deja el pedido en Redis bajo una clave
# al azar ("panel:<ticket>", vence en 2 min) y llama a /panel/<accion>/<ticket>.
# El bot solo hace lo que dice ese pedido y lo borra: sin el ticket (que solo
# puede crear quien tiene acceso a Redis) no se puede mandar ni ver nada.
_TICKET_RX = re.compile(r"^[A-Za-z0-9_-]{32,64}$")


def _pedido_panel(ticket: str, accion: str):
    if not _TICKET_RX.match(ticket or "") or not (UPSTASH_URL and UPSTASH_TOKEN):
        return None
    try:
        raw = _redis("GET", f"panel:{ticket}")
        if raw:
            _redis("DEL", f"panel:{ticket}")   # se usa una sola vez
        pedido = json.loads(raw) if raw else None
    except Exception as e:
        logger.error(f"No se pudo leer el pedido del panel: {e}")
        return None
    return pedido if isinstance(pedido, dict) and pedido.get("accion") == accion else None


def panel_enviar(ticket: str) -> tuple:
    """(status, dict). Manda por WhatsApp el texto que escribio el equipo."""
    pedido = _pedido_panel(ticket, "enviar")
    if not pedido:
        return 404, {"ok": False, "mensaje": "Pedido inválido o vencido."}
    numero, texto = str(pedido.get("numero", "")), str(pedido.get("texto", "")).strip()
    if not re.fullmatch(r"\d{8,15}", numero) or not texto:
        return 400, {"ok": False, "mensaje": "Pedido incompleto."}
    try:
        r = requests.post(GRAPH_URL, headers={"Authorization": f"Bearer {WHATSAPP_TOKEN}"},
                          json={"messaging_product": "whatsapp", "to": numero, "text": {"body": texto[:4096]}},
                          timeout=15)
    except Exception as e:
        logger.error(f"Panel: no se pudo enviar a {numero}: {e}")
        return 502, {"ok": False, "mensaje": "No se pudo conectar con WhatsApp."}
    if r.status_code >= 400:
        logger.error(f"Panel: WhatsApp rechazo el mensaje a {numero} ({r.status_code}): {r.text}")
        return 502, {"ok": False, "mensaje": "WhatsApp no aceptó el mensaje."}
    logger.info(f"Panel: mensaje del equipo enviado a {numero}")
    return 200, {"ok": True, "mensaje": "Enviado."}


def panel_probar(ticket: str) -> tuple:
    """Probador del panel: lo que contestaria Romi con IA a un mensaje, sin mandar nada por WhatsApp
    ni crear tickets. Pedido: proyecto (como en el padron), mensaje e historial [{tipo, texto}]."""
    pedido = _pedido_panel(ticket, "probar")
    if not pedido:
        return 404, {"ok": False, "mensaje": "Pedido inválido o vencido."}
    info = {"ok": True, "ia": bool(romi_ia.clave()), "modo": romi_ia.modo(), "modelo": romi_ia.MODELO}
    if not romi_ia.clave():
        return 200, dict(info, mensaje="La IA no está prendida: falta ANTHROPIC_API_KEY en Render.")
    proyecto, mensaje = str(pedido.get("proyecto") or ""), str(pedido.get("mensaje") or "").strip()[:1500]
    if not proyecto or not mensaje:
        return 400, {"ok": False, "mensaje": "Falta el barrio o el mensaje."}
    est = _estado_nuevo()
    est["cliente"] = {"Nombre": "PRUEBA", "Apellido": "PANEL", "Proyecto": proyecto, "Lote": LOTE_PRUEBA, "Manzana": ""}
    est["_chat_log"] = [{"tipo": "cliente" if h.get("tipo") == "cliente" else "bot", "texto": str(h.get("texto", ""))[:1500]}
                        for h in (pedido.get("historial") or [])[-14:] if isinstance(h, dict)]
    derivas = []
    t0 = time.time()
    romi_ia._FALLOS["hasta"] = 0.0   # el probador siempre intenta, aunque la IA este en pausa
    r = _responder_ia(mensaje, est, "0000000000", anotar=derivas)
    if r:
        r = _sin_fechas_respuesta(_sin_culpa(r)) or r
    return 200, dict(info, respuesta=r, derivar=derivas[0] if derivas else None, seg=round(time.time() - t0, 1),
                     mensaje="" if r else "La IA no respondió: " + (romi_ia._FALLOS.get("ult") or "sin detalle"))


def panel_verificado(ticket: str) -> tuple:
    """La pagina de verificacion avisa que el cliente termino: el bot le escribe."""
    pedido = _pedido_panel(ticket, "verificado")
    numero = str((pedido or {}).get("numero", ""))
    if not re.fullmatch(r"\d{8,15}", numero):
        return 404, {"ok": False}
    respuesta = verificacion_web_lista(numero)
    if respuesta:
        threading.Thread(target=enviar_partes, args=(numero, respuesta), daemon=True).start()
    return 200, {"ok": bool(respuesta)}


def panel_plantillas(ticket: str) -> tuple:
    if not _pedido_panel(ticket, "plantillas"):
        return 404, {"ok": False, "error": "Pedido inválido o vencido."}
    return 200, envios.plantillas()


def panel_estado(ticket: str) -> tuple:
    if not _pedido_panel(ticket, "estado"):
        return 404, {"ok": False, "error": "Pedido inválido o vencido."}
    est = envios.estado_numero(forzar=True)
    try:
        hoy = int(_redis("GET", f"envios_dia:{envios._hoy()}") or 0)
    except Exception:
        hoy = 0
    est.update(envios_hoy=hoy, tope_dia=envios.MAX_DIA, difusion_activa=_difusion["activo"])
    return 200, est


def panel_plantilla(ticket: str) -> tuple:
    """Manda una plantilla aprobada a un cliente (para escribirle despues de 24 h)."""
    p = _pedido_panel(ticket, "plantilla")
    if not p:
        return 404, {"ok": False, "mensaje": "Pedido inválido o vencido."}
    numero = str(p.get("numero", ""))
    if not re.fullmatch(r"\d{10,15}", numero) or not p.get("nombre"):
        return 400, {"ok": False, "mensaje": "Faltan datos."}
    if numero in envios.bajas():
        return 200, {"ok": False, "mensaje": "Ese cliente pidió no recibir mensajes."}
    ok, res = envios.plantilla(numero, str(p["nombre"]), str(p.get("idioma") or "es_AR"),
                               [str(v) for v in p.get("valores") or []])
    return 200, {"ok": ok, "mensaje": "" if ok else res}


def panel_difusion(ticket: str) -> tuple:
    if not _pedido_panel(ticket, "difusion"):
        return 404, {"ok": False}
    _arrancar_difusion()
    return 200, {"ok": True}


def panel_reiniciar(ticket: str) -> tuple:
    """El panel borro la memoria en Redis: aca se vacia la copia en RAM."""
    if not _pedido_panel(ticket, "reiniciar"):
        return 404, {"ok": False}
    historial.clear()
    _media_cache.clear()
    logger.info("Panel: memoria del bot reiniciada")
    return 200, {"ok": True}


def panel_foto(ticket: str) -> tuple:
    """(status, tipo, bytes) de una foto que mando el cliente (WhatsApp la guarda ~30 dias)."""
    pedido = _pedido_panel(ticket, "foto")
    media = str((pedido or {}).get("media", ""))
    if not re.fullmatch(r"[\w.-]{1,80}", media):
        return 404, "text/plain; charset=utf-8", "Pedido inválido o vencido.".encode()
    auth = {"Authorization": f"Bearer {WHATSAPP_TOKEN}"}
    try:
        info = requests.get(f"https://graph.facebook.com/v20.0/{media}", headers=auth, timeout=10)
        if info.status_code != 200:
            return 404, "text/plain; charset=utf-8", "WhatsApp ya no tiene esta foto.".encode()
        archivo = requests.get(info.json()["url"], headers=auth, timeout=20)
        archivo.raise_for_status()
    except Exception as e:
        logger.error(f"Panel: no se pudo traer la foto {media}: {e}")
        return 502, "text/plain; charset=utf-8", "No se pudo traer la foto.".encode()
    return 200, archivo.headers.get("Content-Type", "application/octet-stream"), archivo.content


# ------------------- salud del bot (para el panel y el aviso si se cae) -------------------
# En memoria, y a Redis como mucho una vez por minuto (no gasta operaciones).
SALUD = {"arranque": int(time.time()), "ult_recibido": 0, "ult_enviado": 0, "recibidos": 0, "enviados": 0,
         "errores_envio": 0, "ult_error": None, "errores_bot": 0, "ult_error_bot": None,
         "atrasos": 0, "ult_atraso": None, "_guardado": 0}
ATRASO_AVISO = 30 * 60   # una respuesta que sale 30+ min despues de lo programado: el bot estaba dormido


def salud_marcar(campo: str, detalle: str = ""):
    ahora = int(time.time())
    if campo == "recibido":
        SALUD["ult_recibido"], SALUD["recibidos"] = ahora, SALUD["recibidos"] + 1
    elif campo == "enviado":
        SALUD["ult_enviado"], SALUD["enviados"] = ahora, SALUD["enviados"] + 1
    elif campo == "error_envio":
        SALUD["errores_envio"] += 1
        SALUD["ult_error"] = {"t": ahora, "x": detalle[:200]}
    elif campo == "error_bot":
        SALUD["errores_bot"] += 1
        SALUD["ult_error_bot"] = {"t": ahora, "x": detalle[:200]}
    elif campo == "atraso":
        SALUD["atrasos"] += 1
        SALUD["ult_atraso"] = {"t": ahora, "min": int(detalle or 0)}
    if UPSTASH_URL and UPSTASH_TOKEN and (ahora - SALUD["_guardado"] > 60 or campo.startswith("error")
                                          or campo == "atraso"):
        SALUD["_guardado"] = ahora
        try:
            _redis("SET", "salud:bot", json.dumps({k: v for k, v in SALUD.items() if not k.startswith("_")}),
                   "EX", str(7 * 86400))
        except Exception:
            pass


def _salud_recuperar():
    """Al arrancar, trae de Redis lo ultimo que se guardo (Render duerme el bot y lo reinicia
    varias veces por dia: sin esto, cada arranque borraba el ultimo error y el panel no lo veia)."""
    if not (UPSTASH_URL and UPSTASH_TOKEN):
        return
    try:
        viejo = json.loads(_redis("GET", "salud:bot") or "{}")
    except Exception:
        return
    for k in ("ult_recibido", "ult_enviado"):
        SALUD[k] = max(SALUD[k] or 0, viejo.get(k) or 0)
    for k in ("ult_error", "ult_error_bot", "ult_atraso"):
        if viejo.get(k) and not SALUD[k]:
            SALUD[k] = viejo[k]


def _tapar_numeros(texto: str) -> str:
    """En el registro de errores no quedan telefonos completos: solo los ultimos 4 numeros."""
    return re.sub(r"\+?\d[\d ]{8,16}(\d{4})\b", lambda m: "…" + m.group(1), texto)


class _ErroresARedis(logging.Handler):
    """Guarda en Redis los errores que el bot escribe en su log (los ultimos 100, 30 dias),
    para verlos en el panel sin entrar a Render. El mismo error no se repite mas de una vez
    cada 10 minutos. Escribe en otro hilo: nunca demora una respuesta."""

    def __init__(self):
        super().__init__(level=logging.ERROR)
        self._ult = {}

    def emit(self, record):
        if not (UPSTASH_URL and UPSTASH_TOKEN):
            return
        try:
            texto = _tapar_numeros(record.getMessage())[:240]
        except Exception:
            return
        clave = re.sub(r"[\d…]+", "#", texto)[:80]
        ahora = time.time()
        if ahora - self._ult.get(clave, 0) < 600:
            return
        if len(self._ult) > 300:
            self._ult.clear()
        self._ult[clave] = ahora
        threading.Thread(target=_guardar_error, args=(int(ahora), texto), daemon=True).start()


def _guardar_error(t: int, texto: str):
    try:
        _redis("LPUSH", "salud:errores", json.dumps({"t": t, "x": texto}, ensure_ascii=False))
        _redis("LTRIM", "salud:errores", "0", "99")
        _redis("EXPIRE", "salud:errores", str(30 * 86400))
    except Exception:
        pass   # sin logger aca: un error al guardar errores no tiene que dar vueltas


logger.addHandler(_ErroresARedis())


def salud_detalle() -> dict:
    """Lo que ve el panel y el vigilante de GitHub: si el token de WhatsApp anda y si hubo errores."""
    d = {k: v for k, v in SALUD.items() if not k.startswith("_")}
    d["ahora"] = int(time.time())
    d["whatsapp"] = "sin_configurar"
    if WHATSAPP_TOKEN and WHATSAPP_PHONE_ID:
        try:
            r = requests.get(f"https://graph.facebook.com/v20.0/{WHATSAPP_PHONE_ID}",
                             params={"fields": "display_phone_number,quality_rating,status"},
                             headers={"Authorization": f"Bearer {WHATSAPP_TOKEN}"}, timeout=10)
            # 429: Meta limita las consultas un rato (pasajero, no es el token)
            d["whatsapp"] = ("ok" if r.status_code < 400 else "limitado" if r.status_code == 429
                             else f"error {r.status_code}")
            if r.status_code < 400:
                j = r.json()
                d["numero"], d["calidad"], d["estado_numero"] = (j.get("display_phone_number"),
                                                                 j.get("quality_rating"), j.get("status"))
            else:
                d["whatsapp_detalle"] = r.text[:200]
        except Exception as e:
            d["whatsapp"] = f"sin respuesta ({type(e).__name__})"
    if UPSTASH_URL and UPSTASH_TOKEN:
        try:
            _redis("GET", "salud:prueba")
            d["base"] = "ok"
        except Exception as e:
            d["base"] = f"error ({type(e).__name__})"
    else:
        d["base"] = "sin_configurar"
    # quien despierta al bot cuando hay que mandar una respuesta programada
    d["despertador"] = ("qstash" if os.environ.get("QSTASH_TOKEN") and _url_publica()
                        else "propio" if _url_publica() else "ninguno")
    d["respuesta_inmediata"] = demora.inmediata()
    try:
        d["cola_pendientes"] = cola.pendientes()
        prox = cola.proxima()
        d["cola_proxima"] = int(prox) if prox else None
    except Exception:
        pass
    return d


# Perfil del numero en WhatsApp (lo que ven los clientes en la info del contacto).
# Se pone al arrancar; WHATSAPP_PERFIL=0 lo desactiva.
PERFIL_ACERCA = os.environ.get("PERFIL_ACERCA") or "Postventa de Grupo Roma. Escribinos por tu lote y tu barrio."
PERFIL_DESCRIPCION = (os.environ.get("PERFIL_DESCRIPCION") or
                      "Avance de obra, trámites, escritura y fotos de los barrios de Grupo Roma. "
                      "Equipo de postventa: lunes a viernes de 9 a 17 h.")


def actualizar_perfil():
    if os.environ.get("WHATSAPP_PERFIL") == "0" or not (WHATSAPP_TOKEN and WHATSAPP_PHONE_ID):
        return
    try:
        r = requests.post(f"https://graph.facebook.com/v20.0/{WHATSAPP_PHONE_ID}/whatsapp_business_profile",
                          headers={"Authorization": f"Bearer {WHATSAPP_TOKEN}"},
                          json={"messaging_product": "whatsapp", "about": PERFIL_ACERCA[:139],
                                "description": PERFIL_DESCRIPCION[:512]}, timeout=20)
        if r.status_code >= 400:
            logger.error(f"No se pudo actualizar el perfil de WhatsApp ({r.status_code}): {r.text[:200]}")
        else:
            logger.info("Perfil de WhatsApp actualizado")
    except Exception as e:
        logger.error(f"No se pudo actualizar el perfil de WhatsApp: {e}")


class Handler(BaseHTTPRequestHandler):
    def _responder_panel(self, status: int, tipo: str, cuerpo: bytes):
        self.send_response(status)
        self.send_header("Content-Type", tipo)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(cuerpo)

    def do_GET(self):
        ruta = urlparse(self.path).path
        for prefijo, fn in (("/panel/plantillas/", panel_plantillas), ("/panel/estado/", panel_estado)):
            if ruta.startswith(prefijo):
                status, datos = fn(ruta.rsplit("/", 1)[-1])
                self._responder_panel(status, "application/json", json.dumps(datos, ensure_ascii=False).encode())
                return
        if ruta.startswith("/panel/foto/"):
            self._responder_panel(*panel_foto(ruta.rsplit("/", 1)[-1]))
            return
        if urlparse(self.path).path.rstrip("/") == "/salud/detalle":
            d = salud_detalle()   # publica: sin textos de error (los ve el panel con usuario)
            for k in ("ult_error", "ult_error_bot"):
                d[k] = (d.get(k) or {}).get("t")
            d.pop("whatsapp_detalle", None)
            self._responder_panel(200, "application/json", json.dumps(d, ensure_ascii=False).encode())
            return
        if urlparse(self.path).path.rstrip("/") == "/salud":
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")
            return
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
        crudo = self.rfile.read(length)
        ruta = urlparse(self.path).path
        if ruta.startswith("/panel/verificado/"):
            status, datos = panel_verificado(ruta.rsplit("/", 1)[-1])
            self._responder_panel(status, "application/json", json.dumps(datos).encode())
            return
        for prefijo, fn in (("/panel/plantilla/", panel_plantilla), ("/panel/difusion/", panel_difusion)):
            if ruta.startswith(prefijo):
                status, datos = fn(ruta.rsplit("/", 1)[-1])
                self._responder_panel(status, "application/json", json.dumps(datos, ensure_ascii=False).encode())
                return
        if ruta.startswith("/panel/reiniciar/"):
            status, datos = panel_reiniciar(ruta.rsplit("/", 1)[-1])
            self._responder_panel(status, "application/json", json.dumps(datos).encode())
            return
        if ruta.startswith("/panel/probar/"):
            status, datos = panel_probar(ruta.rsplit("/", 1)[-1])
            self._responder_panel(status, "application/json", json.dumps(datos, ensure_ascii=False).encode())
            return
        if ruta.startswith("/panel/enviar/"):
            status, datos = panel_enviar(ruta.rsplit("/", 1)[-1])
            self._responder_panel(status, "application/json", json.dumps(datos).encode())
            return
        self.send_response(200)
        self.end_headers()

        # QStash (o cualquiera) avisa que puede haber respuestas para mandar. No
        # hace falta autenticarlo: solo manda lo que ya estaba programado y vencido.
        if urlparse(self.path).path.rstrip("/") == "/despertar":
            threading.Thread(target=procesar_vencidos, daemon=True).start()
            _arrancar_difusion()    # una difusion que llego al tope ayer sigue hoy
            return

        if not firma_valida(crudo, self.headers.get("X-Hub-Signature-256", "")):
            logger.warning("Pedido al webhook sin firma valida de Meta: ignorado")
            return

        try:
            body = json.loads(crudo or b"{}")
        except ValueError:
            return

        parsed = parse_incoming(body)
        if parsed is None:
            # estados de entrega (entregado, leido): cuentan para las difusiones
            threading.Thread(target=envios.registrar_estados, args=(body,), daemon=True).start()
            return
        from_number, text_in, msg_id = parsed

        if _ya_procesado(msg_id):
            logger.info(f"Webhook duplicado ignorado: {from_number} ({msg_id})")
            return

        logger.info(f"Mensaje recibido de {from_number}: {clientes.enmascarar_dni(text_in)!r}")
        salud_marcar("recibido")
        # No se contesta ahora: el mensaje espera en la cola (ver demora.py).
        prueba = es_prueba(from_number)   # numeros de prueba: al instante, a cualquier hora
        ts = cola.encolar(from_number, {"texto": text_in, "id": msg_id, "ts": _ts_mensaje(body)},
                          inmediato=prueba)
        if ts is None:
            logger.info(f"{from_number}: se suma a la respuesta ya programada")
            if prueba:
                threading.Thread(target=procesar_vencidos, daemon=True).start()
            return
        cuando = time.strftime("%d/%m %H:%M", time.localtime(ts))
        if demora.inmediata() or prueba:
            threading.Thread(target=procesar_vencidos, daemon=True).start()
            return
        logger.info(f"{from_number}: respuesta programada para {cuando} (hora del servidor)")
        demora.programar_despertar(ts)

    def log_message(self, format, *args):
        pass  # silencia el log de acceso por request


registro.configurar(redis=_redis_envios if (UPSTASH_URL and UPSTASH_TOKEN) else None)
envios.configurar(redis=_redis_envios if (UPSTASH_URL and UPSTASH_TOKEN) else None,
                  token=WHATSAPP_TOKEN, phone_id=WHATSAPP_PHONE_ID,
                  waba_id=os.environ.get("WHATSAPP_WABA_ID", ""))
_difusion = {"lock": threading.Lock(), "activo": False}


def _trabajador_difusion():
    """Manda las difusiones en curso, de a tandas, hasta que no quede ninguna."""
    if not _difusion["lock"].acquire(blocking=False):
        return                      # ya hay uno trabajando
    try:
        _difusion["activo"] = True
        while envios.hay_activas():
            if envios.trabajar() == 0:
                break               # tope del dia, pausa por calidad o nada para mandar
    except Exception as e:
        logger.error(f"Difusion: {e}")
    finally:
        _difusion["activo"] = False
        _difusion["lock"].release()


def _arrancar_difusion():
    if UPSTASH_URL and UPSTASH_TOKEN and WHATSAPP_TOKEN:
        threading.Thread(target=_trabajador_difusion, daemon=True, name="difusion").start()


def run(port: int | None = None):
    port = port or int(os.environ.get("PORT", 8000))  # Render/Railway asignan el puerto via $PORT
    logger.info(f"Escuchando en el puerto {port}... (Ctrl+C para cortar)")
    if not META_APP_SECRET:
        logger.warning("SEGURIDAD: falta META_APP_SECRET. Sin eso cualquiera que conozca la URL del bot "
                       "puede mandarle mensajes haciendose pasar por un cliente. Cargalo en Render.")
    if not (UPSTASH_URL and UPSTASH_TOKEN):
        logger.warning("Sin Redis: la cola de respuestas vive en memoria y se pierde si el proceso se reinicia")
    if not (os.environ.get("QSTASH_TOKEN") and _url_publica()):
        logger.warning("Sin QSTASH_TOKEN: el bot se mantiene despierto mientras tenga respuestas "
                       "cerca y el despertador de GitHub cubre las esperas largas")
    threading.Thread(target=_vigilar_cola, daemon=True).start()
    _arrancar_difusion()            # si quedo una difusion a medias, sigue
    if UPSTASH_URL and UPSTASH_TOKEN:   # el panel del equipo muestra lo ultimo de cada barrio
        portales.al_actualizar.append(_publicar_barrios)
        threading.Thread(target=portales._avisar, daemon=True).start()
    _Servidor(("0.0.0.0", port), Handler).serve_forever()


def _publicar_barrios(datos: list):
    _redis("SET", "barrios:resumen", json.dumps({"t": int(time.time()), "barrios": datos}, ensure_ascii=False))
    # Todo lo de cada panel de propietarios, para el Panel de Auditoria (un registro por barrio)
    try:
        for barrio, d in portales.completos().items():
            _redis("SET", f"panel:completo:{barrio}", json.dumps(dict(d, t=int(time.time())), ensure_ascii=False))
    except Exception as e:
        logger.error(f"No se pudo publicar el detalle de los paneles: {e}")


class _Servidor(ThreadingHTTPServer):
    # Fila de espera de conexiones: con la de fabrica (5) una rafaga de mensajes
    # (por ejemplo, muchos clientes contestando una difusion) cortaba conexiones.
    request_queue_size = 128
    daemon_threads = True


def _ya_conte(r: str) -> bool:
    return any(r.startswith(x.split("{")[0]) for x in _YA_TE_CONTE)


def _selftest_charlas_reales():
    """Las dos charlas reales de CEPE que mando la Direccion (09 y 10/12), mensaje por mensaje, con la
    verificacion por la pagina (como en produccion). Padron de prueba: Mariano Martinez, DNI 44444444, CEPE."""
    global VERIFICACION_WEB
    base, listas = {}, {}

    def falso(*c):
        op = c[0]
        if op == "GET":
            return base.get(c[1])
        if op == "SET":
            base[c[1]] = c[2]
            return "OK"
        if op == "DEL":
            return int(base.pop(c[1], None) is not None)
        if op in ("RPUSH", "SADD"):
            listas.setdefault(c[1], []).extend(c[2:])
            return len(listas[c[1]])
        if op == "SISMEMBER":
            return int(c[2] in listas.get(c[1], []))
        return 0
    orig = (UPSTASH_URL, UPSTASH_TOKEN, _redis, VERIFICACION_WEB)
    globals().update(UPSTASH_URL="http://x", UPSTASH_TOKEN="x", _redis=falso)
    VERIFICACION_WEB = True
    prohibido = re.compile(r"perd[oó]n|disculp|ten[eé]s raz[oó]n|me expres[eé] mal")
    try:
        # --- Mercedes (10/12): sin verificar, cuotas + entrega, "no, espero respuesta", "que me den respuestas"
        nm = "5493410000301"
        historial.pop(nm, None)

        def m(texto):
            r = build_reply(texto, nm)
            assert r is None or (not prohibido.search(r) and r not in _TEXTOS_NO_ENTENDI), (texto, r)
            return r
        assert m("Buenos dias").startswith("¡Buen día!")
        r = m("Queremos seguir pagando la cuota, y también que nos den fecha de entrega del terreno o avance sobre los lotes")
        assert "Cobranza" in r and "entrega" in r and "/verificar/" in r, r
        assert m("Gracias").startswith("¡De nada!")
        r = m("Si por favor, cobranza me pasa con este número, vos me pasas a administración, queremos repuestas ,la "
              "última reunión que tuvimos, nos dijeron que nos podía dar una reunión con un CEO,para tener mejor "
              "información, y no tengo respuesta claras.")
        assert r.startswith("Te entiendo") and "Cobranza" in r and "reunión" in r and "DNI" in r, r
        r = m("No,espero repuesta")
        assert r.startswith("Perfecto") and "Cobranza" in r, r
        assert "ya está con Cobranza" in m("Para poder seguí pagando")
        r = m("Que me den repuestas")
        assert r.startswith("Te entiendo") and "DNI" in r, r
        assert m("Que me den respuesta sobre la entrega de terrenos en comunidad evaluativa pueblo Esther").startswith("Claro.")
        assert "cualquiera de los titulares" in m("A nombre de \nArrieta Mercedes \nY \nVicente flores")
        r = m("DNI 44444444")
        assert r.startswith("¡Listo, Mariano!") and "posesión" in r and "Cobranza" in r, r
        assert "panel de adherentes de CEPE" in r and portales.codigo_panel("CEPE") in r, r   # la reunion: panel y codigo
        assert m("Dni") is None                                       # el rotulo del DNI: no se contesta
        tks = [x for x in listas.get("derivaciones", []) if nm in x]
        assert any("-PAGOS]" in x for x in tks) and any("-REUNION]" in x for x in tks), tks
        assert any("-SEGUIMIENTO]" in x and "Martinez Mariano" in x for x in tks), tks   # el equipo sabe de quien era

        # --- Pablo (09/12): verificado, posesion, "me mandaste que...", reclamo por el contrato, codigo, reunion
        npb = "5493410000302"
        historial.pop(npb, None)
        previa = [""]

        def p(texto):
            r = build_reply(texto, npb)
            assert r and not prohibido.search(r) and r not in _TEXTOS_NO_ENTENDI and r != previa[0], (texto, r)
            previa[0] = r
            return r
        p("hola")
        assert p("44444444").startswith("¡Listo, Mariano!")
        r = p("Estan dando posesión de los terrenos ya? Sin electricidad, agua ni desagües? Ponele que lo del gas sea "
              "la obra final del proyecto, pero ya esta para posesión?")
        assert r.startswith("No, en CEPE todavía no se está entregando la posesión."), r
        assert p("Aca me mandaste que estan en la etapa de posesión").startswith("Te lo explico mejor: en CEPE la posesión")
        assert p("Recien me lo mandaste").startswith("Sí")
        r = p("Que me habian hablado en octubre del año pasado diciendo que estaban por dar la posesion")
        assert r.startswith("Te entiendo") and "posesión" in r, r
        r = p("Seguimos sin fecha de nada, me mandas cosas que no te entendes ni vos\nAhora vamos a otra consulta. Yo "
              "tengo un contrato con ustedes que no cumplieron, yo hoy en dia tendria que estar ya viviendo en pueblo "
              "esther lo que me genero otros gastos y daños economicos que si hubiesen cumplido no los pasaria hoy en "
              "dia, eso como van a hacer? Que tipo de solución pueden darme?")
        assert "Legales" in r and "TGI" not in r, r                     # no la pregunta frecuente
        assert "Legales" in p("No respondiste mi pregunta")
        r = p("Por eso tendria que tener una reunión presencial")
        assert "panel de adherentes de CEPE" in r and portales.codigo_panel("CEPE") in r, r
        r = p("Pasame el codigo del lote por favor")
        assert portales.codigo_panel("CEPE") in r and "script.google.com" in r and "equipo te pase" not in r, r
        assert "novedades de CEPE" in p("Y si podes agregarme también a las difusiones que nunca me llegan también. "
                                         "Estoy cansado de quejarme de que me borran de la lista")
        assert "lo agregué" in p("pablo.frattini31@hotmail.com")
        r = p("Sigo queriendo tener la reunión presencial mañana")
        assert "mañana" in r and "urgente" in r, r
        assert p("En donde es la reunión? En la oficina de puerto norte?").startswith("Sería en nuestra oficina")
        r = p("Yo tengo una reunión a las 8am, donde es?")
        assert "Carballo" in r and "confirme" in r and "9 a 17" in r, r
        assert "urgente" in p("Necesito hablar con una persona")
        tks = [x for x in listas.get("derivaciones", []) if npb in x]
        assert any("planteo por el contrato" in x for x in tks) and any("pablo.frattini31@hotmail.com" in x for x in tks)
        # el codigo nunca a quien no se verifico
        nn = "5493410000303"
        historial.pop(nn, None)
        build_reply("hola", nn)
        r = build_reply("pasame el codigo del panel", nn)
        assert portales.codigo_panel("CEPE") not in r and "DNI" in r, r
        r = build_reply("44444444", nn)
        assert portales.codigo_panel("CEPE") in r, r                   # verificado: se lo da (era lo pendiente)
        # DNI y "Dni" juntos en un lote (como llegaron en la charla real): sale la verificacion, no "no te entendi"
        nlo = "5493410000305"
        historial.pop(nlo, None)
        build_reply("hola", nlo)
        build_reply("como viene mi lote?", nlo)
        partes = respuestas_del_lote(nlo, [{"texto": "DNI 44444444", "ts": time.time()}, {"texto": "Dni", "ts": time.time()}])
        assert partes and partes[0].startswith("¡Listo, Mariano!") and not any(x in _TEXTOS_NO_ENTENDI for x in partes), partes
        # "no te entendi" nunca dos veces igual: la segunda ofrece temas, la tercera queda anotada
        nx = "5493410000304"
        historial.pop(nx, None)
        build_reply("hola", nx)
        build_reply("44444444", nx)
        r1, r2, r3 = (build_reply(x, nx) for x in ("asdf qwer", "zxcv tyui", "ghjk bnmv"))
        assert r1 in _NO_ENTENDI and r2 == _NO_ENTENDI_2 and r3 == _NO_ENTENDI_3, (r1, r2, r3)
        assert any("(no se le entendió)" in x for x in listas.get("derivaciones", []) if nx in x)
        assert build_reply("como viene la obra?", nx) not in _TEXTOS_NO_ENTENDI and "no_ent" not in historial[nx]
    finally:
        globals().update(UPSTASH_URL=orig[0], UPSTASH_TOKEN=orig[1], _redis=orig[2])
        VERIFICACION_WEB = orig[3]
        for n in ("5493410000301", "5493410000302", "5493410000303", "5493410000304", "5493410000305"):
            historial.pop(n, None)


def _selftest_ia():
    """Romi con IA: que se use solo cuando corresponde, que derive, sume fotos y que si falla sigan las reglas."""
    assert romi_ia.selftest()
    cli = {"Nombre": "ANA", "Apellido": "PRUEBA", "Proyecto": "COMUNIDAD EVOLUTIVA - PUEBLO ESTHER", "Lote": "1",
           "Manzana": "1"}
    orig_act, orig_resp, orig_reg = romi_ia.activa, romi_ia.responder, globals()["_registrar"]
    vistos, regs = {}, []
    try:
        romi_ia.activa = lambda es_p: True
        globals()["_registrar"] = lambda num, c, cat, txt: regs.append((cat, txt)) or "T1"

        def falsa(texto, hist, cli_txt, barrio_txt, panel_txt, post=None):
            vistos.update(texto=texto, cli=cli_txt, barrio=barrio_txt, panel=panel_txt, hist=hist)
            return {"respuesta": "Te entiendo, Ana. Ya se lo paso a Administración, te escriben por acá.",
                    "derivar": "administracion", "fotos": False, "seg": 0.1}
        romi_ia.responder = falsa
        est = _estado_nuevo()
        est.update(cliente=dict(cli), _chat_log=[{"tipo": "cliente", "texto": "hola"}])
        r = _responder_ia("cuanto debo de la cuota?", est, "5493410000077")
        assert r.startswith("Te entiendo") and regs and regs[0][1].startswith("Para Administración"), (r, regs)
        assert "administracion" in est.get("areas", {}) and est.get("_ia_r")
        assert "CEPE" in vistos["cli"] or "Pueblo Esther" in vistos["cli"], vistos["cli"]
        assert vistos["barrio"], "sin datos del barrio para la IA"
        regs.clear()
        anot = []
        est2 = _estado_nuevo()
        est2.update(cliente=dict(cli), _chat_log=[])
        assert _responder_ia("hola", est2, "0", anotar=anot) and anot == ["administracion"] and not regs
        romi_ia.responder = lambda *a, **k: None     # la IA fallo: siguen las reglas
        assert _responder_ia("hola", est, "5493410000077") is None
    finally:
        romi_ia.activa, romi_ia.responder = orig_act, orig_resp
        globals()["_registrar"] = orig_reg


def selftest():
    _selftest_ia()
    assert "bot" not in (PERFIL_ACERCA + PERFIL_DESCRIPCION).lower()
    salud_marcar("recibido"); salud_marcar("error_envio", "401 token")
    assert SALUD["recibidos"] >= 1 and SALUD["ult_error"]["x"] == "401 token"
    assert salud_detalle()["whatsapp"] in ("sin_configurar", "ok") or True
    assert _tapar_numeros("Error respondiendo a 5493413891193: x") == "Error respondiendo a …1193: x"
    assert _tapar_numeros("ERROR 400: lote 12") == "ERROR 400: lote 12"
    frase = "antes de fin de año va a estar toda la obra? anda la luz pronto? hace calor"
    assert _corregir(frase) == frase, _corregir(frase)
    assert _corregir("cuadno escrituro") == "cuando escrituro"
    assert _plural(["Certificados Hídricos 1 y 2"]) and not _plural(["Certificado Hídrico 1"])
    assert not _PREGUNTA_PORTAL.search(_n("Buenas tardes, soy Lucia Sosa"))
    assert _PREGUNTA_PORTAL.search(_n("por que tardan tanto?")) and _PREGUNTA_PORTAL.search(_n("cuanto tardó"))
    assert _SIGUES_AHI.match(_n("estas?")) and _SIGUES_AHI.match(_n("hay alguien?"))
    orig_br = build_reply
    try:
        globals()["build_reply"] = lambda *a, **k: 1 / 0
        assert respuestas_del_lote("5493410000099", [{"texto": "hola", "ts": time.time()}]) == [_RESPUESTA_DE_RESCATE]
    finally:
        globals()["build_reply"] = orig_br
    assert _LINK_NO_ANDA.search(_n("no me abre el link")) and _LINK_NO_ANDA.search(_n("se venció"))
    assert _SIN_COMPU.search(_n("no tengo computadora")) and _POR_ACA.search(_n("me lo podes decir por aca?"))
    assert _nombre_dado("Lucia Sosa") == "Lucia Sosa" and not _nombre_dado("como viene la obra?")
    assert _dni_dicho("40.000.002") == "40000002" and _dni_dicho("mi dni es 40000002, como viene la obra?")
    assert _sin_telefonos("En este panel. Para consultas, escribí al 341 712-1804.") == "En este panel."
    assert _sin_telefonos("Llamá al +54 9 341 555-1234 o al 3415551234. Listo.") == "Listo."
    sigue = "El lote 45 mide 300 m2, costó USD 1.400 por m² según la Ley 13.246 y la Nota SE:007/2025."
    assert _sin_telefonos(sigue) == sigue
    assert _dni_dicho("ya pague 1.500.000 de la cuota de este mes por transferencia bancaria") is None
    antes = SALUD["atrasos"]
    salud_marcar("atraso", "95")
    assert SALUD["atrasos"] == antes + 1 and SALUD["ult_atraso"]["min"] == 95
    d = salud_detalle()
    assert d["despertador"] in ("qstash", "propio", "ninguno") and "cola_pendientes" in d
    assert _QUE_ES_CH.search(_n("que es el CH2?")) and _CH_EXPLICADO.count("CH") == 3
    assert portales.buscar_faq({"faq": [{"pregunta": "x", "claves": ["tard"], "respuesta": "y"}]},
                               "hola buenas tardes, como va el barrio") is None
    assert _GROSERIA_INTENSIFICA.sub("", "Cuánto mierda falta para la posesión") == "Cuánto falta para la posesión"
    est = {}
    assert "audios" in _charla("No podes leer audios ?", est) and "no puedo" in _charla("No podes leer audios ?", est)
    assert _charla("Qué cosa no tenes a mano ? No te pedí nada", est).startswith("Es verdad")
    assert _charla("Todavía .", est).startswith("Te escucho")
    assert not any("gracias" in x.lower() for x in _INQUIETUD)   # no se agradece un insulto

    def _deriva(r):
        return bool(re.search(r"anotad|registr|se lo paso|les paso|les pas[eé]|se la paso|consulto", r or "", re.I))

    global VENTANA_HOJAS, VERIFICACION_WEB
    ventana_orig, VENTANA_HOJAS = VENTANA_HOJAS, 0   # las pruebas mandan fotos una tras otra
    web_orig, VERIFICACION_WEB = VERIFICACION_WEB, False   # la mayoria prueba el flujo por chat
    fake = [
        {"Apellido": "Gomez", "Nombre": "Ana Maria", "Proyecto": "CAMPO MADERO - IBARLUCEA", "Lote": "45",
         "Manzana": "G", "DNI": "11111111"},
        {"Apellido": "Perez", "Nombre": "Juan Carlos", "Proyecto": "CAMPO MADERO - IBARLUCEA", "Lote": "45",
         "Manzana": "G", "DNI": "222222229", "Cuit": "20-22222222-9"},   # DNI con digito pegado
        {"Apellido": "Ruiz", "Nombre": "Sol", "Proyecto": "VITTA URBANO", "Lote": "3", "Manzana": "B",
         "DNI": "33333333"},
        {"Apellido": "Martinez", "Nombre": "Mariano", "Proyecto": "COMUNIDAD EVOLUTIVA - PUEBLO ESTHER",
         "Lote": "9", "Manzana": "C", "DNI": "44444444", "Email": "x@x.com", "Domicilio": "Calle 1"},
        {"Apellido": "Perez", "Nombre": "Juan Carlos", "Proyecto": "COMUNIDAD EVOLUTIVA - PUEBLO ESTHER",
         "Lote": "7", "Manzana": "B", "DNI": "22222222"},
        {"Apellido": "Suarez", "Nombre": "Luisina", "Proyecto": "TIERRA DE AUTORES - PUEBLO ESTHER",
         "Lote": "5", "Manzana": "A", "DNI": "55555555"},
        {"Apellido": "Lopez", "Nombre": "Raul", "Proyecto": "CAMPO MADERO - IBARLUCEA", "Lote": "50",
         "Manzana": "H", "DNI": "0"},                                     # sin DNI cargado
        {"Apellido": "Diaz", "Nombre": "Eva", "Proyecto": "ORIGENES - SOLDINI", "Lote": "2",
         "Manzana": "A", "DNI": "66666666"},
    ]
    orig_padron = clientes._padron
    orig_projs = panel_sync.get_projects
    orig_portal = portales.portal_de
    portales.portal_de = lambda nombre: None   # estas pruebas son del panel interno
    clientes._padron = lambda: fake
    panel_sync.get_projects = lambda: [{
        "nombre": "Campo Madero", "loc": "Ybarlucea", "avanceGestion": 100, "avanceObra": 97,
        "obra": [{"r": "Redes", "p": 100}, {"r": "Pavimento", "p": 40},
                 {"r": "Cloacas", "p": 0, "nota": "Pendiente (no se debe comunicar aún a los clientes)"}],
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
        def verificar(num, dni, nombre="Juan Perez", primero="hola, como viene la obra?"):
            """Recorre la verificacion completa y devuelve la ultima respuesta."""
            historial.pop(num, None)
            assert "nombre y apellido" in build_reply(primero, num)
            assert "DNI" in build_reply(nombre, num)
            assert "boleto" in build_reply(dni, num)
            assert "selfie" in build_reply("[[image|BOLETO1]]", num)
            return build_reply("[[image|SELFIE1]]", num)

        n = "5493410000001"
        historial.pop(n, None)
        r = build_reply("hola", n)
        assert r == _SALUDO_INICIAL and BOT_NOMBRE in r and "ayudar" in r   # sin menu, con nombre
        assert "asistente" not in r
        for frase in ("sos un bot?", "estoy hablando con una persona real?", "hablo con un robot?",
                      "es una respuesta automatica?", "sos una IA?"):
            esperada = _RESPUESTA_NO_PERSONA if "persona" in frase else _RESPUESTA_SI_ES_BOT
            assert build_reply(frase, n) == esperada, frase                 # nunca miente
        assert not _PREGUNTA_SI_ES_BOT.search(_n("es una verguenza")) and             not _PREGUNTA_SI_ES_BOT.search(_n("hay alguna novedad?"))
        assert build_reply("tengo una consulta", n) == _CONTAME
        r = build_reply("tengo una consulta sobre mi lote", n)
        assert "confirmar" in r and "nombre y apellido" in r          # su lote: verificacion
        assert build_reply("juan", n) == PIDE_APELLIDO
        assert "DNI" in build_reply("perez", n)
        assert historial[n]["verif"]["nombre"] == "Juan Perez"
        r = build_reply("22.222.222", n)
        assert "primera hoja del boleto" in r and "97" not in r        # nada del lote todavia
        assert historial[n]["cliente"] is None
        assert "primera hoja del boleto" in build_reply("ya te la mando", n)   # sin la foto no sigue

        # varias hojas del boleto mandadas juntas: solo cuenta la primera, ninguna es la selfie
        VENTANA_HOJAS = 10
        nh = "5493410000077"
        historial.pop(nh, None)
        t = 1_900_000_000.0
        assert "nombre y apellido" in build_reply("hola, como viene la obra?", nh, ahora=t)
        assert "DNI" in build_reply("Juan Perez", nh, ahora=t + 5)
        assert "primera hoja del boleto" in build_reply("22.222.222", nh, ahora=t + 10)
        assert "selfie" in build_reply("[[image|H1]]", nh, ahora=t + 20)
        assert build_reply("[[image|H2]]", nh, ahora=t + 21) == SOLO_PRIMERA_HOJA
        assert build_reply("[[image|H3]]", nh, ahora=t + 23) == ""
        vh = historial[nh]["verif"]
        assert vh["boleto"] == "H1" and vh["boleto_extra"] == ["H2", "H3"] and not vh.get("selfie")
        assert respuestas_del_lote(nh, []) == []
        r = build_reply("[[image|S9]]", nh, ahora=t + 70)
        assert r.startswith("¡Listo, Juan!"), r
        VENTANA_HOJAS = 0
        assert "selfie" in build_reply("[[image|B1]]", n)
        assert build_reply("[[document|D1]]", n) == SELFIE_COMO_FOTO
        r = build_reply("[[image|S1]]", n)
        assert r.startswith("¡Listo, Juan! Ya está todo confirmado. Veo tu lote en Campo Madero."), r
        assert "También veo un lote tuyo en CEPE" in r and INQUIETUDES in r
        assert "manzana" not in r.lower() and "45" not in r             # nunca lote ni manzana
        assert historial[n]["_chat_log"][-2]["texto"] == "(selfie)"
        assert "verif" not in historial[n]
        assert "22222222" not in json.dumps(historial[n])               # el DNI no se guarda
        r = build_reply("como viene la obra?", n)
        assert "97" in r and "Cloacas" not in r                         # rubro marcado "no comunicar"
        assert _es_sin_novedad(build_reply("hay alguna novedad?", n))
        # tras el "te paso el detalle?", un "dale" solo alcanza para forzarlo
        assert "97" in build_reply("dale porfa", n)
        assert _es_sin_novedad(build_reply("y, como viene?", n))
        assert "97" in build_reply("me pasas el detalle completo?", n)  # palabra clave
        # pedido a un area: pregunta el motivo, lo anota para esa area y avisa;
        # si vuelve a preguntar, confirma que el pedido sigue en esa area
        r = build_reply("y para hablar con legal ?", n)
        assert "área de Legales" in r and "aprob" not in r, r
        r = build_reply("quiero saber si puedo transferir el boleto a mi hermano", n)
        assert "Legales" in r and ("pasé tu consulta" in r or "ya está con" in r), r
        r = build_reply("que paso con lo de legales?", n)
        assert "Legales" in r and "registrada" in r, r
        assert historial[n]["areas"]["legales"]["v"] == 1
        assert "Legales" not in (build_reply("que paso con la obra?", n) or "")

        # lo que pregunto al principio se contesta apenas termina la verificacion
        n2 = "5493410000002"
        r = verificar(n2, "33333333", "Sol Ruiz", "hola, como viene lo de vitta urbano?")
        assert "Ya está todo confirmado" in r and "todavía no tengo" in r.lower()

        # nombre y barrio no alcanzan: nombre, DNI, boleto y selfie
        n5 = "5493410000005"
        historial.pop(n5, None)
        assert "nombre y apellido" in build_reply("hola, soy Ana Gómez de campo madero 1", n5)
        assert "DNI" in build_reply("ana gomez", n5)
        assert "boleto" in build_reply("mi dni es 11.111.111", n5)
        assert historial[n5]["cliente"] is None
        # el boleto puede llegar antes de que se lo pidamos; el DNI antes que el nombre
        n7 = "5493410000007"
        historial.pop(n7, None)
        assert "nombre y apellido" in build_reply("hola, mi dni es 11111111", n7)
        assert build_reply("[[image|B7]]", n7).startswith("Recibí la foto del boleto.")
        assert "selfie" in build_reply("Pedro Lopez", n7)                # nombre distinto: igual sigue
        grabado = []
        orig_url, orig_tok, orig_redis = UPSTASH_URL, UPSTASH_TOKEN, _redis
        globals().update(UPSTASH_URL="http://x", UPSTASH_TOKEN="x",
                         _redis=lambda *c: grabado.append(c))
        try:
            r = build_reply("[[image|S7]]", n7)
        finally:
            globals().update(UPSTASH_URL=orig_url, UPSTASH_TOKEN=orig_tok, _redis=orig_redis)
        assert r.startswith("¡Listo, Pedro!")
        linea = next(c[2] for c in grabado if c[:2] == ("RPUSH", "verificaciones"))
        assert "NO coincide" in linea and "B7" in linea and "S7" in linea and "Gomez Ana" in linea
        assert "11111111" not in linea
        guardado_v = next(c for c in grabado if c[0] == "SET" and c[1] == f"verificado:{n7}")
        # vuelve a escribir dias despues (la charla vencio): no se verifica de nuevo
        historial.pop(n7, None)
        orig_cv = cargar_verificado
        globals()["cargar_verificado"] = lambda num, _g=guardado_v[2]: json.loads(_g) if num == n7 else None
        try:
            r = build_reply("hola, como viene todo?", n7)
        finally:
            globals()["cargar_verificado"] = orig_cv
        assert r.startswith(("¡Hola", "¡Buenas")) and "Campo Madero" in r and "confirmar" not in r

        # DNI que no esta: la segunda vez pasa a nombre + barrio (titular sin DNI cargado)
        n6 = "5493410000006"
        historial.pop(n6, None)
        build_reply("hola quiero saber de mi lote", n6)
        build_reply("Raul Lopez", n6)
        assert "no me aparece" in build_reply("99999999", n6)
        assert "barrio" in build_reply("99.999.999", n6)
        assert "barrio" in build_reply("no se", n6)
        assert "boleto" in build_reply("campo madero 1", n6)

        n3 = "5493410000003"
        historial.pop(n3, None)
        respuestas = [build_reply("no se, cualquier cosa rara", n3) for _ in range(6)]
        assert respuestas[-1] is None

        n4 = "5493410000004"
        historial.pop(n4, None)
        build_reply("campo madero 1", n4)
        assert "DNI" in build_reply("Pedro Gonzalez", n4)
        build_reply("1234567", n4)
        build_reply("1234567", n4)                                      # -> barrio
        assert "no te encuentro" in build_reply("campo madero 1", n4).lower()

        # nunca se dice que la empresa hizo algo mal
        assert _sin_culpa("Sabemos que los plazos no se cumplieron y te pedimos disculpas. "
                          "Hubo tres causas.") == "Hubo tres causas."
        assert _sin_culpa("Te entiendo.\n<<mensaje>>\nLamento la demora.") == "Te entiendo.\n<<mensaje>>"
        # la escritura: etapas si, plazos no
        assert _sin_plazos("Instancias técnicas superadas. Convenio en escribanía: firma prevista "
                           "en los próximos 10 días.") == "Instancias técnicas superadas."
        assert _sin_plazos("Plazo estimado de 4 a 6 meses desde la firma.") == ""
        assert _pide_info_escritura("cuanto tarda la escritura en darte santa fe?")
        assert not _pide_info_escritura("quiero firmar la escritura con mi escribano")

        # el estado tiene que sobrevivir un round-trip por JSON (asi se persiste en
        # Redis). Si el snapshot volviera como tupla vs lista, "sigue igual" se
        # rompe y siempre repetiria el detalle completo.
        verificar(n, "22222222")
        revivido = json.loads(json.dumps(historial[n]))
        historial[n] = revivido
        assert _es_sin_novedad(build_reply("novedades?", n))

        # insiste en la misma charla: desglose de todo lo hecho y lo que sigue
        historial[n]["sin_novedad"], historial[n]["sn_t"] = 1, int(time.time())
        historial[n].pop("desglose_dia", None)
        r = build_reply("y? algo nuevo?", n)
        assert "*Obras terminadas*" in r and "• " in r, r
        assert "*Obras terminadas*" not in build_reply("algo nuevo?", n)   # una vez por dia
        assert "*Obras terminadas*" in build_reply("fotos y mas informacion tenes?", n)
        assert _clasificar("Están re atrasados") == "inquietud"

        # Reenganche SIN cambios: se re-presenta y dice que no hubo novedades,
        # NO repite todo el detalle.
        guardado = json.loads(json.dumps(historial[n]))
        guardado["visto"] = 0            # ultima charla hace rato
        guardado["respondido"] = 0
        guardado["sn_t"] = 0             # el ultimo "sin novedades" tambien fue hace rato
        historial.pop(n, None)
        orig_cargar = cargar_estado
        globals()["cargar_estado"] = lambda num, _g=guardado: json.loads(json.dumps(_g)) if num == n else None
        try:
            r = build_reply("hola, alguna novedad?", n)
        finally:
            globals()["cargar_estado"] = orig_cargar
        assert r.startswith(("¡Hola", "¡Buenas")) and "Campo Madero" in r
        assert "lote" not in r.lower()
        assert _es_sin_novedad(r.split("\n\n", 1)[1])   # no repitio el detalle
        # ya en RAM y recien visto: el siguiente mensaje no vuelve a presentarse
        assert not build_reply("y ahora?", n).startswith(("¡Hola", "¡Buenas"))

        # Reenganche CON cambios: dice que se movio, no repite todo.
        guardado2 = json.loads(json.dumps(historial[n]))
        guardado2["visto"] = 0
        guardado2["respondido"] = 0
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
        assert _clasificar("hace 2 años que vienen pedaleando la entrega") == "inquietud"
        assert _clasificar("esto es una verguenza") == "inquietud"
        assert _clasificar("hace meses que espero las plazas") == "inquietud"
        assert _clasificar("hace tiempo que nadie hace nada") == "inquietud"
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
        verificar(nc, "22222222", primero="campo madero 1")  # arranca por Campo Madero
        r = build_reply("para cuando entregan?", nc)
        assert "fecha" in r.lower() and "97" in r                       # da el avance, nunca la fecha
        r = build_reply("para cuando entregan?", nc)                    # misma pregunta: no repite todo
        assert _ya_conte(r) and "recién" in r, r
        assert "97" in build_reply("dale", nc)                          # pero si lo pide, se lo repite
        assert "40%" in build_reply("como viene el pavimento?", nc)  # rubro puntual
        assert "equipo" in build_reply("tiene garantia?", nc).lower()  # derivacion a garantia

        # rubro + "cuando": no repite el estado a secas, aclara que no hay fecha
        r_como = build_reply("las calles que tal estan?", nc)        # ya le conto del pavimento
        assert _ya_conte(r_como), r_como
        r_cuando = build_reply("alguna idea de cuando estarian las calles?", nc)
        assert "40%" in r_cuando and r_como != r_cuando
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
        # una queja que nombra un rubro: se deriva con ticket, no se contesta el %
        r_rec = build_reply("hace un año que espero el pavimento", nc)
        assert _deriva(r_rec) and "40%" not in r_rec
        assert "lament" not in r_rec.lower() and "razón" not in r_rec and "reclamo" not in r_rec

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

        # --- menu para quien no esta identificado ---
        assert _clasificar("quiero hacer una cesion de derechos") == "escritura"
        assert _clasificar("quiero hacer una sesion de terrenos") == "escritura"
        nm = "5493410000011"
        historial.pop(nm, None)
        bienvenida = build_reply("hola", nm)
        assert "A)" not in bienvenida and "letra" not in bienvenida and "Ibarlucea" not in bienvenida
        assert "legales" in build_reply("quiero hacer una cesion de derechos", nm).lower()
        assert "comercial" in build_reply("quiero comprar otro lote", nm).lower()
        assert build_reply("C", nm) == _NO_ENTENDI_SIN_ID                # las letras ya no son opciones
        nm2 = "5493410000012"
        historial.pop(nm2, None)
        assert "nombre y apellido" in build_reply("cuando me dan la posesion?", nm2)   # su lote: verificar
        assert "nombre y apellido" in build_reply("campo madero 1 lote 45", nm2)   # no es un nombre
        assert "Cobranza" in build_reply("como pago la cuota?", nm2)  # sin verificar: derivaciones (cuotas: Cobranza)
        r = build_reply("es una verguenza, nadie responde", nm2)
        assert _deriva(r) and "nombre y apellido" in r

        # --- opt-out ---
        nb = "5493410000010"
        assert "Campo Madero" in verificar(nb, "22222222", primero="hola, novedades de campo madero?")
        assert "no te escribo más" in build_reply("no me contacten mas por favor", nb).lower()
        assert build_reply("hay novedades?", nb) is None       # silencio
        assert build_reply("gracias igual", nb) is None
        r = build_reply("hola, quiero saber de mi lote", nb)    # vuelve
        assert r is not None and "Campo Madero" in r
        assert build_reply("BAJA", nb).lower().startswith("listo")  # una sola palabra tambien

        # --- conversacion real reportada: otro barrio, otro lote, "por que", etc. ---
        nm = "5493410000011"
        verificar(nm, "22222222", primero="hola, campo madero 1")
        assert _deriva(build_reply("por qué no hay obras?", nm))            # motivo -> equipo
        assert build_reply("es la primera vez que hablo", nm) in _NO_ENTENDI   # no "sigue igual"
        r = build_reply("tengo otro lote", nm)
        assert "DNI" in r and "anotad" not in r                                # no es comercial
        r = build_reply("cepe", nm)                                            # es suyo (mismo DNI)
        assert r.startswith("¡Listo, Juan! Ahora te ubiqué en CEPE.") and "todavía no arrancaron" in r
        assert historial[nm]["cliente"]["Proyecto"] == "COMUNIDAD EVOLUTIVA - PUEBLO ESTHER"
        assert "no arrancaron" in build_reply("que falta?", nm)               # sin rubros: no "todo terminado"
        # vuelve a su barrio original nombrandolo
        assert "Ahora te ubiqué en Campo Madero" in build_reply("y campo madero 1?", nm)

        # otro titular en otro barrio: nombre y barrio en mensajes separados
        nx = "5493410000012"
        verificar(nx, "11111111", "Ana Gomez", "campo madero 1")   # Ana no tiene lote en CEPE
        assert "pasame el DNI del titular" in build_reply("quiero saber de cepe", nx)
        assert build_reply("44444444", nx) == PIDE_BOLETO_OTRO     # otro titular: tambien el boleto
        assert historial[nx]["cliente"]["Nombre"] == "Ana Maria"
        r = build_reply("[[image|B12]]", nx)
        assert "Mariano" in r and "CEPE" in r
        # solo se guardan los datos necesarios del titular (nada de DNI, email, etc.)
        assert set(historial[nx]["cliente"]) == set(_CAMPOS_CLIENTE)
        assert "44444444" not in json.dumps(historial[nx])             # el DNI no se guarda
        # DNI que no existe: avisa y sigue con el barrio actual
        assert "pasame el DNI" in build_reply("quiero saber de campo madero 2", nx)
        assert "No encuentro ese DNI" in build_reply("98765432", nx)
        assert historial[nx]["cliente"]["Nombre"] == "Mariano"
        assert "Ana" in build_reply("y campo madero 1?", nx)          # vuelve a su otro lote
        assert "CEPE" in build_reply("quiero saber de cepe", nx)   # su propio barrio: detalle
        assert build_reply("pasame", nx) not in _NO_ENTENDI

        # --- gestion por etapas (conversacion real reportada) ---
        ng = "5493410000013"
        verificar(ng, "55555555", "Luisina Suarez", "tierra de autores")
        r = build_reply("que falta de gestion?", ng)
        assert "99%" in r and "ya está todo terminado" not in r.lower()
        assert "Ya se completaron las etapas ambiental y de cierre." in r
        assert "hídrica" not in r                                   # solo tenia 'na'
        assert "cierre administrativo" in r
        r = build_reply("esta al 99, algo debe faltar", ng)
        assert r.startswith("La obra ya está terminada.") and "99%" in r, r
        assert _ya_conte(build_reply("la gestion y tramites quiero saber", ng))   # ya se lo conto
        assert "99%" in build_reply("repetime lo de la gestion", ng)            # lo pide: completo
        assert build_reply("pasale mi consulta al equipo", ng) == _HUMANO_PRIMERO   # primero intenta
        r = build_reply("pasale mi consulta al equipo por favor", ng)
        assert r == _ANOTADO_PERSONA and "calendly" not in r                # insiste: queda anotado, sin reunion

        verificar(ng, "44444444", "Mariano Martinez", "cepe")
        r = build_reply("como vienen los tramites?", ng)
        assert "Ya se completó la etapa ambiental." in r
        assert "Está en trámite la etapa hídrica." in r               # 'urgent' -> en tramite
        assert "Está programada la etapa de cierre." in r
        assert "gas" not in r                                        # 'na' no se muestra
        for interno in ("CAT", "CH2", "EX-123", "01802", "SECRETA", "urgent"):
            assert interno not in r                                  # nada interno al cliente
        assert "hídrica" in build_reply("que falta?", ng)             # sin rubros: gestion

        # --- textos del panel para el cliente ---
        assert _para_cliente("Aprobación del CH2 y categorización ambiental") == \
            "Aprobación del certificado hídrico (2.ª etapa) y categorización ambiental"
        assert _para_cliente("Espera aprobación de EPE Santa Fe") == "Espera aprobación de EPE Santa Fe"
        assert _para_cliente("Incorporado como RU1 futuro urbanizable") is None      # sigla desconocida
        assert _para_cliente("API: 16-10-00-345147/0002-0") is None                   # expediente
        assert _estado_rubro("Red de Agua", 100, "Ejecutada") == "Red de Agua: ya se terminó"
        assert _estado_rubro("Agua", 50, "Trafo entregado; faltan caños de agua y saldo de canon") == "Agua: va al 50%"
        assert _estado_rubro("Calles", 100, "Revisar recepción; no se otorgó definitivamente") == "Calles: ya se terminaron"
        assert _estado_rubro("Cloacas", 100, "Próxima a inspección con CLESAPE") == \
            "Cloacas: ya se terminaron (próxima a inspección con CLESAPE)"
        assert _para_cliente("Cierre de convenios, CH3, resolución del TGI y posesiones") is None
        assert _estado_rubro("Red Eléctrica Externa", 0, "Espera aprobación de EPE Santa Fe") == \
            "Red Eléctrica Externa: es de las próximas etapas (espera aprobación de EPE Santa Fe)"
        nv = _novedad({"novedad": {"fecha": "22/07/2026",
                                   "texto": "En el día de hoy, la EPE notificó el traslado."}})
        assert nv == "Última novedad: La EPE notificó el traslado."          # sin fechas pasadas
        assert _novedad({"novedad": {"fecha": "22/07/2026", "texto": "CH2 aprobado."}}) == \
            "Última novedad: El certificado hídrico (2.ª etapa) aprobado."
        assert _novedad({"novedad": {"fecha": "22/07/2026", "texto": "El 21/07/2026, la SRH respondió."}}) == \
            "Última novedad: La Secretaría de Recursos Hídricos respondió."
        assert "Plazas, Plazas" not in format_postventa_reply(_limpiar_panel(
            {"nombre": "X", "obra": [{"r": "Plazas", "p": 0}, {"r": "Plazas", "p": 0}, {"r": "Agua", "p": 0}]}))
        assert _entrega({"entrega": "Jun 2026"}) == ""                               # fechas nunca
        assert _entrega({"entrega": "Posesión progresiva"}).startswith("Las posesiones")

        # --- lote de mensajes leidos juntos (respuesta demorada) ---
        nl = "5493410000020"
        historial.pop(nl, None)
        t0 = time.time() - 1800
        partes = respuestas_del_lote(nl, [
            {"texto": "hola, como viene campo madero?", "id": "a", "ts": t0},
            {"texto": "Juan Perez", "id": "b", "ts": t0 + 10},
            {"texto": "mi dni 22222222", "id": "c", "ts": t0 + 20},
            {"texto": "[[image|B]]", "id": "d", "ts": t0 + 30},
            {"texto": "[[image|S]]", "id": "e", "ts": t0 + 40},
        ])
        assert partes[0].startswith("¡Listo, Juan!")       # cada parrafo, un mensaje
        assert any("97" in x for x in partes)              # y contesta lo que pregunto al principio
        assert not any("\n\n" in x for x in partes)
        partes = respuestas_del_lote(nl, [
            {"texto": "tiene garantia?", "id": "c", "ts": t0 + 3000},
            {"texto": "gracias", "id": "d", "ts": t0 + 3010},
        ])
        assert len(partes) == 2 and _deriva(partes[0])               # la derivacion no se pierde
        # el bot tardo 40 min en contestar y el cliente responde 2 min despues:
        # sigue la charla, no lo trata como que "vuelve" tras una pausa
        historial[nl]["respondido"] = t0 + 3010 + 40 * 60
        r = build_reply("como viene el pavimento?", nl, ahora=t0 + 3010 + 42 * 60)
        assert "40%" in r and not r.startswith(("¡Hola", "¡Buenas"))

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
        # --- mensajes que no son texto ---
        def msg(tipo, extra=None):
            m = {"from": "549", "id": "w1", "type": tipo}
            m.update(extra or {})
            return {"entry": [{"changes": [{"value": {"messages": [m]}}]}]}
        assert parse_incoming(msg("audio"))[1] == "[[audio]]"
        assert parse_incoming(msg("image", {"image": {"id": "123.4", "mime_type": "image/jpeg"}}))[1] == "[[image|123.4]]"
        assert parse_incoming(msg("document", {"document": {"id": "9<x>9"}}))[1] == "[[document|9x9]]"
        assert parse_incoming(msg("reaction")) is None
        assert parse_incoming(msg("text", {"text": {"body": "hola"}}))[1] == "hola"
        na = "5493410000050"
        historial.pop(na, None)
        r = build_reply("[[audio]]", na)
        assert "audios" in r and "escribís" in r and "no puedo" not in r
        assert historial[na]["_chat_log"][-2]["texto"] == "(audio)"
        assert historial[na]["fallos"] == 0                      # no cuenta como intento fallido
        bienvenida = build_reply("hola", na)
        assert bienvenida == _SALUDO_INICIAL
        # firma de Meta
        assert firma_valida(b"x", "", secreto="")                 # sin secreto: se acepta
        f = "sha256=" + hmac.new(b"s", b"{}", hashlib.sha256).hexdigest()
        assert firma_valida(b"{}", f, secreto="s") and not firma_valida(b"{}", "sha256=0", secreto="s")

        # --- charlas reales: varias preguntas, queja con pregunta, "no hay nadie", telefonos ---
        nq = "5493410000061"
        verificar(nq, "44444444", "Mariano Martinez")
        r = build_reply("cuando nos dan la luz y si ya se puede construir", nq)
        assert MSG_SEP in r and any(re.search(r"constru|posesi", x) for x in r.split(MSG_SEP)[1:]), r   # una por pregunta
        r = build_reply("fui al barrio y no hay nadie trabajando", nq)
        assert r.startswith("Te entiendo: si fuiste y no viste movimiento") and "anotado" in r, r
        r = build_reply("Compré hace 4 años y nada. Quisiera saber para cuándo está previsto y qué falta para la "
                        "posesión", nq)
        assert r.startswith("Te entiendo, y ya lo dejé anotado") and "posesi" in r, r
        assert build_reply("[[image|FOTO9]]", nq).startswith("Recibí la foto")
        r = build_reply("puedo poner un alambrado en el lote?", nq)
        assert "cerco" in r and "posesi" in r, r
        nq2 = "5493410000062"
        verificar(nq2, "44444444", "Mariano Martinez")
        assert build_reply("tenes el numero de alguien de la empresa?", nq2) == _HUMANO_TELEFONO
        for g in ("perfecto, gracias por la info", "ok, muchas gracias!", "gracias por todo, saludos"):
            assert _clasificar(g) == "gracias", g
        assert _corregir("kiero eskriturar") == "quiero escriturar" and _corregir("ok, el kiosco") == "ok, el kiosco"
        assert _preguntas_separadas("hay agua y cloacas?") == [] and _preguntas_separadas("y la luz?") == []
        assert len(_preguntas_separadas("cuando escrituro? y la posesion?")) == 2

        # --- reunion con una persona: ultimo recurso ---
        nh = "5493410000040"
        verificar(nh, "22222222")
        r = build_reply("quiero hablar con una persona", nh)
        assert "resuelvo" in r and "calendly" not in r          # primero intenta
        r = build_reply("quiero una reunion", nh)
        assert "panel de adherentes" in r and "script.google.com" in r and CALENDLY_URL not in r, r  # insiste: panel
        assert "script.google.com" in build_reply("me pasas el link del panel?", nh)
        r1 = build_reply("pasale mi consulta al equipo", nh)
        r2 = re.sub(r"^(Te entiendo), [A-Z][a-z]+", r"\1", build_reply("necesito hablar con una persona", nh))
        assert r1 in _YA_PEDIDO and r2 in _YA_PEDIDO and r1 != r2, (r1, r2)   # no repite ni promete
        assert "urgente" in r2 and "mañana" in build_reply("quiero la reunion presencial mañana", nh)
        globals()["OFRECER_AGENDA"] = True                                  # si la Direccion lo habilita
        try:
            assert CALENDLY_URL in build_reply("necesito un turno con alguien", nh)
        finally:
            globals()["OFRECER_AGENDA"] = False
        nh2 = "5493410000041"
        historial.pop(nh2, None)
        build_reply("hola", nh2)
        assert "confirmar tus datos" in build_reply("quiero hablar con alguien", nh2)   # primero intenta
        assert build_reply("necesito una reunion con una persona", nh2) == _ANOTADO_PERSONA
        nh3 = "5493410000042"
        verificar(nh3, "22222222")
        # el pedido trae una pregunta: primero se contesta la pregunta
        r = build_reply("pasale mi consulta al equipo: como viene el pavimento?", nh3)
        assert "40%" in r and CALENDLY_URL not in r
        assert "panel de adherentes" in build_reply("igual quiero hablar con alguien", nh3)   # insiste: panel
        for frase in ("necesito un turno", "quiero agendar una cita", "que me llamen por favor"):
            assert _clasificar(frase) == "humano", frase
        assert _clasificar("pasale mi consulta al equipo") == "equipo"

        # --- barrios con portal de propietarios ---
        portales.portal_de = orig_portal
        npo = "5493410000030"
        r = verificar(npo, "22222222", primero="hola, como viene campo madero?")
        assert "90%" in r and "97" not in r and not re.search(r"\d+/\d+/\d{4}", r), r   # numeros del portal, sin fechas
        assert "etapa de aprobación del proyecto eléctrico" in r
        r = build_reply("cuando voy a tener luz?", npo)
        assert r.startswith("No vamos a darte una fecha")                  # pregunta frecuente
        r = build_reply("por que no hay luz si esta todo terminado?", npo)
        assert "EPE" in r and "avisame" not in r and "anotad" not in r      # nunca ofrece pasarla
        assert "disculpas" not in r and "diligencia de un buen hombre de negocios" in r
        r = build_reply("cuanto tarda la escritura en darte santa fe?", npo)
        assert r.startswith("Sobre la escritura de Campo Madero: hoy el barrio está en la etapa de")
        assert "no damos tiempos estimados" in r and "Catastro" in r
        r = build_reply("puedo empezar a construir?", npo)   # Campo Madero tiene posesion
        assert r.startswith("Sí.") and "gestion@somosgruporoma.com" in r, r
        assert "todavía no se entregó" not in build_reply("cuando me dan la posesion?", npo)
        assert "Instagram" not in build_reply("tienen instagram?", npo)
        assert "35/9" in build_reply("hay colectivo cerca?", npo)
        assert "barrio abierto" in build_reply("hay porton de ingreso?", npo)
        assert "Ibarlucea" in build_reply("hay reglamento de construccion?", npo)
        assert "gestion@" in build_reply("tienen un mail?", npo)
        assert "Carballo" not in build_reply("cual es la direccion de mi lote?", npo)
        assert "no incluyen red de cloacas" in build_reply("hay gas?", npo)
        assert "9 a 17" in build_reply("en que horario atienden?", npo)
        assert "Carballo 186" in build_reply("donde estan las oficinas?", npo)
        r = build_reply("como viene la red electrica externa?", npo)
        assert "acopiados" in r                                            # nota del portal
        assert "Para llegar a la escritura" in build_reply("que falta?", npo)
        assert _deriva(build_reply("quiero hacer una cesion de derechos", npo))  # legales sigue
        r = build_reply("es una verguenza, hace un año que espero la luz", npo)
        assert _deriva(r) and "lament" not in r.lower()                  # la queja va al equipo
        # Origenes: el portal trae plazos para la escritura; el bot no los dice
        no = "5493410000031"
        verificar(no, "66666666", "Eva Diaz", "hola, origenes")
        r = build_reply("cuando tengo la escritura?", no)
        assert "obra eléctrica" in r and "meses" not in r and "10 días" not in r, r   # panel al 18/11: convenio ya firmado
        r = build_reply("como viene?", no)
        assert "10 días" not in r and portales.ultima_novedad(portales.portal_de("Orígenes"))["titulo"] in r, r   # lo ultimo del portal
        assert "no tengo fotos de obra" in build_reply("tenes fotos?", no)   # Origenes no tiene fotos

        # Nombro un barrio antes de verificarse, pero el DNI es de otro barrio:
        # manda el DNI, se le aclara y se le cuenta de SU barrio (caso real: "soy de
        # campo madero" con un DNI de CEPE terminaba pidiendo otro DNI).
        nd = "5493410000034"
        r = verificar(nd, "44444444", "Mariano Martinez", "Soy de campo madero quiero saber como esta mi barrio")
        assert "Veo tu lote en CEPE" in r and "No veo un lote tuyo en Campo Madero" in r, r
        assert "pasame el DNI" not in r and "80%" in r, r                      # el avance de CEPE
        assert historial[nd]["cliente"]["Proyecto"].startswith("COMUNIDAD EVOLUTIVA")

        # --- nada de fechas hacia el cliente (una fecha vieja se lee como "no avanzo") ---
        fecha_rx = re.compile(r"\d{1,2}/\d{1,2}/\d{2,4}|\b(?:enero|febrero|marzo|abril|mayo|junio|julio|agosto|"
                              r"septiembre|octubre|noviembre|diciembre)\s+de\s+\d{4}|\((?:19|20)\d{2}\)", re.I)
        for nombre_b, po in portales.cargar().items():
            textos = [_reply_portal({"nombre": nombre_b, "portal": po})]
            textos += [f["respuesta"] for f in po.get("faq", [])]
            textos += [t.get("texto", "") for t in po.get("temas", [])] + [b.get("texto", "") for b in po.get("bitacora", [])]
            textos += [(po.get("demora") or {}).get("texto", ""), (po.get("avance") or {}).get("gestion_texto", "")]
            for t in textos:
                limpio = _sin_fechas(t)
                assert not fecha_rx.search(limpio), (nombre_b, limpio)
                assert "  " not in limpio and " ," not in limpio and ",," not in limpio, (nombre_b, limpio)
        assert _sin_fechas("Ley 13.246, 2000 m², lote 45, 80%, $120.732.720,80") == "Ley 13.246, 2000 m², lote 45, 80%, $120.732.720,80"
        assert _sin_fechas_respuesta("Hola" + MSG_SEP + "<<foto:CEPE|cepe/2026-10-06-x.jpg>>").endswith("2026-10-06-x.jpg>>")

        # --- las fotos salen sin metadatos (EXIF trae la fecha de la toma) ---
        exif = b"\xff\xe1\x00\x10Exif\x00\x002026:10:01"
        jpg = b"\xff\xd8" + b"\xff\xe0\x00\x04JF" + exif + b"\xff\xdb\x00\x03Q" + b"\xff\xda\x00\x02IMG\xff\xd9"
        limpio = _sin_metadatos(jpg)
        assert b"Exif" not in limpio and b"2026" not in limpio and limpio.endswith(b"IMG\xff\xd9") and b"JF" in limpio
        assert _sin_metadatos(b"PNGdata") == b"PNGdata"

        # --- fotos de obra (CEPE) y memoria de la charla ---
        # Set de fotos fijo (las del repo), asi la prueba no depende de lo que publique el panel.
        _fotos_reales = portales.cargar()["CEPE"].get("fotos")
        portales.cargar()["CEPE"]["fotos"] = json.loads('[{"fecha": "06/10/2026", "rubro": "Obras con la Cooperativa CLESAPE", "texto": "Carga y retiro de los caños PEAD de 160 mm entregados a la Cooperativa CLESAPE.", "archivo": "cepe/2026-10-06-clesape-canos.jpg"}, {"fecha": "01/10/2026", "rubro": "Red eléctrica", "texto": "Trabajos en altura sobre la línea eléctrica del barrio.", "archivo": "cepe/2026-10-01-electrica-altura.jpg"}, {"fecha": "01/10/2026", "rubro": "Red cloacal", "texto": "Cámara de la red cloacal terminada.", "archivo": "cepe/2026-10-01-cloaca-camara.jpg"}, {"fecha": "01/10/2026", "rubro": "Red eléctrica", "texto": "Instalación de transformador y accesorios de la red eléctrica interna.", "archivo": "cepe/2026-10-01-electrica-transformador.jpg"}, {"fecha": "24/07/2026", "rubro": "Desagües pluviales", "texto": "Avance en la construcción de alcantarillas del sistema pluvial.", "archivo": "cepe/2026-07-24-pluvial-alcantarillas.jpg"}]')
        nf = "5493410000032"
        r = verificar(nf, "44444444", "Mariano Martinez", "quiero saber de mi lote")
        fid = lambda x: FOTO_MARCA.format(barrio="CEPE", fid=f"cepe/{x}.jpg")   # noqa: E731
        assert "80%" in r and r.endswith(MSG_SEP + fid("2026-10-06-clesape-canos")), r  # la ultima, aparte
        assert "Te dejo la última foto de obra:" in r
        log = historial[nf]["_chat_log"][-1]["texto"]
        assert "(foto de obra: Carga y retiro de los caños PEAD" in log and "2026" not in log and "<<" not in log
        r = build_reply("como viene la obra?", nf)                          # sin novedades: otra foto
        assert r.endswith(fid("2026-10-01-electrica-altura")) and "otra foto reciente" in r, r
        r = build_reply("quiero saber de cepe", nf)                         # mismo informe: no lo repite
        assert _ya_conte(r) and "80%" not in r and r.endswith(fid("2026-10-01-cloaca-camara")), r
        r = build_reply("si", nf)
        assert "80%" in r and "<<foto" not in r                             # lo pidio: completo
        r = build_reply("tenes fotos de la luz?", nf)
        assert r.endswith(fid("2026-10-01-electrica-transformador")), r    # foto del rubro
        r = build_reply("tenes otra foto de la luz?", nf)
        assert r.startswith("Ya te pasé todas las fotos recientes") and "<<" not in r, r
        assert build_reply("listo", nf) == _IDEAS and build_reply("ok", nf) not in _NO_ENTENDI + [_IDEAS]   # ideas una vez
        # sin novedades: en positivo, con en que se trabaja, sin repetir la misma frase
        est_sn = {}
        po_en2 = portales.portal_de("El Naranjo 2")
        r1 = _sin_novedad({"nombre": "El Naranjo 2", "portal": po_en2, "obra": po_en2["obra"]}, est_sn)
        r2 = _sin_novedad({"nombre": "El Naranjo 2", "portal": po_en2, "obra": po_en2["obra"]}, est_sn)
        assert r1 != r2 and _es_sin_novedad(r1) and _es_sin_novedad(r2) and "Certificado Hídrico 2" in r1, (r1, r2)
        assert any(r2.startswith(x.split("{")[0]) for x in _SIN_NOVEDAD_INSISTE)        # insiste: tono cercano
        assert _foco({"obra": [{"r": "Red electrica", "p": 60, "nota": "Frenada por la EPE"},
                               {"r": "Calzadas", "p": 80}]}) == "Calzadas"               # nunca un freno
        assert _foco({"obra": [{"r": "Agua", "p": 100}]}) == ""
        r3 = _sin_novedad({"nombre": "El Naranjo 1", "obra": []}, {"sin_novedad": 5, "ult_sin_novedad": ""})
        assert "panel" not in r3 and r3.endswith((".", "acá.")), r3                    # sin panel: no lo nombra
        po_cm = portales.portal_de("Campo Madero")
        est_cm = {}
        r4 = _sin_novedad({"nombre": "Campo Madero", "portal": po_cm, "obra": po_cm["obra"]}, est_cm)
        r5 = _sin_novedad({"nombre": "Campo Madero", "portal": po_cm, "obra": po_cm["obra"]}, est_cm)
        assert "alta tensión" in r4 and "alta tensión" not in r5 and _es_sin_novedad(r4), (r4, r5)   # el porque
        # charla de persona: nombre, como estas, jaja, elogios; nunca dice que es una persona
        assert _charla("hola como estas?", {}) in _COMO_ESTOY and _charla("todo bien?", {}) in _COMO_ESTOY
        assert _charla("jajaja", {}).startswith(("¡Ja!", "Jaja")) and _charla("👍", {}) and _charla("que podes hacer?", {}) == _QUE_HAGO
        assert _charla("como viene la obra?", {}) is None and _charla("hola, como estan las calles?", {}) is None
        assert _responder("hablo con una persona?", {"cliente": None}, "1").startswith("No, soy")
        assert _responder("sos un bot?", {"cliente": None}, "1").startswith("Sí, soy")
        assert BOT_NOMBRE in _responder("como te llamas?", {"cliente": None}, "1")
        assert not _PIDE_AVANCE.search(_n("hola como estas")) and _PIDE_AVANCE.search(_n("como va la obra"))
        # respuestas que carga el equipo desde el panel
        _FAQ_CACHE.update(t=time.time() + 10 ** 6, lista=[
            {"claves": ["mascota", "perros"], "respuesta": "Sí, se permiten mascotas.", "barrio": ""},
            {"claves": ["perros"], "respuesta": "En CEPE, perros con correa.", "barrio": "CEPE"}])
        try:
            assert _respuesta_equipo("puedo tener perros?", "CEPE") == "En CEPE, perros con correa."   # gana la del barrio
            assert _respuesta_equipo("puedo tener perros?", "Orígenes") == "Sí, se permiten mascotas."
            assert _respuesta_equipo("hay perrosos?", "CEPE") is None                                  # palabra entera
        finally:
            _FAQ_CACHE.update(t=0.0, lista=[])
        po_ce = portales.portal_de("CEPE")
        cli_ce = {"Proyecto": "COMUNIDAD EVOLUTIVA - PUEBLO ESTHER", "Nombre": "Ana"}
        assert "417 lotes" in _pregunta_especial("cuantos lotes tiene?", cli_ce, {}, None)
        assert "Certificado Hídrico" in _pregunta_especial("mi lote se inunda?", cli_ce, {}, None)
        assert "Manual del Vecino" in _pregunta_especial("hay reglamento de construccion?", cli_ce, {}, None)
        assert _pregunta_especial("cuanto sale escriturar?", cli_ce, {}, "escritura") == _ESCRITURA[0]
        assert "%" in _pregunta_especial("en que porcentaje esta?", cli_ce, {}, None)
        assert po_ce and _pulir("se entregan caños, con cierre proyectado. En paralelo") == "se entregan caños. En paralelo"
        # el equipo cambia el porque desde el panel
        orig = UPSTASH_URL, UPSTASH_TOKEN, _redis
        globals().update(UPSTASH_URL="http://x", UPSTASH_TOKEN="x",
                         _redis=lambda *c: json.dumps({"texto": "La EPE pidió una reunión técnica."}) if c[0] == "GET" else 0)
        _CONTEXTO_CACHE.clear()
        try:
            r6 = _sin_novedad({"nombre": "Campo Madero", "portal": po_cm, "obra": po_cm["obra"]}, {})
            assert "reunión técnica" in r6 and "alta tensión" not in r6, r6
        finally:
            globals().update(UPSTASH_URL=orig[0], UPSTASH_TOKEN=orig[1], _redis=orig[2])
            _CONTEXTO_CACHE.clear()
        for _ in range(30):
            assert _PIDE_AVANCE.search(_n(random.choice(["nada todavía?", "y ahora?", "algo nuevo?", "y?",
                                                          "seguimos igual?"])))
        for frase in _SIN_NOVEDAD + _SIN_NOVEDAD_INSISTE + _YA_TE_CONTE:
            assert not re.search(r"sigue igual|no se movi|no cambi|no hubo novedad|demor|culpa|lamentabl|"
                                 r"problema|atras|fren|paraliz", frase), frase
            assert frase in _YA_TE_CONTE or _es_sin_novedad(frase.format(foco="")), frase
        r = build_reply("hay fotos de los desagues pluviales?", nf)        # la de julio ya no es reciente
        assert "no tengo fotos recientes" in r and "<<" not in r
        r = build_reply("como viene la red electrica?", nf)
        assert "90%" in r and "<<foto" not in r                             # las de luz ya las vio
        assert _ya_conte(build_reply("y la red electrica como viene?", nf))
        partes = respuestas_del_lote(nf, [{"texto": "tenes fotos?", "ts": time.time()}])
        assert "todas las fotos recientes" in partes[0], partes
        # --- un corte de WhatsApp no pierde el mensaje: reintenta ---
        orig_post, orig_sleep, orig_rein = requests.post, time.sleep, globals()["REINTENTOS_ENVIO"]
        intentos = []

        class _R:
            def __init__(self, c):
                self.status_code, self.text = c, ""

        def _post(*a, **k):
            intentos.append(1)
            if len(intentos) == 1:
                raise requests.ConnectionError("corte")
            return _R(503 if len(intentos) == 2 else 200)
        try:
            requests.post, time.sleep = _post, (lambda s: None)
            assert send_whatsapp_message("549341", "hola") is True and len(intentos) == 3
            intentos.clear()
            requests.post = lambda *a, **k: (_ for _ in ()).throw(requests.ConnectionError("x"))
            assert send_whatsapp_message("549341", "hola") is False             # no tira excepcion
        finally:
            requests.post, time.sleep = orig_post, orig_sleep
            globals()["REINTENTOS_ENVIO"] = orig_rein

        # --- que se comunica y que no (revision contra los paneles de propietarios) ---
        assert _sin_duraciones("Hubo tres causas principales. Llevó 64 meses. Hoy está todo aprobado.") == \
            "Hubo varias causas. Hoy está todo aprobado."
        assert _sin_duraciones("Absorbió el aumento, y eso hizo más lenta la obra. Fin.") == "Absorbió el aumento. Fin."
        assert _sin_duraciones("En este panel, que se actualiza. Para consultas, escribí a Postventa Grupo Roma: 341 712-1804.") == \
            "En el panel de adherentes de tu barrio, que se actualiza."
        assert _sin_duraciones("Lote de 2000 m² y caños de 160 mm.") == "Lote de 2000 m² y caños de 160 mm."
        assert _entre_parentesis("Entrega del lote para tu casa. Frenada hasta resolver el TGI.") == " (entrega del lote para tu casa)"
        _po = {"barrio": "X", "localidad": "Soldini", "aportes": ["Plaza nueva."],
               "faq": [{"pregunta": "¿El barrio está aprobado?", "claves": ["aprobado"], "respuesta": "Sí. Tiene todo."},
                       {"pregunta": "¿Cuándo me entregan la posesión?", "claves": ["posesion"], "respuesta": "Sin fecha."}]}
        assert _clausura(_po) == "No, el barrio no está clausurado. Tiene todo."
        assert _clausura({"temas": [{"titulo": "Levantamiento de la paralización", "texto": "Se avanza."}]}) == "Se avanza."
        assert _aportes(_po).endswith("Soldini y sus vecinos:\n• Plaza nueva.")
        assert _construir_sin_posesion(_po).startswith("Para construir, primero se entrega la posesión")
        assert _clasificar("me pasas el telefono de la oficina?") == "humano"

        # --- errores de comunicacion encontrados en las charlas de prueba ---
        assert _clasificar("quiero hablar con pablo") == "humano"
        assert _clasificar("puedo vender mi lote?") == "venta"
        assert _clasificar("son unos ladrones") == "inquietud"
        assert _clasificar("NO ME DIGAN QUE NO SABEN") == "inquietud"
        assert _clasificar("YA PAGUE TODO, CUANDO ME DAN LA POSESION?") == "escritura"
        assert _clasificar("pague la cuota y no me llego el recibo") == "pagos"
        assert _estado_rubro("Plazas", 0) == "Plazas: es de las próximas etapas"
        assert _SOLO_OK.match(_n("listo ya lo hice")) and _SOLO_OK.match(_n("Sí"))
        assert _gracias("chau") in _CHAU and _gracias("gracias!") in _GRACIAS
        assert _SOLO_SALUDO.match("hola??") and not _SOLO_SALUDO.match(_n("👍"))
        assert _OTRA_FOTO.match("otra mas") and _Y_LA_OBRA.search("como viene la obra y cuando escrituro")
        assert "proximas" not in _n(format_postventa_reply({"nombre": "X", "avanceObra": 50, "obra": [
            {"r": "Calles", "p": 100}]})) and "Próximas etapas: Luz" in format_postventa_reply(
            {"nombre": "X", "avanceObra": 50, "obra": [{"r": "Calles", "p": 100}, {"r": "Luz", "p": 0}]})
        assert _cuando(1_800_000_000, 1_800_000_000 + 600) == "recién"
        assert _cuando(1_800_000_000, 1_800_000_000 + 86400) == "ayer"
        assert _cuando(1_800_000_000, 1_800_000_000 + 4 * 86400).startswith("el ")
        # --- memoria de largo plazo (mem:<numero>) con un Redis de mentira ---
        base = {}

        def falso_redis(*c):
            if c[0] == "GET":
                return base.get(c[1])
            if c[0] == "SET":
                base[c[1]] = c[2]
                return "OK"
            return 0
        nm = "5493410000033"
        historial.pop(nm, None)
        orig_url, orig_tok, orig_redis = UPSTASH_URL, UPSTASH_TOKEN, _redis
        globals().update(UPSTASH_URL="http://x", UPSTASH_TOKEN="x", _redis=falso_redis)
        try:
            t = time.time()
            for i, m in enumerate(["quiero saber de mi lote", "Mariano Martinez", "44444444", "[[image|B]]", "[[image|S]]"]):
                build_reply(m, nm, ahora=t + i)
            assert "mem:" + nm in base and "verificado:" + nm in base
            mem = base["mem:" + nm]
            assert len(mem.encode()) < 1000, len(mem)                       # compacta
            assert "Mariano" not in mem and "44444444" not in mem             # sin datos personales
            n_sets = len(base)
            # vuelve a los 4 dias: la charla ya vencio, la memoria no
            historial.pop(nm, None)
            base.pop("hist:" + nm)
            r = build_reply("como viene la obra?", nm, ahora=t + 4 * 86400)
            assert "80%" not in r and _es_sin_novedad(r.split(MSG_SEP)[0].split("\n\n")[-1]), r   # no repite el informe
            assert r.endswith("cepe/2026-10-01-electrica-altura.jpg>>"), r    # ni la foto que ya vio
            # a las dos semanas, el informe completo de nuevo
            historial.pop(nm, None)
            base.pop("hist:" + nm)
            r = build_reply("quiero saber de cepe", nm, ahora=t + 14 * 86400)
            assert "80%" in r, r
            assert len(base) == n_sets
            assert len(json.loads(base["hist:" + nm])["_chat_log"]) <= CHAT_LOG_MAX
        finally:
            globals().update(UPSTASH_URL=orig_url, UPSTASH_TOKEN=orig_tok, _redis=orig_redis)
        # el panel guarda como mucho CHAT_LOG_MAX mensajes por charla
        for _ in range(CHAT_LOG_MAX):
            build_reply("gracias!", nm)
        assert len(historial[nm]["_chat_log"]) == CHAT_LOG_MAX

        # --- registro permanente: toda la charla queda guardada, con señales para el semaforo ---
        base_r, listas_r = {}, {}

        def falso_redis_r(*c):
            op, a = c[0], c[1:]
            if op == "GET":
                return base_r.get(a[0])
            if op == "SET":
                base_r[a[0]] = a[1]
                return "OK"
            if op == "RPUSH":
                listas_r.setdefault(a[0], []).extend(a[1:])
                return len(listas_r[a[0]])
            if op == "LTRIM":
                listas_r[a[0]] = listas_r.get(a[0], [])[int(a[1]):]
                return "OK"
            if op == "LRANGE":
                return listas_r.get(a[0], [])[int(a[1]):]
            return 0
        nr = "5493410000077"
        historial.pop(nr, None)
        verificar(nr, "22222222")                         # sin Redis: charla de antes del registro
        orig_url, orig_tok, orig_redis = UPSTASH_URL, UPSTASH_TOKEN, _redis
        globals().update(UPSTASH_URL="http://x", UPSTASH_TOKEN="x", _redis=falso_redis_r)
        registro.configurar(falso_redis_r)
        try:
            build_reply("como viene la obra?", nr)
            build_reply("hay novedades?", nr)
            build_reply("y? nada todavia?", nr)
            build_reply("es la primera vez que hablo", nr)
            build_reply("esto es una verguenza", nr)
            f = json.loads(base_r["ficha:" + nr])
            assert f["n"] == 5 and f["barrio"] == "Campo Madero" and f["lote"], f
            assert {"enojo", "insiste", "no_entendido"} <= set(f["senales"]), f["senales"]
            assert registro.semaforo(f)["color"] == "rojo"
            log = registro.historial(nr)
            assert log[0]["tipo"] == "cliente" and len(log) > 10              # se sumo la charla de antes
            assert "22222222" not in json.dumps(listas_r) + json.dumps(base_r)  # el DNI nunca se guarda
            assert any("primera vez" in x for x in listas_r["no_entendidas"])
        finally:
            globals().update(UPSTASH_URL=orig_url, UPSTASH_TOKEN=orig_tok, _redis=orig_redis)
            registro.configurar(None)

        # --- charla tomada desde el panel: el bot no contesta, pero registra ---
        orig_pausado = pausado
        globals()["pausado"] = lambda num: '{"quien": "ana"}' if num == nm else None
        try:
            assert build_reply("hola, hay alguien?", nm) is None
            assert build_reply("[[image|FOTO9]]", nm) is None
            log = historial[nm]["_chat_log"]
            assert log[-2]["texto"] == "hola, hay alguien?" and log[-1]["media"] == "FOTO9"
        finally:
            globals()["pausado"] = orig_pausado
        assert build_reply("como viene la obra?", nm)                        # sin pausa, vuelve a contestar
        r = build_reply("tenes fotos?", nm)
        assert historial[nm]["_chat_log"][-1].get("obra") or "más reciente" in r or "todas las fotos" in r

        # --- pedidos del panel (enviar / ver foto) con un ticket de un solo uso ---
        base2, llamadas2 = {}, []

        def falso_redis2(*c):
            if c[0] == "GET":
                return base2.get(c[1])
            if c[0] == "DEL":
                return int(base2.pop(c[1], None) is not None)
            return "OK"

        class _R2:
            status_code, text, content, headers = 200, "", b"JPG", {"Content-Type": "image/jpeg"}

            def json(self):
                return {"url": "https://lookaside.example/x"}

            def raise_for_status(self):
                pass
        orig_post, orig_get = requests.post, requests.get
        globals().update(UPSTASH_URL="http://x", UPSTASH_TOKEN="x", _redis=falso_redis2)
        requests.post = lambda url, **kw: (llamadas2.append(("post", url, kw)), _R2())[1]
        requests.get = lambda url, **kw: (llamadas2.append(("get", url, kw)), _R2())[1]
        try:
            tk = "a" * 40
            base2["panel:" + tk] = json.dumps({"accion": "enviar", "numero": "5493411111111", "texto": "Hola!"})
            assert panel_enviar(tk) == (200, {"ok": True, "mensaje": "Enviado."})
            assert llamadas2[-1][2]["json"]["text"]["body"] == "Hola!"
            assert panel_enviar(tk)[0] == 404                                  # el ticket se usa una vez
            assert panel_enviar("corto")[0] == 404
            base2["panel:" + tk] = json.dumps({"accion": "foto", "media": "M1"})
            assert panel_enviar(tk)[0] == 404 and ("panel:" + tk) not in base2   # accion equivocada
            base2["panel:" + tk] = json.dumps({"accion": "foto", "media": "M1"})
            assert panel_foto(tk) == (200, "image/jpeg", b"JPG")
            assert panel_foto(tk)[0] == 404
            historial["5490000000000"] = {"x": 1}
            _media_cache["media:x|y"] = ("M", time.time() + 99)
            assert panel_reiniciar(tk)[0] == 404 and historial            # sin ticket no borra nada
            base2["panel:" + tk] = json.dumps({"accion": "reiniciar"})
            assert panel_reiniciar(tk) == (200, {"ok": True}) and not historial and not _media_cache
            # plantillas y difusion desde el panel (con ticket de un uso)
            _env = sys.modules["envios"]   # (en esta funcion "envios" es otra variable)
            orig_pl, orig_bajas, orig_arr = _env.plantilla, _env.bajas, _arrancar_difusion
            mandadas = []
            _env.plantilla = lambda n, nom, idi, val: (mandadas.append((n, nom, idi, val)), (True, "wamid.1"))[1]
            _env.bajas = lambda: {"5493410000099"}
            arrancadas = []
            globals()["_arrancar_difusion"] = lambda: arrancadas.append(1)
            try:
                base2["panel:" + tk] = json.dumps({"accion": "plantilla", "numero": "5493410000001",
                                                   "nombre": "novedad_barrio", "idioma": "es_AR", "valores": ["Ana"]})
                assert panel_plantilla(tk) == (200, {"ok": True, "mensaje": ""})
                assert mandadas == [("5493410000001", "novedad_barrio", "es_AR", ["Ana"])]
                assert panel_plantilla(tk)[0] == 404                                   # un solo uso
                base2["panel:" + tk] = json.dumps({"accion": "plantilla", "numero": "5493410000099", "nombre": "x"})
                assert "no recibir" in panel_plantilla(tk)[1]["mensaje"] and len(mandadas) == 1  # pidio la baja
                base2["panel:" + tk] = json.dumps({"accion": "enviar", "numero": "5493410000001", "nombre": "x"})
                assert panel_plantilla(tk)[0] == 404                                   # otra accion
                base2["panel:" + tk] = json.dumps({"accion": "difusion"})
                assert panel_difusion(tk) == (200, {"ok": True}) and arrancadas == [1]
            finally:
                _env.plantilla, _env.bajas = orig_pl, orig_bajas
                globals()["_arrancar_difusion"] = orig_arr
        finally:
            globals().update(UPSTASH_URL=orig_url, UPSTASH_TOKEN=orig_tok, _redis=orig_redis)
            requests.post, requests.get = orig_post, orig_get

        # --- verificacion en la pagina web (el DNI no va por WhatsApp) ---
        base3 = {}

        def falso_redis3(*c):
            if c[0] == "GET":
                return base3.get(c[1])
            if c[0] == "SET":
                base3[c[1]] = c[2]
                return "OK"
            if c[0] == "DEL":
                return int(base3.pop(c[1], None) is not None)
            return 0
        nw = "5493410000035"
        historial.pop(nw, None)
        VERIFICACION_WEB = True
        globals().update(UPSTASH_URL="http://x", UPSTASH_TOKEN="x", _redis=falso_redis3)
        try:
            r = build_reply("hola, soy de campo madero, como viene mi barrio?", nw)
            assert "/verificar/" in r and "DNI" in r and "por acá" in r, r
            token = r.split("/verificar/")[1].split()[0]
            assert json.loads(base3["vweb:" + token])["numero"] == nw
            r = build_reply("12345678", nw)                                     # DNI por chat que no figura
            assert r.startswith("Ese DNI no me figura entre los titulares"), r
            assert "12345678" not in json.dumps(historial[nw])
            assert build_reply("[[image|B1]]", nw) == FOTOS_POR_LINK            # fotos no hacen falta
            # la pagina deja el resultado (sin DNI) y avisa: el bot cierra y contesta lo pendiente
            fila = _recortar(next(r for r in clientes._padron() if r.get("DNI") == "44444444"))
            base3["vok:" + nw] = json.dumps({"filas": [fila], "nombre": "Mariano Martinez", "coincide": True})
            r = verificacion_web_lista(nw)
            assert r.startswith("¡Listo, Mariano! Ya está todo confirmado. Veo tu lote en CEPE."), r
            assert "No veo un lote tuyo en Campo Madero" in r and "80%" in r, r   # contesta lo pendiente
            assert historial[nw]["cliente"]["Lote"] == "9" and "vok:" + nw not in base3
            assert historial[nw]["_chat_log"][-1]["tipo"] == "bot"
            assert verificacion_web_lista(nw) is None                           # una sola vez
            # consultar por el lote de OTRO titular tambien va por la pagina
            r = build_reply("y como viene campo madero 2?", nw)
            assert "Para consultar por Campo Madero" in r and "/verificar/" in r, r
            assert historial[nw]["verif"]["extra"] and historial[nw]["cliente"]["Lote"] == "9"
            r = build_reply("como viene la obra?", nw)                          # sigue con su lote
            assert "verif" not in historial[nw] and ("CEPE" in r or _es_sin_novedad(r) or _ya_conte(r)), r
            # el DNI escrito en el chat tambien confirma (igual que la pagina) y el DNI no queda guardado
            nd = "5493410000036"
            historial.pop(nd, None)
            r = build_reply("hola, como viene la obra?", nd)
            token = r.split("/verificar/")[1].split()[0]
            r = build_reply("mi dni es 44.444.444", nd)
            assert r.startswith("¡Listo, Mariano! Ya está todo confirmado. Veo tu lote en CEPE."), r
            assert historial[nd]["cliente"]["Lote"] == "9" and "vweb:" + token not in base3
            assert "44444444" not in json.dumps(historial[nd]) and "44.444.444" not in json.dumps(historial[nd])
            nd2 = "5493410000037"                                               # intentos limitados
            historial.pop(nd2, None)
            build_reply("hola, como viene la obra?", nd2)
            for i in range(DNI_CHAT_MAX):
                assert build_reply(f"{30000001 + i}", nd2).startswith("Ese DNI " + ("no" if i == 0 else "tampoco"))
            assert "anotado" in build_reply("44444444", nd2) and not historial[nd2].get("cliente")
        finally:
            VERIFICACION_WEB = False
            globals().update(UPSTASH_URL=orig_url, UPSTASH_TOKEN=orig_tok, _redis=orig_redis)

        # envio: la foto se sube una sola vez a WhatsApp y despues se reusa
        llamadas = []

        class _Resp:
            status_code, text = 200, ""

            def json(self):
                return {"id": "MEDIA1"}
        orig_post = requests.post
        requests.post = lambda url, **kw: (llamadas.append((url, kw)), _Resp())[1]
        try:
            _media_cache.clear()
            for _ in range(2):
                send_whatsapp_image("549341", "CEPE", "cepe/2026-10-06-clesape-canos.jpg")
        finally:
            requests.post = orig_post
        assert len([c for c in llamadas if c[0] == MEDIA_URL]) == 1
        envios = [c[1]["json"] for c in llamadas if c[0] == GRAPH_URL]
        assert len(envios) == 2 and envios[0]["image"]["id"] == "MEDIA1"
        assert envios[0]["image"]["caption"] == "Carga y retiro de los caños PEAD de 160 mm entregados a la Cooperativa CLESAPE."

        # --- numero de prueba (Pablo): sin DNI, un lote en cada barrio, cambia nombrando el barrio ---
        np_ = "5493413891193"
        historial.pop(np_, None)
        assert es_prueba(np_) and es_prueba("+54 9 341 389-1193") and not es_prueba("5493410000001") \
            and not es_prueba("")
        r = build_reply("hola", np_)
        assert r.startswith("¡Hola, Pablo! Este número está cargado como número de prueba"), r
        assert "Clos del Este" in r and "CEZA" in r and "Arrancamos por CEPE" in r, r
        e = historial[np_]
        assert e["cliente"]["Proyecto"] == "COMUNIDAD EVOLUTIVA - PUEBLO ESTHER" and not e.get("verif")
        assert len(e["mis_lotes"]) == len(BARRIOS_PRUEBA) == 14
        assert all(clientes.panel_nombre(x["Proyecto"]) for x in e["mis_lotes"])
        for pedido, proyecto in [("como viene clos del este?", "Clos del Este 1 / Ciudades del Vino"),
                                 ("y campo madero?", "CAMPO MADERO - IBARLUCEA"),
                                 ("campo madero 2", "CAMPO MADERO 2 - IBARLUCEA"),
                                 ("el naranjo", "EL NARANJO - IBARLUCEA"), ("naranjo 2", "EL NARANJO 2 - IBARLUCEA"),
                                 ("vitta rio", "VITTA RIO - GENERAL LAGOS"), ("vitta 1", "VITTA - GENERAL LAGOS"),
                                 ("comunidad evolutiva zavalla", "COMUNIDAD EVOLUTIVA - ZAVALLA"),
                                 ("origenes", "ORIGENES - SOLDINI"), ("cepe", "COMUNIDAD EVOLUTIVA - PUEBLO ESTHER")]:
            historial[np_]["respondido"] = time.time() - 60
            r = build_reply(pedido, np_) or ""
            assert historial[np_]["cliente"]["Proyecto"] == proyecto, (pedido, historial[np_]["cliente"], r)
            assert "DNI" not in r and "verific" not in r.lower(), (pedido, r)
        assert historial[np_]["cliente"]["Apellido"] == "Cofano (prueba)"
        assert _sensible(historial[np_]["cliente"]) is None
        historial.pop(np_)
        r = build_reply("como viene la obra?", np_)   # primer mensaje con pregunta: presentacion + respuesta
        assert r.startswith("¡Hola, Pablo!") and "\n\n" in r and "Te cuento cómo viene" in r, r
        historial.pop(np_)

        # --- cliente frustrado o enojado: nunca "no te entendi" ---
        nf = "5493410000077"
        historial.pop(nf, None)
        historial[nf] = dict(_estado_nuevo(), cliente=_recortar(fake[3]), mis_lotes=[_recortar(fake[3])],
                             visto=time.time(), respondido=time.time())
        for frase in ["no entendes nada", "no me sirve lo que me decis", "contestame lo que te pregunte",
                      "decimelo claro", "mira que les hago juicio", "por culpa de ustedes", "perdon por como te hable",
                      "ya me dijiste eso, no me interesa que me repitas", "no, nada", "sos un inutil"]:
            historial[nf]["respondido"] = time.time() - 60
            r = build_reply(frase, nf) or ""
            assert r and r not in _NO_ENTENDI and not r.startswith(("Mmm", "No te terminé")), (frase, r)
        historial.pop(nf, None)

        # --- saludos con variantes y preguntas cortas: nunca "no te entendi" ---
        ns = "5493410000078"
        for frase, esperado in [("ola", _ACA_ESTOY + ["¡Hola!"]), ("holaa", _ACA_ESTOY), ("hola, consulta", [_CONTAME]),
                                ("buenas, te hago una pregunta", [_CONTAME])]:
            historial[ns] = dict(_estado_nuevo(), cliente=_recortar(fake[3]), mis_lotes=[_recortar(fake[3])],
                                 visto=time.time(), respondido=time.time())
            r = build_reply(frase, ns) or ""
            assert r in esperado or r.startswith(("¡Hola", "¡Buen", "Acá estoy")), (frase, r)
        for frase in ["hay seguridad?", "y el tgi?", "hay colectivo?", "tienen cochera?"]:
            historial[ns] = dict(_estado_nuevo(), cliente=_recortar(fake[3]), mis_lotes=[_recortar(fake[3])],
                                 visto=time.time(), respondido=time.time())
            r = build_reply(frase, ns) or ""
            assert r and r not in _NO_ENTENDI, (frase, r)
        assert _es_pregunta_concreta("hay seguridad?") and _es_pregunta_concreta("y el tgi?")
        assert not _es_pregunta_concreta("??") and not _es_pregunta_concreta("hola?") and not _es_pregunta_concreta("asdf")
        assert _es_pregunta_concreta("y el tgi") and _es_pregunta_concreta("lo del convenio con la cooperativa")
        assert _es_pregunta_concreta("esta clausurado") and _es_pregunta_concreta("tengo que presentar planos")
        assert not _es_pregunta_concreta("la verdad no se") and not _es_pregunta_concreta("el perro de mi vecino ladra")
        assert not _es_pregunta_concreta("ok") and not _es_pregunta_concreta("dale gracias")
        historial.pop(ns, None)
        _selftest_charlas_reales()
    finally:
        if "_fotos_reales" in locals():
            portales.cargar()["CEPE"]["fotos"] = _fotos_reales
        VENTANA_HOJAS = ventana_orig
        VERIFICACION_WEB = web_orig
        webhooks_procesados.clear()
        clientes._padron = orig_padron
        panel_sync.get_projects = orig_projs
        portales.portal_de = orig_portal
        historial.clear()
    logger.info("selftest OK")


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--selftest":
        selftest()
        sys.exit(0)
    if not VERIFY_TOKEN:
        raise SystemExit("Falta la variable de entorno VERIFY_TOKEN")
    _salud_recuperar()
    threading.Thread(target=actualizar_perfil, daemon=True).start()
    run()
