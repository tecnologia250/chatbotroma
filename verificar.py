#!/usr/bin/env python3
"""
Verificacion completa del bot, en un solo comando. Se corre:
  - a mano antes de subir cambios:        python verificar.py
  - en cada push a GitHub (GitHub Actions)
  - en Render antes de cada deploy:       python verificar.py --rapido
Si algo falla, Render NO publica la version nueva y el bot sigue con la anterior.

Pasos:
  1. Sintaxis: que todos los .py compilen.
  2. Analizador (ruff): nombres inexistentes, imports rotos, errores comunes.
     Si ruff no esta instalado, se saltea con un aviso (no frena el deploy).
  3. Pruebas propias de cada modulo (--selftest).
  4. Prueba de estres: miles de mensajes raros y pedidos malformados.
  5. Datos: que los JSON de los portales esten bien formados.
"""
import os
import shutil
import subprocess
import sys
import warnings

AQUI = os.path.dirname(os.path.abspath(__file__))
MODULOS = ["clientes.py", "demora.py", "envios.py", "gestion_roma.py", "registro.py", "panel_sync.py", "portales.py",
           "portales_sync.py", "romi_ia.py", "wsp_bot.py", "web_dashboard.py"]
SUELTOS = {"analizar_excel.py", "arreglar_excel.py", "debug_test.py", "test_ticket_format.py"}


def paso(nombre: str, ok: bool, detalle: str = "") -> bool:
    print(f"{'OK   ' if ok else 'FALLA'} {nombre}")
    if detalle and not ok:
        print("      " + detalle.strip().replace("\n", "\n      ")[-3000:])
    return ok


# Las pruebas corren SIN credenciales reales: en Render el build tiene cargadas
# las variables de produccion, y las pruebas escribirian tickets y charlas falsas
# en el Redis real o encolarian mensajes de WhatsApp.
_SECRETAS = ("UPSTASH_REDIS_REST_URL", "UPSTASH_REDIS_REST_TOKEN", "WHATSAPP_TOKEN",
             "WHATSAPP_PHONE_ID", "QSTASH_TOKEN", "BOT_URL", "META_APP_SECRET", "VERIFY_TOKEN",
             "DASHBOARD_USER", "DASHBOARD_PASSWORD", "RESPUESTA_INMEDIATA", "ANTHROPIC_API_KEY", "ROMI_IA")


def _entorno_de_prueba() -> dict:
    env = {k: v for k, v in os.environ.items() if k not in _SECRETAS}
    env["CHATBOT_MODO_PRUEBA"] = "1"
    return env


def correr(*cmd, timeout=600):
    r = subprocess.run([sys.executable, *cmd], cwd=AQUI, capture_output=True, text=True,
                       timeout=timeout, check=False, env=_entorno_de_prueba())
    return r.returncode == 0, (r.stdout + r.stderr)


def main() -> int:
    rapido = "--rapido" in sys.argv
    todo_ok = True

    archivos = sorted(f for f in os.listdir(AQUI) if f.endswith(".py") and f not in SUELTOS)
    errores = []
    for f in archivos:
        # los avisos (por ejemplo "\w" mal escapado en un texto) cuentan como error
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            try:
                with open(os.path.join(AQUI, f), encoding="utf-8") as fh:
                    fuente = fh.read()
                compile(fuente, f, "exec")
                # caracteres de control invisibles (un "\b" mal escrito queda como uno)
                raro = next((i for i, c in enumerate(fuente) if ord(c) < 32 and c not in "\n\r\t"), None)
                if raro is not None:
                    errores.append(f"{f}: caracter invisible en la linea {fuente.count(chr(10), 0, raro) + 1}")
            except (SyntaxError, SyntaxWarning, ValueError) as e:
                errores.append(f"{f}: {e}")
    todo_ok &= paso(f"sintaxis ({len(archivos)} archivos)", not errores, "\n".join(errores))

    ruff = shutil.which("ruff")
    if ruff:
        r = subprocess.run([ruff, "check", "."], cwd=AQUI, capture_output=True, text=True, check=False)
        todo_ok &= paso("analizador de codigo (ruff)", r.returncode == 0, r.stdout + r.stderr)
    else:
        print("AVISO ruff no esta instalado: se saltea el analizador (pip install ruff)")

    for m in MODULOS:
        ok, out = correr(m, "--selftest")
        todo_ok &= paso(f"pruebas de {m}", ok, out)

    ok, out = correr("pruebas_estres.py", *(["--rapido"] if rapido else []))
    todo_ok &= paso("prueba de estres", ok, out)

    import json
    malos = []
    carpeta = os.path.join(AQUI, "portales")
    for f in sorted(os.listdir(carpeta)) if os.path.isdir(carpeta) else []:
        if f.endswith(".json"):
            try:
                with open(os.path.join(carpeta, f), encoding="utf-8") as fh:
                    json.load(fh)
            except ValueError as e:
                malos.append(f"{f}: {e}")
    todo_ok &= paso("datos de los portales (JSON)", not malos, "\n".join(malos))

    print("\nTODO OK" if todo_ok else "\nHAY ERRORES: no subir hasta corregirlos")
    return 0 if todo_ok else 1


if __name__ == "__main__":
    sys.exit(main())
