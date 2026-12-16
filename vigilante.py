"""Vigilante de preventa Rawayana (Caracas, 2 y 3 de abril 2027).

Corre cada pocos minutos (Programador de tareas de Windows). Revisa:
  - Google Noticias (RSS) con varias busquedas.
  - Paginas de la banda y boleteras definidas en config.json.
Si encuentra algo nuevo: notificacion de Windows + Telegram (si esta configurado)
y lo anota en alertas.jsonl (lo lee la tarea de Claude para crear la tarea en Notion).

Uso:
  python vigilante.py            # revision normal
  python vigilante.py --prueba   # manda un aviso de prueba por todos los canales
"""
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

BASE = Path(__file__).resolve().parent
CONFIG = BASE / "config.json"
STATE = BASE / "estado.json"
PREVENTA = BASE / "preventa.json"   # fecha/link de la preventa cuando se sepa
PREVENTA_RAW = "https://raw.githubusercontent.com/rengifomarketing1/vigilante-rawayana/main/preventa.json"
VE = timezone(timedelta(hours=-4))  # hora de Venezuela
IN_CLOUD = bool(os.environ.get("GITHUB_ACTIONS"))
# minutos antes de la apertura en que se avisa
RECORDATORIOS = [(1440, "24 horas"), (180, "3 horas"), (60, "1 hora"), (30, "30 minutos"), (10, "10 minutos"), (0, "0")]
ALERTS = BASE / "alertas.jsonl"
LOG = BASE / "registro.log"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120 Safari/537.36"


def log(msg):
    line = f"{datetime.now():%Y-%m-%d %H:%M:%S} {msg}"
    with LOG.open("a", encoding="utf-8") as f:
        f.write(line + "\n")
    # recorta el registro si crece mucho
    if LOG.stat().st_size > 500_000:
        LOG.write_text("\n".join(LOG.read_text(encoding="utf-8").splitlines()[-2000:]) + "\n", encoding="utf-8")


def fetch(url, timeout=25):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "es-419,es;q=0.9"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", errors="replace")


def load_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def toast(title, body):
    """Notificacion nativa de Windows (sin instalar nada)."""
    if sys.platform != "win32":
        return
    def esc(s):
        return (s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
                 .replace('"', "&quot;").replace("'", "''"))
    ps = f"""
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null
$x = New-Object Windows.Data.Xml.Dom.XmlDocument
$x.LoadXml('<toast scenario="reminder"><visual><binding template="ToastGeneric"><text>{esc(title)}</text><text>{esc(body)}</text></binding></visual><audio src="ms-winsoundevent:Notification.Looping.Alarm" loop="false"/><actions><action content="OK" arguments="ok"/></actions></toast>')
$t = New-Object Windows.UI.Notifications.ToastNotification $x
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('{{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}}\\WindowsPowerShell\\v1.0\\powershell.exe').Show($t)
"""
    try:
        subprocess.Popen(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=0x08000000)
    except Exception as e:
        log(f"toast error: {e}")


ESTADO_RAW = "https://raw.githubusercontent.com/rengifomarketing1/vigilante-rawayana/main/estado.json"
_SUBS_CACHE = None


def suscriptores():
    """Chats aprobados (ademas de Roger) que reciben los avisos."""
    global _SUBS_CACHE
    if _STATE is not None:
        return list(_STATE.get("suscriptores", []))
    if _SUBS_CACHE is None:  # en la PC: lee la lista de la nube
        try:
            _SUBS_CACHE = json.loads(fetch(ESTADO_RAW + f"?t={int(time.time())}", timeout=15)).get("suscriptores", [])
        except Exception:
            _SUBS_CACHE = []
    return list(_SUBS_CACHE)


def aviso_todos(cfg, text):
    """Manda un aviso a Roger y a todas las personas aprobadas."""
    ok = telegram(cfg, text)
    for c in suscriptores():
        telegram(cfg, text, chat=str(c))
    return ok


def telegram(cfg, text, chat=None):
    # En GitHub el token y el chat vienen de los "secrets" (variables de entorno)
    token = os.environ.get("TELEGRAM_BOT_TOKEN") or cfg.get("telegram_bot_token", "")
    chat = chat or os.environ.get("TELEGRAM_CHAT_ID") or str(cfg.get("telegram_chat_id", ""))
    token, chat = token.strip("﻿ \r\n\t"), chat.strip("﻿ \r\n\t")
    if not token or not chat:
        return False
    data = urllib.parse.urlencode({"chat_id": chat, "text": text, "disable_web_page_preview": "false"}).encode()
    try:
        urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data=data, timeout=20)
        return True
    except Exception as e:
        log(f"telegram error: {e}")
        return False


_STATE = None  # estado de la revision actual (para el modo insistente)


def secreto(cfg, env, key):
    return (os.environ.get(env) or str(cfg.get(key, ""))).strip("﻿ \r\n\t")


def ntfy(cfg, title, body, link="", urgente=False):
    """Notificacion push en la app ntfy (iPhone/Android)."""
    topic = secreto(cfg, "NTFY_TOPIC", "ntfy_topic")
    if not topic:
        return False
    data = {"topic": topic, "title": title[:120], "message": (body or title)[:1500],
            "priority": 5 if urgente else 4, "tags": ["rotating_light" if urgente else "ticket"]}
    if link.startswith("http"):
        data["click"] = link
        data["actions"] = [{"action": "view", "label": "Abrir", "url": link}]
    try:
        req = urllib.request.Request("https://ntfy.sh/", data=json.dumps(data).encode(),
                                     headers={"Content-Type": "application/json", "User-Agent": UA})
        urllib.request.urlopen(req, timeout=20)
        return True
    except Exception as e:
        log(f"ntfy error: {e}")
        return False


def llamar(cfg, texto):
    """Llamada de voz por Telegram (CallMeBot)."""
    user = secreto(cfg, "CALLMEBOT_USER", "callmebot_user")
    if not user:
        return False
    q = urllib.parse.urlencode({"user": user, "text": texto[:250], "lang": "es-US-Standard-A",
                                "rpt": "3", "cc": "missed"})
    try:
        r = fetch("https://api.callmebot.com/start.php?" + q, timeout=60)
        txt = re.sub(r"<[^>]+>", " ", r)
        txt = re.sub(r"\s+", " ", txt).strip()[:200]
        log(f"llamada: {txt}")
        return True
    except Exception as e:
        log(f"llamada error: {e}")
        return False


def critico(cfg, title, body, link="", voz=None):
    """Aviso importante: Telegram + ntfy urgente + llamada, y activa el modo insistente (solo en la nube)."""
    telegram(cfg, f"🚨🚨🚨 {title.upper()}\n\n{body}\n\n👉 {link}\n\nResponde /ok para que deje de insistir.")
    for c in suscriptores():  # a los demas: el aviso fuerte una vez (sin insistir)
        telegram(cfg, f"🚨🚨🚨 {title.upper()}\n\n{body}\n\n👉 {link}", chat=str(c))
    ntfy(cfg, title, body, link, urgente=True)
    llamar(cfg, voz or f"Atención Roger. {title}. Revisa Telegram ya.")
    if _STATE is not None:
        ahora = time.time()
        _STATE["insistir"] = {"titulo": title, "texto": body, "link": link, "desde": ahora,
                              "ultimo_msg": ahora, "ultima_llamada": ahora, "n": 0}


def insistir(cfg, state):
    ins = state.get("insistir")
    if not ins:
        return
    ahora = time.time()
    if ahora - ins["desde"] > 60 * 60:  # maximo 1 hora insistiendo
        telegram(cfg, "⏹ Dejé de insistir (pasó 1 hora). Escribe /estado para ver lo último.")
        state.pop("insistir")
        return
    if ahora - ins["ultimo_msg"] >= 100:
        ins["n"] += 1
        ins["ultimo_msg"] = ahora
        telegram(cfg, f"🔁 ({ins['n']}) {ins['titulo'].upper()}\n\n{ins['texto']}\n👉 {ins['link']}\n\nResponde /ok para que pare.")
        ntfy(cfg, f"🔁 {ins['titulo']}", ins["texto"], ins["link"], urgente=True)
    if ahora - ins["ultima_llamada"] >= 10 * 60:
        ins["ultima_llamada"] = ahora
        llamar(cfg, f"Atención Roger. Sigue pendiente: {ins['titulo']}. Responde o k en Telegram.")


def alert(cfg, title, body, link="", prueba=False):
    log(f"ALERTA: {title} | {body} | {link}")
    if IN_CLOUD and not prueba:
        with ALERTS.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"fecha": datetime.now().isoformat(timespec="seconds"), "titulo": title,
                                "detalle": body, "link": link}, ensure_ascii=False) + "\n")
        critico(cfg, title, body, link, voz="Atención Roger. Hay una noticia nueva sobre la preventa de Rawayana. Revisa Telegram ya.")
        return
    if not prueba:
        with ALERTS.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"fecha": datetime.now().isoformat(timespec="seconds"), "titulo": title,
                                "detalle": body, "link": link}, ensure_ascii=False) + "\n")
    toast(title, f"{body}\n{link}"[:250])
    if prueba:  # en la PC solo Telegram de prueba; los avisos reales por Telegram los manda la nube (evita duplicados)
        telegram(cfg, f"🧪 {title}\n\n{body}\n{link}")


# ------------------------------------------------- noticias sin repeticiones
STOP = set("""para como cual cuales cuando donde desde entre este esta estos estas sobre todo todos todas
tras pero porque segun sera seran sus nuevo nueva nuevos nuevas mas muy hasta hace tiene tienen aqui
asi esto eso esos esas solo cada otro otra otros otras conoce conozca revela revelan mira sabe
rawayana venezuela noticia noticias video""".split())
URGENTE_RE = re.compile(r"agotad|nueva fecha|cambi[oa] de fecha|suspend|cancel|posterg|adelant|"
                        r"ya (est[aá]n )?(a la )?venta|inici[oó] la (pre)?venta|abri[oó] la (pre)?venta|"
                        r"preventa (hoy|abre|inicia)|cuarta fecha|nuevo concierto", re.I)
RESUMEN_CADA = 6 * 3600  # como maximo un resumen de noticias cada 6 horas


def _tokens(title):
    import unicodedata
    t = title.rsplit(" - ", 1)[0].lower()  # quita el nombre del medio
    t = "".join(c for c in unicodedata.normalize("NFD", t) if unicodedata.category(c) != "Mn")
    return {w for w in re.findall(r"[a-z0-9]{4,}", t) if w not in STOP}


def _parecida(tok, otros, umbral=0.3):
    for o in otros:
        o = set(o)
        if tok and o and len(tok & o) / len(tok | o) >= umbral:
            return True
    return False


def avisar_noticias(cfg, state, hits):
    """Agrupa noticias: la misma historia en varios medios = 1 aviso; maximo un resumen cada 6 h."""
    ahora = time.time()
    memoria = [m for m in state.get("news_alerted", []) if ahora - m["t"] < 10 * 86400]
    pendientes = state.get("news_pending", [])
    urgentes = []
    for title, link, pub in hits:
        tok = _tokens(title)
        if _parecida(tok, [m["tok"] for m in memoria] + [p["tok"] for p in pendientes]):
            log(f"noticia repetida (otro medio), no se avisa: {title}")
            continue
        item = {"t": ahora, "tok": sorted(tok), "title": title, "link": link, "pub": pub}
        (urgentes if URGENTE_RE.search(title) else pendientes).append(item)
    for u in urgentes:  # cambios importantes: aviso inmediato y fuerte
        memoria.append(u)
        if IN_CLOUD:
            critico(cfg, "Rawayana: noticia importante", u["title"], u["link"],
                    voz="Atención Roger. Hay una noticia importante sobre las entradas de Rawayana. Revisa Telegram.")
        else:
            toast("Rawayana: noticia importante", u["title"])
    if pendientes and ahora - state.get("news_last_sent", 0) >= RESUMEN_CADA:
        lineas = "\n\n".join(f"• {p['title']}\n  {p['link']}" for p in pendientes[:5])
        extra = f"\n\n(+{len(pendientes) - 5} más)" if len(pendientes) > 5 else ""
        titulo = "Rawayana: noticia nueva" if len(pendientes) == 1 else f"Rawayana: {len(pendientes)} noticias nuevas"
        log(f"RESUMEN noticias: {len(pendientes)}")
        if IN_CLOUD:
            aviso_todos(cfg, f"📰 {titulo}\n\n{lineas}{extra}\n\n(Las repetidas en otros medios no te las mando.)")
            ntfy(cfg, titulo, pendientes[0]["title"], pendientes[0]["link"])
        else:
            toast(titulo, pendientes[0]["title"])
        memoria.extend(pendientes)
        pendientes = []
        state["news_last_sent"] = ahora
    state["news_alerted"] = memoria[-300:]
    state["news_pending"] = pendientes


# ---------------------------------------------------------------- preventa
def load_preventa():
    """Lee la fecha de la preventa: archivo local en la nube, o la copia de GitHub desde la PC."""
    if IN_CLOUD or not PREVENTA_RAW:
        return load_json(PREVENTA, {})
    try:
        return json.loads(fetch(PREVENTA_RAW + f"?t={int(time.time())}", timeout=15))
    except Exception:
        return load_json(PREVENTA, {})


def parse_fecha(txt):
    txt = txt.strip()
    for fmt in ("%d/%m/%Y %H:%M", "%d/%m/%y %H:%M", "%Y-%m-%d %H:%M", "%d-%m-%Y %H:%M", "%d/%m/%Y %I:%M%p", "%d/%m/%Y %I:%M %p"):
        try:
            return datetime.strptime(txt.upper().replace(".", ""), fmt).replace(tzinfo=VE)
        except ValueError:
            pass
    m = re.match(r"(\d{1,2})/(\d{1,2})(?:\s+(\d{1,2}):(\d{2}))?$", txt)  # 15/01 10:00 (año actual o siguiente)
    if m:
        now = datetime.now(VE)
        d = datetime(now.year, int(m[2]), int(m[1]), int(m[3] or 9), int(m[4] or 0), tzinfo=VE)
        return d if d > now - timedelta(days=1) else d.replace(year=now.year + 1)
    return None


def fmt_fecha(d):
    dias = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]
    return f"{dias[d.weekday()]} {d:%d/%m/%Y} a las {d:%I:%M %p} (hora Venezuela)"


def check_reminders(cfg, state):
    p = load_preventa()
    if not p.get("inicio"):
        return
    try:
        t = datetime.fromisoformat(p["inicio"])
    except ValueError:
        return
    now = datetime.now(VE)
    if now > t + timedelta(hours=2):
        return
    enviados = state.setdefault("recordatorios", {}).setdefault(p["inicio"], [])
    vencidos = [(m, lbl) for m, lbl in RECORDATORIOS if m not in enviados and now >= t - timedelta(minutes=m)]
    if not vencidos:
        return
    m, lbl = min(vencidos)  # solo el mas cercano, para no mandar varios juntos
    enviados.extend(x for x, _ in vencidos)
    link = p.get("link") or "(link aún no confirmado: revisa las noticias)"
    donde = f"\n📍 {p['donde']}" if p.get("donde") else ""
    nota = f"\n📝 {p['nota']}" if p.get("nota") else ""
    if m == 0:
        titulo = "¡ABRIÓ LA PREVENTA DE RAWAYANA!"
        cuerpo = f"🚨🚨🚨 {titulo}\n\n👉 ENTRA YA: {link}{donde}{nota}\n\nSi hay fila virtual, no recargues la página."
    else:
        mins = max(1, round((t - now).total_seconds() / 60))
        falta = (f"{mins // 1440} día(s) y {mins % 1440 // 60} h" if mins >= 1440 else
                 f"{mins // 60} h {mins % 60:02d} min" if mins >= 60 else f"{mins} minutos")
        titulo = f"Faltan {falta} para la preventa de Rawayana"
        cuerpo = (f"⏰ {titulo}\n\n🗓 {fmt_fecha(t)}{donde}\n🔗 {link}{nota}\n\n"
                  "Ten listo: sesión iniciada en la boletera, cédula, tarjeta con saldo/límite "
                  "(y una de respaldo), buena conexión.")
    log(f"RECORDATORIO: {titulo}")
    if IN_CLOUD and m <= 10:  # 10 min antes y al abrir: todo a fondo + insistir
        voz = ("Atención Roger. Abrió la preventa de Rawayana. Entra ya." if m == 0 else
               "Atención Roger. En diez minutos abre la preventa de Rawayana. Prepárate.")
        critico(cfg, titulo, cuerpo.split("\n", 2)[-1], p.get("link", ""), voz=voz)
    elif IN_CLOUD:
        aviso_todos(cfg, cuerpo)
        ntfy(cfg, titulo, cuerpo, p.get("link", ""))
    else:
        toast(titulo, f"{fmt_fecha(t)}\n{link}")


# ------------------------------------------------------- comandos Telegram
AYUDA = ("🤖 Vigilante Rawayana — comandos:\n\n"
         "/fecha 15/01/2027 10:00 → guarda la fecha y hora de la preventa (hora Venezuela) y activa "
         "recordatorios 24 h, 3 h, 1 h, 30 min, 10 min y al abrir.\n"
         "/link https://... → guarda el link de compra.\n"
         "/donde Banesco / MiTickera… → guarda por dónde se vende.\n"
         "/nota texto → cualquier dato (tarjeta requerida, precios…).\n"
         "/estado → qué sé hasta ahora.\n"
         "/borrar → borra la fecha guardada.\n"
         "/ok → para el modo insistente (cuando te estoy avisando algo urgente).\n\n"
         "👥 Otras personas: que abran el bot y toquen Iniciar (quedan suscritas solas, sin llamada).\n"
         "/aprobar ID · /rechazar ID · /quitar ID · /personas (lista)\n\n"
         "Reviso cada ~5 minutos, así que la respuesta puede tardar unos minutos.")


def process_commands(cfg, state):
    token = (os.environ.get("TELEGRAM_BOT_TOKEN") or cfg.get("telegram_bot_token", "")).strip("﻿ \r\n\t")
    chat = (os.environ.get("TELEGRAM_CHAT_ID") or str(cfg.get("telegram_chat_id", ""))).strip("﻿ \r\n\t")
    if not token or not chat:
        return
    if cfg.get("bot_abierto", True) and state.get("solicitudes"):  # modo abierto: aprueba a quienes esperaban
        p = load_json(PREVENTA, {})
        fecha = fmt_fecha(datetime.fromisoformat(p["inicio"])) if p.get("inicio") else "aún sin fecha"
        subs = state.setdefault("suscriptores", [])
        for cid in state.pop("solicitudes"):
            if cid not in subs:
                subs.append(cid)
                telegram(cfg, f"🎉 ¡Listo! Ya recibes los avisos de las entradas de Rawayana.\n\n🗓 Venta: {fecha}\n"
                              f"📍 {p.get('donde', '—')}\n\n/estado → datos · /salir → dejar de recibir", chat=str(cid))
    off = state.get("tg_offset", 0)
    try:
        upd = json.loads(fetch(f"https://api.telegram.org/bot{token}/getUpdates?timeout=0&offset={off}"))
    except Exception as e:
        log(f"telegram getUpdates error: {e}")
        return
    for u in upd.get("result", []):
        state["tg_offset"] = u["update_id"] + 1
        msg = u.get("message") or {}
        text = (msg.get("text") or "").strip()
        cmd, _, arg = text.partition(" ")
        cmd = cmd.split("@")[0].lower()
        quien = str(msg.get("chat", {}).get("id", ""))
        if quien and quien != chat:  # otra persona: solo puede pedir unirse, salirse o ver el estado
            subs = state.setdefault("suscriptores", [])
            pend = state.setdefault("solicitudes", [])
            nombre = " ".join(x for x in [msg.get("from", {}).get("first_name", ""), msg.get("from", {}).get("last_name", "")] if x) or "Alguien"
            usuario = msg.get("from", {}).get("username")
            if int(quien) in subs:
                if cmd in ("/stop", "/salir"):
                    subs.remove(int(quien))
                    telegram(cfg, "👋 Listo, ya no te mandaré avisos. Escribe /start si quieres volver.", chat=quien)
                    telegram(cfg, f"ℹ️ {nombre} se salió de los avisos.")
                elif cmd == "/estado":
                    p = load_json(PREVENTA, {})
                    fecha = fmt_fecha(datetime.fromisoformat(p["inicio"])) if p.get("inicio") else "todavía no hay fecha"
                    telegram(cfg, f"📊 Rawayana Caracas\n\n🗓 Venta: {fecha}\n📍 {p.get('donde', '—')}\n🔗 {p.get('link', '—')}\n📝 {p.get('nota', '—')}", chat=quien)
                else:
                    telegram(cfg, "✅ Ya estás recibiendo los avisos de Rawayana.\n/estado → datos de la venta\n/salir → dejar de recibir avisos", chat=quien)
            elif cfg.get("bot_abierto", True) and cmd not in ("/stop", "/salir"):
                # modo abierto: cualquiera que escriba al bot queda suscrito (sin llamada ni insistencia)
                if int(quien) in pend:
                    pend.remove(int(quien))
                subs.append(int(quien))
                p = load_json(PREVENTA, {})
                fecha = fmt_fecha(datetime.fromisoformat(p["inicio"])) if p.get("inicio") else "aún sin fecha"
                telegram(cfg, f"🎉 ¡Listo, {nombre.split()[0]}! Ya recibes los avisos de las entradas de Rawayana.\n\n"
                              f"🗓 Venta: {fecha}\n📍 {p.get('donde', '—')}\n📝 {p.get('nota', '')}\n\n"
                              "Te aviso 24 h, 3 h, 1 h, 30 min, 10 min antes y al abrir, y si hay cambios importantes.\n"
                              "/estado → datos de la venta · /salir → dejar de recibir avisos", chat=quien)
                n = len(subs)
                if n <= 20 or n % 25 == 0:  # no llenarte el chat si se une mucha gente
                    telegram(cfg, f"👤 {nombre}{f' (@{usuario})' if usuario else ''} se unió a los avisos. Total: {n} persona(s) además de ti.")
            elif int(quien) not in pend and cmd not in ("/stop", "/salir"):
                pend.append(int(quien))
                telegram(cfg, "🙌 Hola. Le pedí permiso a Roger para mandarte los avisos de las entradas de Rawayana. Te escribo apenas te apruebe.", chat=quien)
                telegram(cfg, f"👤 {nombre}{f' (@{usuario})' if usuario else ''} quiere recibir los avisos.\n\nPara aprobar: /aprobar {quien}\nPara rechazar: /rechazar {quien}")
            continue
        if cmd in ("/aprobar", "/rechazar", "/quitar") and arg.strip().lstrip("-").isdigit():
            cid = int(arg.strip())
            subs = state.setdefault("suscriptores", [])
            pend = state.setdefault("solicitudes", [])
            if cid in pend:
                pend.remove(cid)
            if cmd == "/aprobar":
                if cid not in subs:
                    subs.append(cid)
                p = load_json(PREVENTA, {})
                fecha = fmt_fecha(datetime.fromisoformat(p["inicio"])) if p.get("inicio") else "aún sin fecha"
                telegram(cfg, f"🎉 Roger te aprobó. Desde ahora recibes los avisos de las entradas de Rawayana.\n\n🗓 Venta: {fecha}\n📍 {p.get('donde', '—')}\n📝 {p.get('nota', '')}\n\nTe aviso 24 h, 3 h, 1 h, 30 min, 10 min antes y al abrir.\n/estado → datos · /salir → dejar de recibir", chat=str(cid))
                telegram(cfg, f"✅ Aprobado. Ahora son {len(subs)} persona(s) además de ti.")
            else:
                if cid in subs:
                    subs.remove(cid)
                telegram(cfg, "🗑 Listo, esa persona no recibirá avisos.")
            continue
        if cmd == "/personas":
            subs = state.get("suscriptores", [])
            pend = state.get("solicitudes", [])
            telegram(cfg, f"👥 Reciben avisos además de ti: {len(subs)}\n" + "\n".join(f"• {c} → /quitar {c}" for c in subs) +
                          (f"\n\n⏳ Esperando aprobación: {len(pend)}\n" + "\n".join(f"• /aprobar {c}" for c in pend) if pend else ""))
            continue
        p = load_json(PREVENTA, {})
        if cmd == "/fecha":
            d = parse_fecha(arg)
            if not d:
                telegram(cfg, "No entendí la fecha. Ejemplo: /fecha 15/01/2027 10:00")
                continue
            p["inicio"] = d.isoformat()
            save_preventa(p)
            prox = [f"• {lbl if m else 'al abrir'}: {(d - timedelta(minutes=m)):%d/%m %I:%M %p}"
                    for m, lbl in RECORDATORIOS if d - timedelta(minutes=m) > datetime.now(VE)]
            telegram(cfg, f"✅ Preventa guardada: {fmt_fecha(d)}\n\nTe aviso:\n" + ("\n".join(prox) or "• (ya pasó)"))
        elif cmd == "/link" and arg:
            p["link"] = arg.strip()
            save_preventa(p)
            telegram(cfg, f"✅ Link guardado: {p['link']}")
        elif cmd == "/donde" and arg:
            p["donde"] = arg.strip()
            save_preventa(p)
            telegram(cfg, f"✅ Guardado: se vende por {p['donde']}")
        elif cmd == "/nota" and arg:
            p["nota"] = arg.strip()
            save_preventa(p)
            telegram(cfg, "✅ Nota guardada.")
        elif cmd == "/borrar":
            save_preventa({})
            telegram(cfg, "🗑 Fecha y datos de la preventa borrados.")
        elif cmd == "/estado":
            fecha = fmt_fecha(datetime.fromisoformat(p["inicio"])) if p.get("inicio") else "todavía no hay fecha"
            telegram(cfg, f"📊 Estado del vigilante\n\n🗓 Preventa: {fecha}\n📍 Dónde: {p.get('donde', '—')}\n"
                          f"🔗 Link: {p.get('link', '—')}\n📝 Nota: {p.get('nota', '—')}\n\n"
                          f"🔎 Última revisión: {state.get('ultima_revision', '—')} (UTC)\n"
                          f"Vigilando {len(cfg['news_queries'])} búsquedas de noticias y {len(cfg['pages'])} páginas.")
        elif cmd in ("/ok", "ok"):
            if state.pop("insistir", None):
                telegram(cfg, "👍 Listo, dejo de insistir. ¡Ve por esas entradas!")
            else:
                telegram(cfg, "👍 No había nada pendiente.")
        elif cmd in ("/start", "/ayuda", "/help"):
            telegram(cfg, AYUDA)


def save_preventa(p):
    PREVENTA.write_text(json.dumps(p, ensure_ascii=False, indent=1), encoding="utf-8")


def check_news(cfg, state):
    seen = set(state.setdefault("news_seen", []))
    baselined = set(state.setdefault("news_queries_baselined", []))
    if state.get("news_baseline_done") and not baselined:
        baselined = set(cfg["news_queries"][:4])  # las 4 busquedas originales ya tenian linea base
    kws = [k.lower() for k in cfg["news_keywords"]]
    must = [k.lower() for k in cfg.get("news_must_include_any", cfg.get("news_must_include", []))]
    new_hits = []
    for q in cfg["news_queries"]:
        first_run = q not in baselined
        time.sleep(2)  # evita bloqueos (429) de Google Noticias
        url = ("https://news.google.com/rss/search?q=" + urllib.parse.quote(q + " when:7d")
               + "&hl=es-419&gl=VE&ceid=VE:es-419")
        try:
            root = ET.fromstring(fetch(url))
        except Exception as e:
            log(f"noticias error ({q}): {e}")
            continue
        for item in root.iter("item"):
            title = (item.findtext("title") or "").strip()
            link = (item.findtext("link") or "").strip()
            key = hashlib.sha1(title.lower().encode()).hexdigest()[:16]
            if key in seen:
                continue
            seen.add(key)
            low = title.lower()
            if first_run:
                continue
            if (not must or any(m in low for m in must)) and any(k in low for k in kws):
                new_hits.append((title, link, item.findtext("pubDate") or ""))
        if first_run:
            baselined.add(q)
            log(f"noticias: linea base creada para '{q}' (lo ya publicado no se avisa)")
    state["news_seen"] = list(seen)[-3000:]
    state["news_queries_baselined"] = sorted(baselined)
    state["news_baseline_done"] = True
    avisar_noticias(cfg, state, new_hits)


def check_pages(cfg, state):
    pages_state = state.setdefault("pages", {})
    for p in cfg["pages"]:
        name, url = p["name"], p["url"]
        prev = pages_state.get(url)
        if p.get("mode") == "existe":  # paginas que aun no existen: avisa el dia que aparezcan
            try:
                fetch(url, timeout=12)
                existe = True
            except urllib.error.HTTPError as e:
                existe = e.code < 500 and e.code != 404
            except Exception:
                existe = False
            pages_state[url] = {"existe": existe}
            if existe and prev is not None and not prev.get("existe"):
                alert(cfg, f"¡Apareció la página {name}!", "Puede ser la venta de Rawayana. Entra ya.", url)
            continue
        try:
            html = fetch(url)
        except Exception as e:
            log(f"pagina error ({name}): {e}")
            continue
        if p.get("mode") == "keyword":
            found = p["keyword"].lower() in html.lower()
            pages_state[url] = {"found": found}
            if found and prev is not None and not prev.get("found"):
                alert(cfg, f"Rawayana aparecio en {name}", "Puede ser la preventa: revisa ya.", url)
        else:  # links: avisa si aparecen enlaces nuevos (boletera, preventa, Caracas...)
            links = sorted(set(re.findall(r'href=["\']([^"\'#]+)', html)))
            links = [l for l in links if not re.search(r'\.(css|js|png|jpg|svg|ico|woff2?)(\?|$)', l)]
            pages_state[url] = {"links": links}
            if prev is not None:
                added = [l for l in links if l not in set(prev.get("links", []))]
                hot = [l for l in added if re.search(r'ticket|boleto|entrada|preventa|caracas|venezuela|58|mitickera|ticketplate|passline|tix', l, re.I)]
                if hot:
                    alert(cfg, f"Link nuevo en {name}", "Aparecio un enlace que parece de entradas.", hot[0])
                elif added:
                    log(f"{name}: {len(added)} enlaces nuevos sin palabras clave: {added[:5]}")


def main():
    cfg = load_json(CONFIG, None)
    if cfg is None:
        log("config.json no se pudo leer")
        sys.exit(1)
    if "--telegram-id" in sys.argv:
        token = cfg.get("telegram_bot_token", "").strip()
        if not token:
            print("Primero pega el token de BotFather en config.json (telegram_bot_token).")
            return
        upd = json.loads(fetch(f"https://api.telegram.org/bot{token}/getUpdates"))
        chats = {u["message"]["chat"]["id"] for u in upd.get("result", []) if "message" in u}
        if not chats:
            print("No hay mensajes. Escribele cualquier cosa a tu bot en Telegram y vuelve a correr esto.")
            return
        cfg["telegram_chat_id"] = str(next(iter(chats)))
        CONFIG.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        print("Listo: chat_id guardado en config.json. Mandando prueba...")
        alert(cfg, "PRUEBA vigilante Rawayana", "Telegram conectado.", "https://rawayana.com", prueba=True)
        return
    if "--prueba-ntfy" in sys.argv:
        print("ntfy:", ntfy(cfg, "PRUEBA Rawayana 🚨", "Si ves esto en tu iPhone, ntfy funciona.", "https://rawayana.com", urgente=True))
        return
    if "--prueba-llamada" in sys.argv:
        print("llamada:", llamar(cfg, "Hola Roger. Esta es una prueba del vigilante de Rawayana. Si me escuchas, las llamadas funcionan."))
        print(LOG.read_text(encoding="utf-8").splitlines()[-1])
        return
    if "--prueba" in sys.argv:
        alert(cfg, "PRUEBA vigilante Rawayana", "Si ves esto, los avisos funcionan.", "https://rawayana.com", prueba=True)
        return
    global _STATE
    state = load_json(STATE, {})
    if IN_CLOUD:
        _STATE = state
        process_commands(cfg, state)  # solo la nube responde comandos (evita respuestas dobles)
        insistir(cfg, state)
    check_reminders(cfg, state)
    check_news(cfg, state)
    check_pages(cfg, state)
    if IN_CLOUD:
        process_commands(cfg, state)  # segunda pasada: responde rapido si escribiste durante la revision
    state["ultima_revision"] = datetime.now().isoformat(timespec="seconds")
    STATE.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    log("revision ok")


if __name__ == "__main__":
    main()
