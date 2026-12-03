#!/usr/bin/env python3
"""
Datos de obra y gestion de cada barrio, del tablero de Gestion de Grupo Roma
(https://hubdeproyectos.github.io/dashboardRoma/), para que el chatbot de WhatsApp
pueda responder consultas de avance.

De donde salen, en este orden:
  1. datos/gestion_roma.json: lo que el tablero MUESTRA (con los ajustes que hace al
     cargar). Lo actualiza sola la tarea "datos de gestion" de GitHub. Ver gestion_roma.py.
  2. Si ese archivo falta o esta roto: el HTML del tablero, leido directo (sin los
     ajustes de carga, asi que algunos porcentajes pueden ser los de antes).

Uso:
    python panel_sync.py                  # imprime todos los proyectos (JSON)
    python panel_sync.py "Campo Madero"   # busca proyecto por nombre/ubicacion
    python panel_sync.py --selftest
"""
import json
import logging
import re
import html as htmlmod
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.request

logger = logging.getLogger("chatbot")

PANEL_URL = "https://hubdeproyectos.github.io/dashboardRoma/"   # antes: marianottzz.github.io/dashboardgeneral


def fetch_html(url: str = PANEL_URL) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "GrupoRomaBot/1.0"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return r.read().decode("utf-8")


def extract_array_literal(js_src: str, var_name: str, abre: str = "[") -> str:
    """Aisla el literal `var_name = [...]` (o `{...}` con abre="{") contando
    brackets, respetando strings."""
    cierra = {"[": "]", "{": "}"}[abre]
    m = re.search(rf"\b{var_name}\s*=\s*" + re.escape(abre), js_src)
    if not m:
        raise ValueError(f"No se encontro '{var_name}' en el script")
    start = m.end() - 1  # posicion del bracket de apertura
    depth = 0
    in_str = None
    i = start
    while i < len(js_src):
        c = js_src[i]
        if in_str:
            if c == "\\":
                i += 2
                continue
            if c == in_str:
                in_str = None
        elif c in "\"'":
            in_str = c
        elif c == abre:
            depth += 1
        elif c == cierra:
            depth -= 1
            if depth == 0:
                return js_src[start:i + 1]
        i += 1
    raise ValueError(f"No se encontro el cierre de '{var_name}'")


def js_literal_to_json(js_array_literal: str):
    """Literal de JS (claves sin comillas, comas finales) -> datos de Python.
    Primero con json5 (Python puro, no depende de nada instalado en el servidor);
    si no puede, con Node como parser real de JS."""
    try:
        import json5
        txt = js_array_literal.strip()
        if txt.startswith("(") and txt.endswith(")"):
            txt = txt[1:-1]
        return json5.loads(txt)
    except Exception as e:
        logger.warning(f"json5 no pudo leer el panel ({e}); pruebo con Node")
    return _js_literal_con_node(js_array_literal)


def _js_literal_con_node(js_array_literal: str):
    """Usa Node como parser real de JS."""
    proc = subprocess.run(
        ["node", "-e", "process.stdout.write(JSON.stringify(eval(require('fs').readFileSync(0,'utf8'))))"],
        input=js_array_literal,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"Node fallo al parsear: {proc.stderr}")
    return json.loads(proc.stdout)


CACHE_TTL = 5 * 60  # el panel se actualiza a mano: no hace falta bajarlo en cada mensaje
_cache = {"t": 0.0, "html": None}
_cache_lock = threading.Lock()


def _html_cacheado() -> str:
    with _cache_lock:
        if _cache["html"] is None or time.time() - _cache["t"] > CACHE_TTL:
            _cache["html"] = fetch_html()
            _cache["t"] = time.time()
        return _cache["html"]


def _fecha_tablero(f: str) -> str:
    m = re.search(r"(\d{2})\D(\d{2})\D(\d{4})", f or "")
    return f"{m.group(1)}/{m.group(2)}/{m.group(3)}" if m else ""


def _desde_guardado():
    """Proyectos desde datos/gestion_roma.json (copias, asi nadie modifica el original),
    o None si no esta."""
    import copy

    import gestion_roma
    d = gestion_roma.datos()
    if not d.get("PROJS"):
        return None
    proyectos = copy.deepcopy(d["PROJS"])
    meta = d.get("PROJECT_META") or {}
    fecha = _fecha_tablero(d.get("NOVEDADES_FECHA", ""))
    novedades = {}
    for n in d.get("NOVEDADES") or []:
        pid = gestion_roma.proyecto_id(n.get("barrio", "")) or gestion_roma.proyecto_id(n.get("etiqueta", ""))
        if pid and n.get("texto"):
            novedades.setdefault(pid, {"fecha": fecha, "texto": n["texto"]})
    for p in proyectos:
        for k, v in (meta.get(p.get("id")) or {}).items():
            p.setdefault(k, copy.deepcopy(v))
        if p.get("id") in novedades:
            p["novedad"] = novedades[p["id"]]
    return proyectos


def get_projects(html: str | None = None) -> list:
    """Proyectos del tablero. A cada uno le suma lo de PROJECT_META (ej. el
    resumen de gestion) y la ultima novedad publicada, si la hay."""
    if html is None:
        try:
            guardado = _desde_guardado()
        except Exception as e:
            logger.error(f"No se pudo usar el tablero guardado: {e}")
            guardado = None
        if guardado:
            return guardado
    html = html or _html_cacheado()
    script_match = re.search(r"<script>(.*)</script>", html, re.DOTALL)
    if not script_match:
        raise ValueError("No se encontro el <script> del panel")
    js = script_match.group(1)
    proyectos = js_literal_to_json(extract_array_literal(js, "PROJS"))
    try:
        meta = js_literal_to_json("(" + extract_array_literal(js, "PROJECT_META", "{") + ")")
    except Exception:
        meta = {}
    novedades = get_novedades(html)
    for p in proyectos:
        for k, v in (meta.get(p.get("id")) or {}).items():
            p.setdefault(k, v)
        if p.get("nombre") in novedades:
            p["novedad"] = novedades[p["nombre"]]
    return proyectos


def _texto(fragmento: str) -> str:
    return re.sub(r"\s+", " ", htmlmod.unescape(re.sub(r"<[^>]+>", " ", fragmento))).strip()


def get_novedades(html: str) -> dict:
    """{nombre del proyecto: {"fecha": "22/07/2026", "texto": ...}} de la seccion
    "Novedades" del panel."""
    seccion = re.search(r'class="home-news"(.*?)class="home-news-grid"', html, re.DOTALL)
    if not seccion:
        return {}
    f = re.search(r"(\d{2})\D(\d{2})\D(\d{4})", _texto(seccion.group(1)))
    fecha = f"{f.group(1)}/{f.group(2)}/{f.group(3)}" if f else ""
    out = {}
    for nombre, cuerpo in re.findall(
            r'class="home-news-copy"[^>]*>\s*<strong>(.*?)</strong>(.*?)</div>', html, re.DOTALL):
        # la seccion aparece mas de una vez en la pagina (inicio e informe): vale la primera
        out.setdefault(_texto(nombre), {"fecha": fecha, "texto": _texto(cuerpo)})
    return out


# ponytail: apodos a mano que usan los clientes y no coinciden con nombre/localidad
# del panel. Los mas especificos van primero (se revisan en orden y gana el primero
# que aparezca en el mensaje). Sumar una linea aca cada vez que aparezca un caso nuevo.
ALIASES = {
    "comunidad evolutiva zavalla": "CEZA",
    "comunidad evolutiva pueblo esther": "CEPE",
    "comunidad evolutiva": "CEPE",  # generico, sin localidad aclarada
}


def _sin_acentos(s: str) -> str:
    """La gente escribe rapido por WhatsApp y se come los acentos ('Origenes' en
    vez de 'Orígenes'), asi que comparamos ignorando tildes."""
    return unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode("ascii")


def _match(campo: str, mensaje: str) -> bool:
    """True si `campo` (nombre o localidad de un proyecto) aparece como palabra
    completa dentro del mensaje del cliente (sin importar tildes)."""
    campo = _sin_acentos(campo.strip().lower())
    if not campo:
        return False
    return re.search(r"(?<!\w)" + re.escape(campo) + r"(?!\w)", mensaje) is not None


def _palabra_clave(nombre: str) -> str:
    """Ultima palabra significativa del nombre (ej. 'naranjo' de 'El Naranjo 1'),
    para reconocer menciones sin el numero de etapa."""
    palabras = [w for w in nombre.lower().split() if w not in ("el", "la", "de", "los", "las") and not w.isdigit()]
    return palabras[-1] if palabras else nombre.lower()


def find_project(query: str, projects: list) -> list:
    """Busca que proyecto(s) menciona un mensaje de cliente (frase completa, no
    solo el nombre pelado). El nombre/localidad del proyecto tiene que aparecer
    DENTRO del mensaje, no al reves."""
    q = _sin_acentos(query.lower())

    for alias, nombre_real in ALIASES.items():
        if _sin_acentos(alias) in q:
            return [p for p in projects if p.get("nombre", "").lower() == nombre_real.lower()]

    matches = [p for p in projects if _match(p.get("nombre", ""), q) or _match(p.get("loc", ""), q)]
    if matches:
        return matches

    # segundo intento, mas laxo: palabra clave del nombre sin articulo ni numero
    # de etapa (ej. "naranjo" reconoce tanto El Naranjo 1 como El Naranjo 2).
    return [p for p in projects if _match(_palabra_clave(p.get("nombre", "")), q)]


def format_status(p: dict) -> str:
    lines = [f"*{p['nombre']}* ({p.get('loc', '')})"]
    lines.append(f"Gestion: {p.get('avanceGestion', '?')}% - Obra: {p.get('avanceObra', '?')}%")
    if p.get("urgente"):
        lines.append("URGENTE")
    if p.get("entrega"):
        lines.append(f"Entrega: {p['entrega']}")
    if p.get("nota"):
        lines.append(p["nota"])
    for rubro in p.get("obra", []):
        marca = "OK" if rubro.get("p") == 100 else f"{rubro.get('p', '?')}%"
        lines.append(f"  - {rubro.get('r', '')}: {marca} ({rubro.get('nota', '')})")
    return "\n".join(lines)


def selftest():
    fake_script = '''
    otherVar = 1;
    PROJS = [
      {id:"X1", nombre:"Proyecto Test", loc:"Rosario", avanceGestion:50, avanceObra:20, urgente:true, nota:"Nota con \\"comillas\\" y emoji"},
      {id:"X2", nombre:"CEPE", loc:"Pueblo Esther", avanceGestion:90, avanceObra:80, urgente:false, nota:""},
      {id:"X3", nombre:"CEZA", loc:"Zavalla", avanceGestion:60, avanceObra:30, urgente:false, nota:""},
      {id:"X4", nombre:"El Naranjo 1", loc:"Ibarlucea", avanceGestion:96, avanceObra:96, urgente:true, nota:""},
      {id:"X5", nombre:"El Naranjo 2", loc:"Ibarlucea", avanceGestion:65, avanceObra:62, urgente:true, nota:""},
    ];
    OTHER = [1,2,3];
    '''
    fake_script += '''
    PROJECT_META = {
      X2: {gestionResumen:"Cierre de convenios {y} [cosas]", pii:["1"]},
    };
    '''
    noticias = ('<div class="home-news"><div class="section-hdr home-news-head">Novedades'
                '<span>22·07·2026</span></div><div class="home-news-grid">'
                '<div class="home-news-card"><span class="badge">CEPE</span><div class="home-news-copy">'
                '<strong>CEPE</strong>La EPE aprob&oacute; el proyecto.</div></div></div></div>'
                '<div class="otra">x</div>')
    fake_html = f"<html>{noticias}<script>{fake_script}</script></html>"
    projects = get_projects(fake_html)
    cepe = projects[1]
    assert cepe["gestionResumen"] == "Cierre de convenios {y} [cosas]"
    assert cepe["novedad"] == {"fecha": "22/07/2026", "texto": "La EPE aprobó el proyecto."}
    assert "novedad" not in projects[0]
    assert len(projects) == 5
    assert projects[0]["nombre"] == "Proyecto Test"
    assert projects[0]["urgente"] is True
    found = find_project("rosario", projects)
    assert len(found) == 1
    text = format_status(found[0])
    assert "URGENTE" in text

    # mensaje real de cliente (frase completa, no solo el nombre pelado)
    frase = find_project("Buenas hay novedades con campo Madero 1 ?", projects)
    assert frase == []  # no existe "campo madero" en este set de prueba, no debe inventar nada

    frase2 = find_project("Hola queria saber como viene mi lote en Zavalla, gracias", projects)
    assert len(frase2) == 1 and frase2[0]["nombre"] == "CEZA"

    # alias mas especifico gana sobre el generico
    alias_zavalla = find_project("cuando entrega mi lote de comunidad evolutiva zavalla", projects)
    assert len(alias_zavalla) == 1 and alias_zavalla[0]["nombre"] == "CEZA"

    alias_generico = find_project("cuando entrega mi lote de comunidad evolutiva", projects)
    assert len(alias_generico) == 1 and alias_generico[0]["nombre"] == "CEPE"

    # mencion ambigua sin numero de etapa: matchea ambas variantes
    ambiguo = find_project("como viene lo del naranjo?", projects)
    assert {p["nombre"] for p in ambiguo} == {"El Naranjo 1", "El Naranjo 2"}

    # sin acentos, como suele escribir la gente
    sin_tilde = find_project("hola como viene mi lote en pueblo esther", [
        {"id": "X6", "nombre": "Orígenes", "loc": "Soldini", "avanceGestion": 1, "avanceObra": 1}
    ])
    assert sin_tilde == []  # no debe inventar matches falsos
    con_tilde_en_nombre = find_project("hola queria consultar por origenes", [
        {"id": "X6", "nombre": "Orígenes", "loc": "Soldini", "avanceGestion": 1, "avanceObra": 1}
    ])
    assert len(con_tilde_en_nombre) == 1

    # el tablero guardado (datos/gestion_roma.json): lo que muestra, con sus ajustes de carga
    import gestion_roma
    if gestion_roma.datos().get("PROJS"):
        reales = get_projects()
        por_nombre = {p["nombre"]: p for p in reales}
        for nombre in ("CEPE", "Campo Madero", "El Naranjo 1", "El Naranjo 2", "Orígenes", "CEZA", "Clos del Este",
                       "Campo Madero 2", "Vitta", "Vitta Río", "Foresta", "Los Muchachos", "Tierra de Autores"):
            assert nombre in por_nombre, nombre        # los nombres que usa clientes.PROYECTO_PANEL
        assert all(p.get("gestionResumen") for p in reales if p["id"] in ("CEPE", "CM", "CZ"))
        assert por_nombre["El Naranjo 1"].get("novedad"), "la novedad de El Naranjo 1 no se cruzo"
        reales[0]["obra"] = []   # es una copia: no toca el guardado
        assert get_projects()[0]["obra"] or not gestion_roma.datos()["PROJS"][0].get("obra")

    logger.info("selftest OK")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    if len(sys.argv) > 1 and sys.argv[1] == "--selftest":
        selftest()
        sys.exit(0)
    all_projects = get_projects()
    if len(sys.argv) > 1:
        matches = find_project(sys.argv[1], all_projects)
        if not matches:
            print(f"No se encontraron proyectos para '{sys.argv[1]}'")
        for p in matches:
            print(format_status(p))
            print()
    else:
        print(json.dumps(all_projects, indent=2, ensure_ascii=False))
