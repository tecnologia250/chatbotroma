#!/usr/bin/env python3
"""
Ronda de charlas como las de los clientes reales, con los datos reales de los
portales. Imprime cada charla y marca lo sospechoso:

  MEZCLA      la respuesta nombra un barrio que no es de este cliente
  NO_ENTENDI  "no te entendi" a algo que una persona entenderia
  REPITE      la misma respuesta que el mensaje anterior
  NO_LO_TENGO "no lo tengo" a algo que no es una pregunta por un dato

Uso:
    python pruebas_ronda.py             # informe completo (no falla)
    python pruebas_ronda.py --estricto  # falla si hay marcas (para el deploy)
"""
import logging
import os
import re
import sys
import unicodedata

logging.disable(logging.CRITICAL)
os.environ["CHATBOT_MODO_PRUEBA"] = "1"  # nunca tocar Redis ni WhatsApp reales

import clientes  # noqa: E402
import panel_sync  # noqa: E402
import wsp_bot as w  # noqa: E402

PADRON = [
    # Juan: un lote en Campo Madero y otro en CEPE
    {"Apellido": "Perez", "Nombre": "Juan", "Proyecto": "CAMPO MADERO - IBARLUCEA", "Lote": "45",
     "Manzana": "G", "DNI": "22222222"},
    {"Apellido": "Perez", "Nombre": "Juan", "Proyecto": "COMUNIDAD EVOLUTIVA - PUEBLO ESTHER", "Lote": "7",
     "Manzana": "B", "DNI": "22222222"},
    # Ana: El Naranjo 1, El Naranjo 2 y Origenes
    {"Apellido": "Gomez", "Nombre": "Ana", "Proyecto": "EL NARANJO - IBARLUCEA", "Lote": "10",
     "Manzana": "A", "DNI": "33333333"},
    {"Apellido": "Gomez", "Nombre": "Ana", "Proyecto": "EL NARANJO 2 - IBARLUCEA", "Lote": "20",
     "Manzana": "C", "DNI": "33333333"},
    {"Apellido": "Gomez", "Nombre": "Ana", "Proyecto": "ORIGENES - SOLDINI", "Lote": "5",
     "Manzana": "B", "DNI": "33333333"},
    # un lote por barrio
    {"Apellido": "Ruiz", "Nombre": "Marcos", "Proyecto": "COMUNIDAD EVOLUTIVA - PUEBLO ESTHER", "Lote": "12",
     "Manzana": "D", "DNI": "40000001"},
    {"Apellido": "Sosa", "Nombre": "Lucia", "Proyecto": "CAMPO MADERO - IBARLUCEA", "Lote": "3",
     "Manzana": "A", "DNI": "40000002"},
    {"Apellido": "Diaz", "Nombre": "Eva", "Proyecto": "ORIGENES - SOLDINI", "Lote": "2",
     "Manzana": "A", "DNI": "40000003"},
    {"Apellido": "Vega", "Nombre": "Pablo", "Proyecto": "EL NARANJO - IBARLUCEA", "Lote": "8",
     "Manzana": "B", "DNI": "40000004"},
    {"Apellido": "Rios", "Nombre": "Adrian", "Proyecto": "EL NARANJO 2 - IBARLUCEA", "Lote": "317",
     "Manzana": "7", "DNI": "40000005"},
    # barrios del padron sin portal propio
    {"Apellido": "Mendez", "Nombre": "Carla", "Proyecto": "CAMPO MADERO 2 - IBARLUCEA", "Lote": "14",
     "Manzana": "E", "DNI": "40000006"},
    {"Apellido": "Luna", "Nombre": "Tomas", "Proyecto": "COMUNIDAD EVOLUTIVA - ZAVALLA", "Lote": "9",
     "Manzana": "F", "DNI": "40000007"},
]


def _verifica(nombre, dni):
    return ["hola, como viene la obra?", nombre, dni, "[[image|b1]]", "[[image|s1]]"]


PREGUNTAS_BARRIO = [
    "como viene la obra?", "hay luz?", "firmaron el convenio con la cooperativa?", "cuando dan la posesion?",
    "cuando escrituro?", "que novedades hay?", "que falta?", "puedo construir?", "hay cloacas y gas?",
]

CHARLAS = {
    # la charla real de CEPE (20/11), mensaje por mensaje
    "CEPE enojado": _verifica("Marcos Ruiz", "40000001") + [
        "Qué cosa no sabes ?", "Qué cosa no tenes a mano ? No te pedí nada", "Todavía .",
        "Quiero que me digas", "Cuando voy a empezar a construir", "Ya hice todo eso",
        "Pero así y todo no puedo arrancar a construir por qué no tengo la posesión", "Por culpa de ustedes .",
        "Ya me dijiste eso , no me interesa que me digas dos veces lo mismo .",
        "Cuánto mierda falta para la entrega de posesión .", "Y que falta , puntualmente .", "Decimelo claro",
        "[[audio]]", "No podes leer audios ?", "Sos bastante verga", "Una chupada de verga necesito .",
        "Jajajaja"],
    # otras formas de enojo y de hablar de la charla misma
    "enojos": _verifica("Lucia Sosa", "40000002") + [
        "son unos chantas", "me estas cargando?", "no me sirve lo que me decis", "ya te lo pregunte",
        "contestame lo que te pregunte", "sos un bot?", "no entendes nada", "que respuesta de mierda",
        "cuando carajo me dan la posesion", "mira que les hago juicio", "perdon por como te hable",
        "ok gracias"],
    "Juan: Campo Madero y CEPE": _verifica("Juan Perez", "22222222") + [
        "como viene la obra?", "y el de cepe?", "cuando me dan la posesion?", "y el otro lote?",
        "volvamos a campo madero, hay luz?", "que novedades hay?", "cuando escrituro?", "y en cepe?"],
    "Ana: Naranjo 1, Naranjo 2 y Origenes": _verifica("Ana Gomez", "33333333") + [
        "como viene la obra?", "y el naranjo 2?", "firmaron el convenio con la cooperativa?", "y en origenes?",
        "y el convenio en origenes?", "hay luz en el naranjo 1?", "novedades del naranjo 2",
        "cuantos lotes tengo?"],
    "pedidos por area": _verifica("Eva Diaz", "40000003") + [
        "y para hablar con legal ?", "quiero ceder mi boleto a mi hermano", "con quien hablo de la escritura?",
        "pasame con administracion", "no, nada", "quiero hablar con alguien de obra",
        "necesito hablar con legales por la cesion de mi boleto", "que paso con lo de legales?",
        "nadie me contesto todavia"],
    # charlas reales de CEPE que mando la Direccion (09 y 10/12): "eso no es postventa, no es contencion"
    "CEPE Pablo (09/12)": _verifica("Marcos Ruiz", "40000001") + [
        "Estan dando posesión de los terrenos ya? Sin electricidad, agua ni desagües? Ponele que lo del gas sea la "
        "obra final del proyecto, pero ya esta para posesión?",
        "Aca me mandaste que estan en la etapa de posesión", "Recien me lo mandaste",
        "Que me habian hablado en octubre del año pasado diciendo que estaban por dar la posesion",
        "Aca me acabas de mandar que estamos en la etapa de posesión",
        "Seguimos sin fecha de nada, me mandas cosas que no te entendes ni vos\nAhora vamos a otra consulta. Yo tengo "
        "un contrato con ustedes que no cumplieron, yo hoy en dia tendria que estar ya viviendo en pueblo esther lo que "
        "me genero otros gastos y daños economicos que si hubiesen cumplido no los pasaria hoy en dia, eso como van a "
        "hacer? Que tipo de solución pueden darme?",
        "No respondiste mi pregunta", "Por eso tendria que tener una reunión presencial",
        "Pasame el codigo del lote por favor",
        "Y si podes agregarme también a las difusiones que nunca me llegan también. Estoy cansado de quejarme de que "
        "me borran de la lista",
        "pablo.frattini31@hotmail.com", "Sigo queriendo tener la reunión presencial mañana",
        "En donde es la reunión? En la oficina de puerto norte?", "Yo tengo una reunión a las 8am, donde es?",
        "Necesito hablar con una persona"],
    "CEPE Mercedes (10/12)": _verifica("Marcos Ruiz", "40000001") + [
        "Queremos seguir pagando la cuota, y también que nos den fecha de entrega del terreno o avance sobre los lotes",
        "Gracias",
        "Si por favor, cobranza me pasa con este número, vos me pasas a administración, queremos repuestas ,la última "
        "reunión que tuvimos, nos dijeron que nos podía dar una reunión con un CEO,para tener mejor información, y no "
        "tengo respuesta claras.",
        "No,espero repuesta", "Para poder seguí pagando", "Que me den repuestas",
        "Que me den respuesta sobre la entrega de terrenos en comunidad evaluativa pueblo Esther", "Dni"],
    "Campo Madero 2 (sin portal)": _verifica("Carla Mendez", "40000006") + PREGUNTAS_BARRIO[:6],
    "CEZA (panel nuevo)": _verifica("Tomas Luna", "40000007") + PREGUNTAS_BARRIO[:6],
}
for _n, _d in (("CEPE", ("Marcos Ruiz", "40000001")), ("Campo Madero", ("Lucia Sosa", "40000002")),
               ("Origenes", ("Eva Diaz", "40000003")), ("El Naranjo 1", ("Pablo Vega", "40000004")),
               ("El Naranjo 2", ("Adrian Rios", "40000005"))):
    CHARLAS[f"preguntas en {_n}"] = _verifica(*_d) + PREGUNTAS_BARRIO

# Palabras de cada barrio (mismas que la regla de portales.py)
BARRIOS = {"CEPE": ("pueblo esther", "cepe"), "Campo Madero": ("campo madero",),
           "Orígenes": ("soldini", "origenes"), "El Naranjo 1": ("naranjo",), "El Naranjo 2": ("naranjo",),
           "Ibarlucea": ("ibarlucea",)}
DE_CLIENTE = {  # que puede nombrar cada charla sin que sea mezcla
    "Juan: Campo Madero y CEPE": {"Campo Madero", "CEPE", "Ibarlucea"},
    "Ana: Naranjo 1, Naranjo 2 y Origenes": {"El Naranjo 1", "El Naranjo 2", "Orígenes", "Ibarlucea"},
    "Campo Madero 2 (sin portal)": {"Campo Madero", "Ibarlucea"},
    "CEZA (panel nuevo)": set(),
}
_BARRIO_DE = {"CEPE": {"CEPE"}, "Campo Madero": {"Campo Madero", "Ibarlucea"}, "Origenes": {"Orígenes"},
              "El Naranjo 1": {"El Naranjo 1", "El Naranjo 2", "Ibarlucea"},
              "El Naranjo 2": {"El Naranjo 1", "El Naranjo 2", "Ibarlucea"}}
for _n, _b in _BARRIO_DE.items():
    DE_CLIENTE[f"preguntas en {_n}"] = _b
DE_CLIENTE["CEPE enojado"] = {"CEPE"}
DE_CLIENTE["CEPE Pablo (09/12)"] = DE_CLIENTE["CEPE Mercedes (10/12)"] = {"CEPE"}
DE_CLIENTE["enojos"] = {"Campo Madero", "Ibarlucea"}
DE_CLIENTE["pedidos por area"] = {"Orígenes"}

NO_DATO = re.compile(r"no lo tengo|no la tengo|no tengo a mano|no la se|ese dato no lo tengo")


def _norm(s):
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode("ascii")
    return re.sub(r"\s+", " ", s.lower()).strip()


def marcas(charla, msg, r, previa):
    t = _norm(r)
    out = []
    permitidos = DE_CLIENTE.get(charla, set())
    for barrio, palabras in BARRIOS.items():
        if barrio not in permitidos and any(re.search(rf"\b{p}\b", t) for p in palabras):
            out.append(f"MEZCLA({barrio})")
    if "03/11" in r and "Orígenes" not in permitidos:
        out.append("MEZCLA(convenio 03/11)")
    if r in w._TEXTOS_NO_ENTENDI or t.startswith(("mmm, no se si te entendi", "no te termine de entender")):
        out.append("NO_ENTENDI")
    if re.search(r"\bperdon|disculp|tenes razon|me exprese mal", t):
        out.append("PIDE_PERDON")   # el bot no pide perdon ni dice que la empresa hizo algo mal
    if "equipo te pase el codigo" in t and charla.startswith("CEPE"):
        out.append("CODIGO_DEL_EQUIPO")   # el codigo del panel lo da el bot
    if re.search(r"contrato|danos|solucion", _norm(msg)) and "tgi" in t:
        out.append("NO_RESPONDE")   # un reclamo por el contrato no se contesta con la pregunta frecuente
    if previa and r[:150] == previa[:150]:
        out.append("REPITE")
    if NO_DATO.search(t) and "?" not in msg and not re.search(r"\b(hay|tienen|cuando|cuanto|que)\b", _norm(msg)):
        out.append("NO_LO_TENGO")
    return out


def main() -> int:
    estricto = "--estricto" in sys.argv
    clientes._padron = lambda: PADRON
    w.VENTANA_HOJAS = 0
    w.VERIFICACION_WEB = False

    # Barrios sin panel de propietarios: datos reales del tablero de Gestion guardado
    # (datos/gestion_roma.json, sin internet). Si no esta, como si el tablero estuviera caido.
    import gestion_roma
    if not gestion_roma.datos().get("PROJS"):
        def _caido():
            raise RuntimeError("panel caido")
        panel_sync.get_projects = _caido
    total = {}
    for i, (charla, mensajes) in enumerate(CHARLAS.items()):
        num = f"54934100{i:05d}"
        w.historial.pop(num, None)
        print(f"\n===== {charla} =====")
        previa = None
        for j, m in enumerate(mensajes):
            r = w.build_reply(m, num, ahora=1_900_000_000 + i * 100_000 + j * 60) or ""
            if j < 5:   # la verificacion no se imprime
                previa = r
                continue
            ms = marcas(charla, m, r, previa)
            for x in ms:
                total[x.split("(")[0]] = total.get(x.split("(")[0], 0) + 1
            print(f"C: {m}")
            print(f"R: {r[:420]!r}" + (f"   <<< {' '.join(ms)}" if ms else ""))
            previa = r
    print("\n===== RESUMEN =====")
    print(total or "sin marcas")
    return 1 if (estricto and total) else 0


if __name__ == "__main__":
    sys.exit(main())
