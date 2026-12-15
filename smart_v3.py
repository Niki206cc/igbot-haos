"""Montagne & Paesi Instagram Bot v2.9.5 - foto adattata automaticamente al formato Instagram, follower Instagram in testata, ultimo post per Control Center, nuova dashboard, pubblicazione manuale, ritmo distribuito, tetto nazionali, timeout feed RSS, adaptive speed, manual queue controls, resilient media, guarded Meta probes."""
import os
import socket
import threading
import time

# Rete di sicurezza: nessuna connessione può restare appesa per sempre.
socket.setdefaulttimeout(60)

os.environ["TZ"] = "Europe/Rome"
if hasattr(time, "tzset"):
    time.tzset()

import smart_v2 as smart
import meta_v2 as core
from flask import request, jsonify

APP_VERSION = "2.9.5"
PROBE_INTERVAL = 30 * 60
FIRST_PROBE_DELAY = 30 * 60
PROBE_TIMEOUT = 180
NORMAL_GAP = 90
BUSY_GAP = 60
BUSY_QUEUE = 50
MIDNIGHT_KEEP = 0

smart.MAX_QUEUE = 150
core.APP_VERSION = APP_VERSION
core.PUBLISH_GAP = NORMAL_GAP

# --- Ordine manuale persistente -------------------------------------------------
_original_prune = smart.prune_and_rank
def manual_aware_prune(s):
    dropped = _original_prune(s)
    q = s.get("queue", [])
    if any("manual_rank" in x for x in q):
        q.sort(key=lambda x: (0, int(x.get("manual_rank", 10**9))) if "manual_rank" in x else (1, -int(x.get("priority", 0))))
    s["queue"] = q
    return dropped
smart.prune_and_rank = manual_aware_prune

def save_manual_order(q):
    for i, x in enumerate(q):
        x["manual_rank"] = i

@core.app.post("/queue_move")
def queue_move():
    data = request.get_json(silent=True) or {}
    link = str(data.get("link") or "")
    action = str(data.get("action") or "")
    with core.store_lock:
        s = core.load_store(); q = s.get("queue", [])
        idx = next((i for i,x in enumerate(q) if x.get("link") == link), -1)
        if idx < 0:return jsonify({"ok":False,"error":"Articolo non trovato"}),404
        if action == "top" and idx > 0:
            x=q.pop(idx);q.insert(0,x)
        elif action == "up" and idx > 0:
            q[idx-1],q[idx]=q[idx],q[idx-1]
        elif action == "down" and idx < len(q)-1:
            q[idx+1],q[idx]=q[idx],q[idx+1]
        save_manual_order(q);s["queue"]=q;core.save_store(s);core.sync_state(s)
    return jsonify({"ok":True})

@core.app.post("/queue_delete")
def queue_delete():
    data=request.get_json(silent=True) or {};links=set(str(x) for x in data.get("links",[]) if x)
    if not links:return jsonify({"ok":True,"removed":0})
    with core.store_lock:
        s=core.load_store();before=len(s.get("queue",[]));s["queue"]=[x for x in s.get("queue",[]) if x.get("link") not in links];removed=before-len(s["queue"]);save_manual_order(s["queue"]);core.save_store(s);core.sync_state(s)
    core.log(f"🗑️ Rimossi manualmente {removed} articoli dalla coda.")
    return jsonify({"ok":True,"removed":removed})

# --- UI coda: vedi dashboard in fondo al file (v2.8.0) ------------------------

# --- Errori media non fatali ----------------------------------------------------
def is_unsupported_media_error(e):
    text=str(e).lower()
    if isinstance(e,core.MetaError):
        try:
            er=e.error or {};text += " "+str(er.get("message") or "").lower()+" "+str(er.get("error_user_title") or "").lower()+" "+str(er.get("error_user_msg") or "").lower()
        except Exception:pass
    return any(x in text for x in ["aspect ratio is not supported","unsupported aspect ratio","image aspect ratio","only photo or video can be accepted as media type","only photo or video can be accepted","invalid media type","unsupported media type"])

_original_publish=core.publish
def resilient_publish(token,user_id,article):
    temp_ids=[article.get("wp_media_id")]
    try:
        try:return _original_publish(token,user_id,article)
        except Exception as e:
            if is_unsupported_media_error(e) and not article.get("square_retry") and article.get("image_url"):
                # Ultimo tentativo: foto quadrata 1:1, sempre accettata da Meta.
                orig=article.get("original_image_url") or article["image_url"];f=fitted_image(orig,1.0);temp_ids.append(f.get("wp_id"))
                article=dict(article,original_image_url=orig,image_url=f["url"],image_fitted=True,square_retry=True)
                core.log("🖼️ Meta ha rifiutato la foto: riprovo con la versione adattata in formato quadrato.")
                try:return _original_publish(token,user_id,article)
                except Exception as e2:e=e2
            if is_unsupported_media_error(e):raise RuntimeError("SKIP_MEDIA_INVALID: "+str(e))
            if "media id is not available" in str(e).lower():raise RuntimeError("TEMP_META_MEDIA: "+str(e))
            raise
    finally:
        for mid in temp_ids:wp_delete(mid)  # Meta ha già copiato la foto: niente file temporanei nel sito
core.publish=resilient_publish

# Immagine assente: problema del singolo articolo, mai arrestare tutto il bot.
_original_build=core.build_article
def resilient_build(item,entry=None):
    try:return _original_build(item,entry)
    except Exception as e:
        t=str(e)
        if "immagine in evidenza pubblica non trovata" in t.lower():
            raise RuntimeError("TEMP_IMAGE_MISSING: "+t)
        # I nuovi precheck del core devono mantenere il marker, altrimenti
        # il core li tratta come errori generici e applica un cooldown di 5 minuti.
        if t.startswith("MEDIA_PRECHECK_INVALID:") or t.startswith("MEDIA_PRECHECK_TEMP:"):
            raise
        raise
core.build_article=resilient_build

# --- Foto adattata al formato Instagram (v2.9.4) ---------------------------------
# Instagram accetta solo JPEG con proporzioni tra 4:5 (verticale) e 1.91:1 (orizzontale).
# Se la foto dell'articolo è fuori da questi limiti (o non è JPEG) il bot crea da solo
# un JPEG 1080 px: foto intera al centro, sfondo con la stessa foto ingrandita e sfocata.
# Meta deve scaricarla da un indirizzo pubblico, quindi il JPEG viene caricato su
# litterbox.catbox.moe (si cancella da solo dopo 24 ore). Se il caricamento fallisce
# si usa come ripiego wsrv.nl.
from io import BytesIO
from urllib.parse import quote
import requests

IMG_PROXY=os.getenv("IMG_PROXY","https://wsrv.nl/")
IMG_UPLOAD_URL=os.getenv("IMG_UPLOAD_URL","https://litterbox.catbox.moe/resources/internals/api.php")
IMG_UPLOAD_TIME=os.getenv("IMG_UPLOAD_TIME","24h")
IG_PAD_COLOR=os.getenv("IG_PAD_COLOR","").lstrip("#")  # vuoto = sfondo sfocato
IG_MIN_RATIO=0.8;IG_MAX_RATIO=1.91

def download_image(url):
    from PIL import Image
    r=requests.get(url,timeout=20,headers={"User-Agent":"Mozilla/5.0"});r.raise_for_status()
    im=Image.open(BytesIO(r.content));fmt=(im.format or "").upper();im.load()
    return im,fmt

def make_ig_jpeg(im,ratio):
    from PIL import Image,ImageFilter,ImageEnhance
    r=min(max(float(ratio),0.81),1.9)
    W=1080;H=int(round(W/r))
    if im.mode in ("RGBA","LA","P"):
        im=im.convert("RGBA");bgw=Image.new("RGBA",im.size,(255,255,255,255));bgw.alpha_composite(im);im=bgw
    im=im.convert("RGB")
    if IG_PAD_COLOR:
        canvas=Image.new("RGB",(W,H),"#"+IG_PAD_COLOR)
    else:
        sc=max(W/im.width,H/im.height);bg=im.resize((max(1,int(im.width*sc)+1),max(1,int(im.height*sc)+1)))
        l=(bg.width-W)//2;t=(bg.height-H)//2;bg=bg.crop((l,t,l+W,t+H))
        bg=bg.resize((W//8,H//8)).filter(ImageFilter.GaussianBlur(4)).resize((W,H))
        canvas=ImageEnhance.Brightness(bg).enhance(0.6)
    sc=min(W/im.width,H/im.height);fg=im.resize((max(1,int(im.width*sc)),max(1,int(im.height*sc))),Image.LANCZOS)
    canvas.paste(fg,((W-fg.width)//2,(H-fg.height)//2))
    out=BytesIO();canvas.save(out,"JPEG",quality=90);return out.getvalue()

BROWSER_UA={"User-Agent":"Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"}

def check_public_image(u):
    chk=requests.get(u,timeout=20,headers=BROWSER_UA)
    ct=str(chk.headers.get("Content-Type",""))
    if chk.status_code!=200 or not ct.startswith("image/jpeg"):raise RuntimeError(f"immagine caricata non valida ({chk.status_code} {ct})")

def wp_cfg():
    c=core.load_config()
    return (str(c.get("wp_url") or "https://www.montagneepaesi.com").rstrip("/"),str(c.get("wp_user") or ""),str(c.get("wp_app_password") or ""))

def wp_upload(jpeg):
    base,user,pw=wp_cfg()
    if not user or not pw:return None
    r=requests.post(f"{base}/wp-json/wp/v2/media",data=jpeg,auth=(user,pw),timeout=60,
        headers=dict(BROWSER_UA,**{"Content-Type":"image/jpeg","Content-Disposition":f'attachment; filename="instagram-{int(time.time())}.jpg"'}))
    if r.status_code>=300:raise RuntimeError(f"WordPress HTTP {r.status_code}: {r.text[:150]}")
    d=r.json();u=str(d.get("source_url") or "")
    if not u:raise RuntimeError("WordPress non ha restituito l'indirizzo della foto")
    check_public_image(u)
    return {"url":u,"wp_id":d.get("id")}

def wp_delete(media_id):
    if not media_id:return
    try:
        base,user,pw=wp_cfg()
        requests.delete(f"{base}/wp-json/wp/v2/media/{media_id}",params={"force":"true"},auth=(user,pw),timeout=30,headers=BROWSER_UA)
    except Exception as e:core.log(f"ℹ️ Foto temporanea WordPress {media_id} non eliminata: {e}")

def litterbox_upload(jpeg):
    r=requests.post(IMG_UPLOAD_URL,data={"reqtype":"fileupload","time":IMG_UPLOAD_TIME},files={"fileToUpload":("instagram.jpg",jpeg,"image/jpeg")},timeout=60,headers=BROWSER_UA)
    r.raise_for_status();u=r.text.strip()
    if not u.startswith("https://"):raise RuntimeError("risposta inattesa: "+u[:120])
    check_public_image(u)
    return {"url":u}

def proxy_url(url,ratio):
    r=min(max(float(ratio),0.81),1.9);w=1080;h=int(round(w/r))
    return f"{IMG_PROXY}?url={quote(url,safe='')}&w={w}&h={h}&fit=contain&cbg={IG_PAD_COLOR or 'ffffff'}&output=jpg&q=90"

_wp_warned=[False]
def fitted_image(url,ratio=None,im=None):
    """Restituisce {"url":..., "wp_id":...} con un JPEG nel formato Instagram raggiungibile da Meta."""
    try:
        if im is None:im,_=download_image(url)
        if ratio is None:ratio=im.width/float(im.height)
        jpeg=make_ig_jpeg(im,ratio)
    except Exception as e:
        core.log(f"⚠️ Creazione foto adattata non riuscita ({e}): ripiego su wsrv.nl.");return {"url":proxy_url(url,ratio or 1.0)}
    try:
        res=wp_upload(jpeg)
        if res:return res
        if not _wp_warned[0]:
            _wp_warned[0]=True;core.log("ℹ️ Credenziali WordPress non impostate (Impostazioni): uso un host temporaneo esterno per la foto adattata.")
    except Exception as e:core.log(f"⚠️ Caricamento foto su WordPress non riuscito ({e}).")
    try:return litterbox_upload(jpeg)
    except Exception as e:core.log(f"⚠️ Caricamento foto su host temporaneo non riuscito ({e}): ripiego su wsrv.nl.")
    return {"url":proxy_url(url,ratio)}

def ig_ready_build(item,entry=None):
    a=resilient_build(item,entry)
    url=a.get("image_url") or ""
    if not url or a.get("image_fitted"):return a
    try:im,fmt=download_image(url);ratio=im.width/float(im.height)
    except Exception as e:
        core.log(f"ℹ️ Controllo formato foto non riuscito ({e}): uso la foto originale.");return a
    if IG_MIN_RATIO<=ratio<=IG_MAX_RATIO and fmt in ("JPEG","MPO"):return a
    f=fitted_image(url,ratio,im);a["original_image_url"]=url;a["image_url"]=f["url"];a["wp_media_id"]=f.get("wp_id");a["image_fitted"]=True
    core.log(f"🖼️ Foto adattata per Instagram (proporzioni {ratio:.2f}:1, formato {fmt or '?'}): {a['image_url']}")
    return a
core.build_article=ig_ready_build


_original_rate=core.is_rate_limit_error
def keep_alive_error(e):
    t=str(e)
    return t.startswith("SKIP_MEDIA_INVALID:") or t.startswith("TEMP_IMAGE_MISSING:") or t.startswith("MEDIA_PRECHECK_INVALID:") or t.startswith("MEDIA_PRECHECK_TEMP:") or t.startswith("TEMP_META_MEDIA:") or _original_rate(e)
core.is_rate_limit_error=keep_alive_error

def media_queue_watchdog():
    last_seen=""
    while True:
        try:
            err=str(core.state.get("last_error") or "")
            if (err.startswith("SKIP_MEDIA_INVALID:") or err.startswith("MEDIA_PRECHECK_INVALID:")) and err!=last_seen:
                last_seen=err
                with core.store_lock:
                    s=core.load_store()
                    if s.get("queue"):
                        bad=s["queue"].pop(0);core.save_store(s);core.sync_state(s);core.log(f"⏭️ Media non compatibile con Instagram: articolo saltato senza fermare il bot: {bad.get('title','')}");core.waha("⚠️ Instagram: articolo saltato perché il media non è compatibile.\n\n"+str(bad.get("title") or ""))
                    s=core.load_store();s["cooldown_until"]=0;s["rate_limit_level"]=0;core.save_store(s);core.sync_state(s)
            elif (err.startswith("TEMP_IMAGE_MISSING:") or err.startswith("MEDIA_PRECHECK_TEMP:") or err.startswith("TEMP_META_MEDIA:")) and err!=last_seen:
                last_seen=err
                # Sposta in fondo alla coda: potrà essere riprovato più tardi senza bloccare gli altri.
                with core.store_lock:
                    s=core.load_store();q=s.get("queue",[])
                    if q:
                        bad=q.pop(0);bad["image_retry_count"]=int(bad.get("image_retry_count",0))+1
                        if bad["image_retry_count"] < 3:
                            q.append(bad);core.log(f"🖼️ Immagine non disponibile: articolo spostato in fondo alla coda (tentativo {bad['image_retry_count']}/3): {bad.get('title','')}")
                        else:
                            core.log(f"⏭️ Immagine ancora assente dopo 3 tentativi: articolo rimosso dalla coda: {bad.get('title','')}")
                            core.waha("⚠️ Instagram: articolo saltato dopo 3 tentativi perché l'immagine non è disponibile.\n\n"+str(bad.get("title") or ""))
                        s["queue"]=q;s["cooldown_until"]=0;s["rate_limit_level"]=0;core.save_store(s);core.sync_state(s)
        except Exception as e:core.log(f"⚠️ Watchdog media: {e}")
        time.sleep(2)

# --- Ritmo distribuito + tetto notizie nazionali (v2.7.0) ----------------------
# Meta concede 50 post in 24 ore mobili. Invece di bruciarli in un'ora, il bot li
# distribuisce tra PACE_START_HOUR e PACE_END_HOUR, tiene URGENT_RESERVE post per
# le notizie urgenti locali (pubblicate subito, a qualsiasi ora) e limita a
# NATIONAL_DAILY_MAX al giorno le notizie di agenzia (Adnkronos / Nazionali).
PACE_START_HOUR = int(os.getenv("PACE_START_HOUR", "6"))
PACE_END_HOUR = int(os.getenv("PACE_END_HOUR", "23"))
URGENT_RESERVE = int(os.getenv("URGENT_RESERVE", "6"))
NATIONAL_DAILY_MAX = int(os.getenv("NATIONAL_DAILY_MAX", "10"))
PACE_MIN_GAP = int(os.getenv("PACE_MIN_GAP", "600"))
PACE_MAX_GAP = int(os.getenv("PACE_MAX_GAP", "2700"))
# Notizie di agenzia come "riempitivo": non vengono più tolte dalla coda. Si
# pubblicano solo quando non ci sono notizie locali, al massimo una ogni
# NATIONAL_FILLER_GAP secondi (default 30 minuti), così la sera il profilo non
# resta fermo per ore.
NATIONAL_FILLER_GAP = int(os.getenv("NATIONAL_FILLER_GAP", "1800"))
PACE_URGENT_TERMS = ["incidente","schianto","mortale","morto","morta","deceduto","ferito","ferita","feriti","elisoccorso",
    "incendio","maltempo","frana","alluvione","esondazione","caduta massi","strada chiusa","chiusa la strada","scomparso",
    "scomparsa","disperso","dispersa","soccorso","allerta","valanga"]
_pace_last_status = [""]

def is_urgent_item(x):
    if x.get("national"):return False
    t = smart.norm(x.get("title", ""))
    return any(term in t for term in PACE_URGENT_TERMS)

def _national_count(s, day):
    d = s.get("national_day") or {}
    return int(d.get("count", 0)) if d.get("date") == day else 0

def _pace_status(msg, log_it=True):
    core.state["publish_status"] = msg
    if log_it and msg != _pace_last_status[0]:
        _pace_last_status[0] = msg
        core.log("🕰️ " + msg)

def _ts_at_hour(hour, days_ahead=0):
    lt = time.localtime()
    return time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday + days_ahead, hour, 0, 0, 0, 0, -1))

def paced_select_item(s):
    q = s.get("queue", [])
    if not q:return None, 0
    now = time.time();day = time.strftime("%Y-%m-%d", time.localtime(now))

    urgent = [x for x in q if is_urgent_item(x)]
    local = [x for x in q if not x.get("national")]
    # Prima sempre le locali; le notizie d'agenzia solo quando non c'è altro.
    item = urgent[0] if urgent else (local[0] if local else q[0])
    if urgent:
        _pace_status(f"Notizia urgente: pubblicazione immediata ({item.get('title','')[:60]})")
        return item, 0

    hour = time.localtime(now).tm_hour
    if not (PACE_START_HOUR <= hour < PACE_END_HOUR):
        start = _ts_at_hour(PACE_START_HOUR, 0 if hour < PACE_START_HOUR else 1)
        _pace_status(f"Pausa notturna: le notizie normali ripartono alle {PACE_START_HOUR:02d}:00 (urgenti sempre attive)")
        return item, start

    limit = s.get("adaptive_limit") or core.state.get("quota_total") or 50
    used = int(core.state.get("quota_usage") or 0)
    remaining = int(limit) - URGENT_RESERVE - used
    if remaining <= 0:
        _pace_status(f"Quota {used}/{limit}: ultimi {URGENT_RESERVE} post tenuti di riserva per le notizie urgenti")
        return item, now + 120

    end = _ts_at_hour(PACE_END_HOUR)
    gap = max(PACE_MIN_GAP, min(PACE_MAX_GAP, (end - now) / remaining))
    if item.get("national"):
        # Notizie d'agenzia: ritmo fisso (default 30 minuti), non legato al ritmo
        # distribuito che con poca quota rimasta arriva fino a 45 minuti.
        gap = NATIONAL_FILLER_GAP
    due = float(s.get("pace_last_publish", 0)) + gap
    if due > now:
        if item.get("national"):
            _pace_status(f"Nessuna notizia locale in coda: notizia d'agenzia ogni {int(gap//60)} minuti")
        else:
            _pace_status(f"Ritmo distribuito: un post ogni {int(gap//60)} minuti ({remaining} disponibili fino alle {PACE_END_HOUR}:00)")
    return item, due

def paced_on_published(item):
    try:
        with core.store_lock:
            s = core.load_store();day = time.strftime("%Y-%m-%d", time.localtime())
            s["pace_last_publish"] = time.time()
            prev = core.state.get("preview") or {}
            s["last_post"] = {
                "title": (item or {}).get("title", ""),
                "link": (item or {}).get("link", ""),
                "image": prev.get("image_url") or (item or {}).get("image") or "",
                "when": __import__("datetime").datetime.now().astimezone().isoformat(timespec="seconds"),
            }
            if item and item.get("national"):
                n = _national_count(s, day) + 1
                s["national_day"] = {"date": day, "count": n}
                core.log(f"🌍 Notizia d'agenzia pubblicata (n. {n} oggi).")
            core.save_store(s)
    except Exception as e:core.log(f"⚠️ Contatore ritmo: {e}")

core.select_item = paced_select_item
core.on_published = paced_on_published
core.is_urgent_item = is_urgent_item
core.national_count_today = lambda s: _national_count(s, time.strftime("%Y-%m-%d", time.localtime()))
core.NATIONAL_DAILY_MAX = NATIONAL_DAILY_MAX

# --- Velocita adattiva ----------------------------------------------------------
def speed_watchdog():
    last=None
    while True:
        try:
            with core.store_lock:q=len(core.load_store().get("queue",[]))
            gap=BUSY_GAP if q>BUSY_QUEUE else NORMAL_GAP
            if core.PUBLISH_GAP!=gap:core.PUBLISH_GAP=gap
            if gap!=last:
                core.log(f"⚡ Ritmo pubblicazione: {gap} secondi tra i post (coda {q}).");last=gap
        except Exception as e:core.log(f"⚠️ Watchdog velocità: {e}")
        time.sleep(5)

# Corregge il vecchio testo "2 minuti" del core.
_core_log=core.log
def patched_log(msg):
    if msg=="▶️ Publisher adattivo avviato: 2 minuti tra i post, con guardia automatica sul limite Meta.":
        msg="▶️ Publisher adattivo avviato: 90 secondi normali / 60 secondi con coda >50, con guardia Meta."
    _core_log(msg)
core.log=patched_log

# --- Pulizia automatica coda a mezzanotte --------------------------------------
# La coda del giorno precedente non deve mai arrivare al giorno successivo.
# Salviamo l'ultimo giorno controllato nello store: così la pulizia funziona
# sia al cambio data con container acceso, sia dopo un riavvio avvenuto dopo mezzanotte.
def midnight_queue_cleanup():
    while True:
        try:
            day=time.strftime("%Y-%m-%d",time.localtime())
            with core.store_lock:
                s=core.load_store();last=str(s.get("queue_cleanup_day") or "")
                if last!=day:
                    q=s.get("queue",[]);removed=len(q)
                    s["queue"]=[];s["queue_cleanup_day"]=day
                    # Un eventuale cooldown/probe del giorno prima non deve trattenere i nuovi articoli.
                    s["cooldown_until"]=0;s["probe_after"]=0;s["probe_active"]=False
                    core.save_store(s);core.sync_state(s)
                    if removed:core.log(f"🌙 Nuovo giorno: coda del giorno precedente svuotata, rimossi {removed} articoli.")
                    else:core.log("🌙 Nuovo giorno: coda già vuota.")
        except Exception as e:core.log(f"⚠️ Pulizia giornaliera coda fallita: {e}")
        time.sleep(20)

# --- Probe Meta ----------------------------------------------------------------
# La quota letta da Meta è informativa: quando siamo alla soglia appresa facciamo
# un solo tentativo reale ogni 30 minuti. Se riesce, richiudiamo la guardia e
# riproveremo più tardi; se Meta risponde 2207042, il core riapprende il blocco.
def probe_guard_loop():
    while True:
        try:
            now=time.time()
            used=core.state.get("quota_usage")
            with core.store_lock:
                s=core.load_store();limit=s.get("adaptive_limit");queue=s.get("queue",[]);probe_after=float(s.get("probe_after",0) or 0);probe_active=bool(s.get("probe_active",False))
                at_guard=bool(limit is not None and used is not None and int(used)>=int(limit))
                if at_guard and queue and not probe_active:
                    if probe_after<=0:
                        s["probe_after"]=now+FIRST_PROBE_DELAY;core.save_store(s);core.log("🧪 Soglia Meta raggiunta: probe reale programmato tra 30 minuti.")
                    elif now>=probe_after:
                        old_limit=int(limit);s["probe_previous_limit"]=old_limit;s["probe_active"]=True;s["probe_started_at"]=now;s["probe_last_published"]=str(core.state.get("last_published") or "");s["probe_after"]=now+PROBE_INTERVAL;s["adaptive_limit"]=None;s["limit_blocked"]=False;s["cooldown_until"]=0;core.save_store(s);core.sync_state(s);core.log(f"🧪 Probe Meta controllato: autorizzato UN tentativo oltre la soglia {old_limit}.")
                elif probe_active:
                    previous=str(s.get("probe_last_published") or "");current=str(core.state.get("last_published") or "");started=float(s.get("probe_started_at",now))
                    if bool(s.get("limit_blocked",False)):
                        old=int(s.get("probe_previous_limit") or 49);s["adaptive_limit"]=old;s["probe_active"]=False;s["probe_after"]=now+PROBE_INTERVAL;core.save_store(s);core.sync_state(s);core.log(f"⏳ Probe Meta bloccato: guardia {old} ripristinata; nuovo tentativo tra {PROBE_INTERVAL//60} minuti.")
                    elif current and current!=previous:
                        old=int(s.get("probe_previous_limit") or 49);s["adaptive_limit"]=old;s["limit_blocked"]=False;s["probe_active"]=False;s["probe_after"]=now+PROBE_INTERVAL;core.save_store(s);core.sync_state(s);core.log(f"✅ Probe Meta riuscito oltre soglia: guardia {old} ripristinata; nuovo probe tra {PROBE_INTERVAL//60} minuti se necessario.")
                    elif now-started>=PROBE_TIMEOUT:
                        old=int(s.get("probe_previous_limit") or 49);s["adaptive_limit"]=old;s["limit_blocked"]=True;s["probe_active"]=False;s["probe_after"]=now+PROBE_INTERVAL;core.save_store(s);core.sync_state(s);core.log(f"⏳ Probe Meta senza esito: guardia {old} ripristinata.")
                elif not at_guard and probe_after and not probe_active:
                    s["probe_after"]=0;core.save_store(s)
        except Exception as e:core.log(f"⚠️ Watchdog probe Meta: {e}")
        time.sleep(10)

try:
    with core.store_lock:
        s=core.load_store();removed=smart.prune_and_rank(s);core.save_store(s);core.sync_state(s)
    if removed:core.log(f"🧹 Migrazione coda v2.5.2: rimossi {removed} articoli scaduti/non prioritari; capienza massima 150.")
except Exception as e:core.log(f"⚠️ Migrazione coda v2.5.2 non riuscita: {e}")

def quota_minute_loop():
    while True:
        try:
            cfg=core.load_config();token=str(cfg.get("meta_access_token") or "");uid=str(cfg.get("meta_ig_user_id") or core.DEFAULT_IG_USER_ID)
            if token and core.state.get("running"):
                before=core.state.get("quota_usage");core.publishing_limit(token,uid,True);after=core.state.get("quota_usage")
                if before is not None and after is not None and int(after)<int(before):
                    core.log(f"📉 Quota Meta scesa: {before} → {after}. Il publisher può sfruttare subito gli slot liberati.")
                    with core.store_lock:
                        s=core.load_store();limit=s.get("adaptive_limit")
                        if limit is not None and int(after)<int(limit):
                            s["limit_blocked"]=False;s["cooldown_until"]=0;s["probe_after"]=0;core.save_store(s);core.sync_state(s)
        except Exception as e:core.log(f"⚠️ Controllo quota minuto: {e}")
        time.sleep(60)

# --- Autoripristino publisher ---------------------------------------------------
# Gli errori imprevisti non devono lasciare il publisher fermo.
# /stop manuale non viene riavviato perché non imposta last_error.
def bot_autorestart_watchdog():
    last_restart=0
    while True:
        try:
            err=str(core.state.get("last_error") or "")
            running=bool(core.state.get("running"))
            alive=bool(core.bot_thread and core.bot_thread.is_alive())
            if err and not running and not alive and time.time()-last_restart>=60:
                last_restart=time.time()
                core.log(f"♻️ Publisher fermo per errore: autoripristino. Ultimo errore: {err}")
                time.sleep(5)
                if not core.state.get("running") and not (core.bot_thread and core.bot_thread.is_alive()):
                    core.stop_event.clear()
                    core.state["running"]=True
                    core.state["publish_status"]="Riavvio automatico"
                    core.bot_thread=threading.Thread(target=core.loop,daemon=True)
                    core.bot_thread.start()
                    core.log("✅ Publisher riavviato automaticamente.")
        except Exception as e:
            core.log(f"⚠️ Watchdog autoripristino: {e}")
        time.sleep(15)

threading.Thread(target=probe_guard_loop,daemon=True).start()
threading.Thread(target=bot_autorestart_watchdog,daemon=True).start()
threading.Thread(target=quota_minute_loop,daemon=True).start()
threading.Thread(target=media_queue_watchdog,daemon=True).start()
threading.Thread(target=speed_watchdog,daemon=True).start()
threading.Thread(target=midnight_queue_cleanup,daemon=True).start()

import dashboard_v4  # dashboard grafica, pubblicazione manuale, miniature coda

if __name__=="__main__":
    core.log(f"🟢 Web UI pronta. Versione {APP_VERSION}.")
    core.log("🕒 Fuso orario forzato: Europe/Rome.")
    core.log("🧠 Coda 150 + priorità manuale + eliminazione selettiva + guardia adattiva.")
    core.log("🌙 Cambio giorno: la coda residua del giorno precedente viene svuotata completamente, anche dopo un riavvio.")
    core.log("🧪 Alla soglia Meta: quota controllata ogni minuto; probe reale di sicurezza ogni 30 minuti.")
    core.log(f"🕰️ Ritmo distribuito: post normali tra le {PACE_START_HOUR}:00 e le {PACE_END_HOUR}:00, {URGENT_RESERVE} post di riserva per le urgenti.")
    core.log(f"🌍 Notizie di agenzia: restano in coda e si pubblicano quando mancano notizie locali, una ogni {NATIONAL_FILLER_GAP//60} minuti.")
    core.log("🖼️ Pre-controllo media: verifica raggiungibilità URL; la compatibilità finale viene verificata direttamente da Meta.")
    core.log("♻️ Autoripristino attivo: se il publisher si ferma per errore, viene riavviato automaticamente.")
    core.app.run(host="0.0.0.0",port=8080)
