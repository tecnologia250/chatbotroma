#!/usr/bin/env python3
"""
Panel del chatbot: las charlas de WhatsApp como en WhatsApp Web.

- Lista de charlas de los ultimos 3 dias (lo que guarda el bot en Redis).
- Se puede abrir una charla y contestarle al cliente desde el mismo numero del
  bot. Al escribir, el bot se pausa con ese cliente (pausa:<numero>, vence sola a
  las PAUSA_HORAS) para que no se pisen. Se puede reactivar antes con un boton.
- Verificaciones de identidad, con las fotos de boleto y selfie.

No se actualiza solo: carga al abrir y con el boton "Actualizar". Solo la charla
abierta se refresca cada 15 s, y unicamente mientras la pestaña esta a la vista.

Variables: UPSTASH_REDIS_REST_URL/TOKEN y DASHBOARD_USER/PASSWORD. Para mandar
mensajes y ver fotos el panel le pide al bot que lo haga (BOT_URL); no hace falta
cargar el token de WhatsApp aca. Si igual se cargan WHATSAPP_TOKEN y
WHATSAPP_PHONE_ID, el panel lo hace directo.

    python web_dashboard.py --selftest
"""
import hmac
import json
import logging
import os
import re
import secrets
import sys
import threading
import time

import requests
from flask import Flask, Response, jsonify, request, send_from_directory

import clientes

logger = logging.getLogger("dashboard")
logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)-8s | %(message)s")

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 40 * 1024 * 1024   # dos fotos de celular

UPSTASH_URL = os.environ.get("UPSTASH_REDIS_REST_URL", "").rstrip("/")
UPSTASH_TOKEN = os.environ.get("UPSTASH_REDIS_REST_TOKEN", "")
ADMIN_USER = os.environ.get("DASHBOARD_USER", "")
ADMIN_PASSWORD = os.environ.get("DASHBOARD_PASSWORD", "")
# Para ver las fotos (boleto, selfie, lo que mande el cliente) y para contestar
# desde el panel se usa el mismo token y numero del bot.
WHATSAPP_TOKEN = os.environ.get("WHATSAPP_TOKEN", "")
WHATSAPP_PHONE_ID = os.environ.get("WHATSAPP_PHONE_ID", "")
GRAPH = "https://graph.facebook.com/v20.0"
# Si este servicio no tiene el token de WhatsApp, le pide al bot que mande el
# mensaje o traiga la foto (el pedido viaja por Redis con un ticket de un solo uso).
BOT_URL = os.environ.get("BOT_URL", "https://chatbotroma.onrender.com").rstrip("/")
BOT_TIMEOUT = 75   # el bot gratis de Render puede estar dormido (~50 s en despertar)
PAUSA_HORAS = float(os.environ.get("PAUSA_HORAS", "12"))
CHARLA_TTL = 3 * 24 * 3600          # igual que el historial del bot
MENSAJES_EQUIPO_MAX = 30
VENTANA_24H = 24 * 3600              # WhatsApp: texto libre solo hasta 24 h del ultimo mensaje del cliente
CARPETA_FOTOS_OBRA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "portales", "fotos")
_NUMERO_RX = re.compile(r"^\d{8,15}$")
LOGIN_MAX_FALLOS = 8                 # despues de 8 claves mal, esa conexion espera 15 min
LOGIN_BLOQUEO = 15 * 60
VERIF_MAX_POR_IP = 30                # intentos fallidos de verificacion por hora y por conexion
# (solo cuentan los fallidos: muchos clientes del mismo celular/proveedor comparten IP)
# Lo que borra "Borrar la memoria del bot". Quedan la cola de respuestas pendientes
# (pend:/cola, se vacia sola en minutos), los tickets del panel y la dedup de Meta.
PREFIJOS_MEMORIA = ("hist:", "mem:", "verificado:", "equipo:", "pausa:", "vweb:", "vok:", "media:", "vip:")
LISTAS_MEMORIA = ("verificaciones", "derivaciones", "tickets_asignados")


def _ip() -> str:
    """IP del que pide (Render la pasa en X-Forwarded-For)."""
    xff = request.headers.get("X-Forwarded-For", "")
    return (xff.split(",")[0].strip() or request.remote_addr or "?")[:64]


def _cuantos(clave: str) -> int:
    try:
        return int(_redis("GET", clave) or 0)
    except Exception:
        return 0   # si Redis falla no se deja afuera a nadie


def _contar(clave: str, ttl: int) -> int:
    try:
        n = int(_redis("INCR", clave) or 0)
        if n == 1:
            _redis("EXPIRE", clave, str(ttl))
        return n
    except Exception:
        return 0


@app.before_request
def exigir_login():
    if request.path.startswith("/verificar/"):
        return None   # pagina publica para clientes: la protege el link personal que vence
    if not (ADMIN_USER and ADMIN_PASSWORD):
        return Response("Dashboard deshabilitado: faltan DASHBOARD_USER / DASHBOARD_PASSWORD.", 503)
    auth = request.authorization
    if auth is not None and _cuantos(f"login_fail:{_ip()}") >= LOGIN_MAX_FALLOS:
        return Response("Demasiados intentos con la clave equivocada. Probá de nuevo en 15 minutos.", 429)
    ok = auth is not None and hmac.compare_digest(auth.username or "", ADMIN_USER) \
        and hmac.compare_digest(auth.password or "", ADMIN_PASSWORD)
    if not ok:
        if auth is not None:
            n = _contar(f"login_fail:{_ip()}", LOGIN_BLOQUEO)
            logger.warning(f"Clave equivocada en el panel ({n}/{LOGIN_MAX_FALLOS}) desde {_ip()}")
        return Response("Login requerido", 401,
                        {"WWW-Authenticate": 'Basic realm="Dashboard Grupo Roma"'})
    # Las acciones (enviar, pausar) solo desde el propio panel: un formulario de otro
    # sitio no puede mandar este encabezado sin permiso del navegador.
    if request.method == "POST" and request.headers.get("X-Panel") != "1":
        return Response("Solicitud no permitida", 403)


@app.after_request
def encabezados_seguros(resp):
    """Que el navegador no meta el panel en otra pagina, no adivine tipos de archivo,
    no pase el link de verificacion a otros sitios y no guarde datos en cache."""
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["Strict-Transport-Security"] = "max-age=31536000"
    resp.headers["X-Robots-Tag"] = "noindex, nofollow"
    resp.headers["Permissions-Policy"] = "geolocation=(), microphone=(), payment=()"
    resp.headers["Content-Security-Policy"] = (
        "default-src 'self'; img-src 'self' data: blob:; style-src 'self' 'unsafe-inline'; "
        "script-src 'self' 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'; "
        "base-uri 'none'; form-action 'self'; object-src 'none'")
    if not request.path.startswith("/obra/"):
        resp.headers["Cache-Control"] = "no-store"
    return resp


def _redis(*cmd):
    if not (UPSTASH_URL and UPSTASH_TOKEN):
        return None
    r = requests.post(UPSTASH_URL, headers={"Authorization": f"Bearer {UPSTASH_TOKEN}"},
                      json=list(cmd), timeout=5)
    r.raise_for_status()
    return r.json().get("result")


def _json(raw, defecto):
    try:
        return json.loads(raw) if raw else defecto
    except (ValueError, TypeError):
        return defecto


def _mezclar(log_bot: list, equipo: list) -> list:
    """Mensajes del bot/cliente y los que escribio el equipo, en orden de hora."""
    return sorted(list(log_bot) + list(equipo), key=lambda m: m.get("ts", 0))


def _ultimo_del_cliente(mensajes: list) -> int:
    return max((m.get("ts", 0) for m in mensajes if m.get("tipo") == "cliente"), default=0)


def obtener_chats() -> list:
    """Charlas de los ultimos dias, la mas reciente primero. 4 lecturas a Redis
    en total, sin importar cuantas charlas haya."""
    if not (UPSTASH_URL and UPSTASH_TOKEN):
        return []
    try:
        keys = _redis("KEYS", "hist:*") or []
        if not keys:
            return []
        numeros = [k.split(":", 1)[1] for k in keys]
        hists = _redis("MGET", *keys) or []
        equipos = _redis("MGET", *[f"equipo:{n}" for n in numeros]) or []
        pausas = _redis("MGET", *[f"pausa:{n}" for n in numeros]) or []
    except Exception as e:
        logger.error(f"No se pudo leer Redis: {e}")
        return []
    ahora = time.time()
    chats = []
    for n, h, eq, pa in zip(numeros, hists, equipos, pausas, strict=False):
        estado = _json(h, None)
        if not isinstance(estado, dict):
            continue
        cliente = estado.get("cliente") or {}
        mensajes = _mezclar(estado.get("_chat_log", []), _json(eq, []))
        ult_cli = _ultimo_del_cliente(mensajes)
        chats.append({
            "numero": n,
            "nombre": f"{cliente.get('Nombre', '')} {cliente.get('Apellido', '')}".strip(),
            "proyecto": cliente.get("Proyecto") or "",
            "lote": cliente.get("Lote") or "",
            "manzana": cliente.get("Manzana") or "",
            "baja": bool(estado.get("baja")),
            "pausa": _json(pa, None) if pa else None,
            "ultimo": mensajes[-1].get("ts", 0) if mensajes else 0,
            "puede_escribir": bool(ult_cli) and ahora - ult_cli < VENTANA_24H,
            "mensajes": mensajes[-40:],
        })
    chats.sort(key=lambda c: c["ultimo"], reverse=True)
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


def _ticket(pedido: dict) -> str:
    t = secrets.token_urlsafe(32)
    _redis("SET", f"panel:{t}", json.dumps(pedido, ensure_ascii=False), "EX", "120")
    return t


def _mandar_por_bot(numero: str, texto: str) -> tuple:
    t = _ticket({"accion": "enviar", "numero": numero, "texto": texto})
    try:
        r = requests.post(f"{BOT_URL}/panel/enviar/{t}", timeout=BOT_TIMEOUT)
        datos = r.json()
        return bool(datos.get("ok")), datos.get("mensaje", "")
    except Exception as e:
        logger.error(f"El bot no respondio al envio del panel: {e}")
        return False, "El bot no respondió. Probá de nuevo en un minuto."


def _mandar_directo(numero: str, texto: str) -> tuple:
    r = requests.post(f"{GRAPH}/{WHATSAPP_PHONE_ID}/messages",
                      headers={"Authorization": f"Bearer {WHATSAPP_TOKEN}"},
                      json={"messaging_product": "whatsapp", "to": numero, "text": {"body": texto}},
                      timeout=15)
    if r.status_code >= 400:
        logger.error(f"No se pudo enviar desde el panel ({r.status_code}): {r.text}")
        return False, "WhatsApp no aceptó el mensaje. Probá de nuevo en un rato."
    return True, "Enviado."


def borrar_memoria() -> int:
    """Borra charlas, memoria de clientes, verificaciones y pausas. Devuelve cuantas
    claves borro."""
    claves = list(LISTAS_MEMORIA)
    for p in PREFIJOS_MEMORIA:
        claves += _redis("KEYS", p + "*") or []
    borradas = 0
    for i in range(0, len(claves), 200):
        borradas += int(_redis("DEL", *claves[i:i + 200]) or 0)
    return borradas


def _reiniciar_bot() -> bool:
    """Le pide al bot que vacie su copia en memoria (si esta dormido ya esta vacia)."""
    try:
        r = requests.post(f"{BOT_URL}/panel/reiniciar/{_ticket({'accion': 'reiniciar'})}", timeout=BOT_TIMEOUT)
        return bool(r.json().get("ok"))
    except Exception as e:
        logger.error(f"El bot no confirmo el reinicio: {e}")
        return False


def _pausar(numero: str, quien: str):
    dato = json.dumps({"quien": quien, "hasta": int(time.time() + PAUSA_HORAS * 3600)})
    _redis("SET", f"pausa:{numero}", dato, "EX", str(int(PAUSA_HORAS * 3600)))


def enviar(numero: str, texto: str, quien: str) -> tuple:
    """(ok, mensaje). Manda un texto por WhatsApp desde el numero del bot, lo deja
    en el historial y pausa al bot con ese cliente."""
    texto = (texto or "").strip()
    if not _NUMERO_RX.match(numero or ""):
        return False, "Número inválido."
    if not texto:
        return False, "El mensaje está vacío."
    if len(texto) > 4000:
        return False, "El mensaje es muy largo (máximo 4000 caracteres)."
    h = _redis("GET", f"hist:{numero}")
    estado = _json(h, None)
    if not isinstance(estado, dict):
        return False, "No encuentro esa charla (las charlas duran 3 días)."
    ult = _ultimo_del_cliente(estado.get("_chat_log", []))
    if not ult or time.time() - ult >= VENTANA_24H:
        return False, ("Pasaron más de 24 h desde el último mensaje del cliente: WhatsApp no deja escribirle "
                       "texto libre hasta que vuelva a escribir.")
    # se pausa antes de mandar, asi el bot no contesta en el medio
    ya_pausado = _redis("GET", f"pausa:{numero}")
    _pausar(numero, quien)
    if WHATSAPP_TOKEN and WHATSAPP_PHONE_ID:
        ok, msg = _mandar_directo(numero, texto)
    else:
        ok, msg = _mandar_por_bot(numero, texto)
    if not ok:
        if not ya_pausado:
            _redis("DEL", f"pausa:{numero}")   # no salio: el bot sigue atendiendo
        return False, msg
    equipo = _json(_redis("GET", f"equipo:{numero}"), [])
    equipo.append({"tipo": "equipo", "texto": texto, "ts": int(time.time()), "quien": quien})
    _redis("SET", f"equipo:{numero}", json.dumps(equipo[-MENSAJES_EQUIPO_MAX:], ensure_ascii=False),
           "EX", str(CHARLA_TTL))
    return True, "Enviado."


HTML_TEMPLATE = r'''<!DOCTYPE html>
<html lang="es">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Chats · Grupo Roma</title>
<style>
  :root {
    --verde: #00a884; --verde-osc: #008069; --fondo: #efeae2; --panel: #ffffff; --borde: #e9edef;
    --texto: #111b21; --suave: #667781; --mio: #d9fdd3; --bot: #f0f2f5; --aviso: #fff3c4; --rojo: #c62828;
  }
  * { box-sizing: border-box; margin: 0; padding: 0; }
  html, body { height: 100%; }
  body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
         color: var(--texto); background: #d1d7db; }
  .app { display: grid; grid-template-columns: 360px 1fr; height: 100vh; max-width: 1500px; margin: 0 auto;
         background: var(--panel); }
  .lado { display: flex; flex-direction: column; border-right: 1px solid var(--borde); min-height: 0; }
  .barra { background: var(--bot); padding: 10px 14px; display: flex; align-items: center; gap: 8px; min-height: 56px; }
  .barra h1 { font-size: 16px; font-weight: 600; flex: 1; }
  button { font: inherit; cursor: pointer; border: none; border-radius: 18px; padding: 7px 14px;
           background: var(--verde); color: #fff; font-size: 14px; }
  button.gris { background: #fff; color: var(--texto); border: 1px solid var(--borde); }
  button:disabled { opacity: .5; cursor: default; }
  .pestanas { display: flex; border-bottom: 1px solid var(--borde); }
  .pestanas button { flex: 1; border-radius: 0; background: none; color: var(--suave); padding: 10px;
                     border-bottom: 3px solid transparent; }
  .pestanas button.activa { color: var(--verde-osc); border-bottom-color: var(--verde); font-weight: 600; }
  .buscar { padding: 8px 12px; border-bottom: 1px solid var(--borde); }
  .buscar input { width: 100%; padding: 8px 12px; border-radius: 8px; border: none; background: var(--bot); font: inherit; }
  .lista { overflow-y: auto; flex: 1; }
  .item { padding: 12px 14px; border-bottom: 1px solid var(--borde); cursor: pointer; display: grid;
          grid-template-columns: 1fr auto; gap: 2px 8px; }
  .item:hover { background: #f5f6f6; }
  .item.activo { background: #f0f2f5; }
  .item .nom { font-weight: 600; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .item .hora { font-size: 12px; color: var(--suave); }
  .item .prev { font-size: 13px; color: var(--suave); overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
                grid-column: 1 / -1; }
  .chip { display: inline-block; font-size: 11px; padding: 1px 7px; border-radius: 10px; margin-left: 4px;
          background: var(--aviso); color: #6b5300; font-weight: 600; }
  .chip.baja { background: #fde0e0; color: var(--rojo); }
  .chip.espera { background: #dcf8c6; color: #1f6f3f; }
  .reinicio { margin-top: 28px; text-align: left; max-width: 420px; font-size: 13px; }
  .reinicio summary { cursor: pointer; color: var(--suave); }
  .fila-borrar { display: flex; gap: 8px; margin-top: 8px; }
  .fila-borrar input { flex: 1; padding: 8px; border: 1px solid var(--borde); border-radius: 8px; }
  #borrarMemoria { background: #c0392b; }
  .vacio { padding: 30px 20px; color: var(--suave); text-align: center; font-size: 14px; }
  .charla { display: flex; flex-direction: column; min-height: 0; background: var(--fondo); }
  .charla .barra { gap: 10px; }
  .charla .barra .quien { flex: 1; min-width: 0; }
  .charla .barra .quien b { display: block; font-size: 15px; }
  .charla .barra .quien span { font-size: 12px; color: var(--suave); }
  .volver { display: none; background: none; color: var(--texto); font-size: 22px; padding: 0 6px; }
  .aviso { background: var(--aviso); font-size: 13px; padding: 8px 14px; color: #5c4700; }
  .mensajes { flex: 1; overflow-y: auto; padding: 16px 6%; display: flex; flex-direction: column; gap: 4px; }
  .dia { align-self: center; background: #fff; color: var(--suave); font-size: 12px; padding: 4px 10px;
         border-radius: 8px; margin: 8px 0; box-shadow: 0 1px .5px rgba(0,0,0,.13); }
  .msg { max-width: 72%; padding: 6px 9px 18px; border-radius: 8px; font-size: 14.2px; line-height: 1.4;
         position: relative; box-shadow: 0 1px .5px rgba(0,0,0,.13); white-space: pre-wrap; word-wrap: break-word; }
  .msg.cliente { align-self: flex-start; background: #fff; }
  .msg.bot { align-self: flex-end; background: var(--bot); }
  .msg.equipo { align-self: flex-end; background: var(--mio); }
  .msg .de { display: block; font-size: 12px; font-weight: 600; color: var(--verde-osc); margin-bottom: 2px; }
  .msg.bot .de { color: var(--suave); }
  .msg { min-width: 96px; }
  .msg .t { position: absolute; right: 8px; bottom: 3px; font-size: 11px; color: var(--suave); white-space: nowrap; }
  .msg img { display: block; max-width: 260px; max-height: 260px; border-radius: 6px; margin: 4px 0; }
  .msg a { color: #027eb5; }
  .escribir { display: flex; gap: 8px; padding: 10px 14px; background: var(--bot); align-items: flex-end; }
  .escribir textarea { flex: 1; resize: none; border: none; border-radius: 8px; padding: 10px 12px; font: inherit;
                       max-height: 140px; min-height: 42px; }
  .estado-envio { font-size: 12px; color: var(--rojo); padding: 0 14px 8px; background: var(--bot); min-height: 0; }
  .verif { padding: 10px 14px; border-bottom: 1px solid var(--borde); font-size: 13px; word-break: break-word; }
  .verif .no { color: var(--rojo); font-weight: 600; }
  .bienvenida { margin: auto; text-align: center; color: var(--suave); padding: 20px; max-width: 420px; }
  .bienvenida h2 { color: var(--texto); font-weight: 400; margin-bottom: 8px; }
  @media (max-width: 760px) {
    .app { grid-template-columns: 1fr; }
    .app.abierta .lado { display: none; }
    .app:not(.abierta) .charla { display: none; }
    .volver { display: inline-block; }
    .msg { max-width: 88%; }
    .mensajes { padding: 12px 10px; }
  }
</style>
</head>
<body>
<div class="app" id="app">
  <aside class="lado">
    <div class="barra">
      <h1>Grupo Roma · Chats</h1>
      <button class="gris" id="actualizar" type="button" title="Traer lo nuevo">Actualizar</button>
    </div>
    <div class="pestanas">
      <button type="button" class="activa" data-tab="chats">Charlas</button>
      <button type="button" data-tab="verif">Verificaciones</button>
    </div>
    <div class="buscar" id="buscarBox"><input id="buscar" placeholder="Buscar por nombre, número o barrio"></div>
    <div class="lista" id="lista"><div class="vacio">Cargando…</div></div>
    <div class="lista" id="verifs" hidden><div class="vacio">Cargando…</div></div>
  </aside>
  <main class="charla" id="charla">
    <div class="bienvenida" id="bienvenida">
      <h2>Elegí una charla</h2>
      <p>Podés leer lo que habló cada cliente con el bot y contestarle vos desde el mismo número.
         Cuando escribís, el bot se pausa con ese cliente por __HORAS__ h.</p>
      <p id="actualizado" style="margin-top:10px;font-size:12px"></p>
      <details class="reinicio">
        <summary>Borrar la memoria del bot</summary>
        <p>Borra todas las charlas, lo que el bot recuerda de cada cliente, las verificaciones y los pedidos
           de contacto. Los clientes van a tener que verificarse de nuevo. No se puede deshacer.</p>
        <div class="fila-borrar">
          <input id="confirmaBorrar" placeholder="Escribí BORRAR" autocomplete="off">
          <button type="button" id="borrarMemoria">Borrar todo</button>
        </div>
        <p id="estadoBorrar"></p>
      </details>
    </div>
  </main>
</div>
<script>
const HORAS = __HORAS__;
let chats = [], abierto = null, ultimoJson = '';

function esc(v) {
  return String(v ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
function hora(ts) { return ts ? new Date(ts * 1000).toLocaleTimeString('es-AR', {hour: '2-digit', minute: '2-digit'}) : ''; }
function dia(ts) {
  const d = new Date(ts * 1000), hoy = new Date(), ayer = new Date(Date.now() - 864e5);
  if (d.toDateString() === hoy.toDateString()) return 'Hoy';
  if (d.toDateString() === ayer.toDateString()) return 'Ayer';
  return d.toLocaleDateString('es-AR', {weekday: 'long', day: '2-digit', month: '2-digit'});
}
function cuando(ts) {
  if (!ts) return '';
  const d = new Date(ts * 1000);
  return d.toDateString() === new Date().toDateString() ? hora(ts) : d.toLocaleDateString('es-AR', {day: '2-digit', month: '2-digit'});
}
function titulo(c) { return c.nombre || ('+' + c.numero); }
function barrio(c) { return (c.proyecto || 'Sin identificar').split(' - ')[0]; }

async function api(url, datos) {
  const op = datos ? {method: 'POST', headers: {'Content-Type': 'application/json', 'X-Panel': '1'},
                      body: JSON.stringify(datos)} : {};
  const r = await fetch(url, op);
  return r.json();
}

async function cargar() {
  try {
    const txt = await (await fetch('/api/chats')).text();
    if (txt !== ultimoJson) { ultimoJson = txt; chats = JSON.parse(txt); pintarLista(); if (abierto) pintarCharla(false); }
    const el = document.getElementById('actualizado');
    if (el) el.textContent = 'Actualizado a las ' + hora(Date.now() / 1000);
  } catch (e) { console.error(e); }
}

function pintarLista() {
  const q = document.getElementById('buscar').value.toLowerCase().trim();
  const vis = chats.filter(c => !q || (titulo(c) + ' ' + c.numero + ' ' + c.proyecto).toLowerCase().includes(q));
  const lista = document.getElementById('lista');
  if (!vis.length) { lista.innerHTML = '<div class="vacio">' + (chats.length ? 'Nada coincide con la búsqueda.' : 'Todavía no hay charlas en los últimos 3 días.') + '</div>'; return; }
  lista.innerHTML = vis.map(c => {
    const u = c.mensajes[c.mensajes.length - 1] || {};
    const prev = (u.tipo === 'equipo' ? 'Vos: ' : u.tipo === 'bot' ? 'Bot: ' : '') + (u.texto || '');
    const chips = (c.pausa ? '<span class="chip">Bot pausado</span>' : '') +
                  (c.baja ? '<span class="chip baja">Baja</span>' : '') +
                  (u.tipo === 'cliente' && c.pausa ? '<span class="chip espera">Espera respuesta</span>' : '');
    return `<div class="item${abierto === c.numero ? ' activo' : ''}" data-n="${esc(c.numero)}">
      <span class="nom">${esc(titulo(c))}${chips}</span><span class="hora">${esc(cuando(c.ultimo))}</span>
      <span class="prev">${esc(barrio(c))} · ${esc(prev)}</span></div>`;
  }).join('');
}

function burbuja(m) {
  const de = m.tipo === 'cliente' ? '' : m.tipo === 'bot' ? '<span class="de">Bot</span>' : `<span class="de">${esc(m.quien || 'Equipo')}</span>`;
  let extra = '';
  if (m.media) extra += `<a href="/foto/${encodeURIComponent(m.media)}" target="_blank"><img loading="lazy" src="/foto/${encodeURIComponent(m.media)}" alt="foto del cliente" onerror="this.replaceWith('(la foto ya no está disponible)')"></a>`;
  for (const f of (m.obra || [])) extra += `<a href="/obra/${encodeURI(f)}" target="_blank"><img loading="lazy" src="/obra/${encodeURI(f)}" alt="foto de obra"></a>`;
  return `<div class="msg ${esc(m.tipo)}">${de}${esc(m.texto)}${extra}<span class="t">${esc(hora(m.ts))}</span></div>`;
}

function pintarCharla(alFinal) {
  const c = chats.find(x => x.numero === abierto);
  const main = document.getElementById('charla');
  if (!c) { main.innerHTML = '<div class="bienvenida"><h2>Esta charla ya no está</h2><p>Las charlas se guardan 3 días.</p></div>'; return; }
  const box = document.getElementById('mensajes');
  const abajo = alFinal || !box || box.scrollHeight - box.scrollTop - box.clientHeight < 60;
  const borrador = document.getElementById('texto')?.value || '';
  let html = '', diaAnt = '';
  for (const m of c.mensajes) {
    const d = dia(m.ts);
    if (d !== diaAnt) { html += `<div class="dia">${esc(d)}</div>`; diaAnt = d; }
    html += burbuja(m);
  }
  const info = [('+' + c.numero), c.proyecto ? barrio(c) : 'Sin identificar', c.lote ? 'Lote ' + c.lote + (c.manzana ? ' mz ' + c.manzana : '') : '']
               .filter(Boolean).join(' · ');
  const aviso = !c.puede_escribir
      ? '<div class="aviso">Pasaron más de 24 h desde el último mensaje del cliente: WhatsApp no deja escribirle hasta que vuelva a escribir.</div>'
      : c.pausa ? `<div class="aviso">El bot está pausado con este cliente (hasta las ${esc(hora(c.pausa.hasta))}). Contestás vos.</div>` : '';
  main.innerHTML = `
    <div class="barra">
      <button class="volver" id="volver" type="button" aria-label="Volver">‹</button>
      <div class="quien"><b>${esc(titulo(c))}</b><span>${esc(info)}</span></div>
      <button type="button" class="gris" id="pausa">${c.pausa ? 'Reactivar bot' : 'Pausar bot'}</button>
    </div>
    ${aviso}
    <div class="mensajes" id="mensajes">${html || '<div class="vacio">Sin mensajes.</div>'}</div>
    <div class="escribir">
      <textarea id="texto" rows="1" title="Enter envía · Shift+Enter baja de línea" placeholder="${c.puede_escribir ? 'Escribí un mensaje' : 'No se puede escribir por ahora'}" ${c.puede_escribir ? '' : 'disabled'}></textarea>
      <button type="button" id="enviar" ${c.puede_escribir ? '' : 'disabled'}>Enviar</button>
    </div>
    <div class="estado-envio" id="estadoEnvio"></div>`;
  const nb = document.getElementById('mensajes');
  if (abajo) {
    nb.scrollTop = nb.scrollHeight;
    // las fotos cargan despues: al terminar, seguimos abajo de todo
    nb.querySelectorAll('img').forEach(i => i.addEventListener('load', () => { nb.scrollTop = nb.scrollHeight; }));
  }
  const ta = document.getElementById('texto');
  ta.value = borrador;
  ta.addEventListener('keydown', e => { if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); mandar(); } });
  ta.addEventListener('input', () => { ta.style.height = 'auto'; ta.style.height = Math.min(ta.scrollHeight, 140) + 'px'; });
  document.getElementById('enviar').onclick = mandar;
  document.getElementById('pausa').onclick = () => cambiarPausa(c);
  document.getElementById('volver').onclick = () => { abierto = null; document.getElementById('app').classList.remove('abierta'); pintarLista(); };
}

async function mandar() {
  const ta = document.getElementById('texto'), btn = document.getElementById('enviar'), est = document.getElementById('estadoEnvio');
  const texto = ta.value.trim();
  if (!texto) return;
  btn.disabled = true; est.textContent = '';
  try {
    const r = await api('/api/enviar', {numero: abierto, texto});
    if (r.ok) { ta.value = ''; ultimoJson = ''; await cargar(); pintarCharla(true); }
    else { est.textContent = r.mensaje; }
  } catch (e) { est.textContent = 'No se pudo enviar. Revisá la conexión.'; }
  btn.disabled = false;
}

async function cambiarPausa(c) {
  await api('/api/pausa', {numero: c.numero, pausar: !c.pausa});
  ultimoJson = ''; await cargar();
}

async function cargarVerifs() {
  const lista = await (await fetch('/api/verificaciones')).json();
  const box = document.getElementById('verifs');
  if (!lista.length) { box.innerHTML = '<div class="vacio">Todavía no hay verificaciones.</div>'; return; }
  box.innerHTML = lista.map(linea => {
    let t = esc(linea).replace('nombre NO coincide', '<span class="no">nombre NO coincide</span>');
    t = t.replace(/(boleto|selfie): ([\w.-]+)/g, (m, que, id) => id === 'sin-id' ? m : `${que}: <a href="/foto/${id}" target="_blank">ver foto</a>`);
    return `<div class="verif">${t}</div>`;
  }).join('');
}

document.getElementById('lista').addEventListener('click', e => {
  const it = e.target.closest('.item');
  if (!it) return;
  abierto = it.dataset.n;
  document.getElementById('app').classList.add('abierta');
  pintarLista(); pintarCharla(true);
});
document.getElementById('buscar').addEventListener('input', pintarLista);
document.getElementById('actualizar').addEventListener('click', () => {
  ultimoJson = ''; cargar();
  if (!document.getElementById('verifs').hidden) cargarVerifs();
});
document.querySelectorAll('.pestanas button').forEach(b => b.addEventListener('click', () => {
  document.querySelectorAll('.pestanas button').forEach(x => x.classList.toggle('activa', x === b));
  const v = b.dataset.tab === 'verif';
  document.getElementById('verifs').hidden = !v;
  document.getElementById('lista').hidden = v;
  document.getElementById('buscarBox').hidden = v;
  if (v) cargarVerifs();
}));
document.addEventListener('click', async e => {
  if (e.target.id !== 'borrarMemoria') return;
  const est = document.getElementById('estadoBorrar'), conf = document.getElementById('confirmaBorrar').value;
  if (conf.trim().toUpperCase() !== 'BORRAR') { est.textContent = 'Escribí BORRAR para confirmar.'; return; }
  e.target.disabled = true; est.textContent = 'Borrando… (si el bot está dormido puede tardar un minuto)';
  try {
    const r = await api('/api/reiniciar', {confirmar: conf});
    est.textContent = r.mensaje;
    if (r.ok) { document.getElementById('confirmaBorrar').value = ''; ultimoJson = ''; cargar(); }
  } catch (err) { est.textContent = 'No se pudo. Probá de nuevo.'; }
  e.target.disabled = false;
});
// Solo la charla abierta se refresca, y solo con la pestaña a la vista.
setInterval(() => { if (abierto && document.visibilityState === 'visible') cargar(); }, 15000);
cargar();
</script>
</body>
</html>'''


def _quien() -> str:
    return (request.authorization.username if request.authorization else "") or "Equipo"


@app.route('/')
def index():
    horas = f"{PAUSA_HORAS:g}"
    return Response(HTML_TEMPLATE.replace("__HORAS__", horas), mimetype="text/html")


@app.route('/api/chats')
def api_chats():
    return jsonify(obtener_chats())


@app.route('/api/verificaciones')
def api_verificaciones():
    return jsonify(obtener_verificaciones())


@app.route('/api/enviar', methods=["POST"])
def api_enviar():
    datos = request.get_json(silent=True) or {}
    try:
        ok, msg = enviar(str(datos.get("numero", "")), str(datos.get("texto", "")), _quien())
    except Exception as e:
        logger.error(f"Error al enviar desde el panel: {e}")
        ok, msg = False, "No se pudo enviar. Probá de nuevo en un rato."
    return jsonify({"ok": ok, "mensaje": msg})


@app.route('/api/pausa', methods=["POST"])
def api_pausa():
    datos = request.get_json(silent=True) or {}
    numero = str(datos.get("numero", ""))
    if not _NUMERO_RX.match(numero):
        return jsonify({"ok": False, "mensaje": "Número inválido."})
    try:
        if datos.get("pausar"):
            _pausar(numero, _quien())
        else:
            _redis("DEL", f"pausa:{numero}")
    except Exception as e:
        logger.error(f"No se pudo cambiar la pausa de {numero}: {e}")
        return jsonify({"ok": False, "mensaje": "No se pudo. Probá de nuevo."})
    return jsonify({"ok": True})


@app.route('/api/reiniciar', methods=["POST"])
def api_reiniciar():
    datos = request.get_json(silent=True) or {}
    if str(datos.get("confirmar", "")).strip().upper() != "BORRAR":
        return jsonify({"ok": False, "mensaje": "Escribí BORRAR para confirmar."})
    try:
        n = borrar_memoria()
    except Exception as e:
        logger.error(f"No se pudo borrar la memoria: {e}")
        return jsonify({"ok": False, "mensaje": "No se pudo borrar. Probá de nuevo en un rato."})
    bot = _reiniciar_bot()
    logger.warning(f"Memoria del bot borrada por {_quien()} ({n} claves, bot avisado: {bot})")
    msg = f"Listo: memoria borrada ({n} registros)."
    if not bot:
        msg += " El bot no respondió; si estaba despierto, se limpia solo en 2 h o al reiniciarlo en Render."
    return jsonify({"ok": True, "mensaje": msg})


@app.route('/foto/<media_id>')
def foto(media_id):
    """Foto que mando el cliente (boleto, selfie u otra), pedida a WhatsApp en el
    momento: no se guarda en ningun lado."""
    if not re.fullmatch(r"[\w.-]{1,80}", media_id):
        return Response("Id inválido", 400)
    if not WHATSAPP_TOKEN:
        try:
            r = requests.get(f"{BOT_URL}/panel/foto/{_ticket({'accion': 'foto', 'media': media_id})}",
                             timeout=BOT_TIMEOUT)
        except Exception as e:
            logger.error(f"El bot no respondio la foto {media_id}: {e}")
            return Response("No se pudo traer la foto. Probá de nuevo en un rato.", 502)
        return Response(r.content, r.status_code,
                        {"Content-Type": r.headers.get("Content-Type", "application/octet-stream"),
                         "Cache-Control": "private, no-store"})
    auth = {"Authorization": f"Bearer {WHATSAPP_TOKEN}"}
    try:
        info = requests.get(f"{GRAPH}/{media_id}", headers=auth, timeout=10)
        if info.status_code != 200:
            return Response("WhatsApp ya no tiene esta foto (las guarda unos 30 días).", 404)
        archivo = requests.get(info.json()["url"], headers=auth, timeout=20)
        archivo.raise_for_status()
    except Exception as e:
        logger.error(f"No se pudo traer la foto {media_id}: {e}")
        return Response("No se pudo traer la foto. Probá de nuevo en un rato.", 502)
    tipo = archivo.headers.get("Content-Type", "application/octet-stream")
    return Response(archivo.content, 200, {"Content-Type": tipo, "Cache-Control": "private, no-store"})


@app.route('/obra/<path:archivo>')
def foto_obra(archivo):
    """Fotos de obra que manda el bot (estan en el repo, en portales/fotos)."""
    return send_from_directory(CARPETA_FOTOS_OBRA, archivo, max_age=86400)


# ------------------- verificacion de titular (pagina publica) -------------------
# El bot manda al cliente un link personal (vweb:<token> en Redis, vence en 1 h).
# Aca el cliente carga nombre, DNI, la foto de la primera hoja del boleto y una
# selfie. El DNI se busca en el padron y no se guarda; las fotos solo se revisan
# (que sean imagenes) y se descartan. En Redis queda solo el resultado (vok:<numero>:
# titular, barrio, lote) y se le avisa al bot, que le escribe al cliente.
VERIF_MAX_INTENTOS = 5
_CAMPOS_TITULAR = ("Apellido", "Nombre", "Proyecto", "Lote", "Manzana")
_FIRMAS_IMAGEN = (b"\xff\xd8\xff", b"\x89PNG", b"RIFF", b"GIF8")


def _es_imagen(archivo) -> bool:
    if not archivo or not archivo.filename:
        return False
    cabeza = archivo.stream.read(64)
    archivo.stream.seek(0, 2)
    tam = archivo.stream.tell()
    archivo.stream.close()   # no se guarda en ningun lado
    heic = b"ftyp" in cabeza[:16] and any(m in cabeza[:32] for m in (b"heic", b"heix", b"mif1", b"heif"))
    return tam > 5 * 1024 and (cabeza.startswith(_FIRMAS_IMAGEN) or heic)


def _palabras(s: str) -> set:
    return {w for w in re.findall(r"[a-z]+", clientes._norm(s)) if len(w) > 2}


def _buscar_titular(dni: str, nombre: str, barrios: list):
    """(filas, coincide, error). Las filas solo con los datos del titular, sin DNI."""
    filas = clientes.buscar_por_dni(dni)
    if barrios:
        filas = [f for f in filas if f.get("Proyecto") in barrios] or filas
    if not filas:
        return None, False, "Ese DNI no figura entre los titulares. Revisalo: tiene que ser el del titular que figura en el boleto."
    dicho = _palabras(nombre)
    coincide = [f for f in filas if dicho & _palabras(f"{f.get('Nombre', '')} {f.get('Apellido', '')}")]
    if not clientes.misma_persona(filas):
        if not (coincide and clientes.misma_persona(coincide)):
            return None, False, "Ese DNI figura con más de un titular. Escribí tu nombre y apellido tal como figuran en el boleto."
        filas = coincide
    return [{k: f.get(k, "") for k in _CAMPOS_TITULAR} for f in filas], bool(coincide), None


def _avisar_bot(numero: str):
    t = _ticket({"accion": "verificado", "numero": numero})
    try:
        requests.post(f"{BOT_URL}/panel/verificado/{t}", timeout=BOT_TIMEOUT)
    except Exception as e:
        logger.error(f"No se pudo avisar al bot de la verificacion de {numero}: {e}")


VERIF_HTML = """<!DOCTYPE html>
<html lang="es"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex, nofollow">
<title>Confirmación de titular · Grupo Roma</title>
<style>
  :root { --azul:#0E3672; --texto:#1b2430; --suave:#5d6875; --borde:#d9dee5; --fondo:#f3f5f8; --rojo:#b42318; --verde:#1f7a4d; }
  * { box-sizing:border-box; margin:0; padding:0; }
  body { font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif; background:var(--fondo);
         color:var(--texto); line-height:1.45; }
  main { max-width:480px; margin:0 auto; padding:24px 16px 40px; }
  .marca { font-size:12px; letter-spacing:.14em; text-transform:uppercase; color:var(--suave); font-weight:600; }
  h1 { font-size:24px; line-height:1.2; margin:8px 0 6px; color:var(--azul); }
  p.sub { color:var(--suave); font-size:15px; margin-bottom:18px; }
  form, .caja { background:#fff; border:1px solid var(--borde); border-radius:14px; padding:18px; }
  label { display:block; font-weight:600; font-size:15px; margin:14px 0 6px; }
  label:first-child { margin-top:0; }
  .ayuda { font-weight:400; color:var(--suave); font-size:13px; display:block; margin-top:2px; }
  input[type=text], input[type=tel] { width:100%; font:inherit; font-size:16px; padding:11px 12px; border:1px solid var(--borde); border-radius:10px; }
  input[type=file] { width:100%; font-size:14px; padding:10px; border:1px dashed var(--borde); border-radius:10px; background:#fafbfc; }
  .ok { display:flex; gap:10px; align-items:flex-start; margin-top:16px; font-size:14px; color:var(--suave); font-weight:400; }
  .ok input { margin-top:3px; width:18px; height:18px; flex:none; }
  button { width:100%; margin-top:18px; font:inherit; font-size:16px; font-weight:600; color:#fff; background:var(--azul);
           border:none; border-radius:10px; padding:13px; cursor:pointer; }
  button:disabled { opacity:.6; }
  .error { background:#fdecea; color:var(--rojo); border-radius:10px; padding:10px 12px; font-size:14px; margin-bottom:14px; }
  .listo h1 { color:var(--verde); }
  .nota { font-size:12.5px; color:var(--suave); margin-top:16px; }
</style></head>
<body><main>__CUERPO__</main>
<script>
  const f = document.querySelector('form');
  if (f) f.addEventListener('submit', () => { const b = f.querySelector('button'); b.disabled = true; b.textContent = 'Enviando…'; });
</script>
</body></html>"""

VERIF_FORM = """
<div class="marca">Grupo Roma · Postventa</div>
<h1>Confirmá que sos el titular</h1>
<p class="sub">Es un paso de seguridad para pasarte información de tu lote por WhatsApp. Te lleva un minuto.</p>
__ERROR__
<form method="post" enctype="multipart/form-data">
  <label for="nombre">Nombre y apellido</label>
  <input type="text" id="nombre" name="nombre" autocomplete="name" required value="__NOMBRE__">
  <label for="dni">DNI del titular del lote <span class="ayuda">Sin puntos. El que figura en el boleto.</span></label>
  <input type="tel" id="dni" name="dni" inputmode="numeric" pattern="[0-9. ]{6,12}" required>
  <label for="boleto">Foto de la primera hoja del boleto <span class="ayuda">Solo esa hoja.</span></label>
  <input type="file" id="boleto" name="boleto" accept="image/*" required>
  <label for="selfie">Una selfie</label>
  <input type="file" id="selfie" name="selfie" accept="image/*" capture="user" required>
  <label class="ok"><input type="checkbox" name="acepto" required> Acepto que Grupo Roma use estos datos solo para confirmar que soy el titular del lote.</label>
  <button type="submit">Confirmar</button>
  <p class="nota">Tu DNI se usa solo para buscarte entre los titulares y no se guarda. Las fotos se revisan en el momento y no se guardan. Ley 25.326 de Protección de Datos Personales.</p>
</form>"""

VERIF_LISTO = """
<div class="caja listo">
  <div class="marca">Grupo Roma · Postventa</div>
  <h1>¡Listo, ya confirmamos tus datos!</h1>
  <p class="sub" style="margin:0">Volvé a WhatsApp: en un momento te escribimos por ahí con la información de tu lote.</p>
</div>"""

VERIF_VENCIDO = """
<div class="caja">
  <div class="marca">Grupo Roma · Postventa</div>
  <h1>Este link ya no está activo</h1>
  <p class="sub" style="margin:0">Los links duran 1 hora y sirven una sola vez. Volvé a WhatsApp y escribinos: te mandamos uno nuevo.</p>
</div>"""

VERIF_BLOQUEADO = """
<div class="caja">
  <div class="marca">Grupo Roma · Postventa</div>
  <h1>No pudimos confirmar tus datos</h1>
  <p class="sub" style="margin:0">Hubo varios intentos sin coincidencia. Volvé a WhatsApp y contanos qué pasó, así lo vemos con el equipo.</p>
</div>"""


def _pagina(cuerpo: str, status: int = 200) -> Response:
    return Response(VERIF_HTML.replace("__CUERPO__", cuerpo), status,
                    {"Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store",
                     "X-Robots-Tag": "noindex", "Referrer-Policy": "no-referrer"})


def _esc(s: str) -> str:
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


@app.route('/verificar/<token>', methods=["GET", "POST"])
def verificar_titular(token):
    if not re.fullmatch(r"[A-Za-z0-9_-]{20,64}", token or ""):
        return _pagina(VERIF_VENCIDO, 404)
    try:
        datos = _json(_redis("GET", f"vweb:{token}"), None)
    except Exception as e:
        logger.error(f"Verificacion: no se pudo leer el link: {e}")
        datos = None
    if not isinstance(datos, dict) or not datos.get("numero"):
        return _pagina(VERIF_VENCIDO, 404)
    if request.method == "GET":
        return _pagina(VERIF_FORM.replace("__ERROR__", "").replace("__NOMBRE__", ""))

    if datos.get("intentos", 0) >= VERIF_MAX_INTENTOS or _cuantos(f"vip:{_ip()}") >= VERIF_MAX_POR_IP:
        return _pagina(VERIF_BLOQUEADO, 429)
    nombre = (request.form.get("nombre") or "").strip()[:80]
    dni = re.sub(r"\D", "", request.form.get("dni") or "")

    def error(msg):
        _contar(f"vip:{_ip()}", 3600)
        datos["intentos"] = datos.get("intentos", 0) + 1
        _redis("SET", f"vweb:{token}", json.dumps(datos), "KEEPTTL")
        if datos["intentos"] >= VERIF_MAX_INTENTOS:
            return _pagina(VERIF_BLOQUEADO, 429)
        cuerpo = VERIF_FORM.replace("__ERROR__", f'<div class="error">{_esc(msg)}</div>').replace("__NOMBRE__", _esc(nombre))
        return _pagina(cuerpo, 400)

    if len(_palabras(nombre)) < 2:
        return error("Escribí tu nombre y apellido.")
    if not 6 <= len(dni) <= 9:
        return error("Revisá el DNI: tiene que tener entre 7 y 8 números.")
    if not request.form.get("acepto"):
        return error("Para seguir, marcá que aceptás el uso de tus datos para la confirmación.")
    if not _es_imagen(request.files.get("boleto")):
        return error("Falta la foto de la primera hoja del boleto (tiene que ser una imagen).")
    if not _es_imagen(request.files.get("selfie")):
        return error("Falta la selfie (tiene que ser una foto).")
    filas, coincide, msg = _buscar_titular(dni, nombre, datos.get("barrios") or [])
    if msg:
        return error(msg)
    numero = datos["numero"]
    resultado = {"filas": filas, "nombre": nombre, "coincide": coincide, "extra": bool(datos.get("extra"))}
    _redis("SET", f"vok:{numero}", json.dumps(resultado, ensure_ascii=False), "EX", "3600")
    _redis("DEL", f"vweb:{token}")
    logger.info(f"Verificacion web completa para {numero} ({filas[0].get('Proyecto')})")
    threading.Thread(target=_avisar_bot, args=(numero,), daemon=True).start()
    return _pagina(VERIF_LISTO)


def selftest():
    global UPSTASH_URL, UPSTASH_TOKEN, ADMIN_USER, ADMIN_PASSWORD, WHATSAPP_TOKEN, WHATSAPP_PHONE_ID, _redis
    import base64
    base, enviados = {}, []
    ahora = int(time.time())

    def falso_redis(*c):
        op = c[0]
        if op == "KEYS":
            pre = c[1].rstrip("*")
            return [k for k in base if k.startswith(pre)]
        if op == "MGET":
            return [base.get(k) for k in c[1:]]
        if op == "GET":
            return base.get(c[1])
        if op == "SET":
            base[c[1]] = c[2]
            return "OK"
        if op == "DEL":
            return sum(int(base.pop(k, None) is not None) for k in c[1:])
        if op == "INCR":
            base[c[1]] = str(int(base.get(c[1], 0)) + 1)
            return int(base[c[1]])
        if op == "EXPIRE":
            return 1
        if op == "LRANGE":
            return []
        raise AssertionError(c)

    class _Resp:
        status_code, text = 200, ""

        def json(self):
            return {"messages": [{"id": "wamid.X"}], "ok": True, "mensaje": "Enviado."}

    orig = (UPSTASH_URL, UPSTASH_TOKEN, ADMIN_USER, ADMIN_PASSWORD, WHATSAPP_TOKEN, WHATSAPP_PHONE_ID, _redis)
    orig_post = requests.post
    UPSTASH_URL, UPSTASH_TOKEN, ADMIN_USER, ADMIN_PASSWORD = "http://x", "x", "ana", "clave"
    WHATSAPP_TOKEN, WHATSAPP_PHONE_ID, _redis = "tok", "123", falso_redis
    requests.post = lambda url, **kw: (enviados.append((url, kw)), _Resp())[1]
    try:
        base["hist:5493411111111"] = json.dumps({
            "cliente": {"Nombre": "Ana", "Apellido": "Gomez", "Proyecto": "COMUNIDAD EVOLUTIVA - PUEBLO ESTHER",
                        "Lote": "9", "Manzana": "C"},
            "_chat_log": [{"tipo": "cliente", "texto": "hola", "ts": ahora - 600},
                          {"tipo": "cliente", "texto": "(foto)", "ts": ahora - 500, "media": "M1"},
                          {"tipo": "bot", "texto": "Te dejo la última foto de obra:", "ts": ahora - 490,
                           "obra": ["cepe/2026-10-06-clesape-canos.jpg"]}]})
        base["hist:5493412222222"] = json.dumps({"cliente": None, "_chat_log": [
            {"tipo": "cliente", "texto": "hola", "ts": ahora - 30 * 3600}]})
        base["hist:roto"] = "no es json"
        c = app.test_client()
        auth = {"Authorization": "Basic " + base64.b64encode(b"ana:clave").decode()}
        assert c.get("/").status_code == 401                                   # pide login
        r = c.get("/", headers=auth)
        assert r.status_code == 200 and "Elegí una charla" in r.get_data(as_text=True)
        for k in ("X-Frame-Options", "Content-Security-Policy", "X-Content-Type-Options", "Referrer-Policy"):
            assert k in r.headers, k
        assert r.headers["Cache-Control"] == "no-store"
        # clave equivocada: a los 8 intentos esa conexion queda bloqueada 15 min (aun con la clave buena)
        mala = {"Authorization": "Basic " + base64.b64encode(b"ana:mal").decode(), "X-Forwarded-For": "9.9.9.9"}
        for _ in range(LOGIN_MAX_FALLOS):
            assert c.get("/api/chats", headers=mala).status_code == 401
        assert c.get("/api/chats", headers=dict(auth, **{"X-Forwarded-For": "9.9.9.9"})).status_code == 429
        assert c.get("/api/chats", headers=auth).status_code == 200            # otra conexion sigue entrando
        base.pop("login_fail:9.9.9.9")
        lista = c.get("/api/chats", headers=auth).get_json()
        assert [x["numero"] for x in lista] == ["5493411111111", "5493412222222"]   # la mas reciente primero
        assert lista[0]["puede_escribir"] and not lista[1]["puede_escribir"]      # ventana de 24 h
        assert lista[0]["nombre"] == "Ana Gomez" and lista[0]["mensajes"][1]["media"] == "M1"
        # sin el encabezado del panel, no se puede mandar (otro sitio no puede usarlo)
        assert c.post("/api/enviar", json={"numero": "5493411111111", "texto": "x"}, headers=auth).status_code == 403
        h = dict(auth, **{"X-Panel": "1"})
        r = c.post("/api/enviar", json={"numero": "5493411111111", "texto": "Hola Ana, soy Pablo"}, headers=h).get_json()
        assert r["ok"], r
        assert enviados[-1][1]["json"]["text"]["body"] == "Hola Ana, soy Pablo"
        assert json.loads(base["pausa:5493411111111"])["quien"] == "ana"          # el bot se pausa
        lista = c.get("/api/chats", headers=auth).get_json()
        assert lista[0]["mensajes"][-1]["tipo"] == "equipo" and lista[0]["pausa"]
        r = c.post("/api/enviar", json={"numero": "5493412222222", "texto": "hola"}, headers=h).get_json()
        assert not r["ok"] and "24 h" in r["mensaje"]                               # fuera de la ventana
        assert not c.post("/api/enviar", json={"numero": "abc", "texto": "x"}, headers=h).get_json()["ok"]
        assert c.post("/api/pausa", json={"numero": "5493411111111", "pausar": False}, headers=h).get_json()["ok"]
        # sin token en este servicio: el envio lo hace el bot, con un ticket en Redis
        WHATSAPP_TOKEN = ""
        r = c.post("/api/enviar", json={"numero": "5493411111111", "texto": "por el bot"}, headers=h).get_json()
        assert r["ok"], r
        url_bot = enviados[-1][0]
        assert url_bot.startswith(BOT_URL + "/panel/enviar/")
        pedido = json.loads(base["panel:" + url_bot.rsplit("/", 1)[-1]])
        assert pedido == {"accion": "enviar", "numero": "5493411111111", "texto": "por el bot"}
        # si el bot no puede, avisa y no deja al bot pausado
        base.pop("pausa:5493411111111", None)
        requests.post = lambda url, **kw: (_ for _ in ()).throw(TimeoutError("dormido"))
        r = c.post("/api/enviar", json={"numero": "5493411111111", "texto": "x"}, headers=h).get_json()
        assert not r["ok"] and "bot no respondió" in r["mensaje"] and "pausa:5493411111111" not in base
        assert "pausa:5493411111111" not in base
        assert c.get("/obra/cepe/2026-10-06-clesape-canos.jpg", headers=auth).status_code == 200

        # --- pagina de verificacion (publica, sin login) ---
        import io
        orig_padron = clientes._padron
        clientes._padron = lambda: [
            {"Apellido": "Martinez", "Nombre": "Mariano", "Proyecto": "COMUNIDAD EVOLUTIVA - PUEBLO ESTHER",
             "Lote": "9", "Manzana": "C", "DNI": "44444444", "Email": "x@x.com", "Domicilio": "Calle 1"}]
        try:
            WHATSAPP_TOKEN = ""
            requests.post = lambda url, **kw: (enviados.append((url, kw)), _Resp())[1]
            assert c.get("/verificar/" + "z" * 30).status_code == 404                # link inexistente
            tk = "t" * 32
            base["vweb:" + tk] = json.dumps({"numero": "5493413333333", "extra": False, "barrios": []})
            r = c.get("/verificar/" + tk)                                              # sin login
            assert r.status_code == 200 and "Confirmá que sos el titular" in r.get_data(as_text=True)
            jpg = b"\xff\xd8\xff\xe0" + b"0" * 9000

            def mandar(dni, nombre="Mariano Martinez", fotos=True):
                d = {"nombre": nombre, "dni": dni, "acepto": "on"}
                if fotos:
                    d["boleto"] = (io.BytesIO(jpg), "boleto.jpg")
                    d["selfie"] = (io.BytesIO(jpg), "selfie.jpg")
                return c.post("/verificar/" + tk, data=d, content_type="multipart/form-data")
            r = mandar("12345678")
            assert r.status_code == 400 and "no figura entre los titulares" in r.get_data(as_text=True)
            assert mandar("44444444", fotos=False).status_code == 400                 # faltan las fotos
            r = mandar("44.444.444")
            assert r.status_code == 200 and "ya confirmamos tus datos" in r.get_data(as_text=True)
            res = json.loads(base["vok:5493413333333"])
            assert res["coincide"] and res["filas"][0]["Lote"] == "9"
            assert "44444444" not in base["vok:5493413333333"] and "Email" not in res["filas"][0]   # sin DNI ni datos de mas
            assert "vweb:" + tk not in base                                            # el link se usa una vez
            time.sleep(0.2)
            assert any(u.startswith(BOT_URL + "/panel/verificado/") for u, _ in enviados)   # avisa al bot
            assert mandar("44444444").status_code == 404
            base["vweb:" + tk] = json.dumps({"numero": "5493413333333"})
            for _ in range(VERIF_MAX_INTENTOS - 1):
                mandar("11111111")
            assert mandar("11111111").status_code == 429                               # demasiados intentos
        finally:
            clientes._padron = orig_padron
        # --- borrar la memoria del bot ---
        h = dict(auth, **{"X-Panel": "1"})
        base.update({"mem:5493411111111": "{}", "verificado:5493411111111": "{}", "verificaciones": "[]",
                     "pend:5493419999999": "[]", "media:CEPE|x": "M"})
        assert not c.post("/api/reiniciar", json={"confirmar": "no"}, headers=h).get_json()["ok"]
        assert "mem:5493411111111" in base
        assert c.post("/api/reiniciar", json={"confirmar": "BORRAR"}, headers=auth).status_code == 403
        requests.post = lambda url, **kw: (enviados.append((url, kw)), _Resp())[1]
        r = c.post("/api/reiniciar", json={"confirmar": "borrar"}, headers=h).get_json()
        assert r["ok"], r
        assert not [k for k in base if k.split(":")[0] in ("hist", "mem", "verificado", "equipo", "media")
                    or k == "verificaciones"], base.keys()
        assert "pend:5493419999999" in base                                       # la cola pendiente queda
        assert enviados[-1][0].startswith(BOT_URL + "/panel/reiniciar/")
        assert json.loads(base["panel:" + enviados[-1][0].rsplit("/", 1)[-1]]) == {"accion": "reiniciar"}
        assert c.get("/api/chats", headers=auth).get_json() == []
        assert c.get("/obra/../wsp_bot.py", headers=auth).status_code == 404
        assert c.get("/foto/..%2Fx", headers=auth).status_code in (400, 404)
    finally:
        UPSTASH_URL, UPSTASH_TOKEN, ADMIN_USER, ADMIN_PASSWORD, WHATSAPP_TOKEN, WHATSAPP_PHONE_ID, _redis = orig
        requests.post = orig_post
    logger.info("dashboard selftest OK")


if __name__ == '__main__':
    if len(sys.argv) > 1 and sys.argv[1] == "--selftest":
        selftest()
        sys.exit(0)
    port = int(os.environ.get('PORT', '5000'))
    app.run(host='0.0.0.0', port=port, debug=False)
