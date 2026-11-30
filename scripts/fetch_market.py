#!/usr/bin/env python3
"""
今日の相場まとめ — 全セクション完全自動更新スクリプト (scripts/fetch_market.py)
株探無料版の15分ディレイを考慮し、平日 11:50 / 15:50 / 16:45 / 18:15 JST に
全セクション（4指数・33業種・地合い9指標＆60日履歴・トピック・大幅高安・
新高値/安値・売買代金TOP20・適時開示・大量保有5%・決算予定・週次投資部門別・
相場ニュース）を自動取得して daily-market.json を更新します。
"""

import datetime
import io
import json
import os
import re
import time
import urllib.parse
import requests
from bs4 import BeautifulSoup

try:
    import openpyxl
except ImportError:
    openpyxl = None

try:
    import xlrd
except ImportError:
    xlrd = None

JST = datetime.timezone(datetime.timedelta(hours=9))
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/128.0.0.0 Safari/537.36",
    "Accept-Language": "ja,en-US;q=0.9,en;q=0.8",
}
OUTPUT_PATH = "daily-market.json"
SESSION = requests.Session()
SESSION.headers.update(HEADERS)
STOCK_META_CACHE = {}


def safe_get(url: str, timeout: int = 15, sleep_sec: float = 0.25):
    if sleep_sec > 0:
        time.sleep(sleep_sec)
    r = SESSION.get(url, timeout=timeout)
    r.raise_for_status()
    if r.encoding is None or r.encoding.lower() == "iso-8859-1":
        r.encoding = r.apparent_encoding or "utf-8"
    return r


def load_previous_json() -> dict:
    if os.path.exists(OUTPUT_PATH):
        try:
            with open(OUTPUT_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}


def get_prev_indicator(prev_json: dict, ind_id: str) -> dict:
    for item in prev_json.get("sentimentIndicators") or []:
        if item.get("id") == ind_id:
            return item
    return {}


def parse_float(text, default=0.0):
    if text is None:
        return default
    s = str(text).replace("▲", "-").replace("△", "+").replace("−", "-").replace("－", "-")
    m = re.search(r"[+-]?[\d,]+(?:\.\d+)?", s)
    if not m:
        return default
    try:
        return float(m.group(0).replace(",", ""))
    except ValueError:
        return default


def parse_cap_oku(text: str, default: int = 0) -> int:
    if not text:
        return default
    s = str(text).replace(" ", "").replace(",", "")
    m = re.search(r"(?:(\d+)兆)?(\d+(?:\.\d+)?)億", s)
    if m:
        return int(m.group(1) or 0) * 10000 + int(round(float(m.group(2))))
    m2 = re.search(r"(\d+(?:\.\d+)?)兆", s)
    if m2:
        return int(round(float(m2.group(1)) * 10000))
    return default


def append_rolling_series(prev_series, new_val, prev_end_date: str, today_iso: str, decimals: int = 2, max_len: int = 60):
    if new_val is None:
        return prev_series
    arr = list(prev_series) if isinstance(prev_series, list) and len(prev_series) > 0 else []
    val = round(float(new_val), decimals) if decimals > 0 else int(round(float(new_val)))
    if not arr:
        return [val, val]
    if prev_end_date == today_iso:
        arr[-1] = val
    else:
        arr.append(val)
    return arr[-max_len:]


def fetch_yahoo_chart(symbol: str, range_str: str = "1y"):
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(symbol)}?range={range_str}&interval=1d"
    try:
        data = safe_get(url, sleep_sec=0.1).json()
        res = data["chart"]["result"][0]
        meta = res.get("meta", {})
        closes = [float(c) for c in res["indicators"]["quote"][0].get("close", []) if c is not None]
        if len(closes) < 2:
            return None
        last = float(meta.get("regularMarketPrice") or closes[-1])
        prev = float(meta.get("chartPreviousClose") or closes[-2])
        diff = last - prev
        pct = (diff / prev * 100.0) if prev else 0.0
        return {"last": last, "prev": prev, "diff": diff, "pct": pct, "closes": closes}
    except Exception:
        return None


def compute_technicals(closes):
    if not closes or len(closes) < 40:
        return None, None
    ma25_series = []
    for i in range(24, len(closes)):
        ma = sum(closes[i - 24:i + 1]) / 25.0
        ma25_series.append(round(((closes[i] - ma) / ma) * 100.0, 2))
    gains = [max(0.0, closes[i] - closes[i - 1]) for i in range(1, 15)]
    losses = [max(0.0, closes[i - 1] - closes[i]) for i in range(1, 15)]
    ag, al = sum(gains) / 14.0, sum(losses) / 14.0
    rsi_series = [round(100.0 if al == 0 else 100.0 - 100.0 / (1.0 + ag / al), 1)]
    for i in range(15, len(closes)):
        chg = closes[i] - closes[i - 1]
        ag = (ag * 13.0 + max(0.0, chg)) / 14.0
        al = (al * 13.0 + max(0.0, -chg)) / 14.0
        rsi_series.append(round(100.0 if al == 0 else 100.0 - 100.0 / (1.0 + ag / al), 1))
    return ma25_series[-60:], rsi_series[-60:]


def fetch_kabutan_index(code: str, name: str, fallback_yahoo: str = None):
    url = f"https://kabutan.jp/stock/?code={code}"
    now_hm = datetime.datetime.now(JST).strftime("%H:%M")
    try:
        soup = BeautifulSoup(safe_get(url).text, "html.parser")
        price_el = soup.select_one("span.kabuka")
        price_val = parse_float(price_el.get_text(strip=True) if price_el else "", 0.0)
        dd_els = soup.select("dl.si_i1_dl1 dd, div.si_i1_2 dd")
        diff_val = parse_float(dd_els[0].get_text(strip=True), 0.0) if len(dd_els) >= 2 else 0.0
        pct_val = parse_float(dd_els[1].get_text(strip=True), 0.0) if len(dd_els) >= 2 else 0.0
        time_m = re.search(r"\((\d{1,2}:\d{2})\)", soup.get_text(" "))
        if price_val > 0:
            return {
                "name": name, "value": f"{price_val:,.2f}", "rawValue": price_val,
                "diff": f"{diff_val:+,.2f}", "pct": f"{pct_val:+.2f}%",
                "isUp": diff_val >= 0, "time": time_m.group(1) if time_m else now_hm, "url": url,
            }
    except Exception:
        pass
    if fallback_yahoo:
        y = fetch_yahoo_chart(fallback_yahoo)
        if y:
            return {
                "name": name, "value": f"{y['last']:,.2f}", "rawValue": y["last"],
                "diff": f"{y['diff']:+,.2f}", "pct": f"{y['pct']:+.2f}%",
                "isUp": y["diff"] >= 0, "time": now_hm, "url": url,
            }
    return None


def fetch_stock_meta(code: str):
    if code in STOCK_META_CACHE:
        return STOCK_META_CACHE[code]
    default = {"price": "0", "pct": 0.0, "capOku": 0, "sector": "東証プライム", "market": "P"}
    try:
        soup = BeautifulSoup(safe_get(f"https://kabutan.jp/stock/?code={code}", sleep_sec=0.18).text, "html.parser")
        txt = soup.get_text(" ", strip=True)
        price_el = soup.select_one("span.kabuka")
        pct_m = re.search(r"([+-]?\d+\.\d+)%", txt)
        cap_m = re.search(r"時価総額\s*([0-9,兆億\.]+円)", txt)
        sec_el = soup.select_one("div#stockinfo_i2 a[href*='themes'], div#stockinfo_i2 div a")
        mkt = "S" if ("東証Ｓ" in txt or "東証S" in txt) else ("G" if ("東証Ｇ" in txt or "東証G" in txt) else "P")
        res = {
            "price": price_el.get_text(strip=True).replace("円", "") if price_el else "0",
            "pct": float(pct_m.group(1)) if pct_m else 0.0,
            "capOku": parse_cap_oku(cap_m.group(1), 0) if cap_m else 0,
            "sector": sec_el.get_text(strip=True) if sec_el else "東証プライム",
            "market": mkt,
        }
        STOCK_META_CACHE[code] = res
        return res
    except Exception:
        STOCK_META_CACHE[code] = default
        return default


def fetch_stock_recent_news(code: str, today_md: str, limit: int = 2):
    items = []
    try:
        soup = BeautifulSoup(safe_get(f"https://kabutan.jp/stock/news?code={code}", sleep_sec=0.18).text, "html.parser")
        for tr in soup.select("table.s_news_list tr, table tr"):
            a = tr.select_one("a[href*='/news/']")
            if not a:
                continue
            href = a.get("href", "")
            if not re.search(r"(?:marketnews/\?b=|/news/n\d+)", href):
                continue
            full_url = href if href.startswith("http") else f"https://kabutan.jp{href}"
            title = a.get_text(" ", strip=True)
            row_txt = tr.get_text(" ", strip=True)
            tm = re.search(r"(\d{1,2}:\d{2})", row_txt)
            dm = re.search(r"(\d{1,2})/(\d{1,2})", row_txt)
            is_today = bool(dm and f"{int(dm.group(1))}/{int(dm.group(2))}" == today_md) or ("今日" in row_txt)
            time_str = f"今日 {tm.group(1)}" if (is_today and tm) else (f"{dm.group(0)} {tm.group(1)}" if (dm and tm) else (tm.group(1) if tm else "直近"))
            items.append({"tag": "材料", "time": time_str, "isToday": is_today, "title": title, "url": full_url})
            if len(items) >= limit:
                break
    except Exception:
        pass
    return items


def fetch_tse33_sectors():
    sectors_up, sectors_down = [], []
    try:
        soup = BeautifulSoup(safe_get("https://kabutan.jp/warning/?mode=9_1").text, "html.parser")
        for tr in soup.select("table.stock_table tbody tr, table tbody tr"):
            cells = [c.get_text(" ", strip=True) for c in tr.select("th, td")]
            pct_cell = next((c for c in cells if re.match(r"^[+-]?\d+(\.\d+)?%$", c)), None)
            name = next((c for c in cells if re.search(r"[一-龥ァ-ヶ]", c) and not re.match(r"^[+-]?\d", c)), None)
            if pct_cell and name and len(name) <= 12:
                pct = float(pct_cell.replace("%", ""))
                (sectors_up if pct >= 0 else sectors_down).append({"name": name, "pct": pct, "count": 0})
        sectors_up.sort(key=lambda x: x["pct"], reverse=True)
        sectors_down.sort(key=lambda x: x["pct"], reverse=True)
    except Exception:
        pass
    return sectors_up, sectors_down


def fetch_kabutan_warning_stocks(url: str, limit: int = 60, max_pages: int = 4, enrich_meta: bool = False):
    stocks, seen, total_count = [], set(), 0
    for page in range(1, max_pages + 1):
        sep = "&" if "?" in url else "?"
        page_url = url if page == 1 else f"{url}{sep}page={page}"
        try:
            soup = BeautifulSoup(safe_get(page_url).text, "html.parser")
        except Exception:
            break
        if page == 1:
            m = re.search(r"(?:現在|表示件数[：:])\s*([\d,]+)\s*(?:銘柄|件)", soup.get_text(" "))
            if m:
                total_count = int(m.group(1).replace(",", ""))
        added = 0
        for tr in soup.select("table.stock_table tbody tr, table tbody tr"):
            a = tr.select_one("a[href*='/stock/?code=']")
            if not a:
                continue
            cm = re.search(r"code=([0-9A-Z]+)", a["href"])
            if not cm or cm.group(1) in seen:
                continue
            code = cm.group(1)
            cells = [c.get_text(" ", strip=True) for c in tr.select("th, td")]
            nums = [c for c in cells if re.match(r"^[\d,]+(?:\.\d+)?$", c)]
            pct_s = next((c for c in cells if re.match(r"^[+-]?\d+(?:\.\d+)?%$", c)), "0%")
            if not nums:
                continue
            turnover_oku = int(round(parse_float(nums[1], 0.0) / 100.0)) if (len(nums) >= 2 and "trading_value" in url) else 0
            meta = fetch_stock_meta(code) if enrich_meta else None
            seen.add(code)
            stocks.append({
                "code": code, "name": a.get_text(strip=True),
                "market": meta["market"] if meta else "P",
                "sector": meta["sector"] if meta else "東証プライム",
                "capOku": meta["capOku"] if (meta and meta["capOku"] > 0) else 10000,
                "price": nums[0], "pct": float(pct_s.replace("%", "")), "turnoverOku": turnover_oku,
                "newsItems": [],
            })
            added += 1
            if len(stocks) >= limit:
                return stocks, max(total_count, len(stocks))
        if added == 0 or (total_count and len(stocks) >= total_count):
            break
    return stocks, max(total_count, len(stocks))


def fetch_kabutan_news(now_jst: datetime.datetime):
    w = ["月", "火", "水", "木", "金", "土", "日"]
    today_label = f"今日 {now_jst.month}/{now_jst.day}({w[now_jst.weekday()]})"
    yest = now_jst - datetime.timedelta(days=1)
    yest_label = f"昨日 {yest.month}/{yest.day}({w[yest.weekday()]})"
    news_all, seen = [], set()
    urls = [
        ("https://kabutan.jp/news/marketnews/", "日本株"),
        ("https://kabutan.jp/news/marketnews/?category=1", "日本株"),
        ("https://us.kabutan.jp/news", "米国株"),
    ]
    for page_url, def_cat in urls:
        try:
            soup = BeautifulSoup(safe_get(page_url).text, "html.parser")
            for tr in soup.select("table.s_news_list tr, table tr"):
                a = tr.select_one("a[href*='/news/']")
                if not a or not re.search(r"(?:marketnews/\?b=|/news/n\d+)", a["href"]):
                    continue
                base = "https://us.kabutan.jp" if "us.kabutan.jp" in page_url else "https://kabutan.jp"
                full_url = a["href"] if a["href"].startswith("http") else f"{base}{a['href']}"
                if full_url in seen:
                    continue
                title = a.get_text(" ", strip=True)
                if len(title) < 6:
                    continue
                row_txt = tr.get_text(" ", strip=True)
                tm = re.search(r"(\d{1,2}:\d{2})", row_txt)
                dm = re.search(r"(\d{1,2})月(\d{1,2})日", row_txt)
                d_group = yest_label if (dm and int(dm.group(2)) == yest.day) else today_label
                cat = "米国株" if re.search(r"米国|NY|ダウ|ナスダック|米株|スペースX", title) else ("マクロ" if re.search(r"外為|為替|ドル|円相場|日銀|FRB|国債|債券|金利|CPI", title) else def_cat)
                seen.add(full_url)
                news_all.append({"dateGroup": d_group, "time": tm.group(1) if tm else "本日", "cat": cat, "title": title, "url": full_url, "codes": re.findall(r"<([0-9A-Z]{4})>", title)[:3]})
        except Exception:
            pass
    return news_all[:45]


def fetch_kabutan_disclosures():
    discs = []
    try:
        soup = BeautifulSoup(safe_get("https://kabutan.jp/disclosures/").text, "html.parser")
        for tr in soup.select("table tbody tr")[:25]:
            a_stock = tr.select_one("a[href*='/stock/?code=']")
            a_pdf = tr.select_one("a[href*='/disclosures/pdf/']")
            if not (a_stock and a_pdf):
                continue
            cm = re.search(r"code=([0-9A-Z]+)", a_stock["href"])
            if not cm:
                continue
            code = cm.group(1)
            row_txt = tr.get_text(" ", strip=True)
            tm = re.search(r"(\d{1,2}:\d{2})", row_txt)
            title = a_pdf.get_text(" ", strip=True)
            href = a_pdf["href"]
            full_url = href if href.startswith("http") else f"https://kabutan.jp{href}"
            tag = "自社株買い" if re.search(r"自己株式|自社株", title) else ("M&A・TOB" if re.search(r"公開買付|TOB|買収|子会社化|提携|出資", title) else "開示")
            meta = fetch_stock_meta(code) if len(discs) < 12 else {"market": "P", "capOku": 0}
            discs.append({
                "time": tm.group(1) if tm else "本日",
                "code": code,
                "name": a_stock.get_text(strip=True),
                "market": meta.get("market", "P"),
                "capOku": meta.get("capOku", 0) or 10000,
                "tag": tag,
                "title": title,
                "url": full_url,
            })
    except Exception:
        pass
    return discs[:12]


# 1) 大量保有報告（5%ルール）の自動取得
def fetch_large_holdings(now_jst: datetime.datetime):
    holdings = []
    try:
        soup = BeautifulSoup(safe_get("https://kabutan.jp/news/marketnews/?category=6").text, "html.parser")
        for tr in soup.select("table.s_news_list tr, table tr"):
            a = tr.select_one("a[href*='/news/']")
            if not a:
                continue
            title = a.get_text(" ", strip=True)
            href = a.get("href", "")
            full_url = href if href.startswith("http") else f"https://kabutan.jp{href}"
            cm = re.search(r"<([0-9A-Z]{4})>|【([0-9A-Z]{4})】", title)
            if not cm:
                # 記事ページからコードを取得
                try:
                    art = BeautifulSoup(safe_get(full_url, sleep_sec=0.15).text, "html.parser")
                    st_a = art.select_one("a[href*='/stock/?code=']")
                    code = re.search(r"code=([0-9A-Z]+)", st_a["href"]).group(1) if st_a else ""
                    name = st_a.get_text(strip=True) if st_a else title[:10]
                    art_txt = art.get_text(" ", strip=True)
                except Exception:
                    continue
            else:
                code = cm.group(1) or cm.group(2)
                name = title.split("について")[0].split("＜")[0].strip()[:14]
                art_txt = title
            if not code:
                continue
            row_txt = tr.get_text(" ", strip=True)
            tm = re.search(r"(\d{1,2}:\d{2})", row_txt)
            dm = re.search(r"(\d{1,2})月(\d{1,2})日", row_txt)
            time_str = f"{int(dm.group(1))}/{int(dm.group(2))} {tm.group(1)}" if (dm and tm) else (f"{now_jst.month}/{now_jst.day} {tm.group(1)}" if tm else "最新")
            holder_m = re.search(r"について、([^はが、。]+?)(?:は|が)", title)
            holder = holder_m.group(1).strip() if holder_m else title[:24]
            ratio_m = re.search(r"(\d+\.\d+%)\s*(?:→|から)\s*(\d+\.\d+%)", art_txt)
            if ratio_m:
                v1, v2 = parse_float(ratio_m.group(1)), parse_float(ratio_m.group(2))
                ratio_change = f"{ratio_m.group(1)} → {ratio_m.group(2)}"
                is_inc = v2 >= v1
            elif "5％を超え" in title or "5%を超え" in title or "新規" in title:
                ratio_change = "新規 5.00%超"
                is_inc = True
            elif "減少" in title or "下回" in title:
                ratio_change = "保有割合減少"
                is_inc = False
            else:
                ratio_change = "保有割合増加"
                is_inc = True
            meta = fetch_stock_meta(code)
            holdings.append({
                "time": time_str, "code": code, "name": name,
                "market": meta.get("market", "P"), "capOku": meta.get("capOku", 0) or 10000,
                "holder": holder, "ratioChange": ratio_change, "isIncrease": is_inc, "url": full_url,
            })
            if len(holdings) >= 8:
                break
    except Exception:
        pass
    return holdings


# 2) 翌営業日の決算発表予定銘柄の自動取得
def fetch_earnings_schedule(now_jst: datetime.datetime):
    next_day = now_jst + datetime.timedelta(days=1)
    while next_day.weekday() >= 5:
        next_day += datetime.timedelta(days=1)
    w = ["月", "火", "水", "木", "金", "土", "日"][next_day.weekday()]
    title = f"{next_day.month}月{next_day.day}日({w})の決算発表予定銘柄"
    items = []
    try:
        soup = BeautifulSoup(safe_get("https://kabutan.jp/warning/?mode=8_1").text, "html.parser")
        seen = set()
        for tr in soup.select("table.stock_table tbody tr, table tbody tr"):
            a = tr.select_one("a[href*='/stock/?code=']")
            if not a:
                continue
            cm = re.search(r"code=([0-9A-Z]+)", a["href"])
            if not cm or cm.group(1) in seen:
                continue
            code = cm.group(1)
            seen.add(code)
            cells = [c.get_text(" ", strip=True) for c in tr.select("th, td")]
            note = next((c for c in cells if re.search(r"本決算|四半期|上期|第\d", c)), "決算発表予定")
            meta = fetch_stock_meta(code) if len(items) < 10 else {"market": "P", "capOku": 0}
            items.append({
                "code": code, "name": a.get_text(strip=True),
                "market": meta.get("market", "P"), "capOku": meta.get("capOku", 0), "note": note,
            })
            if len(items) >= 15:
                break
    except Exception:
        pass
    large_cnt = sum(1 for x in items if x.get("capOku", 0) >= 10000)
    return {
        "title": title,
        "summary": f"大型株 {large_cnt}社 / 全{len(items)}社",
        "items": items,
    }


# 3) 日経VI（恐怖指数）の自動取得
def fetch_nikkei_vi(news_list, today_iso: str, prev_json: dict):
    prev = get_prev_indicator(prev_json, "vi")
    vi_val, diff_val, pct_val, hi_val, lo_val, art_url = None, None, None, None, None, None
    # 株探の「日経VI」市況記事から確定値を抽出
    for n in news_list:
        if "日経VI" in n["title"]:
            try:
                art_txt = BeautifulSoup(safe_get(n["url"]).text, "html.parser").get_text(" ", strip=True)
                m_val = re.search(r"前日比\s*([+-▲△−]?\d+\.\d+)[^0-9]*?([0-9]+\.[0-9]+)と(?:上昇|低下|推移)", art_txt)
                if m_val:
                    diff_val = parse_float(m_val.group(1), 0.0)
                    vi_val = parse_float(m_val.group(2), None)
                    art_url = n["url"]
                m_hl = re.search(r"高値は\s*([0-9]+\.[0-9]+)[、,\s]+安値は\s*([0-9]+\.[0-9]+)", art_txt)
                if m_hl:
                    hi_val, lo_val = m_hl.group(1), m_hl.group(2)
                if vi_val:
                    break
            except Exception:
                pass
    # フォールバック: 株探トップの日経平均VI先物
    if vi_val is None:
        try:
            soup = BeautifulSoup(safe_get("https://kabutan.jp/").text, "html.parser")
            for tr in soup.select("table tr"):
                txt = tr.get_text(" ", strip=True)
                if "日経平均VI先物" in txt:
                    nums = re.findall(r"[+-]?\d+\.\d+", txt)
                    if len(nums) >= 2:
                        vi_val, diff_val = float(nums[0]), float(nums[1])
                        art_url = "https://kabutan.jp/"
                        break
        except Exception:
            pass
    if vi_val is None:
        return None
    series = append_rolling_series(prev.get("series"), vi_val, prev.get("endDate", ""), today_iso, decimals=2)
    if diff_val is None and len(series) >= 2:
        diff_val = round(vi_val - series[-2], 2)
    badge = {"text": "不安心理が強い (30以上)", "tone": "amber"} if vi_val >= 30 else ({"text": "楽観 (20未満)", "tone": "blue"} if vi_val < 20 else {"text": "通常レンジ (20〜30)", "tone": "gray"})
    details = [f"高値 {hi_val}・安値 {lo_val}" if (hi_val and lo_val) else "日経平均ボラティリティ・インデックス"]
    return {
        "id": "vi", "asOf": datetime.datetime.now(JST).strftime("%m/%d %H:%M"), "endDate": today_iso,
        "mainValue": f"{vi_val:.2f}", "badge": badge,
        "diffText": f"前日比 {diff_val:+.2f}" if diff_val is not None else "",
        "diffTone": "up" if (diff_val or 0) >= 0 else "down",
        "details": details, "series": series,
        "url": art_url or "https://nikkei225jp.com/data/vix.php",
    }


# 4) 空売り比率の自動取得（JPX公式集計ページ＆フォールバック）
def fetch_short_ratio(today_iso: str, prev_json: dict):
    prev = get_prev_indicator(prev_json, "short")
    ratio_val, with_rule, without_rule, as_of = None, None, None, None
    try:
        soup = BeautifulSoup(safe_get("https://nikkei225jp.com/data/karauri.php").text, "html.parser")
        for tr in soup.select("table tr"):
            tds = [c.get_text(" ", strip=True) for c in tr.select("td")]
            if len(tds) >= 5 and re.match(r"^\d{4}[\/\-]\d{1,2}[\/\-]\d{1,2}$", tds[0]):
                cand = parse_float(tds[-1], 0.0)
                if 15.0 <= cand <= 70.0:
                    as_of, ratio_val = tds[0], cand
                    break
    except Exception:
        pass
    # フォールバック: JPX公式 空売り集計ページから最新XLS/CSVリンクを探索
    if ratio_val is None and (openpyxl or xlrd):
        try:
            soup = BeautifulSoup(safe_get("https://www.jpx.co.jp/markets/statistics-equities/short-selling/index.html").text, "html.parser")
            a_xls = soup.select_one("a[href$='.xlsx'], a[href$='.xls']")
            if a_xls:
                href = a_xls["href"]
                xls_url = href if href.startswith("http") else f"https://www.jpx.co.jp{href}"
                content = safe_get(xls_url, timeout=20).content
                rows = []
                if xls_url.lower().endswith(".xlsx") and openpyxl:
                    ws = openpyxl.load_workbook(io.BytesIO(content), data_only=True).worksheets[0]
                    rows = [["" if c is None else str(c).strip() for c in r] for r in ws.iter_rows(values_only=True)]
                elif xlrd:
                    ws = xlrd.open_workbook(file_contents=content).sheet_by_index(0)
                    rows = [[str(ws.cell_value(r_i, c_i)).strip() for c_i in range(ws.ncols)] for r_i in range(ws.nrows)]
                for r in rows:
                    joined = " ".join(r)
                    if "合計" in joined or "Total" in joined:
                        pcts = [parse_float(c, 0.0) for c in r if re.search(r"\d+\.\d+", c)]
                        valid = [p for p in pcts if 15.0 <= p <= 70.0]
                        if valid:
                            ratio_val = valid[-1]
                            break
        except Exception:
            pass
    if ratio_val is None:
        return None
    series = append_rolling_series(prev.get("series"), ratio_val, prev.get("endDate", ""), today_iso, decimals=1)
    prev_val = series[-2] if len(series) >= 2 else ratio_val
    diff_pt = round(ratio_val - prev_val, 1)
    badge = {"text": "高水準 (45%以上)", "tone": "amber"} if ratio_val >= 45 else ({"text": "やや高め (40%以上)", "tone": "blue"} if ratio_val >= 40 else {"text": "通常 (40%未満)", "tone": "gray"})
    return {
        "id": "short", "asOf": as_of or datetime.datetime.now(JST).strftime("%m/%d 確定"), "endDate": today_iso,
        "mainValue": f"{ratio_val:.1f}", "badge": badge,
        "diffText": f"前日比 {diff_pt:+.1f}pt (前日 {prev_val:.1f}%)",
        "diffTone": "up" if diff_pt >= 0 else "down",
        "details": ["JPX東証 日次空売り集計"], "series": series,
    }


# 5) 日経平均 PER・PBR・EPS・配当利回りの自動取得（日経平均プロフィル公式）
def fetch_nikkei_per_pbr(nikkei_val: float, today_iso: str, prev_json: dict):
    prev = get_prev_indicator(prev_json, "per")
    per_rows, pbr_val, div_val = [], None, None
    try:
        soup = BeautifulSoup(safe_get("https://indexes.nikkei.co.jp/nkave/archives/data?list=per").text, "html.parser")
        for tr in soup.select("table tr"):
            tds = [c.get_text(" ", strip=True) for c in tr.select("td")]
            if len(tds) >= 2 and re.match(r"^\d{4}\.\d{2}\.\d{2}$", tds[0]):
                v = parse_float(tds[1], 0.0)
                if 5.0 < v < 60.0:
                    per_rows.append((tds[0], v))
    except Exception:
        pass
    try:
        soup = BeautifulSoup(safe_get("https://indexes.nikkei.co.jp/nkave/archives/data?list=pbr").text, "html.parser")
        for tr in soup.select("table tr"):
            tds = [c.get_text(" ", strip=True) for c in tr.select("td")]
            if len(tds) >= 2 and re.match(r"^\d{4}\.\d{2}\.\d{2}$", tds[0]):
                v = parse_float(tds[1], 0.0)
                if 0.5 < v < 5.0:
                    pbr_val = v
    except Exception:
        pass
    try:
        soup = BeautifulSoup(safe_get("https://indexes.nikkei.co.jp/nkave/archives/data?list=dividend").text, "html.parser")
        for tr in soup.select("table tr"):
            tds = [c.get_text(" ", strip=True) for c in tr.select("td")]
            if len(tds) >= 2 and re.match(r"^\d{4}\.\d{2}\.\d{2}$", tds[0]):
                v = parse_float(tds[1], 0.0)
                if 0.5 < v < 10.0:
                    div_val = v
    except Exception:
        pass
    if not per_rows:
        return None
    last_date_str, last_per = per_rows[-1]
    prev_per = per_rows[-2][1] if len(per_rows) >= 2 else last_per
    diff_per = round(last_per - prev_per, 2)
    end_iso = last_date_str.replace(".", "-")
    # 前回履歴と日経公式の当月テーブルをマージして60日分を維持
    prev_series = prev.get("series") or []
    month_vals = [v for _, v in per_rows]
    if len(prev_series) >= len(month_vals):
        series = (prev_series[:-len(month_vals)] + month_vals)[-60:]
    else:
        series = append_rolling_series(prev_series, last_per, prev.get("endDate", ""), end_iso, decimals=2)
    eps = int(round(nikkei_val / last_per)) if (nikkei_val and last_per) else 0
    ey = round(100.0 / last_per, 2) if last_per else 0.0
    d1 = f"EPS {eps:,}円" + (f"・PBR {pbr_val:.2f}倍" if pbr_val else "")
    d2 = (f"配当利回り {div_val:.2f}%・" if div_val else "") + f"益回り {ey:.2f}%"
    return {
        "id": "per", "asOf": f"{last_date_str[5:].replace('.', '/')} 確定", "endDate": end_iso,
        "mainValue": f"{last_per:.2f}",
        "diffText": f"前日比 {diff_per:+.2f}倍 (前日 {prev_per:.2f}倍)",
        "diffTone": "up" if diff_per >= 0 else "down",
        "details": [d1, d2], "series": series,
    }


# 6) 東証プライム 売買代金（概算/確定）の自動取得
def fetch_prime_turnover(news_list, today_iso: str, prev_json: dict):
    prev = get_prev_indicator(prev_json, "turnover")
    trillion_val, detail_str, art_url = None, None, None
    for n in news_list:
        if re.search(r"(?:日経平均.*大引け|東京株式.*大引け)", n["title"]):
            try:
                art_txt = BeautifulSoup(safe_get(n["url"]).text, "html.parser").get_text(" ", strip=True)
                m_val = re.search(r"売買代金(?:概算)?[は\s：:]*(\d+)兆(\d{1,4})億円", art_txt)
                m_vol = re.search(r"売買高(?:概算)?[は\s：:]*(\d+)億(\d{1,4})万株", art_txt)
                if m_val:
                    trillion_val = round(int(m_val.group(1)) + int(m_val.group(2)) / 10000.0, 2)
                    vol_txt = f"・出来高 {int(m_vol.group(1)) + int(m_vol.group(2))/10000.0:.2f}億株" if m_vol else ""
                    detail_str = f"売買代金 {m_val.group(1)}兆{int(m_val.group(2)):,}億円{vol_txt}"
                    art_url = n["url"]
                    break
            except Exception:
                pass
    if trillion_val is None:
        return None
    series = append_rolling_series(prev.get("series"), trillion_val, prev.get("endDate", ""), today_iso, decimals=2)
    prev_val = series[-2] if len(series) >= 2 else trillion_val
    pct_chg = ((trillion_val - prev_val) / prev_val * 100.0) if prev_val else 0.0
    badge = {"text": "活況 (5兆円超)", "tone": "red"} if trillion_val >= 5.0 else {"text": "通常水準", "tone": "gray"}
    return {
        "id": "turnover", "asOf": datetime.datetime.now(JST).strftime("%m/%d 大引け"), "endDate": today_iso,
        "mainValue": f"{trillion_val:.2f}", "badge": badge,
        "diffText": f"前日比 {pct_chg:+.1f}% (前日 {prev_val:.2f}兆円)",
        "diffTone": "up" if pct_chg >= 0 else "down",
        "details": [detail_str or "東証プライム売買代金"], "series": series,
        "url": art_url or "https://kabutan.jp/news/marketnews/?category=1",
    }


def fetch_touraku(news_list, today_iso: str, prev_json: dict):
    prev = get_prev_indicator(prev_json, "touraku")
    try:
        soup = BeautifulSoup(safe_get("https://nikkei225jp.com/data/touraku.php").text, "html.parser")
        for tr in soup.select("table tr"):
            tds = [c.get_text(" ", strip=True) for c in tr.select("td")]
            if len(tds) >= 10 and re.match(r"^\d{4}[\/\-]\d{1,2}[\/\-]\d{1,2}$", tds[0]):
                r6 = parse_float(tds[9])
                series = append_rolling_series(prev.get("series"), r6, prev.get("endDate", ""), today_iso, decimals=2)
                prev6 = series[-2] if len(series) >= 2 else r6
                d6 = round(r6 - prev6, 2)
                return {
                    "id": "touraku", "asOf": tds[0], "endDate": today_iso,
                    "mainValue": f"{r6:.2f}",
                    "badge": {"text": "過熱気味 (120以上)", "tone": "red"} if r6 >= 120 else ({"text": "売られすぎ (80未満)", "tone": "blue"} if r6 < 80 else {"text": "中立圏", "tone": "gray"}),
                    "diffText": f"前日比 {d6:+.2f} (前日 {prev6:.2f})",
                    "diffTone": "up" if d6 >= 0 else "down",
                    "details": [f"25日 {parse_float(tds[6]):.2f}・15日 {parse_float(tds[7]):.2f}・10日 {parse_float(tds[8]):.2f}", f"値上がり {int(parse_float(tds[4]))}・値下がり {int(parse_float(tds[5]))} (東P)"],
                    "series": series,
                }
    except Exception:
        pass
    # フォールバック: 株探「相場の体温計 (25日平均)」と「業種騰落ランキング」から値上がり/値下がり銘柄数を取得
    r25_val, adv_val, dec_val = None, None, None
    for n in news_list:
        if "騰落レシオ推移" in n["title"] and r25_val is None:
            try:
                art_txt = BeautifulSoup(safe_get(n["url"]).text, "html.parser").get_text(" ", strip=True)
                m = re.search(r"\d{1,2}日\([月火水木金]\)\s*(\d{2,3}\.\d{2})", art_txt)
                if m:
                    r25_val = float(m.group(1))
            except Exception:
                pass
        if "【業種】騰落ランキング" in n["title"] and adv_val is None:
            try:
                art_txt = BeautifulSoup(safe_get(n["url"]).text, "html.parser").get_text(" ", strip=True)
                m = re.search(r"値上がり[：:]\s*(\d+)\s*銘柄\s*値下がり[：:]\s*(\d+)\s*銘柄", art_txt)
                if m:
                    adv_val, dec_val = int(m.group(1)), int(m.group(2))
            except Exception:
                pass
    if r25_val or adv_val:
        val = r25_val or (round(adv_val / max(1, dec_val) * 100.0, 2))
        series = append_rolling_series(prev.get("series"), val, prev.get("endDate", ""), today_iso, decimals=2)
        return {
            "id": "touraku", "asOf": datetime.datetime.now(JST).strftime("%m/%d 確定"), "endDate": today_iso,
            "mainValue": f"{val:.2f}",
            "details": [f"25日騰落レシオ {r25_val:.2f}" if r25_val else "東証プライム騰落", f"値上がり {adv_val}・値下がり {dec_val} (東P)" if adv_val else ""],
            "series": series,
        }
    return None


def fetch_investor_flow(prev_json: dict):
    prev_flow = prev_json.get("investorFlow") or {}
    if not (openpyxl or xlrd):
        return prev_flow or None
    try:
        soup = BeautifulSoup(safe_get("https://www.jpx.co.jp/markets/statistics-equities/investor-type/").text, "html.parser")
        for tr in soup.select("table tr"):
            a_xls = tr.select_one("a[href$='.xlsx'], a[href$='.xls']")
            if not a_xls:
                continue
            txt = tr.get_text(" ", strip=True)
            dm = re.search(r"(\d{1,2})月(\d{1,2})日\s*[～〜\-]\s*(?:(\d{1,2})月)?(\d{1,2})日", txt)
            week_md = f"{int(dm.group(3) or dm.group(1))}/{int(dm.group(4))}" if dm else None
            href = a_xls["href"]
            xls_url = href if href.startswith("http") else f"https://www.jpx.co.jp{href}"
            content = safe_get(xls_url, timeout=20).content
            rows = []
            if xls_url.lower().endswith(".xlsx") and openpyxl:
                wb = openpyxl.load_workbook(io.BytesIO(content), data_only=True)
                ws = wb.worksheets[0]
                for row in ws.iter_rows(values_only=True):
                    rows.append(["" if c is None else str(c).strip() for c in row])
            elif xlrd:
                wb = xlrd.open_workbook(file_contents=content)
                ws = wb.sheet_by_index(0)
                for r_i in range(ws.nrows):
                    rows.append([str(ws.cell_value(r_i, c_i)).strip() for c_i in range(ws.ncols)])
            targets = {
                "海外投資家": re.compile(r"海外投資家|Foreigners"),
                "個人": re.compile(r"^個人$|個人合計|Individuals"),
                "信託銀行": re.compile(r"信託銀行|Trust\s*Banks"),
                "事業法人": re.compile(r"事業法人|Business\s*Cos"),
                "投資信託": re.compile(r"投資信託|Investment\s*Trusts"),
                "証券自己": re.compile(r"自己計|証券自己|Proprietary"),
            }
            in_val, extracted = False, {}
            for r in rows:
                if re.search(r"金額|Trading\s*Value", " ".join(r)):
                    in_val = True
                if not in_val:
                    continue
                for label, pat in targets.items():
                    if label not in extracted and any(pat.search(c) for c in r[:4]):
                        nums = [parse_float(c, None) for c in r[2:] if re.match(r"^[+-▲△−]?[\d,]+(?:\.\d+)?$", c)]
                        nums = [n for n in nums if n is not None]
                        if nums:
                            raw = nums[-1]
                            extracted[label] = int(round(raw / 100000.0)) if abs(raw) > 100000 else int(round(raw))
            if len(extracted) >= 4:
                prev_map = {s["name"]: s for s in prev_flow.get("sectors", [])}
                new_sectors = []
                for name in ["海外投資家", "個人", "信託銀行", "事業法人", "投資信託", "証券自己"]:
                    old = prev_map.get(name, {"name": name, "val": 0, "history": []})
                    val = extracted.get(name, old.get("val", 0))
                    hist = list(old.get("history", []))
                    if week_md:
                        if hist and hist[0].get("date") == week_md:
                            hist[0] = {"date": week_md, "val": val}
                        else:
                            hist.insert(0, {"date": week_md, "val": val})
                    new_sectors.append({"name": name, "val": val, "history": hist[:4]})
                return {
                    "asOf": f"{week_md}時点・週次" if week_md else "最新週次",
                    "foreign4wTotal": sum(h["val"] for h in new_sectors[0]["history"][:4]),
                    "note": "※通常は毎週木曜（祝日がある週は金曜）15:45に前週分を公表",
                    "latestFlashText": "JPX公式 投資部門別売買状況（週次）»",
                    "latestFlashUrl": "https://www.jpx.co.jp/markets/statistics-equities/investor-type/",
                    "sectors": new_sectors,
                }
            break
    except Exception:
        pass
    return prev_flow or None


def main():
    now = datetime.datetime.now(JST)
    today_iso = now.strftime("%Y-%m-%d")
    today_md = f"{now.month}/{now.day}"
    w = ["月", "火", "水", "木", "金", "土", "日"][now.weekday()]
    prev_json = load_previous_json()

    n225_y = fetch_yahoo_chart("^N225", "1y")
    indices = [x for x in [
        fetch_kabutan_index("0000", "日経平均", "^N225"),
        fetch_kabutan_index("0010", "TOPIX", "1306.T"),
        fetch_kabutan_index("0012", "グロース250", "2516.T"),
        fetch_kabutan_index("0950", "ドル円", "USDJPY=X"),
    ] if x]
    nikkei_val = indices[0].get("rawValue") if indices else (n225_y["last"] if n225_y else None)

    news = fetch_kabutan_news(now)
    discs = fetch_kabutan_disclosures()
    holdings = fetch_large_holdings(now)
    earnings = fetch_earnings_schedule(now)
    sectors_up, sectors_down = fetch_tse33_sectors()
    highs, h_cnt = fetch_kabutan_warning_stocks("https://kabutan.jp/warning/?mode=3_3&market=1", limit=60, max_pages=4, enrich_meta=True)
    lows, l_cnt = fetch_kabutan_warning_stocks("https://kabutan.jp/warning/?mode=3_4&market=1", limit=60, max_pages=4, enrich_meta=True)
    movers_up, _ = fetch_kabutan_warning_stocks("https://kabutan.jp/warning/?mode=2_1&market=1", limit=10, max_pages=1, enrich_meta=True)
    movers_dn, _ = fetch_kabutan_warning_stocks("https://kabutan.jp/warning/?mode=2_2&market=1", limit=10, max_pages=1, enrich_meta=True)
    for mv in (movers_up[:5] + movers_dn[:5]):
        mv["newsItems"] = fetch_stock_recent_news(mv["code"], today_md, limit=2)
    turnover_top20, _ = fetch_kabutan_warning_stocks("https://kabutan.jp/warning/trading_value_ranking?market=1", limit=20, max_pages=2, enrich_meta=True)
    investor_flow = fetch_investor_flow(prev_json)

    # トピック（自社株買い / M&A・TOB・提携）を開示＆ニュース双方から自動統合
    bb_map, ma_map = {}, {}
    for d in discs:
        target = bb_map if d["tag"] == "自社株買い" else (ma_map if d["tag"] == "M&A・TOB" else None)
        if target is None:
            continue
        meta = fetch_stock_meta(d["code"])
        entry = target.setdefault(d["code"], {
            "code": d["code"], "name": d["name"], "market": meta.get("market", d["market"]),
            "capOku": meta.get("capOku", d["capOku"]), "pct": meta.get("pct", 0.0), "items": [],
        })
        entry["items"].append({"source": "開示", "time": f"今日 {d['time']}", "tag": "自社株買い" if target is bb_map else "M&A・提携", "title": d["title"], "url": d["url"]})
    for n in news:
        if not n.get("codes"):
            continue
        code = n["codes"][0]
        is_bb = bool(re.search(r"自社株買い|自己株式取得|自社株を消却", n["title"]))
        is_ma = bool(re.search(r"買収|TOB|公開買付|子会社化|資本業務提携|業務提携|出資", n["title"]))
        target = bb_map if is_bb else (ma_map if is_ma else None)
        if target is None:
            continue
        meta = fetch_stock_meta(code)
        entry = target.setdefault(code, {
            "code": code, "name": n["title"].split("---")[0].split("が")[0][:10],
            "market": meta.get("market", "P"), "capOku": meta.get("capOku", 0) or 10000, "pct": meta.get("pct", 0.0), "items": [],
        })
        if len(entry["items"]) < 3:
            entry["items"].append({"source": "株探", "time": f"今日 {n['time']}", "tag": "自社株買い" if is_bb else "M&A・提携", "title": n["title"], "url": n["url"]})
    buybacks = sorted(bb_map.values(), key=lambda x: x["capOku"], reverse=True)[:8]
    ma_items = sorted(ma_map.values(), key=lambda x: x["capOku"], reverse=True)[:8]

    # 地合い9指標すべてを更新（前回履歴を引き継ぎつつ追記）
    sent_updates = []
    for ind in [
        fetch_touraku(news, today_iso, prev_json),
        fetch_nikkei_vi(news, today_iso, prev_json),
        fetch_short_ratio(today_iso, prev_json),
        fetch_nikkei_per_pbr(nikkei_val, today_iso, prev_json),
        fetch_prime_turnover(news, today_iso, prev_json),
    ]:
        if ind:
            sent_updates.append(ind)

    # 新高値・新安値銘柄数カード
    if h_cnt or l_cnt:
        prev_hl = get_prev_indicator(prev_json, "hlcount")
        diff_hl = h_cnt - l_cnt
        hl_series = append_rolling_series(prev_hl.get("series"), diff_hl, prev_hl.get("endDate", ""), today_iso, decimals=0)
        sent_updates.append({
            "id": "hlcount", "asOf": now.strftime("%m/%d %H:%M"), "endDate": today_iso,
            "customMainHtml": f'<span class="text-market-up">{h_cnt}</span><span class="text-xs font-normal text-slate-500 ml-0.5 mr-2">銘柄</span><span class="text-market-down">{l_cnt}</span><span class="text-xs font-normal text-slate-500 ml-0.5">銘柄</span>',
            "diffText": f"差し引き {diff_hl:+d}", "diffTone": "up" if diff_hl >= 0 else "down",
            "series": hl_series,
        })

    if n225_y:
        ma25_s, rsi_s = compute_technicals(n225_y["closes"])
        if ma25_s and len(ma25_s) >= 2:
            cur, prv = ma25_s[-1], ma25_s[-2]
            sent_updates.append({
                "id": "ma25", "asOf": now.strftime("%m/%d %H:%M"), "endDate": today_iso,
                "mainValue": f"{cur:.2f}", "valueColor": "up" if cur >= 0 else "down",
                "badge": {"text": "過熱 (+5%以上)", "tone": "red"} if cur >= 5 else ({"text": "売られすぎ気味 (-5%以下)", "tone": "blue"} if cur <= -5 else {"text": "中立圏", "tone": "gray"}),
                "diffText": f"前日比 {cur - prv:+.2f}pt (前日 {prv:.2f}%)", "diffTone": "up" if (cur - prv) >= 0 else "down",
                "details": [f"日経平均 {nikkei_val:,.2f}" if nikkei_val else "日経平均"],
                "series": ma25_s,
            })
        if rsi_s and len(rsi_s) >= 2:
            cur, prv = rsi_s[-1], rsi_s[-2]
            sent_updates.append({
                "id": "rsi", "asOf": now.strftime("%m/%d %H:%M"), "endDate": today_iso,
                "mainValue": f"{cur:.1f}",
                "badge": {"text": "買われすぎ (70以上)", "tone": "red"} if cur >= 70 else ({"text": "売られすぎ (30以下)", "tone": "blue"} if cur <= 30 else {"text": "中立", "tone": "gray"}),
                "diffText": f"前日比 {cur - prv:+.1f} (前日 {prv:.1f})", "diffTone": "up" if (cur - prv) >= 0 else "down",
                "series": rsi_s,
            })

    if len(indices) >= 2 and indices[0].get("rawValue") and indices[1].get("rawValue"):
        nt_val = indices[0]["rawValue"] / indices[1]["rawValue"]
        prev_nt = parse_float(get_prev_indicator(prev_json, "nt").get("mainValue"), nt_val)
        d_nt = round(nt_val - prev_nt, 2)
        sent_updates.append({
            "id": "nt", "asOf": now.strftime("%m/%d %H:%M"), "endDate": today_iso,
            "mainValue": f"{nt_val:.2f}",
            "diffText": f"前日比 {d_nt:+.2f} (前回 {prev_nt:.2f}倍)", "diffTone": "up" if d_nt >= 0 else "down",
        })

    payload = {
        "patchVersion": 13,
        "dateLabel": f"{now.year}年{now.month}月{now.day}日({w}) の相場",
        "fetchedAt": now.strftime("%H:%M"),
        "sourceType": "json",
        "sourceLabel": f"GitHub Actions全自動更新 ({now.strftime('%m/%d %H:%M')})",
        "indices": [{k: v for k, v in idx.items() if k != "rawValue"} for idx in indices],
        "headlineNews": {"title": news[0]["title"], "url": news[0]["url"]} if news else prev_json.get("headlineNews"),
        "marketBriefs": [{"time": n["time"], "title": n["title"], "url": n["url"]} for n in news[:5]],
        "earningsSchedule": earnings if earnings.get("items") else prev_json.get("earningsSchedule"),
        "sectorsUp": sectors_up if (len(sectors_up) + len(sectors_down)) >= 20 else prev_json.get("sectorsUp", []),
        "sectorsDown": sectors_down if (len(sectors_up) + len(sectors_down)) >= 20 else prev_json.get("sectorsDown", []),
        "sentimentIndicators": sent_updates,
        "topics": {"buybacks": buybacks, "ma": ma_items} if (buybacks or ma_items) else prev_json.get("topics"),
        "movers": (movers_up + movers_dn) if (movers_up or movers_dn) else prev_json.get("movers"),
        "newHighTotalCount": h_cnt,
        "newLowTotalCount": l_cnt,
        "newHighs": highs,
        "newLows": lows,
        "turnoverRanking": turnover_top20,
        "disclosures": discs if discs else prev_json.get("disclosures"),
        "largeHoldings": holdings if holdings else prev_json.get("largeHoldings"),
        "investorFlow": investor_flow,
        "allNews": news,
    }
    with open(OUTPUT_PATH, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    main()
