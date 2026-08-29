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

# ponytail: listas de palabras simples, no NLP. Ampliar a mano si aparecen casos que se escapan.
PALABRAS_QUEJA = [
    "puto", "puta", "mierda", "boludo", "pelotudo", "forro", "sinverguenza",
    "estafa", "estafadores", "ladrones", "verguenza", "vergüenza",
]
PALABRAS_LEGAL = [
    "abogado", "denuncia", "demanda", "juicio", "fiscal", "legal",
    "defensa del consumidor", "juzgado", "escribano",
]

RESPUESTA_QUEJA = (
    "Entiendo tu molestia y lo lamento. Esto lo va a tomar una persona del "
    "equipo para darte una respuesta completa, te contactan a la brevedad."
)
RESPUESTA_LEGAL = (
    "Entiendo la situacion. Esto lo tiene que ver directamente el equipo "
    "correspondiente, ya quedo derivado y te van a contactar a la brevedad."
)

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
    """Respuesta de cara al cliente: sin direcciones, sin jerga legal/interna,
    sin sugerir reuniones o visitas. Todo se resuelve por este chat."""
    lines = [f"Te cuento el estado de *{p['nombre']}*:"]
    lines.append(f"- Avance de gestion y tramites: {p.get('avanceGestion', '?')}%")
    lines.append(f"- Avance de obra: {p.get('avanceObra', '?')}%")
    rubros = p.get("obra", [])
    if rubros:
        lines.append("\nDetalle de obra:")
        for rubro in rubros:
            estado = "Completo" if rubro.get("p") == 100 else f"En curso ({rubro.get('p', '?')}%)"
            lines.append(f"  - {rubro.get('r', '')}: {estado}")
    lines.append("\nCualquier consulta la resolvemos por acá mismo. Contame si necesitás algo más.")
    return "\n".join(lines)


def needs_escalation(text_in: str) -> str | None:
    """Detecta si el mensaje hay que derivarlo a una persona en vez de contestar con datos."""
    t = text_in.lower()
    if any(w in t for w in PALABRAS_LEGAL):
        return "legal"
    if any(w in t for w in PALABRAS_QUEJA):
        return "queja"
    return None


def build_reply(text_in: str) -> str:
    escalation = needs_escalation(text_in)
    if escalation == "legal":
        print(f"ESCALACION LEGAL: {text_in!r}")
        return RESPUESTA_LEGAL
    if escalation == "queja":
        print(f"ESCALACION QUEJA: {text_in!r}")
        return RESPUESTA_QUEJA

    projects = panel_sync.get_projects()
    matches = panel_sync.find_project(text_in, projects)
    if not matches:
        return "No encontre ese proyecto. Decime el nombre del barrio (ej: 'Campo Madero') y te cuento el estado."
    return "\n\n".join(format_postventa_reply(p) for p in matches[:3])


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
        reply = build_reply(text_in)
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
    panel_sync.get_projects = lambda: [
        {"id": "X1", "nombre": "Campo Madero", "loc": "Ybarlucea", "avanceGestion": 100, "avanceObra": 97}
    ]
    try:
        assert "Campo Madero" in build_reply("campo madero")
        assert "No encontre" in build_reply("proyecto inexistente")
        assert needs_escalation("esto es una estafa, ladrones") == "queja"
        assert needs_escalation("voy a hacer una denuncia") == "legal"
        assert needs_escalation("como va campo madero") is None
        assert build_reply("esto es un boludo estafa") == RESPUESTA_QUEJA
        assert build_reply("voy a llamar a mi abogado") == RESPUESTA_LEGAL
    finally:
        panel_sync.get_projects = original_get_projects

    print("selftest OK")


if __name__ == "__main__":
    import sys

    if len(sys.argv) > 1 and sys.argv[1] == "--selftest":
        selftest()
        sys.exit(0)
    if not VERIFY_TOKEN:
        raise SystemExit("Falta la variable de entorno VERIFY_TOKEN")
    run()
