#!/usr/bin/env python3
"""
Webhook de WhatsApp Cloud API para el bot de Grupo Roma.

Identifica al cliente por proyecto + lote + manzana (padron en clientes.py) y le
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
import os
import random
import re
import sys
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse

# Render no usa TTY: sin esto los print() quedan en buffer y no aparecen en los logs.
sys.stdout.reconfigure(line_buffering=True)

import requests

import clientes
import panel_sync

# Cache en memoria del proceso. La fuente de verdad, si hay Redis configurado, es
# Redis (Render free borra el disco y la RAM al dormirse o redesplegar).
historial: dict[str, dict] = {}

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


def _estado_nuevo() -> dict:
    return {
        "fallos": 0,
        "proyectos": {},
        "cliente": None,
        "ident": {"proyectos": [], "lote": None, "manzana": None},
        "visto": 0.0,          # timestamp del ultimo mensaje del cliente
        "ofreci_detalle": False,  # ya le ofrecimos "te paso el detalle completo?"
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
        print(f"Redis GET fallo: {e}")
        return None


def guardar_estado(numero: str, estado: dict):
    if not (UPSTASH_URL and UPSTASH_TOKEN):
        return
    try:
        _redis("SET", f"hist:{numero}", json.dumps(estado), "EX", str(ESTADO_TTL))
    except Exception as e:
        print(f"Redis SET fallo: {e}")

# Varias variantes asi el primer mensaje no siempre responde igual. Todas piden
# barrio + lote + manzana para que el cliente pueda mandar todo en un solo mensaje.
PREGUNTA_PROYECTO = [
    "Hola! Te ayudo. Pasame tu barrio, el lote y la manzana (por ej: Campo Madero, lote 45, manzana G).",
    "Hola! Para ubicarte necesito el barrio, el lote y la manzana. Por ej: Los Muchachos, lote 12, manzana B.",
    "Buenas! Decime en que barrio esta tu lote, con el numero de lote y de manzana, y te cuento como viene.",
]
PREGUNTA_LOTE_MZ = [
    "Perfecto. Ahora pasame el numero de lote y la manzana (por ej: lote 45, manzana G).",
    "Bien. Me falta el lote y la manzana. Por ej: lote 45, manzana G.",
    "Dale. Decime el lote y la manzana asi te ubico (por ej: lote 45, manzana G).",
]
PREGUNTA_APELLIDO = "Ese lote figura a nombre de mas de una persona. Cual es tu apellido?"
NO_ENCONTRADO = "No encuentro el lote {lote} manzana {manzana} en {proyecto}. Me los repetis?"
SIN_PANEL = ("Ya te ubico, pero todavia no tengo cargado el avance de obra de tu "
             "proyecto. Apenas lo tenga te aviso por aca.")
PANEL_CAIDO = "Ahora no puedo traer el avance, proba de nuevo en un rato."


def verify_challenge(query_params: dict, token: str):
    """Verificacion GET que pide Meta al configurar el Webhook."""
    if query_params.get("hub.verify_token", [""])[0] == token:
        return query_params.get("hub.challenge", [""])[0]
    return None


def parse_incoming(body: dict):
    """(numero_remitente, texto) de un payload de webhook, o None si no es texto."""
    try:
        entry = body["entry"][0]["changes"][0]["value"]
        message = entry["messages"][0]
        return message["from"], message.get("text", {}).get("body", "")
    except (KeyError, IndexError):
        return None


def format_postventa_reply(p: dict) -> str:
    """Respuesta de cara al cliente, en tono charla: sin bullets, sin direcciones,
    sin jerga interna, sin sugerir reuniones. Todo se resuelve por este chat."""
    partes = [
        f"Te cuento como viene {p['nombre']}: la gestion y los tramites estan "
        f"al {p.get('avanceGestion', '?')}%, y la obra en si al {p.get('avanceObra', '?')}%."
    ]
    rubros = p.get("obra", [])
    completos = [r.get("r", "") for r in rubros if r.get("p") == 100]
    en_curso = [r.get("r", "") for r in rubros if r.get("p") != 100]
    if completos:
        partes.append(f"Ya esta terminado: {', '.join(completos)}.")
    if en_curso:
        partes.append(f"Todavia en curso: {', '.join(en_curso)}.")
    partes.append("Cualquier cosa me decis y seguimos por aca.")
    return " ".join(partes)


def _proyecto_lindo(proyecto_excel: str) -> str:
    return clientes.panel_nombre(proyecto_excel) or proyecto_excel.split("- ")[0].strip().title()


def _nombre(cliente: dict) -> str:
    nom = (cliente.get("Nombre") or "").strip().split()
    return nom[0].title() if nom else ""


def _ubic(cliente: dict) -> str:
    return (f"lote {cliente.get('Lote')} manzana {cliente.get('Manzana')} "
            f"de {_proyecto_lindo(cliente.get('Proyecto'))}")


def _saludo(cliente: dict) -> str:
    nom = _nombre(cliente)
    hola = f"Hola {nom}!" if nom else "Hola!"
    return f"{hola} Ya te ubico: {_ubic(cliente)}."


# Variantes asi el reenganche (cliente que vuelve tras una pausa o un redeploy) no
# suena siempre igual. {n} = nombre con coma adelante si hay, {u} = "lote .. manzana .. de ..".
_REHOLA = [
    "Hola de nuevo{n}! Seguimos con tu {u}.",
    "Hola{n}! Te ubico: {u}.",
    "Buenas de nuevo{n}. Estamos con tu {u}.",
    "Hola{n}! Retomamos con {u}.",
]


def _rehola(cliente: dict) -> str:
    nom = _nombre(cliente)
    return random.choice(_REHOLA).format(n=(f", {nom}" if nom else ""), u=_ubic(cliente))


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
    antes = (tuple(ident["proyectos"]), ident["lote"], ident["manzana"])

    pr = clientes.match_proyectos(text_in)
    if pr:
        ident["proyectos"] = pr
    lote, manzana = clientes.parse_lote_manzana(text_in)
    if lote:
        ident["lote"] = lote
    if manzana:
        ident["manzana"] = manzana

    progreso = (tuple(ident["proyectos"]), ident["lote"], ident["manzana"]) != antes

    if not ident["proyectos"]:
        return _preguntar(estado, random.choice(PREGUNTA_PROYECTO), progreso)
    if not (ident["lote"] and ident["manzana"]):
        return _preguntar(estado, random.choice(PREGUNTA_LOTE_MZ), progreso)

    filas = clientes.buscar(ident["proyectos"], ident["lote"], ident["manzana"])
    if not filas:
        msg = NO_ENCONTRADO.format(lote=ident["lote"], manzana=ident["manzana"],
                                   proyecto=_proyecto_lindo(ident["proyectos"][0]))
        ident["lote"] = ident["manzana"] = None
        return _preguntar(estado, msg, progreso=False)
    if len(filas) > 1:
        cand = clientes.filtrar_apellido(filas, text_in)
        if len(cand) != 1:
            return _preguntar(estado, PREGUNTA_APELLIDO, progreso)
        filas = cand

    estado["fallos"] = 0
    return filas[0], None


# Variantes del "no hubo novedades" para que no sea siempre el mismo renglon.
_SIN_NOVEDAD = [
    "Sigue todo igual que la ultima vez, no hubo novedades. Si queres te paso el detalle completo igual.",
    "No hay cambios desde la ultima vez que te conte. Si queres te lo detallo de nuevo, decime.",
    "Por ahora sin novedades, sigue como la ultima vez. Te puedo pasar el detalle completo si queres.",
    "Todo sigue igual, no se movio nada todavia. Avisame si queres el detalle completo otra vez.",
]

# Cuando ya ofrecimos "te paso el detalle?", un "dale/si/porfa" alcanza para forzarlo.
_AFIRMA = re.compile(
    r"\b(s[ií]|dale|ok(ay)?|oka|bueno|obv[io]o|de una|porfa|por ?favor|"
    r"mandale?|pasa(la|me)?|quiero|contame|cuenta|as[ií] es|joya|listo|va|epa)\b",
    re.I,
)
_PIDE_DETALLE = re.compile(r"repet|detalle|complet|de nuevo|otra vez|todo", re.I)


def _avance_para(cliente: dict, estado: dict, forzar: bool) -> str:
    panel_name = clientes.panel_nombre(cliente.get("Proyecto"))
    if not panel_name:
        return SIN_PANEL
    try:
        proyectos = panel_sync.get_projects()
    except Exception as e:
        print(f"panel_sync fallo: {e}")
        return PANEL_CAIDO
    p = next((x for x in proyectos if x.get("nombre") == panel_name), None)
    if p is None:
        return PANEL_CAIDO

    snapshot = [p.get("avanceGestion"), p.get("avanceObra")]  # lista: sobrevive el JSON
    if not forzar and estado["proyectos"].get(panel_name) == snapshot:
        estado["ofreci_detalle"] = True
        return random.choice(_SIN_NOVEDAD)
    estado["ofreci_detalle"] = False
    estado["proyectos"][panel_name] = snapshot
    return format_postventa_reply(p)


def _responder(text_in: str, estado: dict, reengancha: bool = False):
    if estado["cliente"] is None:
        cliente, pregunta = _identificar(text_in, estado)
        if cliente is None:
            return pregunta  # texto a preguntar, o None para no responder
        estado["cliente"] = cliente
        return _saludo(cliente) + "\n\n" + _avance_para(estado["cliente"], estado, forzar=True)

    # Si vuelve tras una pausa larga (o un redeploy), le pasamos el avance completo
    # con su identificacion adelante, asi la respuesta se entiende sola.
    if reengancha:
        return _rehola(estado["cliente"]) + "\n\n" + _avance_para(estado["cliente"], estado, forzar=True)

    forzar = bool(_PIDE_DETALLE.search(text_in)) or (
        estado.get("ofreci_detalle") and bool(_AFIRMA.search(text_in)))
    return _avance_para(estado["cliente"], estado, forzar=forzar)


def build_reply(text_in: str, from_number: str):
    """None significa que el bot no contesta nada esta vez."""
    ahora = time.time()
    estado = historial.get(from_number) or cargar_estado(from_number) or _estado_nuevo()
    # Reenganche: cliente ya identificado que vuelve a escribir despues de un rato.
    # Se mide por tiempo, no por memoria del proceso, asi funciona igual tras un
    # redeploy o cuando Render duerme el servicio.
    reengancha = bool(estado.get("cliente")) and (ahora - estado.get("visto", 0) > REENGANCHE_GAP)
    estado["visto"] = ahora
    historial[from_number] = estado

    respuesta = _responder(text_in, estado, reengancha)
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
        print(f"ERROR al enviar a WhatsApp ({resp.status_code}): {resp.text}")
    else:
        print(f"Mensaje enviado a {to}")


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
        from_number, text_in = parsed
        print(f"Mensaje recibido de {from_number}: {text_in!r}")
        reply = build_reply(text_in, from_number)
        if reply is None:
            print(f"Sin respuesta para {from_number} (ya se intento varias veces)")
            return
        time.sleep(random.uniform(4, 9))  # ponytail: delay fijo random, no simula "escribiendo..." real
        send_whatsapp_message(from_number, reply)

    def log_message(self, format, *args):
        pass  # silencia el log de acceso por request


def run(port: int = None):
    port = port or int(os.environ.get("PORT", 8000))  # Render/Railway asignan el puerto via $PORT
    print(f"Escuchando en el puerto {port}... (Ctrl+C para cortar)")
    HTTPServer(("0.0.0.0", port), Handler).serve_forever()


def selftest():
    fake = [
        {"Apellido": "Gomez", "Nombre": "Ana Maria", "Proyecto": "CAMPO MADERO - IBARLUCEA", "Lote": "45", "Manzana": "G"},
        {"Apellido": "Perez", "Nombre": "Juan Carlos", "Proyecto": "CAMPO MADERO - IBARLUCEA", "Lote": "45", "Manzana": "G"},
        {"Apellido": "Ruiz", "Nombre": "Sol", "Proyecto": "VITTA URBANO", "Lote": "3", "Manzana": "B"},
    ]
    orig_padron = clientes._padron
    orig_projs = panel_sync.get_projects
    clientes._padron = lambda: fake
    panel_sync.get_projects = lambda: [{
        "nombre": "Campo Madero", "loc": "Ybarlucea", "avanceGestion": 100, "avanceObra": 97,
        "obra": [{"r": "Redes", "p": 100}, {"r": "Pavimento", "p": 40}],
    }]
    try:
        n = "5493410000001"
        historial.pop(n, None)
        assert "barrio" in build_reply("hola", n).lower()
        assert "lote" in build_reply("soy de campo madero", n).lower()
        assert "apellido" in build_reply("lote 45 manzana G", n).lower()
        r = build_reply("mi apellido es perez", n)
        assert "Juan" in r and "97" in r
        assert build_reply("hay alguna novedad?", n) in _SIN_NOVEDAD
        # tras el "te paso el detalle?", un "dale" solo alcanza para forzarlo
        assert "97" in build_reply("dale porfa", n)
        assert build_reply("y?", n) in _SIN_NOVEDAD
        assert "97" in build_reply("me pasas el detalle completo?", n)  # palabra clave

        n2 = "5493410000002"
        historial.pop(n2, None)
        build_reply("vitta urbano", n2)
        assert "todavia no tengo" in build_reply("lote 3 manzana B", n2).lower()

        n3 = "5493410000003"
        historial.pop(n3, None)
        respuestas = [build_reply("no se, cualquier cosa rara", n3) for _ in range(6)]
        assert respuestas[-1] is None

        n4 = "5493410000004"
        historial.pop(n4, None)
        build_reply("campo madero", n4)
        assert "no encuentro" in build_reply("lote 999 manzana Z", n4).lower()

        # el estado tiene que sobrevivir un round-trip por JSON (asi se persiste en
        # Redis). Si el snapshot volviera como tupla vs lista, "sigue igual" se
        # rompe y siempre repetiria el detalle completo.
        historial.pop(n, None)
        for m in ["campo madero", "lote 45 manzana G", "perez"]:
            build_reply(m, n)
        revivido = json.loads(json.dumps(historial[n]))
        historial[n] = revivido
        assert build_reply("novedades?", n) in _SIN_NOVEDAD

        # Reenganche: cliente ya identificado que vuelve a escribir tras una pausa
        # larga (o un redeploy). El bot se re-presenta y le pasa el avance completo.
        guardado = json.loads(json.dumps(historial[n]))
        guardado["visto"] = 0            # ultima charla hace rato
        historial.pop(n, None)
        orig_cargar = cargar_estado
        globals()["cargar_estado"] = lambda num, _g=guardado: json.loads(json.dumps(_g)) if num == n else None
        try:
            r = build_reply("hola, alguna novedad?", n)
        finally:
            globals()["cargar_estado"] = orig_cargar
        assert r.startswith(("Hola", "Buenas")) and "manzana" in r.lower() and "Campo Madero" in r
        assert "97" in r  # ademas le da el avance completo
        # ya en RAM y recien visto: el siguiente mensaje no vuelve a presentarse
        assert not build_reply("y ahora?", n).startswith(("Hola", "Buenas"))
    finally:
        clientes._padron = orig_padron
        panel_sync.get_projects = orig_projs
        historial.clear()
    print("selftest OK")


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--selftest":
        selftest()
        sys.exit(0)
    if not VERIFY_TOKEN:
        raise SystemExit("Falta la variable de entorno VERIFY_TOKEN")
    run()
