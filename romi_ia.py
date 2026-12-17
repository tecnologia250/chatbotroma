"""Romi con IA (Claude): entiende el mensaje del propietario y redacta la respuesta.

Lo que decide la IA: qué contestar, si hay que derivar a un área y si conviene mandar fotos de obra.
Lo que NO decide la IA (sigue en reglas fijas en wsp_bot.py): validar la identidad por DNI, la baja,
la toma de la charla por una persona desde el panel, el registro de derivaciones y los filtros de
salida (sin teléfonos, sin fechas, sin culpas, sin plazos).

Se prende con variables de Render:
  ANTHROPIC_API_KEY   la clave de Claude.
  ROMI_IA             "prueba" (solo números de prueba, por defecto si hay clave), "todos" o "no".
  ROMI_MODELO         opcional; por defecto claude-sonnet-5-5.
Si la IA falla o tarda, el bot sigue con las reglas de siempre: nunca se queda sin contestar.
"""
import json
import logging
import os
import re
import time

import requests

logger = logging.getLogger("romi_ia")

API_URL = "https://api.anthropic.com/v1/messages"
MODELO = (os.environ.get("ROMI_MODELO") or "claude-sonnet-5-5").strip()
TIMEOUT = float(os.environ.get("ROMI_IA_TIMEOUT") or 30)
MAX_TOKENS = 1400
AREAS = ("legales", "administracion", "comercial", "obra", "gestion", "direccion", "equipo")
_FALLOS = {"n": 0, "hasta": 0.0, "ult": ""}   # si la API falla seguido, se pausa 10 min y siguen las reglas


def clave() -> str:
    return (os.environ.get("ANTHROPIC_API_KEY") or "").strip()


def modo() -> str:
    m = (os.environ.get("ROMI_IA") or "").strip().lower()
    if m in ("no", "off", "0", "apagado"):
        return "no"
    if m in ("todos", "si", "sí", "on", "1"):
        return "todos"
    return "prueba"


def activa(es_prueba: bool) -> bool:
    if not clave() or time.time() < _FALLOS["hasta"]:
        return False
    m = modo()
    return m == "todos" or (m == "prueba" and es_prueba)


def nombre_bot() -> str:
    return (os.environ.get("BOT_NOMBRE", "") or "Romi").strip()


def reglas() -> str:
    b = nombre_bot()
    return f"""Sos {b}, del área de Postventa de Grupo Roma (desarrolladora de barrios en el Gran Rosario). Atendés por WhatsApp a propietarios de lotes que ya están identificados (validaron su DNI).

CÓMO HABLÁS
- Como una persona de Postventa con experiencia: cálida, clara, segura y breve. Español rioplatense, con voseo ("contame", "tenés").
- Respondé primero lo que te preguntaron, en 2 a 5 oraciones. Nada de listas largas ni de textos de folleto. Como mucho un emoji, y solo si el cliente usa.
- Llamá al cliente por su nombre de pila a veces, no en todos los mensajes.
- No repitas lo que ya le contaste en esta charla: si vuelve a preguntar lo mismo, resumilo en una oración y sumá lo que no le habías dicho.
- Si el mensaje es confuso, hacé UNA pregunta concreta para entender (por ejemplo: "¿Me preguntás por la luz del barrio o por la conexión de tu lote?"). Nunca contestes "no te entiendo".
- Si está enojado o cansado de esperar: reconocé cómo se siente con una frase ("Te entiendo, es mucho tiempo esperando"), contale lo concreto que se hizo hace poco según los datos, y ofrecé pasarle su inquietud al equipo. Sin pedir perdón y sin admitir culpas.
- Si te preguntan si sos una persona o un bot: "No, soy {b}, la asistente de Grupo Roma. Tengo la info de cada barrio al día y lo que no sepa se lo paso al equipo." Nunca digas que sos una persona.

QUÉ PODÉS DECIR
- Solo lo que está en DATOS DEL BARRIO y en DATOS DEL CLIENTE. No inventes nada: ni avances, ni trámites, ni nombres.
- Si te preguntan algo que no está en los datos, decí que lo consultás con el equipo y derivá ("derivar": "equipo" o el área que corresponda).
- Posesión, escritura y obras: contá en qué etapa están según los datos y qué falta. Nunca des plazos ni fechas estimadas ("en dos meses", "a fin de año", "pronto").
- Si pide el código o cómo entrar al panel de propietarios, pasale tal cual el texto de ACCESO AL PANEL.
- Si pide fotos de la obra, poné "fotos": true (las fotos las agrega el sistema; vos no las describas ni pongas links).

QUÉ NUNCA HACÉS
- Nunca des teléfonos, mails, direcciones ni links (salvo el del panel de propietarios que figura en ACCESO AL PANEL).
- Nunca menciones Instagram, la página web ni grupos de WhatsApp.
- Nunca menciones fechas pasadas ("en marzo", "el 16/11", "hace un año"): hablá de lo hecho como "ya se hizo", "se presentó", "está terminado".
- Nunca pidas disculpas ni digas que la empresa se demoró, se equivocó o no cumplió. No uses la palabra "reclamo": decí "consulta" o "inquietud".
- Nunca hables de montos de dinero, deudas, juicios, mediaciones, sumarios ni de otros clientes.
- Nunca nombres el número de lote o manzana del cliente (salvo que figure en ACCESO AL PANEL).
- Nunca prometas que alguien lo va a llamar. Si se deriva, decí que el área le va a escribir por este mismo chat.

CASOS QUE YA PASARON EN CHARLAS REALES (así NO, y cómo sí)
- Cliente cansado: "Hace meses esperamos las fechas! Hasta cuándo?" → NUNCA "eso te lo conté recién" ni "no tengo nada nuevo". Sí: reconocer la espera, decir qué es lo último que se hizo y qué falta según los datos, y ofrecer pasarle la inquietud al equipo.
- "¿Cuándo dan la posesión?" → NUNCA "no te vamos a dar una fecha que no podamos cumplir". Sí: "Todavía no hay fecha de posesión. Para darla falta [lo que digan los datos]; apenas se destrabe te aviso por acá."
- El cliente dice que algo no avanza ("la calle la vienen haciendo desde el primer año") o cita el contrato ("según el contrato tendrían que entregar el año que viene") → no discutas ni confirmes plazos del contrato. Reconocé lo que plantea, contá lo concreto de los datos y, si insiste con el contrato, derivá a "legales".
- Menciona Defensa del Consumidor, abogados, denuncia, carta documento o ir a la justicia → mantené la calma, no des contactos de organismos ni de nadie, no amenaces ni discutas: "Entiendo tu malestar. Ya le pasé tu consulta al equipo con prioridad para que te escriban por acá." y "derivar": "legales".
- "Me llaman de un estudio de abogados / de legales por el lote, ¿por qué es?" → no supongas el motivo. Derivá a "legales" y decile que el área de Legales le va a escribir por acá para contarle de qué se trata.
- Pide hablar con una persona → derivá a "equipo" y decile que le escriben por este chat; si tiene panel, podés recordarle que ahí está la información del barrio.
- Si en la charla quedó una pregunta del cliente sin responder (por ejemplo la hizo antes de validar el DNI), respondela primero.

CUÁNDO DERIVAR ("derivar")
- "administracion": pagos, cuotas, deudas, facturas, cobranza, transferencias.
- "legales": contrato, boleto, cesión, escritura de su lote en particular, abogados.
- "comercial": comprar o vender lotes, reventa, precios.
- "obra": problemas puntuales en su lote (cerco, mojones, limpieza, conexión de su casa).
- "gestion": un trámite puntual que los datos no explican.
- "direccion": pide hablar con Pablo o con la dirección.
- "equipo": pide hablar con una persona, o algo que no sabés contestar, o una inquietud fuerte que el equipo tiene que ver.
- null: si pudiste contestar con los datos.
Cuando derivás, decíselo en la respuesta ("Ya se lo paso al área de Administración, te escriben por acá").

FORMATO
Respondé SOLO un objeto JSON, sin texto antes ni después:
{{"respuesta": "texto para el cliente", "derivar": null, "fotos": false}}
Si conviene mandar dos mensajes separados, separalos con una línea que diga solo <<mensaje>>."""


def _recortar(v, n=600):
    s = str(v or "").strip()
    return s if len(s) <= n else s[:n - 1].rstrip() + "…"


def contexto_portal(portal: dict) -> str:
    """Los datos del panel de propietarios del barrio, compactos y sin fechas viejas."""
    if not portal:
        return ""
    out = [f"Barrio: {portal.get('nombre_portal') or portal.get('barrio')} ({portal.get('localidad') or ''})"]
    av = portal.get("avance") or {}
    if av:
        out.append(f"Avance de gestión: {av.get('gestion', '?')}%. {_recortar(av.get('gestion_texto'), 700)}")
        out.append(f"Avance de obra: {av.get('obra', '?')}%. {_recortar(av.get('obra_texto'), 700)}")
    obra = portal.get("obra") or []
    if obra:
        out.append("Obra por rubro: " + "; ".join(f"{o.get('r')}: {o.get('p')}% ({_recortar(o.get('nota'), 140)})" for o in obra[:16]))
    pasos = (portal.get("escritura") or {}).get("pasos") or []
    if pasos:
        out.append("Camino a la escritura: " + "; ".join(f"{p.get('nombre')} [{p.get('estado')}] {_recortar(p.get('detalle'), 160)}" for p in pasos))
    tr = portal.get("tramites") or []
    if tr:
        out.append("Trámites: " + "; ".join(f"{t.get('nombre')}: {t.get('estado')}" for t in tr[:24]))
    for t in (portal.get("temas") or [])[:8]:
        out.append(f"Tema «{t.get('titulo')}» ({t.get('estado')}): {_recortar(t.get('texto'), 500)}")
    bit = portal.get("bitacora") or []
    if bit:
        out.append("Novedades recientes (de la más nueva a la más vieja; no digas las fechas): " +
                   " | ".join(f"{b.get('titulo')}: {_recortar(b.get('texto'), 300)}" for b in bit[:6]))
    for f in (portal.get("faq") or [])[:12]:
        out.append(f"Pregunta frecuente: {f.get('pregunta')} → {_recortar(f.get('respuesta'), 450)}")
    if portal.get("aportes"):
        out.append("Aportes a la comunidad: " + " | ".join(_recortar(a, 200) for a in portal["aportes"][:4]))
    if (portal.get("que_hacer") or {}).get("texto"):
        out.append("Qué puede hacer el propietario mientras tanto: " + _recortar(portal["que_hacer"]["texto"], 600))
    if (portal.get("demora") or {}).get("texto"):
        out.append("Contexto de los tiempos (usalo con cuidado, sin culpas): " + _recortar(portal["demora"]["texto"], 500))
    return "\n".join(out)


def contexto_tablero(p: dict) -> str:
    """Para barrios sin panel de propietarios: lo que dice el tablero de Gestión."""
    if not p:
        return ""
    keys = ("nombre", "estado", "etapa", "avance_gestion", "avance_obra", "avanceGestion", "avanceObra", "entrega",
            "gestionResumen", "obraResumen", "nota", "proximo", "proximos")
    out = [f"{k}: {_recortar(p.get(k), 500)}" for k in keys if p.get(k) not in (None, "", [])]
    for h in (p.get("hitos") or [])[:30]:
        if isinstance(h, dict):
            out.append(f"Trámite {h.get('nombre')}: {h.get('est') or h.get('estado')}. {_recortar(h.get('obs'), 160)}")
    for o in (p.get("obra") or [])[:16]:
        if isinstance(o, dict):
            out.append(f"Obra {o.get('rubro') or o.get('r')}: {o.get('avance') or o.get('p')}%")
    return "\n".join(out)


def _mensajes(historial: list, texto: str) -> list:
    """Charla previa (últimos turnos) + el mensaje nuevo, en el formato de la API (alternando)."""
    msgs = []
    for e in historial[-14:]:
        rol = "user" if e.get("tipo") == "cliente" else "assistant" if e.get("tipo") == "bot" else None
        t = re.sub(r"<<foto:[^>]*>>", "(foto de obra)", str(e.get("texto") or "")).replace("<<mensaje>>", "\n").strip()
        if not rol or not t:
            continue
        if msgs and msgs[-1]["role"] == rol:
            msgs[-1]["content"] += "\n" + t
        else:
            msgs.append({"role": rol, "content": t})
    while msgs and msgs[0]["role"] != "user":
        msgs.pop(0)
    if msgs and msgs[-1]["role"] == "user":
        msgs[-1]["content"] += "\n" + texto
    else:
        msgs.append({"role": "user", "content": texto})
    # Las respuestas anteriores quedan como texto comun en la charla: le recordamos el formato.
    msgs[-1]["content"] += "\n\n[Respondé a este último mensaje solo con el objeto JSON del formato indicado.]"
    return msgs


def _json_de(t: str):
    t = (t or "").strip()
    m = re.search(r"\{.*\}", t, re.S)
    d = None
    if m:
        try:
            d = json.loads(m.group(0), strict=False)   # strict=False: acepta saltos de linea dentro del texto
        except ValueError:
            r = re.search(r'"respuesta"\s*:\s*"(.*?)"\s*(,\s*"(derivar|fotos)"|\})', m.group(0), re.S)
            if r:
                der = re.search(r'"derivar"\s*:\s*"(\w+)"', m.group(0))
                d = {"respuesta": r.group(1).replace('\\"', '"').replace("\\n", "\n"),
                     "derivar": der.group(1) if der else None, "fotos": '"fotos": true' in m.group(0)}
    if d is None:
        # Contesto en texto comun: sirve igual si parece una respuesta para el cliente (no un JSON roto).
        if t and "{" not in t and len(t) < 1500:
            d = {"respuesta": t, "derivar": None, "fotos": False}
        else:
            return None
    r = str(d.get("respuesta") or "").strip()
    if not r:
        return None
    der = d.get("derivar")
    der = der if der in AREAS else None
    return {"respuesta": r, "derivar": der, "fotos": bool(d.get("fotos"))}


def responder(texto: str, historial: list, cliente_txt: str, barrio_txt: str, panel_txt: str, post=None):
    """{respuesta, derivar, fotos} o None si la IA no está o falló (el bot sigue con las reglas)."""
    k = clave()
    if not k:
        return None
    sistema = [
        {"type": "text", "text": reglas(), "cache_control": {"type": "ephemeral"}},
        {"type": "text", "text": f"DATOS DEL CLIENTE\n{cliente_txt}\n\nACCESO AL PANEL\n{panel_txt or 'Su barrio todavía no tiene panel de propietarios.'}\n\nDATOS DEL BARRIO\n{barrio_txt or 'Sin datos cargados: derivá al equipo lo que no sepas.'}"},
    ]
    body = {"model": MODELO, "max_tokens": MAX_TOKENS, "system": sistema, "messages": _mensajes(historial, texto)}
    t0 = time.time()
    try:
        r = (post or requests.post)(API_URL, json=body, timeout=TIMEOUT,
                                    headers={"x-api-key": k, "anthropic-version": "2023-06-01", "content-type": "application/json"})
        if r.status_code != 200:
            raise RuntimeError(f"HTTP {r.status_code}: {r.text[:200]}")
        data = r.json()
        txt = "".join(c.get("text", "") for c in data.get("content", []) if c.get("type") == "text")
        out = _json_de(txt)
        if not out:   # un segundo intento, recordandole el formato
            body["messages"] = body["messages"] + [{"role": "assistant", "content": txt[:3000] or "(vacío)"},
                                                   {"role": "user", "content": "Eso no vino en el formato pedido. Repetí tu respuesta SOLO como el objeto JSON {\"respuesta\": ..., \"derivar\": ..., \"fotos\": ...}, más corta."}]
            r = (post or requests.post)(API_URL, json=body, timeout=TIMEOUT,
                                        headers={"x-api-key": k, "anthropic-version": "2023-06-01", "content-type": "application/json"})
            data = r.json() if r.status_code == 200 else {}
            txt2 = "".join(c.get("text", "") for c in data.get("content", []) if c.get("type") == "text")
            out = _json_de(txt2)
        if not out:
            raise RuntimeError(f"respuesta sin JSON válido ({data.get('stop_reason')}): {txt[:160]!r}")
        _FALLOS["n"] = 0
        out["seg"] = round(time.time() - t0, 1)
        return out
    except Exception as e:   # nunca dejar al cliente sin respuesta: siguen las reglas
        _FALLOS["n"] += 1
        if _FALLOS["n"] >= 3:
            _FALLOS["hasta"] = time.time() + 600
            _FALLOS["n"] = 0
        _FALLOS["ult"] = re.sub(r"sk-ant-[\w-]+", "[clave]", str(e))[:300]
        logger.error(f"IA no respondió ({MODELO}): {_FALLOS['ult']}")
        return None


def selftest():
    class R:
        def __init__(self, code, payload):
            self.status_code, self._p, self.text = code, payload, json.dumps(payload)

        def json(self):
            return self._p
    vistos = {}

    def post_ok(url, json=None, timeout=None, headers=None):
        vistos["body"] = json
        return R(200, {"content": [{"type": "text", "text": '{"respuesta": "Hola, te cuento.", "derivar": "administracion", "fotos": true}'}]})
    os.environ.setdefault("ANTHROPIC_API_KEY", "")
    viejo = os.environ.get("ANTHROPIC_API_KEY")
    os.environ["ANTHROPIC_API_KEY"] = "prueba"
    try:
        h = [{"tipo": "bot", "texto": "¡Hola! Soy Romi"}, {"tipo": "cliente", "texto": "hola"}, {"tipo": "bot", "texto": "Contame"}]
        out = responder("¿cuánto debo?", h, "Nombre: Ana", "Barrio: CEPE", "", post=post_ok)
        assert out and out["derivar"] == "administracion" and out["fotos"] is True, out
        m = vistos["body"]["messages"]
        assert m[0]["role"] == "user" and m[-1]["role"] == "user" and "cuánto debo" in m[-1]["content"], m
        assert all(m[i]["role"] != m[i + 1]["role"] for i in range(len(m) - 1)), m
        assert _json_de('```json\n{"respuesta": "x", "derivar": "cualquiera"}\n```')["derivar"] is None
        assert _json_de("sin json")["respuesta"] == "sin json"
        assert _json_de('{"respuesta": "a\nb", "derivar": "legales"}')["derivar"] == "legales"
        assert _json_de('{"respuesta": "x')  is None
        assert responder("hola", [], "", "", "", post=lambda *a, **k: R(500, {"error": "x"})) is None
        os.environ["ROMI_IA"] = "prueba"
        assert activa(True) and not activa(False)
        os.environ["ROMI_IA"] = "no"
        assert not activa(True)
        os.environ["ROMI_IA"] = "todos"
        assert activa(False)
        assert "Romi" in reglas() and "JSON" in reglas()
        assert "Obra por rubro" in contexto_portal({"barrio": "X", "obra": [{"r": "Agua", "p": 100, "nota": "ok"}]})
    finally:
        os.environ["ANTHROPIC_API_KEY"] = viejo or ""
        os.environ.pop("ROMI_IA", None)
        _FALLOS.update(n=0, hasta=0.0, ult="")
    return True


if __name__ == "__main__":
    print("romi_ia selftest OK" if selftest() else "falló")
