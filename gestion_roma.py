#!/usr/bin/env python3
"""
Tablero de Gestion de Grupo Roma (https://hubdeproyectos.github.io/dashboardRoma/),
la fuente mas importante de informacion de gestion, guardado en datos/gestion_roma.json.

Ese archivo lo actualiza sola la tarea "datos de gestion" de GitHub todos los dias
(herramientas/gestion_roma_sync.py): abre el tablero en un navegador y guarda lo que
el tablero MUESTRA, incluidos los ajustes que hace al cargar (por eso no se lee el
HTML a mano: ahi los porcentajes y estados de varios barrios son los viejos).

Lo usan:
  * panel_sync.py: avance, rubros, tramites y novedades de cada barrio (el bot los
    cuenta en los barrios que no tienen panel de propietarios).
  * wsp_bot.py: los tramites aprobados / en tramite para el desglose, y el aviso al
    equipo cuando escribe un cliente marcado como sensible en el tablero.
  * Lo interno (pendientes, legales, acciones del CEO, clientes sensibles) es solo para
    el equipo: NUNCA sale hacia el cliente.

Uso:
    python gestion_roma.py                 # resumen de lo que hay
    python gestion_roma.py "Clos del Este" # ficha de un barrio (para el equipo)
    python gestion_roma.py --selftest
"""
import json
import logging
import os
import re
import sys
import unicodedata

logger = logging.getLogger("chatbot")

RUTA = os.environ.get("GESTION_ROMA_JSON") or os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                                           "datos", "gestion_roma.json")
URL = "https://hubdeproyectos.github.io/dashboardRoma/"

# id del tablero -> nombres con los que se nombra el barrio (cliente, padron o panel)
ALIAS = {
    "CEPE": ["cepe", "comunidad evolutiva pueblo esther", "comunidad evolutiva - pueblo esther", "pueblo esther"],
    "OR": ["origenes", "origenes soldini", "origenes - soldini", "soldini"],
    "EN": ["el naranjo 1", "el naranjo", "naranjo 1", "en1", "el naranjo - ibarlucea"],
    "EN2": ["el naranjo 2", "naranjo 2", "en2", "el naranjo 2 - ibarlucea"],
    "CM": ["campo madero", "campo madero 1", "cm1", "campo madero - ibarlucea"],
    "CM2": ["campo madero 2", "cm2", "campo madero 2 - ibarlucea"],
    "CZ": ["ceza", "comunidad evolutiva zavalla", "comunidad evolutiva - zavalla", "zavalla"],
    "VI": ["vitta", "vitta 1", "vitta general lagos", "vitta - general lagos", "general lagos"],
    "VR": ["vitta rio", "vitta rio - general lagos"],
    "CDE": ["clos del este", "clos del este 1 / ciudades del vino", "roldan"],
    "FOR": ["foresta"],
    "LM": ["los muchachos", "los muchachos - pinero", "pinero"],
    "TA": ["tierra de autores", "tierra de autores - pueblo esther"],
    "VN": ["vitta norte", "vita norte"],
    "OR2": ["origenes 2"],
}

# Nombre del tramite en el tablero -> como se lo nombramos al cliente
NOMBRE_TRAMITE = {
    "CH1": "Certificado Hídrico 1", "CH2": "Certificado Hídrico 2", "CH3": "Certificado Hídrico 3",
    "CAT": "Categorización ambiental", "EIA": "Estudio de impacto ambiental",
    "Uso Conforme": "Uso conforme del suelo", "Convenio Urbanístico": "Convenio urbanístico",
    "Aprobación EPE": "Aprobación de la EPE", "Visado Mensura MAyCC": "Visado de la mensura en Ambiente",
    "Inscripción Catastro": "Inscripción en Catastro", "Cambio de Zona": "Cambio de zona",
    "Donación Calles y Esp. Verdes": "Donación de calles y espacios verdes",
    "Conv. Responsabilidad Empresarial": "Convenio de responsabilidad empresarial",
    "Conv. de Responsabilidad Empresarial": "Convenio de responsabilidad empresarial",
}
# Tramites que no se nombran al cliente (conflictos, plata, temas legales)
_TRAMITE_NO = re.compile(r"tgi|judicial|juicio|demanda|recurso|multa|deuda|saldo|canon|pago|"
                         r"exenci|desaloj|ocupad|demol|clausur|suspens", re.I)

_cache = {"mtime": None, "datos": {}}


def _sin_tildes(t: str) -> str:
    t = unicodedata.normalize("NFD", (t or "").lower())
    t = "".join(c for c in t if unicodedata.category(c) != "Mn")
    return re.sub(r"\s+", " ", t).strip()


def datos() -> dict:
    """El tablero guardado (se relee solo si el archivo cambio). {} si no esta."""
    try:
        m = os.path.getmtime(RUTA)
    except OSError:
        return {}
    if m != _cache["mtime"]:
        try:
            with open(RUTA, encoding="utf-8") as f:
                d = json.load(f)
            if not isinstance(d, dict) or not isinstance(d.get("PROJS"), list):
                raise ValueError("formato inesperado")
            _cache["datos"], _cache["mtime"] = d, m
        except Exception as e:   # un archivo roto no tira el bot: sigue con lo anterior
            logger.error(f"No se pudo leer el tablero de Gestion: {e}")
            _cache["mtime"] = m
    return _cache["datos"]


def proyecto_id(nombre: str):
    """'CEPE', 'Orígenes', 'COMUNIDAD EVOLUTIVA - PUEBLO ESTHER', 'El Naranjo 2'... -> id del tablero."""
    b = _sin_tildes(nombre)
    if not b:
        return None
    mejor, largo = None, 0
    for pid, nombres in ALIAS.items():
        for n in nombres + [pid.lower()]:
            if (b == n or re.search(rf"(?<!\w){re.escape(n)}(?!\w)", b)) and len(n) > largo:
                mejor, largo = pid, len(n)
    return mejor


def menciona(texto: str, pid: str) -> bool:
    """True si el texto nombra ese barrio (para acciones o documentos que hablan de
    varios barrios). "campo madero" no cuenta dentro de "campo madero 2"."""
    t = _sin_tildes(texto)
    return any(re.search(rf"(?<!\w){re.escape(n)}(?!\w)(?!\s*\d)", t) for n in ALIAS.get(pid, []) + [pid.lower()])


_LOCALIDADES = {"pueblo esther", "soldini", "zavalla", "general lagos", "roldan", "pinero"}


def otro_barrio(texto: str, nombre_propio: str) -> bool:
    """True si el texto nombra un barrio que no es el del cliente (por nombre de barrio,
    no por localidad: "Pueblo Esther" no cuenta como CEPE ni como Tierra de Autores).
    Gana la mencion mas larga: "Vitta Río" es Vitta Río, no Vitta."""
    propio, t = proyecto_id(nombre_propio), _sin_tildes(texto)
    menciones = []   # (inicio, fin, barrio)
    for pid, nombres in ALIAS.items():
        for n in nombres:
            if n in _LOCALIDADES:
                continue
            for m in re.finditer(rf"(?<!\w){re.escape(n)}(?!\w)(?!\s*\d)", t):
                menciones.append((m.start(), m.end(), pid))
    menciones.sort(key=lambda x: (x[0], -(x[1] - x[0])))
    fin = -1
    for ini, f, pid in menciones:
        if ini < fin:      # queda adentro de una mencion mas larga
            continue
        fin = f
        if pid != propio:
            return True
    return False


def proyecto(nombre_o_id: str) -> dict:
    pid = nombre_o_id if nombre_o_id in ALIAS else proyecto_id(nombre_o_id)
    return next((p for p in datos().get("PROJS") or [] if p.get("id") == pid), {}) if pid else {}


def tramites_cliente(nombre: str) -> dict:
    """{'aprobado': [...], 'en_tramite': [...], 'proximo': [...]} con nombres para el
    cliente: sin fechas, sin expedientes y sin los tramites de conflictos o plata."""
    out = {"aprobado": [], "en_tramite": [], "proximo": []}
    for h in proyecto(nombre).get("hitos") or []:
        crudo = (h.get("nombre") or "").strip()
        if not crudo or h.get("est") == "na" or _TRAMITE_NO.search(crudo):
            continue
        n = NOMBRE_TRAMITE.get(crudo, crudo)
        n = n[:1].upper() + n[1:]
        clave = {"done": "aprobado", "proc": "en_tramite", "urgent": "en_tramite", "block": "en_tramite",
                 "prog": "proximo"}.get(h.get("est"))
        if clave:
            out[clave].append(n)
    return {k: list(dict.fromkeys(v)) for k, v in out.items()}


# ------------------------------------------------------------------ solo para el equipo
def ficha_equipo(nombre: str) -> dict:
    """Todo lo del tablero para un barrio. Para el equipo: NUNCA se manda al cliente."""
    p = proyecto(nombre)
    if not p:
        return {}
    pid, d = p["id"], datos()
    meta = (d.get("PROJECT_META") or {}).get(pid) or {}

    def es_de(x) -> bool:
        if not isinstance(x, dict):
            return menciona(str(x), pid)
        if x.get("proyectoId"):
            return x["proyectoId"] == pid
        campos = [x.get(k) for k in ("proyecto", "localidad", "proj", "barrio", "titulo", "nombre")] + list(x.get("acciones") or [])
        return menciona(" | ".join(str(c) for c in campos if c), pid)

    return {
        "id": pid, "nombre": p.get("nombre"), "localidad": p.get("loc"), "lotes": p.get("lotes"),
        "hectareas": p.get("ha"), "avance_gestion": p.get("avanceGestion"), "avance_obra": p.get("avanceObra"),
        "urgente": p.get("urgente"), "entrega": p.get("entrega"), "nota": p.get("nota"),
        "resumen": meta.get("gestionResumen") or p.get("gestionResumen"), "partidas": meta.get("pii") or p.get("pii") or [],
        "hitos": p.get("hitos") or [], "gestion_detalle": (d.get("GESTION_DATA") or {}).get(pid) or [],
        "obra": p.get("obra") or [], "pendientes": p.get("pendientes") or [],
        "legales": (d.get("LEGALES_DATA") or {}).get(pid) or {},
        "documentos": [x for x in d.get("DOCUMENTACION_LEGAL_PROYECTOS") or [] if es_de(x)],
        "acciones_ceo": [a for a in d.get("ACCIONES_CEO") or [] if es_de(a)],
        "novedades": [n for n in d.get("NOVEDADES") or [] if proyecto_id(n.get("barrio", "")) == pid],
        "clientes_sensibles": [c for c in d.get("CLIENTES") or [] if proyecto_id(c.get("proj", "")) == pid],
    }


def cliente_sensible(nombre_completo: str, barrio: str = ""):
    """Si el cliente figura en la lista de clientes sensibles del tablero, devuelve
    {'perfil', 'protocolo', 'estado'} para avisarle al equipo en el panel. Compara
    nombre y apellido sin tildes (todas las palabras del tablero tienen que estar)."""
    palabras = set(_sin_tildes(nombre_completo).split())
    if len(palabras) < 2:
        return None
    pid = proyecto_id(barrio) if barrio else None
    for c in datos().get("CLIENTES") or []:
        cn = set(_sin_tildes(c.get("nom", "")).split())
        cp = proyecto_id(c.get("proj", ""))
        if len(cn) >= 2 and cn <= palabras and (not pid or not cp or cp == pid):
            return {"perfil": (c.get("perf") or "")[:300], "protocolo": (c.get("prot") or "")[:300],
                    "estado": c.get("est") or ""}
    return None


def info_fuente() -> dict:
    d = datos()
    return {"leido": (d.get("_fuente") or {}).get("leido"), "novedades_al": d.get("NOVEDADES_FECHA"),
            "proyectos": len(d.get("PROJS") or [])}


# ------------------------------------------------------------------ pruebas
def selftest():
    d = datos()
    assert d.get("PROJS") and len(d["PROJS"]) >= 10, "falta datos/gestion_roma.json"
    for b, pid in [("CEPE", "CEPE"), ("COMUNIDAD EVOLUTIVA - PUEBLO ESTHER", "CEPE"), ("Orígenes", "OR"),
                   ("ORIGENES - SOLDINI", "OR"), ("El Naranjo 1", "EN"), ("EL NARANJO - IBARLUCEA", "EN"),
                   ("EL NARANJO 2 - IBARLUCEA", "EN2"), ("Campo Madero", "CM"), ("CAMPO MADERO 2 - IBARLUCEA", "CM2"),
                   ("COMUNIDAD EVOLUTIVA - ZAVALLA", "CZ"), ("Vitta Río", "VR"), ("VITTA - GENERAL LAGOS", "VI"),
                   ("Clos del Este 1 / Ciudades del Vino", "CDE"), ("FORESTA", "FOR"), ("Vita Norte", "VN"),
                   ("LOS MUCHACHOS - PIÑERO", "LM"), ("TIERRA DE AUTORES - PUEBLO ESTHER", "TA")]:
        assert proyecto_id(b) == pid, (b, proyecto_id(b))
    assert proyecto_id("barrio inventado") is None and proyecto_id("") is None
    # cada barrio del tablero se encuentra por su nombre (asi lo busca el bot)
    for p in d["PROJS"]:
        assert proyecto_id(p["nombre"]) == p["id"], p["nombre"]
    for pid in ALIAS:
        t = tramites_cliente(pid)
        todo = " ".join(sum(t.values(), []))
        assert not re.search(r"\d{1,2}/\d{1,2}/\d{2,4}|EX-20|tgi|judicial|saldo|canon", todo, re.I), (pid, todo)
    g = tramites_cliente("Orígenes")
    assert "Certificado Hídrico 2" in g["aprobado"] and "Convenio urbanístico" in g["aprobado"], g
    assert not any("TGI" in x for x in tramites_cliente("CEPE")["en_tramite"])
    f = ficha_equipo("CEPE")
    assert f["pendientes"] and f["legales"] and f["hitos"] and f["acciones_ceo"], list(f)
    sens = next((c for c in d.get("CLIENTES") or [] if len(c.get("nom", "").split()) >= 2), None)
    if sens:
        assert cliente_sensible(sens["nom"].upper() + " Otro", sens["proj"]), sens
        assert cliente_sensible(sens["nom"], "Barrio que no es") is None or not proyecto_id("Barrio que no es")
    assert cliente_sensible("Juan") is None and cliente_sensible("Nadie Nunca", "CEPE") is None
    assert otro_barrio("nueva mensura con el espacio verde para El Naranjo", "Campo Madero 2")
    assert not otro_barrio("convenio urbanístico de Campo Madero 2", "Campo Madero 2")
    assert not otro_barrio("aportes para Pueblo Esther", "Tierra de Autores")
    assert otro_barrio("igual que en Campo Madero", "Campo Madero 2") and not otro_barrio("Campo Madero 2", "CM2")
    assert not otro_barrio("Te cuento cómo viene Vitta Río", "Vitta Río") and not otro_barrio("Vitta Norte", "Vita Norte")
    assert otro_barrio("como en Vitta Río", "Vitta") and not otro_barrio("El Naranjo 2 avanza", "El Naranjo 2")
    print("gestion_roma OK:", info_fuente())


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    if "--selftest" in sys.argv:
        selftest()
    elif len(sys.argv) > 1:
        print(json.dumps(ficha_equipo(sys.argv[1]), ensure_ascii=False, indent=1))
    else:
        print(json.dumps(info_fuente(), ensure_ascii=False))
        for p in datos().get("PROJS") or []:
            print(f"{p['id']:5} {p['nombre']:20} gestion {p.get('avanceGestion')}% obra {p.get('avanceObra')}%")
