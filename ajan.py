import datetime
import html
from html.parser import HTMLParser
import json
import os
import re
import smtplib
from email.message import EmailMessage
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET


USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


class TextExtractor(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.skip_depth = 0

    def handle_starttag(self, tag, attrs):
        if tag.lower() in ("script", "style", "noscript"):
            self.skip_depth += 1

    def handle_endtag(self, tag):
        if tag.lower() in ("script", "style", "noscript") and self.skip_depth > 0:
            self.skip_depth -= 1
        elif tag.lower() in ("p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4"):
            self.parts.append(" ")

    def handle_data(self, data):
        if self.skip_depth == 0:
            self.parts.append(data)

    def get_text(self):
        text = html.unescape("".join(self.parts))
        return re.sub(r"\s+", " ", text).strip()


class FihristParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.items = []
        self.in_item = False
        self.item_depth = 0
        self.in_link = False
        self.current_href = ""
        self.current_text = []

    def handle_starttag(self, tag, attrs):
        attrs_dict = dict(attrs)
        tag_l = tag.lower()
        if tag_l == "div":
            cls = attrs_dict.get("class", "")
            if self.in_item:
                self.item_depth += 1
            elif "fihrist-item" in cls.split():
                self.in_item = True
                self.item_depth = 1
        elif self.in_item and tag_l == "a" and not self.in_link:
            href = attrs_dict.get("href", "").strip()
            if href:
                self.in_link = True
                self.current_href = href
                self.current_text = []

    def handle_endtag(self, tag):
        tag_l = tag.lower()
        if tag_l == "a" and self.in_link:
            title = re.sub(r"\s+", " ", html.unescape("".join(self.current_text))).strip()
            title = re.sub(r"^[–—\-]+\s*", "", title).strip()
            if title and self.current_href:
                self.items.append((title, self.current_href))
            self.in_link = False
            self.current_href = ""
            self.current_text = []
        elif tag_l == "div" and self.in_item:
            self.item_depth -= 1
            if self.item_depth <= 0:
                self.in_item = False
                self.item_depth = 0

    def handle_data(self, data):
        if self.in_link:
            self.current_text.append(data)


def log(message):
    print(message, flush=True)


def now_tr():
    tz_tr = datetime.timezone(datetime.timedelta(hours=3))
    return datetime.datetime.now(tz_tr)


def fetch_bytes(url, timeout=30, retries=2, headers=None, retry_delay=2.0):
    req_headers = {"User-Agent": USER_AGENT}
    if headers:
        req_headers.update(headers)
    last_error = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers=req_headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except Exception as exc:
            last_error = exc
            if attempt < retries:
                time.sleep(retry_delay)
    raise RuntimeError(f"{url} alınamadı: {last_error}")


def decode_html(raw_bytes, url):
    lower_url = url.lower()
    if "/eskiler/" in lower_url:
        for enc in ("windows-1254", "utf-8"):
            try:
                return raw_bytes.decode(enc, errors="replace")
            except Exception:
                continue
    for enc in ("utf-8", "windows-1254"):
        try:
            return raw_bytes.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw_bytes.decode("utf-8", errors="replace")


def clean_summary(text, limit=200):
    cleaned = re.sub(r"<[^>]+>", " ", html.unescape(text or ""))
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:limit]


def read_lines_file(path):
    if not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8") as f:
        return [line.strip() for line in f if line.strip() and not line.strip().startswith("#")]


def parse_rss_items(raw_bytes, source_name, max_items, default_date):
    items = []
    root = ET.fromstring(raw_bytes)
    entries = root.findall(".//item")
    if not entries:
        entries = root.findall(".//{http://www.w3.org/2005/Atom}entry")
    for entry in entries[:max_items]:
        title = ""
        link = ""
        pub_date = default_date
        desc = ""

        title_el = entry.find("title")
        if title_el is None:
            title_el = entry.find("{http://www.w3.org/2005/Atom}title")
        if title_el is not None and title_el.text:
            title = re.sub(r"\s+", " ", html.unescape(title_el.text)).strip()

        link_el = entry.find("link")
        if link_el is not None and link_el.text and link_el.text.strip():
            link = link_el.text.strip()
        else:
            atom_link = entry.find("{http://www.w3.org/2005/Atom}link")
            if atom_link is not None:
                link = (atom_link.attrib.get("href") or "").strip()

        for tag_name in ("pubDate", "dc:date", "updated", "{http://www.w3.org/2005/Atom}updated"):
            d_el = entry.find(tag_name)
            if d_el is not None and d_el.text and d_el.text.strip():
                pub_date = d_el.text.strip()[:30]
                break

        for tag_name in ("description", "summary", "{http://www.w3.org/2005/Atom}summary"):
            s_el = entry.find(tag_name)
            if s_el is not None and s_el.text:
                desc = clean_summary(s_el.text, 200)
                break

        if title and link:
            items.append({
                "title": title,
                "url": link,
                "date": pub_date,
                "source": source_name,
                "summary": desc,
            })
    return items


def fetch_previous_urls(repo, token, status_list):
    seen_urls = set()
    if not repo or not token:
        status_list.append("Önceki issue kontrolü: atlandı (GITHUB_REPOSITORY veya GITHUB_TOKEN eksik)")
        return seen_urls
    url = f"https://api.github.com/repos/{repo}/issues?state=all&per_page=7"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
    }
    try:
        raw = fetch_bytes(url, timeout=30, retries=2, headers=headers)
        issues = json.loads(raw.decode("utf-8", errors="replace"))
        url_pattern = re.compile(r"https?://[^\s\)\]>\"']+")
        for issue in issues:
            body = issue.get("body") or ""
            for found in url_pattern.findall(body):
                seen_urls.add(found.rstrip(".,;"))
        status_list.append(f"Önceki issue kontrolü: {len(seen_urls)} bağlantı tarandı")
    except Exception as exc:
        status_list.append(f"Önceki issue kontrolü: hata ({exc})")
    return seen_urls


def collect_items(interests, extra_feeds, seen_urls, today_str, status_list):
    collected = []
    seen_links = set()

    def add_item(item):
        link = item["url"].strip()
        clean_link = link.rstrip(".,;")
        if not link or link in seen_links or clean_link in seen_urls or link in seen_urls:
            return
        seen_links.add(link)
        collected.append(item)

    # a) Resmî Gazete
    log("Resmî Gazete okunuyor...")
    rg_url = f"https://www.resmigazete.gov.tr/fihrist?tarih={today_str}"
    try:
        raw = fetch_bytes(rg_url, timeout=30, retries=2)
        html_text = decode_html(raw, rg_url)
        parser = FihristParser()
        parser.feed(html_text)
        rg_count = 0
        for title, href in parser.items:
            full_url = urllib.parse.urljoin("https://www.resmigazete.gov.tr", href)
            before = len(seen_links)
            add_item({
                "title": title,
                "url": full_url,
                "date": today_str,
                "source": "Resmî Gazete",
                "summary": "",
            })
            if len(seen_links) > before:
                rg_count += 1
        log(f"{rg_count} madde alındı")
        status_list.append(f"Resmî Gazete: {rg_count} madde")
    except Exception as exc:
        log(f"Resmî Gazete hatası: {exc}")
        status_list.append(f"Resmî Gazete: hata ({exc})")

    # b) OGM RSS
    log("OGM duyuru ve haberleri okunuyor...")
    ogm_url = "https://ogm.meb.gov.tr/meb_iys_dosyalar/xml/rss_duyurular.xml"
    try:
        raw = fetch_bytes(ogm_url, timeout=30, retries=2)
        ogm_items = parse_rss_items(raw, "OGM", 15, today_str)
        ogm_count = 0
        for item in ogm_items:
            before = len(seen_links)
            add_item(item)
            if len(seen_links) > before:
                ogm_count += 1
        log(f"{ogm_count} madde alındı")
        status_list.append(f"OGM RSS: {ogm_count} madde")
    except Exception as exc:
        log(f"OGM RSS hatası: {exc}")
        status_list.append(f"OGM RSS: hata ({exc})")

    # c) Google Haberler RSS
    for interest in interests:
        log(f"Google Haberler aranıyor: {interest}...")
        query = urllib.parse.quote_plus(interest)
        g_url = f"https://news.google.com/rss/search?q={query}+when:1d&hl=tr&gl=TR&ceid=TR:tr"
        try:
            raw = fetch_bytes(g_url, timeout=30, retries=2)
            g_items = parse_rss_items(raw, "Google Haberler", 5, today_str)
            g_count = 0
            for item in g_items:
                before = len(seen_links)
                add_item(item)
                if len(seen_links) > before:
                    g_count += 1
            log(f"{g_count} madde alındı")
            status_list.append(f"Google Haberler ({interest}): {g_count} madde")
        except Exception as exc:
            log(f"Google Haberler hatası ({interest}): {exc}")
            status_list.append(f"Google Haberler ({interest}): hata ({exc})")

    # d) Ek RSS kaynakları
    for feed_url in extra_feeds:
        log(f"Ek RSS okunuyor: {feed_url}...")
        host = urllib.parse.urlparse(feed_url).netloc or feed_url
        try:
            raw = fetch_bytes(feed_url, timeout=30, retries=2)
            extra_items = parse_rss_items(raw, host, 10, today_str)
            e_count = 0
            for item in extra_items:
                before = len(seen_links)
                add_item(item)
                if len(seen_links) > before:
                    e_count += 1
            log(f"{e_count} madde alındı")
            status_list.append(f"RSS ({host}): {e_count} madde")
        except Exception as exc:
            log(f"Ek RSS hatası ({host}): {exc}")
            status_list.append(f"RSS ({host}): hata ({exc})")

    for item in collected:
        item["summary"] = clean_summary(item.get("summary", ""), 200)

    if len(collected) > 60:
        collected = collected[:60]

    return collected


def call_gemini_single(api_key, model_name, prompt):
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent"
    headers = {
        "x-goog-api-key": api_key,
        "Content-Type": "application/json",
    }
    payload = {
        "contents": [{"parts": [{"text": prompt}]}]
    }
    body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    last_error = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, data=body_bytes, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=180) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
            candidates = data.get("candidates") or []
            if not candidates:
                raise RuntimeError("Boş candidates döndü")
            parts = ((candidates[0].get("content") or {}).get("parts")) or []
            text = "".join(p.get("text", "") for p in parts if isinstance(p, dict) and p.get("text"))
            if not text.strip():
                raise RuntimeError("Boş metin döndü")
            return text.strip()
        except Exception as exc:
            last_error = exc
            if attempt < 2:
                time.sleep(20)
    raise RuntimeError(f"{model_name} çağrısı başarısız: {last_error}")


def call_gemini(api_key, primary_model, fallback_model, prompt, status_note):
    try:
        text = call_gemini_single(api_key, primary_model, prompt)
        status_note.append(f"Model: {primary_model}")
        return text
    except Exception as primary_err:
        if fallback_model and fallback_model != primary_model:
            try:
                text = call_gemini_single(api_key, fallback_model, prompt)
                status_note.append(f"Model: {fallback_model} (yedek; birincil hata: {primary_err})")
                return text
            except Exception as fallback_err:
                raise RuntimeError(f"Birincil ({primary_model}): {primary_err} | Yedek ({fallback_model}): {fallback_err}")
        raise


def extract_json_array(text):
    start = text.find("[")
    if start == -1:
        raise ValueError("JSON dizisi bulunamadı")
    depth = 0
    in_str = False
    escape = False
    for idx in range(start, len(text)):
        ch = text[idx]
        if escape:
            escape = False
            continue
        if ch == "\\":
            escape = True
            continue
        if ch == '"':
            in_str = not in_str
            continue
        if in_str:
            continue
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth == 0:
                return json.loads(text[start : idx + 1])
    raise ValueError("JSON dizisi kapatılmamış")


def fetch_page_excerpt(url):
    try:
        raw = fetch_bytes(url, timeout=30, retries=2)
        html_text = decode_html(raw, url)
        extractor = TextExtractor()
        extractor.feed(html_text)
        text = extractor.get_text()
        return text[:1500]
    except Exception:
        return ""


def send_email(subject, body_md, issue_url):
    gmail_addr = (os.environ.get("GMAIL_ADDRESS") or "").strip()
    gmail_pass = (os.environ.get("GMAIL_APP_PASSWORD") or "").replace(" ", "").strip()
    if not gmail_addr or not gmail_pass:
        log("E-posta atlandı (GMAIL_ADDRESS veya GMAIL_APP_PASSWORD yok).")
        return

    plain_text = body_md + (f"\n\nGitHub Issue: {issue_url}" if issue_url else "")

    def md_to_simple_html(md):
        lines = md.splitlines()
        out = ["<html><body>"]
        for line in lines:
            s = line.strip()
            if not s:
                out.append("<br>")
            elif s.startswith("### "):
                out.append(f"<h3>{html.escape(s[4:])}</h3>")
            elif s.startswith("## "):
                out.append(f"<h2>{html.escape(s[3:])}</h2>")
            else:
                escaped = html.escape(s)
                escaped = re.sub(
                    r"\*\[([^\]]+)\]\(([^)]+)\)\*",
                    r'<em><a href="\2">\1</a></em>',
                    escaped,
                )
                escaped = re.sub(
                    r"\[([^\]]+)\]\(([^)]+)\)",
                    r'<a href="\2">\1</a>',
                    escaped,
                )
                out.append(f"<p>{escaped}</p>")
        if issue_url:
            out.append(f'<p><a href="{html.escape(issue_url)}">GitHub Issue bağlantısı</a></p>')
        out.append("</body></html>")
        return "\n".join(out)

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = gmail_addr
    msg["To"] = gmail_addr
    msg.set_content(plain_text)
    msg.add_alternative(md_to_simple_html(body_md), subtype="html")

    try:
        log("E-posta gönderiliyor...")
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as server:
            server.login(gmail_addr, gmail_pass)
            server.send_message(msg)
        log("E-posta gönderildi.")
    except Exception as exc:
        log(f"E-posta gönderilemedi: {exc}")


def create_github_issue(repo, token, owner, title, body):
    if not repo or not token:
        log("GitHub issue açılamadı: GITHUB_REPOSITORY veya GITHUB_TOKEN eksik.")
        return ""
    url = f"https://api.github.com/repos/{repo}/issues"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "Content-Type": "application/json",
    }
    payload = {"title": title, "body": body}
    if owner:
        payload["assignees"] = [owner]
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    try:
        req = urllib.request.Request(url, data=raw, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            issue_url = data.get("html_url", "")
            log(f"GitHub issue açıldı: {issue_url}")
            return issue_url
    except Exception as exc:
        log(f"GitHub issue açılamadı: {exc}")
        return ""


def main():
    dt_tr = now_tr()
    today_iso = dt_tr.strftime("%Y-%m-%d")
    today_tr = dt_tr.strftime("%d.%m.%Y")

    repo = (os.environ.get("GITHUB_REPOSITORY") or "").strip()
    owner = (os.environ.get("GITHUB_REPOSITORY_OWNER") or "").strip()
    token = (os.environ.get("GITHUB_TOKEN") or "").strip()
    api_key = (os.environ.get("GEMINI_API_KEY") or "").strip()
    primary_model = (os.environ.get("GEMINI_MODEL") or "gemini-4-hydrogen").strip()
    fallback_model = (os.environ.get("GEMINI_FALLBACK_MODEL") or "gemini-3.8-flash").strip()

    log("İlgi alanları okunuyor...")
    interests = read_lines_file("ilgi_alanlari.txt")
    extra_feeds = read_lines_file("kaynaklar.txt")

    source_status = []
    seen_urls = fetch_previous_urls(repo, token, source_status)
    items = collect_items(interests, extra_feeds, seen_urls, today_iso, source_status)
    log(f"Toplam {len(items)} benzersiz madde hazırlandı.")

    status_block = "### Kaynak durumu\n" + "\n".join(f"- {line}" for line in source_status)

    if not items:
        body = f"Bugün için yeni madde bulunamadı.\n\n{status_block}"
        issue_url = create_github_issue(repo, token, owner, f"Günlük bülten - {today_tr}", body)
        send_email(f"Günlük bülten - {today_tr}", body, issue_url)
        return

    compact_items = [
        {
            "numara": idx + 1,
            "baslik": it["title"],
            "kaynak": it["source"],
            "tarih": it["date"],
            "aciklama": it["summary"],
        }
        for idx, it in enumerate(items)
    ]

    selection_prompt = (
        "Aşağıdaki ilgi alanlarına göre listeden her ilgi alanı için en ilgili en fazla 3 madde seç "
        "(toplamda en fazla 10 madde). Yalnızca listedeki numaraları kullan, uydurma yapma.\n"
        'Yanıtı YALNIZCA şu JSON biçiminde ver: [{"ilgi_alani": "...", "maddeler": [1, 2]}]\n\n'
        f"İlgi alanları:\n{json.dumps(interests, ensure_ascii=False)}\n\n"
        f"Maddeler:\n{json.dumps(compact_items, ensure_ascii=False)}"
    )

    log("Gemini seçim yapıyor...")
    gemini_notes = []
    try:
        selection_raw = call_gemini(api_key, primary_model, fallback_model, selection_prompt, gemini_notes)
        selection_data = extract_json_array(selection_raw)
    except Exception as exc:
        log(f"Gemini seçim hatası: {exc}")
        preview = "\n".join(
            f"- {idx + 1}. {it['title']} [{it['source']}] ({it['url']})"
            for idx, it in enumerate(items[:20])
        )
        body = (
            f"Hata: {exc}\n\n"
            f"{status_block}\n\n"
            f"### Toplanan başlıklar (ilk 20)\n{preview}"
        )
        issue_url = create_github_issue(repo, token, owner, "Gemini'ye ulaşılamadı", body)
        send_email("Gemini'ye ulaşılamadı", body, issue_url)
        return

    time.sleep(5)

    grouped_selection = []
    selected_indices = []
    for entry in selection_data:
        if not isinstance(entry, dict):
            continue
        topic = str(entry.get("ilgi_alani") or "").strip()
        nums = entry.get("maddeler") or []
        valid_nums = []
        for n in nums:
            try:
                num = int(n)
            except Exception:
                continue
            if 1 <= num <= len(items) and num not in selected_indices and len(selected_indices) < 10:
                valid_nums.append(num)
                selected_indices.append(num)
        if topic:
            grouped_selection.append({"ilgi_alani": topic, "maddeler": valid_nums[:3]})

    if not selected_indices:
        log("Seçilecek madde bulunamadı; özet çağrısı atlanıyor.")
        body = f"Bugün ilgi alanlarına uygun madde seçilemedi.\n\n{status_block}"
        issue_url = create_github_issue(repo, token, owner, f"Günlük bülten - {today_tr}", body)
        send_email(f"Günlük bülten - {today_tr}", body, issue_url)
        return

    log("Seçilen maddelerin içerikleri getiriliyor...")
    selected_payload = []
    for group in grouped_selection:
        group_items = []
        for num in group["maddeler"]:
            it = items[num - 1]
            excerpt = fetch_page_excerpt(it["url"])
            if not excerpt:
                excerpt = f"{it['title']} - {it['summary']}".strip()
            group_items.append({
                "numara": num,
                "baslik": it["title"],
                "baglanti": it["url"],
                "kaynak": it["source"],
                "tarih": it["date"],
                "metin": excerpt,
            })
        selected_payload.append({
            "ilgi_alani": group["ilgi_alani"],
            "maddeler": group_items,
        })

    summary_prompt = (
        "Yalnızca verilen metinlere dayanarak Türkçe bir günlük bülten (Markdown) yaz. Bilgi uydurma. "
        "Başlıkları ve bağlantıları aynen koru. Yabancı dildeki haberleri Türkçe özetle.\n"
        "Biçim kuralları:\n"
        "- Her ilgi alanı için bir ara başlık kullan (### ...).\n"
        "- Her maddeyi şu biçimde yaz: *[Başlık](bağlantı)* [Kaynak adı] · tarih\n"
        "  Altına 2-3 cümlelik Türkçe özet yaz; son cümle 'bu neden benim için önemli' sorusuna cevap versin.\n"
        "- İçeriği olmayan ilgi alanı için 'Bugün yeni bir şey yok.' yaz.\n\n"
        f"Veri:\n{json.dumps(selected_payload, ensure_ascii=False)}"
    )

    log("Gemini özet hazırlıyor...")
    try:
        bulletin_md = call_gemini(api_key, primary_model, fallback_model, summary_prompt, gemini_notes)
    except Exception as exc:
        log(f"Gemini özet hatası: {exc}")
        preview = "\n".join(
            f"- {num}. {items[num - 1]['title']} [{items[num - 1]['source']}] ({items[num - 1]['url']})"
            for num in selected_indices
        )
        body = (
            f"Hata: {exc}\n\n"
            f"{status_block}\n\n"
            f"### Seçilen başlıklar\n{preview}"
        )
        issue_url = create_github_issue(repo, token, owner, "Gemini'ye ulaşılamadı", body)
        send_email("Gemini'ye ulaşılamadı", body, issue_url)
        return

    meta_line = " | ".join(gemini_notes) if gemini_notes else ""
    final_body = bulletin_md.strip() + f"\n\n{status_block}"
    if meta_line:
        final_body += f"\n- {meta_line}"

    issue_title = f"Günlük bülten - {today_tr}"
    issue_url = create_github_issue(repo, token, owner, issue_title, final_body)
    send_email(issue_title, final_body, issue_url)


if __name__ == "__main__":
    main()
