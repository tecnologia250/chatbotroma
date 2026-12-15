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
import datetime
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
import envios
import portales
import registro

logger = logging.getLogger("dashboard")
logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)-8s | %(message)s")

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 40 * 1024 * 1024   # dos fotos de celular

UPSTASH_URL = os.environ.get("UPSTASH_REDIS_REST_URL", "").rstrip("/")
UPSTASH_TOKEN = os.environ.get("UPSTASH_REDIS_REST_TOKEN", "")
ADMIN_USER = os.environ.get("DASHBOARD_USER", "")
ADMIN_PASSWORD = os.environ.get("DASHBOARD_PASSWORD", "")


def _leer_equipo(texto: str) -> dict:
    """DASHBOARD_EQUIPO="Luz:clave1, Max:clave2" -> {"Luz": "clave1", ...}. Cada
    persona entra con su nombre, y lo que hace queda a su nombre."""
    salida = {}
    for parte in re.split(r"[,;\n]+", texto or ""):
        if ":" in parte:
            nombre, clave = parte.split(":", 1)
            if nombre.strip() and len(clave.strip()) >= 8:
                salida[nombre.strip()] = clave.strip()
    return salida


EQUIPO = _leer_equipo(os.environ.get("DASHBOARD_EQUIPO", ""))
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
# "Borrar todo": charlas, fichas, registro permanente, semaforo, delegaciones, notas,
# estadisticas y anotadas. NO borra: respuestas del equipo, respuestas rapidas,
# info de barrios, ni las bajas de difusion (optout: quien pidio no recibir mas).
PREFIJOS_MEMORIA = ("hist:", "mem:", "verificado:", "equipo:", "pausa:", "vweb:", "vok:", "media:", "vip:",
                    "log:", "ficha:", "deleg:", "notas:", "st:", "salud:")
LISTAS_MEMORIA = ("verificaciones", "derivaciones", "derivaciones_ok", "tickets_asignados", "no_entendidas",
                  "delegaciones")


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


def _clave_ok(usuario: str, clave: str) -> bool:
    if hmac.compare_digest(usuario, ADMIN_USER) and hmac.compare_digest(clave, ADMIN_PASSWORD):
        return True
    esperada = EQUIPO.get(usuario)
    return esperada is not None and hmac.compare_digest(clave, esperada)


@app.before_request
def exigir_login():
    if request.path.startswith("/verificar/"):
        return None   # pagina publica para clientes: la protege el link personal que vence
    if not (ADMIN_USER and ADMIN_PASSWORD):
        return Response("Dashboard deshabilitado: faltan DASHBOARD_USER / DASHBOARD_PASSWORD.", 503)
    auth = request.authorization
    if auth is not None and _cuantos(f"login_fail:{_ip()}") >= LOGIN_MAX_FALLOS:
        return Response("Demasiados intentos con la clave equivocada. Probá de nuevo en 15 minutos.", 429)
    ok = auth is not None and _clave_ok(auth.username or "", auth.password or "")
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
        fichas_ = _redis("MGET", *[f"ficha:{n}" for n in numeros]) or []
        delegs = _redis("MGET", *[f"deleg:{n}" for n in numeros]) or []
    except Exception as e:
        logger.error(f"No se pudo leer Redis: {e}")
        return []
    ahora = time.time()
    chats = []
    for n, h, eq, pa, fi, dl in zip(numeros, hists, equipos, pausas, fichas_ or [None] * len(numeros),
                                    delegs or [None] * len(numeros), strict=False):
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
            "color": registro.semaforo(_json(fi, {}), _json(dl, None), ahora)["color"] if fi else "gris",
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
    registro.anotar_equipo(numero, texto, quien)
    return True, "Enviado."


# ------------------------------------------------------------ semaforo y barrios
# Cada charla queda guardada para siempre (registro.py, lo escribe el bot) con una
# ficha por cliente. Aca se arma el semaforo, la delegacion y los datos por barrio.

registro.configurar(redis=lambda *c: _redis(*c))
DELEG_TTL = 365 * 24 * 3600
DELEG_ATRASO = 48 * 3600        # un caso delegado sin resolver despues de 2 dias, "atrasado"
NOTAS_MAX = 100
_TZ_AR = datetime.timezone(datetime.timedelta(hours=-3))
ESTADOS_DELEG = {"pendiente": "Pendiente", "en_curso": "En curso", "resuelto": "Resuelto"}
_ORDEN_COLOR = {"rojo": 0, "amarillo": 1, "verde": 2, "gris": 3}


def _mget(claves: list) -> list:
    salida = []
    for i in range(0, len(claves), 200):
        salida += _redis("MGET", *claves[i:i + 200]) or []
    return salida


def fichas() -> list:
    """Todos los clientes que alguna vez hablaron con el bot, con su semaforo."""
    claves = _redis("KEYS", "ficha:*") or []
    if not claves:
        return []
    numeros = [k.split(":", 1)[1] for k in claves]
    datos, delegs = _mget(claves), _mget([f"deleg:{n}" for n in numeros])
    ahora = time.time()
    salida = []
    for n, raw, dl in zip(numeros, datos, delegs, strict=False):
        f = _json(raw, None)
        if not isinstance(f, dict):
            continue
        d = _json(dl, None) if dl else None
        sem = registro.semaforo(f, d, ahora)
        temas = sorted((f.get("temas") or {}).items(), key=lambda x: -x[1])[:4]
        abierto_d = bool(d) and d.get("estado") in ("pendiente", "en_curso")
        sem["atrasado"] = abierto_d and ahora - (d.get("desde") or d.get("ts") or ahora) > DELEG_ATRASO
        salida.append({"numero": n, "nombre": f.get("nombre") or "", "barrio": f.get("barrio") or "",
                       "lote": f.get("lote") or "", "mz": f.get("mz") or "", "primera": f.get("primera", 0),
                       "ultima": f.get("ultima", 0), "ult_cli": f.get("ult_cli", 0), "ult_txt": f.get("ult_txt", ""),
                       "n": f.get("n", 0), "temas": [{"tema": t, "veces": v} for t, v in temas],
                       "deleg": d, **sem})
    salida.sort(key=lambda x: (_ORDEN_COLOR.get(x["color"], 9), -x["ultima"]))
    return salida


def barrios(todas: list | None = None) -> dict:
    """Lo ultimo de cada barrio (lo publica el bot al refrescar los paneles) y
    lo que preguntan sus clientes."""
    pub = _json(_redis("GET", "barrios:resumen"), {}) if (UPSTASH_URL and UPSTASH_TOKEN) else {}
    lista = pub.get("barrios") or portales.resumenes()
    if todas is None:
        todas = fichas() if (UPSTASH_URL and UPSTASH_TOKEN) else []
    todas = [f for f in todas if not f.get("prueba")]   # numeros de prueba del equipo: no cuentan
    ahora = time.time()
    por = {}
    for f in todas:
        b = por.setdefault(f["barrio"] or "Sin identificar", {"clientes": 0, "activos_30": 0, "rojo": 0, "amarillo": 0,
                                                              "reunion": 0, "temas": {}})
        b["clientes"] += 1
        b["activos_30"] += int(ahora - (f["ult_cli"] or 0) < 30 * 86400)
        b["rojo"] += int(f["color"] == "rojo")
        b["amarillo"] += int(f["color"] == "amarillo")
        b["reunion"] += int(f["reunion"])
        for t in f["temas"]:
            b["temas"][t["tema"]] = b["temas"].get(t["tema"], 0) + t["veces"]
    for b in por.values():
        b["temas"] = [{"tema": t, "veces": v} for t, v in sorted(b["temas"].items(), key=lambda x: -x[1])[:5]]
    try:
        propios = _mget([f"contexto:{r['barrio']}" for r in lista]) if lista and (UPSTASH_URL and UPSTASH_TOKEN) else []
    except Exception:
        propios = []
    for r, raw in zip(lista, propios or [None] * len(lista), strict=False):
        r["charlas"] = por.pop(r["barrio"], None)
        c = _json(raw, None) if raw else None
        if c:
            r["contexto"], r["contexto_por"], r["contexto_ts"] = c.get("texto", ""), c.get("por", ""), c.get("ts")
    try:
        no_ent = [_json(x, {}) for x in (_redis("LRANGE", "no_entendidas", "-40", "-1") or [])][::-1]
    except Exception:
        no_ent = []
    def _dia(ts):
        return datetime.datetime.fromtimestamp(ts or 0, _TZ_AR).date()
    hoy = _dia(ahora)
    kpi = {"clientes": sum(1 for f in todas if f["n"]),
           "hoy": sum(1 for f in todas if f["ult_cli"] and _dia(f["ult_cli"]) == hoy),
           "semana": sum(1 for f in todas if ahora - (f["ult_cli"] or 0) < 7 * 86400),
           "rojo": sum(1 for f in todas if f["color"] == "rojo"),
           "reunion": sum(1 for f in todas if f["reunion"]),
           "delegados": sum(1 for f in todas if (f["deleg"] or {}).get("estado") in ("pendiente", "en_curso")),
           "atrasados": sum(1 for f in todas if f.get("atrasado"))}
    return {"barrios": lista, "otros": por, "no_entendidas": no_ent, "kpi": kpi, "publicado": pub.get("t")}


def inicio() -> dict:
    """La pantalla de inicio: numeros del dia, actividad, a quien atender, como
    esta cada barrio y que se pregunta."""
    todas = [f for f in (fichas() if (UPSTASH_URL and UPSTASH_TOKEN) else []) if not f.get("prueba")]
    b = barrios(todas)
    temas = {}
    for f in todas:
        for t in f["temas"]:
            temas[t["tema"]] = temas.get(t["tema"], 0) + t["veces"]
    resp = {}
    for f in todas:
        d = f["deleg"] or {}
        if d.get("estado") in ("pendiente", "en_curso") and d.get("a"):
            resp[d["a"]] = resp.get(d["a"], 0) + 1
    try:
        act = registro.actividad(14) if (UPSTASH_URL and UPSTASH_TOKEN) else []
    except Exception as e:
        logger.error(f"Actividad: {e}")
        act = []
    atender = [f for f in todas if f["color"] in ("rojo", "amarillo") or f.get("atrasado")][:12]
    semana = act[-7:]
    m, ne = sum(x["mensajes"] for x in semana), sum(x.get("no_entendidos", 0) for x in semana)
    b["kpi"]["entendio"] = round(100 * (m - ne) / m) if m else None
    b["kpi"]["oport"] = sum(1 for f in todas if f.get("oport"))
    try:
        horas = registro.horarios(14) if (UPSTASH_URL and UPSTASH_TOKEN) else []
    except Exception as e:
        logger.error(f"Horarios: {e}")
        horas = []
    return {"kpi": b["kpi"], "actividad": act, "atender": atender, "horarios": horas,
            "barrios": [{k: x.get(k) for k in ("barrio", "nombre", "gestion", "obra", "etapa", "alertas", "dias_novedad",
                                               "novedad", "charlas")} for x in b["barrios"]],
            "temas": [{"tema": t, "veces": v} for t, v in sorted(temas.items(), key=lambda x: -x[1])[:8]],
            "no_entendidas": b["no_entendidas"][:6], "responsables": [{"a": a, "abiertos": n} for a, n in
                                                                      sorted(resp.items(), key=lambda x: -x[1])]}


_CAMPOS_CSV = [("numero", "Teléfono"), ("nombre", "Nombre"), ("barrio", "Barrio"), ("lote", "Lote"), ("mz", "Manzana"),
               ("color", "Semáforo"), ("motivos", "Motivos"), ("animo", "Ánimo"), ("reunion", "Quiere reunión"),
               ("deleg_a", "Delegado a"), ("deleg_estado", "Estado"), ("deleg_nota", "Nota"), ("primera", "Primera charla"),
               ("ult_cli", "Último mensaje"), ("n", "Mensajes"), ("ult_txt", "Último texto")]


def _tel(n: str) -> str:
    """5493415551234 -> 54 9 341 555-1234 (con espacios y sin '+', Excel lo deja como texto)."""
    if n.startswith("549") and len(n) == 13:
        return f"54 9 {n[3:6]} {n[6:9]}-{n[9:]}"
    return " ".join([n[:2], n[2:]])


def clientes_csv() -> str:
    """Planilla de clientes (se abre en Excel: separada por ';' y con BOM)."""
    def fecha(ts):
        return datetime.datetime.fromtimestamp(ts, _TZ_AR).strftime("%d/%m/%Y %H:%M") if ts else ""

    def celda(v):
        v = str(v).replace('"', '""').replace("\r", " ").replace("\n", " ")
        if v[:1] in ("=", "+", "-", "@"):   # que Excel no lo tome como formula
            v = "'" + v
        return f'"{v}"'
    filas = [";".join(celda(t) for _, t in _CAMPOS_CSV)]
    for f in fichas():
        d = f["deleg"] or {}
        fila = dict(f, motivos=" / ".join(f["motivos"]), reunion="Sí" if f["reunion"] else "",
                    deleg_a=d.get("a", ""), deleg_estado=ESTADOS_DELEG.get(d.get("estado"), ""),
                    deleg_nota=d.get("nota", ""), primera=fecha(f["primera"]), ult_cli=fecha(f["ult_cli"]),
                    numero=_tel(f["numero"]))
        filas.append(";".join(celda(fila.get(k, "")) for k, _ in _CAMPOS_CSV))
    return "\ufeff" + "\r\n".join(filas) + "\r\n"


def delegar(numero: str, a: str, nota: str, estado: str, quien: str) -> tuple:
    numero = re.sub(r"\D", "", numero or "")
    if not re.fullmatch(r"\d{8,15}", numero):
        return False, "Número inválido."
    if estado not in ESTADOS_DELEG:
        return False, "Estado inválido."
    a, nota = (a or "").strip()[:60], (nota or "").strip()[:1000]
    if estado != "resuelto" and not a:
        return False, "Escribí a quién se lo delegás."
    previo = _json(_redis("GET", f"deleg:{numero}"), {})
    d = {"a": a or previo.get("a", ""), "nota": nota, "estado": estado, "por": quien, "ts": int(time.time()),
         "desde": previo.get("desde") if previo.get("estado") in ("pendiente", "en_curso") else int(time.time())}
    _redis("SET", f"deleg:{numero}", json.dumps(d, ensure_ascii=False), "EX", str(DELEG_TTL))
    _redis("RPUSH", "delegaciones", json.dumps({"n": numero, **d}, ensure_ascii=False))
    _redis("LTRIM", "delegaciones", "-500", "-1")
    logger.info(f"Delegacion {numero[-4:]}: {estado} -> {d['a']} (por {quien})")
    return True, ESTADOS_DELEG[estado]


def responsables() -> list:
    """Nombres a los que ya se delego algo (para sugerirlos)."""
    raw = _redis("LRANGE", "delegaciones", "-200", "-1") or []
    return sorted(({_json(x, {}).get("a", "") for x in raw} | set(EQUIPO)) - {""})


# ------------------------------------------------------------ envios fuera de la IA
# Plantillas aprobadas por Meta: a un cliente (aunque hayan pasado 24 h) o a todos
# los clientes verificados de uno o varios barrios (difusion). La difusion la manda
# el bot de a poco, con tope diario y pausa sola si la calidad del numero baja.

envios.configurar(redis=lambda *c: _redis(*c), token=WHATSAPP_TOKEN, phone_id=WHATSAPP_PHONE_ID,
                  waba_id=os.environ.get("WHATSAPP_WABA_ID", ""))


def _directo() -> bool:
    """Este servicio tiene el token de WhatsApp (si no, se le pide al bot)."""
    return bool(WHATSAPP_TOKEN and WHATSAPP_PHONE_ID)


def _al_bot(accion: str, extra: dict | None = None, metodo: str = "GET") -> dict:
    """Le pide algo al bot con un ticket de un solo uso. Nunca tira error."""
    try:
        t = _ticket({"accion": accion, **(extra or {})})
        llamar = requests.post if metodo == "POST" else requests.get
        r = llamar(f"{BOT_URL}/panel/{accion}/{t}", timeout=BOT_TIMEOUT)
        return r.json()
    except Exception as e:
        logger.error(f"El bot no respondio '{accion}': {e}")
        return {"ok": False, "error": "El bot no respondió. Probá de nuevo en un minuto.",
                "mensaje": "El bot no respondió. Probá de nuevo en un minuto."}


def _despertar_difusion():
    """Avisa al bot que hay una difusion para mandar (en segundo plano: si el bot
    esta dormido tarda en despertar; igual la retoma solo cuando arranca)."""
    threading.Thread(target=_al_bot, args=("difusion", None, "POST"), daemon=True).start()


def estado_whatsapp() -> dict:
    est = envios.estado_numero(forzar=True) if _directo() else _al_bot("estado")
    if _directo():
        est.update(envios_hoy=int(_redis("GET", f"envios_dia:{envios._hoy()}") or 0), tope_dia=envios.MAX_DIA)
    return est


def lista_plantillas() -> dict:
    return envios.plantillas() if _directo() and envios._cfg.get("waba_id") else _al_bot("plantillas")


def _barrio_de(fila: dict) -> str:
    proyecto = (fila or {}).get("Proyecto") or ""
    return clientes.panel_nombre(proyecto) or proyecto.split(" - ")[0].strip().title() or "Sin barrio"


def contactos_verificados() -> list:
    """[{numero, nombre, barrios}] de los clientes que se verificaron con el bot
    (son los unicos numeros que tenemos: el padron no trae telefonos)."""
    claves = _redis("KEYS", "verificado:*") or []
    salida = []
    for i in range(0, len(claves), 200):
        tanda = claves[i:i + 200]
        for k, raw in zip(tanda, _redis("MGET", *tanda) or [], strict=False):
            d = _json(raw, None)
            if not isinstance(d, dict):
                continue
            filas = [d.get("cliente") or {}] + list(d.get("mis_lotes") or [])
            barrios = sorted({_barrio_de(f) for f in filas if f.get("Proyecto")})
            cli = d.get("cliente") or {}
            salida.append({"numero": k.split(":", 1)[1], "nombre": cli.get("Nombre") or d.get("nombre") or "",
                           "barrios": barrios})
    return salida


def destinatarios_por_barrio() -> dict:
    fuera = envios.bajas()
    cuenta = {}
    for c in contactos_verificados():
        if c["numero"] in fuera:
            continue
        for b in c["barrios"]:
            cuenta[b] = cuenta.get(b, 0) + 1
    return {"barrios": [{"barrio": b, "cantidad": n} for b, n in sorted(cuenta.items())], "bajas": len(fuera)}


def _numeros_sueltos(texto: str) -> tuple:
    """Numeros pegados a mano (uno por linea o separados por coma). (validos, invalidos)."""
    ok, mal = [], []
    for parte in re.split(r"[\n,;]+", texto or ""):
        if not parte.strip():
            continue
        n = re.sub(r"\D", "", parte)
        if len(n) == 10:          # 341 555 1234 -> 549 341 555 1234
            n = "549" + n
        (ok if re.fullmatch(r"\d{11,15}", n) else mal).append(n or parte.strip())
    return ok, mal


def armar_destinatarios(barrios: list, sueltos: str) -> tuple:
    """(lista para crear_difusion, cuantos se descartan por baja, numeros invalidos)."""
    fuera = envios.bajas()
    elegidos, vistos, de_baja = [], set(), 0
    for c in contactos_verificados():
        comunes = [b for b in c["barrios"] if b in barrios]
        if not comunes or c["numero"] in vistos:
            continue
        vistos.add(c["numero"])
        if c["numero"] in fuera:
            de_baja += 1
            continue
        elegidos.append({"numero": c["numero"], "nombre": c["nombre"], "barrio": comunes[0]})
    validos, invalidos = _numeros_sueltos(sueltos)
    for n in validos:
        if n in vistos:
            continue
        vistos.add(n)
        if n in fuera:
            de_baja += 1
            continue
        elegidos.append({"numero": n, "nombre": "", "barrio": ""})
    return elegidos, de_baja, invalidos


def _texto_plantilla(texto: str, valores: list) -> str:
    for i, v in enumerate(valores, 1):
        texto = texto.replace("{{%d}}" % i, v)
    return texto


def mandar_plantilla(numero: str, nombre: str, idioma: str, valores: list, texto: str,
                     pausar: bool, quien: str) -> tuple:
    """(ok, mensaje). Una plantilla a un cliente; queda en su charla del panel."""
    numero = re.sub(r"\D", "", numero or "")
    if len(numero) == 10:
        numero = "549" + numero
    if not re.fullmatch(r"\d{11,15}", numero):
        return False, "Número inválido. Escribilo con código de país, por ejemplo 5493415551234."
    if not nombre:
        return False, "Elegí una plantilla."
    if any(not str(v).strip() for v in valores):
        return False, "Completá todos los datos de la plantilla."
    if numero in envios.bajas():
        return False, "Ese cliente pidió la baja: no se le puede mandar avisos."
    if _directo():
        ok, res = envios.plantilla(numero, nombre, idioma, valores)
        msg = "" if ok else res
    else:
        r = _al_bot("plantilla", {"numero": numero, "nombre": nombre, "idioma": idioma, "valores": valores}, "POST")
        ok, msg = bool(r.get("ok")), r.get("mensaje") or ""
    if not ok:
        return False, msg or "WhatsApp no aceptó el mensaje."
    if pausar:
        _pausar(numero, quien)
    equipo = _json(_redis("GET", f"equipo:{numero}"), [])
    equipo.append({"tipo": "equipo", "texto": _texto_plantilla(texto or f"(plantilla {nombre})", valores)[:4000],
                   "ts": int(time.time()), "quien": f"{quien} · plantilla"})
    _redis("SET", f"equipo:{numero}", json.dumps(equipo[-MENSAJES_EQUIPO_MAX:], ensure_ascii=False),
           "EX", str(CHARLA_TTL))
    registro.anotar_equipo(numero, equipo[-1]["texto"], f"{quien} · plantilla")
    return True, "Enviado." + (" El bot queda pausado con este cliente: si contesta, le respondés vos." if pausar else "")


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
  #bannerSalud { background: var(--rojo); color: #fff; padding: 8px 16px; font-size: 14px; position: sticky; top: 0; z-index: 50; }
  #bannerSalud a { color: #fff; text-decoration: underline; margin-left: 6px; }
  .aviso-salud { background: #fff6dc; border-left: 3px solid #c99a00; padding: 6px 10px; border-radius: 4px; margin: 6px 0; }
  .chip.oport-compra, .chip.oport-cambio { background: #d7f0ff; color: #0b5c8a; }
  .chip.oport-venta { background: #ece3ff; color: #5b3aa8; }
  .chip.oport-riesgo { background: #fde0e0; color: var(--rojo); }
  .chip.oport-reunion { background: #f0f2f5; color: var(--texto); }
  .oportunidad { border-left: 3px solid #0b5c8a; padding: 4px 8px; margin: 6px 0; background: #f5fbff; border-radius: 4px; }
  .oportunidad.sensible { border-left-color: var(--rojo); background: #fff5f5; }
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
  .envios { flex: 1; overflow-y: auto; padding: 18px 5% 40px; display: flex; flex-direction: column; gap: 14px; }
  .tarjeta { background: #fff; border-radius: 10px; padding: 16px 18px; box-shadow: 0 1px .5px rgba(0,0,0,.13); }
  .tarjeta h3 { font-size: 15px; margin-bottom: 4px; }
  .tarjeta .sub { font-size: 13px; color: var(--suave); margin-bottom: 12px; }
  .tarjeta label { display: block; font-size: 13px; font-weight: 600; margin: 10px 0 4px; }
  .tarjeta input[type=text], .tarjeta select, .tarjeta textarea { width: 100%; padding: 8px 10px; font: inherit;
      border: 1px solid #d1d7db; border-radius: 8px; background: #fff; }
  .tarjeta textarea { resize: vertical; min-height: 60px; }
  .datos { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 10px; }
  .dato { background: var(--bot); border-radius: 8px; padding: 8px 10px; font-size: 13px; }
  .dato b { display: block; font-size: 15px; margin-top: 2px; }
  .ok { color: #1f6f3f; } .mal { color: var(--rojo); } .ojo { color: #8a6d00; }
  .vista { white-space: pre-wrap; background: var(--mio); border-radius: 8px; padding: 10px 12px; font-size: 14px;
           margin-top: 10px; }
  .barrios { display: flex; flex-wrap: wrap; gap: 6px 14px; }
  .barrios label { font-weight: 400; margin: 0; display: flex; gap: 6px; align-items: center; }
  .acciones { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; margin-top: 12px; }
  .resultado { font-size: 13px; margin-top: 8px; }
  .reglas { font-size: 13px; color: var(--suave); line-height: 1.5; }
  .reglas li { margin-left: 18px; }
  .dif { border-top: 1px solid var(--borde); padding: 10px 0; font-size: 13px; }
  .dif:first-child { border-top: none; }
  .progreso { height: 6px; background: var(--bot); border-radius: 3px; margin: 6px 0; overflow: hidden; }
  .progreso div { height: 100%; background: var(--verde); }
  .lado-envios { padding: 16px; font-size: 13px; color: var(--suave); line-height: 1.5; }
  .pestanas button { padding: 10px 4px; font-size: 13px; white-space: nowrap; }
  .punto { display: inline-block; width: 10px; height: 10px; border-radius: 50%; margin-right: 6px;
           vertical-align: middle; flex: none; }
  .punto.rojo { background: #e0413a; } .punto.amarillo { background: #f2b705; }
  .punto.verde { background: #25b35a; } .punto.gris { background: #c4c9cc; }
  .lado-sem { display: flex; flex-direction: column; flex: 1; min-height: 0; }
  .lado-sem[hidden] { display: none; }
  .filtros { display: flex; flex-wrap: wrap; gap: 6px; padding: 10px 12px 2px; }
  .filtro { background: var(--bot); color: var(--texto); font-size: 12.5px; padding: 5px 10px; }
  .filtro.activo { background: var(--verde); color: #fff; }
  .motivo { display: inline-block; font-size: 12px; background: var(--bot); border-radius: 10px; padding: 2px 8px;
            margin: 2px 4px 2px 0; }
  .motivo.rojo { background: #fde3e1; color: #9b1c15; } .motivo.amarillo { background: #fff1c2; color: #6b5300; }
  .kpis { display: grid; grid-template-columns: repeat(auto-fit, minmax(120px, 1fr)); gap: 10px; }
  .kpi { background: #fff; border-radius: 10px; padding: 10px 12px; box-shadow: 0 1px .5px rgba(0,0,0,.13);
         font-size: 12.5px; color: var(--suave); }
  .kpi b { display: block; font-size: 22px; color: var(--texto); }
  .alerta { font-size: 13px; color: #8a4b00; background: #fff4e0; border-radius: 8px; padding: 4px 8px; margin: 3px 0;
            display: inline-block; }
  .barras { display: grid; grid-template-columns: 70px 1fr 40px; gap: 4px 8px; align-items: center; font-size: 13px;
            margin: 8px 0; }
  .barra-av { height: 8px; background: var(--bot); border-radius: 4px; overflow: hidden; }
  .barra-av div { height: 100%; background: var(--verde); }
  .hist { max-height: 420px; overflow-y: auto; background: var(--fondo-charla, #efeae2); border-radius: 8px;
          padding: 8px; display: flex; flex-direction: column; }
  .hist .msg { max-width: 85%; }
  .bar-item .nom { display: flex; align-items: center; }
  .lado .barra h1 { flex: 1; }
  .lado .barra button + button { margin-left: 6px; }
  .badge { display: inline-block; min-width: 17px; padding: 0 5px; margin-left: 4px; border-radius: 9px; font-size: 11px;
           line-height: 17px; background: var(--suave); color: #fff; font-weight: 600; }
  .badge.rojo { background: #e0413a; }
  .fila-sem { display: flex; gap: 6px; }
  .fila-sem select { border: none; background: var(--bot); border-radius: 8px; font: inherit; max-width: 120px; padding: 0 6px; }
  .descargar { display: block; padding: 10px 14px; font-size: 13px; color: var(--verde-osc); border-top: 1px solid var(--borde);
               text-decoration: none; font-weight: 600; }
  button.kpi { text-align: left; border: none; cursor: pointer; font: inherit; font-size: 12.5px; color: var(--suave);
               border-radius: 10px; background: #fff; }
  button.kpi:hover { box-shadow: 0 1px 3px rgba(0,0,0,.2); }
  .kpi-rojo b { color: #c62828; }
  .grafico { position: relative; }
  .grafico svg { width: 100%; height: auto; display: block; }
  .grafico .grilla { stroke: var(--borde); stroke-width: 1; }
  .grafico .base { stroke: #c4c9cc; stroke-width: 1; }
  .grafico .eje { font-size: 11px; fill: var(--suave); }
  .grafico .bar { fill: var(--verde-osc); }
  .grafico .hit { fill: transparent; }
  .grafico .col.activa .hit { fill: rgba(0,0,0,.04); }
  .grafico .tip { position: absolute; background: var(--texto); color: #fff; font-size: 12.5px; padding: 6px 9px;
                  border-radius: 6px; pointer-events: none; white-space: nowrap; }
  .tabla-datos { font-size: 13px; margin-top: 6px; }
  .tabla-datos summary { cursor: pointer; color: var(--suave); }
  .tabla-datos table { border-collapse: collapse; margin-top: 6px; }
  .tabla-datos td, .tabla-datos th { padding: 3px 12px 3px 0; text-align: left; }
  .dos-col { display: grid; grid-template-columns: repeat(auto-fit, minmax(300px, 1fr)); gap: 14px; }
  .fila-at { display: grid; grid-template-columns: auto 1fr auto; gap: 0 6px; align-items: center; padding: 8px 4px;
             border-top: 1px solid var(--borde); cursor: pointer; font-size: 14px; }
  .fila-at:first-child { border-top: none; }
  .fila-at:hover { background: #f5f6f6; }
  .fila-at .sub { grid-column: 2 / 4; margin: 0; font-size: 12.5px; }
  .fila-at .hora { grid-row: 1; grid-column: 3; font-size: 12px; color: var(--suave); }
  .fila-at .nom-at { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .temas { display: flex; flex-direction: column; gap: 6px; margin-top: 8px; }
  .tema-fila { display: grid; grid-template-columns: 140px 1fr 32px; gap: 8px; align-items: center; font-size: 13px; }
  .tema-fila.resp { cursor: pointer; }
  .tema-fila.resp:hover span:first-child { text-decoration: underline; }
  .grid-barrios { display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); gap: 10px; }
  .mini-barrio { background: var(--bot); border-radius: 8px; padding: 10px 12px; cursor: pointer; }
  .mini-barrio:hover { box-shadow: 0 1px 3px rgba(0,0,0,.18); }
  .mb-tit { display: flex; align-items: center; margin-bottom: 4px; }
  .mb-num { display: flex; gap: 14px; font-size: 13px; margin-bottom: 4px; }
  .mini-barrio .sub { margin: 0; font-size: 12.5px; }
  .mini-barrio .alerta { font-size: 12px; padding: 2px 6px; }
  .lista-noent li { margin: 4px 0 4px 18px; }
  .lista-noent .responder { margin-left: 6px; padding: 2px 8px; font-size: 12px; }
  .rapidas { display: flex; gap: 6px; overflow-x: auto; padding: 6px 12px 0; background: var(--bot); }
  .rapidas .filtro { white-space: nowrap; background: #fff; }
  .rapidas .guardar-rapida { color: var(--suave); }
  .nota { border-top: 1px solid var(--borde); padding: 6px 0; font-size: 14px; white-space: pre-wrap; }
  .nota:first-child { border-top: none; }
  .nota .sub { display: block; margin: 0; font-size: 12px; }
  .kpi small { font-size: 12px; font-weight: 600; }
  div.kpi { cursor: default; }
  @media print {
    .lado, .no-imprimir, .volver, .reinicio, #volver { display: none !important; }
    .app, body { display: block !important; height: auto !important; overflow: visible !important; background: #fff; }
    .charla { display: block !important; height: auto !important; }
    .envios { overflow: visible !important; padding: 0 !important; }
    .tarjeta, .kpi { box-shadow: none !important; border: 1px solid #ddd; break-inside: avoid; }
  }
  .lado-envios button { margin-top: 10px; }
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
      <h1>Grupo Roma</h1>
      <button class="gris" id="irInicio" type="button" title="Resumen del día">Inicio</button>
      <button class="gris" id="actualizar" type="button" title="Traer lo nuevo">Actualizar</button>
    </div>
    <div class="pestanas">
      <button type="button" class="activa" data-tab="chats">Charlas</button>
      <button type="button" data-tab="sem">Semáforo</button>
      <button type="button" data-tab="barrios">Barrios</button>
      <button type="button" data-tab="anot">Anotadas</button>
      <button type="button" data-tab="verif">Verif.</button>
      <button type="button" data-tab="envios">Envíos</button>
    </div>
    <div class="buscar" id="buscarBox"><input id="buscar" placeholder="Buscar por nombre, número o barrio"></div>
    <div class="lista" id="lista"><div class="vacio">Cargando…</div></div>
    <div class="lista" id="verifs" hidden><div class="vacio">Cargando…</div></div>
    <div class="lista" id="anots" hidden><div class="vacio">Cargando…</div></div>
    <div id="semLado" class="lado-sem" hidden>
      <div class="filtros" id="semFiltros">
        <button type="button" class="filtro activo" data-f="atender">Para atender</button>
        <button type="button" class="filtro" data-f="rojo">Rojo</button>
        <button type="button" class="filtro" data-f="amarillo">Amarillo</button>
        <button type="button" class="filtro" data-f="oport">Oportunidades</button>
        <button type="button" class="filtro" data-f="reunion">Quieren reunión</button>
        <button type="button" class="filtro" data-f="deleg">Delegados</button>
        <button type="button" class="filtro" data-f="mios">Mis casos</button>
        <button type="button" class="filtro" data-f="todos">Todos</button>
      </div>
      <div class="buscar fila-sem">
        <input id="semBuscar" placeholder="Buscar cliente o barrio">
        <select id="semResp" title="Delegados a"><option value="">Todos</option></select>
      </div>
      <div class="lista" id="semLista"><div class="vacio">Cargando…</div></div>
      <a class="descargar" href="/api/clientes.csv" download>Descargar planilla para Excel</a>
    </div>
    <div class="lista" id="barLista" hidden><div class="vacio">Cargando…</div></div>
    <div class="lista lado-envios" id="enviosLado" hidden>
      <p>Mensajes que mandás vos, sin el bot: a un cliente o a todos los clientes de un barrio.</p>
      <p style="margin-top:8px">Se usan <b>plantillas aprobadas por WhatsApp</b>, así se pueden mandar aunque el cliente
         no haya escrito en las últimas 24 h.</p>
      <button type="button" id="abrirEnvios">Abrir envíos</button>
    </div>
  </aside>
  <main class="charla" id="charla">
    <div class="bienvenida" id="bienvenida">
      <h2>Elegí una charla</h2>
      <p>Podés leer lo que habló cada cliente con el bot y contestarle vos desde el mismo número.
         Cuando escribís, el bot se pausa con ese cliente por __HORAS__ h.</p>
      <p id="actualizado" style="margin-top:10px;font-size:12px"></p>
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
// Si la base tuvo un problema, algunas consultas devuelven {ok: false, lista: []} en vez de la lista:
// el panel no se rompe, muestra la lista vacia.
function comoLista(x) { return Array.isArray(x) ? x : (x && Array.isArray(x.lista) ? x.lista : []); }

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
      <span class="nom"><span class="punto ${esc(c.color || 'gris')}" title="Semáforo"></span>${esc(titulo(c))}${chips}</span><span class="hora">${esc(cuando(c.ultimo))}</span>
      <span class="prev">${esc(barrio(c))} · ${esc(prev)}</span></div>`;
  }).join('');
}

function burbuja(m) {
  const de = m.tipo === 'cliente' ? '' : m.tipo === 'bot' ? '<span class="de">Bot</span>' : `<span class="de">${esc(m.quien || 'Equipo')}</span>`;
  let extra = '';
  if (m.media) extra += `<a href="/foto/${encodeURIComponent(m.media)}" target="_blank"><img loading="lazy" src="/foto/${encodeURIComponent(m.media)}" alt="foto del cliente" onerror="this.replaceWith('(la foto ya no está disponible)')"></a>`;
  for (const f of (m.obra || [])) {
    const u = f.startsWith('drive:') ? '/obra-drive/' + encodeURIComponent(f.slice(6)) : '/obra/' + encodeURI(f);
    extra += `<a href="${u}" target="_blank"><img loading="lazy" src="${u}" alt="foto de obra" onerror="this.replaceWith('(foto de obra)')"></a>`;
  }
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
      ? '<div class="aviso">Pasaron más de 24 h desde el último mensaje del cliente: WhatsApp no deja escribirle texto libre. Podés mandarle una plantilla aprobada.</div>'
      : c.pausa ? `<div class="aviso">El bot está pausado con este cliente (hasta las ${esc(hora(c.pausa.hasta))}). Contestás vos.</div>` : '';
  main.innerHTML = `
    <div class="barra">
      <button class="volver" id="volver" type="button" aria-label="Volver">‹</button>
      <div class="quien"><b>${esc(titulo(c))}</b><span>${esc(info)}</span></div>
      <button type="button" class="gris" id="pausa">${c.pausa ? 'Reactivar bot' : 'Pausar bot'}</button>
    </div>
    ${aviso}
    <div class="mensajes" id="mensajes">${html || '<div class="vacio">Sin mensajes.</div>'}</div>
    ${c.puede_escribir ? '<div class="rapidas" id="rapidas"></div>' : ''}
    <div class="escribir">
      ${c.puede_escribir
        ? '<textarea id="texto" rows="1" title="Enter envía · Shift+Enter baja de línea" placeholder="Escribí un mensaje"></textarea><button type="button" id="enviar">Enviar</button>'
        : '<button type="button" id="usarPlantilla" style="margin-left:auto">Mandar una plantilla</button>'}
    </div>
    <div class="estado-envio" id="estadoEnvio"></div>`;
  pintarRapidas();
  const nb = document.getElementById('mensajes');
  if (abajo) {
    nb.scrollTop = nb.scrollHeight;
    // las fotos cargan despues: al terminar, seguimos abajo de todo
    nb.querySelectorAll('img').forEach(i => i.addEventListener('load', () => { nb.scrollTop = nb.scrollHeight; }));
  }
  const ta = document.getElementById('texto');
  if (ta) {
    ta.value = borrador;
    ta.addEventListener('keydown', e => { if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); mandar(); } });
    ta.addEventListener('input', () => { ta.style.height = 'auto'; ta.style.height = Math.min(ta.scrollHeight, 140) + 'px'; });
    document.getElementById('enviar').onclick = mandar;
  } else {
    document.getElementById('usarPlantilla').onclick = () => irAEnvios(c.numero);
  }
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

// ---------------------------------------------------------------- Anotadas
// Todo lo que el bot le dijo al cliente "lo dejo anotado": el equipo lo ve y lo marca respondido.
const CAT_TXT = {consulta: 'Pregunta sin dato', reunion: 'Quiere reunión', inquietud: 'Queja', pagos: 'Pagos',
  escritura: 'Legales', comercial: 'Comercial', venta: 'Venta', visita: 'Visita', garantia: 'Garantía', motivo: 'Demora',
  obra: 'Obra', gestion: 'Gestión', seguimiento: 'Vuelve a preguntar'};
let filtroAnot = 'pend';
async function cargarAnotadas() {
  const box = document.getElementById('anots');
  let lista = [];
  try { lista = comoLista(await api('/api/anotadas')); } catch (e) { box.innerHTML = '<div class="vacio">No se pudo cargar.</div>'; return; }
  const pend = lista.filter(a => !a.ok).length;
  const ver = lista.filter(a => filtroAnot === 'todas' || !a.ok);
  box.innerHTML = `<div class="filtros"><button type="button" class="filtro ${filtroAnot === 'pend' ? 'activo' : ''}" data-fa="pend">Pendientes (${pend})</button>
    <button type="button" class="filtro ${filtroAnot === 'todas' ? 'activo' : ''}" data-fa="todas">Todas (${lista.length})</button></div>` +
    (ver.map(a => `<div class="verif" style="${a.ok ? 'opacity:.55' : ''}"><b>${esc(CAT_TXT[a.cat] || a.cat)}</b> · ${esc(a.quien)} · ${esc(a.barrio)}
      <div style="margin:4px 0">${esc(a.texto)}</div>
      <span class="sub">${esc(a.id)}</span>
      <button type="button" class="gris" data-chat="${esc(a.numero)}">Ver charla</button>
      ${a.ok ? '<span class="sub">Respondida</span>' : `<button type="button" data-ok="${esc(a.id)}">Marcar respondida</button>`}</div>`).join('')
      || '<div class="vacio">No hay nada pendiente.</div>');
}
document.getElementById('anots').addEventListener('click', async e => {
  const f = e.target.closest('[data-fa]');
  if (f) { filtroAnot = f.dataset.fa; return cargarAnotadas(); }
  const ok = e.target.closest('[data-ok]');
  if (ok) { await api('/api/anotadas', {id: ok.dataset.ok}); return cargarAnotadas(); }
  const ch = e.target.closest('[data-chat]');
  if (ch && ch.dataset.chat) {
    pestana('chats'); abierto = ch.dataset.chat; fichaAbierta = null;
    document.getElementById('app').classList.add('abierta'); pintarLista(); pintarCharla(true);
  }
});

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
  abierto = it.dataset.n; fichaAbierta = null;
  document.getElementById('app').classList.add('abierta');
  pintarLista(); pintarCharla(true);
});
document.getElementById('buscar').addEventListener('input', pintarLista);
document.getElementById('actualizar').addEventListener('click', () => {
  ultimoJson = ''; cargar();
  if (!document.getElementById('verifs').hidden) cargarVerifs();
});
function pestana(tab) {
  document.querySelectorAll('.pestanas button').forEach(x => x.classList.toggle('activa', x.dataset.tab === tab));
  document.getElementById('verifs').hidden = tab !== 'verif';
  document.getElementById('anots').hidden = tab !== 'anot';
  if (tab === 'anot') cargarAnotadas();
  document.getElementById('lista').hidden = tab !== 'chats';
  document.getElementById('buscarBox').hidden = tab !== 'chats';
  document.getElementById('enviosLado').hidden = tab !== 'envios';
  document.getElementById('semLado').hidden = tab !== 'sem';
  document.getElementById('barLista').hidden = tab !== 'barrios';
  if (tab === 'verif') cargarVerifs();
  if (tab === 'sem') cargarSemaforo();
  if (tab === 'barrios') cargarInfoBarrios(window.innerWidth > 760);
}
document.querySelectorAll('.pestanas button').forEach(b => b.addEventListener('click', () => {
  pestana(b.dataset.tab);
  if (b.dataset.tab === 'envios' && window.innerWidth > 760) irAEnvios('');
}));
document.getElementById('abrirEnvios').addEventListener('click', () => irAEnvios(''));

// ---------------------------------------------------------------- Semáforo
let semaforo = [], responsablesLista = [], filtroSem = 'atender', fichaAbierta = null;
const COLOR_TXT = {rojo: 'Rojo: atender ya', amarillo: 'Amarillo: seguir de cerca', verde: 'Verde: todo bien', gris: 'Sin mensajes'};
const ANIMO = {molesto: 'Molesto', neutral: 'Neutral', conforme: 'Conforme'};
const TEMA_TXT = {avance: 'Avance de obra', escritura: 'Escritura', pagos: 'Pagos', inquietud: 'Quejas', humano: 'Pide una persona',
  equipo: 'Pide al equipo', fecha: 'Fechas', gestion: 'Trámites', comercial: 'Comercial', visita: 'Visitas', garantia: 'Garantía',
  motivo: 'Por qué se demora', que_falta: 'Qué falta', venta: 'Venta de lote', gracias: 'Agradece'};
const EST_DELEG = {pendiente: 'Pendiente', en_curso: 'En curso', resuelto: 'Resuelto'};

function nomSem(c) { return c.nombre || ('+' + c.numero); }

async function cargarSemaforo() {
  let r;
  try { r = await api('/api/semaforo'); } catch (e) { r = {clientes: [], error: 'Sin conexión.'}; }
  semaforo = r.clientes || []; responsablesLista = r.responsables || [];
  const sel = document.getElementById('semResp'), actual = sel.value;
  sel.innerHTML = '<option value="">Todos</option>' + responsablesLista.map(x => `<option ${x === actual ? 'selected' : ''}>${esc(x)}</option>`).join('');
  badgesDesde(semaforo);
  pintarSemaforo(r.error);
  if (fichaAbierta) pintarFicha();
}

function pasaFiltro(c) {
  const d = c.deleg || {};
  const abiertoDeleg = ['pendiente', 'en_curso'].includes(d.estado);
  const resp = document.getElementById('semResp').value;
  if (resp && !(abiertoDeleg && d.a === resp)) return false;
  switch (filtroSem) {
    case 'atender': return c.color === 'rojo' || c.color === 'amarillo' || (c.oport || []).length > 0;
    case 'rojo': case 'amarillo': return c.color === filtroSem;
    case 'reunion': return c.reunion;
    case 'oport': return (c.oport || []).length > 0;
    case 'deleg': return abiertoDeleg;
    case 'mios': return abiertoDeleg && (d.a || '').toLowerCase() === (yo.nombre || '').toLowerCase();
    default: return true;
  }
}

const OPORT_CORTO = {compra: 'Venta', cambio: 'Cambio de lote', venta: 'Vende/cede', riesgo: 'Riesgo', reunion: 'Reunión'};
function pintarSemaforo(error) {
  const q = document.getElementById('semBuscar').value.toLowerCase().trim();
  const vis = semaforo.filter(pasaFiltro).filter(c => !q || (nomSem(c) + ' ' + c.numero + ' ' + c.barrio).toLowerCase().includes(q));
  const box = document.getElementById('semLista');
  if (error) { box.innerHTML = `<div class="vacio">${esc(error)}</div>`; return; }
  if (!vis.length) {
    box.innerHTML = '<div class="vacio">' + (semaforo.length ? 'Nadie en este filtro.' : 'Todavía no hay charlas guardadas. Se suman solas a medida que los clientes escriben.') + '</div>';
    return;
  }
  box.innerHTML = vis.map(c => {
    const d = c.deleg || {};
    const chip = (['pendiente', 'en_curso'].includes(d.estado) ? `<span class="chip">${esc(d.a)}</span>` : '') +
                 (c.atrasado ? '<span class="chip baja">Atrasado</span>' : '') +
                 (c.oport || []).map(o => `<span class="chip oport-${esc(o.tipo)}" title="${esc(o.x)}">${esc(OPORT_CORTO[o.tipo] || o.tipo)}</span>`).join('');
    const mot = c.motivos[0] || ((c.oport || [])[0] || {}).txt || (c.color === 'verde' ? 'Sin alertas' : '');
    return `<div class="item${fichaAbierta === c.numero ? ' activo' : ''}" data-n="${esc(c.numero)}">
      <span class="nom"><span class="punto ${esc(c.color)}"></span>${esc(nomSem(c))}${chip}</span><span class="hora">${esc(cuando(c.ult_cli || c.ultima))}</span>
      <span class="prev">${esc(c.barrio || 'Sin identificar')} · ${esc(mot)}</span></div>`;
  }).join('');
}

document.getElementById('semLista').addEventListener('click', e => {
  const it = e.target.closest('.item');
  if (!it) return;
  fichaAbierta = it.dataset.n; abierto = null;
  document.getElementById('app').classList.add('abierta');
  pintarSemaforo(); pintarFicha(true);
});
document.getElementById('semBuscar').addEventListener('input', () => pintarSemaforo());
document.getElementById('semResp').addEventListener('change', () => pintarSemaforo());
document.getElementById('semFiltros').addEventListener('click', e => {
  const b = e.target.closest('.filtro');
  if (!b) return;
  filtroSem = b.dataset.f;
  document.querySelectorAll('#semFiltros .filtro').forEach(x => x.classList.toggle('activo', x === b));
  pintarSemaforo();
});

async function pintarFicha(cargarHist) {
  const c = semaforo.find(x => x.numero === fichaAbierta);
  const main = document.getElementById('charla');
  if (!c) return;
  const d = c.deleg || {};
  const enCharlas = chats.some(x => x.numero === c.numero);
  const temas = c.temas.map(t => `<span class="motivo">${esc(TEMA_TXT[t.tema] || t.tema)} · ${t.veces}</span>`).join('') || '<span class="sub">—</span>';
  const motivos = c.motivos.map(m => `<span class="motivo ${esc(c.color)}">${esc(m)}</span>`).join('') || '<span class="sub">Sin alertas en las últimas 2 semanas.</span>';
  const lote = c.lote ? 'Lote ' + c.lote + (c.mz ? ' mz ' + c.mz : '') : '';
  const yaHist = document.getElementById('fichaHist');
  main.innerHTML = `
    <div class="barra">
      <button class="volver" id="volver" type="button" aria-label="Volver">‹</button>
      <div class="quien"><b><span class="punto ${esc(c.color)}"></span>${esc(nomSem(c))}</b>
        <span>${esc(['+' + c.numero, c.barrio || 'Sin identificar', lote].filter(Boolean).join(' · '))}</span></div>
      ${enCharlas ? '<button type="button" id="irCharla">Abrir charla</button>' : '<button type="button" id="irPlantilla">Mandar plantilla</button>'}
    </div>
    <div class="envios">
      <div class="tarjeta">
        <h3>${esc(c.prueba ? 'Número de prueba' : (COLOR_TXT[c.color] || c.color))}</h3>
        <div style="margin:6px 0 10px">${motivos}</div>
        <div class="datos">
          <div class="dato">Ánimo<b>${esc(ANIMO[c.animo] || '—')}</b></div>
          <div class="dato">Mensajes del cliente<b>${esc(c.n)}</b></div>
          <div class="dato">Primera charla<b>${esc(c.primera ? new Date(c.primera * 1000).toLocaleDateString('es-AR') : '—')}</b></div>
          <div class="dato">Último mensaje<b>${esc(c.ult_cli ? dia(c.ult_cli) + ' ' + hora(c.ult_cli) : '—')}</b></div>
        </div>
        <label>Lo que más consulta</label><div>${temas}</div>
        ${(c.oport || []).length ? `<label>Lo que detectó el bot</label>` + c.oport.map(o => `<div class="oportunidad"><b>${esc(o.txt)}</b><div class="sub">"${esc(o.x)}" · ${esc(dia(o.t))}</div></div>`).join('') : ''}
        ${c.sensible ? `<label>Cliente sensible (tablero de Gestión)</label><div class="oportunidad sensible"><b>${esc(c.sensible.perfil || 'Figura como cliente sensible')}</b>${c.sensible.protocolo ? `<div class="sub">Cómo tratarlo: ${esc(c.sensible.protocolo)}</div>` : ''}</div>` : ''}
      </div>
      <div class="tarjeta">
        <h3>Delegar</h3>
        <p class="sub">Asigná este cliente a alguien del equipo para que lo contacte. Cuando lo resuelvan, marcalo como resuelto y vuelve a verde.</p>
        ${d.estado ? `<p class="sub">Ahora: <b>${esc(EST_DELEG[d.estado])}</b>${d.a ? ' · ' + esc(d.a) : ''} · lo cargó ${esc(d.por)} el ${esc(new Date(d.ts * 1000).toLocaleDateString('es-AR'))}${c.atrasado ? ' · <span class="mal">lleva más de 2 días sin resolverse</span>' : ''}</p>` : ''}
        <label for="dA">A quién</label>
        <input type="text" id="dA" list="responsables" maxlength="60" value="${esc(d.estado === 'resuelto' ? '' : (d.a || ''))}" placeholder="Nombre de quien lo atiende">
        <datalist id="responsables">${responsablesLista.map(x => `<option value="${esc(x)}">`).join('')}</datalist>
        <label for="dEstado">Estado</label>
        <select id="dEstado">${Object.entries(EST_DELEG).map(([k, v]) => `<option value="${k}" ${(d.estado || 'pendiente') === k ? 'selected' : ''}>${v}</option>`).join('')}</select>
        <label for="dNota">Nota</label>
        <textarea id="dNota" maxlength="1000" placeholder="Qué necesita, qué se habló">${esc(d.estado === 'resuelto' ? '' : (d.nota || ''))}</textarea>
        <div class="acciones"><button type="button" id="dGuardar">Guardar</button></div>
        <div class="resultado" id="dGuardarRes"></div>
      </div>
      <div class="tarjeta">
        <h3>Notas del equipo</h3>
        <p class="sub">Solo las ve el equipo. Por ejemplo: "lo llamé, quedó en mandar el comprobante".</p>
        <textarea id="notaTexto" maxlength="2000" placeholder="Escribí una nota"></textarea>
        <div class="acciones"><button type="button" id="notaGuardar">Agregar nota</button><span class="resultado" id="notaRes"></span></div>
        <div id="notasLista" style="margin-top:8px"><p class="sub">Cargando…</p></div>
      </div>
      <div class="tarjeta">
        <h3>Toda la charla</h3>
        <p class="sub">Todo lo que habló con el bot y con el equipo, desde la primera vez.</p>
        <div class="hist" id="fichaHist">${yaHist && !cargarHist ? yaHist.innerHTML : '<p class="sub">Cargando…</p>'}</div>
      </div>
    </div>`;
  document.getElementById('volver').onclick = () => document.getElementById('app').classList.remove('abierta');
  const irC = document.getElementById('irCharla');
  if (irC) irC.onclick = () => { pestana('chats'); abierto = c.numero; fichaAbierta = null; pintarLista(); pintarCharla(true); };
  const irP = document.getElementById('irPlantilla');
  if (irP) irP.onclick = () => { fichaAbierta = null; irAEnvios(c.numero); };
  document.getElementById('dGuardar').onclick = async () => {
    const res = document.getElementById('dGuardarRes'), btn = document.getElementById('dGuardar');
    btn.disabled = true; res.textContent = 'Guardando…';
    try {
      const r = await api('/api/delegar', {numero: c.numero, a: document.getElementById('dA').value,
        estado: document.getElementById('dEstado').value, nota: document.getElementById('dNota').value});
      if (r.ok) await cargarSemaforo();     // vuelve a pintar la ficha con el estado nuevo
      const box = document.getElementById('dGuardarRes');
      if (box) box.innerHTML = `<span class="${r.ok ? 'ok' : 'mal'}">${esc(r.ok ? 'Guardado: ' + r.mensaje : r.mensaje)}</span>`;
    } catch (e) { res.innerHTML = '<span class="mal">No se pudo guardar.</span>'; }
    const b2 = document.getElementById('dGuardar'); if (b2) b2.disabled = false;
  };
  cargarNotas(c.numero);
  document.getElementById('notaGuardar').onclick = async () => {
    const ta = document.getElementById('notaTexto'), res = document.getElementById('notaRes');
    if (!ta.value.trim()) { res.textContent = 'Escribí la nota.'; return; }
    const r = await api('/api/nota', {numero: c.numero, texto: ta.value});
    if (r.ok) { ta.value = ''; res.textContent = ''; cargarNotas(c.numero); } else res.textContent = r.mensaje;
  };
  if (cargarHist || !yaHist) {
    let h = [];
    try { h = await api('/api/historial/' + encodeURIComponent(c.numero)); } catch (e) { h = []; }
    const box = document.getElementById('fichaHist');
    if (!box || fichaAbierta !== c.numero) return;
    let html = '', diaAnt = '';
    for (const m of h) {
      const dd = dia(m.ts);
      if (dd !== diaAnt) { html += `<div class="dia">${esc(dd)}</div>`; diaAnt = dd; }
      html += burbuja(m);
    }
    box.innerHTML = html || '<p class="sub">No hay mensajes guardados.</p>';
    box.scrollTop = box.scrollHeight;
  }
}

// ---------------------------------------------------------------- Barrios
let infoBarrios = null;
const pct = v => (v === null || v === undefined) ? '—' : v + '%';

async function cargarInfoBarrios(abrir) {
  try { infoBarrios = await api('/api/barrios'); } catch (e) { return; }
  const box = document.getElementById('barLista');
  box.innerHTML = infoBarrios.barrios.map(b => `<div class="item bar-item" data-b="${esc(b.barrio)}">
      <span class="nom"><span class="punto ${b.alertas.some(a => a.startsWith('Sin novedades') || a.startsWith('No tiene ninguna')) ? 'rojo' : b.alertas.length ? 'amarillo' : 'verde'}"></span>${esc(b.nombre)}</span>
      <span class="hora">${esc(b.novedad ? b.novedad.fecha : '')}</span>
      <span class="prev">${esc(b.alertas[0] || 'Al día')}</span></div>`).join('');
  if (abrir) pintarBarrios();
}

document.getElementById('barLista').addEventListener('click', e => {
  const it = e.target.closest('.item');
  if (!it) return;
  pintarBarrios();
  const card = document.getElementById('barrio-' + it.dataset.b.replace(/\W/g, ''));
  if (card) card.scrollIntoView({behavior: 'smooth', block: 'start'});
});

let faqLista = [], faqEditando = null;
const VACIAS = new Set('que como cuando donde cual cuanto cuantos hay tienen tiene puedo puede se el la los las de del un una y o a en mi tu es son para por con sin me te le lo al'.split(' '));
function palabrasClave(q) {
  return [...new Set(q.toLowerCase().normalize('NFD').replace(/[\u0300-\u036f]/g, '').replace(/[^a-z0-9ñ ]+/g, ' ')
    .split(/\s+/).filter(w => w.length >= 4 && !VACIAS.has(w)))].slice(0, 4).join(', ');
}
async function cargarFaq() {
  let l = [];
  try { l = await api('/api/faq'); } catch (e) { l = []; }
  pintarFaq(l);
}
function pintarFaq(l) {
  faqLista = comoLista(l);
  const box = document.getElementById('faqLista');
  if (!box) return;
  const nom = b => (infoBarrios.barrios.find(x => x.barrio === b) || {}).nombre || b;
  box.innerHTML = faqLista.map((f, i) => `<div class="dif"><b>${esc(f.pregunta)}</b> <span class="sub">· ${esc(f.barrio ? nom(f.barrio) : 'Todos los barrios')} · ${esc(f.por || '')}</span>
    <div class="sub" style="margin:2px 0">Palabras clave: ${esc(f.claves.join(', '))}</div>
    <div style="white-space:pre-wrap">${esc(f.respuesta)}</div>
    <div class="acciones" style="margin-top:6px"><button type="button" class="gris" data-editar="${i}">Editar</button><button type="button" class="gris" data-borrarfaq="${i}">Borrar</button></div></div>`).join('') ||
    '<p class="sub">Todavía no hay respuestas cargadas.</p>';
}

function pintarBarrios() {
  if (!infoBarrios) return;
  abierto = null; fichaAbierta = null;
  document.getElementById('app').classList.add('abierta');
  const k = infoBarrios.kpi || {};
  const main = document.getElementById('charla');
  const tarjetas = infoBarrios.barrios.map(b => {
    const ch = b.charlas || {};
    const temas = (ch.temas || []).map(t => `<span class="motivo">${esc(TEMA_TXT[t.tema] || t.tema)} · ${t.veces}</span>`).join('') || '<span class="sub">Sin consultas todavía.</span>';
    const nov = (b.novedades || []).map(n => `<li>${esc(n.fecha)} · ${esc(n.titulo)}</li>`).join('');
    return `<div class="tarjeta" id="barrio-${esc(b.barrio.replace(/\W/g, ''))}">
      <h3>${esc(b.nombre)} <span class="sub" style="font-weight:400">${esc(b.localidad || '')}</span></h3>
      <p class="sub">Datos del panel al ${esc(b.datos_al || '—')}${b.en_vivo ? ' · sincronizado con el panel a las ' + esc(hora(b.en_vivo)) : ''}</p>
      ${b.alertas.map(a => `<span class="alerta">${esc(a)}</span>`).join(' ')}
      <div class="barras">
        <span>Gestión</span><div class="barra-av"><div style="width:${b.gestion || 0}%"></div></div><b>${pct(b.gestion)}</b>
        <span>Obra</span><div class="barra-av"><div style="width:${b.obra || 0}%"></div></div><b>${pct(b.obra)}</b>
      </div>
      ${b.etapa ? `<p style="font-size:14px"><b>Etapa actual:</b> ${esc(b.etapa)}${b.etapa_detalle ? ' — ' + esc(b.etapa_detalle) : ''}</p>` : ''}
      ${b.novedad ? `<div class="vista"><b>Última novedad (${esc(b.novedad.fecha)}):</b> ${esc(b.novedad.titulo)}\n${esc(b.novedad.texto)}</div>` : ''}
      ${nov ? `<label>Novedades anteriores</label><ul class="reglas">${nov}</ul>` : ''}
      <label>Fotos de obra</label><p style="font-size:14px">${b.fotos ? b.fotos + ' · la última del ' + esc(b.ultima_foto) : 'No hay fotos cargadas'}</p>
      <label>Charlas de sus clientes</label>
      <div class="datos">
        <div class="dato">Clientes que escribieron<b>${esc(ch.clientes || 0)}</b></div>
        <div class="dato">Activos este mes<b>${esc(ch.activos_30 || 0)}</b></div>
        <div class="dato">En rojo<b class="${ch.rojo ? 'mal' : ''}">${esc(ch.rojo || 0)}</b></div>
        <div class="dato">Quieren reunión<b>${esc(ch.reunion || 0)}</b></div>
      </div>
      <label>Lo que más preguntan</label><div>${temas}</div>
      <label for="ctx-${esc(b.barrio.replace(/\W/g, ''))}">Qué explica el bot cuando no hay novedades</label>
      <p class="sub" style="margin:0 0 6px">Se suma a la respuesta cuando un cliente pregunta por avances y no hay nada nuevo. Sin fechas ni plazos. Vacío: el bot solo dice en qué se está trabajando.${b.contexto_por ? ' Último cambio: ' + esc(b.contexto_por) + '.' : ''}</p>
      <textarea id="ctx-${esc(b.barrio.replace(/\W/g, ''))}" maxlength="700" data-barrio="${esc(b.barrio)}">${esc(b.contexto || '')}</textarea>
      <div class="acciones"><button type="button" class="guardar-ctx" data-barrio="${esc(b.barrio)}">Guardar</button><span class="resultado"></span></div>
    </div>`;
  }).join('');
  const noEnt = (infoBarrios.no_entendidas || []).map(x => `<li>${esc(x.x)} <span class="sub">(${esc(x.b || 'sin barrio')}, ${esc(cuando(x.t))})</span>
      <button type="button" class="filtro responder" data-q="${esc(x.x)}" data-b="${esc(x.b || '')}">Responder</button></li>`).join('');
  main.innerHTML = `
    <div class="barra">
      <button class="volver" id="volver" type="button" aria-label="Volver">‹</button>
      <div class="quien"><b>Barrios</b><span>Lo último de cada barrio y lo que preguntan sus clientes</span></div>
      <button type="button" class="gris" id="refrescarBarrios">Actualizar</button>
    </div>
    <div class="envios">
      <div class="kpis">
        <div class="kpi">Clientes con charla<b>${esc(k.clientes ?? 0)}</b></div>
        <div class="kpi">Escribieron hoy<b>${esc(k.hoy ?? 0)}</b></div>
        <div class="kpi">Esta semana<b>${esc(k.semana ?? 0)}</b></div>
        <div class="kpi">En rojo<b class="${k.rojo ? 'mal' : ''}">${esc(k.rojo ?? 0)}</b></div>
        <div class="kpi">Quieren reunión<b>${esc(k.reunion ?? 0)}</b></div>
        <div class="kpi">Delegados abiertos<b>${esc(k.delegados ?? 0)}</b></div>
      </div>
      ${tarjetas}
      <div class="tarjeta" id="faqEquipo">
        <h3>Respuestas del equipo</h3>
        <p class="sub">Lo que el bot no sabe (horarios, mascotas, seguridad, reglamento…). Cuando un cliente escribe alguna
           de las palabras clave, el bot responde con este texto. Sin fechas ni plazos.</p>
        <div id="faqLista"><p class="sub">Cargando…</p></div>
        <label for="fPregunta">Pregunta (para identificarla)</label>
        <input type="text" id="fPregunta" maxlength="200" placeholder="Ej: ¿Se pueden tener mascotas?">
        <label for="fClaves">Palabras clave, separadas por coma</label>
        <input type="text" id="fClaves" maxlength="400" placeholder="Ej: mascota, perro, perros, gato">
        <label for="fBarrio">Barrio</label>
        <select id="fBarrio"><option value="">Todos los barrios</option>${infoBarrios.barrios.map(b => `<option value="${esc(b.barrio)}">${esc(b.nombre)}</option>`).join('')}</select>
        <label for="fRespuesta">Respuesta del bot</label>
        <textarea id="fRespuesta" maxlength="1000" placeholder="Lo que tiene que contestar"></textarea>
        <div class="acciones"><button type="button" id="fGuardar">Guardar respuesta</button><button type="button" class="gris" id="fLimpiar">Limpiar</button><span class="resultado" id="fRes"></span></div>
      </div>
      <div class="tarjeta">
        <h3>Lo que el bot no supo contestar</h3>
        <p class="sub">Tocá "Responder" para cargarle la respuesta. Lo más nuevo arriba.</p>
        ${noEnt ? `<ul class="reglas lista-noent">${noEnt}</ul>` : '<p class="sub">Nada por ahora.</p>'}
      </div>
    </div>`;
  document.getElementById('volver').onclick = () => document.getElementById('app').classList.remove('abierta');
  document.getElementById('refrescarBarrios').onclick = () => cargarInfoBarrios(true);
  cargarFaq();
  faqEditando = null;
  const limpiar = () => { faqEditando = null; ['fPregunta', 'fClaves', 'fRespuesta'].forEach(id => document.getElementById(id).value = ''); document.getElementById('fBarrio').value = ''; };
  document.getElementById('fLimpiar').onclick = () => { limpiar(); document.getElementById('fRes').textContent = ''; };
  document.getElementById('fGuardar').onclick = async () => {
    const res = document.getElementById('fRes');
    const r = await api('/api/faq', {accion: 'agregar', indice: faqEditando, pregunta: document.getElementById('fPregunta').value,
      claves: document.getElementById('fClaves').value, barrio: document.getElementById('fBarrio').value,
      respuesta: document.getElementById('fRespuesta').value});
    res.innerHTML = `<span class="${r.ok ? 'ok' : 'mal'}">${esc(r.mensaje)}</span>`;
    if (r.ok) { limpiar(); pintarFaq(r.lista); }
  };
  main.querySelectorAll('.responder').forEach(b => b.onclick = () => {
    limpiar();
    document.getElementById('fPregunta').value = b.dataset.q;
    document.getElementById('fClaves').value = palabrasClave(b.dataset.q);
    if ([...document.getElementById('fBarrio').options].some(o => o.value === b.dataset.b)) document.getElementById('fBarrio').value = b.dataset.b;
    document.getElementById('faqEquipo').scrollIntoView({block: 'start'});
    document.getElementById('fRespuesta').focus();
  });
  if (!main.dataset.faq) main.dataset.faq = '1', main.addEventListener('click', e => {
    const ed = e.target.closest('#faqLista [data-editar]'), bo = e.target.closest('#faqLista [data-borrarfaq]');
    if (ed) {
      const f = faqLista[+ed.dataset.editar]; faqEditando = +ed.dataset.editar;
      document.getElementById('fPregunta').value = f.pregunta; document.getElementById('fClaves').value = f.claves.join(', ');
      document.getElementById('fBarrio').value = f.barrio || ''; document.getElementById('fRespuesta').value = f.respuesta;
      document.getElementById('fRespuesta').focus();
    }
    if (bo) {
      if (!bo.dataset.seguro) { bo.dataset.seguro = '1'; bo.textContent = '¿Seguro? Tocá de nuevo'; return; }
      api('/api/faq', {accion: 'borrar', indice: +bo.dataset.borrarfaq}).then(r => r.ok && pintarFaq(r.lista));
    }
  });
  main.querySelectorAll('.guardar-ctx').forEach(btn => btn.onclick = async () => {
    const ta = main.querySelector(`textarea[data-barrio="${CSS.escape(btn.dataset.barrio)}"]`), res = btn.nextElementSibling;
    btn.disabled = true;
    try {
      const r = await api('/api/contexto', {barrio: btn.dataset.barrio, texto: ta.value});
      res.innerHTML = `<span class="${r.ok ? 'ok' : 'mal'}">${esc(r.mensaje)}</span>`;
    } catch (e) { res.innerHTML = '<span class="mal">No se pudo guardar.</span>'; }
    btn.disabled = false;
  });
}

// ---------------------------------------------------------------- Envíos
let plantillas = [], plantillasError = '', difusiones = [], refrescoDif = null;
const CALIDAD = {GREEN: ['Buena', 'ok'], YELLOW: ['Media: cuidado', 'ojo'], RED: ['Baja: se frenan las difusiones', 'mal']};
const LIMITE = {TIER_50: '50', TIER_250: '250', TIER_1K: '1.000', TIER_2K: '2.000', TIER_10K: '10.000',
                TIER_100K: '100.000', TIER_UNLIMITED: 'sin límite'};

function opcionesPlantilla() {
  if (!plantillas.length) return '<option value="">' + esc(plantillasError || 'No hay plantillas aprobadas todavía') + '</option>';
  return '<option value="">Elegí una plantilla…</option>' +
    plantillas.map((p, i) => `<option value="${i}">${esc(p.nombre)} (${esc(p.idioma)})</option>`).join('');
}

function camposVariables(p, pre, ayuda) {
  if (!p || !p.variables) return '';
  let h = '';
  for (let i = 1; i <= p.variables; i++)
    h += `<label for="${pre}v${i}">Dato {{${i}}}</label><input type="text" id="${pre}v${i}" data-v="${i}" maxlength="300" placeholder="${esc(ayuda)}">`;
  return h;
}

function leerValores(pre, p) {
  const v = [];
  for (let i = 1; i <= (p ? p.variables : 0); i++) v.push(document.getElementById(pre + 'v' + i).value.trim());
  return v;
}

function vistaPrevia(pre, p, ejemplo) {
  const box = document.getElementById(pre + 'vista');
  if (!p) { box.hidden = true; return; }
  let t = p.texto;
  leerValores(pre, p).forEach((v, i) => {
    if (ejemplo) v = v.replaceAll('{nombre}', 'Juan').replaceAll('{barrio}', 'CEPE');
    t = t.replaceAll('{{' + (i + 1) + '}}', v || '{{' + (i + 1) + '}}');
  });
  box.hidden = false; box.textContent = (ejemplo ? 'Ejemplo de cómo le llega a un cliente:\n\n' : '') + t;
}

async function irAEnvios(numero) {
  abierto = null; fichaAbierta = null;
  pestana('envios');
  document.getElementById('app').classList.add('abierta');
  pintarLista();
  const main = document.getElementById('charla');
  main.innerHTML = `
    <div class="barra">
      <button class="volver" id="volver" type="button" aria-label="Volver">‹</button>
      <div class="quien"><b>Envíos</b><span>Mensajes a clientes fuera del bot</span></div>
      <button type="button" class="gris" id="refrescarEnvios">Actualizar</button>
    </div>
    <div class="envios">
      <div class="tarjeta" id="estadoWsp"><h3>Número de WhatsApp</h3><p class="sub">Consultando…</p></div>

      <div class="tarjeta">
        <h3>Mensaje a un cliente</h3>
        <p class="sub">Para escribirle a alguien aunque no haya hablado en las últimas 24 h. Si contesta, lo ves en Charlas.</p>
        <label for="iNumero">Número (con código de área)</label>
        <input type="text" id="iNumero" inputmode="tel" placeholder="Ej: 341 555 1234" value="${esc(numero)}">
        <label for="iPlantilla">Plantilla</label>
        <select id="iPlantilla">${opcionesPlantilla()}</select>
        <div id="iVars"></div>
        <div class="vista" id="ivista" hidden></div>
        <label style="font-weight:400;display:flex;gap:6px;align-items:center"><input type="checkbox" id="iPausar" checked>
          Pausar el bot con este cliente ${HORAS} h (si contesta, le respondés vos)</label>
        <div class="acciones"><button type="button" id="iEnviar">Enviar</button></div>
        <div class="resultado" id="iRes"></div>
      </div>

      <div class="tarjeta">
        <h3>Difusión por barrio</h3>
        <p class="sub">Un aviso a todos los clientes verificados de los barrios que elijas. Sale de a uno, sin trabar el bot.</p>
        <label>Barrios</label>
        <div class="barrios" id="dBarrios"><span class="sub">Cargando…</span></div>
        <label for="dNumeros">Números extra (opcional, uno por línea)</label>
        <textarea id="dNumeros" placeholder="341 555 1234"></textarea>
        <label for="dPlantilla">Plantilla</label>
        <select id="dPlantilla">${opcionesPlantilla()}</select>
        <div id="dVars"></div>
        <p class="sub" style="margin-top:6px">En los datos podés usar {nombre} y {barrio}: se completan con los de cada cliente.</p>
        <div class="vista" id="dvista" hidden></div>
        <div class="acciones"><button type="button" id="dProbar">Ver a cuántos les llega</button></div>
        <div id="dConfirmar" hidden>
          <div class="resultado" id="dResumen"></div>
          <div class="acciones">
            <input type="text" id="dCuantos" placeholder="Escribí la cantidad" style="max-width:180px" autocomplete="off">
            <button type="button" id="dEnviar">Enviar difusión</button>
          </div>
        </div>
        <div class="resultado" id="dRes"></div>
      </div>

      <div class="tarjeta">
        <h3>Difusiones</h3>
        <div id="difLista"><p class="sub">Cargando…</p></div>
      </div>

      <div class="tarjeta">
        <h3>Respuestas rápidas</h3>
        <p class="sub">Textos que el equipo usa seguido. En una charla aparecen arriba de la caja para escribir. {nombre} se cambia por el nombre del cliente.</p>
        <div id="rapLista"></div>
        <label for="rapTitulo">Nombre corto</label><input type="text" id="rapTitulo" maxlength="60" placeholder="Ej: Pedido de comprobante">
        <label for="rapTexto">Texto</label><textarea id="rapTexto" maxlength="1500" placeholder="Hola {nombre}, ..."></textarea>
        <div class="acciones"><button type="button" id="rapGuardar">Guardar respuesta</button><span class="resultado" id="rapRes"></span></div>
      </div>

      <div class="tarjeta reglas">
        <h3 style="color:var(--texto)">Reglas de WhatsApp</h3>
        <ul>
          <li>Texto libre solo dentro de las 24 h del último mensaje del cliente. Después, solo plantillas aprobadas.</li>
          <li>Las plantillas se crean y se aprueban en el Administrador de WhatsApp de Meta (tarda de minutos a un día).</li>
          <li>Los estados de WhatsApp no se pueden publicar desde acá: Meta no lo permite para cuentas de empresa.</li>
          <li>Si un cliente responde BAJA no le llegan más avisos; si vuelve a escribir, se reactiva.</li>
          <li>Hay un tope diario de avisos para cuidar el número: lo que sobra sale al día siguiente.</li>
        </ul>
      </div>
    </div>`;
  document.getElementById('volver').onclick = () => { document.getElementById('app').classList.remove('abierta'); };
  document.getElementById('refrescarEnvios').onclick = () => irAEnvios(document.getElementById('iNumero').value);
  const sel = (pre, ayuda, ejemplo) => {
    const s = document.getElementById(pre + 'Plantilla');
    s.onchange = () => {
      const p = plantillas[s.value];
      document.getElementById(pre + 'Vars').innerHTML = camposVariables(p, pre.toLowerCase(), ayuda);
      document.getElementById(pre + 'Vars').oninput = () => vistaPrevia(pre.toLowerCase(), p, ejemplo);
      vistaPrevia(pre.toLowerCase(), p, ejemplo);
      if (pre === 'd') document.getElementById('dConfirmar').hidden = true;
    };
  };
  sel('i', 'Lo que va en ese lugar', false);
  sel('d', 'Ej: {nombre}', true);
  ['dNumeros', 'dBarrios'].forEach(id => document.getElementById(id).addEventListener('input', () => { document.getElementById('dConfirmar').hidden = true; }));
  document.getElementById('dBarrios').addEventListener('change', () => { document.getElementById('dConfirmar').hidden = true; });
  document.getElementById('iEnviar').onclick = mandarPlantilla;
  document.getElementById('dProbar').onclick = () => difundir(true);
  document.getElementById('dEnviar').onclick = () => difundir(false);
  if (numero) document.getElementById('iPlantilla').focus();
  cargarEstado(); cargarPlantillas(); cargarBarrios(); cargarDifusiones(); pintarRapidas();
  document.getElementById('rapGuardar').onclick = async () => {
    const res = document.getElementById('rapRes');
    const r = await api('/api/respuestas', {accion: 'agregar', titulo: document.getElementById('rapTitulo').value,
                                            texto: document.getElementById('rapTexto').value});
    if (r.ok) { respuestasRapidas = r.lista; pintarRapidas(); document.getElementById('rapTitulo').value = ''; document.getElementById('rapTexto').value = ''; res.innerHTML = '<span class="ok">Guardada.</span>'; }
    else res.innerHTML = `<span class="mal">${esc(r.mensaje)}</span>`;
  };
}

async function cargarEstado() {
  const box = document.getElementById('estadoWsp');
  let e;
  try { e = await api('/api/envios/estado'); } catch (err) { e = {ok: false, error: 'Sin conexión.'}; }
  if (!box) return;
  if (!e.ok) { box.innerHTML = `<h3>Número de WhatsApp</h3><p class="sub mal">${esc(e.error || 'No se pudo consultar.')}</p>`; return; }
  const [cal, cls] = CALIDAD[e.calidad] || ['Sin dato', ''];
  box.innerHTML = `<h3>Número de WhatsApp</h3><p class="sub">${esc(e.nombre || '')} ${esc(e.numero || '')}</p>
    <div class="datos">
      <div class="dato">Calidad<b class="${cls}">${esc(cal)}</b></div>
      <div class="dato">Clientes nuevos por día (Meta)<b>${esc(LIMITE[e.limite] || e.limite || '—')}</b></div>
      <div class="dato">Avisos de hoy<b>${esc(e.envios_hoy ?? 0)} de ${esc(e.tope_dia ?? '—')}</b></div>
      <div class="dato">Difusión<b>${e.difusion_activa ? 'Enviando ahora' : 'En espera'}</b></div>
    </div>`;
}

async function cargarPlantillas() {
  let r;
  try { r = await api('/api/plantillas'); } catch (err) { r = {ok: false, plantillas: [], error: 'Sin conexión.'}; }
  plantillas = r.plantillas || []; plantillasError = r.ok ? '' : (r.error || 'No se pudieron traer las plantillas');
  for (const id of ['iPlantilla', 'dPlantilla']) {
    const s = document.getElementById(id);
    if (s) { s.innerHTML = opcionesPlantilla(); s.onchange && s.onchange(); }
  }
  if (plantillasError) {
    const box = document.getElementById('iRes'); if (box) box.innerHTML = `<span class="mal">${esc(plantillasError)}</span>`;
  }
}

async function cargarBarrios() {
  const r = await api('/api/destinatarios');
  const box = document.getElementById('dBarrios');
  if (!box) return;
  box.innerHTML = r.barrios.length
    ? r.barrios.map(b => `<label><input type="checkbox" value="${esc(b.barrio)}"> ${esc(b.barrio)} <span class="sub" style="margin:0">(${b.cantidad})</span></label>`).join('')
    : '<span class="sub" style="margin:0">Todavía no hay clientes verificados. Podés pegar números abajo.</span>';
  if (r.bajas) box.insertAdjacentHTML('beforeend', `<span class="sub" style="margin:0;width:100%">${r.bajas === 1 ? '1 cliente pidió' : r.bajas + ' clientes pidieron'} la baja y no reciben avisos.</span>`);
}

async function mandarPlantilla() {
  const btn = document.getElementById('iEnviar'), res = document.getElementById('iRes');
  const p = plantillas[document.getElementById('iPlantilla').value];
  if (!p) { res.innerHTML = '<span class="mal">Elegí una plantilla.</span>'; return; }
  btn.disabled = true; res.textContent = 'Enviando…';
  try {
    const r = await api('/api/plantilla', {numero: document.getElementById('iNumero').value, nombre: p.nombre,
      idioma: p.idioma, valores: leerValores('i', p), texto: p.texto, pausar: document.getElementById('iPausar').checked});
    res.innerHTML = `<span class="${r.ok ? 'ok' : 'mal'}">${esc(r.mensaje)}</span>`;
    if (r.ok) { ultimoJson = ''; cargar(); cargarEstado(); }
  } catch (e) { res.innerHTML = '<span class="mal">No se pudo enviar. Revisá la conexión.</span>'; }
  btn.disabled = false;
}

async function difundir(probar) {
  const res = document.getElementById('dRes'), conf = document.getElementById('dConfirmar');
  const p = plantillas[document.getElementById('dPlantilla').value];
  if (!p) { res.innerHTML = '<span class="mal">Elegí una plantilla.</span>'; return; }
  const barrios = [...document.querySelectorAll('#dBarrios input:checked')].map(i => i.value);
  const datos = {nombre: p.nombre, idioma: p.idioma, valores: leerValores('d', p), barrios,
                 numeros: document.getElementById('dNumeros').value, probar,
                 confirmar: document.getElementById('dCuantos').value};
  const btn = document.getElementById(probar ? 'dProbar' : 'dEnviar');
  btn.disabled = true; res.textContent = probar ? 'Contando…' : 'Guardando…';
  try {
    const r = await api('/api/difusion', datos);
    res.textContent = '';
    if (probar && r.ok) {
      let t = `Le llega a <b>${r.total}</b> ${r.total === 1 ? 'cliente' : 'clientes'}.`;
      if (r.de_baja) t += r.de_baja === 1 ? ' 1 queda afuera porque pidió la baja.' : ` ${r.de_baja} quedan afuera porque pidieron la baja.`;
      if (r.invalidos.length) t += ` <span class="mal">Números que no entiendo: ${esc(r.invalidos.join(', '))}.</span>`;
      if (r.dias > 1) t += ` <span class="ojo">Por el tope diario sale en ${r.dias} días.</span>`;
      t += ` Para confirmar, escribí <b>${r.total}</b>.`;
      document.getElementById('dResumen').innerHTML = t;
      document.getElementById('dCuantos').value = '';
      conf.hidden = false; document.getElementById('dCuantos').focus();
    } else if (r.ok) {
      conf.hidden = true;
      res.innerHTML = `<span class="ok">${esc(r.mensaje)}</span>`;
      cargarDifusiones(); setTimeout(cargarEstado, 4000);
    } else {
      res.innerHTML = `<span class="mal">${esc(r.mensaje)}</span>`;
    }
  } catch (e) { res.innerHTML = '<span class="mal">No se pudo. Revisá la conexión.</span>'; }
  btn.disabled = false;
}

const ESTADO_DIF = {en_curso: ['Enviando', 'ok'], pausada: ['Pausada', 'ojo'], cancelada: ['Cancelada', 'mal'], terminada: ['Terminada', '']};

async function cargarDifusiones() {
  try { difusiones = comoLista(await api('/api/difusiones')); } catch (e) { return; }
  const box = document.getElementById('difLista');
  if (!box) { clearInterval(refrescoDif); refrescoDif = null; return; }
  box.innerHTML = difusiones.length ? difusiones.map(d => {
    const [est, cls] = ESTADO_DIF[d.estado] || [d.estado, ''];
    const pct = d.total ? Math.round(100 * (d.enviados + d.fallidos) / d.total) : 0;
    const botones = d.estado === 'en_curso' ? `<button class="gris" data-id="${esc(d.id)}" data-a="pausar">Pausar</button>`
                  : d.estado === 'pausada' ? `<button data-id="${esc(d.id)}" data-a="reanudar">Seguir</button>` : '';
    const cancelar = ['en_curso', 'pausada'].includes(d.estado) ? `<button class="gris" data-id="${esc(d.id)}" data-a="cancelar">Cancelar</button>` : '';
    return `<div class="dif"><b>${esc(d.plantilla)}</b> · ${esc((d.barrios || []).join(', ') || 'números sueltos')}
      · <span class="${cls}">${esc(est)}</span> <span class="sub">(${esc(cuando(d.creada))}, ${esc(d.por)})</span>
      <div class="progreso"><div style="width:${pct}%"></div></div>
      ${d.enviados} enviados de ${d.total} · ${d.entregados} entregados · ${d.leidos} leídos${d.fallidos ? ` · <span class="mal">${d.fallidos} con error</span>` : ''}
      ${d.motivo || d.ultimo_error ? `<div class="sub ojo" style="margin:4px 0 0">${esc(d.motivo || d.ultimo_error)}</div>` : ''}
      ${botones || cancelar ? `<div class="acciones" style="margin-top:6px">${botones}${cancelar}</div>` : ''}</div>`;
  }).join('') : '<p class="sub">Todavía no se mandó ninguna.</p>';
  if (difusiones.some(d => d.estado === 'en_curso') && !refrescoDif)
    refrescoDif = setInterval(() => { if (document.visibilityState === 'visible') cargarDifusiones(); }, 15000);
  if (!difusiones.some(d => d.estado === 'en_curso') && refrescoDif) { clearInterval(refrescoDif); refrescoDif = null; }
}

document.addEventListener('click', async e => {
  const b = e.target.closest('#difLista button');
  if (!b) return;
  if (b.dataset.a === 'cancelar' && !b.dataset.seguro) {
    b.dataset.seguro = '1'; b.textContent = '¿Seguro? Los que faltan no la reciben. Tocá de nuevo';
    return;
  }
  b.disabled = true;
  const r = await api('/api/difusion/estado', {id: b.dataset.id, accion: b.dataset.a});
  await cargarDifusiones();
  if (!r.ok) { const box = document.getElementById('difLista'); box.insertAdjacentHTML('afterbegin', `<p class="mal">${esc(r.mensaje)}</p>`); }
});
// Solo la charla abierta se refresca, y solo con la pestaña a la vista.

// ---------------------------------------------------------------- Inicio
let datosInicio = null;

function ponerBadge(tab, n, tipo) {
  const b = document.querySelector(`.pestanas button[data-tab="${tab}"]`);
  if (!b) return;
  let s = b.querySelector('.badge');
  if (!n) { if (s) s.remove(); return; }
  if (!s) { s = document.createElement('span'); b.appendChild(s); }
  s.className = 'badge' + (tipo ? ' ' + tipo : '');
  s.textContent = n;
}

function badgesDesde(lista) {
  ponerBadge('sem', lista.filter(c => c.color === 'rojo').length, 'rojo');
}

async function abrirFicha(numero) {
  pestana('sem');
  if (!semaforo.some(c => c.numero === numero)) await cargarSemaforo();
  fichaAbierta = numero; abierto = null;
  document.getElementById('app').classList.add('abierta');
  pintarSemaforo(); pintarFicha(true);
}

function irASemaforo(filtro) {
  filtroSem = filtro;
  document.querySelectorAll('#semFiltros .filtro').forEach(x => x.classList.toggle('activo', x.dataset.f === filtro));
  pestana('sem');
  pintarSemaforo();
  if (window.innerWidth <= 760) document.getElementById('app').classList.remove('abierta');   // en el celu, la lista
}

function diaCorto(iso) {
  const [a, m, d] = iso.split('-').map(Number);
  const f = new Date(a, m - 1, d);
  return f.toLocaleDateString('es-AR', {weekday: 'short'}).replace('.', '') + ' ' + d + '/' + m;
}

function pasoLindo(x) {           // 1, 2, 5, 10, 20, 25, 50, 100…
  const p = Math.pow(10, Math.floor(Math.log10(Math.max(x, 1))));
  for (const m of [1, 2, 2.5, 5, 10]) if (m * p >= x) return Math.max(1, Math.round(m * p));
  return 10 * p;
}

function graficoActividad(act) {
  if (!act.length) return '<p class="sub">Todavía no hay datos de actividad.</p>';
  const W = 640, H = 170, izq = 28, abajo = 22, arriba = 10;
  const max = Math.max(4, ...act.map(x => x.clientes));
  const paso = pasoLindo(max / 4);
  const tope = paso * Math.ceil(max / paso);
  const ancho = (W - izq) / act.length, barra = Math.max(6, ancho - 2 - Math.min(14, ancho * 0.35));
  const y = v => arriba + (H - arriba - abajo) * (1 - v / tope);
  let g = '';
  for (let v = 0; v <= tope; v += paso) {
    g += `<line x1="${izq}" x2="${W}" y1="${y(v)}" y2="${y(v)}" class="grilla"/>` +
         `<text x="${izq - 6}" y="${y(v) + 4}" class="eje" text-anchor="end">${v}</text>`;
  }
  act.forEach((x, i) => {
    const cx = izq + i * ancho + ancho / 2, alto = H - abajo - y(x.clientes);
    const r = Math.min(4, alto / 2, barra / 2);
    const x0 = cx - barra / 2, y0 = y(x.clientes), base = H - abajo;
    const camino = alto > 0
      ? `M${x0},${base} V${y0 + r} Q${x0},${y0} ${x0 + r},${y0} H${x0 + barra - r} Q${x0 + barra},${y0} ${x0 + barra},${y0 + r} V${base} Z`
      : '';
    const info = `${diaCorto(x.dia)}: ${x.clientes} ${x.clientes === 1 ? 'cliente' : 'clientes'} · ${x.mensajes} mensajes · ${x.nuevos} nuevos`;
    g += `<g class="col" data-info="${esc(info)}"><rect x="${izq + i * ancho}" y="${arriba}" width="${ancho}" height="${H - arriba}" class="hit"/>` +
         (camino ? `<path d="${camino}" class="bar"/>` : '') + `</g>`;
    if (i % 2 === (act.length - 1) % 2)
      g += `<text x="${cx}" y="${H - 6}" class="eje" text-anchor="middle">${esc(diaCorto(x.dia).split(' ')[1])}</text>`;
  });
  g += `<line x1="${izq}" x2="${W}" y1="${H - abajo}" y2="${H - abajo}" class="base"/>`;
  const filas = act.slice().reverse().map(x => `<tr><td>${esc(diaCorto(x.dia))}</td><td>${x.clientes}</td><td>${x.mensajes}</td><td>${x.nuevos}</td></tr>`).join('');
  return `<div class="grafico"><svg viewBox="0 0 ${W} ${H}" role="img" aria-label="Clientes que escribieron por día, últimos 14 días">${g}</svg>
    <div class="tip" hidden></div></div>
    <details class="tabla-datos"><summary>Ver tabla</summary><table><thead><tr><th>Día</th><th>Clientes</th><th>Mensajes</th><th>Nuevos</th></tr></thead><tbody>${filas}</tbody></table></details>`;
}

document.addEventListener('mousemove', e => {
  const graf = e.target.closest && e.target.closest('.grafico');
  document.querySelectorAll('.grafico .tip').forEach(t => { if (!graf || !graf.contains(t)) t.hidden = true; });
  document.querySelectorAll('.grafico .col.activa').forEach(c => c.classList.remove('activa'));
  if (!graf) return;
  const col = e.target.closest('.col'), tip = graf.querySelector('.tip');
  if (!col) { tip.hidden = true; return; }
  col.classList.add('activa');
  const r = graf.getBoundingClientRect();
  tip.textContent = col.dataset.info; tip.hidden = false;
  const x = Math.min(Math.max(e.clientX - r.left + 12, 0), r.width - tip.offsetWidth - 4);
  tip.style.left = x + 'px'; tip.style.top = Math.max(0, e.clientY - r.top - 44) + 'px';
});

// ---------------------------------------------------------------- Salud del bot
let saludBot = null;
async function revisarSalud() {
  try { saludBot = await api('/api/salud'); } catch (e) { saludBot = {color: 'rojo', problemas: ['No se pudo consultar el estado del bot.'], avisos: []}; }
  pintarSalud();
}
function pintarSalud() {
  const s = saludBot; if (!s) return;
  let ban = document.getElementById('bannerSalud');
  if (!ban) { ban = document.createElement('div'); ban.id = 'bannerSalud'; ban.setAttribute('role', 'alert'); document.body.prepend(ban); }
  ban.hidden = s.color !== 'rojo';
  ban.innerHTML = s.color === 'rojo' ? `<b>Atención: el bot tiene un problema.</b> ${esc(s.problemas[0] || '')} <a href="#" id="verSalud">Ver detalle</a>` : '';
  const box = document.getElementById('saludBot'); if (!box) return;
  const txt = {verde: 'Funcionando bien', amarillo: 'Funciona, con avisos', rojo: 'Tiene un problema'}[s.color];
  box.innerHTML = `<h3><span class="punto ${esc(s.color)}"></span> Estado del bot: ${esc(txt)}</h3>
    ${(s.problemas || []).map(p => `<p class="mal">${esc(p)}</p>`).join('')}
    ${(s.avisos || []).map(p => `<p class="aviso-salud">${esc(p)}</p>`).join('')}
    <p class="sub">${s.numero ? 'Número: ' + esc(s.numero) + ' · ' : ''}Último mensaje recibido: ${s.ult_recibido ? esc(cuando(s.ult_recibido)) : '—'} · Último enviado: ${s.ult_enviado ? esc(cuando(s.ult_enviado)) : '—'}${s.ms ? ' · Respondió en ' + (s.ms / 1000).toFixed(1) + ' s' : ''}</p>
    ${(s.errores || []).length ? `<details><summary class="sub">Registro técnico: ${s.errores.length} error${s.errores.length > 1 ? 'es' : ''} en los últimos 7 días (para Tecnología)</summary>
      <ul class="sub">${s.errores.map(e => `<li>${esc(cuando(e.t))}: ${esc(e.x || '')}</li>`).join('')}</ul></details>` : '<p class="sub">Sin errores registrados en los últimos 7 días.</p>'}
    ${s.cola_pendientes != null ? `<p class="sub">Respuestas programadas: ${esc(String(s.cola_pendientes))}${s.cola_proxima ? ' (la próxima: ' + esc(cuando(s.cola_proxima)) + ')' : ''}${s.respuesta_inmediata ? ' · Responde al instante' : ''} · Despertador: ${s.despertador === 'qstash' ? 'QStash (puntual)' : s.despertador === 'propio' ? 'propio (sin QStash: de noche puede atrasarse)' : 'sin configurar'}</p>` : ''}
    <p class="sub">Si el bot se cae, además llega un mail automático a la cuenta de GitHub del proyecto (GitHub lo revisa varias veces por día).</p>`;
}
document.addEventListener('click', e => { if (e.target.id === 'verSalud') { e.preventDefault(); irAInicio(); } });
revisarSalud();
setInterval(() => { if (document.visibilityState === 'visible') revisarSalud(); }, 5 * 60 * 1000);

async function irAInicio() {
  abierto = null; fichaAbierta = null;
  document.querySelectorAll('.lista .item.activo').forEach(x => x.classList.remove('activo'));
  document.getElementById('app').classList.add('abierta');
  const main = document.getElementById('charla');
  if (!datosInicio) main.innerHTML = '<div class="bienvenida"><p>Cargando el resumen…</p></div>';
  try { datosInicio = await api('/api/inicio'); } catch (e) { if (!datosInicio) { main.innerHTML = '<div class="bienvenida"><p>No se pudo cargar. Probá Actualizar.</p></div>'; return; } }
  if (abierto || fichaAbierta) return;     // mientras cargaba, abrieron otra cosa
  pintarInicio();
  pintarSalud();
}

function pintarInicio() {
  const d = datosInicio, k = d.kpi || {};
  badgesDesde(d.atender || []);
  const act = d.actividad || [];
  const semana = act.slice(-7);
  const totMsg = semana.reduce((s, x) => s + x.mensajes, 0), totNuevos = semana.reduce((s, x) => s + x.nuevos, 0);
  const atender = (d.atender || []).map(c => {
    const del = (c.deleg && ['pendiente', 'en_curso'].includes(c.deleg.estado) ? `<span class="chip">${esc(c.deleg.a)}</span>` : '') +
                (c.atrasado ? '<span class="chip baja">Atrasado</span>' : '');
    return `<div class="fila-at" data-n="${esc(c.numero)}"><span class="punto ${esc(c.color)}"></span>
      <span class="nom-at"><b>${esc(nomSem(c))}</b>${del}</span><span class="sub">${esc(c.barrio || 'Sin identificar')} · ${esc(c.motivos[0] || '')}</span>
      <span class="hora">${esc(cuando(c.ult_cli))}</span></div>`;
  }).join('') || '<p class="sub">Nadie para atender por ahora.</p>';
  const bars = (d.barrios || []).map(b => {
    const grave = (b.alertas || []).some(a => a.startsWith('Sin novedades') || a.startsWith('No tiene ninguna'));
    const ch = b.charlas || {};
    return `<div class="mini-barrio" data-b="${esc(b.barrio)}">
      <div class="mb-tit"><span class="punto ${grave ? 'rojo' : (b.alertas || []).length ? 'amarillo' : 'verde'}"></span><b>${esc(b.nombre)}</b></div>
      <div class="mb-num"><span>Gestión <b>${pct(b.gestion)}</b></span><span>Obra <b>${pct(b.obra)}</b></span></div>
      <div class="sub">${b.dias_novedad === null || b.dias_novedad === undefined ? 'Sin novedades cargadas' : b.dias_novedad === 0 ? 'Novedad de hoy' : 'Última novedad hace ' + b.dias_novedad + (b.dias_novedad === 1 ? ' día' : ' días')}</div>
      ${(b.alertas || []).filter(a => !a.startsWith('Sin novedades')).slice(0, 2).map(a => `<span class="alerta">${esc(a)}</span>`).join(' ')}
      ${ch.clientes ? `<div class="sub" style="margin-top:4px">${ch.clientes} ${ch.clientes === 1 ? 'cliente escribió' : 'clientes escribieron'}${ch.rojo ? ` · <span class="mal">${ch.rojo} en rojo</span>` : ''}</div>` : ''}
    </div>`;
  }).join('');
  const maxT = Math.max(1, ...(d.temas || []).map(t => t.veces));
  const temas = (d.temas || []).map(t => `<div class="tema-fila"><span>${esc(TEMA_TXT[t.tema] || t.tema)}</span>
      <div class="barra-av"><div style="width:${Math.round(100 * t.veces / maxT)}%"></div></div><b>${t.veces}</b></div>`).join('') || '<p class="sub">Todavía no hay consultas.</p>';
  const resp = (d.responsables || []).map(r => `<div class="tema-fila resp" data-a="${esc(r.a)}"><span>${esc(r.a)}</span><span></span><b>${r.abiertos}</b></div>`).join('') || '<p class="sub">No hay casos delegados abiertos.</p>';
  const noEnt = (d.no_entendidas || []).map(x => `<li>${esc(x.x)} <span class="sub">(${esc(x.b || 'sin barrio')})</span></li>`).join('');
  const main = document.getElementById('charla');
  main.innerHTML = `
    <div class="barra">
      <button class="volver" id="volver" type="button" aria-label="Volver">‹</button>
      <div class="quien"><b>Inicio</b><span>Resumen al ${esc(new Date().toLocaleString('es-AR', {day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit'}))}</span></div>
      <button type="button" class="gris no-imprimir" id="imprimirInicio" title="Imprimir o guardar en PDF">Imprimir</button>
      <button type="button" class="gris no-imprimir" id="refrescarInicio" style="margin-left:6px">Actualizar</button>
    </div>
    <div class="envios">
      ${d.error ? `<p class="mal">${esc(d.error)}</p>` : ''}
      <div class="tarjeta" id="saludBot"><h3>Estado del bot</h3><p class="sub">Revisando…</p></div>
      <div class="kpis">
        <button type="button" class="kpi" data-ir="todos">Escribieron hoy<b>${esc(k.hoy ?? 0)}</b></button>
        <button type="button" class="kpi" data-ir="todos">Esta semana<b>${esc(k.semana ?? 0)}</b></button>
        <button type="button" class="kpi" data-ir="todos">Clientes con charla<b>${esc(k.clientes ?? 0)}</b></button>
        <button type="button" class="kpi ${k.rojo ? 'kpi-rojo' : ''}" data-ir="rojo">En rojo<b>${esc(k.rojo ?? 0)}</b></button>
        <button type="button" class="kpi" data-ir="oport" title="Quieren otro lote, cambiar de lote, vender o hay riesgo de baja">Oportunidades<b>${esc(k.oport ?? 0)}</b></button>
        <button type="button" class="kpi" data-ir="reunion">Quieren reunión<b>${esc(k.reunion ?? 0)}</b></button>
        <button type="button" class="kpi ${k.atrasados ? 'kpi-rojo' : ''}" data-ir="deleg">Delegados abiertos<b>${esc(k.delegados ?? 0)}${k.atrasados ? ` <small>(${k.atrasados} atrasados)</small>` : ''}</b></button>
        <div class="kpi" title="Porcentaje de mensajes de esta semana que el bot supo contestar">El bot entendió<b>${k.entendio === null || k.entendio === undefined ? '—' : k.entendio + '%'}</b></div>
      </div>
      <div class="tarjeta">
        <h3>Clientes que escribieron por día</h3>
        <p class="sub">Últimos 14 días. Esta semana: ${totMsg} mensajes y ${totNuevos} ${totNuevos === 1 ? 'cliente nuevo' : 'clientes nuevos'}. Tocá o pasá el mouse por una barra para ver el detalle.</p>
        ${graficoActividad(act)}
      </div>
      <div class="tarjeta">
        <h3>A qué hora escriben</h3>
        <p class="sub">Mensajes de clientes por hora, sumando las últimas dos semanas. Sirve para saber cuándo conviene tener a alguien mirando el panel.</p>
        ${graficoHorarios(d.horarios)}
      </div>
      <div class="dos-col">
        <div class="tarjeta">
          <h3>Para atender ahora</h3>
          <p class="sub">Rojo primero. Tocá un cliente para ver su charla y delegarlo.</p>
          <div class="lista-at">${atender}</div>
          <div class="acciones"><button type="button" class="gris" id="verSemaforo">Ver todo el semáforo</button></div>
        </div>
        <div class="tarjeta">
          <h3>Lo que más preguntan</h3>
          <div class="temas">${temas}</div>
          <h3 style="margin-top:16px">Casos delegados por persona</h3>
          <div class="temas">${resp}</div>
        </div>
      </div>
      <div class="tarjeta">
        <h3>Barrios</h3>
        <p class="sub">Cuándo fue la última novedad de cada uno. Tocá uno para ver el detalle.</p>
        <div class="grid-barrios">${bars}</div>
      </div>
      <div class="tarjeta">
        <h3>Lo que el bot no supo contestar</h3>
        ${noEnt ? `<ul class="reglas">${noEnt}</ul>` : '<p class="sub">Nada por ahora.</p>'}
      </div>
      <div class="tarjeta reglas">
        <p id="actualizado"></p>
        
      </div>
    </div>`;
  document.getElementById('volver').onclick = () => document.getElementById('app').classList.remove('abierta');
  document.getElementById('refrescarInicio').onclick = irAInicio;
  document.getElementById('imprimirInicio').onclick = () => window.print();
  document.getElementById('verSemaforo').onclick = () => irASemaforo('atender');
  main.querySelectorAll('.kpi[data-ir]').forEach(b => b.onclick = () => irASemaforo(b.dataset.ir));
  main.querySelectorAll('.fila-at').forEach(f => f.onclick = () => abrirFicha(f.dataset.n));
  main.querySelectorAll('.resp').forEach(f => f.onclick = () => {
    document.getElementById('semResp').value = f.dataset.a; irASemaforo('deleg');
  });
  main.querySelectorAll('.mini-barrio').forEach(m => m.onclick = async () => {
    pestana('barrios');
    if (!infoBarrios) await cargarInfoBarrios(false);
    pintarBarrios();
    const card = document.getElementById('barrio-' + m.dataset.b.replace(/\W/g, ''));
    if (card) card.scrollIntoView({block: 'start'});
  });
}

document.getElementById('irInicio').addEventListener('click', () => { pestana('chats'); irAInicio(); });


// ---------------------------------------------------------------- Yo, respuestas rápidas, notas, horarios
let yo = {nombre: '', equipo: []}, respuestasRapidas = [];
api('/api/yo').then(r => { yo = r; }).catch(() => {});

async function cargarRapidas() {
  try { respuestasRapidas = comoLista(await api('/api/respuestas')); } catch (e) { respuestasRapidas = []; }
  pintarRapidas();
}

function pintarRapidas() {
  const box = document.getElementById('rapidas');
  if (box) {
    box.innerHTML = (respuestasRapidas || []).map((r, i) => `<button type="button" class="filtro" data-i="${i}" title="${esc(r.texto)}">${esc(r.titulo)}</button>`).join('') +
      '<button type="button" class="filtro guardar-rapida" title="Guardar lo que escribiste como respuesta rápida">+ Guardar como respuesta rápida</button>';
  }
  const lista = document.getElementById('rapLista');
  if (lista) {
    lista.innerHTML = (respuestasRapidas || []).map((r, i) => `<div class="dif"><b>${esc(r.titulo)}</b> <span class="sub">(${esc(r.por || '')})</span>
      <div style="white-space:pre-wrap;margin:4px 0">${esc(r.texto)}</div><button type="button" class="gris" data-borrar="${i}">Borrar</button></div>`).join('') ||
      '<p class="sub">Todavía no hay respuestas guardadas.</p>';
  }
}

document.addEventListener('click', async e => {
  const b = e.target.closest('#rapidas button');
  if (b) {
    const ta = document.getElementById('texto');
    if (!ta) return;
    if (b.classList.contains('guardar-rapida')) {
      const texto = ta.value.trim();
      const est = document.getElementById('estadoEnvio');
      if (!texto) { est.textContent = 'Escribí primero el texto que querés guardar.'; return; }
      const r = await api('/api/respuestas', {accion: 'agregar', texto});
      if (r.ok) { respuestasRapidas = r.lista; pintarRapidas(); est.textContent = 'Guardada como respuesta rápida.'; }
      else est.textContent = r.mensaje;
      return;
    }
    const r = respuestasRapidas[+b.dataset.i];
    if (r) {
      const c = chats.find(x => x.numero === abierto);
      const nombre = c && c.nombre ? c.nombre.split(' ')[0] : '';
      ta.value = r.texto.replaceAll('{nombre}', nombre);
      ta.focus(); ta.dispatchEvent(new Event('input'));
    }
    return;
  }
  const borrar = e.target.closest('#rapLista [data-borrar]');
  if (borrar) {
    if (!borrar.dataset.seguro) { borrar.dataset.seguro = '1'; borrar.textContent = '¿Seguro? Tocá de nuevo'; return; }
    const r = await api('/api/respuestas', {accion: 'borrar', indice: +borrar.dataset.borrar});
    if (r.ok) { respuestasRapidas = r.lista; pintarRapidas(); }
  }
});

async function cargarNotas(numero) {
  let notas = [];
  try { notas = await api('/api/notas/' + encodeURIComponent(numero)); } catch (e) { notas = []; }
  const box = document.getElementById('notasLista');
  if (!box || fichaAbierta !== numero) return;
  box.innerHTML = notas.slice().reverse().map(n => `<div class="nota"><span class="sub">${esc(n.por)} · ${esc(dia(n.t))} ${esc(hora(n.t))}</span><div>${esc(n.x)}</div></div>`).join('') ||
    '<p class="sub">Sin notas todavía.</p>';
}

function graficoHorarios(h) {
  if (!h || !h.length || !h.some(Boolean)) return '<p class="sub">Todavía no hay datos de horarios.</p>';
  const W = 640, H = 130, izq = 28, abajo = 20, arriba = 8;
  const max = Math.max(...h), paso = pasoLindo(max / 3), tope = paso * Math.ceil(max / paso);
  const ancho = (W - izq) / 24, barra = ancho - 4;
  const y = v => arriba + (H - arriba - abajo) * (1 - v / tope);
  let g = '';
  for (let v = 0; v <= tope; v += paso)
    g += `<line x1="${izq}" x2="${W}" y1="${y(v)}" y2="${y(v)}" class="grilla"/><text x="${izq - 6}" y="${y(v) + 4}" class="eje" text-anchor="end">${v}</text>`;
  h.forEach((v, i) => {
    const x0 = izq + i * ancho + 2, y0 = y(v), base = H - abajo, alto = base - y0, r = Math.min(4, alto / 2, barra / 2);
    const camino = alto > 0 ? `M${x0},${base} V${y0 + r} Q${x0},${y0} ${x0 + r},${y0} H${x0 + barra - r} Q${x0 + barra},${y0} ${x0 + barra},${y0 + r} V${base} Z` : '';
    g += `<g class="col" data-info="${i}:00 a ${i}:59 h: ${v} ${v === 1 ? 'mensaje' : 'mensajes'}"><rect x="${izq + i * ancho}" y="${arriba}" width="${ancho}" height="${H - arriba}" class="hit"/>${camino ? `<path d="${camino}" class="bar"/>` : ''}</g>`;
    if (i % 3 === 0) g += `<text x="${izq + i * ancho + ancho / 2}" y="${H - 5}" class="eje" text-anchor="middle">${i}h</text>`;
  });
  g += `<line x1="${izq}" x2="${W}" y1="${H - abajo}" y2="${H - abajo}" class="base"/>`;
  const pico = h.indexOf(max);
  return `<p class="sub">El horario con más mensajes es de ${pico} a ${pico + 1} h.</p><div class="grafico"><svg viewBox="0 0 ${W} ${H}" role="img" aria-label="Mensajes por hora del día">${g}</svg><div class="tip" hidden></div></div>`;
}

setInterval(() => {
  if (document.visibilityState === 'visible' && !abierto && !fichaAbierta && document.getElementById('refrescarInicio')) irAInicio();
}, 120000);
cargarRapidas();

setInterval(() => { if (abierto && document.visibilityState === 'visible') cargar(); }, 15000);
setInterval(() => { if (document.visibilityState === 'visible') cargarSemaforo(); }, 60000);
cargar();
cargarSemaforo();
if (window.innerWidth > 760) irAInicio();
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


@app.route('/api/semaforo')
def api_semaforo():
    try:
        return jsonify({"clientes": fichas(), "responsables": responsables()})
    except Exception as e:
        logger.error(f"Semaforo: {e}")
        return jsonify({"clientes": [], "responsables": [], "error": "No se pudo leer el semáforo."})


@app.route('/api/probar_ia', methods=["POST"])
def api_probar_ia():
    """Probador de Romi con IA: le pide al bot lo que contestaria, sin mandar nada por WhatsApp."""
    d = request.get_json(silent=True) or {}
    pedido = {"accion": "probar", "proyecto": str(d.get("proyecto", ""))[:120],
              "mensaje": str(d.get("mensaje", ""))[:1500], "historial": (d.get("historial") or [])[-14:]}
    try:
        r = requests.post(f"{BOT_URL}/panel/probar/{_ticket(pedido)}", timeout=95)
        return jsonify(r.json())
    except Exception as e:
        logger.error(f"Probador IA: {e}")
        return jsonify({"ok": False, "mensaje": "El bot no respondió. Si estaba dormido, probá de nuevo en un minuto."})


@app.route('/api/historial/<numero>')
def api_historial(numero):
    if not re.fullmatch(r"\d{8,15}", numero):
        return jsonify([])
    try:
        return jsonify(registro.historial(numero, 500))
    except Exception as e:
        logger.error(f"Historial: {e}")
        return jsonify([])


@app.route('/api/delegar', methods=["POST"])
def api_delegar():
    d = request.get_json(silent=True) or {}
    try:
        ok, msg = delegar(str(d.get("numero", "")), str(d.get("a", "")), str(d.get("nota", "")),
                          str(d.get("estado", "")), _quien())
    except Exception as e:
        logger.error(f"Delegar: {e}")
        ok, msg = False, "No se pudo guardar. Probá de nuevo."
    return jsonify({"ok": ok, "mensaje": msg})


@app.route('/api/inicio')
def api_inicio():
    try:
        return jsonify(inicio())
    except Exception as e:
        logger.error(f"Inicio: {e}")
        return jsonify({"kpi": {}, "actividad": [], "atender": [], "barrios": [], "temas": [], "no_entendidas": [],
                        "responsables": [], "error": "No se pudo leer todo. Probá Actualizar."})


@app.route('/api/clientes.csv')
def api_clientes_csv():
    nombre = f"clientes-semaforo-{datetime.datetime.now(_TZ_AR).strftime('%Y-%m-%d')}.csv"
    return Response(clientes_csv(), mimetype="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{nombre}"', "Cache-Control": "no-store"})


@app.route('/api/yo')
def api_yo():
    return jsonify({"nombre": _quien(), "equipo": sorted(set(EQUIPO) | ({ADMIN_USER} if ADMIN_USER else set()))})


@app.route('/api/notas/<numero>')
def api_notas(numero):
    if not re.fullmatch(r"\d{8,15}", numero):
        return jsonify([])
    try:
        return jsonify([_json(x, {}) for x in (_redis("LRANGE", f"notas:{numero}", str(-NOTAS_MAX), "-1") or [])])
    except Exception as e:
        logger.error(f"Notas: {e}")
        return jsonify([])


@app.route('/api/nota', methods=["POST"])
def api_nota():
    d = request.get_json(silent=True) or {}
    numero, texto = re.sub(r"\D", "", str(d.get("numero", ""))), str(d.get("texto", "")).strip()[:2000]
    if not re.fullmatch(r"\d{8,15}", numero) or not texto:
        return jsonify({"ok": False, "mensaje": "Escribí la nota."})
    try:
        _redis("RPUSH", f"notas:{numero}", json.dumps({"t": int(time.time()), "por": _quien(), "x": texto},
                                                       ensure_ascii=False))
        _redis("LTRIM", f"notas:{numero}", str(-NOTAS_MAX), "-1")
        _redis("EXPIRE", f"notas:{numero}", str(registro.TTL))
    except Exception as e:
        logger.error(f"Nota: {e}")
        return jsonify({"ok": False, "mensaje": "No se pudo guardar. Probá de nuevo."})
    return jsonify({"ok": True})


RESPUESTAS_MAX = 40


def _respuestas() -> list:
    return _json(_redis("GET", "respuestas_rapidas"), [])


@app.route('/api/respuestas', methods=["GET", "POST"])
def api_respuestas():
    try:
        lista = _respuestas()
        if request.method == "GET":
            return jsonify(lista)
        d = request.get_json(silent=True) or {}
        if d.get("accion") == "borrar":
            i = int(d.get("indice", -1))
            if 0 <= i < len(lista):
                lista.pop(i)
        else:
            texto = str(d.get("texto", "")).strip()[:1500]
            titulo = (str(d.get("titulo", "")).strip() or texto[:40])[:60]
            if not texto:
                return jsonify({"ok": False, "mensaje": "Escribí el texto de la respuesta."})
            if len(lista) >= RESPUESTAS_MAX:
                return jsonify({"ok": False, "mensaje": f"Hay {RESPUESTAS_MAX} guardadas: borrá alguna primero."})
            lista.append({"titulo": titulo, "texto": texto, "por": _quien()})
        _redis("SET", "respuestas_rapidas", json.dumps(lista, ensure_ascii=False))
        return jsonify({"ok": True, "lista": lista})
    except Exception as e:
        logger.error(f"Respuestas rapidas: {e}")
        return jsonify({"ok": False, "mensaje": "No se pudo guardar.", "lista": []})


FAQ_MAX = 200


@app.route('/api/faq', methods=["GET", "POST"])
def api_faq():
    """Respuestas que carga el equipo: el bot las usa cuando el mensaje del cliente
    tiene alguna de las palabras clave (tarda un par de minutos en tomarlas)."""
    try:
        lista = _json(_redis("GET", "faq_equipo"), [])
        if request.method == "GET":
            return jsonify(lista)
        d = request.get_json(silent=True) or {}
        if d.get("accion") == "borrar":
            i = int(d.get("indice", -1))
            if 0 <= i < len(lista):
                quitada = lista.pop(i)
                logger.info(f"Respuesta del equipo borrada por {_quien()}: {quitada.get('pregunta', '')[:60]}")
        else:
            pregunta = str(d.get("pregunta", "")).strip()[:200]
            respuesta = str(d.get("respuesta", "")).strip()[:1000]
            claves = [c.strip()[:60] for c in re.split(r"[,;\n]+", str(d.get("claves", ""))) if len(c.strip()) >= 3][:12]
            barrio = str(d.get("barrio", "")).strip()
            if barrio and barrio not in portales.cargar():
                return jsonify({"ok": False, "mensaje": "Barrio inválido."})
            if not respuesta or not claves:
                return jsonify({"ok": False, "mensaje": "Escribí la respuesta y al menos una palabra clave (de 3 letras o más)."})
            if len(lista) >= FAQ_MAX:
                return jsonify({"ok": False, "mensaje": f"Ya hay {FAQ_MAX} respuestas: borrá alguna primero."})
            i = d.get("indice")
            nueva = {"pregunta": pregunta or claves[0], "claves": claves, "respuesta": respuesta, "barrio": barrio,
                     "por": _quien(), "ts": int(time.time())}
            if isinstance(i, int) and 0 <= i < len(lista):
                lista[i] = nueva             # editar
            else:
                lista.append(nueva)
        _redis("SET", "faq_equipo", json.dumps(lista, ensure_ascii=False))
        return jsonify({"ok": True, "lista": lista, "mensaje": "Guardada. El bot la usa en un par de minutos."})
    except Exception as e:
        logger.error(f"Respuestas del equipo: {e}")
        return jsonify({"ok": False, "mensaje": "No se pudo guardar. Probá de nuevo.", "lista": []})


@app.route('/api/contexto', methods=["POST"])
def api_contexto():
    """Lo que el bot explica cuando un cliente de ese barrio pregunta y no hay
    novedades. Vacio = vuelve al texto de siempre."""
    d = request.get_json(silent=True) or {}
    barrio, texto = str(d.get("barrio", "")), str(d.get("texto", "")).strip()[:700]
    if barrio not in portales.cargar():
        return jsonify({"ok": False, "mensaje": "Barrio inválido."})
    try:
        if texto:
            _redis("SET", f"contexto:{barrio}", json.dumps({"texto": texto, "por": _quien(), "ts": int(time.time())},
                                                          ensure_ascii=False))
        else:
            _redis("DEL", f"contexto:{barrio}")
    except Exception as e:
        logger.error(f"Contexto: {e}")
        return jsonify({"ok": False, "mensaje": "No se pudo guardar."})
    logger.info(f"Contexto de {barrio} cambiado por {_quien()}")
    return jsonify({"ok": True, "mensaje": "Guardado. El bot lo usa en un par de minutos." if texto else
                    "Listo: el bot vuelve al texto de siempre."})


@app.route('/api/barrios')
def api_barrios():
    try:
        return jsonify(barrios())
    except Exception as e:
        logger.error(f"Barrios: {e}")
        return jsonify({"barrios": portales.resumenes(), "otros": {}, "no_entendidas": [], "kpi": {}})


def paneles_completos() -> dict:
    """Todo lo de cada panel de propietarios (lo publica el bot al leerlos; si no, la copia del repo)."""
    base = portales.completos()
    if UPSTASH_URL and UPSTASH_TOKEN:
        try:
            for barrio, raw in zip(list(base), _mget([f"panel:completo:{b}" for b in base]), strict=False):
                d = _json(raw, None) if raw else None
                if d and d.get("portal"):
                    base[barrio] = d
        except Exception as e:
            logger.error(f"Paneles completos: {e}")
    for barrio, d in base.items():
        d["interno"] = interno_de(barrio)
    # Los barrios que no tienen panel de propietarios: lo que se sabe de ellos sale del tablero de Gestion
    try:
        import gestion_roma
        con_panel = {(d.get("interno") or {}).get("id") for d in base.values()}
        for p in gestion_roma.datos().get("PROJS") or []:
            if p.get("id") and p["id"] not in con_panel and p.get("nombre"):
                base[p["nombre"]] = {"portal": None, "crudo": None, "en_vivo": None, "url": "", "ingreso": "",
                                     "sin_panel": True, "interno": interno_de(p["id"])}
    except Exception as e:
        logger.error(f"Barrios sin panel: {e}")
    return {"t": int(time.time()), "paneles": base, "tablero": _tablero_info()}


# Lo que dice el tablero de Gestion (interno) de cada barrio, para compararlo con lo que ve el
# propietario. Sin clientes sensibles ni documentos legales: eso tiene su propia seccion.
_INTERNO_CAMPOS = ("id", "nombre", "localidad", "lotes", "hectareas", "avance_gestion", "avance_obra", "urgente",
                   "entrega", "nota", "resumen", "hitos", "obra", "pendientes", "novedades", "acciones_ceo",
                   "gestion_detalle", "partidas")


def interno_de(barrio: str) -> dict:
    try:
        import gestion_roma
        f = gestion_roma.ficha_equipo(barrio)
        if not f:
            return {}
        sale = {k: f.get(k) for k in _INTERNO_CAMPOS}
        d = gestion_roma.datos()
        meta = (d.get("PROJECT_META") or {}).get(f["id"]) or {}
        proj = next((p for p in d.get("PROJS") or [] if p.get("id") == f["id"]), {})
        sale["masterplan"] = ((meta.get("masterplan") or proj.get("masterplan") or {}).get("url")) or ""
        sale["carpetas"] = [{"nombre": x.get("nombre"), "url": x.get("url")} for x in f.get("documentos") or []
                            if isinstance(x, dict) and x.get("url")]
        leg = f.get("legales") or {}
        sale["docs_legales"] = [{k: x.get(k) for k in ("nombre", "tipo", "descripcion", "link")}
                                for x in leg.get("docsPrincipales") or [] if isinstance(x, dict)]
        sale["novedades_fecha"] = d.get("NOVEDADES_FECHA") or ""
        return sale
    except Exception as e:
        logger.error(f"Tablero de Gestion para {barrio}: {e}")
        return {}


def _tablero_info() -> dict:
    try:
        import gestion_roma
        return gestion_roma.info_fuente()
    except Exception:
        return {}


@app.route('/api/paneles')
def api_paneles():
    return jsonify(paneles_completos())


_ANOTADA = re.compile(r"^\[([^\]-]+(?:-[^\]-]+)*)-([A-Z_]+)\]\s+(.*?)\s+\((.*?), lote (.*?), mz (.*?)\)\s+(\S*)\s+→\s+(.*)$", re.S)


def obtener_anotadas() -> list:
    """Lo que el bot dejo anotado para el equipo (las mas nuevas primero)."""
    if not (UPSTASH_URL and UPSTASH_TOKEN):
        return []
    try:
        crudas = _redis("LRANGE", "derivaciones", "-300", "-1") or []
        hechas = set(_redis("SMEMBERS", "derivaciones_ok") or [])
    except Exception as e:
        logger.error(f"Anotadas: {e}")
        return []
    salida = []
    for linea in reversed(crudas):
        m = _ANOTADA.match(linea or "")
        if not m:
            continue
        tid, cat, quien, proyecto, lote, mz, numero, texto = m.groups()
        barrio = (portales_nombre(proyecto) if proyecto != "?" else "") or ("" if proyecto == "?" else proyecto)
        salida.append({"id": tid, "cat": cat.lower(), "quien": quien,
                       "barrio": f"{barrio} · lote {lote} mz {mz}" if lote != "?" else (barrio or "sin verificar"),
                       "numero": numero, "texto": texto, "ok": tid in hechas})
    return salida


def portales_nombre(proyecto: str) -> str:
    try:
        import clientes
        return clientes.panel_nombre(proyecto) or ""
    except Exception:
        return ""


def estado_bot() -> dict:
    """Salud del bot en palabras: si responde, si WhatsApp acepta los envios y si hubo errores."""
    t0 = time.time()
    d, problemas, avisos = {}, [], []
    try:
        r = requests.get(f"{BOT_URL}/salud/detalle", timeout=75)   # si Render dormia, tarda ~1 minuto
        d = r.json() if r.status_code == 200 else {}
        if r.status_code != 200:
            problemas.append(f"El bot respondió con un error ({r.status_code}).")
    except Exception:
        problemas.append("El bot no responde. Puede estar caído o reiniciándose: si sigue así en 5 minutos, revisá Render.")
    ms = int(1000 * (time.time() - t0))
    guardado = {}
    if UPSTASH_URL and UPSTASH_TOKEN:
        try:
            guardado = json.loads(_redis("GET", "salud:bot") or "{}")
        except Exception:
            pass
    ahora = int(time.time())
    wa = d.get("whatsapp")
    if wa == "limitado":
        avisos.append("Meta está limitando las consultas del bot por un rato (error 429). Es pasajero: si sigue "
                      "así más de una hora, revisalo en Meta.")
    elif wa and wa != "ok":
        problemas.append("WhatsApp no acepta al bot (" + str(wa) + "). Suele ser el token vencido: hay que renovarlo en Meta.")
    if d.get("base") and d.get("base") != "ok":
        problemas.append("La base de datos no responde: el bot contesta, pero no guarda las charlas.")
    err = guardado.get("ult_error") or {}
    if err.get("t", 0) > ahora - 3600:
        problemas.append("En la última hora falló el envío de mensajes por WhatsApp: " + str(err.get("x", ""))[:140])
    elif err.get("t", 0) > ahora - 86400:
        avisos.append("Hoy falló algún envío por WhatsApp: " + str(err.get("x", ""))[:140])
    eb = guardado.get("ult_error_bot") or {}
    if eb.get("t", 0) > ahora - 86400:
        avisos.append("El bot tuvo un error interno al responder (el cliente igual recibió respuesta o queda en la cola): "
                      + str(eb.get("x", ""))[:120])
    if d.get("calidad") in ("YELLOW", "RED"):
        (problemas if d["calidad"] == "RED" else avisos).append(
            "Meta bajó la calidad del número (" + ("roja" if d["calidad"] == "RED" else "amarilla") +
            "): muchos bloqueos o reportes. Conviene frenar las difusiones.")
    errores = []
    if UPSTASH_URL and UPSTASH_TOKEN:
        try:   # lo que el bot escribio como error en su log (lo guarda el propio bot, sin telefonos completos)
            errores = [e for e in (_json(x, {}) for x in (_redis("LRANGE", "salud:errores", "0", "29") or []))
                       if e.get("t", 0) > ahora - 7 * 86400][:20]
        except Exception:
            pass
    atr = d.get("ult_atraso") or guardado.get("ult_atraso") or {}
    if atr.get("t", 0) > ahora - 86400 and d.get("despertador") != "qstash":
        avisos.append(f"Hoy una respuesta salió con {atr.get('min', 0)} minutos de atraso: el servidor gratuito duerme "
                      "el bot y nadie lo despertó a tiempo. Se soluciona activando QStash (Upstash) o pasando el "
                      "bot a un plan pago de Render.")
    ult = max(d.get("ult_recibido") or 0, guardado.get("ult_recibido") or 0)
    if ult and ahora - ult > 2 * 86400:
        avisos.append("Hace más de 2 días que no llega ningún mensaje: revisá que el número siga conectado al bot.")
    return {"color": "rojo" if problemas else "amarillo" if avisos else "verde", "problemas": problemas, "avisos": avisos,
            "ms": ms, "numero": d.get("numero"), "ult_recibido": ult or None,
            "ult_enviado": max(d.get("ult_enviado") or 0, guardado.get("ult_enviado") or 0) or None,
            "arranque": d.get("arranque"), "recibidos": d.get("recibidos"), "enviados": d.get("enviados"),
            "errores": errores, "despertador": d.get("despertador"), "cola_pendientes": d.get("cola_pendientes"),
            "cola_proxima": d.get("cola_proxima"), "respuesta_inmediata": d.get("respuesta_inmediata")}


@app.route('/api/salud')
def api_salud():
    return jsonify(estado_bot())


@app.route('/api/anotadas', methods=["GET", "POST"])
def api_anotadas():
    if request.method == "POST":
        tid = str((request.get_json(silent=True) or {}).get("id") or "")[:40]
        if tid:
            _redis("SADD", "derivaciones_ok", tid)
        return jsonify({"ok": bool(tid)})
    return jsonify(obtener_anotadas())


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


LIMPIEZA_PRUEBAS = "limpieza:pruebas-2026-11-18"


def limpiar_pruebas_una_vez() -> int:
    """Borra UNA sola vez todo lo de las pruebas (charlas, registro, semaforo...). Desde
    el lanzamiento el registro es permanente: el panel ya no tiene boton para borrar."""
    if not (UPSTASH_URL and UPSTASH_TOKEN):
        return 0
    try:
        if _redis("SET", LIMPIEZA_PRUEBAS, str(int(time.time())), "NX") is None:
            return 0                       # ya se hizo antes
        n = borrar_memoria()
        _reiniciar_bot()
        logger.warning(f"Limpieza de pruebas antes del lanzamiento: {n} registros borrados")
        return n
    except Exception as e:
        logger.error(f"No se pudo hacer la limpieza de pruebas: {e}")
        try:
            _redis("DEL", LIMPIEZA_PRUEBAS)   # que lo reintente en el proximo arranque
        except Exception:
            pass
        return 0


def _protegido(fn, defecto):
    try:
        return fn()
    except Exception as e:
        logger.error(f"Envios: {e}")
        return defecto


@app.route('/api/envios/estado')
def api_envios_estado():
    return jsonify(_protegido(estado_whatsapp, {"ok": False, "error": "No se pudo consultar a WhatsApp."}))


@app.route('/api/plantillas')
def api_plantillas():
    return jsonify(_protegido(lista_plantillas, {"ok": False, "plantillas": [], "error": "No se pudieron traer."}))


@app.route('/api/destinatarios')
def api_destinatarios():
    return jsonify(_protegido(destinatarios_por_barrio, {"barrios": [], "bajas": 0}))


@app.route('/api/difusiones')
def api_difusiones():
    return jsonify(_protegido(envios.listar_difusiones, []))


def _valores(datos: dict) -> list:
    return [str(v).strip()[:300] for v in (datos.get("valores") or [])][:10]


@app.route('/api/plantilla', methods=["POST"])
def api_plantilla():
    d = request.get_json(silent=True) or {}
    try:
        ok, msg = mandar_plantilla(str(d.get("numero", "")), str(d.get("nombre", "")),
                                   str(d.get("idioma") or "es_AR"), _valores(d), str(d.get("texto", "")),
                                   bool(d.get("pausar")), _quien())
    except Exception as e:
        logger.error(f"No se pudo mandar la plantilla: {e}")
        ok, msg = False, "No se pudo enviar. Probá de nuevo en un rato."
    return jsonify({"ok": ok, "mensaje": msg})


@app.route('/api/difusion', methods=["POST"])
def api_difusion():
    """Dos pasos: primero 'probar' (cuenta destinatarios), despues se confirma
    escribiendo esa cantidad. Asi nadie la manda por error."""
    d = request.get_json(silent=True) or {}
    barrios = [str(b) for b in d.get("barrios") or []]
    nombre, idioma, valores = str(d.get("nombre", "")), str(d.get("idioma") or "es_AR"), _valores(d)
    if not nombre:
        return jsonify({"ok": False, "mensaje": "Elegí una plantilla."})
    if any(not v for v in valores):
        return jsonify({"ok": False, "mensaje": "Completá todos los datos de la plantilla."})
    try:
        lista, de_baja, invalidos = armar_destinatarios(barrios, str(d.get("numeros", "")))
    except Exception as e:
        logger.error(f"No se pudieron armar los destinatarios: {e}")
        return jsonify({"ok": False, "mensaje": "No se pudo leer la lista de clientes. Probá de nuevo."})
    if not lista:
        return jsonify({"ok": False, "mensaje": "No hay a quién mandarle: elegí un barrio o pegá números.",
                        "de_baja": de_baja, "invalidos": invalidos})
    resumen = {"total": len(lista), "de_baja": de_baja, "invalidos": invalidos[:20],
               "dias": -(-len(lista) // max(envios.MAX_DIA, 1))}
    if d.get("probar"):
        return jsonify({"ok": True, "probar": True, **resumen})
    if str(d.get("confirmar", "")).strip() != str(len(lista)):
        return jsonify({"ok": False, "mensaje": f"Para confirmar escribí {len(lista)} (la cantidad de destinatarios).",
                        **resumen})
    try:
        res = envios.crear_difusion(nombre, idioma, valores, lista, barrios, _quien())
    except Exception as e:
        logger.error(f"No se pudo crear la difusion: {e}")
        return jsonify({"ok": False, "mensaje": "No se pudo guardar la difusión. Probá de nuevo."})
    if not res.get("ok"):
        return jsonify(res)
    _despertar_difusion()
    logger.warning(f"Difusion {res['id']} creada por {_quien()}: {res['total']} destinatarios, plantilla {nombre}")
    return jsonify({"ok": True, "mensaje": f"Listo: {res['total']} avisos en camino. El bot los manda de a uno.",
                    **resumen})


@app.route('/api/difusion/estado', methods=["POST"])
def api_difusion_estado():
    d = request.get_json(silent=True) or {}
    did, accion = str(d.get("id", "")), str(d.get("accion", ""))
    estado = {"pausar": "pausada", "reanudar": "en_curso", "cancelar": "cancelada"}.get(accion)
    if not re.fullmatch(r"[0-9a-f]{14,24}", did) or not estado:
        return jsonify({"ok": False, "mensaje": "Pedido inválido."})
    motivo = f"La pausó {_quien()}." if accion == "pausar" else ""
    if not _protegido(lambda: envios.cambiar_estado(did, estado, motivo), False):
        return jsonify({"ok": False, "mensaje": "Esa difusión ya terminó o fue cancelada."})
    if estado == "en_curso":
        _redis("DEL", f"dif:{did}:error")
        _despertar_difusion()
    return jsonify({"ok": True})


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


_FOTOS_DRIVE = {}   # id -> (bytes, tipo): cache chica en memoria


@app.route('/obra-drive/<fid>')
def foto_obra_drive(fid):
    """Fotos de obra que estan en Drive (compartidas con el link): el panel las trae por aca."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{20,80}", fid or ""):
        return Response("", 404)
    if fid not in _FOTOS_DRIVE:
        try:
            r = requests.get("https://drive.google.com/uc", params={"export": "download", "id": fid}, timeout=20)
            tipo = r.headers.get("Content-Type", "")
            if r.status_code != 200 or not tipo.startswith("image/"):
                return Response("", 404)
            if len(_FOTOS_DRIVE) > 60:
                _FOTOS_DRIVE.clear()
            _FOTOS_DRIVE[fid] = (r.content, tipo)
        except Exception as e:
            logger.error(f"Foto de Drive {fid}: {e}")
            return Response("", 404)
    datos, tipo = _FOTOS_DRIVE[fid]
    return Response(datos, 200, {"Content-Type": tipo, "Cache-Control": "private, max-age=86400"})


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


def _buscar_por_dni(dni: str, barrios: list):
    """(filas, error). Solo con el DNI: el padron da el titular, su barrio y su lote.
    Si en el chat nombro un barrio, se toman los lotes de ese barrio (si tiene)."""
    filas = clientes.buscar_por_dni(dni)
    if not filas:
        return None, "Ese DNI no figura entre los titulares. Revisalo: tiene que ser el del titular que figura en el boleto."
    if barrios:
        filas = [f for f in filas if f.get("Proyecto") in barrios] or filas
    if not clientes.misma_persona(filas):
        return None, ("Ese DNI figura con más de un titular. Volvé a WhatsApp y contanos, así lo revisa el equipo.")
    return [{k: f.get(k, "") for k in _CAMPOS_TITULAR} for f in filas], None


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
<p class="sub">Es un paso de seguridad para pasarte información de tu lote por WhatsApp. Solo te pedimos el DNI.</p>
__ERROR__
<form method="post">
  <label for="dni">DNI del titular del lote <span class="ayuda">El que figura en el boleto. También sirve el CUIT.</span></label>
  <input type="tel" id="dni" name="dni" inputmode="numeric" required autofocus>
  <button type="submit">Confirmar</button>
  <p class="nota">Con tu DNI buscamos tu barrio y tu lote entre los titulares. El DNI no se guarda. Ley 25.326 de Protección de Datos Personales.</p>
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
        return _pagina(VERIF_FORM.replace("__ERROR__", ""))

    if datos.get("intentos", 0) >= VERIF_MAX_INTENTOS or _cuantos(f"vip:{_ip()}") >= VERIF_MAX_POR_IP:
        return _pagina(VERIF_BLOQUEADO, 429)
    escrito = request.form.get("dni") or ""
    dni = clientes.extraer_dni(escrito) or re.sub(r"\D", "", escrito).lstrip("0")   # acepta puntos, guiones o el CUIT

    def error(msg):
        _contar(f"vip:{_ip()}", 3600)
        datos["intentos"] = datos.get("intentos", 0) + 1
        _redis("SET", f"vweb:{token}", json.dumps(datos), "KEEPTTL")
        if datos["intentos"] >= VERIF_MAX_INTENTOS:
            return _pagina(VERIF_BLOQUEADO, 429)
        cuerpo = VERIF_FORM.replace("__ERROR__", f'<div class="error">{_esc(msg)}</div>')
        return _pagina(cuerpo, 400)

    if not 6 <= len(dni) <= 9:
        return error("Revisá el DNI: tiene que tener entre 7 y 8 números.")
    filas, msg = _buscar_por_dni(dni, datos.get("barrios") or [])
    if msg:
        return error(msg)
    numero = datos["numero"]
    nombre = f"{filas[0].get('Nombre', '')} {filas[0].get('Apellido', '')}".strip()
    resultado = {"filas": filas, "nombre": nombre, "coincide": True, "extra": bool(datos.get("extra"))}
    _redis("SET", f"vok:{numero}", json.dumps(resultado, ensure_ascii=False), "EX", "3600")
    _redis("DEL", f"vweb:{token}")
    logger.info(f"Verificacion web completa para {numero} ({filas[0].get('Proyecto')})")
    threading.Thread(target=_avisar_bot, args=(numero,), daemon=True).start()
    return _pagina(VERIF_LISTO)


def selftest():
    global UPSTASH_URL, UPSTASH_TOKEN, ADMIN_USER, ADMIN_PASSWORD, WHATSAPP_TOKEN, WHATSAPP_PHONE_ID, _redis
    import base64
    base, enviados, listas = {}, [], {}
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
            if "NX" in c[3:] and c[1] in base:
                return None
            base[c[1]] = c[2]
            return "OK"
        if op == "DEL":
            return sum(int(base.pop(k, None) is not None or listas.pop(k, None) is not None) for k in c[1:])
        if op == "INCR":
            base[c[1]] = str(int(base.get(c[1], 0)) + 1)
            return int(base[c[1]])
        if op == "EXPIRE":
            return 1
        if op == "RPUSH":
            listas.setdefault(c[1], []).extend(c[2:])
            return len(listas[c[1]])
        if op == "LTRIM":
            return "OK"
        if op == "LRANGE":
            return listas.get(c[1], [])[int(c[2]):] if c[1] in listas else []
        if op == "LPOP":
            return listas.get(c[1], []).pop(0) if listas.get(c[1]) else None
        if op == "SADD":
            conj = listas.setdefault(c[1], [])
            conj.extend(x for x in c[2:] if x not in conj)
            return 1
        if op == "SMEMBERS":
            return list(listas.get(c[1], []))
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
        listas["derivaciones"] = ["[ABC123456-CONSULTA] Perez Juan (CAMPO MADERO - IBARLUCEA, lote 45, mz G) 5493410000011 → hay escuelas cerca?",
                                  "[XYZ654321-REUNION] sin identificar (?, lote ?, mz ?) 5493410000099 → quiero una reunion"]
        an = c.get("/api/anotadas", headers=auth).get_json()
        assert len(an) == 2 and an[0]["cat"] == "reunion" and an[1]["barrio"].startswith("Campo Madero"), an
        assert c.post("/api/anotadas", json={"id": "ABC123456"}, headers=dict(auth, **{"X-Panel": "1"})).get_json()["ok"]
        assert [a["ok"] for a in c.get("/api/anotadas", headers=auth).get_json()] == [False, True]
        orig_get = requests.get
        try:
            requests.get = lambda *a, **k: (_ for _ in ()).throw(requests.ConnectionError("caido"))
            sal = c.get("/api/salud", headers=auth).get_json()
            assert sal["color"] == "rojo" and "no responde" in sal["problemas"][0], sal

            class _R:
                status_code = 200
                def json(self):
                    return {"whatsapp": "error 401", "base": "ok", "ult_recibido": int(time.time())}
            requests.get = lambda *a, **k: _R()
            sal = c.get("/api/salud", headers=auth).get_json()
            assert sal["color"] == "rojo" and "token" in sal["problemas"][0], sal
            _R.json = lambda self: {"whatsapp": "ok", "base": "ok", "ult_recibido": int(time.time())}
            assert c.get("/api/salud", headers=auth).get_json()["color"] == "verde"
            falso_redis("RPUSH", "salud:errores", json.dumps({"t": int(time.time()), "x": "Redis GET fallo"}),
                        json.dumps({"t": int(time.time()) - 9 * 86400, "x": "viejo"}))
            assert [e["x"] for e in c.get("/api/salud", headers=auth).get_json()["errores"]] == ["Redis GET fallo"]
            _R.json = lambda self: {"whatsapp": "limitado", "base": "ok", "ult_recibido": int(time.time()),
                                    "despertador": "propio", "cola_pendientes": 2,
                                    "ult_atraso": {"t": int(time.time()), "min": 95}}
            sal = c.get("/api/salud", headers=auth).get_json()
            assert sal["color"] == "amarillo" and not sal["problemas"], sal                 # 429: pasajero
            assert any("95 minutos de atraso" in a for a in sal["avisos"]) and sal["cola_pendientes"] == 2, sal
        finally:
            requests.get = orig_get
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
            r = mandar("44.444.444", nombre="", fotos=False)                          # solo el DNI alcanza
            assert "boleto" not in c.get("/verificar/" + "t" * 32).get_data(as_text=True)
            assert r.status_code == 200 and "ya confirmamos tus datos" in r.get_data(as_text=True)
            res = json.loads(base["vok:5493413333333"])
            assert res["coincide"] and res["filas"][0]["Lote"] == "9" and res["nombre"] == "Mariano Martinez"
            assert "44444444" not in base["vok:5493413333333"] and "Email" not in res["filas"][0]   # sin DNI ni datos de mas
            assert "vweb:" + tk not in base                                            # el link se usa una vez
            time.sleep(0.2)
            assert any(u.startswith(BOT_URL + "/panel/verificado/") for u, _ in enviados)   # avisa al bot
            assert mandar("44444444").status_code == 404
            base["vweb:" + tk] = json.dumps({"numero": "5493413333334"})              # tambien con el CUIT
            assert mandar("20-44444444-3", fotos=False).status_code == 200
            base["vweb:" + tk] = json.dumps({"numero": "5493413333333"})
            for _ in range(VERIF_MAX_INTENTOS - 1):
                mandar("11111111")
            assert mandar("11111111").status_code == 429                               # demasiados intentos
        finally:
            clientes._padron = orig_padron
        # --- envios: plantillas y difusion (sin token aca: todo por el bot) ---
        h = dict(auth, **{"X-Panel": "1"})
        WHATSAPP_TOKEN = ""
        respuestas = {"/panel/plantillas/": {"ok": True, "error": "", "plantillas": [
                          {"nombre": "aviso_obra", "idioma": "es_AR", "categoria": "UTILITY",
                           "texto": "Hola {{1}}, hay novedades de {{2}} en el panel.", "variables": 2}]},
                      "/panel/estado/": {"ok": True, "calidad": "GREEN", "limite": "TIER_250", "envios_hoy": 3,
                                         "tope_dia": 200, "numero": "+54 341", "nombre": "Grupo Roma"},
                      "/panel/plantilla/": {"ok": True, "mensaje": ""}, "/panel/difusion/": {"ok": True}}
        pedidos = []

        class _R2:
            def __init__(self, d):
                self.d = d

            def json(self):
                return self.d

        def al_bot(url, **kw):
            ruta = url[len(BOT_URL):]
            pedidos.append((ruta, json.loads(base.get("panel:" + ruta.rsplit("/", 1)[-1]) or "{}")))
            return _R2(next(v for k, v in respuestas.items() if ruta.startswith(k)))
        orig_get = requests.get
        requests.post, requests.get = al_bot, al_bot
        try:
            assert c.get("/api/plantillas", headers=auth).get_json()["plantillas"][0]["variables"] == 2
            est = c.get("/api/envios/estado", headers=auth).get_json()
            assert est["calidad"] == "GREEN" and est["tope_dia"] == 200
            # sin el encabezado del panel no se puede mandar nada
            assert c.post("/api/plantilla", json={}, headers=auth).status_code == 403
            assert c.post("/api/difusion", json={}, headers=auth).status_code == 403
            # una plantilla a un cliente: numero de 10 cifras -> se le agrega 549
            r = c.post("/api/plantilla", headers=h, json={
                "numero": "341 222-2222", "nombre": "aviso_obra", "idioma": "es_AR", "valores": ["Juan", "CEPE"],
                "texto": "Hola {{1}}, hay novedades de {{2}} en el panel.", "pausar": True}).get_json()
            assert r["ok"], r
            ruta, ped = pedidos[-1]
            assert ruta.startswith("/panel/plantilla/") and ped["numero"] == "5493412222222"
            assert ped["valores"] == ["Juan", "CEPE"] and "pausa:5493412222222" in base
            eq = json.loads(base["equipo:5493412222222"])[-1]
            assert eq["texto"] == "Hola Juan, hay novedades de CEPE en el panel." and "plantilla" in eq["quien"]
            r = c.post("/api/plantilla", headers=h, json={"numero": "5493412222222", "nombre": "aviso_obra",
                                                          "valores": ["", "x"]}).get_json()
            assert not r["ok"] and "Completá" in r["mensaje"]                      # dato vacio
            assert not c.post("/api/plantilla", headers=h, json={"numero": "12", "nombre": "x"}).get_json()["ok"]
            base["optout:5493415555555"] = "1"
            n_antes = len(pedidos)
            r = c.post("/api/plantilla", headers=h, json={"numero": "5493415555555", "nombre": "aviso_obra"}).get_json()
            assert not r["ok"] and "baja" in r["mensaje"] and len(pedidos) == n_antes   # pidio la baja
            # difusion: clientes verificados agrupados por barrio, sin los de baja
            cepe = {"Nombre": "Ana", "Proyecto": "COMUNIDAD EVOLUTIVA - PUEBLO ESTHER"}
            base["verificado:5493416666666"] = json.dumps({"cliente": cepe, "mis_lotes": [cepe]})
            base["verificado:5493417777777"] = json.dumps({"cliente": {"Nombre": "Luis", "Proyecto": "ORIGENES - SOLDINI"},
                                                           "mis_lotes": [{"Proyecto": "COMUNIDAD EVOLUTIVA - PUEBLO ESTHER"}]})
            base["verificado:5493415555555"] = json.dumps({"cliente": cepe})
            base["verificado:roto"] = "x"
            dest = c.get("/api/destinatarios", headers=auth).get_json()
            assert dest["barrios"] == [{"barrio": "CEPE", "cantidad": 2}, {"barrio": "Orígenes", "cantidad": 1}], dest
            assert dest["bajas"] == 1
            dif = {"nombre": "aviso_obra", "idioma": "es_AR", "valores": ["{nombre}", "{barrio}"], "barrios": ["CEPE"],
                   "numeros": "3413334444\n5493416666666\nabc"}
            r = c.post("/api/difusion", headers=h, json=dict(dif, probar=True)).get_json()
            assert r["ok"] and r["total"] == 3 and r["de_baja"] == 1 and r["invalidos"] == ["abc"], r
            assert not listas.get("difusiones")                                     # probar no manda nada
            r = c.post("/api/difusion", headers=h, json=dict(dif, confirmar="2")).get_json()
            assert not r["ok"] and "escribí 3" in r["mensaje"] and not listas.get("difusiones")
            r = c.post("/api/difusion", headers=h, json=dict(dif, confirmar="3")).get_json()
            assert r["ok"], r
            did = listas["difusiones"][-1]
            cola = [json.loads(x) for x in listas[f"dif:{did}:cola"]]
            assert {x["numero"] for x in cola} == {"5493416666666", "5493417777777", "5493413334444"}
            assert next(x for x in cola if x["numero"] == "5493417777777")["barrio"] == "CEPE"
            time.sleep(0.2)
            assert any(r.startswith("/panel/difusion/") and p == {"accion": "difusion"} for r, p in pedidos)
            lista_dif = c.get("/api/difusiones", headers=auth).get_json()
            assert lista_dif[0]["id"] == did and lista_dif[0]["total"] == 3 and lista_dif[0]["estado"] == "en_curso"
            # pausar, seguir y cancelar
            assert c.post("/api/difusion/estado", headers=h, json={"id": did, "accion": "pausar"}).get_json()["ok"]
            assert json.loads(base[f"dif:{did}"])["estado"] == "pausada"
            assert c.post("/api/difusion/estado", headers=h, json={"id": did, "accion": "reanudar"}).get_json()["ok"]
            assert c.post("/api/difusion/estado", headers=h, json={"id": did, "accion": "cancelar"}).get_json()["ok"]
            assert f"dif:{did}:cola" not in listas or not listas[f"dif:{did}:cola"]
            assert not c.post("/api/difusion/estado", headers=h, json={"id": did, "accion": "reanudar"}).get_json()["ok"]
            assert not c.post("/api/difusion/estado", headers=h, json={"id": "../x", "accion": "pausar"}).get_json()["ok"]
            r = c.post("/api/difusion", headers=h, json=dict(dif, barrios=[], numeros="")).get_json()
            assert not r["ok"]                                                       # nadie elegido
            # el bot no responde: el panel avisa sin romperse
            requests.post = requests.get = lambda url, **kw: (_ for _ in ()).throw(TimeoutError("dormido"))
            assert not c.get("/api/plantillas", headers=auth).get_json()["ok"]
            r = c.post("/api/plantilla", headers=h, json={"numero": "5493416666666", "nombre": "aviso_obra",
                                                          "valores": ["a", "b"]}).get_json()
            assert not r["ok"] and "bot no respondió" in r["mensaje"]
            assert "Envíos" in c.get("/", headers=auth).get_data(as_text=True)
        finally:
            requests.get = orig_get
        # --- semaforo, historial completo, delegacion y barrios ---
        registro.configurar(lambda *c: _redis(*c))
        t0 = time.time()
        cli = {"Nombre": "Ana", "Apellido": "Paz", "Proyecto": "COMUNIDAD EVOLUTIVA - PUEBLO ESTHER", "Lote": "9",
               "Manzana": "C"}
        registro.anotar("5493418880000", "como va la obra?", "Te cuento…", cliente=cli, extra={"barrio": "CEPE"}, ts=t0 - 60,
                        previo=[{"tipo": "cliente", "texto": "hola", "ts": t0 - 120}])
        registro.anotar("5493418880000", "esto es una verguenza", "Te entiendo", cliente=cli, tema="inquietud",
                        extra={"barrio": "CEPE"}, ts=t0 - 30)
        registro.anotar("5493418880001", "gracias!", "¡De nada!", cliente=cli, extra={"barrio": "CEPE"}, ts=t0 - 10)
        registro.anotar("5493418880002", "quiero una reunion", "agenda", tema="humano", extra={"agenda": True}, ts=t0)
        sem = c.get("/api/semaforo", headers=auth).get_json()["clientes"]
        assert [x["numero"] for x in sem][:2] in (["5493418880002", "5493418880000"], ["5493418880000", "5493418880002"])
        assert sem[0]["color"] == "rojo" and sem[-1]["color"] in ("verde", "gris"), sem
        ana = next(x for x in sem if x["numero"] == "5493418880000")
        assert ana["barrio"] == "CEPE" and ana["motivos"] == ["Molesto o con una queja"] and ana["n"] == 2
        hist = c.get("/api/historial/5493418880000", headers=auth).get_json()
        assert [m["texto"] for m in hist][:2] == ["hola", "como va la obra?"]
        assert c.get("/api/historial/abc", headers=auth).get_json() == []
        # delegar: sin el encabezado del panel no; sin nombre no; despues resuelto -> verde
        assert c.post("/api/delegar", json={}, headers=auth).status_code == 403
        r = c.post("/api/delegar", headers=h, json={"numero": "5493418880000", "a": "", "estado": "pendiente"}).get_json()
        assert not r["ok"]
        r = c.post("/api/delegar", headers=h, json={"numero": "5493418880000", "a": "Luz", "nota": "llamarla",
                                                    "estado": "pendiente"}).get_json()
        assert r["ok"], r
        r2 = c.get("/api/semaforo", headers=auth).get_json()
        assert r2["responsables"] == ["Luz"]
        assert next(x for x in r2["clientes"] if x["numero"] == "5493418880000")["deleg"]["a"] == "Luz"
        time.sleep(1.1)
        assert c.post("/api/delegar", headers=h, json={"numero": "5493418880000", "estado": "resuelto"}).get_json()["ok"]
        ana = next(x for x in c.get("/api/semaforo", headers=auth).get_json()["clientes"] if x["numero"] == "5493418880000")
        assert ana["color"] == "verde" and ana["deleg"]["a"] == "Luz", ana
        assert not c.post("/api/delegar", headers=h, json={"numero": "x", "a": "y", "estado": "pendiente"}).get_json()["ok"]
        # barrios: lo ultimo de cada uno + lo que preguntan
        b = c.get("/api/barrios", headers=auth).get_json()
        cepe = next(x for x in b["barrios"] if x["barrio"] == "CEPE")
        assert cepe["charlas"]["clientes"] == 2 and cepe["novedad"]["titulo"] and cepe["fotos"]
        assert b["kpi"]["clientes"] == 3 and b["kpi"]["reunion"] == 1, b["kpi"]
        base["barrios:resumen"] = json.dumps({"t": 1, "barrios": [dict(cepe, nombre="CEPE en vivo", charlas=None)]})
        assert c.get("/api/barrios", headers=auth).get_json()["barrios"][0]["nombre"] == "CEPE en vivo"
        # inicio: numeros, actividad por dia, a quien atender, barrios y temas
        ini = c.get("/api/inicio", headers=auth).get_json()
        assert ini["kpi"]["clientes"] == 3 and len(ini["actividad"]) == 14, ini["kpi"]
        assert ini["actividad"][-1]["clientes"] >= 3 and ini["actividad"][-1]["mensajes"] >= 4, ini["actividad"][-1]
        assert ini["atender"][0]["color"] == "rojo" and "CEPE" in {b["barrio"] for b in ini["barrios"]}, ini["atender"]
        assert {t["tema"] for t in ini["temas"]} >= {"inquietud", "humano"}
        # planilla para Excel: con BOM, separada por ';', sin formulas
        registro.anotar("5493418880003", "=HYPERLINK(1)", None, ts=t0)
        csv = c.get("/api/clientes.csv", headers=auth)
        texto = csv.get_data(as_text=True)
        assert csv.headers["Content-Disposition"].startswith("attachment") and texto.startswith("\ufeff\"Teléfono\";")
        assert "\"54 9 341 888-0000\"" in texto and "\"'=HYPERLINK(1)\"" in texto and texto.count("\r\n") >= 5, texto
        assert c.get("/api/clientes.csv").status_code == 401                      # con usuario y clave
        # usuarios del equipo: cada uno entra con su nombre y lo que hace queda a su nombre
        global EQUIPO
        EQUIPO = _leer_equipo("Luz:clave-de-luz, Max:corta, :sinnombre")
        assert EQUIPO == {"Luz": "clave-de-luz"}                                   # clave corta: no
        luz = {"Authorization": "Basic " + base64.b64encode("Luz:clave-de-luz".encode()).decode()}
        hl = dict(luz, **{"X-Panel": "1"})
        assert c.get("/api/yo", headers=luz).get_json()["nombre"] == "Luz"
        assert c.get("/api/yo", headers={"Authorization": "Basic " + base64.b64encode(b"Luz:otra").decode()}
                     ).status_code == 401
        assert "Luz" in c.get("/api/semaforo", headers=auth).get_json()["responsables"]
        # notas internas
        assert not c.post("/api/nota", headers=hl, json={"numero": "5493418880000", "texto": " "}).get_json()["ok"]
        assert c.post("/api/nota", headers=hl, json={"numero": "5493418880000", "texto": "La llamé"}).get_json()["ok"]
        notas = c.get("/api/notas/5493418880000", headers=auth).get_json()
        assert notas[-1]["x"] == "La llamé" and notas[-1]["por"] == "Luz"
        # respuestas rapidas
        r = c.post("/api/respuestas", headers=hl, json={"accion": "agregar", "texto": "Hola {nombre}, te escribo por"}).get_json()
        assert r["ok"] and r["lista"][0]["titulo"].startswith("Hola") and r["lista"][0]["por"] == "Luz"
        assert c.get("/api/respuestas", headers=auth).get_json()[0]["texto"].endswith("por")
        assert c.post("/api/respuestas", headers=hl, json={"accion": "borrar", "indice": 0}).get_json()["lista"] == []
        assert not c.post("/api/respuestas", headers=hl, json={"accion": "agregar", "texto": ""}).get_json()["ok"]
        # lo que explica el bot cuando no hay novedades, editable por barrio
        assert not c.post("/api/contexto", headers=hl, json={"barrio": "Inventado", "texto": "x"}).get_json()["ok"]
        assert c.post("/api/contexto", headers=hl, json={"barrio": "Campo Madero", "texto": "La EPE pidió una reunión."}
                      ).get_json()["ok"]
        base.pop("barrios:resumen", None)
        cm = next(x for x in c.get("/api/barrios", headers=auth).get_json()["barrios"] if x["barrio"] == "Campo Madero")
        assert cm["contexto"] == "La EPE pidió una reunión." and cm["contexto_por"] == "Luz", cm
        assert c.post("/api/contexto", headers=hl, json={"barrio": "Campo Madero", "texto": ""}).get_json()["ok"]
        cm = next(x for x in c.get("/api/barrios", headers=auth).get_json()["barrios"] if x["barrio"] == "Campo Madero")
        assert "alta tensión" in cm["contexto"]                                    # vuelve al de siempre
        # respuestas del equipo (las usa el bot)
        assert not c.post("/api/faq", headers=hl, json={"respuesta": "x", "claves": "ab"}).get_json()["ok"]   # clave corta
        r = c.post("/api/faq", headers=hl, json={"pregunta": "¿Mascotas?", "claves": "mascota, perros; gatos",
                                                 "respuesta": "Sí, se pueden tener mascotas.", "barrio": "CEPE"}).get_json()
        assert r["ok"] and r["lista"][0]["claves"] == ["mascota", "perros", "gatos"] and r["lista"][0]["por"] == "Luz", r
        assert not c.post("/api/faq", headers=hl, json={"claves": "pileta", "respuesta": "x", "barrio": "Marte"}).get_json()["ok"]
        r = c.post("/api/faq", headers=hl, json={"indice": 0, "pregunta": "¿Mascotas?", "claves": "mascota",
                                                 "respuesta": "Sí, con correa en espacios comunes."}).get_json()
        assert len(r["lista"]) == 1 and r["lista"][0]["respuesta"].startswith("Sí, con correa")             # editar
        assert c.get("/api/faq", headers=auth).get_json()[0]["barrio"] == ""
        assert c.post("/api/faq", headers=hl, json={"accion": "borrar", "indice": 0}).get_json()["lista"] == []
        # delegado hace 3 dias sin resolver: atrasado
        base["deleg:5493418880001"] = json.dumps({"a": "Luz", "estado": "pendiente", "por": "ana", "ts": t0 - 3 * 86400,
                                                  "desde": t0 - 3 * 86400})
        ini = c.get("/api/inicio", headers=luz).get_json()
        assert ini["kpi"]["atrasados"] == 1 and any(x["numero"] == "5493418880001" for x in ini["atender"])
        assert len(ini["horarios"]) == 24 and ini["kpi"]["entendio"] == 100, ini["kpi"]
        EQUIPO = {}
        # el mensaje del equipo queda en el historial completo y cuenta como atendido
        registro.anotar_equipo("5493418880002", "Te llamo hoy", "ana")
        assert c.get("/api/historial/5493418880002", headers=auth).get_json()[-1]["quien"] == "ana"
        assert next(x for x in c.get("/api/semaforo", headers=auth).get_json()["clientes"]
                    if x["numero"] == "5493418880002")["color"] == "verde"
        registro.configurar(None)
        assert "Semáforo" in c.get("/", headers=auth).get_data(as_text=True)

        # --- limpieza unica de las pruebas (sin boton en el panel) ---
        base.update({"mem:5493411111111": "{}", "verificado:5493411111111": "{}", "verificaciones": "[]",
                     "pend:5493419999999": "[]", "media:CEPE|x": "M", "log:5493411111111": "[]",
                     "faq_equipo": "[]", "optout:5493411111111": "1"})
        assert c.post("/api/reiniciar", json={"confirmar": "BORRAR"}, headers=dict(auth, **{"X-Panel": "1"})).status_code in (404, 405)
        requests.post = lambda url, **kw: (enviados.append((url, kw)), _Resp())[1]
        assert limpiar_pruebas_una_vez() > 0
        assert not [k for k in base if k.split(":")[0] in ("hist", "mem", "verificado", "equipo", "media", "log")
                    or k == "verificaciones"], base.keys()
        assert "pend:5493419999999" in base and "faq_equipo" in base and "optout:5493411111111" in base
        assert enviados[-1][0].startswith(BOT_URL + "/panel/reiniciar/")
        base["log:5493411111112"] = "[]"
        assert limpiar_pruebas_una_vez() == 0 and "log:5493411111112" in base       # una sola vez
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
    threading.Thread(target=limpiar_pruebas_una_vez, daemon=True).start()
    port = int(os.environ.get('PORT', '5000'))
    app.run(host='0.0.0.0', port=port, debug=False)
