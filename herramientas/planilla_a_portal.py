#!/usr/bin/env python3
"""
Planilla de un panel de propietarios (los nuevos: CEZA y los que siguen) -> portal del bot.

Los paneles nuevos leen una planilla de Google con hojas Config, Hitos, Obra, Novedades,
Fotos, Camino, Temas, Preguntas y "Qué podés hacer". Este script toma esa planilla
exportada a Excel y arma portales/<barrio>.json con lo mismo que ve el propietario
(solo las filas con "SI" en Mostrar / Publicar), pasando por portales_sync.desde_panel
como los demas barrios.

Uso:
    python herramientas/planilla_a_portal.py planilla.xlsx CEZA ceza
        (archivo exportado, nombre del barrio en el bot, nombre del json)
"""
import json
import os
import re
import sys

AQUI = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, AQUI)

import portales_sync  # noqa: E402

_ESTADOS = {"aprobado": "Aprobado", "en tramite": "En trámite", "en trámite": "En trámite",
            "proxima etapa": "Próxima etapa", "próxima etapa": "Próxima etapa", "punto critico": "Punto crítico"}


def _txt(v) -> str:
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    return str(v).strip()


def _filas(wb, hoja: str) -> list:
    if hoja not in wb.sheetnames:
        return []
    rows = [r for r in wb[hoja].iter_rows(values_only=True) if any(_txt(x) for x in r)]
    if not rows:
        return []
    cab = [_txt(x) for x in rows[0]]
    return [dict(zip(cab, (_txt(x) for x in r), strict=False)) for r in rows[1:] if _txt(r[0]).upper() != "EJEMPLO"]


def _si(fila: dict, *cols) -> bool:
    for c in cols:
        if c in fila:
            return fila[c].strip().lower() in ("si", "sí")
    return True


def _num(v: str) -> float:
    try:
        return float(str(v).replace("%", "").replace(",", "."))
    except ValueError:
        return 0.0


def _fecha_foto(f: str) -> str:
    """'2017' (fotos satelitales viejas) -> '01/2017', para que el bot las pueda ordenar."""
    f = (f or "").strip()
    return f"01/{f}" if re.fullmatch(r"\d{4}", f) else f


def _acciones(filas: list) -> list:
    """El bot las suma a "¿puedo construir?" como pasos para adelantar la casa: van las
    destacadas (o todas si no hay) y nunca las que mandan a Postventa o Administracion
    (el bot no ofrece contactos)."""
    filas = [f for f in filas if _si(f, "Mostrar")]
    if any(_si(f, "Destacado") for f in filas if "Destacado" in f):
        filas = [f for f in filas if _si(f, "Destacado")]
    filas = [f for f in filas if not re.search(r"postventa|administraci", f.get("Texto", "") + f.get("Título", ""), re.I)]
    return [{"orden": str(i), "titulo": f.get("Título"), "texto": f.get("Texto")} for i, f in enumerate(filas, 1)]


def planilla_a_panel(ruta: str) -> dict:
    """La planilla -> el mismo formato que los paneles le mandan al navegador."""
    import openpyxl
    wb = openpyxl.load_workbook(ruta, read_only=True, data_only=True)
    cfg = {f.get("Dato", ""): f.get("Valor", "") for f in _filas(wb, "Config")}
    orden = lambda f, i: _txt(f.get("Orden")) or str(i)   # noqa: E731
    panel = {
        "barrio": {"nombre": cfg.get("Barrio", ""), "localidad": cfg.get("Localidad", ""),
                   "fecha_datos": cfg.get("Actualizado", ""),
                   "avance_gestion": _num(cfg.get("Avance de gestión", 0)), "avance_obra": _num(cfg.get("Avance de obra", 0)),
                   "texto_gestion": cfg.get("Texto de gestión", ""), "texto_obra": cfg.get("Texto de obra", ""),
                   "camino_franja": cfg.get("Franja del camino", ""),
                   "hectareas": cfg.get("Hectáreas", ""), "lotes": cfg.get("Lotes", "")},
        # el aviso de que se lanzo el panel no es una novedad del barrio para contar por WhatsApp
        "Bitacora": [{"fecha": f.get("Fecha"), "titulo": f.get("Título"), "texto": f.get("Texto")}
                     for f in _filas(wb, "Novedades") if _si(f, "Publicar")
                     and not re.search(r"panel\s+de\s+propietarios", f.get("Título", ""), re.I)],
        "Obra": [{"orden": str(i), "rubro": f.get("Rubro"), "avance": _num(f.get("Avance %", 0)),
                  "nota": "" if f.get("Texto para propietarios", "").lower() == "pendiente" else f.get("Texto para propietarios")}
                 for i, f in enumerate(_filas(wb, "Obra"), 1) if _si(f, "Mostrar")],
        "Tramites": [{"orden": orden(f, i), "tramite": f.get("Hito"),
                      "estado": _ESTADOS.get(f.get("Estado", "").lower(), f.get("Estado")),
                      "fecha": f.get("Fecha"), "descripcion": f.get("Texto para propietarios")}
                     for i, f in enumerate(_filas(wb, "Hitos"), 1) if _si(f, "Mostrar")],
        "Camino": [{"orden": orden(f, i), "paso": f.get("Paso"), "estado": f.get("Estado"),
                    "descripcion": f.get("Descripción")} for i, f in enumerate(_filas(wb, "Camino"), 1)],
        "Temas": [{"orden": orden(f, i), "tema": f.get("Tema"), "estado": f.get("Estado"),
                   "descripcion": f.get("Descripción"), "impacto": f.get("Impacto")}
                  for i, f in enumerate(_filas(wb, "Temas"), 1) if _si(f, "Mostrar")],
        "Preguntas": [{"orden": orden(f, i), "pregunta": f.get("Pregunta"), "respuesta": f.get("Respuesta")}
                      for i, f in enumerate(_filas(wb, "Preguntas"), 1) if _si(f, "Mostrar")],
        "Acciones": _acciones(_filas(wb, "Qué podés hacer")),
        "Aportes": [{"orden": orden(f, i), "titulo": f.get("Título"), "valor": f.get("Valor"),
                     "descripcion": f.get("Descripción"), "publicar": "si" if _si(f, "Mostrar") else "no"}
                    for i, f in enumerate(_filas(wb, "Aportes"), 1)],
        "Fotos": [{"fecha": _fecha_foto(f.get("Fecha")), "rubro": f.get("Rubro"), "descripcion": f.get("Descripción"),
                   "foto_url": f.get("Foto (link)"), "publicar": "si" if _si(f, "Publicar") else "no"}
                  for f in _filas(wb, "Fotos")],
    }
    return panel


def a_portal(ruta: str, barrio: str, anterior: dict | None = None) -> dict:
    panel = planilla_a_panel(ruta)
    portal = portales_sync.desde_panel(panel, dict(anterior or {}, barrio=barrio))
    b = panel["barrio"]
    datos = {}
    if b.get("hectareas"):
        datos["hectareas"] = b["hectareas"]
    if re.fullmatch(r"\d+", str(b.get("lotes") or "")):
        datos["lotes"] = int(b["lotes"])
    if datos:
        portal["datos"] = datos
    return portal


if __name__ == "__main__":
    if len(sys.argv) < 4:
        sys.exit(__doc__)
    ruta, barrio, nombre = sys.argv[1:4]
    destino = os.path.join(AQUI, "portales", f"{nombre}.json")
    anterior = json.load(open(destino, encoding="utf-8")) if os.path.exists(destino) else None
    portal = a_portal(ruta, barrio, anterior)
    with open(destino, "w", encoding="utf-8") as f:
        json.dump(portal, f, ensure_ascii=False, indent=1)
    print(f"{destino}: {len(portal.get('tramites', []))} trámites, {len(portal.get('obra', []))} rubros, "
          f"{len(portal.get('bitacora', []))} novedades, {len(portal.get('fotos', []))} fotos, "
          f"{len(portal.get('faq', []))} preguntas")
