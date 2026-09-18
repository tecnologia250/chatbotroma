#!/usr/bin/env python3
"""
Dashboard Web: Historial de chats por número/proyecto
"""
import os
import json
import requests
from flask import Flask, render_template_string
from functools import lru_cache

app = Flask(__name__)

UPSTASH_URL = os.environ.get("UPSTASH_REDIS_REST_URL", "").rstrip("/")
UPSTASH_TOKEN = os.environ.get("UPSTASH_REDIS_REST_TOKEN", "")

def _redis(*cmd):
    if not (UPSTASH_URL and UPSTASH_TOKEN):
        return None
    r = requests.post(UPSTASH_URL, headers={"Authorization": f"Bearer {UPSTASH_TOKEN}"},
                      json=list(cmd), timeout=5)
    return r.json().get("result")


@lru_cache(maxsize=1)
def obtener_chats():
    """Lee los chats de Redis, agrupa por número y proyecto."""
    if not (UPSTASH_URL and UPSTASH_TOKEN):
        return {}

    # Obtener todos los historials (keys: hist:numero)
    try:
        keys = _redis("KEYS", "hist:*")
        if not keys:
            return {}
    except:
        return {}

    chats = {}
    for key in keys:
        numero = key.replace("hist:", "")
        try:
            estado_json = _redis("GET", key)
            if estado_json:
                estado = json.loads(estado_json)
                cliente = estado.get("cliente", {})
                proyecto = cliente.get("Proyecto", "Sin proyecto")

                if proyecto not in chats:
                    chats[proyecto] = {}

                chats[proyecto][numero] = {
                    "cliente": f"{cliente.get('Nombre', '')} {cliente.get('Apellido', '')}".strip() or "Sin nombre",
                    "lote": cliente.get('Lote', '?'),
                    "manzana": cliente.get('Manzana', '?'),
                    "mensajes": estado.get("_chat_log", [])[:20],  # Últimos 20 mensajes
                    "fallos": estado.get("fallos", 0),
                    "baja": estado.get("baja", False),
                }
        except:
            pass

    return chats


HTML_TEMPLATE = '''
<!DOCTYPE html>
<html>
<head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>Dashboard Chatbot - Historial de Chats</title>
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
        }
        .badge-lote { background: #e3f2fd; color: #1976d2; }
        .badge-baja { background: #ffebee; color: #c62828; }
        .mensajes {
            display: none;
            margin-top: 10px;
            padding-top: 10px;
            border-top: 1px solid #e0e0e0;
            font-size: 12px;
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
    </style>
</head>
<body>
    <header>
        <h1>📱 Historial de Chats - Grupo Roma Bot</h1>
        <p>Historial completo de conversaciones por proyecto y cliente</p>
    </header>

    <div class="container">
        {% if chats %}
            {% for proyecto, clientes in chats.items() %}
            <div class="proyecto">
                <div class="proyecto-title">🏗️ {{ proyecto }} ({{ clientes|length }} clientes)</div>
                <div class="clientes">
                    {% for numero, info in clientes.items() %}
                    <div class="cliente" onclick="this.nextElementSibling.classList.toggle('show')">
                        <div class="cliente-header">
                            <span>{{ info.cliente }}</span>
                            <div>
                                <span class="badge badge-lote">Lote {{ info.lote }} mz {{ info.manzana }}</span>
                                {% if info.baja %}
                                <span class="badge badge-baja">BAJA</span>
                                {% endif %}
                            </div>
                        </div>
                        <div class="cliente-info">{{ numero }} • {{ info.mensajes|length }} mensajes</div>
                    </div>
                    <div class="mensajes">
                        {% if info.mensajes %}
                            {% for msg in info.mensajes %}
                            <div class="mensaje {% if msg.tipo == 'cliente' %}cliente{% else %}bot{% endif %}">
                                <strong>{% if msg.tipo == 'cliente' %}Cliente:{% else %}Bot:{% endif %}</strong> {{ msg.texto }}
                            </div>
                            {% endfor %}
                        {% else %}
                        <div style="padding: 10px; color: #999;">Sin mensajes registrados</div>
                        {% endif %}
                    </div>
                    {% endfor %}
                </div>
            </div>
            {% endfor %}
        {% else %}
        <div class="empty">
            <h2>📭 Sin chats aún</h2>
            <p>Los chats aparecerán aquí cuando los clientes escriban al bot</p>
        </div>
        {% endif %}
    </div>
</body>
</html>
'''

@app.route('/')
def index():
    chats = obtener_chats()
    return render_template_string(HTML_TEMPLATE, chats=chats)


@app.route('/api/chats')
def api_chats():
    """Retorna JSON de todos los chats"""
    chats = obtener_chats()
    return chats


if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5000))
    app.run(host='0.0.0.0', port=port, debug=False)
