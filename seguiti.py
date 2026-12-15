"""Giochi seguiti (seguiti.json): riconoscimento nelle notizie, ricerche su Google News e allerta lampo.

Usato in due modi:
- da Main.py, per aggiungere al report delle 06:00 e delle 20:00 le ricerche sui giochi seguiti e
  metterli in una sezione dedicata in cima;
- da solo (python seguiti.py, workflow lampo.yml ogni 2 ore): cerca novità SOLO sui giochi seguiti e,
  se ce ne sono di verificate secondo la scala delle fonti, manda subito un messaggio breve su Telegram.
  Niente Gemini: zero consumo della quota gratuita.
"""
import html
import json
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import quote
from zoneinfo import ZoneInfo

import requests

import fonti
from fonti import dominio, norm_link

QUI = Path(__file__).parent
FILE_GIOCHI = QUI / "seguiti.json"
FILE_STATO = QUI / "stato_seguiti.json"
UA = {"User-Agent": "Mozilla/5.0 (compatible; GamingNewsBot/1.0; +https://github.com/rodiosk94-cmd)"}
LINGUE = {  # Google News in italiano e in inglese: le stesse ricerche nelle due edizioni
    "it": "hl=it&gl=IT&ceid=IT:it",
    "en": "hl=en-US&gl=US&ceid=US:en",
}
# Fonti primarie lette anche dall'allerta lampo (il report principale le legge già da FEEDS):
# un annuncio qui vale da solo, come nella scala delle fonti
FEED_UFFICIALI = [
    "https://blog.playstation.com/feed/",
    "https://news.xbox.com/en-us/feed/",
]
ORE_LAMPO = 26          # finestra dell'allerta: un giorno abbondante, così una notizia che trova la
                        # seconda conferma qualche ora dopo viene comunque mandata
MAX_GNEWS = 15          # risultati per ricerca
ORA_INIZIO, ORA_FINE = 7, 23   # ora italiana: di notte niente messaggi, il primo controllo del mattino recupera
GIORNI_MEMORIA = 7      # per quanti giorni ricordare le notizie già mandate
ORDINE = [fonti.UFFICIALE, fonti.CONFERMATA, fonti.LEAK]


# ---------------------------------------------------------------------------
# Lista dei giochi
# ---------------------------------------------------------------------------
def carica():
    try:
        dati = json.loads(FILE_GIOCHI.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        print(f"[seguiti] seguiti.json non leggibile ({e}): nessun gioco seguito")
        return []
    giochi = []
    for g in dati.get("giochi", []):
        if not g.get("attivo", True) or not g.get("nome"):
            continue
        alias = g.get("alias") or [re.escape(g["nome"])]
        ricerche = g.get("ricerca") or [f'"{g["nome"]}"']
        if isinstance(ricerche, str):
            ricerche = [ricerche]
        giochi.append({"nome": g["nome"], "rx": re.compile("|".join(f"(?:{a})" for a in alias), re.I),
                       "ricerche": ricerche})
    return giochi


GIOCHI = carica()


def gioco_di(testo):
    """Nome del gioco seguito di cui parla un testo (titolo), None se nessuno."""
    for g in GIOCHI:
        if g["rx"].search(testo or ""):
            return g["nome"]
    return None


def url_gnews(ricerca, lingua):
    return f"https://news.google.com/rss/search?q={quote(ricerca + ' when:2d')}&{LINGUE[lingua]}"


def feed_gnews():
    """(gioco, lingua, url) per tutte le ricerche dei giochi seguiti."""
    return [(g["nome"], lingua, url_gnews(r, lingua)) for g in GIOCHI for r in g["ricerche"] for lingua in LINGUE]


# ---------------------------------------------------------------------------
# Lettura dei feed
# ---------------------------------------------------------------------------
def _locale(tag):
    return tag.rsplit("}", 1)[-1]


def _figlio(el, *nomi):
    for c in el:
        if _locale(c.tag) in nomi:
            return c
    return None


def _data(s):
    try:
        d = parsedate_to_datetime(s)
    except (TypeError, ValueError):
        try:
            d = datetime.fromisoformat(s.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _scarica(url):
    r = requests.get(url, headers=UA, timeout=20)
    r.raise_for_status()
    return ET.fromstring(r.content)


def _voce(titolo, link, d, sito, nome_sito, area, lingua):
    return {"titolo": titolo, "link": link, "sito": sito, "nome_sito": nome_sito, "lingua": lingua,
            "data": d.strftime("%d/%m %H:%M UTC") if d else "n.d.",
            "iso": d.isoformat(timespec="minutes") if d else None,
            "testo": "", "link_esterni": [], "area_fissa": area}


def leggi_gnews(url, ore, massimo, lingua="it", gioco=None):
    """Risultati di una ricerca Google News. Il link è quello di Google (porta all'articolo); il sito
    vero è nel campo <source>, e conta lui come fonte indipendente. Se il sito è una fonte primaria
    (blog ufficiale, comunicato) la voce vale come ufficiale."""
    root = _scarica(url)
    adesso = datetime.now(timezone.utc)
    limite = adesso - timedelta(hours=ore)
    rx = next((g["rx"] for g in GIOCHI if g["nome"] == gioco), None)
    voci = []
    for it in (e for e in root.iter() if _locale(e.tag) == "item"):
        tit, lnk, dat, src = (_figlio(it, n) for n in ("title", "link", "pubDate", "source"))
        d = _data(dat.text) if dat is not None and dat.text else None
        if not d or d < limite or d > adesso + timedelta(hours=1):
            continue
        titolo = html.unescape((tit.text or "") if tit is not None else "").strip()
        nome_sito = (src.text or "").strip() if src is not None else ""
        if nome_sito and titolo.endswith(" - " + nome_sito):  # Google aggiunge " - Nome sito" al titolo
            titolo = titolo[: -len(nome_sito) - 3].strip()
        if not titolo or (rx and not rx.search(titolo)):  # risultato che non parla davvero del gioco
            continue
        sito_url = src.get("url", "") if src is not None else ""
        sito = dominio(sito_url) if sito_url else ""
        if not sito:
            continue
        uff = fonti.classifica_url(sito_url.rstrip("/") + "/")
        area = "Ufficiali" if uff and uff[0] == "ufficiale" else None
        voci.append(_voce(titolo, (lnk.text or "").strip() if lnk is not None else "", d, sito,
                          nome_sito or sito, area, lingua))
        if len(voci) >= massimo:
            break
    return voci


def leggi_gnews_sicuro(url, ore, massimo, lingua="it", gioco=None):
    try:
        voci = leggi_gnews(url, ore, massimo, lingua, gioco)
    except Exception as e:  # una ricerca andata male non blocca le altre
        print(f"[KO] Google News {gioco or ''} ({lingua}): {e}")
        return None
    print(f"[OK] Google News {gioco or ''} ({lingua}): {len(voci)} voci")
    return voci


def leggi_ufficiale(url, ore):
    """Feed RSS ufficiale: solo le voci che parlano di un gioco seguito."""
    root = _scarica(url)
    adesso = datetime.now(timezone.utc)
    voci = []
    for it in (e for e in root.iter() if _locale(e.tag) in ("item", "entry")):
        tit, lnk, dat = _figlio(it, "title"), _figlio(it, "link"), _figlio(it, "pubDate", "published", "updated")
        d = _data(dat.text) if dat is not None and dat.text else None
        if not d or d < adesso - timedelta(hours=ore):
            continue
        titolo = html.unescape((tit.text or "") if tit is not None else "").strip()
        link = ((lnk.get("href") or lnk.text or "").strip() if lnk is not None else "")
        if gioco_di(titolo):
            voci.append(_voce(titolo, link, d, dominio(link), dominio(link), "Ufficiali", "en"))
    return voci


# ---------------------------------------------------------------------------
# Allerta lampo
# ---------------------------------------------------------------------------
def _carica_stato():
    try:
        d = json.loads(FILE_STATO.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        d = {}
    return {"notizie": d.get("notizie", [])}


def _salva_stato(stato, adesso):
    limite = (adesso - timedelta(days=GIORNI_MEMORIA)).isoformat(timespec="minutes")
    stato["notizie"] = [n for n in stato["notizie"] if n["data"] >= limite]
    FILE_STATO.write_text(json.dumps(stato, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


_NOME_EXTRA = {"code", "remake", "witch", "resid", "evil"}  # parole che accompagnano spesso il nome


def parole_senza_gioco(titolo, gioco):
    """Parole del titolo senza il nome del gioco: se tutti i titoli dicono "Metro 2039", quelle parole
    non distinguono una notizia dall'altra (prima il trailer e l'intervista finivano nello stesso gruppo)."""
    if not gioco:
        return fonti.parole(titolo)
    return fonti.parole(titolo) - fonti.parole(gioco) - _NOME_EXTRA


def raggruppa(voci, gioco):
    """Come fonti.raggruppa, ma confronta i titoli senza il nome del gioco."""
    padre = list(range(len(voci)))

    def radice(i):
        while padre[i] != i:
            padre[i] = padre[padre[i]]
            i = padre[i]
        return i

    p = [parole_senza_gioco(v["titolo"], gioco) for v in voci]
    for i in range(len(voci)):
        for j in range(i + 1, len(voci)):
            if fonti.simili(p[i], p[j]):
                padre[radice(j)] = radice(i)
    gruppi = {}
    for i, v in enumerate(voci):
        gruppi.setdefault(radice(i), []).append(v)
    return list(gruppi.values())


def _gia_mandata(stato, gioco, gruppo):
    """La notizia già mandata a cui corrisponde questo gruppo (stesso link o titolo simile), se c'è."""
    links = {norm_link(v["link"]) for v in gruppo}
    parole = [parole_senza_gioco(v["titolo"], gioco) for v in gruppo]
    for n in stato["notizie"]:
        if n["gioco"] != gioco:
            continue
        if links & set(n["links"]):
            return n
        if any(fonti.simili(p, parole_senza_gioco(t, gioco)) for p in parole for t in n["titoli"]):
            return n
    return None


def _titolo_migliore(gruppo, etichetta):
    """Titolo da mostrare: fonte ufficiale, poi in italiano; per una notizia confermata mai il titolo
    del rumor da cui è partita."""
    ok = (lambda v: True) if etichetta == fonti.LEAK else (lambda v: not v["leak"])
    for cond in (lambda v: v["area"] == "Ufficiali", lambda v: v.get("lingua") == "it" and ok(v), ok,
                 lambda v: v.get("lingua") == "it", lambda v: True):
        for v in gruppo:
            if cond(v):
                return v["titolo"]
    return gruppo[0]["titolo"]


def _fonti_html(gruppo, massimo=4):
    visti, out = set(), []
    for v in sorted(gruppo, key=lambda v: (v["area"] != "Ufficiali", v.get("lingua") != "it")):
        if v["sito"] in visti or not v["link"]:
            continue
        visti.add(v["sito"])
        out.append(f'<a href="{html.escape(v["link"], quote=True)}">{html.escape(v.get("nome_sito") or v["sito"])}</a>')
        if len(out) >= massimo:
            break
    return " · ".join(out)


def _invia(testo):
    token, chat = os.environ["TELEGRAM_BOT_TOKEN"], os.environ["TELEGRAM_CHAT_ID"]
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {"chat_id": chat, "text": testo, "parse_mode": "HTML", "link_preview_options": {"is_disabled": True}}
    for _ in range(4):
        try:
            r = requests.post(url, json=payload, timeout=30)
        except requests.RequestException:
            time.sleep(5)
            continue
        if r.status_code == 429:
            time.sleep(min(int((r.json().get("parameters") or {}).get("retry_after", 5)), 60) + 1)
            continue
        if r.ok:
            return
        if r.status_code >= 500:
            time.sleep(5)
            continue
        sys.exit(f"Invio Telegram fallito ({r.status_code}): {r.text[:300]}")
    sys.exit("Invio Telegram fallito dopo vari tentativi")


def _blocchi(messaggi, limite=3800):
    """Unisce le notizie in messaggi da meno di 4096 caratteri, senza spezzarne una a metà."""
    out, cur = [], ""
    for m in messaggi:
        if cur and len(cur) + len(m) + 2 > limite:
            out.append(cur)
            cur = ""
        cur += ("\n\n" if cur else "") + m
    if cur:
        out.append(cur)
    return out


def lampo():
    adesso = datetime.now(timezone.utc)
    ora_it = adesso.astimezone(ZoneInfo("Europe/Rome")).hour
    prova = os.environ.get("PROVA") == "1"
    if not prova and os.environ.get("FORZA") != "1" and not (ORA_INIZIO <= ora_it < ORA_FINE):
        print(f"Sono le {ora_it} in Italia: di notte l'allerta tace, recupera il primo controllo del mattino")
        return
    if not GIOCHI:
        print("Nessun gioco seguito in seguiti.json")
        return

    lavori = feed_gnews()
    with ThreadPoolExecutor(max_workers=6) as pool:
        esiti = list(pool.map(lambda x: leggi_gnews_sicuro(x[2], ORE_LAMPO, MAX_GNEWS, x[1], x[0]), lavori))
        uff = list(pool.map(lambda u: _sicuro(leggi_ufficiale, u, ORE_LAMPO), FEED_UFFICIALI))
    per_gioco = {g["nome"]: [] for g in GIOCHI}
    for (gioco, _, _), voci in zip(lavori, esiti):
        per_gioco[gioco].extend(voci or [])
    for voci in uff:
        for v in voci or []:
            per_gioco[gioco_di(v["titolo"])].append(v)
    if all(e is None for e in esiti):
        sys.exit("Nessuna ricerca su Google News è andata a buon fine: controlla le righe [KO]")

    stato_bot = fonti.Stato(QUI / "stato.json")  # solo lettura: affidabilità delle fonti
    stato = _carica_stato()
    messaggi, nuove = [], []
    for gioco, voci in per_gioco.items():
        unici, visti = [], set()
        for v in voci:
            chiavi = {norm_link(v["link"]), (v["sito"], v["titolo"].lower())}
            if chiavi & visti:
                continue
            visti |= chiavi
            v["area"] = v.pop("area_fissa", None) or "Seguiti"
            v["leak"] = fonti.e_leak(v)
            v["origini"] = []
            unici.append(v)
        for gruppo in raggruppa(unici, gioco):
            etichetta, info = fonti.valuta_gruppo(gruppo, stato_bot)
            if etichetta not in ORDINE:  # un solo sito senza conferme: si aspetta il prossimo giro
                continue
            prima = _gia_mandata(stato, gioco, gruppo)
            aggiornamento = False
            if prima:
                prima["links"] = sorted(set(prima["links"]) | {norm_link(v["link"]) for v in gruppo})[-40:]
                if ORDINE.index(etichetta) >= ORDINE.index(prima["etichetta"]):
                    continue  # già mandata con la stessa etichetta (o migliore)
                aggiornamento = True  # era un leak, ora è confermato o ufficiale
            titolo = _titolo_migliore(gruppo, etichetta)
            testa = f"🎯 <b>{html.escape(gioco)}</b>" + (" · <i>aggiornamento</i>" if aggiornamento else "")
            riga_fonti = _fonti_html(gruppo)
            nota = ""
            if etichetta == fonti.LEAK:
                nota = "\n<i>Indiscrezione non confermata.</i>"
            elif aggiornamento:
                nota = f"\n<i>Prima era un leak ({prima['data'][:10]}), ora è {etichetta.split(' ', 1)[1].lower()}.</i>"
            messaggi.append(f"{testa}\n{etichetta} — {html.escape(titolo)}{nota}\n"
                            f"Fonti ({len(info['indipendenti']) or 1}): {riga_fonti}")
            nuove.append((prima, {"gioco": gioco, "etichetta": etichetta, "titoli": [v["titolo"] for v in gruppo][:8],
                                  "links": [norm_link(v["link"]) for v in gruppo][:40],
                                  "data": adesso.isoformat(timespec="minutes")}))
            print(f"  {gioco}: {etichetta} {titolo[:100]}")

    if not messaggi:
        print("Nessuna novità verificata sui giochi seguiti")
        if not prova:
            _salva_stato(stato, adesso)
        return
    corpo = _blocchi(messaggi)
    corpo[0] = "⚡ <b>Radar lampo · giochi seguiti</b>\n\n" + corpo[0]
    if prova:
        print("PROVA: messaggio non inviato e memoria non aggiornata\n\n" + "\n\n---\n\n".join(corpo))
        return
    for c in corpo:
        _invia(c)
        time.sleep(1)
    for prima, n in nuove:  # solo dopo l'invio riuscito
        if prima:
            prima.update(etichetta=n["etichetta"], data=n["data"],
                         titoli=(prima["titoli"] + n["titoli"])[-8:])
        else:
            stato["notizie"].append(n)
    _salva_stato(stato, adesso)
    print(f"Inviate {len(messaggi)} notizie sui giochi seguiti")


def _sicuro(funzione, url, *arg):
    try:
        voci = funzione(url, *arg)
    except Exception as e:
        print(f"[KO] {url}: {e}")
        return None
    print(f"[OK] {url}: {len(voci)} voci sui giochi seguiti")
    return voci


if __name__ == "__main__":
    lampo()
