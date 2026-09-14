#!/usr/bin/env python3
"""
Descarga el panel interno de Grupo Roma y extrae los datos de obras (PROJS)
embebidos en el HTML, para que el chatbot de WhatsApp pueda responder
consultas de avance sin scrapear la interfaz visual.

Uso:
    python panel_sync.py                  # imprime todos los proyectos (JSON)
    python panel_sync.py "Campo Madero"   # busca proyecto por nombre/ubicacion
    python panel_sync.py --selftest
"""
import json
import logging
import re
import subprocess
import sys
import unicodedata
import urllib.request

logger = logging.getLogger("chatbot")

PANEL_URL = "https://marianottzz.github.io/dashboardgeneral/"


def fetch_html(url: str = PANEL_URL) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "GrupoRomaBot/1.0"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return r.read().decode("utf-8")


def extract_array_literal(js_src: str, var_name: str) -> str:
    """Aisla el literal `var_name = [...]` contando brackets, respetando strings."""
    m = re.search(rf"\b{var_name}\s*=\s*\[", js_src)
    if not m:
        raise ValueError(f"No se encontro '{var_name}' en el script")
    start = m.end() - 1  # posicion del '['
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
        elif c == "[":
            depth += 1
        elif c == "]":
            depth -= 1
            if depth == 0:
                return js_src[start:i + 1]
        i += 1
    raise ValueError(f"No se encontro el cierre de '{var_name}'")


def js_literal_to_json(js_array_literal: str) -> list:
    """Usa Node (ya instalado) como parser real de JS en vez de reinventar uno en Python."""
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


def get_projects(html: str | None = None) -> list:
    html = html or fetch_html()
    script_match = re.search(r"<script>(.*)</script>", html, re.DOTALL)
    if not script_match:
        raise ValueError("No se encontro el <script> del panel")
    literal = extract_array_literal(script_match.group(1), "PROJS")
    return js_literal_to_json(literal)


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
    fake_html = f"<html><script>{fake_script}</script></html>"
    projects = get_projects(fake_html)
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
