#!/usr/bin/env python3
"""
Envios por WhatsApp que no son la charla del bot: mensajes con plantilla (para
escribirle a un cliente despues de las 24 h) y difusiones por barrio. Tambien
el estado del numero (calidad, limite diario) y los reintentos ante cortes.

Lo usan el bot (que tiene el token de WhatsApp y manda) y el panel (que arma
las difusiones y muestra el progreso). Todo se guarda en Redis:

    optout:<numero>          pidio no recibir avisos (no vence)
    dif:<id>                 una difusion: plantilla, barrios, estado, contadores
    dif:<id>:cola            numeros que faltan (lista)
    difusiones               ids de las difusiones (lista, las ultimas 50)
    envio:<wamid>            a que difusion pertenece un mensaje (7 dias)
    envio_estado:<wamid>:<s> ya contado ese estado (entregado, leido...)
    envios_dia:<aaaa-mm-dd>  cuantos avisos salieron hoy (tope diario)

Cuidados para no arriesgar el numero (politica de WhatsApp):
- solo se manda con plantillas aprobadas por Meta;
- nunca a quien pidio la baja (y todo aviso de difusion la ofrece);
- tope diario (DIFUSION_MAX_DIA, 200 por defecto, debajo del limite inicial de 250);
- un mensaje cada 1,5 s;
- si la calidad del numero baja de "verde", la difusion se pausa sola.

Uso:
    python envios.py --selftest
"""
import datetime
import json
import logging
import os
import re
import secrets
import sys
import time

import requests

logger = logging.getLogger("chatbot")

API = "https://graph.facebook.com/v20.0"
MAX_DIA = int(os.environ.get("DIFUSION_MAX_DIA", "200"))
PAUSA_ENTRE = 1.5            # segundos entre avisos de una difusion
POR_TANDA = 40               # avisos por vuelta del trabajador
REINTENTOS = (1, 4, 10)      # esperas ante un corte o un "demasiados pedidos"
CACHE = 600                  # el estado del numero y las plantillas se piden cada 10 min
_cfg = {"redis": None, "token": "", "phone_id": "", "waba_id": "", "dormir": time.sleep}
_cache = {}


def configurar(redis=None, token=None, phone_id=None, waba_id=None, dormir=None):
    for k, v in (("redis", redis), ("token", token), ("phone_id", phone_id), ("waba_id", waba_id),
                 ("dormir", dormir)):
        if v is not None:
            _cfg[k] = v
    _cache.clear()


def _r(*cmd):
    if not _cfg["redis"]:
        raise RuntimeError("sin Redis")
    return _cfg["redis"](*cmd)


def _hoy() -> str:
    return datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=-3))).strftime("%Y-%m-%d")


# ------------------------------------------------------------ llamadas a la API

def _llamar(metodo: str, url: str, **kw) -> tuple:
    """(ok, datos, codigo). Reintenta ante cortes de red, 429 y errores 5xx: un
    mensaje no se pierde por un problema momentaneo de Meta o de internet."""
    kw.setdefault("timeout", 20)
    kw.setdefault("headers", {})["Authorization"] = f"Bearer {_cfg['token']}"
    for i, espera in enumerate((0,) + REINTENTOS):
        if espera:
            _cfg["dormir"](espera)
        try:
            r = requests.request(metodo, url, **kw)
        except requests.RequestException as e:
            logger.warning(f"WhatsApp no respondio ({e}); intento {i + 1}")
            continue
        try:
            datos = r.json()
        except ValueError:
            datos = {}
        if r.status_code == 429 or r.status_code >= 500:
            logger.warning(f"WhatsApp respondio {r.status_code}; intento {i + 1}")
            continue
        return r.status_code < 400, datos, r.status_code
    return False, {"error": {"message": "WhatsApp no respondió después de varios intentos"}}, 0


def _error(datos: dict) -> str:
    e = (datos or {}).get("error") or {}
    codigo = e.get("code")
    if codigo == 190:
        return "El token de WhatsApp venció o no es válido: hay que renovarlo en Render (WHATSAPP_TOKEN)."
    if codigo in (131047, 131026):
        return "No se puede: pasaron más de 24 h o el número no tiene WhatsApp. Probá con una plantilla."
    if codigo == 131051:
        return "Ese tipo de mensaje no está permitido."
    if codigo in (132000, 132001, 132005, 132012, 132015, 132016):
        return "La plantilla no coincide con la aprobada (nombre, idioma o cantidad de datos)."
    if codigo in (131048, 131056):
        return "WhatsApp frenó los envíos por demasiados mensajes seguidos. Esperá un rato."
    return e.get("message") or "WhatsApp no aceptó el mensaje."


def texto(numero: str, cuerpo: str) -> tuple:
    """(ok, id_del_mensaje o error)."""
    ok, d, _ = _llamar("POST", f"{API}/{_cfg['phone_id']}/messages",
                       json={"messaging_product": "whatsapp", "to": numero, "text": {"body": cuerpo}})
    return (True, (d.get("messages") or [{}])[0].get("id", "")) if ok else (False, _error(d))


def plantilla(numero: str, nombre: str, idioma: str, valores: list) -> tuple:
    """Manda una plantilla aprobada. `valores` llena {{1}}, {{2}}... del cuerpo."""
    tpl = {"name": nombre, "language": {"code": idioma}}
    if valores:
        tpl["components"] = [{"type": "body", "parameters": [{"type": "text", "text": str(v)[:1000]}
                                                              for v in valores]}]
    ok, d, _ = _llamar("POST", f"{API}/{_cfg['phone_id']}/messages",
                       json={"messaging_product": "whatsapp", "to": numero, "type": "template", "template": tpl})
    return (True, (d.get("messages") or [{}])[0].get("id", "")) if ok else (False, _error(d))


def plantillas() -> dict:
    """{'ok', 'plantillas': [{nombre, idioma, categoria, texto, variables}], 'error'}.
    Solo las aprobadas y sin foto/video en el encabezado (esas no se pueden armar acá)."""
    if "plantillas" in _cache and _cache["plantillas"][0] > time.time():
        return _cache["plantillas"][1]
    if not _cfg["waba_id"]:
        res = {"ok": False, "plantillas": [], "error": "Falta WHATSAPP_WABA_ID en Render (el ID de la cuenta de WhatsApp Business)."}
        return res
    ok, d, _ = _llamar("GET", f"{API}/{_cfg['waba_id']}/message_templates",
                       params={"fields": "name,status,language,category,components", "limit": "200"})
    if not ok:
        return {"ok": False, "plantillas": [], "error": _error(d)}
    lista = []
    for t in d.get("data", []):
        if t.get("status") != "APPROVED":
            continue
        comps = {c.get("type"): c for c in t.get("components", [])}
        enc = comps.get("HEADER") or {}
        if enc and enc.get("format") not in (None, "TEXT") or "{{" in (enc.get("text") or ""):
            continue
        cuerpo = (comps.get("BODY") or {}).get("text", "")
        lista.append({"nombre": t["name"], "idioma": t.get("language", "es"), "categoria": t.get("category", ""),
                      "texto": ((enc.get("text") + "\n") if enc.get("text") else "") + cuerpo,
                      "variables": len(set(re.findall(r"\{\{(\d+)\}\}", cuerpo)))})
    res = {"ok": True, "plantillas": sorted(lista, key=lambda x: x["nombre"]), "error": ""}
    _cache["plantillas"] = (time.time() + CACHE, res)
    return res


def estado_numero(forzar: bool = False) -> dict:
    """Calidad y limite del numero segun Meta. 'calidad': GREEN / YELLOW / RED."""
    if not forzar and "estado" in _cache and _cache["estado"][0] > time.time():
        return _cache["estado"][1]
    ok, d, _ = _llamar("GET", f"{API}/{_cfg['phone_id']}",
                       params={"fields": "display_phone_number,verified_name,quality_rating,messaging_limit_tier,name_status"})
    if ok:
        res = {"ok": True, "numero": d.get("display_phone_number", ""), "nombre": d.get("verified_name", ""),
               "calidad": d.get("quality_rating", "UNKNOWN"), "limite": d.get("messaging_limit_tier", ""),
               "error": ""}
    else:
        res = {"ok": False, "calidad": "UNKNOWN", "error": _error(d)}
    _cache["estado"] = (time.time() + CACHE, res)
    return res


# ------------------------------------------------------------ bajas

def baja(numero: str):
    try:
        _r("SET", f"optout:{numero}", "1")
    except Exception as e:
        logger.error(f"No se pudo guardar la baja de {numero}: {e}")


def alta(numero: str):
    try:
        _r("DEL", f"optout:{numero}")
    except Exception as e:
        logger.error(f"No se pudo quitar la baja de {numero}: {e}")


def bajas() -> set:
    try:
        return {k.split(":", 1)[1] for k in (_r("KEYS", "optout:*") or [])}
    except Exception:
        return set()


# ------------------------------------------------------------ difusiones

def _completar(valores: list, nombre: str, barrio: str) -> list:
    """{nombre} y {barrio} se reemplazan por los de cada cliente."""
    nom = (nombre or "").split()[0].capitalize() if nombre else "¿cómo estás?"
    return [str(v).replace("{nombre}", nom).replace("{barrio}", barrio or "tu barrio") for v in valores]


def crear_difusion(nombre_plantilla: str, idioma: str, valores: list, destinatarios: list,
                   barrios: list, por: str) -> dict:
    """destinatarios: [{"numero", "nombre", "barrio"}]. Saca repetidos y bajas."""
    fuera = bajas()
    vistos, cola = set(), []
    for d in destinatarios:
        n = re.sub(r"\D", "", str(d.get("numero", "")))
        if not re.fullmatch(r"\d{10,15}", n) or n in vistos or n in fuera:
            continue
        vistos.add(n)
        cola.append(json.dumps({"numero": n, "nombre": d.get("nombre", ""), "barrio": d.get("barrio", "")},
                               ensure_ascii=False))
    if not cola:
        return {"ok": False, "mensaje": "No hay destinatarios (o todos pidieron la baja)."}
    did = time.strftime("%Y%m%d%H%M%S") + secrets.token_hex(2)
    meta = {"id": did, "plantilla": nombre_plantilla, "idioma": idioma, "valores": valores, "barrios": barrios,
            "por": por, "creada": time.time(), "estado": "en_curso", "total": len(cola), "motivo": ""}
    _r("SET", f"dif:{did}", json.dumps(meta, ensure_ascii=False))
    for i in range(0, len(cola), 100):
        _r("RPUSH", f"dif:{did}:cola", *cola[i:i + 100])
    _r("RPUSH", "difusiones", did)
    _r("LTRIM", "difusiones", "-50", "-1")
    return {"ok": True, "id": did, "total": len(cola)}


def _meta(did: str):
    try:
        raw = _r("GET", f"dif:{did}")
        return json.loads(raw) if raw else None
    except Exception:
        return None


def cambiar_estado(did: str, estado: str, motivo: str = "") -> bool:
    meta = _meta(did)
    if not meta or estado not in ("en_curso", "pausada", "cancelada", "terminada"):
        return False
    if meta["estado"] in ("cancelada", "terminada"):
        return False
    meta.update(estado=estado, motivo=motivo)
    _r("SET", f"dif:{did}", json.dumps(meta, ensure_ascii=False))
    if estado == "cancelada":
        _r("DEL", f"dif:{did}:cola")
    return True


def listar_difusiones() -> list:
    """Las ultimas difusiones con su progreso (para el panel)."""
    try:
        ids = list(reversed(_r("LRANGE", "difusiones", "-20", "-1") or []))
    except Exception:
        return []
    if not ids:
        return []
    claves = []
    for i in ids:
        claves += [f"dif:{i}", f"dif:{i}:enviados", f"dif:{i}:fallidos", f"dif:{i}:entregados",
                   f"dif:{i}:leidos", f"dif:{i}:error"]
    valores = _r("MGET", *claves) or []
    salida = []
    for k in range(len(ids)):
        m, env, fal, ent, lei, err = valores[k * 6:(k + 1) * 6]
        try:
            meta = json.loads(m) if m else None
        except ValueError:
            meta = None
        if not meta:
            continue
        meta.update(enviados=int(env or 0), fallidos=int(fal or 0), entregados=int(ent or 0),
                    leidos=int(lei or 0), ultimo_error=err or "")
        salida.append(meta)
    return salida


def hay_activas() -> bool:
    return any(d["estado"] == "en_curso" for d in listar_difusiones())


def trabajar(maximo: int = POR_TANDA) -> int:
    """Manda la proxima tanda de las difusiones en curso. Devuelve cuantos mandó."""
    enviados = 0
    for d in reversed(listar_difusiones()):          # la mas vieja primero
        if d["estado"] != "en_curso":
            continue
        cal = estado_numero()
        if cal.get("ok") and cal.get("calidad") in ("YELLOW", "RED"):
            cambiar_estado(d["id"], "pausada", f"La calidad del número bajó a {cal['calidad']}: se pausó para no arriesgarlo.")
            logger.warning(f"Difusion {d['id']} pausada: calidad {cal['calidad']}")
            continue
        if not cal.get("ok") and "token" in cal.get("error", ""):
            cambiar_estado(d["id"], "pausada", cal["error"])
            continue
        fuera = bajas()
        while enviados < maximo:
            if int(_r("GET", f"envios_dia:{_hoy()}") or 0) >= MAX_DIA:
                _r("SET", f"dif:{d['id']}:error", f"Se llegó al tope de {MAX_DIA} avisos por día: sigue mañana.")
                return enviados
            meta = _meta(d["id"])
            if not meta or meta["estado"] != "en_curso":
                break
            raw = _r("LPOP", f"dif:{d['id']}:cola")
            if not raw:
                cambiar_estado(d["id"], "terminada")
                break
            dest = json.loads(raw)
            if dest["numero"] in fuera:
                continue
            ok, res = plantilla(dest["numero"], meta["plantilla"], meta["idioma"],
                                _completar(meta.get("valores", []), dest.get("nombre"), dest.get("barrio")))
            _r("INCR", f"envios_dia:{_hoy()}")
            _r("EXPIRE", f"envios_dia:{_hoy()}", str(3 * 86400))
            enviados += 1
            if ok:
                _r("INCR", f"dif:{d['id']}:enviados")
                if res:
                    _r("SET", f"envio:{res}", d["id"], "EX", str(7 * 86400))
            else:
                _r("INCR", f"dif:{d['id']}:fallidos")
                _r("SET", f"dif:{d['id']}:error", res)
                if "token" in res or "plantilla no coincide" in res or "frenó los envíos" in res:
                    cambiar_estado(d["id"], "pausada", res)
                    break
            _cfg["dormir"](PAUSA_ENTRE)
    return enviados


def registrar_estados(body: dict):
    """Estados de entrega que manda Meta (entregado, leido, fallido) para los avisos
    de una difusion."""
    if not _cfg["redis"]:
        return
    try:
        estados = body["entry"][0]["changes"][0]["value"].get("statuses") or []
    except (KeyError, IndexError, TypeError, AttributeError):
        return
    campo = {"delivered": "entregados", "read": "leidos", "failed": "fallidos"}
    for s in estados:
        wamid, que = str(s.get("id", "")), campo.get(s.get("status"))
        if not wamid or not que:
            continue
        try:
            did = _r("GET", f"envio:{wamid}")
            if not did or not _r("SET", f"envio_estado:{wamid}:{que}", "1", "NX", "EX", str(7 * 86400)):
                continue
            _r("INCR", f"dif:{did}:{que}")
            if que == "leidos" and not _r("GET", f"envio_estado:{wamid}:entregados"):
                _r("SET", f"envio_estado:{wamid}:entregados", "1", "EX", str(7 * 86400))
                _r("INCR", f"dif:{did}:entregados")   # leido sin aviso de entregado
            if que == "fallidos":
                err = ((s.get("errors") or [{}])[0]).get("title") or "No se pudo entregar"
                _r("SET", f"dif:{did}:error", err)
        except Exception as e:
            logger.error(f"No se pudo registrar el estado de {wamid}: {e}")


# ------------------------------------------------------------ selftest

def selftest():
    base, listas = {}, {}

    def falso(*c):
        op, a = c[0], c[1:]
        if op == "GET":
            return base.get(a[0])
        if op == "SET":
            if "NX" in a and a[0] in base:
                return None
            base[a[0]] = a[1]
            return "OK"
        if op == "DEL":
            return sum(int(base.pop(k, None) is not None or listas.pop(k, None) is not None) for k in a)
        if op == "KEYS":
            return [k for k in base if k.startswith(a[0].rstrip("*"))]
        if op == "RPUSH":
            listas.setdefault(a[0], []).extend(a[1:])
            return len(listas[a[0]])
        if op == "LPOP":
            return listas[a[0]].pop(0) if listas.get(a[0]) else None
        if op == "LTRIM":
            return "OK"
        if op == "LRANGE":
            return listas.get(a[0], [])[int(a[1]):]
        if op == "MGET":
            return [base.get(k) for k in a]
        if op == "INCR":
            base[a[0]] = str(int(base.get(a[0], 0)) + 1)
            return int(base[a[0]])
        if op == "EXPIRE":
            return 1
        raise AssertionError(c)

    pedidos, respuestas = [], []

    class R:
        def __init__(self, code, d):
            self.status_code, self.d = code, d

        def json(self):
            return self.d

    def falso_request(metodo, url, **kw):
        pedidos.append((metodo, url, kw))
        r = respuestas.pop(0) if respuestas else R(200, {"messages": [{"id": f"wamid.{len(pedidos)}"}]})
        if isinstance(r, Exception):
            raise r
        return r
    orig = requests.request
    requests.request = falso_request
    esperas = []
    try:
        configurar(redis=falso, token="T", phone_id="P1", waba_id="W1", dormir=esperas.append)
        # reintentos: un corte y un 500, despues sale
        respuestas[:] = [requests.ConnectionError("x"), R(500, {}), R(200, {"messages": [{"id": "wamid.ok"}]})]
        assert texto("5493410000001", "hola") == (True, "wamid.ok") and esperas[:2] == [1, 4]
        assert pedidos[-1][2]["headers"]["Authorization"] == "Bearer T"
        respuestas[:] = [R(401, {"error": {"code": 190, "message": "expired"}})]
        ok, err = texto("5493410000001", "hola")
        assert not ok and "token" in err
        respuestas[:] = [R(400, {"error": {"code": 131047}})]
        assert "24 h" in texto("5493410000001", "x")[1]
        # plantilla con valores
        respuestas[:] = []
        assert plantilla("5493410000001", "novedad_barrio", "es_AR", ["Ana", "CEPE"])[0]
        tpl = pedidos[-1][2]["json"]["template"]
        assert tpl["name"] == "novedad_barrio" and tpl["language"]["code"] == "es_AR"
        assert [p["text"] for p in tpl["components"][0]["parameters"]] == ["Ana", "CEPE"]
        # lista de plantillas: solo aprobadas y sin foto en el encabezado
        respuestas[:] = [R(200, {"data": [
            {"name": "novedad_barrio", "status": "APPROVED", "language": "es_AR", "category": "UTILITY",
             "components": [{"type": "BODY", "text": "Hola {{1}}, novedad de {{2}}: {{3}}"}]},
            {"name": "pendiente", "status": "PENDING", "components": []},
            {"name": "con_foto", "status": "APPROVED", "components": [{"type": "HEADER", "format": "IMAGE"},
                                                                      {"type": "BODY", "text": "x"}]}]})]
        pl = plantillas()
        assert pl["ok"] and [p["nombre"] for p in pl["plantillas"]] == ["novedad_barrio"]
        assert pl["plantillas"][0]["variables"] == 3
        assert plantillas() is pl                                        # cacheado 10 min
        # estado del numero
        respuestas[:] = [R(200, {"display_phone_number": "+54 341", "quality_rating": "GREEN",
                                 "messaging_limit_tier": "TIER_250"})]
        assert estado_numero(forzar=True)["calidad"] == "GREEN"
        # difusion: repetidos y bajas afuera
        baja("5493410000003")
        dest = [{"numero": "5493410000001", "nombre": "ANA PEREZ", "barrio": "CEPE"},
                {"numero": "+54 9 341 000-0001", "nombre": "Ana", "barrio": "CEPE"},
                {"numero": "5493410000002", "nombre": "", "barrio": "Orígenes"},
                {"numero": "5493410000003", "nombre": "Baja", "barrio": "CEPE"},
                {"numero": "123", "nombre": "malo"}]
        r = crear_difusion("novedad_barrio", "es_AR", ["{nombre}", "{barrio}", "Firmamos el convenio."],
                           dest, ["CEPE", "Orígenes"], "ana")
        assert r["ok"] and r["total"] == 2, r
        n_antes = len(pedidos)
        assert trabajar() == 2
        enviados = [p[2]["json"] for p in pedidos[n_antes:] if p[0] == "POST"]
        assert [e["to"] for e in enviados] == ["5493410000001", "5493410000002"]
        assert [x["text"] for x in enviados[0]["template"]["components"][0]["parameters"]] == \
            ["Ana", "CEPE", "Firmamos el convenio."]
        assert enviados[1]["template"]["components"][0]["parameters"][0]["text"] == "¿cómo estás?"
        d = listar_difusiones()[0]
        assert d["estado"] == "terminada" and d["enviados"] == 2 and esperas.count(PAUSA_ENTRE) == 2
        # estados de entrega (Meta puede mandar el mismo dos veces: se cuenta una)
        wamid = base and [k for k in base if k.startswith("envio:")][0].split(":", 1)[1]
        cuerpo = {"entry": [{"changes": [{"value": {"statuses": [{"id": wamid, "status": "delivered"}]}}]}]}
        registrar_estados(cuerpo)
        registrar_estados(cuerpo)
        registrar_estados({"entry": [{"changes": [{"value": {"statuses": [{"id": wamid, "status": "read"}]}}]}]})
        d = listar_difusiones()[0]
        assert d["entregados"] == 1 and d["leidos"] == 1, d
        # calidad amarilla: se pausa sola
        r = crear_difusion("novedad_barrio", "es_AR", [], [{"numero": "5493410000009"}], [], "ana")
        _cache["estado"] = (time.time() + 99, {"ok": True, "calidad": "YELLOW"})
        assert trabajar() == 0
        d = listar_difusiones()[0]
        assert d["estado"] == "pausada" and "YELLOW" in d["motivo"]
        # tope diario
        _cache["estado"] = (time.time() + 99, {"ok": True, "calidad": "GREEN"})
        cambiar_estado(r["id"], "en_curso")
        base[f"envios_dia:{_hoy()}"] = str(MAX_DIA)
        assert trabajar() == 0 and "tope" in listar_difusiones()[0]["ultimo_error"]
        base[f"envios_dia:{_hoy()}"] = "0"
        # plantilla rechazada por Meta: pausa (no sigue fallando con todos)
        r = crear_difusion("mal", "es_AR", [], [{"numero": "5493410000011"}, {"numero": "5493410000012"}], [], "ana")
        cambiar_estado(listar_difusiones()[1]["id"], "cancelada")
        respuestas[:] = [R(400, {"error": {"code": 132001}})]
        assert trabajar() == 1
        d = listar_difusiones()[0]
        assert d["estado"] == "pausada" and d["fallidos"] == 1 and "plantilla" in d["motivo"]
        assert cambiar_estado(d["id"], "cancelada") and f"dif:{d['id']}:cola" not in listas
        assert not cambiar_estado(d["id"], "en_curso")                  # cancelada no vuelve
        alta("5493410000003")
        assert "5493410000003" not in bajas()
    finally:
        requests.request = orig
        configurar(redis=None, dormir=time.sleep)
        _cfg["redis"] = None
    print("envios: OK")


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING)
    if "--selftest" in sys.argv:
        selftest()
    else:
        print(__doc__)
