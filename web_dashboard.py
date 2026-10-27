#!/usr/bin/env python3
"""
Dashboard Web: Historial de chats por número/proyecto (tiempo real)
"""
import hmac
import json
import logging
import os
import re

import requests
from flask import Flask, Response, render_template_string, request

logger = logging.getLogger("dashboard")
logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)-8s | %(message)s")

app = Flask(__name__)

UPSTASH_URL = os.environ.get("UPSTASH_REDIS_REST_URL", "").rstrip("/")
UPSTASH_TOKEN = os.environ.get("UPSTASH_REDIS_REST_TOKEN", "")
ADMIN_USER = os.environ.get("DASHBOARD_USER", "")
ADMIN_PASSWORD = os.environ.get("DASHBOARD_PASSWORD", "")
# Para ver las fotos de la verificacion (boleto y selfie) el dashboard las pide a
# WhatsApp con el mismo token del bot. WhatsApp las guarda unos 30 dias.
WHATSAPP_TOKEN = os.environ.get("WHATSAPP_TOKEN", "")


@app.before_request
def exigir_login():
    if not (ADMIN_USER and ADMIN_PASSWORD):
        return Response("Dashboard deshabilitado: faltan DASHBOARD_USER / DASHBOARD_PASSWORD.", 503)
    auth = request.authorization
    ok = auth is not None and hmac.compare_digest(auth.username or "", ADMIN_USER) \
        and hmac.compare_digest(auth.password or "", ADMIN_PASSWORD)
    if not ok:
        return Response("Login requerido", 401,
                        {"WWW-Authenticate": 'Basic realm="Dashboard Grupo Roma"'})


def _redis(*cmd):
    if not (UPSTASH_URL and UPSTASH_TOKEN):
        return None
    r = requests.post(UPSTASH_URL, headers={"Authorization": f"Bearer {UPSTASH_TOKEN}"},
                      json=list(cmd), timeout=5)
    return r.json().get("result")


def obtener_chats():
    """Lee los chats de Redis, agrupa por número y proyecto."""
    if not (UPSTASH_URL and UPSTASH_TOKEN):
        return {}

    # Todos los historiales (keys: hist:numero), leidos de una sola vez con MGET.
    try:
        keys = _redis("KEYS", "hist:*") or []
        valores = _redis("MGET", *keys) if keys else []
    except Exception as e:
        logger.error(f"No se pudo leer Redis: {e}")
        return {}

    chats = {}
    for key, estado_json in zip(keys, valores or [], strict=False):
        numero = key.replace("hist:", "")
        try:
            if estado_json:
                estado = json.loads(estado_json)
                # quien todavia no se identifico tiene "cliente": None
                cliente = estado.get("cliente") or {}
                proyecto = cliente.get("Proyecto") or "Sin identificar"

                if proyecto not in chats:
                    chats[proyecto] = {}

                chats[proyecto][numero] = {
                    "cliente": f"{cliente.get('Nombre', '')} {cliente.get('Apellido', '')}".strip() or "Sin nombre",
                    "lote": cliente.get('Lote', '?'),
                    "manzana": cliente.get('Manzana', '?'),
                    "mensajes": estado.get("_chat_log", [])[-20:],  # Últimos 20 mensajes
                    "fallos": estado.get("fallos", 0),
                    "baja": estado.get("baja", False),
                }
        except Exception as e:
            logger.error(f"Historial ilegible para {numero}: {e}")

    return chats


def obtener_verificaciones() -> list:
    """Ultimas verificaciones de identidad (las mas nuevas primero)."""
    if not (UPSTASH_URL and UPSTASH_TOKEN):
        return []
    try:
        return list(reversed(_redis("LRANGE", "verificaciones", "-100", "-1") or []))
    except Exception as e:
        logger.error(f"No se pudieron leer las verificaciones: {e}")
        return []


HTML_TEMPLATE = '''<!DOCTYPE html>
<html>
<head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>Dashboard Chatbot - Historial en Tiempo Real</title>
    <style>
        * { margin: 0; padding: 0; box-sizing: border-box; }
        body {
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
            background: #f5f5f5;
            color: #333;
        }
        header {
            background: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
            color: white;
            padding: 30px;
            text-align: center;
            position: relative;
        }
        .status {
            position: absolute;
            top: 15px;
            right: 20px;
            font-size: 12px;
            background: rgba(255,255,255,0.2);
            padding: 8px 16px;
            border-radius: 20px;
            color: inherit;
            border: 1px solid rgba(255,255,255,0.5);
            font-size: 14px;
            cursor: pointer;
        }
        .status:hover { background: rgba(255,255,255,0.35); }
        .status.live::before {
            content: "●";
            color: #4caf50;
            margin-right: 5px;
            animation: blink 1s infinite;
        }
        @keyframes blink {
            0%, 49% { opacity: 1; }
            50%, 100% { opacity: 0.5; }
        }
        .container { max-width: 1200px; margin: 0 auto; padding: 20px; }
        .proyecto { margin: 30px 0; }
        .proyecto-title {
            background: #667eea;
            color: white;
            padding: 15px;
            border-radius: 5px 5px 0 0;
            font-size: 18px;
            font-weight: bold;
        }
        .clientes {
            background: white;
            border-radius: 0 0 5px 5px;
            box-shadow: 0 2px 8px rgba(0,0,0,0.1);
            overflow: hidden;
        }
        .cliente {
            border-bottom: 1px solid #e0e0e0;
            padding: 15px;
            cursor: pointer;
            transition: background 0.2s;
        }
        .cliente:hover { background: #f9f9f9; }
        .cliente-header {
            display: flex;
            justify-content: space-between;
            align-items: center;
            font-weight: bold;
            margin-bottom: 5px;
        }
        .cliente-info {
            font-size: 12px;
            color: #666;
        }
        .badge {
            display: inline-block;
            padding: 3px 8px;
            border-radius: 3px;
            font-size: 11px;
            font-weight: bold;
            margin-left: 5px;
        }
        .badge-lote { background: #e3f2fd; color: #1976d2; }
        .badge-baja { background: #ffebee; color: #c62828; }
        .mensajes {
            display: none;
            margin-top: 10px;
            padding-top: 10px;
            border-top: 1px solid #e0e0e0;
            font-size: 12px;
            max-height: 300px;
            overflow-y: auto;
        }
        .mensajes.show { display: block; }
        .mensaje {
            margin: 5px 0;
            padding: 5px;
            border-left: 3px solid #ccc;
            padding-left: 10px;
        }
        .mensaje.cliente {
            border-left-color: #667eea;
            color: #667eea;
            font-weight: bold;
        }
        .mensaje.bot {
            border-left-color: #4caf50;
            color: #2e7d32;
        }
        .empty {
            text-align: center;
            padding: 40px;
            color: #999;
        }
        #contenedor { min-height: 400px; }
        .verif { background: white; border-radius: 5px; box-shadow: 0 2px 8px rgba(0,0,0,0.1);
                 padding: 15px; margin-top: 20px; font-size: 12px; }
        .verif h2 { font-size: 16px; margin-bottom: 10px; }
        .verif div { padding: 6px 0; border-bottom: 1px solid #eee; word-break: break-word; }
        .verif .no { color: #c62828; font-weight: bold; }
        .verif a { color: #667eea; margin-left: 6px; }
    </style>
</head>
<body>
    <header>
        <h1>📱 Historial de Chats - Grupo Roma Bot</h1>
        <p>Se carga al abrir. Para ver lo nuevo, tocá "Actualizar".</p>
        <button class="status" id="actualizar" type="button">Actualizar</button>
        <span id="actualizado" style="margin-left:10px;font-size:13px;opacity:.85"></span>
    </header>

    <div class="container">
        <div class="verif" id="verificaciones"><h2>🪪 Verificaciones de identidad</h2><p>Cargando...</p></div>
        <div id="contenedor">
            <div class="empty">
                <p>Cargando...</p>
            </div>
        </div>
    </div>

    <script>
        // El refresco cada 5 s vuelve a dibujar todo: guardamos que chats estaban
        // abiertos (y donde estaba el scroll) para no cerrarlos mientras se leen.
        const abiertos = new Set();
        let ultimoJson = '';

        // Todo lo que escribe un cliente se muestra como texto, nunca como HTML.
        function esc(v) {
            return String(v ?? '').replace(/[&<>"']/g, c => ({
                '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
            }[c]));
        }

        document.addEventListener('click', ev => {
            const fila = ev.target.closest('.cliente');
            if (fila) toggleChat(fila.dataset.numero, fila);
        });

        function toggleChat(numero, el) {
            const box = el.nextElementSibling;
            box.classList.toggle('show');
            if (box.classList.contains('show')) abiertos.add(numero);
            else abiertos.delete(numero);
        }

        function renderChats(chats) {
            const container = document.getElementById('contenedor');
            const scrolls = {};
            container.querySelectorAll('.mensajes.show').forEach(box => {
                scrolls[box.dataset.numero] = box.scrollTop;
            });

            if (!chats || Object.keys(chats).length === 0) {
                container.innerHTML = '<div class="empty"><h2>📭 Sin chats aún</h2><p>Los chats aparecerán aquí cuando los clientes escriban al bot</p></div>';
                return;
            }

            let html = '';
            for (const [proyecto, clientes] of Object.entries(chats)) {
                html += `<div class="proyecto">
                    <div class="proyecto-title">🏗️ ${esc(proyecto)} (${Object.keys(clientes).length} clientes)</div>
                    <div class="clientes">`;

                for (const [numero, info] of Object.entries(clientes)) {
                    const badge_baja = info.baja ? '<span class="badge badge-baja">BAJA</span>' : '';
                    html += `
                        <div class="cliente" data-numero="${esc(numero)}">
                            <div class="cliente-header">
                                <span>${esc(info.cliente)}</span>
                                <div>
                                    <span class="badge badge-lote">Lote ${esc(info.lote)} mz ${esc(info.manzana)}</span>
                                    ${badge_baja}
                                </div>
                            </div>
                            <div class="cliente-info">${esc(numero)} • ${info.mensajes.length} mensajes</div>
                        </div>
                        <div class="mensajes${abiertos.has(numero) ? ' show' : ''}" data-numero="${esc(numero)}">`;

                    if (info.mensajes.length > 0) {
                        for (const msg of info.mensajes) {
                            const tipo = msg.tipo === 'cliente' ? 'cliente' : 'bot';
                            const label = msg.tipo === 'cliente' ? 'Cliente:' : 'Bot:';
                            html += `<div class="mensaje ${tipo}"><strong>${label}</strong> ${esc(msg.texto)}</div>`;
                        }
                    } else {
                        html += '<div style="padding: 10px; color: #999;">Sin mensajes registrados</div>';
                    }
                    html += '</div>';
                }

                html += '</div></div>';
            }

            container.innerHTML = html;
            container.querySelectorAll('.mensajes.show').forEach(box => {
                if (box.dataset.numero in scrolls) box.scrollTop = scrolls[box.dataset.numero];
            });
        }

        function cargarChats() {
            fetch('/api/chats')
                .then(r => r.text())
                .then(txt => {
                    if (txt === ultimoJson) return;  // sin cambios: no tocamos nada
                    ultimoJson = txt;
                    renderChats(JSON.parse(txt));
                })
                .catch(e => console.error('Error:', e));
        }

        function cargarVerificaciones() {
            fetch('/api/verificaciones').then(r => r.json()).then(lista => {
                let html = '<h2>🪪 Verificaciones de identidad</h2>';
                if (!lista.length) html += '<p>Todavía no hay verificaciones.</p>';
                for (const linea of lista) {
                    let t = esc(linea).replace('nombre NO coincide', '<span class="no">nombre NO coincide</span>');
                    t = t.replace(/(boleto|selfie): ([\\w.-]+)/g,
                        (m, que, id) => id === 'sin-id' ? m : `${que}: <a href="/foto/${id}" target="_blank">ver foto</a>`);
                    html += `<div>${t}</div>`;
                }
                document.getElementById('verificaciones').innerHTML = html;
            }).catch(e => console.error('Error:', e));
        }

        // Sin actualizacion automatica: el panel no se mira todo el dia y cada
        // lectura gasta comandos de Redis. Se carga al abrir y con el boton.
        function actualizar() {
            cargarVerificaciones();
            cargarChats();
            const h = new Date().toLocaleTimeString('es-AR', {hour: '2-digit', minute: '2-digit'});
            document.getElementById('actualizado').textContent = 'Actualizado a las ' + h;
        }
        document.getElementById('actualizar').addEventListener('click', actualizar);
        actualizar();
    </script>
</body>
</html>'''

@app.route('/')
def index():
    return render_template_string(HTML_TEMPLATE)


@app.route('/api/chats')
def api_chats():
    """Retorna JSON de todos los chats"""
    return obtener_chats()


@app.route('/api/verificaciones')
def api_verificaciones():
    return obtener_verificaciones()


@app.route('/foto/<media_id>')
def foto(media_id):
    """Foto del boleto o selfie, pedida a WhatsApp en el momento (no se guarda)."""
    if not re.fullmatch(r"[\w.-]{1,80}", media_id):
        return Response("Id inválido", 400)
    if not WHATSAPP_TOKEN:
        return Response("Para ver las fotos, cargá WHATSAPP_TOKEN en el servicio del dashboard.", 503)
    auth = {"Authorization": f"Bearer {WHATSAPP_TOKEN}"}
    try:
        info = requests.get(f"https://graph.facebook.com/v20.0/{media_id}", headers=auth, timeout=10)
        if info.status_code != 200:
            return Response("WhatsApp ya no tiene esta foto (las guarda unos 30 días).", 404)
        archivo = requests.get(info.json()["url"], headers=auth, timeout=20)
        archivo.raise_for_status()
    except Exception as e:
        logger.error(f"No se pudo traer la foto {media_id}: {e}")
        return Response("No se pudo traer la foto. Probá de nuevo en un rato.", 502)
    tipo = archivo.headers.get("Content-Type", "application/octet-stream")
    return Response(archivo.content, 200, {"Content-Type": tipo, "Cache-Control": "private, no-store"})


if __name__ == '__main__':
    port = int(os.environ.get('PORT', '5000'))
    app.run(host='0.0.0.0', port=port, debug=False)
