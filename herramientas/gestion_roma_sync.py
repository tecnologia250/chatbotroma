"""Trae los datos del tablero de Gestion (hubdeproyectos.github.io/dashboardRoma) y los
guarda en datos/gestion_roma.json para que el bot los use como informacion.

Abre la pagina publica en un navegador sin conexion a internet (solo el archivo), asi
toma exactamente lo que el tablero muestra, incluidos los ajustes que hace al cargar.
No usa la conexion en vivo del tablero con su planilla (esa tiene clave propia de
Gestion).

Uso:  python herramientas/gestion_roma_sync.py RUTA/index.html [salida.json]
"""
import asyncio
import datetime
import json
import pathlib
import sys

NOMBRES = ["PROJS", "PROJECT_META", "GESTION_DATA", "LEGALES_DATA", "LEGALES_TRANSVERSAL",
           "DOCUMENTACION_LEGAL_PROYECTOS", "ACCIONES_CEO", "CLIENTES", "ESTRATEGIA", "MODELOS",
           "LOCALIDAD_COORDS"]


async def extraer(html: pathlib.Path) -> dict:
    from playwright.async_api import async_playwright
    async with async_playwright() as p:
        nav = await p.chromium.launch()
        pag = await nav.new_page()
        errores = []
        pag.on("pageerror", lambda e: errores.append(str(e)[:200]))
        await pag.route("**/*", lambda r: r.continue_() if r.request.url.startswith("file://") else r.abort())
        await pag.goto(html.resolve().as_uri())
        await pag.wait_for_timeout(3000)
        out = {}
        for n in NOMBRES:
            out[n] = await pag.evaluate(f"typeof {n}!=='undefined' ? JSON.parse(JSON.stringify({n})) : null")
        out["NOVEDADES"] = await pag.evaluate("""[...document.querySelectorAll('.home-news-card')].map(c => {
            const t = (c.querySelector('.home-news-copy')?.innerText || '').split('\\n');
            return {etiqueta: (c.querySelector('.badge')?.innerText || '').replace(/^[^A-Za-z0-9]+/, '').trim(),
                    barrio: t[0], texto: t.slice(1).join(' ').trim()};
        })""")
        out["NOVEDADES_FECHA"] = await pag.evaluate("document.querySelector('.home-news-head span')?.innerText || ''")
        out["VERSION_TABLERO"] = await pag.evaluate("(document.title || '') + ' ' + ([...document.querySelectorAll('*')].map(e => e.childNodes.length === 1 && /Panel Interno v\\d+/.test(e.textContent) ? e.textContent.trim() : '').find(Boolean) || '')")
        await nav.close()
    faltan = [n for n in NOMBRES if out.get(n) in (None, [], {})]
    if not out.get("PROJS") or len(out["PROJS"]) < 5:
        raise SystemExit(f"El tablero no trajo proyectos (errores: {errores[:3]})")
    out["_fuente"] = {"url": "https://hubdeproyectos.github.io/dashboardRoma/",
                      "leido": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
                      "faltantes": faltan, "errores_pagina": errores[:5]}
    return out


def main():
    html = pathlib.Path(sys.argv[1])
    salida = pathlib.Path(sys.argv[2] if len(sys.argv) > 2 else "datos/gestion_roma.json")
    datos = asyncio.run(extraer(html))
    nuevo = json.dumps(datos, ensure_ascii=False, indent=1, sort_keys=True)
    viejo = salida.read_text(encoding="utf-8") if salida.exists() else ""
    sin_fecha = lambda s: "\n".join(x for x in s.splitlines() if '"leido"' not in x)   # noqa: E731
    if sin_fecha(nuevo) == sin_fecha(viejo):
        print("Sin cambios en el tablero de Gestion")
        return
    salida.parent.mkdir(parents=True, exist_ok=True)
    salida.write_text(nuevo, encoding="utf-8")
    print(f"Actualizado {salida}: {len(datos['PROJS'])} proyectos")


if __name__ == "__main__":
    main()
