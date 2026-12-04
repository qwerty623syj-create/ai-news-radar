"""免费 AI 新闻雷达。默认只预览，一次执行对应一次检查。"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from hashlib import sha256
from html import unescape
from html.parser import HTMLParser
import http.client
import json
import os
from pathlib import Path
import re
import sys
import time
import unicodedata
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit
from urllib.request import Request, urlopen
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parent
DAY = 86400
PRODUCT = re.compile(
    r"\b(?:AI|API|SDK|models?|agents?|Copilot|Codex|ChatGPT|Claude|GPT|Gemini|Gemma|"
    r"DeepSeek|Qwen|Sora|Veo|Imagen|Transformers|Diffusers|Spaces|Gradio|"
    r"AlphaFold|AlphaGenome|embeddings?|inference|dataset|weights|tokenizer)\b|模型|智能体|通义",
    re.I,
)
LAUNCH = re.compile(
    r"\b(?:introduc(?:ing|es?)|announc(?:ing|es?|ed)|releas(?:e[ds]?|ing)|launch(?:es|ed|ing)?|"
    r"unveil(?:s|ed)?|roll(?:ing|s)? out|new|now|availab(?:le|ility)|preview|supports?|"
    r"adds?|updates?|upgrad(?:e[ds]?|ing)|open[- ](?:sourc(?:e[ds]?|ing)|weights?)|"
    r"deprecat(?:ed|ion)|retir(?:ing|ement)|welcome|meet)\b|发布|上线|推出|升级|开放|更新",
    re.I,
)
VERSION = re.compile(r"\b(?:gpt|gemini|gemma|claude(?:\s+(?:opus|sonnet|haiku))?|deepseek|qwen)[ -]?(?:v?\d)", re.I)
NOISE = re.compile(r"\b(?:tutorial|webinar|recap|podcast|hiring|fundraising|IPO|public offering|partners? with|case study)\b|教程|融资|招聘", re.I)


@dataclass(frozen=True)
class Item:
    source: str
    title: str
    url: str
    summary: str = ""
    date: str = ""


def clean(value):
    return " ".join(unescape(re.sub(r"<[^>]+>", " ", value or "")).split())


def canonical(url):
    parts = urlsplit(url.strip())
    if parts.scheme not in {"https", "http"} or not parts.hostname or parts.username:
        return ""
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
             if not k.lower().startswith("utm_") and k.lower() not in {"fbclid", "gclid"}]
    anchor = parts.fragment if (parts.hostname == "api-docs.deepseek.com" and
                                re.fullmatch(r"date-\d{4}-\d{2}-\d{2}", parts.fragment)) else ""
    return urlunsplit((parts.scheme, parts.netloc.lower(), parts.path.rstrip("/"), urlencode(sorted(query)), anchor))


class Newsroom(HTMLParser):
    """只读取新闻室中的公开文章链接，忽略导航和无文字的图片。"""
    def __init__(self):
        super().__init__()
        self.articles = {}
        self.link = ""
        self.words = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            href = dict(attrs).get("href") or ""
            url = urljoin("https://www.anthropic.com/news", href)
            self.link = url if re.fullmatch(
                r"https://(?:www\.anthropic\.com/news|(?:www\.)?claude\.com/blog)/[\w-]+/?", url
            ) else ""
            self.words = []

    def handle_data(self, data):
        if self.link:
            self.words.append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self.link:
            title = " ".join(" ".join(self.words).split())
            if len(title.split()) >= 2:
                self.articles.setdefault(self.link, title)
            self.link = ""


def parse(source, data):
    name, kind = source["name"], source["kind"]
    if kind == "models":
        rows = json.loads(data)
        author = dict(parse_qsl(urlsplit(source["url"]).query))["author"]
        items = [Item(name, row["id"].split("/", 1)[1], "https://huggingface.co/" + row["id"],
                      date=row.get("createdAt", "")) for row in rows
                 if row["id"].startswith(author + "/") and not row.get("private")]
    elif kind == "changelog":
        sections = re.split(r"(?m)^## Date:\s*(\d{4}-\d{2}-\d{2})[ \t]*$", data.decode("utf-8"))
        items = []
        for date, body in zip(sections[1::2], sections[2::2]):
            heading = re.search(r"(?m)^### (.+)$", body)
            title = heading[1].strip() if heading else body.strip().split("\n")[0][:160]
            items.append(Item(name, f"DeepSeek｜{title}（{date}）",
                              f"https://api-docs.deepseek.com/updates#date-{date}", date=date))
    elif kind == "newsroom":
        page = Newsroom()
        page.feed(data.decode("utf-8"))
        page.close()
        items = [Item(name, title, url) for url, title in page.articles.items()]
    else:
        items = [Item(name, clean(row.findtext("title")), canonical(row.findtext("link") or ""),
                      clean(row.findtext("description"))[:450], row.findtext("pubDate") or "")
                 for row in ET.fromstring(data).findall("./channel/item")]
    items = [item for item in items if item.url and item.title]
    if not items:
        raise ValueError("未解析到条目")
    return items


def classify(item, kind):
    if kind == "models":
        return "新模型上架"
    if kind == "changelog":
        return "API 更新"
    title = item.title
    if NOISE.search(title):
        return None
    if kind == "copilot" and re.search(r"\b(?:copilot|coding agent)\b", title, re.I):
        return "产品更新"
    if VERSION.search(title) or (LAUNCH.search(title) and PRODUCT.search(title + " " + item.summary[:160])):
        return "发布与更新"
    if PRODUCT.search(title) and LAUNCH.search(item.summary[:160]):
        return "发布与更新"
    return None


def keys(item):
    title = unicodedata.normalize("NFKC", item.title).casefold()
    title = re.sub(r"^(?:introducing|announcing|welcome|meet)\s+", "", title)
    title = re.sub(r"[^\w]+", " ", title).strip()
    aliases = ["url:" + canonical(item.url)]
    if len(title) >= 8 or VERSION.search(title):
        aliases.append("title:" + title)
    return [sha256(value.encode()).hexdigest() for value in aliases]


def timestamp(value):
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        try:
            dt = parsedate_to_datetime(value)
        except (TypeError, ValueError, OverflowError):
            return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp()


def fetch_once(source):
    request = Request(source["url"], headers={"User-Agent": "AI-News-Radar/1.0"})
    try:
        with urlopen(request, timeout=20) as response:
            data = response.read(8_000_001)
        if len(data) > 8_000_000:
            raise ValueError("来源响应过大")
        return parse(source, data), None
    except (OSError, ValueError, ET.ParseError, KeyError, TypeError, http.client.HTTPException) as exc:
        return [], f"HTTP {exc.code}" if isinstance(exc, HTTPError) else type(exc).__name__


def fetch(source):
    items, error = fetch_once(source)
    if error:
        time.sleep(1)
        return fetch_once(source)
    return items, None


def load(path):
    if not path.exists():
        return {"version": 1, "initialized": [], "seen": {}, "pending": []}
    state = json.loads(path.read_text(encoding="utf-8"))
    if state.get("version") != 1 or not all(isinstance(state.get(k), t) for k, t in (
        ("initialized", list), ("seen", dict), ("pending", list)
    )):
        raise ValueError("无法识别记录文件，请检查备份")
    return state


def save(path, state):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, sort_keys=True, indent=1) + "\n", encoding="utf-8")
    tmp.replace(path)


def collect(sources, results, state, now):
    today = int(now // DAY)
    # 按天刷新仍在来源中的指纹，避免每检查一次就产生一次状态提交。
    seen = {k: day for k, day in state["seen"].items() if day >= today - 90}
    state["seen"] = seen
    errors = 0
    for src, (items, error) in zip(sources, results):
        name = src["name"]
        if error:
            print(f"读取失败｜{name}｜{error}")
            errors += 1
            continue
        first = name not in state["initialized"]
        count = 0
        for item in reversed(items):
            label = classify(item, src["kind"])
            if not label:
                continue
            published = timestamp(item.date)
            if published is not None and published < now - 7 * DAY:
                continue
            aliases = keys(item)
            known = any(key in seen for key in aliases)
            seen.update(dict.fromkeys(aliases, today))
            if not first and not known:
                state["pending"].append({"item": asdict(item), "label": label})
                count += 1
        if first:
            state["initialized"].append(name)
        result = "已建立首次记录" if first else f"新增待推送 {count} 条"
        print(f"{name}｜读取 {len(items)} 条｜{result}")
    return errors


def message(entry):
    item = entry["item"]
    return f"AI 新闻雷达｜{entry['label']}\n{item['title'][:350]}\n来源：{item['source']}\n{item['url']}"


def telegram(text, *, token=None, chat_id=None):
    token = token or os.environ["TELEGRAM_BOT_TOKEN"]
    payload = {"chat_id": chat_id or os.environ["TELEGRAM_CHAT_ID"], "text": text,
               "link_preview_options": {"is_disabled": True}}
    request = Request("https://api.telegram.org/bot" + token + "/sendMessage",
                      data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"})
    try:
        with urlopen(request, timeout=20) as response:
            if json.load(response).get("ok") is not True:
                raise ValueError("未收到 Telegram 确认")
    except HTTPError as exc:
        raise RuntimeError(f"Telegram 返回 HTTP {exc.code}，消息已保留。") from None
    except (URLError, OSError, ValueError) as exc:
        raise RuntimeError(f"Telegram 未确认发送（{type(exc).__name__}），消息已保留。") from None


def deliver(state, path, sender, delay):
    save(path, state)
    # 控制单次运行时长和手机通知数量。未完成的消息下轮继续。
    for index in range(min(8, len(state["pending"]))):
        if index and delay:
            time.sleep(delay)
        sender(message(state["pending"][0]))
        del state["pending"][0]
        save(path, state)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--send", action="store_true", help="启用真实 Telegram 推送")
    parser.add_argument("--state", type=Path, help="指定记录文件")
    args = parser.parse_args()
    if args.send and not all(os.environ.get(k) for k in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID")):
        parser.exit(2, "真实推送需要配置 Telegram 机器人密钥和聊天 ID。\n")
    path = args.state or ROOT / ".local" / ("live.json" if args.send else "preview.json")
    sources = json.loads((ROOT / "sources.json").read_text(encoding="utf-8"))
    state = load(path)
    with ThreadPoolExecutor(max_workers=5) as pool:
        errors = collect(sources, pool.map(fetch, sources), state, time.time())
    sender = telegram if args.send else lambda text: print("\n【本地预览】\n" + text)
    deliver(state, path, sender, 1.1 if args.send else 0)
    print(f"本轮结束｜来源失败 {errors} 个｜剩余待处理 {len(state['pending'])} 条")
    return int(bool(errors))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (RuntimeError, ValueError, OSError) as error:
        sys.exit(f"检查中断｜{error}")
