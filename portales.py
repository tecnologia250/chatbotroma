#!/usr/bin/env python3
"""
Contenido de los portales de propietarios (panel para clientes de cada barrio).

Los portales son la fuente de cara al cliente: porcentajes, textos y respuestas
ya redactados por la empresa para propietarios. Cuando un barrio tiene portal,
el bot usa estos datos en lugar del panel interno.

El panel es la informacion oficial para el cliente: el bot dice lo mismo.
- Con PANEL_CLAVE_BOT configurada (y el agregado "datos para el bot" en el Apps
  Script de cada panel), el bot lee cada panel solo cada 15 minutos
  (portales_sync convierte el formato y aplica portales_ajustes.json).
- Si el panel no responde, o falta la clave, usa la ultima copia guardada en
  portales/<barrio>.json (se actualiza con: python portales_sync.py panel.json cepe).

Uso:
    python portales.py --selftest
"""
import datetime
import json
import logging
import os
import re
import sys
import unicodedata

logger = logging.getLogger("chatbot")

CARPETA = os.path.join(os.path.dirname(__file__), "portales")


def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode("ascii")
    return re.sub(r"\s+", " ", s.lower()).strip()


_cache = {}

# Panel de propietarios de cada barrio (el link que reciben los clientes). Se puede
# cambiar con la variable de entorno indicada.
PANELES = {
    "CEPE": ("PANEL_URL_CEPE", "https://script.google.com/a/macros/somosgruporoma.com/s/"
             "AKfycbw2YwjBp92B7P_PbV-ESov_iDvvyNULG2bo-r6eD3Jr9f1jtJim9Y87cMt1Niqvk_iykQ/exec"),
    "Orígenes": ("PANEL_URL_ORIGENES", "https://script.google.com/a/macros/somosgruporoma.com/s/"
                 "AKfycbyOR3cyu9g2MVfMZo1l1ZIsgpCx3YTn_AjQAEoGDAdE6qDWBfGmlkAlqGtyb9rd9Uj7ig/exec"),
    "El Naranjo 2": ("PANEL_URL_EL_NARANJO_2", "https://script.google.com/a/macros/somosgruporoma.com/s/"
                     "AKfycbyRmaTfBM9HZ9XjVR9SIcWk5f8Amc2e6VRMy9mjr1ftz2IUxfoT7XdGbQY1_NJiDPjB4Q/exec"),
    "Campo Madero": ("PANEL_URL_CAMPO_MADERO", "https://script.google.com/macros/s/"
                     "AKfycbw3yTTmW8Uoc754aCQe0xztaIa-Qzn_MnsCTmLXtI9d3pdYIzYWYByzhaXMhuGipVpz/exec"),
    "El Naranjo 1": ("PANEL_URL_EL_NARANJO_1", ""),
    "CEZA": ("PANEL_URL_CEZA", "https://script.google.com/macros/s/"
             "AKfycbyVYIPA_2UXudgyUQh7hkptHQBdHoA_EhFjcL7uySFfjAHeKF4fdnbtEwZGbvd94DG2ig/exec"),
}
# Paneles sin el agregado "datos para el bot": el bot usa la copia de portales/<barrio>.json,
# que se arma de su planilla con herramientas/planilla_a_portal.py (no se consultan en vivo).
SIN_DATOS_EN_VIVO = {"CEZA"}
# Como entra el propietario a cada panel (los nuevos: numero de lote o DNI).
INGRESO = {"CEZA": "Entrás con tu número de lote o tu DNI."}
INGRESO_DEFECTO = "Entrás con el código de tu lote. Si no lo tenés, avisame y lo dejo anotado para que te lo pasen."
# Codigo para entrar a los paneles que lo piden (CEPE, Origenes, El Naranjo 2, Campo Madero): el
# bot se lo da al propietario ya verificado, nunca a quien no confirmo que es titular. Si el equipo
# carga los codigos de cada lote en datos/codigos_panel.json ({"CEPE": {"K-88": "AB12CD34"}}, la
# clave es manzana-lote) se da el de su lote; si no, la clave del barrio, que abre el mismo panel.
# Las claves se cambian sin tocar el codigo con PANEL_CODIGO_<BARRIO> en Render.
CODIGOS = {
    "CEPE": ("PANEL_CODIGO_CEPE", "DEMO-CEPE"),
    "Orígenes": ("PANEL_CODIGO_ORIGENES", "DEMO-OR"),
    "El Naranjo 2": ("PANEL_CODIGO_EL_NARANJO_2", "DEMO-EN2"),
    "Campo Madero": ("PANEL_CODIGO_CAMPO_MADERO", "DEMO-CM"),
    "El Naranjo 1": ("PANEL_CODIGO_EL_NARANJO_1", ""),
}
_ARCHIVO_CODIGOS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "datos", "codigos_panel.json")
_codigos = {"mtime": None, "datos": {}}


def _clave_lote(manzana, lote) -> str:
    """'K-88' para la manzana K, lote 088 (sin ceros adelante ni espacios)."""
    mz = re.sub(r"\s+", "", _norm(str(manzana or ""))).upper()
    lt = re.sub(r"\s+", "", _norm(str(lote or ""))).upper().lstrip("0") or "0"
    return f"{mz}-{lt}"


def codigos_por_lote() -> dict:
    """{barrio: {"MZ-LOTE": codigo}} de datos/codigos_panel.json ({} si el archivo no esta)."""
    try:
        mtime = os.path.getmtime(_ARCHIVO_CODIGOS)
    except OSError:
        return {}
    if _codigos["mtime"] != mtime:
        try:
            with open(_ARCHIVO_CODIGOS, encoding="utf-8") as f:
                crudo = json.load(f)
            _codigos["datos"] = {b: {_clave_lote(*k.split("-", 1)) if "-" in k else _clave_lote("", k): str(c).strip()
                                     for k, c in (lotes or {}).items() if str(c).strip()}
                                 for b, lotes in (crudo or {}).items() if isinstance(lotes, dict)}
        except Exception as e:
            logger.error(f"No se pudieron leer los codigos del panel: {e}")
            _codigos["datos"] = {}
        _codigos["mtime"] = mtime
    return _codigos["datos"]


def codigo_panel(barrio: str, manzana=None, lote=None) -> str:
    """Codigo para entrar al panel del barrio: el del lote si esta cargado, si no la clave del barrio."""
    if lote not in (None, ""):
        tabla = codigos_por_lote().get(barrio) or {}
        propio = tabla.get(_clave_lote(manzana, lote)) or tabla.get(_clave_lote("", lote))
        if propio:
            return propio
    var, defecto = CODIGOS.get(barrio, ("", ""))
    return ((os.environ.get(var) if var else "") or defecto).strip()
REFRESCO = 15 * 60
_vivo = {"t": 0.0, "hilo": None, "ultimo_ok": {}, "crudo": {}}


def _leer_panel(url: str, clave: str):
    """Datos crudos del panel (el agregado 'datos para el bot' del Apps Script)."""
    import requests
    r = requests.get(url, params={"formato": "json", "clave": clave}, timeout=25)
    r.raise_for_status()
    d = r.json()
    if isinstance(d, str):
        d = json.loads(d)
    if isinstance(d, dict) and isinstance(d.get("data"), dict):
        d = d["data"]
    if not isinstance(d, dict) or not d.get("barrio"):
        raise ValueError("el panel no devolvio datos (revisar CLAVE_BOT / CODIGO_BOT en el Apps Script)")
    return d


def refrescar(ahora: float | None = None) -> dict:
    """Trae cada panel configurado y reemplaza su copia en memoria. Devuelve
    {barrio: 'ok' | 'error: ...'}. Sin PANEL_CLAVE_BOT no hace nada."""
    import time
    import portales_sync
    clave = os.environ.get("PANEL_CLAVE_BOT", "")
    resultado = {}
    if not clave:
        return resultado
    base = cargar()
    ajustes = portales_sync.cargar_ajustes()
    for barrio, (var, defecto) in PANELES.items():
        url = os.environ.get(var, defecto)
        if not url or barrio not in base or barrio in SIN_DATOS_EN_VIVO:
            continue
        try:
            crudo = _leer_panel(url, clave)
            nuevo = portales_sync.desde_panel(crudo, _archivo.get(barrio) or base[barrio])
            _vivo["crudo"][barrio] = crudo
            _cache[barrio] = portales_sync.aplicar_ajustes(nuevo, ajustes)
            _vivo["ultimo_ok"][barrio] = ahora or time.time()
            resultado[barrio] = "ok"
        except Exception as e:
            resultado[barrio] = f"error: {e}"
            logger.warning(f"Panel de {barrio} sin respuesta ({e}): sigo con la ultima copia")
    _vivo["t"] = ahora or time.time()
    if any(v == "ok" for v in resultado.values()):
        _avisar()
    return resultado


def _arrancar_refresco():
    """Un hilo que refresca los paneles cada REFRESCO segundos (solo si hay clave)."""
    import threading
    import time
    if _vivo["hilo"] or not os.environ.get("PANEL_CLAVE_BOT") or os.environ.get("CHATBOT_MODO_PRUEBA"):
        return

    def ciclo():
        while True:
            try:
                logger.info(f"Paneles de propietarios: {refrescar()}")
            except Exception as e:
                logger.error(f"Refresco de paneles fallo: {e}")
            time.sleep(REFRESCO)
    _vivo["hilo"] = threading.Thread(target=ciclo, daemon=True, name="paneles")
    _vivo["hilo"].start()


_archivo = {}   # la copia en disco, para las palabras clave y el nombre del barrio


def cargar() -> dict:
    """{nombre del barrio en el panel: datos del portal}."""
    if not _cache:
        for f in sorted(os.listdir(CARPETA)) if os.path.isdir(CARPETA) else []:
            if f.endswith(".json"):
                try:
                    with open(os.path.join(CARPETA, f), encoding="utf-8") as fh:
                        d = json.load(fh)
                    _cache[d["barrio"]] = d
                    _archivo[d["barrio"]] = d
                except Exception as e:
                    logger.error(f"Portal {f} invalido: {e}")
        _arrancar_refresco()
    return _cache


def portal_de(barrio_panel: str):
    return cargar().get(barrio_panel)


_RELLENO = {"que", "el", "la", "los", "las", "de", "del", "mi", "me", "en", "y", "a",
            "un", "una", "es", "lo", "se", "por", "para", "con", "tu", "voy", "tener"}


def _tokens(s: str) -> list:
    return [w for w in re.findall(r"[a-z0-9]+", _norm(s)) if w not in _RELLENO]


SALUDOS = re.compile(r"\bbuen[oa]s?\s+(tardes?|dias?|noches?)\b|\bbuen\s+dia\b|\b(mas|hasta|a\s+la)\s+tarde\b")


def buscar_faq(portal: dict, texto: str, minimo: int = 1):
    """La pregunta frecuente que mejor responde el mensaje, o None.
    Cada clave es un grupo de comienzos de palabra que tienen que estar todos en
    el mensaje ("cuando luz" = "cuando" y "luz" en cualquier orden). Gana la
    pregunta con la clave mas larga que coincida."""
    # "buenas tardes" no es "tardaron": los saludos no cuentan como palabras de la pregunta
    palabras = [w for w in re.findall(r"[a-z0-9]+", SALUDOS.sub(" ", _norm(texto)))
                if w not in ("tarde", "tardes")]   # "llego tarde la boleta" no pregunta por la demora
    mejor, puntaje = None, 0
    for faq in portal.get("faq", []):
        for clave in faq.get("claves", []):
            partes = _norm(clave).split()
            if all(any(w.startswith(p) for w in palabras) for p in partes):
                if len(partes) > puntaje:
                    mejor, puntaje = faq, len(partes)
    return mejor if puntaje >= minimo else None


def ultima_novedad(portal: dict):
    bit = portal.get("bitacora") or []
    return bit[0] if bit else None


# ------------------- fotos de obra -------------------
# Cada portal puede tener "fotos": [{"fecha": "dd/mm/aaaa", "rubro", "texto",
# "archivo": "cepe/xxx.jpg"}] (archivo dentro de portales/fotos/) o, en lugar de
# "archivo", "drive_id" de una imagen de Drive compartida con "cualquiera con el
# link". Para sumar una foto: agregarla arriba en la lista y redesplegar.
CARPETA_FOTOS = os.path.join(CARPETA, "fotos")
DIAS_RECIENTES = 60   # el bot solo manda fotos de hasta 60 dias antes de la mas nueva


def _fecha(f: dict) -> tuple:
    """'24/09/2026' -> (2026, 9, 24); '07/2025' (solo mes, fotos viejas del panel) -> (2025, 7, 1)."""
    try:
        partes = [int(x) for x in f.get("fecha", "").split("/")]
        if len(partes) == 2:
            partes = [1] + partes
        d, m, a = partes
        return (a, m, d)
    except ValueError:
        return (0, 0, 0)


def foto_id(f: dict) -> str:
    return f.get("archivo") or f"drive:{f.get('drive_id', '')}"


def fotos(portal: dict) -> list:
    """Fotos de obra del barrio, de la mas nueva a la mas vieja (a igual fecha,
    en el orden del portal), solo las recientes."""
    fs = [f for f in (portal or {}).get("fotos", []) if f.get("archivo") or f.get("drive_id")]
    fs = sorted(fs, key=_fecha, reverse=True)   # sorted es estable
    if not fs:
        return []
    a, m, d = _fecha(fs[0])
    try:
        tope = datetime.date(a, m, d) - datetime.timedelta(days=DIAS_RECIENTES)
    except ValueError:
        return fs
    return [f for f in fs if _fecha(f) >= (tope.year, tope.month, tope.day)]


def foto_por_id(portal: dict, fid: str):
    return next((f for f in (portal or {}).get("fotos", []) if foto_id(f) == fid), None)


def ruta_foto(f: dict):
    if not f.get("archivo"):
        return None
    ruta = os.path.normpath(os.path.join(CARPETA_FOTOS, f["archivo"]))
    return ruta if ruta.startswith(CARPETA_FOTOS + os.sep) else None


def pendientes_escritura(portal: dict) -> list:
    pasos = (portal.get("escritura") or {}).get("pasos", [])
    return [p["nombre"] for p in pasos
            if p.get("estado") in ("actual", "pendiente", "en_ejecucion") and p["nombre"] != "Escritura"]


def etapa_actual(portal: dict):
    for p in (portal.get("escritura") or {}).get("pasos", []):
        if p.get("estado") == "actual":
            return p
    return None


# ------------------- resumen para el panel del equipo -------------------
# El panel (otro servicio) no tiene los paneles de propietarios en vivo: el bot le
# deja este resumen en Redis ("barrios:resumen") cada vez que refresca.
DIAS_SIN_NOVEDAD = 30
al_actualizar = []   # funciones que reciben el resumen cuando cambian los datos


def _dias(fecha: str, hoy: datetime.date) -> int | None:
    a, m, d = _fecha({"fecha": fecha or ""})
    try:
        return (hoy - datetime.date(a, m, d)).days
    except ValueError:
        return None


def resumen(portal: dict, hoy: datetime.date | None = None) -> dict:
    """Lo ultimo que se sabe de un barrio (con fechas: es para el equipo, no para el cliente)."""
    hoy = hoy or datetime.date.today()
    bit = sorted(portal.get("bitacora") or [], key=_fecha, reverse=True)
    nv = bit[0] if bit else {}
    et = etapa_actual(portal) or {}
    fs = sorted([f for f in portal.get("fotos") or [] if f.get("archivo") or f.get("drive_id")], key=_fecha,
                reverse=True)
    barrio = portal.get("barrio", "")
    var, url = PANELES.get(barrio, ("", ""))
    dias_nv = _dias(nv.get("fecha", ""), hoy) if nv else None
    alertas = []
    if dias_nv is None:
        alertas.append("No tiene ninguna novedad cargada")
    elif dias_nv > DIAS_SIN_NOVEDAD:
        alertas.append(f"Sin novedades hace {dias_nv} días")
    dias_datos = _dias(portal.get("datos_al", ""), hoy)
    if dias_datos is not None and dias_datos > DIAS_SIN_NOVEDAD:
        alertas.append(f"Los datos del panel son de hace {dias_datos} días")
    if not fs:
        alertas.append("Sin fotos de obra")
    elif (_dias(fs[0].get("fecha", ""), hoy) or 0) > DIAS_RECIENTES:
        alertas.append(f"La última foto es de hace {_dias(fs[0].get('fecha', ''), hoy)} días")
    if not (url or os.environ.get(var or "-")):
        alertas.append("No tiene panel de propietarios conectado")
    av = portal.get("avance") or {}
    return {
        "barrio": barrio, "nombre": portal.get("nombre_portal") or barrio, "localidad": portal.get("localidad", ""),
        "datos_al": portal.get("datos_al", ""), "gestion": av.get("gestion"), "obra": av.get("obra"),
        "gestion_texto": av.get("gestion_texto", ""), "obra_texto": av.get("obra_texto", ""),
        "etapa": et.get("nombre", ""), "etapa_detalle": et.get("detalle", ""),
        "novedad": {k: nv.get(k, "") for k in ("fecha", "titulo", "texto")} if nv else None,
        "dias_novedad": dias_nv, "novedades": [{"fecha": b.get("fecha", ""), "titulo": b.get("titulo", "")}
                                               for b in bit[:5]],
        "temas": [{"titulo": t.get("titulo", ""), "estado": t.get("estado", "")} for t in portal.get("temas") or []],
        "fotos": len(fs), "ultima_foto": fs[0].get("fecha", "") if fs else "",
        "en_vivo": _vivo["ultimo_ok"].get(barrio), "alertas": alertas, "contexto": portal.get("contexto", ""),
    }


def completos() -> dict:
    """Todo lo de cada panel de propietarios, para el Panel de Auditoria: el portal (lo que usa el bot),
    lo que devolvio el panel tal cual (si se leyo en vivo), el link y como se entra."""
    salida = {}
    for barrio, portal in sorted(cargar().items()):
        var, url = PANELES.get(barrio, ("", ""))
        salida[barrio] = {
            "portal": portal, "crudo": _vivo["crudo"].get(barrio), "en_vivo": _vivo["ultimo_ok"].get(barrio),
            "url": (os.environ.get(var) if var else "") or url,
            "ingreso": INGRESO.get(barrio) or ("Clave del barrio: " + codigo_panel(barrio) if codigo_panel(barrio)
                                               else ""),
        }
    return salida


def resumenes(hoy: datetime.date | None = None) -> list:
    return [resumen(p, hoy) for _, p in sorted(cargar().items())]


def _avisar():
    if not al_actualizar:
        return
    datos = resumenes()
    for fn in al_actualizar:
        try:
            fn(datos)
        except Exception as e:
            logger.error(f"No se pudo publicar el resumen de barrios: {e}")


def _selftest_refresco():
    import portales_sync
    crudo = {"barrio": {"nombre": "Orígenes", "localidad": "Soldini, Santa Fe", "fecha_datos": "20/11/2026",
                        "avance_gestion": "93", "avance_obra": "88", "texto_gestion": "Nuevo."},
             "Bitacora": [{"fecha": "2026-11-20", "titulo": "Firmamos el convenio con la Cooperativa", "texto": "Listo."}],
             "Preguntas": [{"pregunta": "¿El barrio está aprobado?", "respuesta": "Sí."}]}
    pedidos = []

    class R:
        def __init__(self, d):
            self.d = d

        def raise_for_status(self):
            pass

        def json(self):
            return self.d
    import requests
    orig_get, orig_env = requests.get, dict(os.environ)
    cargar()
    copia = dict(_cache)
    try:
        def falso_get(url, params=None, timeout=None):
            pedidos.append((url, params))
            if "CEPE" in url:
                raise requests.ConnectionError("caido")
            return R(json.dumps({"ok": True, "data": crudo}) if "ORIGENES" in url else {"ok": False})
        requests.get = falso_get
        os.environ.pop("PANEL_CLAVE_BOT", None)
        assert refrescar() == {} and not pedidos                         # sin clave no consulta
        os.environ.update(PANEL_CLAVE_BOT="k", PANEL_URL_ORIGENES="https://x/ORIGENES",
                          PANEL_URL_CEPE="https://x/CEPE", PANEL_URL_CAMPO_MADERO="https://x/CM",
                          PANEL_URL_EL_NARANJO_2="https://x/EN2")
        res = refrescar(ahora=1.0)
        assert res["Orígenes"] == "ok" and res["CEPE"].startswith("error") and res["Campo Madero"].startswith("error"), res
        assert pedidos[0][1] == {"formato": "json", "clave": "k"}
        o = _cache["Orígenes"]
        assert o["avance"]["gestion"] == 93 and o["datos_al"] == "20/11/2026" and o["barrio"] == "Orígenes"
        # el panel ya dice que se firmo: el ajuste no se aplica, manda el panel
        assert o["bitacora"][0]["fecha"] == "20/11/2026" and len(o["bitacora"]) == 1
        assert o["faq"][0]["claves"] == next(f["claves"] for f in _archivo["Orígenes"]["faq"]
                                             if f["pregunta"] == "¿El barrio está aprobado?")
        assert _cache["CEPE"] is copia["CEPE"]                            # caido: queda la copia
        assert portales_sync.cargar_ajustes()                             # hay ajustes cargados
        # CEZA: panel nuevo (planilla -> portales/ceza.json), con link y entrada por lote o DNI
        cz = portal_de("CEZA")
        assert cz and cz["nombre_portal"] == "Comunidad Evolutiva Zavalla" and cz["localidad"] == "Zavalla", cz and list(cz)
        assert len(cz["tramites"]) >= 20 and cz["obra"] and cz["escritura"]["pasos"] and cz["faq"] and cz["fotos"]
        assert PANELES["CEZA"][1].endswith("/exec") and "DNI" in INGRESO["CEZA"] and "CEZA" in SIN_DATOS_EN_VIVO
        assert not re.search(r"postventa|administraci|panel de propietarios", json.dumps(
            [cz.get("que_hacer"), cz["bitacora"][:1]], ensure_ascii=False), re.I)
    finally:
        requests.get = orig_get
        os.environ.clear()
        os.environ.update(orig_env)
        _cache.clear()
        _cache.update(copia)


# Cada barrio habla solo de si mismo. Si un dato se carga en el barrio
# equivocado (como el convenio de Soldini que aparecio en los dos Naranjo),
# estas reglas frenan la subida en vez de que le llegue a los clientes.
# Palabras que identifican a cada barrio (El Naranjo 1 y 2 comparten
# expediente tecnico y localidad, asi que pueden nombrarse entre si).
PROPIOS = {"CEPE": ("pueblo esther", "cepe"), "Campo Madero": ("ibarlucea", "campo madero"),
           "Orígenes": ("soldini", "origenes"), "El Naranjo 1": ("ibarlucea", "naranjo"),
           "El Naranjo 2": ("ibarlucea", "naranjo"), "CEZA": ("zavalla", "ceza")}


def mezclas(nombre: str, datos) -> list:
    """Palabras de OTRO barrio que aparecen en los datos de este barrio."""
    texto = _norm(json.dumps(datos, ensure_ascii=False))
    propias = set(PROPIOS.get(nombre, ()))
    return sorted({f"{nombre} nombra '{w}' (es de {otro})"
                   for otro, palabras in PROPIOS.items() if otro != nombre
                   for w in palabras if w not in propias and re.search(rf"\b{w}\b", texto)})


def novedades_repetidas(portales: dict) -> list:
    """La misma novedad (fecha + titulo, o fecha + comienzo del texto) en dos barrios."""
    vistas, repetidas = {}, []
    for nombre, d in portales.items():
        for x in d.get("bitacora") or []:
            for clave in ((x.get("fecha"), _norm(x.get("titulo"))),
                          (x.get("fecha"), _norm(x.get("texto"))[:80])):
                if not clave[1]:
                    continue
                if clave in vistas and vistas[clave] != nombre:
                    repetidas.append(f"{vistas[clave]} y {nombre}: {x.get('fecha')} {x.get('titulo')}")
                vistas.setdefault(clave, nombre)
    return list(dict.fromkeys(repetidas))


def selftest():
    _selftest_refresco()
    r = {x["barrio"]: x for x in resumenes(datetime.date(2026, 11, 10))}
    assert r["CEPE"]["fotos"] and r["CEPE"]["novedad"]["titulo"] and r["CEPE"]["etapa"]
    assert any(a.startswith("Sin novedades hace") for a in r["Campo Madero"]["alertas"]), r["Campo Madero"]
    assert "Sin fotos de obra" in r["Campo Madero"]["alertas"]
    assert "No tiene panel de propietarios conectado" in r["El Naranjo 1"]["alertas"]
    assert resumen({"barrio": "X", "bitacora": []}, datetime.date(2026, 11, 10))["alertas"][0] == \
        "No tiene ninguna novedad cargada"
    publicados = []
    al_actualizar.append(publicados.append)
    try:
        _avisar()
    finally:
        al_actualizar.remove(publicados.append)
    assert publicados and len(publicados[0]) == len(cargar())
    comp = completos()   # lo que va al Panel de Auditoria: un registro completo por barrio
    assert set(comp) == set(cargar()) and all(d["portal"].get("barrio") for d in comp.values())
    assert comp["CEZA"]["ingreso"].startswith("Entrás") and "DEMO-CEPE" in comp["CEPE"]["ingreso"]
    p = cargar()
    assert set(p) >= {"Campo Madero", "CEPE", "El Naranjo 1", "El Naranjo 2", "Orígenes"}, set(p)
    for nombre, d in p.items():
        for k in ("avance", "obra", "faq", "bitacora", "escritura"):
            assert k in d, (nombre, k)
        assert 0 <= d["avance"]["gestion"] <= 100 and 0 <= d["avance"]["obra"] <= 100
    # cada barrio habla solo de si mismo (datos de los paneles y ajustes a mano)
    assert novedades_repetidas(p) == [], novedades_repetidas(p)
    for nombre, d in p.items():
        assert mezclas(nombre, {k: v for k, v in d.items() if k != "fotos"}) == [], mezclas(nombre, d)
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "portales_ajustes.json"),
              encoding="utf-8") as f:
        for nombre, lista in json.load(f).items():
            assert mezclas(nombre, lista) == [], mezclas(nombre, lista)
    cm = p["Campo Madero"]
    assert buscar_faq(cm, "cuando voy a tener luz?")["pregunta"] == "¿Cuándo voy a tener luz?"
    assert buscar_faq(cm, "por que no hay luz si esta todo terminado")["pregunta"].startswith("¿Por qué el barrio")
    assert buscar_faq(cm, "puedo empezar a construir?")["pregunta"] == "¿Puedo construir ahora?"
    assert buscar_faq(cm, "me puedo mudar?")["pregunta"] == "¿Puedo vivir en mi casa?"
    assert buscar_faq(cm, "hola que tal") is None
    cepe = p["CEPE"]
    assert buscar_faq(cepe, "cuando me dan la posesion?")["pregunta"] == "¿Cuándo me entregan la posesión?"
    assert buscar_faq(cepe, "que pasa con la tgi")["pregunta"] == "¿Qué está frenando hoy el avance?"
    assert etapa_actual(cepe)["nombre"] == "Posesión para construir"
    assert "Escritura" not in pendientes_escritura(cepe)
    assert "cooperativa" in _norm(" ".join(x["titulo"] for x in p["Orígenes"]["bitacora"][:2]))   # panel al 18/11
    # el convenio con la Cooperativa del 03/11 es de Origenes (Soldini): no se mezcla con otros barrios
    assert _fecha(ultima_novedad(p["Orígenes"])) >= (2026, 11, 3)
    for b in ("El Naranjo 1", "El Naranjo 2"):
        assert "03/11/2026" not in str(p[b]), b
    for nombre, d in p.items():   # toda foto declarada existe y tiene fecha
        for f in d.get("fotos", []):
            assert _fecha(f) != (0, 0, 0) and f.get("texto"), (nombre, f)
            if f.get("archivo"):
                assert ruta_foto(f) and os.path.isfile(ruta_foto(f)), (nombre, f["archivo"])
    fc = fotos(cepe)
    assert fc and _fecha(fc[0]) >= (2026, 10, 6) and all(_fecha(f) >= (2026, 8, 7) for f in fc)   # las mas nuevas primero
    assert fotos(p["Orígenes"]) == [] and fotos(None) == []
    assert foto_por_id(cepe, foto_id(fc[0])) is fc[0]
    assert ruta_foto({"archivo": "../../wsp_bot.py"}) is None
    _selftest_codigos()
    logger.info("portales selftest OK")


def _selftest_codigos():
    """El codigo del panel: el del lote si el equipo lo cargo, si no la clave del barrio (o la de Render)."""
    import tempfile
    global _ARCHIVO_CODIGOS
    orig, guardado = _ARCHIVO_CODIGOS, {k: os.environ.get(v) for k, (v, _) in CODIGOS.items()}
    try:
        for var, _ in CODIGOS.values():
            os.environ.pop(var, None)
        _ARCHIVO_CODIGOS = os.path.join(tempfile.mkdtemp(), "no_existe.json")
        assert codigo_panel("CEPE", "K", "88") == "DEMO-CEPE" and codigo_panel("Campo Madero") == "DEMO-CM"
        assert codigo_panel("El Naranjo 1") == "" and codigo_panel("CEZA") == "" and codigo_panel("Vitta") == ""
        os.environ["PANEL_CODIGO_CEPE"] = "CEPE-2027"
        assert codigo_panel("CEPE", "K", "88") == "CEPE-2027"                 # Render manda sobre el defecto
        _ARCHIVO_CODIGOS = os.path.join(tempfile.mkdtemp(), "codigos_panel.json")
        with open(_ARCHIVO_CODIGOS, "w", encoding="utf-8") as f:
            json.dump({"CEPE": {"K-088": "K7M2QX9A", "B - 7": "ZZ11"}, "Orígenes": {"5": "OR5"}}, f)
        _codigos["mtime"] = None
        assert codigo_panel("CEPE", "k", "88") == "K7M2QX9A" and codigo_panel("CEPE", "B", "07") == "ZZ11"
        assert codigo_panel("CEPE", "K", "89") == "CEPE-2027"                 # lote sin codigo: la del barrio
        assert codigo_panel("Orígenes", "", "5") == "OR5" and codigo_panel("Orígenes", "A", "6") == "DEMO-OR"
        assert codigo_panel("Orígenes", "B", "5") == "OR5"                    # cargado sin manzana
    finally:
        _ARCHIVO_CODIGOS = orig
        _codigos["mtime"] = None
        for k, (var, _) in CODIGOS.items():
            os.environ.pop(var, None)
            if guardado[k] is not None:
                os.environ[var] = guardado[k]


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    if len(sys.argv) > 1 and sys.argv[1] == "--selftest":
        selftest()
        sys.exit(0)
    for n, d in cargar().items():
        print(f"{n}: gestion {d['avance']['gestion']}%, obra {d['avance']['obra']}% (datos al {d['datos_al']})")
