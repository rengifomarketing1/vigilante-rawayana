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
from datetime import datetime
from email.utils import parsedate_to_datetime
from pathlib import Path

BASE = Path(__file__).resolve().parent
CONFIG = BASE / "config.json"
STATE = BASE / "estado.json"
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
    telegram(cfg, f"🎟️ {title}\n\n{body}\n{link}".strip())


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
    check_news(cfg, state)
    check_pages(cfg, state)
    state["ultima_revision"] = datetime.now().isoformat(timespec="seconds")
    STATE.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    log("revision ok")


if __name__ == "__main__":
    main()
