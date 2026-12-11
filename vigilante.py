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
        subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                       capture_output=True, timeout=30, creationflags=0x08000000)
    except Exception as e:
        log(f"toast error: {e}")


def telegram(cfg, text):
    # En GitHub el token y el chat vienen de los "secrets" (variables de entorno)
    token = os.environ.get("TELEGRAM_BOT_TOKEN") or cfg.get("telegram_bot_token", "")
    chat = os.environ.get("TELEGRAM_CHAT_ID") or str(cfg.get("telegram_chat_id", ""))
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


def alert(cfg, title, body, link="", prueba=False):
    log(f"ALERTA: {title} | {body} | {link}")
    if not prueba:
        with ALERTS.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"fecha": datetime.now().isoformat(timespec="seconds"), "titulo": title,
                                "detalle": body, "link": link}, ensure_ascii=False) + "\n")
    toast(title, f"{body}\n{link}"[:250])
    telegram(cfg, f"🚨🎟️ {title.upper()}\n\n{body}\n\n👉 Ábrelo YA: {link}\n\n"
                  "Si ya sabes la fecha de la preventa, mándame:\n/fecha 15/01/2027 10:00".strip())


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
    if IN_CLOUD:
        telegram(cfg, cuerpo)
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
         "/borrar → borra la fecha guardada.\n\n"
         "Reviso cada ~5 minutos, así que la respuesta puede tardar unos minutos.")


def process_commands(cfg, state):
    token = (os.environ.get("TELEGRAM_BOT_TOKEN") or cfg.get("telegram_bot_token", "")).strip("﻿ \r\n\t")
    chat = (os.environ.get("TELEGRAM_CHAT_ID") or str(cfg.get("telegram_chat_id", ""))).strip("﻿ \r\n\t")
    if not token or not chat:
        return
    off = state.get("tg_offset", 0)
    try:
        upd = json.loads(fetch(f"https://api.telegram.org/bot{token}/getUpdates?timeout=0&offset={off}"))
    except Exception as e:
        log(f"telegram getUpdates error: {e}")
        return
    for u in upd.get("result", []):
        state["tg_offset"] = u["update_id"] + 1
        msg = u.get("message") or {}
        if str(msg.get("chat", {}).get("id")) != chat:
            continue  # solo obedece a tu chat
        text = (msg.get("text") or "").strip()
        cmd, _, arg = text.partition(" ")
        cmd = cmd.split("@")[0].lower()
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
    for title, link, pub in new_hits[:5]:
        try:
            pub = parsedate_to_datetime(pub).astimezone().strftime("%d/%m %H:%M")
        except Exception:
            pass
        alert(cfg, "Rawayana: noticia nueva sobre entradas", f"{title} ({pub})", link)


def check_pages(cfg, state):
    pages_state = state.setdefault("pages", {})
    for p in cfg["pages"]:
        name, url = p["name"], p["url"]
        try:
            html = fetch(url)
        except Exception as e:
            log(f"pagina error ({name}): {e}")
            continue
        prev = pages_state.get(url)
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
    if "--prueba" in sys.argv:
        alert(cfg, "PRUEBA vigilante Rawayana", "Si ves esto, los avisos funcionan.", "https://rawayana.com", prueba=True)
        return
    state = load_json(STATE, {})
    if IN_CLOUD:
        process_commands(cfg, state)  # solo la nube responde comandos (evita respuestas dobles)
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
