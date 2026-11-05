#!/usr/bin/env python3
"""
Prueba de estres: miles de mensajes raros (vacios, emojis, muy largos, solo
numeros, otros idiomas, insultos, codigo) en cualquier momento de la charla, con
los datos reales de los portales y con un panel interno roto o incompleto. Ademas
le manda al webhook pedidos malformados.

Falla si el bot tira un error, devuelve algo que no es texto, o le diria al
cliente cosas como "None%" o "{ticket}".

Uso:
    python pruebas_estres.py            # completa (~7000 mensajes)
    python pruebas_estres.py --rapido   # ~1500 mensajes, para el deploy
"""
import json
import logging
import os
import random
import sys
import threading
import traceback
import urllib.request

logging.disable(logging.CRITICAL)
os.environ["CHATBOT_MODO_PRUEBA"] = "1"  # nunca tocar Redis ni WhatsApp reales

import clientes  # noqa: E402
import panel_sync  # noqa: E402
import wsp_bot as w  # noqa: E402

PADRON = [
    {"Apellido": "Perez", "Nombre": "Juan", "Proyecto": "CAMPO MADERO - IBARLUCEA", "Lote": "45", "Manzana": "G", "DNI": "22222222"},
    {"Apellido": "Perez", "Nombre": "Juan", "Proyecto": "COMUNIDAD EVOLUTIVA - PUEBLO ESTHER", "Lote": "7", "Manzana": "B", "DNI": "22222222"},
    {"Apellido": "Ruiz", "Nombre": "Sol", "Proyecto": "VITTA - GENERAL LAGOS", "Lote": "3", "Manzana": "B", "DNI": "33333333"},
    {"Apellido": "Gil", "Nombre": "", "Proyecto": "VITTA URBANO", "Lote": "", "Manzana": "", "DNI": "44444444"},
    {"Apellido": "Lopez", "Nombre": "Raul", "Proyecto": "LOS MUCHACHOS - PIÑERO", "Lote": "9", "Manzana": "", "DNI": "0"},
    {"Apellido": "Diaz", "Nombre": "Eva", "Proyecto": "ORIGENES - SOLDINI", "Lote": "2", "Manzana": "A", "DNI": "55555555"},
]
# Panel interno con datos rotos: porcentajes vacios o como texto, rubros sin nombre.
PANEL_ROTO = [
    {"nombre": "Vitta", "avanceGestion": None, "avanceObra": "?",
     "obra": [{"r": "Agua", "p": None}, {"r": None, "p": 50}, {"p": 100}, {"r": "Luz", "p": "80", "nota": None}, "basura"],
     "hitos": [{"etapa": None, "est": "done"}, {"est": "proc"}, None], "gestionResumen": None, "entrega": None},
    {"nombre": "Los Muchachos"},
]

MENSAJES = [
    "hola", "A", "B", "C", "D", "E", "22222222", "33.333.333", "44444444", "55555555", "0", "99999999",
    "20-33333333-9", "cepe", "campo madero", "vitta", "los muchachos", "origenes", "raul lopez",
    "como viene?", "novedades", "cuando entregan?", "por que tardan", "que falta", "como viene el agua",
    "y la luz?", "posesion", "puedo construir", "escritura", "pagos", "quiero hablar con alguien",
    "es una verguenza", "gracias", "baja", "hola de nuevo", "tengo otro lote", "dale", "si",
    "detalle completo", "", " ", "😡😡😡", "?", "....", "a" * 5000, "lote 45 mz G", "123",
    "SELECT * FROM", "\n\n", "null", "None", "{}", "{ticket}", "<script>alert(1)</script>",
    "مرحبا", "你好", "😀 cepe 22222222", "hace 3 años que espero las cloacas", "que pasa con la tgi",
    "me conviene tomar la posesion?", "cuando empieza la obra electrica", "el barrio esta aprobado?",
    "[[audio]]", "[[image]]", "[[sticker]]", "[[algo_nuevo]]", "quiero una reunion", "necesito un turno",
    "[[image|111]]", "[[image|222]]", "[[document|333]]", "[[image|]]", "Juan Perez", "juan", "perez",
    "Eva Diaz", "Sol Ruiz", "mi nombre es Raul Lopez", "cuanto tarda la escritura?", "escritura en santa fe",
    "no tengo el boleto", "para que la selfie?", "Luz Gomez", "hola soy", "D", "A",
]
# Verificacion completa (nombre, DNI, boleto, selfie): asi la mitad de las charlas
# llega a la parte en que el bot ya da informacion del lote.
VERIFICADO = ["hola, como viene la obra?", "Juan Perez", "22222222", "[[image|b1]]", "[[image|s1]]"]

WEBHOOKS = [
    b"", b"no es json", b"[]", b"{}", b"null",
    json.dumps({"entry": []}).encode(),
    json.dumps({"entry": [{"changes": [{"value": {"statuses": [{"status": "delivered"}]}}]}]}).encode(),
    json.dumps({"entry": [{"changes": [{"value": {"messages": [{"from": "549", "id": "x1", "type": "image"}]}}]}]}).encode(),
    json.dumps({"entry": [{"changes": [{"value": {"messages": [{"from": "549", "id": "x2", "type": "audio", "timestamp": "abc"}]}}]}]}).encode(),
    json.dumps({"entry": [{"changes": [{"value": {"messages": [{"id": "x3", "text": {"body": "hola"}}]}}]}]}).encode(),
    json.dumps({"entry": [{"changes": [{"value": {"messages": [{"from": "549", "id": "x4", "text": {"body": "hola"}, "timestamp": "1700000000"}]}}]}]}).encode(),
]


def _falla(panel):
    raise RuntimeError("panel caido")


def charlas(n_charlas: int) -> list:
    random.seed(7)
    clientes._padron = lambda: PADRON
    w.VENTANA_HOJAS = 0   # los mensajes se mandan pegados: la selfie no debe tomarse como otra hoja
    problemas = []
    modos = {"panel roto": lambda: PANEL_ROTO, "panel caido": lambda: _falla(None)}
    for modo, fn in modos.items():
        panel_sync.get_projects = fn
        for i in range(n_charlas):
            num = f"{modo}-{i}"
            w.historial.pop(num, None)
            inicio = VERIFICADO if i % 2 else []
            for m in inicio + random.sample(MENSAJES, k=random.randint(3, 15)):
                try:
                    r = w.build_reply(m, num)
                    if r is not None and not isinstance(r, str):
                        problemas.append(f"[{modo}] {m!r}: devolvio {type(r).__name__}")
                    elif r and "None" in r and "None" not in m:
                        problemas.append(f"[{modo}] {m!r}: respuesta con 'None': {r[:120]}")
                    elif r and ("{" in r or "}" in r or "[[" in r) and "{" not in m:
                        problemas.append(f"[{modo}] {m!r}: llaves sin reemplazar: {r[:120]}")
                    json.dumps(w.historial[num])  # el estado tiene que poder guardarse en Redis
                except Exception:
                    problemas.append(f"[{modo}] {m!r}: ERROR\n{traceback.format_exc(limit=4)}")
                    break
    return problemas


def webhook() -> list:
    """El servidor no se cae con pedidos malformados y sigue respondiendo 200."""
    problemas = []
    enviados = []
    w.send_whatsapp_message = lambda to, t: enviados.append((to, t))
    w.demora.programar_despertar = lambda ts: True
    srv = w._Servidor(("127.0.0.1", 0), w.Handler)
    # un error adentro del handler no cambia el 200 (ya se respondio): lo registramos
    srv.handle_error = lambda req, addr: problemas.append(
        "webhook: error procesando un pedido\n" + traceback.format_exc(limit=3))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_address[1]}"
    for body in WEBHOOKS + [b"x" * 200000]:
        try:
            with urllib.request.urlopen(urllib.request.Request(url + "/", data=body), timeout=10) as r:
                if r.status != 200:
                    problemas.append(f"webhook {body[:40]!r}: status {r.status}")
        except Exception as e:
            problemas.append(f"webhook {body[:40]!r}: {e}")
    # rafaga: 300 pedidos a la vez (mensajes de 150 clientes, repetidos y estados
    # de entrega mezclados), como cuando muchos contestan una difusion juntos
    rafaga = []
    for i in range(150):
        msg = {"from": str(5493499000000 + i), "id": f"rafaga{i}", "timestamp": "1700000000",
               "type": "text", "text": {"body": "hola"}}
        rafaga += [{"entry": [{"changes": [{"value": {"messages": [msg]}}]}]},
                   {"entry": [{"changes": [{"value": {"statuses": [{"id": f"x{i}", "status": "read"}]}}]}]}]
    random.shuffle(rafaga)
    caidos = []

    def pegar(b):
        try:
            with urllib.request.urlopen(urllib.request.Request(url + "/", data=json.dumps(b).encode()),
                                        timeout=30) as r:
                if r.status != 200:
                    caidos.append(r.status)
        except Exception as e:
            caidos.append(repr(e)[:80])
    hilos = [threading.Thread(target=pegar, args=(b,)) for b in rafaga]
    for h in hilos:
        h.start()
    for h in hilos:
        h.join()
    if caidos:
        problemas.append(f"rafaga: {len(caidos)} de {len(rafaga)} pedidos fallaron ({caidos[0]})")
    for ruta in ("/despertar", "/despertar/", "/otra"):
        try:
            urllib.request.urlopen(urllib.request.Request(url + ruta, data=b"{}"), timeout=10).read()
        except Exception as e:
            problemas.append(f"POST {ruta}: {e}")
    try:
        with urllib.request.urlopen(url + "/?hub.verify_token=mal&hub.challenge=1", timeout=10):
            problemas.append("GET con token incorrecto no devolvio 403")
    except urllib.error.HTTPError as e:
        if e.code != 403:
            problemas.append(f"GET con token incorrecto devolvio {e.code}")
    srv.shutdown()
    return problemas


def main() -> int:
    rapido = "--rapido" in sys.argv
    n = 100 if rapido else 450
    problemas = charlas(n) + webhook()
    unicos = list(dict.fromkeys(problemas))
    if unicos:
        print(f"PRUEBA DE ESTRES: {len(unicos)} problemas")
        for p in unicos[:15]:
            print("  -", p)
        return 1
    print(f"prueba de estres OK ({2 * n} charlas + {len(WEBHOOKS) + 4} pedidos al webhook y una rafaga de 300 a la vez)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
