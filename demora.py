#!/usr/bin/env python3
"""
Demoras "humanas" para el bot de WhatsApp.

El bot no contesta al instante: cada mensaje del cliente queda en una cola y la
respuesta sale una media hora despues (entre 25 y 35 min), solo en horario de oficina
(lun-vie 9 a 17, hora de Argentina, sin feriados). Si el cliente manda varios
mensajes seguidos mientras espera, se leen todos juntos y se contesta una vez,
como haria una persona.

Limite de WhatsApp: fuera de las 24 h desde el ultimo mensaje del cliente no se
le puede escribir texto libre (solo plantillas aprobadas). Por eso, si la
proxima apertura de oficina cae despues de esa ventana (ej. mensaje de un
viernes a la noche), la respuesta sale antes de que venza, en un horario
razonable (9 a 21), aunque sea fin de semana.

Donde vive la cola:
  - Con Redis (Upstash): sorted set "cola" (numero -> hora de envio) y una lista
    "pend:{numero}" con los mensajes que esperan respuesta. Sobrevive a que
    Render duerma o redespliegue el servicio.
  - Sin Redis (pruebas locales): en memoria.

Quien despierta al bot a la hora de enviar:
  - QStash (Upstash) llama a BOT_URL/despertar a esa hora. Esto despierta a
    Render aunque este dormido. Variables: QSTASH_TOKEN, BOT_URL.
  - Ademas, mientras el proceso esta despierto, un hilo revisa la cola cada 20 s.

Uso:
    python demora.py --selftest
"""
import json
import logging
import os
import random
import sys
import threading
import time
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import requests

logger = logging.getLogger("chatbot")

TZ = ZoneInfo("America/Argentina/Buenos_Aires")
HORA_ABRE, HORA_CIERRA = 9, 17          # horario de oficina [9, 17)
DIAS_HABILES = {0, 1, 2, 3, 4}          # lunes a viernes
# Horario "razonable" para contestar fuera de oficina cuando la ventana de 24 h
# de WhatsApp no deja esperar a la proxima apertura.
HORA_RAZONABLE = (9, 21)

VENTANA = 24 * 3600                     # ventana de 24 h de WhatsApp
MARGEN_VENTANA = 20 * 60                # no apurarla al ultimo minuto


def _feriados() -> set:
    """Fechas sin atencion, en FERIADOS="2026-12-08,2026-12-25,..." (AAAA-MM-DD)."""
    crudo = os.environ.get("FERIADOS", "2026-11-23,2026-12-08,2026-12-25,2027-01-01")
    out = set()
    for d in crudo.split(","):
        try:
            out.add(date.fromisoformat(d.strip()))
        except ValueError:
            if d.strip():
                logger.error(f"FERIADOS: fecha invalida {d!r}")
    return out


FERIADOS = _feriados()


def sortear_demora() -> float:
    """Segundos de espera: una media hora, variando entre 25 y 35 minutos para que no
    parezca un reloj (pedido de Marketing, 17/12). Se puede cambiar en Render con DEMORA_MIN="25,35"."""
    try:
        lo, hi = (float(x) for x in os.environ.get("DEMORA_MIN", "25,35").split(","))
    except ValueError:
        lo, hi = 25.0, 35.0
    return random.uniform(lo, hi) * 60


def _dia_habil(d: date) -> bool:
    return d.weekday() in DIAS_HABILES and d not in FERIADOS


def en_horario(dt: datetime) -> bool:
    return _dia_habil(dt.date()) and HORA_ABRE <= dt.hour < HORA_CIERRA


def proxima_apertura(dt: datetime) -> datetime:
    """Proximo momento de apertura de oficina estrictamente posterior a dt."""
    c = dt.replace(hour=HORA_ABRE, minute=0, second=0, microsecond=0)
    if c <= dt:
        c += timedelta(days=1)
    while not _dia_habil(c.date()):
        c += timedelta(days=1)
    return c


def inmediata() -> bool:
    """RESPUESTA_INMEDIATA=1 en Render: contesta apenas llega el mensaje, a cualquier
    hora, sin demoras humanas. Sacando la variable (o en 0) vuelven las demoras."""
    return os.environ.get("RESPUESTA_INMEDIATA", "").strip().lower() in ("1", "si", "true")


def hora_de_envio(t_msg: float, demora: float | None = None) -> float:
    """Timestamp (UTC) en el que sale la respuesta a un mensaje recibido en t_msg."""
    if inmediata():
        return t_msg
    demora = sortear_demora() if demora is None else demora
    t = datetime.fromtimestamp(t_msg + demora, TZ)
    if not en_horario(t):
        # al abrir no contestamos a todos a las 9:00 en punto
        t = proxima_apertura(t) + timedelta(minutes=random.uniform(3, 40))
    ts = t.timestamp()

    limite = t_msg + VENTANA - MARGEN_VENTANA
    if ts > limite:
        # la oficina abre tarde para la ventana de WhatsApp: contestamos antes,
        # en el ultimo horario razonable que entre en la ventana.
        c = datetime.fromtimestamp(limite - random.uniform(10, 50) * 60, TZ)
        while not (HORA_RAZONABLE[0] <= c.hour < HORA_RAZONABLE[1]) and c.timestamp() > t_msg:
            c -= timedelta(minutes=30)
        ts = max(c.timestamp(), t_msg + 60)
    return ts


# ------------------------------- cola -------------------------------

class Cola:
    """Mensajes que esperan respuesta. `redis` es la funcion _redis(*cmd) del bot,
    o None para usar memoria (pruebas locales)."""

    TTL_PEND = 8 * 24 * 3600

    def __init__(self, redis=None):
        self.redis = redis
        self._cola = {}   # numero -> ts de envio
        self._pend = {}   # numero -> [mensajes]
        self._lock = threading.Lock()
        # cuanto tarde salio la respuesta mas atrasada de la ultima vuelta (segundos): si el
        # bot estaba dormido a la hora de mandar, sale cuando algo lo despierta
        self.ultimo_atraso = 0.0

    def encolar(self, numero: str, msg: dict, demora: float | None = None, inmediato: bool = False):
        """Guarda el mensaje {"texto", "id", "ts"}. Devuelve la hora de envio si
        se programo una respuesta nueva, o None si el mensaje se suma a una
        respuesta que ya estaba programada (se van a leer juntos).
        `inmediato`: sale ya, a cualquier hora (numeros de prueba del equipo)."""
        if self.redis:
            self.redis("RPUSH", f"pend:{numero}", json.dumps(msg, ensure_ascii=False))
            self.redis("EXPIRE", f"pend:{numero}", str(self.TTL_PEND))
            ts = msg["ts"] if inmediato else hora_de_envio(msg["ts"], demora)
            nuevo = self.redis("ZADD", "cola", "NX", str(ts), numero)
            return ts if nuevo else None
        with self._lock:
            self._pend.setdefault(numero, []).append(msg)
            if numero in self._cola:
                return None
            ts = msg["ts"] if inmediato else hora_de_envio(msg["ts"], demora)
            self._cola[numero] = ts
            return ts

    def proxima(self):
        """Hora de la proxima respuesta programada (timestamp), o None si no hay."""
        if self.redis:
            r = self.redis("ZRANGE", "cola", "0", "0", "WITHSCORES") or []
            return float(r[1]) if len(r) >= 2 else None
        with self._lock:
            return min(self._cola.values(), default=None)

    def vencidos(self, ahora: float | None = None) -> list:
        """[(numero, [mensajes])] cuya hora de envio ya llego. Cada numero se
        entrega una sola vez aunque haya varios procesos mirando la cola."""
        ahora = time.time() if ahora is None else ahora
        out = []
        self.ultimo_atraso = 0.0
        if self.redis:
            for numero in self.redis("ZRANGEBYSCORE", "cola", "-inf", str(ahora)) or []:
                try:
                    programada = float(self.redis("ZSCORE", "cola", numero) or ahora)
                except Exception:
                    programada = ahora
                if self.redis("ZREM", "cola", numero) != 1:
                    continue  # otro proceso ya lo tomo
                tmp = f"proc:{numero}:{time.time_ns()}"
                try:
                    self.redis("RENAME", f"pend:{numero}", tmp)  # atomico
                except Exception:
                    continue  # no habia mensajes pendientes
                crudos = self.redis("LRANGE", tmp, "0", "-1") or []
                self.redis("DEL", tmp)
                msgs = [json.loads(x) for x in crudos]
                if msgs:
                    out.append((numero, msgs))
                    self.ultimo_atraso = max(self.ultimo_atraso, ahora - programada)
            return out
        with self._lock:
            for numero, ts in list(self._cola.items()):
                if ts <= ahora:
                    del self._cola[numero]
                    msgs = self._pend.pop(numero, [])
                    if msgs:
                        out.append((numero, msgs))
                        self.ultimo_atraso = max(self.ultimo_atraso, ahora - ts)
        return out

    def pendientes(self) -> int:
        """Cuantas respuestas hay programadas."""
        if self.redis:
            return int(self.redis("ZCARD", "cola") or 0)
        with self._lock:
            return len(self._cola)


def programar_despertar(ts: float) -> bool:
    """Pide a QStash que llame a BOT_URL/despertar a la hora ts, asi Render se
    despierta aunque este dormido. False si no esta configurado o fallo."""
    if os.environ.get("CHATBOT_MODO_PRUEBA") == "1":
        return False  # las pruebas nunca programan despertares reales
    token = os.environ.get("QSTASH_TOKEN", "")
    bot_url = (os.environ.get("BOT_URL") or os.environ.get("RENDER_EXTERNAL_URL") or "").rstrip("/")
    if not (token and bot_url):
        return False
    base = os.environ.get("QSTASH_URL", "https://qstash.upstash.io").rstrip("/")
    try:
        r = requests.post(
            f"{base}/v2/publish/{bot_url}/despertar",
            headers={"Authorization": f"Bearer {token}",
                     "Upstash-Not-Before": str(int(ts) + 5),
                     "Upstash-Retries": "3"},
            data=b"", timeout=10,
        )
        r.raise_for_status()
        return True
    except Exception as e:
        logger.error(f"QStash: no se pudo programar el despertar: {e}")
        return False


def selftest():
    def local(*a):
        return datetime(*a, tzinfo=TZ).timestamp()

    def ver(ts):
        return datetime.fromtimestamp(ts, TZ)

    random.seed(1)
    # martes 21/10/2026 10:00 + 20 min -> 10:20, en horario
    assert ver(hora_de_envio(local(2026, 10, 21, 10, 0), 20 * 60)) == datetime(2026, 10, 21, 10, 20, tzinfo=TZ)
    # 17:50 + 30 min = 18:20 -> pasa al dia siguiente entre 9:03 y 9:40
    t = ver(hora_de_envio(local(2026, 10, 21, 17, 50), 30 * 60))
    assert t.date() == date(2026, 10, 22) and t.hour == 9 and 3 <= t.minute <= 40
    # 3 de la manana -> ese mismo dia al abrir
    t = ver(hora_de_envio(local(2026, 10, 22, 3, 0), 10 * 60))
    assert t.date() == date(2026, 10, 22) and t.hour == 9
    # domingo 22:00 -> lunes a la manana (entra en la ventana de 24 h)
    t = ver(hora_de_envio(local(2026, 10, 25, 22, 0), 10 * 60))
    assert t.date() == date(2026, 10, 26) and t.hour == 9
    # viernes 19:00: el lunes vence la ventana -> sabado antes de las 18:40
    t0 = local(2026, 10, 23, 19, 0)
    ts = hora_de_envio(t0, 10 * 60)
    t = ver(ts)
    assert t.date() == date(2026, 10, 24) and 9 <= t.hour < 21
    assert ts <= t0 + VENTANA - MARGEN_VENTANA
    # sabado 8:00: la ventana vence domingo 7:40 -> sabado a la noche, no de madrugada
    t0 = local(2026, 10, 24, 8, 0)
    t = ver(hora_de_envio(t0, 10 * 60))
    assert t.date() == date(2026, 10, 24) and 9 <= t.hour < 21
    # feriado: mensaje del martes 8/12/2026 al mediodia -> miercoles 9 a la manana
    t = ver(hora_de_envio(local(2026, 12, 8, 12, 0), 20 * 60))
    assert t.date() == date(2026, 12, 9) and t.hour == 9
    # lunes 7/12 17:55: el miercoles ya no entra en la ventana -> sale el feriado, de dia
    t0 = local(2026, 12, 7, 17, 55)
    ts = hora_de_envio(t0, 20 * 60)
    assert ver(ts).date() == date(2026, 12, 8) and ts <= t0 + VENTANA - MARGEN_VENTANA
    # la demora sorteada queda entre 25 y 35 minutos (salvo que DEMORA_MIN diga otra cosa)
    if not os.environ.get("DEMORA_MIN"):
        assert all(25 * 60 <= sortear_demora() <= 35 * 60 for _ in range(2000))
    # 16:50 + 20 min = 17:10, ya cerrado -> dia siguiente a la manana
    t = ver(hora_de_envio(local(2026, 10, 21, 16, 50), 20 * 60))
    assert t.date() == date(2026, 10, 22) and t.hour == 9

    # cola en memoria: el segundo mensaje se suma a la respuesta ya programada
    c = Cola()
    t0 = local(2026, 10, 21, 10, 0)
    ts = c.encolar("1", {"texto": "hola", "id": "a", "ts": t0}, demora=600)
    assert ts == t0 + 600
    assert c.encolar("1", {"texto": "soy juan", "id": "b", "ts": t0 + 30}) is None
    assert c.vencidos(t0 + 599) == []
    (num, msgs), = c.vencidos(t0 + 601)
    assert num == "1" and [m["texto"] for m in msgs] == ["hola", "soy juan"]
    assert c.vencidos(t0 + 9999) == []   # se entrega una sola vez
    # despues de responder, un mensaje nuevo programa otra respuesta
    assert c.encolar("1", {"texto": "gracias", "id": "c", "ts": t0 + 700}, demora=600) == t0 + 1300
    assert c.proxima() == t0 + 1300 and Cola().proxima() is None

    # cola con Redis falso (mismos comandos que usa Upstash)
    db = {"z": {}, "l": {}}

    def fake(*cmd):
        op = cmd[0]
        if op == "RPUSH":
            db["l"].setdefault(cmd[1], []).append(cmd[2])
            return len(db["l"][cmd[1]])
        if op in ("EXPIRE", "DEL"):
            if op == "DEL":
                db["l"].pop(cmd[1], None)
            return 1
        if op == "ZADD":
            _, _, nx, score, member = cmd
            assert nx == "NX"
            if member in db["z"]:
                return 0
            db["z"][member] = float(score)
            return 1
        if op == "ZRANGEBYSCORE":
            return [k for k, v in db["z"].items() if v <= float(cmd[3])]
        if op == "ZREM":
            return 1 if db["z"].pop(cmd[2], None) is not None else 0
        if op == "ZSCORE":
            v = db["z"].get(cmd[2])
            return None if v is None else str(v)
        if op == "ZCARD":
            return len(db["z"])
        if op == "RENAME":
            if cmd[1] not in db["l"]:
                raise RuntimeError("ERR no such key")
            db["l"][cmd[2]] = db["l"].pop(cmd[1])
            return "OK"
        if op == "LRANGE":
            return list(db["l"].get(cmd[1], []))
        if op == "ZRANGE":  # Upstash devuelve [miembro, puntaje] como texto
            orden = sorted(db["z"].items(), key=lambda kv: kv[1])[:1]
            return [x for k, v in orden for x in (k, str(v))]
        raise AssertionError(op)

    c = Cola(fake)
    assert c.encolar("2", {"texto": "hola", "id": "a", "ts": t0}, demora=600) == t0 + 600
    assert c.encolar("2", {"texto": "lote?", "id": "b", "ts": t0 + 5}) is None
    assert c.proxima() == t0 + 600
    assert c.pendientes() == 1
    (num, msgs), = c.vencidos(t0 + 700)
    assert [m["texto"] for m in msgs] == ["hola", "lote?"] and not db["z"] and not db["l"]
    assert c.proxima() is None and c.pendientes() == 0
    assert c.ultimo_atraso == 100   # salio 100 s despues de lo programado

    assert not programar_despertar(t0) or os.environ.get("QSTASH_TOKEN")

    # modo inmediato: sale a la hora del mensaje, aunque sea domingo a la noche
    os.environ["RESPUESTA_INMEDIATA"] = "1"
    try:
        domingo = local(2026, 10, 25, 23, 0)
        assert hora_de_envio(domingo) == domingo
    finally:
        del os.environ["RESPUESTA_INMEDIATA"]
    assert hora_de_envio(domingo) > domingo
    # numeros de prueba del equipo: al instante aunque sea domingo a la noche, en memoria y con Redis
    assert Cola().encolar("9", {"texto": "hola", "id": "p", "ts": domingo}, inmediato=True) == domingo
    assert Cola(fake).encolar("9", {"texto": "hola", "id": "p", "ts": domingo}, inmediato=True) == domingo
    (num, msgs), = Cola(fake).vencidos(domingo + 1)
    assert num == "9" and msgs[0]["texto"] == "hola"
    logger.info("demora selftest OK")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    if len(sys.argv) > 1 and sys.argv[1] == "--selftest":
        selftest()
        sys.exit(0)
    print(__doc__)
