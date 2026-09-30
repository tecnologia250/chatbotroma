#!/usr/bin/env python3
"""
Padron de clientes de Grupo Roma. Identifica al cliente por barrio (proyecto) +
nombre y apellido del titular para que el bot de WhatsApp lo salude por su
nombre y le pase el avance de SU obra.

Fuente: data_clients.xlsx (mismo formato que 'data clients.xlsx' original).
Para actualizar el padron, reemplazar ese archivo y listo.

Uso:
    python clientes.py "campo madero" 45 G
    python clientes.py --selftest
"""
import logging
import os
import re
import sys
import unicodedata
from functools import lru_cache

logger = logging.getLogger("chatbot")

XLSX_PATH = os.path.join(os.path.dirname(__file__), "data_clients.xlsx")

# Proyecto tal como figura en el Excel  ->  nombre del proyecto en el panel de
# obra (panel_sync). None = el panel todavia no tiene ese proyecto: al cliente
# lo identificamos igual pero no hay % de avance para darle.
# ATENCION: revisar las marcadas con (?) -- no estaba claro el equivalente.
PROYECTO_PANEL = {
    "COMUNIDAD EVOLUTIVA - PUEBLO ESTHER": "CEPE",
    "LOS MUCHACHOS - PIÑERO": "Los Muchachos",
    "CAMPO MADERO - IBARLUCEA": "Campo Madero",
    "EL NARANJO 2 - IBARLUCEA": "El Naranjo 2",
    "TIERRA DE AUTORES - PUEBLO ESTHER": "Tierra de Autores",
    "COMUNIDAD EVOLUTIVA - ZAVALLA": "CEZA",
    "Clos del Este 1 / Ciudades del Vino": "Clos del Este",
    "EL NARANJO - IBARLUCEA": "El Naranjo",
    "ORIGENES - SOLDINI": "Orígenes",
    "CAMPO MADERO 2 - IBARLUCEA": "Campo Madero 2",
    "CAMPO MADERO 2 - ROMA": "Campo Madero 2",       # (?)
    "COMUNIDAD EVOLUTIVA - ROMA": "CEPE",            # (?)
    "VITTA - GENERAL LAGOS": "Vitta",
    "VITTA RIO - GENERAL LAGOS": "Vitta Río",
    "Vita Norte": "Vitta Norte",
    "ORIGENES - ROMA": "Orígenes",                   # (?) puede ser Orígenes 2
    "FORESTA": "Foresta",
    "VITTA URBANO": None,
    "ECO PUEBLO": None,
    "LOCALES ECOPUEBLO": None,
    "Lomas del Parana": None,
    "ROMA MANAGEMENT": None,
    "PEREZ": None,
}

# Frases con las que un cliente nombraria cada proyecto. Gana la mas larga que
# aparezca en el mensaje; si empatan (ej. "campo madero" sin numero) quedan todos
# los candidatos y el nombre del titular decide a cual pertenece. Por eso las
# variantes de un mismo barrio comparten la frase generica. Sumar frases cuando
# el bot no reconozca un caso real.
TRIGGERS = {
    "CAMPO MADERO 2 - IBARLUCEA": ["campo madero 2", "campo madero ii", "campo madero"],
    "CAMPO MADERO 2 - ROMA": ["campo madero 2 roma", "campo madero 2", "campo madero"],
    "CAMPO MADERO - IBARLUCEA": ["campo madero 1", "campo madero i", "campo madero"],
    "EL NARANJO 2 - IBARLUCEA": ["el naranjo 2", "naranjo 2", "el naranjo", "naranjo"],
    "EL NARANJO - IBARLUCEA": ["el naranjo 1", "naranjo 1", "el naranjo", "naranjo"],
    "COMUNIDAD EVOLUTIVA - ZAVALLA": ["comunidad evolutiva zavalla", "evolutiva zavalla", "ceza",
                                      "comunidad evolutiva", "evolutiva"],
    "COMUNIDAD EVOLUTIVA - ROMA": ["comunidad evolutiva roma", "evolutiva roma",
                                   "comunidad evolutiva", "evolutiva"],
    "COMUNIDAD EVOLUTIVA - PUEBLO ESTHER": ["comunidad evolutiva pueblo esther", "evolutiva pueblo esther",
                                            "cepe", "comunidad evolutiva", "evolutiva"],
    "TIERRA DE AUTORES - PUEBLO ESTHER": ["tierra de autores"],
    "LOS MUCHACHOS - PIÑERO": ["los muchachos", "muchachos"],
    "Clos del Este 1 / Ciudades del Vino": ["clos del este", "ciudades del vino", "clos"],
    "ORIGENES - SOLDINI": ["origenes soldini", "origenes"],
    "ORIGENES - ROMA": ["origenes roma", "origenes"],
    "VITTA RIO - GENERAL LAGOS": ["vitta rio", "vita rio", "vitta", "vita"],
    "Vita Norte": ["vitta norte", "vita norte", "vitta", "vita"],
    "VITTA URBANO": ["vitta urbano", "vita urbano", "vitta", "vita"],
    "VITTA - GENERAL LAGOS": ["vitta 1", "vita 1", "vitta general lagos", "vitta", "vita"],
    "LOCALES ECOPUEBLO": ["locales ecopueblo", "locales eco pueblo"],
    "ECO PUEBLO": ["eco pueblo", "ecopueblo"],
    "Lomas del Parana": ["lomas del parana", "lomas"],
    "FORESTA": ["foresta"],
    "ROMA MANAGEMENT": ["roma management"],
    "PEREZ": [],
}


def _norm(s: str) -> str:
    """Minusculas, sin tildes, espacios colapsados (la gente escribe rapido)."""
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode("ascii")
    return re.sub(r"\s+", " ", s.lower()).strip()


def _celda(v) -> str:
    """openpyxl devuelve los numeros como float ('17.0'). Lote/Manzana/DNI son
    enteros conceptualmente, asi que sacamos el '.0' para poder comparar contra
    lo que escribe el cliente ('lote 17')."""
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v).strip()


@lru_cache(maxsize=1)
def _padron() -> list:
    """Lee el Excel una sola vez. Cada fila -> dict {columna: valor_str}."""
    from openpyxl import load_workbook

    wb = load_workbook(XLSX_PATH, read_only=True, data_only=True)
    ws = wb.active
    it = ws.iter_rows(values_only=True)
    header = [str(h).strip() if h is not None else "" for h in next(it)]
    filas = []
    for row in it:
        d = {header[i]: _celda(v) for i, v in enumerate(row) if i < len(header)}
        if d.get("Proyecto"):
            filas.append(d)
    wb.close()
    return filas


def _word_in(needle: str, haystack_norm: str) -> bool:
    n = _norm(needle)
    if not n:
        return False
    return re.search(r"(?<!\w)" + re.escape(n) + r"(?!\w)", haystack_norm) is not None


def match_proyectos(text: str) -> list:
    """Proyecto(s) del Excel que menciona el mensaje. Devuelve el de la frase mas
    larga que matchee; varios solo si empatan en longitud (ej. 'campo madero'
    solo, cuando existe Campo Madero y Campo Madero 2 -> se resuelve despues con
    el lote/manzana)."""
    t = _norm(text)
    hits = []  # (largo_frase, proyecto)
    for proyecto, frases in TRIGGERS.items():
        for frase in frases:
            if _word_in(frase, t):
                hits.append((len(frase), proyecto))
    if not hits:
        return []
    top = max(h[0] for h in hits)
    return sorted({p for n, p in hits if n == top})


_LOTE_RE = re.compile(
    r"\blote(?:\s+(?:n[oº°]?|nro|numero|num|es|el|la))*\s*[.\-:#]?\s*(\d{1,5}[a-z]?)\b", re.I)
_MZ_RE = re.compile(
    r"\b(?:manzana|mzna|mza|mz)(?:\s+(?:n[oº°]?|nro|numero|num|es|el|la))*\s*[.\-:#]?\s*([a-z]\d?|\d{1,3})\b", re.I)
# la manzana pegada al lote sin decir la palabra "manzana" (ej. "lote 129 G",
# "lote 170 5"): letra (+ opcional un digito, ej. "A2") o numero corto justo
# despues del lote.
_MZ_PEGADA_RE = re.compile(r"\s*[,:]?\s*([a-z]\d?|\d{1,3})\b", re.I)


def parse_lote_manzana(text: str):
    """(lote, manzana) que aparecen en el mensaje, o None cada uno si no estan.
    Pide la palabra 'lote'; para la manzana alcanza con 'manzana'/'mz' o, si ya
    hay lote, el valor pegado justo despues (letra o numero corto)."""
    t = _norm(text)
    lote_m = _LOTE_RE.search(t)
    mz_m = _MZ_RE.search(t)
    lote = lote_m.group(1).upper() if lote_m else None
    manzana = mz_m.group(1).upper() if mz_m else None
    if lote_m and not manzana:
        pegada = _MZ_PEGADA_RE.match(t, lote_m.end())
        if pegada:
            manzana = pegada.group(1).upper()
    return lote, manzana


def _k(v: str) -> str:
    return (v or "").strip().upper()


def buscar(proyectos, lote: str, manzana: str = None) -> list:
    lote = _k(lote)
    proyectos = set(proyectos)
    resultados = [r for r in _padron()
                  if r.get("Proyecto") in proyectos and _k(r.get("Lote")) == lote]
    if manzana:
        manzana = _k(manzana)
        resultados = [r for r in resultados if _k(r.get("Manzana")) == manzana]
    return resultados


# Particulas de apellidos/nombres compuestos que no identifican a nadie solas.
_PARTICULAS = {"de", "del", "la", "las", "los", "y", "da", "di", "van", "von"}


def _tokens(s: str) -> list:
    return [w for w in _norm(s).split() if w not in _PARTICULAS and len(w) > 1]


def buscar_por_nombre(proyectos, text: str) -> list:
    """Titulares de esos proyectos cuyo nombre Y apellido aparecen en el mensaje.
    Alcanza con un nombre y un apellido ('Juan Perez' para 'Juan Carlos Perez').
    Si hay varios, se quedan solo los que mas palabras coinciden, asi 'Juan
    Carlos Perez' desempata contra un 'Juan Pablo Perez' del mismo barrio."""
    t = _norm(text)
    proyectos = set(proyectos)
    puntuados = []
    for r in _padron():
        if r.get("Proyecto") not in proyectos:
            continue
        nom = sum(_word_in(w, t) for w in _tokens(r.get("Nombre", "")))
        ape = sum(_word_in(w, t) for w in _tokens(r.get("Apellido", "")))
        if nom and ape:
            puntuados.append((nom + ape, r))
    if not puntuados:
        return []
    top = max(p for p, _ in puntuados)
    return [r for p, r in puntuados if p == top]


def misma_persona(filas) -> bool:
    """True si todas las filas son del mismo titular (ej. una persona con dos
    lotes en el mismo barrio), aunque el DNI este vacio en alguna."""
    dnis = {re.sub(r"\D", "", r.get("DNI") or "") for r in filas} - {""}
    nombres = {(_norm(r.get("Nombre", "")), _norm(r.get("Apellido", ""))) for r in filas}
    return len(dnis) <= 1 and len(nombres) == 1


def panel_nombre(proyecto_excel: str):
    return PROYECTO_PANEL.get(proyecto_excel)


def selftest():
    global _padron
    fake = [
        {"Apellido": "Gomez", "Nombre": "Ana", "Proyecto": "CAMPO MADERO - IBARLUCEA", "Lote": "45", "Manzana": "G"},
        {"Apellido": "Perez", "Nombre": "Juan", "Proyecto": "CAMPO MADERO - IBARLUCEA", "Lote": "45", "Manzana": "G"},
        {"Apellido": "Lopez", "Nombre": "Eva", "Proyecto": "CAMPO MADERO 2 - IBARLUCEA", "Lote": "45", "Manzana": "G"},
        {"Apellido": "Diaz", "Nombre": "Leo", "Proyecto": "COMUNIDAD EVOLUTIVA - ZAVALLA", "Lote": "12", "Manzana": "A2"},
    ]
    orig = _padron
    _padron = lambda: fake
    try:
        assert match_proyectos("hola soy de campo madero 1") == ["CAMPO MADERO - IBARLUCEA"]
        assert match_proyectos("mi lote de campo madero 2") == ["CAMPO MADERO 2 - IBARLUCEA",
                                                                "CAMPO MADERO 2 - ROMA"]
        # sin numero: todas las variantes, despues decide el nombre del titular
        assert match_proyectos("juan perez, campo madero") == ["CAMPO MADERO - IBARLUCEA",
                                                               "CAMPO MADERO 2 - IBARLUCEA",
                                                               "CAMPO MADERO 2 - ROMA"]
        assert len(match_proyectos("soy de vitta")) == 4
        assert match_proyectos("vitta rio") == ["VITTA RIO - GENERAL LAGOS"]
        assert len(match_proyectos("el naranjo")) == 2
        assert len(match_proyectos("comunidad evolutiva")) == 3
        assert match_proyectos("comunidad evolutiva zavalla") == ["COMUNIDAD EVOLUTIVA - ZAVALLA"]
        assert match_proyectos("estoy en comunidad evolutiva pueblo esther") == ["COMUNIDAD EVOLUTIVA - PUEBLO ESTHER"]
        assert match_proyectos("hola que tal como andan") == []

        assert parse_lote_manzana("lote 45 manzana G") == ("45", "G")
        assert parse_lote_manzana("mi lote es el 45, mz A2") == ("45", "A2")
        assert parse_lote_manzana("manzana 3 lote 7") == ("7", "3")
        assert parse_lote_manzana("no tengo ni idea") == (None, None)
        assert parse_lote_manzana("lote 4a mz B") == ("4A", "B")
        assert parse_lote_manzana("los muchachos lote 129 G") == ("129", "G")
        assert parse_lote_manzana("lote 129, G") == ("129", "G")
        assert parse_lote_manzana("lote 170 5") == ("170", "5")
        assert parse_lote_manzana("lote 170, 5") == ("170", "5")
        assert parse_lote_manzana("lote 129") == ("129", None)  # sin manzana, no inventa

        assert len(buscar(["CAMPO MADERO - IBARLUCEA"], "45", "g")) == 2
        assert len(buscar(["CAMPO MADERO 2 - IBARLUCEA"], "45", "G")) == 1
        assert len(buscar(["COMUNIDAD EVOLUTIVA - ZAVALLA"], "12", "a2")) == 1
        assert buscar(["CAMPO MADERO - IBARLUCEA"], "999", "Z") == []

        cm = ["CAMPO MADERO - IBARLUCEA"]
        assert [r["Apellido"] for r in buscar_por_nombre(cm, "soy juan perez")] == ["Perez"]
        assert [r["Apellido"] for r in buscar_por_nombre(cm, "Pérez, Juan")] == ["Perez"]
        assert buscar_por_nombre(cm, "mi apellido es perez") == []   # falta el nombre
        assert buscar_por_nombre(cm, "juan") == []                   # falta el apellido
        assert buscar_por_nombre(cm, "eva lopez") == []              # es de otro barrio
        assert len(buscar_por_nombre(["CAMPO MADERO - IBARLUCEA", "CAMPO MADERO 2 - IBARLUCEA"],
                                     "eva lopez")) == 1
        # "campo madero" sin numero: el nombre lo ubica en la etapa correcta
        (eva,) = buscar_por_nombre(match_proyectos("eva lopez, campo madero"), "eva lopez, campo madero")
        assert eva["Proyecto"] == "CAMPO MADERO 2 - IBARLUCEA"

        homonimos = [
            {"Apellido": "Perez", "Nombre": "Juan Carlos", "Proyecto": "P", "DNI": "1"},
            {"Apellido": "Perez", "Nombre": "Juan Pablo", "Proyecto": "P", "DNI": "2"},
        ]
        _padron = lambda: homonimos
        assert len(buscar_por_nombre(["P"], "juan perez")) == 2
        assert not misma_persona(buscar_por_nombre(["P"], "juan perez"))
        assert [r["DNI"] for r in buscar_por_nombre(["P"], "juan pablo perez")] == ["2"]
        assert misma_persona([homonimos[0], dict(homonimos[0], Lote="9")])

        assert panel_nombre("CAMPO MADERO - IBARLUCEA") == "Campo Madero"
        assert panel_nombre("ECO PUEBLO") is None
    finally:
        _padron = orig
    logger.info("selftest OK")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    if len(sys.argv) > 1 and sys.argv[1] == "--selftest":
        selftest()
        sys.exit(0)
    if len(sys.argv) >= 4:
        proys = match_proyectos(sys.argv[1]) or list(PROYECTO_PANEL)
        for r in buscar(proys, sys.argv[2], sys.argv[3]):
            print(f"{r.get('Apellido')}, {r.get('Nombre')} | {r.get('Proyecto')} "
                  f"| lote {r.get('Lote')} mz {r.get('Manzana')} | panel: {panel_nombre(r.get('Proyecto'))}")
    else:
        print(__doc__)
