"""Corre las charlas reales de herramientas/casos_ia.json contra Romi con IA y muestra qué contesta.
Uso (con la clave de Claude):  ANTHROPIC_API_KEY=... python probar_ia.py
Sin clave no hace nada (no se corre en las pruebas automáticas)."""
import json
import os
import sys

import romi_ia
import wsp_bot


def main() -> int:
    if not romi_ia.clave():
        print("Falta ANTHROPIC_API_KEY: no se prueba la IA.")
        return 0
    casos = json.load(open(os.path.join(os.path.dirname(__file__), "herramientas", "casos_ia.json"), encoding="utf-8"))
    fallas = 0
    for caso in casos:
        print(f"\n=== {caso['nombre']} ===")
        est = wsp_bot._estado_nuevo()
        est["cliente"] = {"Nombre": "PRUEBA", "Apellido": "CLIENTE", "Proyecto": caso["proyecto"], "Lote": "1", "Manzana": "1"}
        est["_chat_log"] = []
        regs = []
        wsp_bot._registrar = lambda num, c, cat, txt: regs.append(cat) or "T"
        for i, m in enumerate(caso["mensajes"]):
            n = len(regs)
            r = wsp_bot._responder_ia(m, est, "5490000000000")
            print(f"\nCLIENTE: {m}\nROMI:    {r}")
            if r is None:
                print("   !! la IA no respondió"); fallas += 1; continue
            malas = [x for x in caso.get("no_debe", []) if x.lower() in r.lower()]
            if malas:
                print(f"   !! dijo lo que no debe: {malas}"); fallas += 1
            esp = caso.get("derivar_esperado", {}).get(str(i))
            if esp and len(regs) == n:
                print(f"   !! no derivó (esperado: {esp})"); fallas += 1
            est["_chat_log"] += [{"tipo": "cliente", "texto": m}, {"tipo": "bot", "texto": r}]
    print(f"\n{'TODO BIEN' if not fallas else str(fallas) + ' cosas para revisar'}")
    return 1 if fallas else 0


if __name__ == "__main__":
    sys.exit(main())
