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
import re
import subprocess
import sys
import urllib.request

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
# del panel. Sumar una linea aca cada vez que aparezca un caso nuevo.
ALIASES = {
    "comunidad evolutiva": "CEPE",
}


def find_project(query: str, projects: list) -> list:
    q = query.lower()
    for alias, nombre_real in ALIASES.items():
        if alias in q:
            q = nombre_real.lower()
            break
    return [p for p in projects if q in p.get("nombre", "").lower() or q in p.get("loc", "").lower()]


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
    ];
    OTHER = [1,2,3];
    '''
    fake_html = f"<html><script>{fake_script}</script></html>"
    projects = get_projects(fake_html)
    assert len(projects) == 2
    assert projects[0]["nombre"] == "Proyecto Test"
    assert projects[0]["urgente"] is True
    found = find_project("rosario", projects)
    assert len(found) == 1
    text = format_status(found[0])
    assert "URGENTE" in text

    alias_found = find_project("cuando entrega mi lote de comunidad evolutiva", projects)
    assert len(alias_found) == 1
    assert alias_found[0]["nombre"] == "CEPE"

    print("selftest OK")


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
