"""İlan Ofisi — Turkmmo'daki ücretli Metin2 iş ilanlarını tarar, ntfy ile bildirir.

Sadece Python standart kütüphanesi kullanır. GitHub Actions 3 saatte bir çalıştırır.
Ortam değişkenleri:
  NTFY_TOPIC   ntfy konu adı (zorunlu, gizli tut)
  NTFY_SERVER  varsayılan https://ntfy.sh
  SITE_URL     ofis panelinin adresi (bildirime link olarak eklenir, isteğe bağlı)
"""
import hashlib
import html
import json
import os
import re
import sys
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "docs" / "data"
LEADS_FILE = DATA / "leads.json"
STATUS_FILE = DATA / "status.json"
SEEN_FILE = ROOT / "seen.json"

FEEDS = [
    ("Ücretli Files - Pack - Kurulum", "https://forum.turkmmo.com/kategori/ucretli-files-pack-kurulum-isleri/index.rss"),
    ("Metin2 PvP Soru-Cevap", "https://forum.turkmmo.com/kategori/metin2-pvp-soru-cevap/index.rss"),
]

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"

# İş isteyen ilanı gösteren kelimeler
ISTEK = [
    "arıyorum", "ariyorum", "arıyoruz", "aranıyor", "araniyor", "arayan",
    "lazım", "lazim", "gerekiyor", "yapacak", "yapabilecek", "yapabilir",
    "kim yapar", "yapan var mı", "yapan varmı", "olan var mı", "olan varmı",
    "istiyorum", "talep", "öderim", "oderim", "ücretli biri", "ucretli biri",
    "ücretli destek", "ücretli yardım", "ücret karşılığı", "para karşılığı",
    "yardım edecek", "yardımcı olacak", "yardım lazım", "destek lazım",
]
# Satış / hizmet veren ilanı gösteren kelimeler
SATIS = [
    "satılık", "satilik", "satış", "satis", "satıyorum", "satiyorum", "satışta",
    "kiralama", "kiralık", "indirim", "kampanya", "lisanslı", "premium",
    "hizmet veriyor", "hizmetinizde", "referans", "stok", "test server aktif",
    "faturalı", "anti-cheat", "garantisi", "%", "🔥", "💎", "⚔",
]
# İş türleri → taslakta kullanılacak ifade
ISLER = [
    (["files", "pack", "server files", "altyapı", "altyapi"], "files"),
    (["sistem", "system", "sökme", "sokme", "ekleme", "entegre"], "sistem"),
    (["kurulum", "kurmak", "kurul", "vds", "vps", "freebsd", "sunucu aç"], "kurulum"),
    (["hata", "syserr", "bug", "sorun", "core", "crash", "çökme", "düşüyor"], "hata"),
    (["src", "source", "client", "binary", "compile", "derle"], "source"),
    (["quest", "lua", "event", "etkinlik"], "quest"),
    (["mobil", "android", "apk", "ios"], "mobil"),
    (["web", "site", "panel", "itemshop", "item shop"], "web"),
]
IS_ADI = {
    "files": "files işi", "sistem": "sistem işi", "kurulum": "kurulum",
    "hata": "hata çözümü", "source": "source/client düzenlemesi",
    "quest": "quest/event işi", "mobil": "mobil tarafı", "web": "web/panel işi",
}

SABLONLAR = [
    "Selam kanka, konuyu okudum; {is} tam benim yaptığım işlerden. {ek}Detayları özelden konuşalım, istersen önce bakıp ne yapılacağını netleştireyim.",
    "Selam, {is} için yardımcı olabilirim. {ek}Ne istediğini biraz daha detaylı yazarsan özelden konuşup net söyleyeyim.",
    "Merhaba kanka, Metin2 tarafında files ve sistem işleri yapıyorum; {is} konusunda destek verebilirim. {ek}Özelden yazıyorum, detayları orada konuşalım.",
]
EKLER = {
    "files": "Files üzerinde düzenleme ve ayarlamaları temiz şekilde hallederim. ",
    "sistem": "Sistemi ekleyip test ederek teslim ederim. ",
    "kurulum": "Kurulumu baştan sona yapıp çalışır şekilde teslim ederim. ",
    "hata": "Syserr/log'lara bakıp sorunun kaynağını bulurum. ",
    "source": "Kaynak tarafında derleme ve düzenleme yaparım. ",
    "quest": "Quest/event tarafını da yazarım. ",
    "mobil": "Mobil tarafla da uğraşıyorum. ",
    "web": "Panel/web tarafına da bakabilirim. ",
}


def log(*a):
    print(*a, file=sys.stderr)


def now_iso():
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def load(path, default):
    try:
        return json.loads(path.read_text("utf-8"))
    except Exception:
        return default


def save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1), "utf-8")


def fetch(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/rss+xml,application/xml,text/xml,*/*"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read()


def strip_html(s):
    s = re.sub(r"<br\s*/?>|</p>|</div>", "\n", s or "", flags=re.I)
    s = re.sub(r"<[^>]+>", " ", s)
    s = html.unescape(s)
    s = re.sub(r"[ \t\xa0]+", " ", s)
    s = re.sub(r"\n\s*\n+", "\n", s)
    return s.strip()


def parse_feed(xml_bytes, section):
    root = ET.fromstring(xml_bytes)
    ns = {"content": "http://purl.org/rss/1.0/modules/content/", "dc": "http://purl.org/dc/elements/1.1/"}
    items = []
    for it in root.iter("item"):
        link = (it.findtext("link") or "").strip()
        link = re.sub(r"\?utm_[^#]*", "", link)
        m = re.search(r"/konu/(\d+)", link)
        if not m:
            continue
        body = it.findtext("content:encoded", namespaces=ns) or it.findtext("description") or ""
        pub = it.findtext("pubDate")
        try:
            pub_iso = parsedate_to_datetime(pub).astimezone(timezone.utc).isoformat() if pub else None
        except Exception:
            pub_iso = None
        items.append({
            "id": "tm-" + m.group(1),
            "site": "Turkmmo",
            "section": section,
            "title": html.unescape((it.findtext("title") or "").strip()),
            "url": link,
            "author": (it.findtext("dc:creator", namespaces=ns) or "").strip(),
            "publishedAt": pub_iso,
            "body": strip_html(body)[:1200],
        })
    return items


def has_any(text, words):
    return any(w in text for w in words)


def is_request(item):
    t = item["title"].lower()
    b = item["body"].lower()
    text = t + "\n" + b
    if not has_any(text, ISTEK):
        return False
    # Başlık satış ilanı gibi duruyorsa ve başlıkta istek kelimesi yoksa ele
    if has_any(t, SATIS) and not has_any(t, ISTEK):
        return False
    return True


def job_types(item):
    text = (item["title"] + " " + item["body"]).lower()
    found = [k for words, k in ISLER if has_any(text, words)]
    return found or ["sistem"]


def budget(item):
    text = item["title"] + " " + item["body"]
    m = re.search(r"(\d[\d.,]{1,8})\s*(tl|₺|lira|usd|\$|€|euro|eur)", text, flags=re.I)
    if m:
        return m.group(0).strip()
    m = re.search(r"bütçe[mniz]*\s*[:\-]?\s*([^\n.]{1,40})", text, flags=re.I)
    return m.group(1).strip() if m else ""


def summary(item):
    first = re.split(r"(?<=[.!?])\s|\n", item["body"])[0] if item["body"] else ""
    first = first.strip()
    if len(first) > 160:
        first = first[:157].rstrip() + "…"
    return first or item["title"]


def draft(item, kinds):
    h = int(hashlib.md5(item["id"].encode()).hexdigest(), 16)
    is_text = " ve ".join(IS_ADI[k] for k in kinds[:2])
    ek = EKLER[kinds[0]]
    return SABLONLAR[h % len(SABLONLAR)].replace("{is}", is_text).replace("{ek}", ek)


def ntfy(lead, site_url):
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    if not topic:
        log("NTFY_TOPIC yok, bildirim atlanıyor")
        return False
    server = (os.environ.get("NTFY_SERVER") or "https://ntfy.sh").rstrip("/")
    msg = f"{lead['job']}\n"
    if lead["budget"]:
        msg += f"Bütçe: {lead['budget']}\n"
    msg += f"\nTaslak:\n{lead['draft']}"
    actions = [{"action": "view", "label": "Konuyu aç", "url": lead["url"]}]
    if site_url:
        actions.append({"action": "view", "label": "Ofis", "url": site_url})
    payload = {
        "topic": topic,
        "title": "Yeni iş: " + lead["title"][:120],
        "message": msg[:3500],
        "click": lead["url"],
        "tags": ["briefcase"],
        "priority": 4,
        "actions": actions,
    }
    req = urllib.request.Request(server, data=json.dumps(payload).encode("utf-8"),
                                 headers={"Content-Type": "application/json", "User-Agent": "ilan-ofisi"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return 200 <= r.status < 300
    except Exception as e:
        log("ntfy hatası:", e)
        return False


def main():
    site_url = os.environ.get("SITE_URL", "").strip()
    seen = load(SEEN_FILE, None)
    first_run = seen is None
    seen = set(seen or [])
    leads = load(LEADS_FILE, [])
    known = {l["id"] for l in leads}
    status = {"lastRun": now_iso(), "feeds": [], "newCount": 0, "scanned": 0, "note": ""}

    new_leads = []
    for section, url in FEEDS:
        try:
            items = parse_feed(fetch(url), section)
            status["feeds"].append({"name": section, "ok": True, "count": len(items)})
        except Exception as e:
            log("Okunamadı:", url, e)
            status["feeds"].append({"name": section, "ok": False, "error": str(e)[:120]})
            continue
        for it in items:
            status["scanned"] += 1
            if it["id"] in seen:
                continue
            seen.add(it["id"])
            if it["id"] in known or not is_request(it):
                continue
            kinds = job_types(it)
            lead = {
                "id": it["id"], "site": it["site"], "section": it["section"],
                "title": it["title"], "url": it["url"], "author": it["author"],
                "publishedAt": it["publishedAt"], "foundAt": now_iso(),
                "job": summary(it), "kinds": kinds, "budget": budget(it),
                "draft": draft(it, kinds), "excerpt": it["body"][:500],
                "notified": False,
            }
            new_leads.append(lead)

    for lead in new_leads:
        if not first_run:
            lead["notified"] = ntfy(lead, site_url)
    leads = (new_leads + leads)[:300]
    status["newCount"] = len(new_leads)
    if all(not f["ok"] for f in status["feeds"]):
        status["note"] = "Turkmmo RSS okunamadı (site engellemiş olabilir)."
    elif first_run:
        status["note"] = "İlk tarama: mevcut ilanlar kaydedildi, bildirim atılmadı."

    save(LEADS_FILE, leads)
    save(STATUS_FILE, status)
    save(SEEN_FILE, sorted(seen)[-5000:])
    log(f"Tarandı: {status['scanned']}, yeni ilan: {len(new_leads)}")


if __name__ == "__main__":
    main()
