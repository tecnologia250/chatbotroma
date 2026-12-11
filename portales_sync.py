#!/usr/bin/env python3
"""
Pasa los datos de un panel de propietarios (lo que el panel le manda al navegador
del cliente) al formato que usa el bot (portales/<barrio>.json).

El panel es la informacion oficial para el cliente: el bot tiene que decir lo
mismo. Este modulo convierte, sin redactar nada nuevo:
  barrio      -> avance (porcentajes y textos), localidad, datos_al, demora
  Bitacora    -> bitacora (de la mas nueva a la mas vieja)
  Obra        -> obra (rubro, %, nota)
  Fotos       -> fotos (solo las marcadas para publicar)
  Aportes     -> aportes
  Tramites    -> tramites
  Camino      -> escritura (pasos hasta la escritura)
  Temas       -> temas
  Preguntas   -> faq (las palabras clave para encontrar cada respuesta se
                 conservan de la version anterior o se arman de la pregunta)
  Acciones    -> que_hacer

Ajustes (portales_ajustes.json): datos que la empresa confirmo y el panel todavia
no muestra (ej. el convenio de Origenes firmado). Se aplican encima del panel y
dejan de aplicarse solos cuando el panel ya lo dice ("vence_si").

Uso:
    python portales_sync.py panel.json cepe     # actualiza portales/cepe.json
    python portales_sync.py --selftest
"""
import copy
import json
import logging
import os
import re
import sys
import unicodedata

logger = logging.getLogger("chatbot")

CARPETA = os.path.join(os.path.dirname(__file__), "portales")
AJUSTES = os.path.join(os.path.dirname(__file__), "portales_ajustes.json")

_ESTADO_TRAMITE = {"aprobado": "aprobado", "en tramite": "en_tramite", "proxima etapa": "proxima",
                   "punto critico": "critico", "critico": "critico"}
_ESTADO_PASO = {"completado": "hecho", "etapa actual": "actual", "en ejecucion": "en_ejecucion",
                "proximo": "pendiente", "meta": "pendiente", "pendiente": "pendiente"}
# Palabras que el cliente usa para lo mismo que dice la pregunta del panel.
_SINONIMOS = {
    "posesion": ["posesion", "entregan el lote", "entrega del lote"],
    "luz": ["luz", "electric", "energia"], "agua": ["agua"],
    "escritura": ["escritura", "escriturar"],
    "demoro": ["demor", "tard", "por que"], "demora": ["demor", "tard", "por que"],
    "construir": ["construir", "edificar", "planos", "permiso de edificacion"],
    "aprobado": ["aprobado", "habilitad", "seguro", "legal"],
    "habilitado": ["habilitad", "aprobado", "seguro", "legal"],
    "frenando": ["frena", "trab"], "vivir": ["vivir", "habitar", "mudar"],
}
_VACIAS = {"que", "cual", "cuales", "cuando", "como", "donde", "porque", "para", "esta", "estan", "todavia",
           "tiene", "tengo", "puedo", "voy", "tener", "barrio", "lote", "ahora", "hoy", "mas", "falta", "sobre"}


def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode("ascii")
    return re.sub(r"\s+", " ", s.lower()).strip()


def _orden(x: dict):
    try:
        return int(x.get("orden") or 999)
    except ValueError:
        return 999


def _fecha(f: str) -> str:
    """'2026-09-24' o '2026-09' -> '24/09/2026' / '09/2026'; lo demas igual."""
    f = (f or "").strip()
    m = re.match(r"^(\d{4})-(\d{2})(?:-(\d{2}))?$", f)
    if not m:
        return f
    return f"{m.group(3)}/{m.group(2)}/{m.group(1)}" if m.group(3) else f"{m.group(2)}/{m.group(1)}"


def _clave_fecha(f: str):
    m = re.match(r"^(\d{1,2})/(\d{1,2})/(\d{4})$", _fecha(f))
    return (int(m.group(3)), int(m.group(2)), int(m.group(1))) if m else (0, 0, 0)


def _plano(md: str) -> str:
    """Markdown del panel -> texto corrido para WhatsApp."""
    lineas = []
    for linea in (md or "").replace("\r", "").split("\n"):
        linea = linea.strip()
        if not linea:
            continue
        linea = re.sub(r"^[-*•]\s+", "", linea)
        linea = re.sub(r"\*\*(.+?)\*\*", r"\1", linea)
        if lineas and not re.search(r"[.:;!?]$", lineas[-1]):
            lineas[-1] += ";" if not lineas[-1].endswith(":") else ""
        lineas.append(linea)
    texto = " ".join(lineas)
    texto = re.sub(r"\s+", " ", texto).replace(":;", ":")
    texto = re.sub(r"\s+([,.;:])", r"\1", texto)          # "obra electrica , se" -> "obra electrica, se"
    return texto.strip()


def _drive_id(url: str):
    m = re.search(r"(?:DRIVE:|/file/d/|[?&]id=)([\w-]{20,})", url or "")
    return m.group(1) if m else None


def _claves(pregunta: str, anteriores: dict) -> list:
    """Las palabras clave de una pregunta: las de la version anterior si la pregunta
    es la misma; si no, sinonimos de sus palabras importantes."""
    if _norm(pregunta) in anteriores:
        return anteriores[_norm(pregunta)]
    claves = []
    for w in re.findall(r"[a-z0-9]+", _norm(pregunta)):
        if w in _VACIAS or len(w) < 4:
            continue
        for c in _SINONIMOS.get(w, [w[:6] if len(w) > 7 else w]):
            if c not in claves:
                claves.append(c)
    return claves


def desde_panel(panel: dict, anterior: dict | None = None) -> dict:
    """Datos del panel -> portal del bot. `anterior` es el JSON actual del barrio:
    de ahi salen el nombre con el que el bot lo encuentra y las palabras clave."""
    anterior = anterior or {}
    b = panel.get("barrio") or {}
    sale = {
        "barrio": anterior.get("barrio") or b.get("nombre", ""),
        "nombre_portal": b.get("nombre") or anterior.get("nombre_portal", ""),
        "localidad": re.sub(r",\s*Santa Fe$", "", b.get("localidad", "") or "").strip()
        or anterior.get("localidad", ""),
        "datos_al": b.get("fecha_datos", ""),
        "avance": {
            "gestion": int(float(b.get("avance_gestion") or 0)),
            "obra": int(float(b.get("avance_obra") or 0)),
            "gestion_texto": _plano(b.get("texto_gestion")),
            "obra_texto": _plano(b.get("texto_obra")),
        },
        "bitacora": [
            {k: v for k, v in (("fecha", _fecha(x.get("fecha"))), ("titulo", _sin_gritos(x.get("titulo"))),
                                ("texto", _plano(x.get("texto"))), ("tipo", _norm(x.get("tipo")))) if v}
            for x in sorted(panel.get("Bitacora") or [], key=lambda x: _clave_fecha(x.get("fecha")), reverse=True)
            if x.get("titulo") or x.get("texto")
        ],
        "obra": [
            {k: v for k, v in (("r", (x.get("rubro") or "").strip()), ("p", int(float(x.get("avance") or 0))),
                                ("nota", _plano(x.get("nota")))) if v != ""}
            for x in sorted(panel.get("Obra") or [], key=_orden) if x.get("rubro")
        ],
        "tramites": [
            {k: v for k, v in (("nombre", (x.get("tramite") or "").strip()),
                                ("estado", _ESTADO_TRAMITE.get(_norm(x.get("estado")), "en_tramite")),
                                ("fecha", (x.get("fecha") or "").strip()),
                                ("nota", _plano(x.get("descripcion")))) if v}
            for x in sorted(panel.get("Tramites") or [], key=_orden) if x.get("tramite")
        ],
        "escritura": {
            "pasos": [
                {k: v for k, v in (("nombre", (x.get("paso") or "").strip()),
                                    ("estado", _ESTADO_PASO.get(_norm(x.get("estado")), "pendiente")),
                                    ("detalle", _plano(x.get("descripcion")))) if v}
                for x in sorted(panel.get("Camino") or [], key=_orden) if x.get("paso")
            ],
            "nota": _plano(b.get("camino_franja")),
        },
        "temas": [
            {k: v for k, v in (("titulo", (x.get("tema") or "").strip()), ("estado", (x.get("estado") or "").strip()),
                                ("texto", _plano(x.get("descripcion"))),
                                ("impacto", (x.get("impacto") or "").strip())) if v}
            for x in sorted(panel.get("Temas") or [], key=_orden) if x.get("tema")
        ],
    }
    claves_previas = {_norm(f.get("pregunta")): f.get("claves", []) for f in anterior.get("faq", [])}
    sale["faq"] = [
        {"pregunta": x["pregunta"].strip(), "claves": _claves(x["pregunta"], claves_previas),
         "respuesta": _plano(x.get("respuesta"))}
        for x in sorted(panel.get("Preguntas") or [], key=_orden) if x.get("pregunta") and x.get("respuesta")
    ]
    aportes = []
    for x in sorted(panel.get("Aportes") or [], key=_orden):
        if _norm(x.get("publicar")) == "no" or not x.get("titulo"):
            continue
        valor = (x.get("valor") or "").strip()
        titulo = x["titulo"].strip()
        if valor and _norm(valor) not in _norm(titulo):
            titulo += f" ({_minus(valor)})"
        desc = _plano(x.get("descripcion"))
        aportes.append(f"{titulo}: {_minus(desc)}" if desc else titulo)
    if aportes:
        sale["aportes"] = aportes
    if b.get("demoras_nota"):
        sale["demora"] = {"texto": _plano(b["demoras_nota"])}
    acciones = [x for x in sorted(panel.get("Acciones") or [], key=_orden) if x.get("texto")]
    if len(acciones) == 1:   # una sola: sin numerar ni repetir el titulo
        sale["que_hacer"] = {"texto": "Mientras tanto, " + _minus(acciones[0]["texto"].strip())}
    elif acciones:
        pasos = " ".join(f"{i}) {_minus(x.get('titulo', '').strip().rstrip('.'))}: {_minus(x['texto'].strip())}"
                         for i, x in enumerate(acciones, 1))
        sale["que_hacer"] = {"texto": "Mientras tanto podés adelantar el proyecto de tu casa: " + pasos}
    fotos = []
    for x in panel.get("Fotos") or []:
        fid = _drive_id(x.get("foto_url"))
        if _norm(x.get("publicar")) != "si" or not fid:
            continue
        fotos.append({k: v for k, v in (("fecha", _fecha(x.get("fecha"))), ("rubro", (x.get("rubro") or "").strip()),
                                         ("texto", _plano(x.get("descripcion"))), ("drive_id", fid)) if v})
    # Epigrafes que ya mejoramos a mano (misma foto) y fotos del repo que no estan en el panel.
    previas = {f.get("drive_id"): f for f in anterior.get("fotos", []) if f.get("drive_id")}
    for f in fotos:
        if f["drive_id"] in previas and previas[f["drive_id"]].get("texto"):
            f["texto"] = previas[f["drive_id"]]["texto"]
    if not fotos:   # las fotos del repo quedan solo si el panel no publica ninguna
        fotos = [f for f in anterior.get("fotos", []) if f.get("archivo")]
    if fotos:
        sale["fotos"] = fotos
    if b.get("contacto"):
        sale["contacto"] = b["contacto"].replace(" · ", ": ")
    if anterior.get("contexto"):   # explicacion para "no hay novedades" (se escribe a mano, el panel no la tiene)
        sale["contexto"] = anterior["contexto"]
    if anterior.get("datos"):      # lotes y hectareas (encabezado del panel)
        sale["datos"] = anterior["datos"]
    return sale


def _sin_gritos(t) -> str:
    """Titulo escrito todo en mayusculas en la planilla -> oracion normal ("CONVENIO FIRMADO" -> "Convenio firmado")."""
    t = (t or "").strip()
    letras = [c for c in t if c.isalpha()]
    if len(letras) >= 8 and sum(c.isupper() for c in letras) / len(letras) > 0.8:
        t = t[:1].upper() + t[1:].lower()
        for sigla in ("EPE", "CLESAPE", "TGI", "CH1", "CH2", "CH3", "CUR", "DPV", "EIA"):
            t = re.sub(rf"\b{sigla.lower()}\b", sigla, t)
    return t


def _minus(s: str) -> str:
    """Primera letra en minuscula, salvo siglas y nombres propios evidentes."""
    if len(s) > 1 and s[0].isupper() and not s[1].isupper() and not re.match(r"^(Grupo|Roma|Cooperativa|Comuna|"
                                                                              r"Municipalidad|Provincia|Litoral|EPE|CLESAPE)\b", s):
        return s[0].lower() + s[1:]
    return s


# --------------------------------------------------------------------- ajustes

def _texto_panel(portal: dict) -> str:
    """Donde se mira si el panel ya dice lo del ajuste: titulos de la bitacora y
    estado de los tramites (no los textos, que pueden decir "con el convenio
    firmado, comienza..." como condicion)."""
    partes = [f"bitacora: {x.get('titulo', '')}" for x in portal.get("bitacora", [])]
    partes += [f"tramite: {x.get('nombre', '')} = {x.get('estado', '')}" for x in portal.get("tramites", [])]
    return _norm("\n".join(partes))


def _buscar(lista: list, campo: str, valor: str):
    for x in lista:
        if _norm(x.get(campo)) == _norm(valor):
            return x
    return None


def aplicar_ajustes(portal: dict, ajustes: dict) -> dict:
    """Aplica los ajustes de un barrio salvo que el panel ya lo diga (vence_si)."""
    sale = copy.deepcopy(portal)
    for aj in ajustes.get(portal.get("barrio"), []):
        if aj.get("vence_si") and re.search(aj["vence_si"], _texto_panel(portal)):
            logger.info(f"Ajuste '{aj.get('motivo')}' de {portal.get('barrio')}: el panel ya lo dice, no se aplica")
            continue
        for campo, valor in (aj.get("avance") or {}).items():
            sale.setdefault("avance", {})[campo] = valor
        for n in aj.get("bitacora_nueva", []):
            if not _buscar(sale.get("bitacora", []), "titulo", n["titulo"]):
                sale.setdefault("bitacora", []).insert(0, n)
        for seccion, campo in (("temas", "titulo"), ("tramites", "nombre"), ("faq", "pregunta"), ("obra", "r")):
            for cambio in aj.get(seccion, []):
                x = _buscar(sale.get(seccion, []), campo, cambio[campo])
                if x is not None:
                    x.update(cambio)
                elif cambio.get("agregar"):
                    sale.setdefault(seccion, []).append({k: v for k, v in cambio.items() if k != "agregar"})
        for cambio in aj.get("pasos", []):
            x = _buscar(sale.get("escritura", {}).get("pasos", []), "nombre", cambio["nombre"])
            if x is not None:
                x.update(cambio)
        if "nota_escritura" in aj:
            sale.setdefault("escritura", {})["nota"] = aj["nota_escritura"]
        if "demora" in aj:
            sale["demora"] = {"texto": aj["demora"]}
    return sale


def cargar_ajustes() -> dict:
    try:
        with open(AJUSTES, encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        return {}


def actualizar(panel: dict, archivo: str) -> dict:
    """Escribe portales/<archivo>.json con el panel + ajustes. Devuelve el portal."""
    ruta = os.path.join(CARPETA, f"{archivo}.json")
    anterior = {}
    if os.path.exists(ruta):
        with open(ruta, encoding="utf-8") as fh:
            anterior = json.load(fh)
    portal = aplicar_ajustes(desde_panel(panel, anterior), cargar_ajustes())
    with open(ruta, "w", encoding="utf-8") as fh:
        json.dump(portal, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    return portal


# --------------------------------------------------------------------- selftest

def selftest():
    assert _sin_gritos("CONVENIO ELÉCTRICO FIRMADO CON LA EPE") == "Convenio eléctrico firmado con la EPE"
    assert _sin_gritos("Entrega de caños a CLESAPE") == "Entrega de caños a CLESAPE"
    panel = {
        "barrio": {"nombre": "Orígenes", "localidad": "Soldini, Santa Fe", "fecha_datos": "02/10/2026",
                   "avance_gestion": "90", "avance_obra": "85", "texto_gestion": "Todo aprobado.",
                   "texto_obra": "Agua terminada.", "camino_franja": "Con el convenio firmado comienza la obra.",
                   "demoras_nota": "Factores:\n- **Pandemia (2020):** demoras.\n- **Inflación:** subió.\n\nHoy todo aprobado.",
                   "contacto": "Postventa Grupo Roma · 341 712-1804"},
        "Bitacora": [{"fecha": "2026-10-01", "titulo": "Lanzamos el panel", "texto": "Ya está."},
                     {"fecha": "2026-10-02", "titulo": "Convenio en escribanía", "texto": "Firma prevista.",
                      "tipo": "critico"}],
        "Obra": [{"rubro": "Luz", "avance": "0", "nota": "Pendiente.", "orden": "2"},
                 {"rubro": "Agua", "avance": "100", "nota": "", "orden": "1"}],
        "Tramites": [{"tramite": "Convenio eléctrico", "estado": "En trámite", "descripcion": "En escribanía.",
                      "orden": "1"}],
        "Camino": [{"paso": "Convenio eléctrico", "estado": "Etapa actual", "descripcion": "En escribanía.", "orden": "1"},
                   {"paso": "Escritura", "estado": "Meta", "orden": "2"}],
        "Temas": [{"tema": "Convenio eléctrico", "estado": "En curso", "descripcion": "En escribanía.", "orden": "1"}],
        "Preguntas": [{"pregunta": "¿Cuándo me entregan la posesión?", "respuesta": "**Sin fecha** todavía.", "orden": "1"},
                      {"pregunta": "¿Puedo alquilar mi lote?", "respuesta": "Sí.", "orden": "2"}],
        "Aportes": [{"titulo": "Impulsión cloacal", "valor": "Ejecutada", "descripcion": "Obra complementaria.",
                     "publicar": "SI"}, {"titulo": "Oculto", "publicar": "NO"}],
        "Acciones": [{"titulo": "Trabajá con un profesional", "texto": "Es condición.", "orden": "1"}],
        "Fotos": [{"foto_url": "DRIVE:1YEC7T5N2P1L_6kKGPMAtneRPapvOINja", "publicar": "SI", "fecha": "2026-10-07",
                   "descripcion": "Drone.", "rubro": "Aéreo"},
                  {"foto_url": "DRIVE:16AlvEjD1_nO1N61sRZdxbPPhb97NSmoq", "publicar": "NO", "fecha": "2026-10-07"}],
    }
    anterior = {"barrio": "Orígenes", "faq": [{"pregunta": "¿Cuándo me entregan la posesión?", "claves": ["posesion", "x"]}],
                "fotos": [{"drive_id": "1YEC7T5N2P1L_6kKGPMAtneRPapvOINja", "texto": "Vista aérea mejorada."},
                          {"archivo": "cepe/a.jpg", "texto": "Del repo."}]}
    p = desde_panel(panel, anterior)
    assert p["barrio"] == "Orígenes" and p["localidad"] == "Soldini" and p["datos_al"] == "02/10/2026"
    assert p["avance"] == {"gestion": 90, "obra": 85, "gestion_texto": "Todo aprobado.", "obra_texto": "Agua terminada."}
    assert [b["titulo"] for b in p["bitacora"]] == ["Convenio en escribanía", "Lanzamos el panel"]
    assert p["bitacora"][0]["fecha"] == "02/10/2026" and p["bitacora"][0]["tipo"] == "critico"
    assert p["obra"] == [{"r": "Agua", "p": 100}, {"r": "Luz", "p": 0, "nota": "Pendiente."}]
    assert p["tramites"] == [{"nombre": "Convenio eléctrico", "estado": "en_tramite", "nota": "En escribanía."}]
    assert [x["estado"] for x in p["escritura"]["pasos"]] == ["actual", "pendiente"]
    assert p["faq"][0]["claves"] == ["posesion", "x"] and p["faq"][0]["respuesta"] == "Sin fecha todavía."
    assert "alquil" in p["faq"][1]["claves"]
    assert p["aportes"] == ["Impulsión cloacal (ejecutada): obra complementaria."]
    assert p["demora"]["texto"] == "Factores: Pandemia (2020): demoras. Inflación: subió. Hoy todo aprobado.", p["demora"]
    assert p["que_hacer"]["texto"] == "Mientras tanto, es condición.", p["que_hacer"]   # un solo paso: sin numerar
    assert [f.get("texto") for f in p["fotos"]] == ["Vista aérea mejorada."]
    assert [f.get("texto") for f in desde_panel(dict(panel, Fotos=[]), anterior)["fotos"]] == ["Del repo."]
    assert p["contacto"] == "Postventa Grupo Roma: 341 712-1804"

    ajustes = {"Orígenes": [{
        "motivo": "convenio firmado", "vence_si": r"bitacora: firm\w* (el )?convenio|tramite: convenio electrico = aprobado",
        "avance": {"gestion_texto": "Convenio firmado."},
        "bitacora_nueva": [{"fecha": "03/11/2026", "titulo": "Firmamos el convenio", "texto": "Listo."}],
        "temas": [{"titulo": "Convenio eléctrico", "texto": "Firmado."}],
        "tramites": [{"nombre": "Convenio eléctrico", "estado": "aprobado", "nota": "Firmado."}],
        "pasos": [{"nombre": "Convenio eléctrico", "estado": "hecho", "detalle": "Firmado."}],
        "faq": [{"pregunta": "¿Cuándo me entregan la posesión?", "respuesta": "Ahora sí."},
                {"pregunta": "¿Nueva?", "claves": ["nueva"], "respuesta": "R.", "agregar": True}]}]}
    a = aplicar_ajustes(p, ajustes)
    assert a["bitacora"][0]["titulo"] == "Firmamos el convenio" and a["avance"]["gestion_texto"] == "Convenio firmado."
    assert a["temas"][0]["texto"] == "Firmado." and a["tramites"][0]["estado"] == "aprobado"
    assert a["escritura"]["pasos"][0]["estado"] == "hecho" and a["faq"][0]["respuesta"] == "Ahora sí."
    assert a["faq"][-1] == {"pregunta": "¿Nueva?", "claves": ["nueva"], "respuesta": "R."}
    assert p["temas"][0]["texto"] == "En escribanía."                       # no toca el original
    # cuando el panel ya dice que se firmo, el ajuste deja de aplicarse solo
    panel2 = copy.deepcopy(panel)
    panel2["Bitacora"].append({"fecha": "2026-11-10", "titulo": "Firmamos el convenio con la Cooperativa", "texto": "."})
    b = aplicar_ajustes(desde_panel(panel2, anterior), ajustes)
    assert b["temas"][0]["texto"] == "En escribanía." and b["bitacora"][0]["fecha"] == "10/11/2026"
    assert _fecha("2026-07") == "07/2026" and _plano("a\n\n- **b:** c") == "a; b: c"
    print("portales_sync: OK")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    if "--selftest" in sys.argv:
        selftest()
    elif len(sys.argv) == 3:
        with open(sys.argv[1], encoding="utf-8") as fh:
            p = actualizar(json.load(fh), sys.argv[2])
        print(f"{sys.argv[2]}: datos al {p.get('datos_al')}, {len(p.get('faq', []))} preguntas, "
              f"{len(p.get('fotos', []))} fotos")
    else:
        print(__doc__)
