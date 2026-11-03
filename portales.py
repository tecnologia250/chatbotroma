#!/usr/bin/env python3
"""
Contenido de los portales de propietarios (panel para clientes de cada barrio).

Los portales son la fuente de cara al cliente: porcentajes, textos y respuestas
ya redactados por la empresa para propietarios. Cuando un barrio tiene portal,
el bot usa estos datos en lugar del panel interno.

Es una COPIA de los portales (archivos JSON en portales/), tomada a mano: la
empresa decidio que el bot use solo la informacion de los portales, sin acceso a
la planilla de origen. Cuando un portal cambia, hay que actualizar su JSON.

Para actualizar un barrio: editar su JSON (mismo formato) y redesplegar.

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


def cargar() -> dict:
    """{nombre del barrio en el panel: datos del portal}."""
    if not _cache:
        for f in sorted(os.listdir(CARPETA)) if os.path.isdir(CARPETA) else []:
            if f.endswith(".json"):
                try:
                    with open(os.path.join(CARPETA, f), encoding="utf-8") as fh:
                        d = json.load(fh)
                    _cache[d["barrio"]] = d
                except Exception as e:
                    logger.error(f"Portal {f} invalido: {e}")
    return _cache


def portal_de(barrio_panel: str):
    return cargar().get(barrio_panel)


_RELLENO = {"que", "el", "la", "los", "las", "de", "del", "mi", "me", "en", "y", "a",
            "un", "una", "es", "lo", "se", "por", "para", "con", "tu", "voy", "tener"}


def _tokens(s: str) -> list:
    return [w for w in re.findall(r"[a-z0-9]+", _norm(s)) if w not in _RELLENO]


def buscar_faq(portal: dict, texto: str, minimo: int = 1):
    """La pregunta frecuente que mejor responde el mensaje, o None.
    Cada clave es un grupo de comienzos de palabra que tienen que estar todos en
    el mensaje ("cuando luz" = "cuando" y "luz" en cualquier orden). Gana la
    pregunta con la clave mas larga que coincida."""
    palabras = re.findall(r"[a-z0-9]+", _norm(texto))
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
    try:
        d, m, a = (int(x) for x in f.get("fecha", "").split("/"))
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


def selftest():
    p = cargar()
    assert set(p) >= {"Campo Madero", "CEPE", "El Naranjo 1", "El Naranjo 2", "Orígenes"}, set(p)
    for nombre, d in p.items():
        for k in ("avance", "obra", "faq", "bitacora", "escritura"):
            assert k in d, (nombre, k)
        assert 0 <= d["avance"]["gestion"] <= 100 and 0 <= d["avance"]["obra"] <= 100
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
    assert ultima_novedad(p["Orígenes"])["titulo"] == "Firmamos el convenio con la Cooperativa"
    for b in ("Orígenes", "El Naranjo 1", "El Naranjo 2"):
        assert ultima_novedad(p[b])["fecha"] == "03/11/2026", b
    for nombre, d in p.items():   # toda foto declarada existe y tiene fecha
        for f in d.get("fotos", []):
            assert _fecha(f) != (0, 0, 0) and f.get("texto"), (nombre, f)
            if f.get("archivo"):
                assert ruta_foto(f) and os.path.isfile(ruta_foto(f)), (nombre, f["archivo"])
    fc = fotos(cepe)
    assert fc and fc[0]["fecha"] == "06/10/2026" and all(_fecha(f) >= (2026, 8, 7) for f in fc)
    assert fotos(p["Orígenes"]) == [] and fotos(None) == []
    assert foto_por_id(cepe, foto_id(fc[0])) is fc[0]
    assert ruta_foto({"archivo": "../../wsp_bot.py"}) is None
    logger.info("portales selftest OK")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    if len(sys.argv) > 1 and sys.argv[1] == "--selftest":
        selftest()
        sys.exit(0)
    for n, d in cargar().items():
        print(f"{n}: gestion {d['avance']['gestion']}%, obra {d['avance']['obra']}% (datos al {d['datos_al']})")
