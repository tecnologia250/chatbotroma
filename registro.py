"""Registro permanente de las charlas y semaforo de clientes.

La charla del bot (hist:<num>) vence a los 3 dias. Aca queda todo lo que se
hablo, para siempre (se renueva con cada mensaje, vence a los 2 años sin
actividad), y una ficha por cliente con lo que el panel necesita para el
semaforo sin leer cada charla entera:

  log:<num>    lista JSON de mensajes {t, q: c|b|e, x, tm}  (cliente, bot, equipo)
  ficha:<num>  JSON {nombre, barrio, lote, mz, primera, ultima, n, temas, senales}
  deleg:<num>  JSON {a, nota, estado, por, ts}            (lo escribe el panel)
  no_entendidas  lista de lo que el bot no supo contestar (ultimas 200)

El DNI nunca se guarda (se enmascara antes de llegar aca).
"""
import datetime
import json
import logging
import re
import time

logger = logging.getLogger("registro")

LOG_MAX = 20000                 # mensajes por cliente: en la practica, todo (registro permanente)
TTL = None                      # el registro y la ficha no vencen nunca
LARGO = 800
LARGO_BOT = 400                 # las respuestas del bot se guardan resumidas
NO_ENTENDIDAS_MAX = 200
VENTANA = 14 * 24 * 3600        # el semaforo mira las ultimas 2 semanas
SENALES_MAX = 10                # marcas por tipo de señal
STATS_TTL = 120 * 24 * 3600     # contadores por dia (para el grafico de actividad)
_TZ_AR = datetime.timezone(datetime.timedelta(hours=-3))

_cfg = {"redis": None}


def configurar(redis=None):
    _cfg["redis"] = redis


def _r(*cmd):
    if not _cfg["redis"]:
        raise RuntimeError("sin Redis")
    return _cfg["redis"](*cmd)


def _json(raw, defecto):
    try:
        v = json.loads(raw) if raw else defecto
        return v if isinstance(v, type(defecto)) else defecto
    except (TypeError, ValueError):
        return defecto


# ------------------------------------------------------------------ señales
# Lo que dice el cliente y como le fue con el bot. Las etiquetas salen de lo que
# el bot ya entiende (temas) y de como contesto.
_ENOJO = re.compile(r"verguenza|estafa|ladron|chant|mentir|mienten|abogad|denunci|defensa del consumidor|"
                    r"hart[oa]|cansad[oa]|podrid[oa]|indignad|inaceptable|basta\b|una burla|nadie (me )?"
                    r"(contesta|responde|hace nada)|devuelv|devoluci|rescind|rescision|carta documento|"
                    r"no puede ser|increible|un desastre|\bhdp\b|la puta|mierda|carajo|\bjuicio\b|"
                    r"culpa de ustedes|por culpa|\binutil|pelotud|\bverga\b|no me sirve|no entendes nada", re.I)
_CONFORME = re.compile(r"\b(gracias|genial|excelente|buenisimo|perfecto|joya|barbaro|de diez|"
                       r"muy amable|re bien|que bueno|me encanto)\b", re.I)
_REUNION = re.compile(r"reunion|reunirme|llamad[oa]|llamame|llamen|hablar con (alguien|una persona|un humano|"
                      r"alguno|el due|pablo|el ceo|gerente|encargad)|atencion personal|persona real|humano|"
                      r"turno|cita\b|visitar(los|las)? (la )?oficina|ir a la oficina|que me (llamen|contacten)", re.I)

# Oportunidades: lo que el cliente deja ver aunque no lo pida directo. Quedan en la
# ficha (una entrada por tipo, se pisa: no crece) y el panel las muestra 60 dias.
OPORTUNIDADES = {
    "compra": ("Oportunidad de venta: quiere otro lote", re.compile(
        r"(comprar|otro|un segundo|mas)\s+(un\s+)?lotes?|(lotes?|terrenos?)\s+(en\s+venta|disponibles?|a\s+la\s+venta)|"
        r"(tienen|hay|quedan)\s+(lotes?|terrenos?)|invertir|inversion|cuanto\s+(sale|cuesta|valen?)\s+(un|los)\s+lotes?|"
        r"precio\s+de\s+(un|los)\s+lotes?|para\s+(mi|un)\s+(hij[oa]|herman[oa]|amig[oa]|familiar|vieja|viejo)|"
        r"me\s+interesa\s+(otro|comprar)|ampliar|lote\s+(de\s+al\s+lado|lindero|vecino)", re.I)),
    "cambio": ("Quiere cambiar de lote", re.compile(
        r"cambi\w*\s+(de|el|mi)\s+lote|cambio\s+de\s+lote|permut|otro\s+lote\s+en\s+(otro|el\s+otro)\s+barrio|"
        r"pasar(me)?\s+a\s+otro\s+(lote|barrio)|mudar\s+(el|mi)\s+lote|canje|reubic", re.I)),
    "venta": ("Quiere vender o ceder su lote", re.compile(
        r"vender\s+(mi|el)\s+lote|vendo\s+(mi|el)\s+lote|ceder|cesion|traspas|transferir\s+(mi|el)\s+lote|"
        r"quiero\s+vender|desprenderme", re.I)),
    "riesgo": ("Riesgo de baja: habla de rescindir o devolución", re.compile(
        r"rescind|rescision|devuelv|devoluci|quiero\s+mi\s+plata|recuperar\s+(mi\s+)?(plata|dinero)|"
        r"abogad|carta\s+documento|defensa\s+del\s+consumidor|denunci", re.I)),
    "reunion": ("Quiere una reunión con alguien", _REUNION),
}
OPORT_VENTANA = 60 * 24 * 3600


def oportunidades(texto: str) -> list:
    t = _norm(texto)
    return [k for k, (_, rx) in OPORTUNIDADES.items() if rx.search(t)]


NOMBRES = {
    "enojo": "Molesto o con una queja",
    "reunion": "Quiere hablar con una persona",
    "agenda": "Se le pasó la agenda para una reunión",
    "insiste": "Insiste con los avances",
    "no_entendido": "El bot no le supo contestar",
    "pagos": "Consulta de pagos o cuotas",
    "escritura": "Consulta por la escritura",
    "baja": "Pidió no recibir más mensajes",
    "conforme": "Conforme con la respuesta",
}
ROJAS = {"enojo", "agenda"}
AMARILLAS = {"reunion", "insiste", "no_entendido", "pagos", "escritura", "baja"}


def _norm(s: str) -> str:
    s = (s or "").lower()
    for a, b in zip("áéíóúüñ", "aeiouun", strict=False):
        s = s.replace(a, b)
    return s


def senales(texto_cliente: str, tema: str | None, respuesta: str, extra: dict | None = None) -> list:
    """Señales de un mensaje del cliente, segun lo que escribio y lo que contesto el bot."""
    t, extra = _norm(texto_cliente), extra or {}
    s = []
    if tema == "inquietud" or _ENOJO.search(t):
        s.append("enojo")
    if tema in ("humano", "equipo") or _REUNION.search(t):
        s.append("reunion")
    if extra.get("agenda"):
        s.append("agenda")
    if extra.get("sin_novedad", 0) >= 2:
        s.append("insiste")
    if extra.get("no_entendido"):
        s.append("no_entendido")
    if tema in ("pagos", "escritura"):
        s.append(tema)
    if extra.get("baja"):
        s.append("baja")
    if _CONFORME.search(t) and "enojo" not in s:
        s.append("conforme")
    return s


# ------------------------------------------------------------------ escribir
def _entrada(quien: str, texto: str, ts: float, tema: str | None = None) -> str:
    texto = re.sub(r"<<foto:[^>]*>>", "[foto]", texto or "").replace("\n<<mensaje>>\n", "\n")
    tope = LARGO_BOT if quien == "b" else LARGO
    e = {"t": int(ts), "q": quien, "x": texto[:tope] + ("…" if len(texto) > tope else "")}
    if tema:
        e["tm"] = tema
    return json.dumps(e, ensure_ascii=False)


def anotar(numero: str, texto_cliente: str | None, respuesta: str | None, *, cliente: dict | None = None,
           tema: str | None = None, extra: dict | None = None, ts: float | None = None,
           previo: list | None = None) -> None:
    """Guarda un intercambio (mensaje del cliente y/o respuesta del bot) y
    actualiza la ficha. Nunca tira error: el registro no puede trabar al bot.
    `previo`: la charla que ya habia (se suma la primera vez que se anota)."""
    if not _cfg["redis"] or not numero:
        return
    ts = ts or time.time()
    try:
        ficha = _json(_r("GET", f"ficha:{numero}"), {})
        era_nuevo = not ficha.get("ult_cli")
        nuevas = []
        if not ficha and previo:    # cliente de antes del registro: se suma lo que habia
            for m in previo[-LOG_MAX:]:
                q = {"cliente": "c", "bot": "b", "equipo": "e"}.get(m.get("tipo"), "b")
                nuevas.append(_entrada(q, m.get("texto", ""), m.get("ts") or ts))
            ficha["primera"] = int(min((m.get("ts") or ts) for m in previo))
        if texto_cliente is not None:
            nuevas.append(_entrada("c", texto_cliente, ts, tema))
        if respuesta:
            nuevas.append(_entrada("b", respuesta, ts + 1))
        if nuevas:
            _r("RPUSH", f"log:{numero}", *nuevas)
            _r("LTRIM", f"log:{numero}", str(-LOG_MAX), "-1")
        _actualizar_ficha(ficha, numero, texto_cliente, respuesta, cliente, tema, extra, ts)
        _r("SET", f"ficha:{numero}", json.dumps(ficha, ensure_ascii=False))
        if ficha.get("prueba"):   # numero de prueba del equipo: no cuenta en estadisticas
            return
        if texto_cliente is not None:
            _contar_dia(numero, ts, era_nuevo, bool(extra and extra.get("no_entendido")))
        if extra and extra.get("no_entendido") and texto_cliente:
            barrio = ficha.get("barrio") or ""
            _r("RPUSH", "no_entendidas", json.dumps({"t": int(ts), "b": barrio, "x": texto_cliente[:300]},
                                                     ensure_ascii=False))
            _r("LTRIM", "no_entendidas", str(-NO_ENTENDIDAS_MAX), "-1")
    except Exception as e:
        logger.error(f"No se pudo guardar la charla de {numero[-4:]}: {e}")


def _dia(ts: float) -> str:
    return datetime.datetime.fromtimestamp(ts, _TZ_AR).strftime("%Y-%m-%d")


def _contar_dia(numero: str, ts: float, nuevo: bool, no_entendido: bool = False):
    """Contadores del dia: mensajes, clientes distintos, nuevos, no entendidos y por hora."""
    d = _dia(ts)
    hora = datetime.datetime.fromtimestamp(ts, _TZ_AR).hour
    for k in ["m", f"h{hora:02d}"] + (["ne"] if no_entendido else []):
        _r("INCR", f"st:{d}:{k}")
        _r("EXPIRE", f"st:{d}:{k}", str(STATS_TTL))
    if _r("SET", f"st:{d}:c:{numero}", "1", "NX", "EX", str(STATS_TTL)):
        _r("INCR", f"st:{d}:cli")
        _r("EXPIRE", f"st:{d}:cli", str(STATS_TTL))
    if nuevo:
        _r("INCR", f"st:{d}:nuevos")
        _r("EXPIRE", f"st:{d}:nuevos", str(STATS_TTL))


def actividad(dias: int = 14, ahora: float | None = None) -> list:
    """[{dia, mensajes, clientes, nuevos}] de los ultimos `dias` dias (hora argentina)."""
    ahora = ahora or time.time()
    fechas = [_dia(ahora - i * 86400) for i in range(dias - 1, -1, -1)]
    claves = [f"st:{d}:{k}" for d in fechas for k in ("m", "cli", "nuevos", "ne")]
    vals = _r("MGET", *claves) or [None] * len(claves)
    salida = []
    for i, d in enumerate(fechas):
        m, c, n, ne = (int(v or 0) for v in vals[i * 4:i * 4 + 4])
        salida.append({"dia": d, "mensajes": m, "clientes": c, "nuevos": n, "no_entendidos": ne})
    return salida


def horarios(dias: int = 14, ahora: float | None = None) -> list:
    """Mensajes de clientes por hora del dia (0 a 23), sumando los ultimos `dias` dias."""
    ahora = ahora or time.time()
    fechas = [_dia(ahora - i * 86400) for i in range(dias)]
    claves = [f"st:{d}:h{h:02d}" for d in fechas for h in range(24)]
    total = [0] * 24
    for i in range(0, len(claves), 200):
        for j, v in enumerate(_r("MGET", *claves[i:i + 200]) or []):
            total[(i + j) % 24] += int(v or 0)
    return total


def anotar_equipo(numero: str, texto: str, quien: str, ts: float | None = None) -> None:
    """Mensaje que mando una persona del equipo desde el panel."""
    if not _cfg["redis"] or not numero:
        return
    ts = ts or time.time()
    try:
        _r("RPUSH", f"log:{numero}", _entrada("e", f"{texto}", ts, quien[:40] or None))
        _r("LTRIM", f"log:{numero}", str(-LOG_MAX), "-1")
        ficha = _json(_r("GET", f"ficha:{numero}"), {})
        ficha["ultima"] = int(ts)
        ficha["ult_equipo"] = int(ts)
        _r("SET", f"ficha:{numero}", json.dumps(ficha, ensure_ascii=False))
    except Exception as e:
        logger.error(f"No se pudo guardar el mensaje del equipo: {e}")


def _actualizar_ficha(f: dict, numero, texto, respuesta, cliente, tema, extra, ts):
    cliente, extra = cliente or {}, extra or {}
    if extra.get("prueba"):
        f["prueba"] = True
    if extra.get("sensible"):     # figura en la lista de clientes sensibles del tablero de Gestion
        f["sensible"] = extra["sensible"]
    elif "sensible" in extra and cliente.get("Proyecto"):
        f.pop("sensible", None)
    if cliente.get("Proyecto"):
        f["nombre"] = f"{cliente.get('Nombre', '')} {cliente.get('Apellido', '')}".strip() or f.get("nombre", "")
        f["proyecto"] = cliente.get("Proyecto")
        f["barrio"] = (extra or {}).get("barrio") or f.get("barrio") or cliente.get("Proyecto")
        f["lote"], f["mz"] = cliente.get("Lote", ""), cliente.get("Manzana", "")
    f.setdefault("primera", int(ts))
    f["ultima"] = int(ts)
    if texto is not None:
        f["n"] = f.get("n", 0) + 1
        f["ult_cli"] = int(ts)
        f["ult_txt"] = texto[:200]
        if f.get("prueba"):       # prueba: sin oportunidades ni señales (no son clientes reales)
            f.pop("oport", None)
            f.pop("senales", None)
            if respuesta:
                f["nb"] = f.get("nb", 0) + 1
            return
        op = f.setdefault("oport", {})
        for k in oportunidades(texto):
            op[k] = {"t": int(ts), "x": texto[:160]}   # se pisa: queda lo ultimo, no crece
        if not op:
            f.pop("oport")
        if tema:
            temas = f.setdefault("temas", {})
            temas[tema] = temas.get(tema, 0) + 1
        marcas = f.setdefault("senales", {})
        for s in senales(texto, tema, respuesta or "", extra):
            lista = marcas.setdefault(s, [])
            lista.append(int(ts))
            del lista[:-SENALES_MAX]
    if respuesta:
        f["nb"] = f.get("nb", 0) + 1


# ------------------------------------------------------------------ semaforo
def semaforo(ficha: dict, deleg: dict | None = None, ahora: float | None = None) -> dict:
    """{color: rojo|amarillo|verde|gris, motivos: [...], animo, reunion}. Lo que se
    resolvio (delegacion 'resuelto') despues de la ultima señal no cuenta."""
    ahora = ahora or time.time()
    if ficha.get("prueba"):
        return {"color": "gris", "motivos": ["Número de prueba del equipo (no cuenta en estadísticas)"],
                "animo": "neutral", "reunion": False, "oport": [], "prueba": True}
    desde = ahora - VENTANA
    deleg = deleg or {}
    if deleg.get("estado") == "resuelto":
        desde = max(desde, deleg.get("ts", 0))
    if ficha.get("ult_equipo"):     # alguien del equipo ya le escribio: lo de antes queda atendido
        desde = max(desde, ficha["ult_equipo"])
    recientes = {}
    for s, marcas in (ficha.get("senales") or {}).items():
        n = sum(1 for t in marcas if t > desde)
        if n:
            recientes[s] = n
    motivos = []
    for s in ("enojo", "agenda", "reunion", "insiste", "no_entendido", "pagos", "escritura", "baja"):
        if s in recientes:
            veces = recientes[s]
            motivos.append(NOMBRES[s] + (f" ({veces} veces)" if veces > 1 else ""))
    rojo = bool(ROJAS & set(recientes)) or recientes.get("reunion", 0) >= 2 or recientes.get("no_entendido", 0) >= 3
    amarillo = bool(AMARILLAS & set(recientes))
    if not ficha.get("ult_cli"):
        color = "gris"
    elif rojo:
        color = "rojo"
    elif amarillo:
        color = "amarillo"
    else:
        color = "verde"
    if deleg.get("estado") in ("pendiente", "en_curso") and color == "verde":
        color = "amarillo"
        motivos.append("Delegado, sin resolver")
    sensible = ficha.get("sensible") if isinstance(ficha.get("sensible"), dict) else None
    if sensible and ficha.get("ult_cli") and ficha["ult_cli"] > desde:
        motivos.append("Cliente sensible según el tablero de Gestión")
        if color == "verde":
            color = "amarillo"
    malos = recientes.get("enojo", 0) * 2 + recientes.get("no_entendido", 0) + recientes.get("insiste", 0)
    buenos = recientes.get("conforme", 0)
    animo = "molesto" if recientes.get("enojo") else ("conforme" if buenos > malos else "neutral")
    oport = [{"tipo": k, "txt": OPORTUNIDADES[k][0], "x": v.get("x", ""), "t": v.get("t", 0)}
             for k, v in (ficha.get("oport") or {}).items()
             if k in OPORTUNIDADES and v.get("t", 0) > max(ahora - OPORT_VENTANA, ficha.get("oport_ok", 0))]
    oport.sort(key=lambda o: -o["t"])
    return {"color": color, "motivos": motivos, "animo": animo,
            "reunion": bool({"reunion", "agenda"} & set(recientes)), "oport": oport, "sensible": sensible}


def historial(numero: str, cuantos: int = 300) -> list:
    """Ultimos mensajes guardados de un cliente, en el formato del panel."""
    raw = _r("LRANGE", f"log:{numero}", str(-cuantos), "-1") or []
    tipo = {"c": "cliente", "b": "bot", "e": "equipo"}
    salida = []
    for x in raw:
        e = _json(x, {})
        if e:
            m = {"tipo": tipo.get(e.get("q"), "bot"), "texto": e.get("x", ""), "ts": e.get("t", 0)}
            if e.get("q") == "e" and e.get("tm"):
                m["quien"] = e["tm"]
            salida.append(m)
    return salida


# ------------------------------------------------------------------ pruebas
def selftest():
    base, listas = {}, {}

    def falso(*c):
        op, a = c[0], c[1:]
        if op == "GET":
            return base.get(a[0])
        if op == "SET":
            if "NX" in a and a[0] in base:
                return None
            base[a[0]] = a[1]
            return "OK"
        if op == "INCR":
            base[a[0]] = str(int(base.get(a[0], 0)) + 1)
            return int(base[a[0]])
        if op == "MGET":
            return [base.get(k) for k in a]
        if op == "RPUSH":
            listas.setdefault(a[0], []).extend(a[1:])
            return len(listas[a[0]])
        if op == "LTRIM":
            listas[a[0]] = listas.get(a[0], [])[int(a[1]):]
            return "OK"
        if op == "LRANGE":
            return listas.get(a[0], [])[int(a[1]):]
        if op == "EXPIRE":
            return 1
        raise AssertionError(c)
    configurar(falso)
    t0 = 1_800_000_000
    cli = {"Nombre": "Ana", "Apellido": "Paz", "Proyecto": "COMUNIDAD EVOLUTIVA - PUEBLO ESTHER", "Lote": "9",
           "Manzana": "C"}
    # cliente de antes: se suma la charla que ya tenia
    previo = [{"tipo": "cliente", "texto": "hola", "ts": t0 - 100}, {"tipo": "bot", "texto": "¡Hola!", "ts": t0 - 99}]
    anotar("549341", "como va la obra?", "Te cuento cómo viene CEPE…", cliente=cli, tema=None,
           extra={"barrio": "CEPE"}, ts=t0, previo=previo)
    h = historial("549341")
    assert [m["tipo"] for m in h] == ["cliente", "bot", "cliente", "bot"] and h[0]["texto"] == "hola"
    f = json.loads(base["ficha:549341"])
    assert f["barrio"] == "CEPE" and f["primera"] == t0 - 100 and f["n"] == 1 and f["lote"] == "9"
    assert semaforo(f, ahora=t0 + 10)["color"] == "verde"
    assert oportunidades("hola, quiero comprar otro lote para mi hijo") == ["compra"]
    assert oportunidades("me puedo cambiar de lote?") == ["cambio"]
    assert oportunidades("quiero vender mi lote") == ["venta"]
    assert oportunidades("quiero rescindir y que me devuelvan la plata") == ["riesgo"]
    assert oportunidades("como viene la luz?") == []
    # insiste sin novedades y despues se enoja
    anotar("549341", "y? nada todavia?", "Todavía no…", cliente=cli, extra={"sin_novedad": 2}, ts=t0 + 50)
    s = semaforo(json.loads(base["ficha:549341"]), ahora=t0 + 60)
    assert s["color"] == "amarillo" and s["motivos"] == ["Insiste con los avances"], s
    anotar("549341", "esto es una verguenza, nadie contesta", "Te entiendo…", cliente=cli, tema="inquietud",
           ts=t0 + 70)
    s = semaforo(json.loads(base["ficha:549341"]), ahora=t0 + 80)
    assert s["color"] == "rojo" and s["animo"] == "molesto" and s["motivos"][0] == "Molesto o con una queja", s
    # lo resolvio alguien del equipo: vuelve a verde
    assert semaforo(json.loads(base["ficha:549341"]), {"estado": "resuelto", "ts": t0 + 90}, ahora=t0 + 95)["color"] == \
        "verde"
    # dos semanas despues, lo viejo ya no cuenta
    assert semaforo(json.loads(base["ficha:549341"]), ahora=t0 + 15 * 86400)["color"] == "verde"
    # pide una persona dos veces -> rojo; con agenda -> rojo
    anotar("549342", "quiero hablar con una persona", "…", tema="humano", ts=t0)
    assert semaforo(json.loads(base["ficha:549342"]), ahora=t0)["color"] == "amarillo"
    anotar("549342", "necesito una reunion", "https://calendly…", tema="humano", extra={"agenda": True}, ts=t0 + 5)
    s = semaforo(json.loads(base["ficha:549342"]), ahora=t0 + 6)
    assert s["color"] == "rojo" and s["reunion"], s
    # lo que el bot no entendio queda en una lista para mejorarlo
    anotar("549343", "tienen cochera?", "No te terminé de entender", extra={"no_entendido": True, "barrio": "CEPE"},
           ts=t0)
    assert json.loads(listas["no_entendidas"][-1])["x"] == "tienen cochera?"
    # mensaje del equipo
    anotar_equipo("549342", "Hola, te llamo mañana", "ana", ts=t0 + 7)
    assert historial("549342")[-1] == {"tipo": "equipo", "texto": "Hola, te llamo mañana", "ts": t0 + 7, "quien": "ana"}
    assert semaforo(json.loads(base["ficha:549342"]), ahora=t0 + 8)["color"] == "verde"   # ya lo atendieron
    # conforme
    anotar("549344", "genial, muchas gracias!", "¡De nada!", ts=t0)
    assert semaforo(json.loads(base["ficha:549344"]), ahora=t0)["animo"] == "conforme"
    # tope de mensajes
    for i in range(LOG_MAX + 10):
        listas.setdefault("log:549345", []).append(_entrada("c", str(i), t0))
    anotar("549345", "ultimo", None, ts=t0)
    assert len(listas["log:549345"]) == LOG_MAX
    # actividad por dia: mensajes, clientes distintos y nuevos
    act = {x["dia"]: x for x in actividad(3, ahora=t0 + 60)}
    hoy = act[_dia(t0)]
    assert hoy == {"dia": _dia(t0), "mensajes": 8, "clientes": 5, "nuevos": 5, "no_entendidos": 1}, hoy
    h = horarios(1, ahora=t0 + 60)
    assert sum(h) == 8 and h[datetime.datetime.fromtimestamp(t0, _TZ_AR).hour] >= 1, h
    assert len(act) == 3
    # numero de prueba del equipo: queda la charla, pero sin estadisticas, señales ni oportunidades
    antes = actividad(1, ahora=t0 + 60)[-1]
    cli_p = {"Nombre": "Pablo", "Apellido": "Cofano (prueba)", "Proyecto": "CEPE", "Lote": "prueba"}
    anotar("549347", "quiero comprar otro lote, esto es una verguenza", "…", cliente=cli_p, tema="inquietud",
           extra={"prueba": True, "no_entendido": True}, ts=t0)
    fp = json.loads(base["ficha:549347"])
    assert fp["prueba"] and not fp.get("oport") and not fp.get("senales") and fp["n"] == 1, fp
    assert actividad(1, ahora=t0 + 60)[-1] == antes
    assert len(listas["log:549347"]) == 2
    sp = semaforo(fp, ahora=t0 + 1)
    assert sp["color"] == "gris" and sp["oport"] == [] and sp["prueba"], sp
    # cliente sensible segun el tablero de Gestion: aviso en el panel y nunca verde
    sens = {"perfil": "Reclamos reiterados.", "protocolo": "Respuesta institucional firme.", "estado": "critico"}
    anotar("549348", "hola, como viene la obra?", "…", cliente=cli, extra={"sensible": sens}, ts=t0)
    ss = semaforo(json.loads(base["ficha:549348"]), ahora=t0 + 1)
    assert ss["color"] == "amarillo" and ss["sensible"] == sens and "Cliente sensible" in ss["motivos"][-1], ss
    anotar("549348", "gracias", "…", cliente=cli, extra={"sensible": None}, ts=t0 + 2)   # ya no figura
    assert "sensible" not in json.loads(base["ficha:549348"])
    # sin Redis o con Redis caido: no rompe
    configurar(lambda *c: (_ for _ in ()).throw(ConnectionError("caido")))
    anotar("549346", "hola", "hola", ts=t0)
    configurar(None)
    anotar("549346", "hola", "hola", ts=t0)
    logger.info("registro selftest OK")


if __name__ == "__main__":
    import sys
    logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)-8s | %(message)s")
    if "--selftest" in sys.argv:
        selftest()
