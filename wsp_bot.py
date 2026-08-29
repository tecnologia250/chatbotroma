#!/usr/bin/env python3
"""
Webhook de WhatsApp Cloud API para el bot de Grupo Roma.
Responde consultas de avance de obra usando panel_sync.py (sin frameworks,
con el server HTTP que trae Python).

Variables de entorno necesarias:
    WHATSAPP_TOKEN       Access token de la app de Meta (WhatsApp > Configuracion de la API)
    WHATSAPP_PHONE_ID    Phone Number ID (WhatsApp > Configuracion de la API)
    VERIFY_TOKEN         Token inventado por vos, debe coincidir con el que pongas
                          en Meta al configurar el Webhook

Uso (PowerShell):
    $env:WHATSAPP_TOKEN="..."; $env:WHATSAPP_PHONE_ID="..."; $env:VERIFY_TOKEN="miclave"
    python wsp_bot.py

Meta necesita pegarle a una URL publica HTTPS, asi que mientras probas local hace
falta exponer el puerto 8000, por ejemplo con: ngrok http 8000
"""
import json
import os
import random
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse

import requests

import panel_sync

FALLBACK_MESSAGES = [
    "No te entendi bien cual obra me decis. Pasame el nombre del barrio (por ej. Campo Madero) y te cuento como viene.",
    "Sigo sin ubicarla. Proba solo con el nombre, tipo Vitta o Foresta.",
    "No me esta cerrando de que obra hablamos. Mandame el nombre y seguimos por aca.",
]

# ponytail: historial en memoria por numero, se pierde si el proceso reinicia
# (Render duerme/redespliega). Si hace falta que persista de verdad entre reinicios,
# pasar a un archivo/DB chico.
historial: dict[str, dict] = {}

VERIFY_TOKEN = os.environ.get("VERIFY_TOKEN", "")
WHATSAPP_TOKEN = os.environ.get("WHATSAPP_TOKEN", "")
WHATSAPP_PHONE_ID = os.environ.get("WHATSAPP_PHONE_ID", "")
GRAPH_URL = f"https://graph.facebook.com/v20.0/{WHATSAPP_PHONE_ID}/messages"


def verify_challenge(query_params: dict, token: str) -> str | None:
    """Logica de la verificacion GET que pide Meta al configurar el Webhook."""
    if query_params.get("hub.verify_token", [""])[0] == token:
        return query_params.get("hub.challenge", [""])[0]
    return None


def parse_incoming(body: dict) -> tuple[str, str] | None:
    """Extrae (numero_remitente, texto) de un payload de webhook de WhatsApp."""
    try:
        entry = body["entry"][0]["changes"][0]["value"]
        message = entry["messages"][0]
        return message["from"], message.get("text", {}).get("body", "")
    except (KeyError, IndexError):
        return None


def format_postventa_reply(p: dict) -> str:
    """Respuesta de cara al cliente: en tono de charla, como la escribiria una
    persona, sin bullets ni formato de informe. Sin direcciones, sin jerga legal/
    interna, sin sugerir reuniones o visitas. Todo se resuelve por este chat."""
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
    partes.append("Cualquier cosa me decis y seguimos charlando por aca.")
    return " ".join(partes)


def build_reply(text_in: str, from_number: str) -> str | None:
    """None significa que el bot no contesta nada esta vez (ya intento varias veces)."""
    estado = historial.setdefault(from_number, {"fallos": 0, "proyectos": {}})

    projects = panel_sync.get_projects()
    matches = panel_sync.find_project(text_in, projects)

    if not matches:
        estado["fallos"] += 1
        if estado["fallos"] > len(FALLBACK_MESSAGES):
            return None  # ya le dimos varias vueltas al mismo numero, no insistimos mas
        return FALLBACK_MESSAGES[estado["fallos"] - 1]

    estado["fallos"] = 0
    # snapshot real del panel (no solo "ya le mencione este barrio"), asi si el %
    # cambio de verdad desde la ultima vez, se lo contamos igual.
    snapshots = estado["proyectos"]
    cambiaron = []
    sin_cambios = []
    for p in matches:
        snapshot = (p.get("avanceGestion"), p.get("avanceObra"))
        if snapshots.get(p["nombre"]) == snapshot:
            sin_cambios.append(p["nombre"])
        else:
            cambiaron.append(p)
            snapshots[p["nombre"]] = snapshot

    if not cambiaron:
        nombres = ", ".join(sin_cambios)
        return f"De {nombres}, sigue igual que la ultima vez que te conte, no hubo novedades nuevas. Si queres te repito el detalle completo, o me preguntas por otro barrio."

    return "\n\n".join(format_postventa_reply(p) for p in cambiaron[:3])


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
    assert verify_challenge({"hub.verify_token": ["ok"], "hub.challenge": ["123"]}, "ok") == "123"
    assert verify_challenge({"hub.verify_token": ["mal"]}, "ok") is None

    fake_payload = {
        "entry": [{"changes": [{"value": {
            "messages": [{"from": "5493411234567", "text": {"body": "Campo Madero"}}]
        }}]}]
    }
    assert parse_incoming(fake_payload) == ("5493411234567", "Campo Madero")
    assert parse_incoming({"entry": [{"changes": [{"value": {}}]}]}) is None

    original_get_projects = panel_sync.get_projects
    avance = {"avanceGestion": 100, "avanceObra": 97}
    panel_sync.get_projects = lambda: [
        {"id": "X1", "nombre": "Campo Madero", "loc": "Ybarlucea", **avance}
    ]
    try:
        numero = "5493410000000"
        historial.pop(numero, None)

        primera = build_reply("campo madero", numero)
        assert "Campo Madero" in primera

        repetida = build_reply("campo madero", numero)
        assert "sigue igual" in repetida

        avance["avanceObra"] = 99  # el panel cambio de verdad
        actualizada = build_reply("campo madero", numero)
        assert "Campo Madero" in actualizada and "sigue igual" not in actualizada

        n2 = "5493410000001"
        historial.pop(n2, None)
        f1 = build_reply("asdasd", n2)
        f2 = build_reply("asdasd", n2)
        f3 = build_reply("asdasd", n2)
        f4 = build_reply("asdasd", n2)
        assert f1 != f2 != f3  # no repite el mismo texto seguido
        assert f4 is None  # despues de varios intentos, deja de responder
    finally:
        panel_sync.get_projects = original_get_projects
        historial.clear()

    print("selftest OK")


if __name__ == "__main__":
    import sys

    if len(sys.argv) > 1 and sys.argv[1] == "--selftest":
        selftest()
        sys.exit(0)
    if not VERIFY_TOKEN:
        raise SystemExit("Falta la variable de entorno VERIFY_TOKEN")
    run()
