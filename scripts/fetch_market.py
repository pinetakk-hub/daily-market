#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
日本株マーケットダッシュボード 日次データ自動取得スクリプト (v30)
Yahoo Finance API (v8) ＋ Yahoo!ファイナンス日本 (finance.yahoo.co.jp) から
主要4指数（TOPIX補完対応）・東証33業種・騰落銘柄数・東証プライム各種ランキング(market=tokyo1)・
年初来高値/安値の前日比％補完・アクティビスト大量保有速報・相場ニュース・月次速報を安定取得する完成版。
"""

import json
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta
from pathlib import Path

import requests
from bs4 import BeautifulSoup

JST = timezone(timedelta(hours=9))
WEEKDAYS_JA = ["月", "火", "水", "木", "金", "土", "日"]

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "ja,en-US;q=0.9,en;q=0.8",
    "Connection": "keep-alive",
}

SESSION = requests.Session()
SESSION.headers.update(HEADERS)
DIAGNOSTICS = []


def log_diag(msg: str):
    print(msg, flush=True)
    DIAGNOSTICS.append(msg)


def safe_get(url: str, sleep_sec: float = 0.4, timeout: int = 12, retries: int = 1, extra_headers=None):
    last_err = None
    for attempt in range(retries + 1):
        if sleep_sec > 0:
            time.sleep(sleep_sec * (attempt + 1))
        try:
            res = SESSION.get(url, timeout=timeout, headers=extra_headers)
            if res.status_code in (429, 500, 502, 503, 504) and attempt < retries:
                time.sleep(1.5)
                continue
            res.raise_for_status()
            if "json" not in (res.headers.get("Content-Type") or "").lower():
                res.encoding = res.apparent_encoding or "utf-8"
            return res
        except Exception as e:
            last_err = e
            if attempt < retries:
                time.sleep(1.0)
    raise last_err


def normalize_symbols(text: str) -> str:
    if not text:
        return ""
    return (
        str(text)
        .replace("＋", "+")
        .replace("－", "-")
        .replace("−", "-")
        .replace("―", "-")
        .replace("％", "%")
        .replace("／", "/")
        .replace("：", ":")
    )


def parse_float(text: str, default: float = 0.0) -> float:
    if not text:
        return default
    cleaned = normalize_symbols(text).replace(",", "")
    m = re.search(r"[+-]?\d+(?:\.\d+)?", cleaned)
    return float(m.group(0)) if m else default


def format_price_str(val) -> str:
    if val is None:
        return ""
    cleaned = str(val).strip().replace(",", "")
    if not re.match(r"^\d+(?:\.\d+)?$", cleaned):
        return ""
    num = float(cleaned)
    if num <= 0:
        return ""
    if "." in cleaned and not cleaned.endswith(".00"):
        i_part, d_part = cleaned.split(".", 1)
        return f"{int(i_part):,}.{d_part}"
    return f"{int(round(num)):,}"


def extract_preloaded_state(html: str):
    """Yahoo!ファイナンス日本の window.__PRELOADED_STATE__ JSON を安全に抽出"""
    soup = BeautifulSoup(html, "html.parser")
    for sc in soup.find_all("script"):
        txt = sc.string or sc.get_text() or ""
        if "__PRELOADED_STATE__" not in txt:
            continue
        m = re.search(r"window\.__PRELOADED_STATE__\s*=\s*(\{.*\})", txt, re.S)
        if m:
            raw = m.group(1).strip().rstrip(";")
            try:
                return json.loads(raw)
            except Exception:
                end_idx = raw.rfind("}")
                while end_idx > 0:
                    try:
                        return json.loads(raw[: end_idx + 1])
                    except Exception:
                        end_idx = raw.rfind("}", 0, end_idx)
    return None


def fetch_yahoo_api_index(symbol: str, code: str, name: str):
    """Yahoo Finance Chart API (v8) から指数・為替を取得"""
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?interval=15m&range=1d"
    try:
        res = safe_get(
            url,
            sleep_sec=0.2,
            timeout=12,
            retries=1,
            extra_headers={"Accept": "application/json", "Referer": "https://finance.yahoo.com/"},
        )
        data = res.json()
        result = (data.get("chart", {}).get("result") or [None])[0]
        if not result:
            return None
        meta = result.get("meta") or {}
        price = meta.get("regularMarketPrice")
        prev = meta.get("chartPreviousClose") or meta.get("previousClose")
        if price is None or prev is None or float(prev) <= 0:
            return None
        price_f = float(price)
        prev_f = float(prev)
        chg_f = price_f - prev_f
        pct_f = round((chg_f / prev_f) * 100.0, 2)

        closes = (((result.get("indicators") or {}).get("quote") or [{}])[0].get("close")) or []
        valid_closes = [round(float(x), 2) for x in closes if x is not None]
        if len(valid_closes) > 12:
            step = max(1, len(valid_closes) // 12)
            series = valid_closes[::step][:12]
            if series[-1] != round(price_f, 2):
                series.append(round(price_f, 2))
        else:
            series = valid_closes

        item = {
            "code": code,
            "name": name,
            "value": f"{price_f:,.2f}",
            "change": f"{chg_f:+,.2f}",
            "pct": pct_f,
        }
        if len(series) >= 2:
            item["series"] = series
        log_diag(f"OK YahooAPI[{name}]: {item['value']} ({item['change']} / {item['pct']:+.2f}%)")
        return item
    except Exception as e:
        log_diag(f"WARN YahooAPI[{name}]({symbol}) 失敗: {e}")
        return None


def fetch_yahoo_jp_quote(yf_code: str, code: str, name: str):
    """Yahoo!ファイナンス日本の指数/銘柄ページから現在値・前日比・前日比％を取得"""
    url = f"https://finance.yahoo.co.jp/quote/{yf_code}"
    try:
        html = safe_get(url, sleep_sec=0.4, timeout=12).text
        soup = BeautifulSoup(html, "html.parser")
        txt = normalize_symbols(soup.get_text(" ", strip=True))
        price_val, chg_val, pct_val = None, None, None

        patterns = [
            rf"{re.escape(yf_code)}[^0-9]{{0,40}}([\d,]+\.\d+)[^0-9+-]{{0,20}}([+-][\d,]+\.\d+)[^0-9+-]{{0,15}}\(?([+-]?\d+\.\d+)\%\)?",
            r"国内指数[^0-9]{0,20}([\d,]+\.\d+)[^0-9+-]{0,20}([+-][\d,]+\.\d+)[^0-9+-]{0,15}\(?([+-]?\d+\.\d+)\%\)?",
            r"([\d,]+\.\d+)\s*([+-][\d,]+\.\d+)\s*\(?([+-]?\d+\.\d+)\%\)?",
        ]
        for pat in patterns:
            m = re.search(pat, txt)
            if m:
                p = parse_float(m.group(1), 0.0)
                if p > 10:
                    price_val = p
                    chg_val = parse_float(m.group(2), 0.0)
                    pct_val = parse_float(m.group(3), 0.0)
                    break

        if price_val is None:
            state = extract_preloaded_state(html)
            if isinstance(state, dict):
                def walk(obj):
                    nonlocal price_val, chg_val, pct_val
                    if isinstance(obj, dict):
                        if price_val is None and "price" in obj and ("priceChange" in obj or "priceChangeRate" in obj):
                            p = parse_float(str(obj.get("price", "")), 0.0)
                            if p > 0:
                                price_val = p
                                chg_val = parse_float(str(obj.get("priceChange", "0")), 0.0)
                                pct_val = parse_float(str(obj.get("priceChangeRate", "0")), 0.0)
                                return
                        for v in obj.values():
                            walk(v)
                    elif isinstance(obj, list):
                        for v in obj:
                            walk(v)
                walk(state)

        if price_val and price_val > 0:
            if (chg_val is None or chg_val == 0.0) and (pct_val is None or pct_val == 0.0):
                m_prev = re.search(r"前日終値\s*([\d,]+\.\d+)", txt)
                if m_prev:
                    prev_v = parse_float(m_prev.group(1), 0.0)
                    if prev_v > 0:
                        chg_val = price_val - prev_v
                        pct_val = round((chg_val / prev_v) * 100.0, 2)
            elif (pct_val is None or (pct_val == 0.0 and chg_val)) and (price_val - (chg_val or 0.0)) > 0:
                pct_val = round(((chg_val or 0.0) / (price_val - (chg_val or 0.0))) * 100.0, 2)

            item = {
                "code": code,
                "name": name,
                "value": f"{price_val:,.2f}",
                "change": f"{(chg_val or 0.0):+,.2f}",
                "pct": round(float(pct_val or 0.0), 2),
            }
            log_diag(f"OK YahooJP[{name}]: {item['value']} ({item['change']} / {item['pct']:+.2f}%)")
            return item
        log_diag(f"WARN YahooJP[{name}]({yf_code}): 価格抽出できず")
    except Exception as e:
        log_diag(f"WARN YahooJP[{name}]({yf_code}) 失敗: {e}")
    return None


def fetch_yahoo_jp_ranking(ranking_type: str, label: str, limit: int = 50, max_pages: int = 2):
    """Yahoo!ファイナンス日本の東証プライムランキング (market=tokyo1) から銘柄リストを取得"""
    stocks, seen, total_count = [], set(), 0
    is_turnover = "tradingValue" in ranking_type

    for page in range(1, max_pages + 1):
        url = f"https://finance.yahoo.co.jp/stocks/ranking/{ranking_type}?market=tokyo1&page={page}"
        try:
            html = safe_get(url, sleep_sec=0.45, timeout=12).text
        except Exception as e:
            log_diag(f"WARN YahooJP[{label}] p{page} 失敗: {e}")
            break

        state = extract_preloaded_state(html)
        added = 0
        if isinstance(state, dict):
            def find_ranking_items(obj):
                nonlocal total_count
                found = []
                if isinstance(obj, dict):
                    for k in ("totalCount", "total", "totalNumber"):
                        if isinstance(obj.get(k), int) and obj[k] > total_count:
                            total_count = obj[k]
                    if "code" in obj and ("name" in obj or "stockName" in obj) and ("price" in obj or "closePrice" in obj):
                        found.append(obj)
                    for v in obj.values():
                        found.extend(find_ranking_items(v))
                elif isinstance(obj, list):
                    for v in obj:
                        found.extend(find_ranking_items(v))
                return found

            for it in find_ranking_items(state):
                code = str(it.get("code") or "").replace(".T", "").strip()
                if not re.match(r"^[0-9A-Z]{4}$", code) or code in seen:
                    continue
                name = str(it.get("name") or it.get("stockName") or "").strip()
                price_str = format_price_str(it.get("price") or it.get("closePrice"))
                if not name or not price_str:
                    continue
                pct_raw = it.get("priceChangeRate")
                if pct_raw is None:
                    pct_raw = it.get("changeRate") or it.get("percentChange") or 0
                pct_val = parse_float(str(pct_raw), 0.0)
                tv_oku = 0
                if is_turnover:
                    tv_raw = parse_float(str(it.get("tradingValue") or it.get("value") or 0), 0.0)
                    if tv_raw >= 1e8:
                        tv_oku = int(round(tv_raw / 1e8))
                    elif tv_raw >= 1e5:
                        tv_oku = int(round(tv_raw / 1e5))
                seen.add(code)
                stocks.append({
                    "code": code,
                    "name": name.replace("(株)", "").strip(),
                    "market": "P",
                    "sector": "東証プライム",
                    "price": price_str,
                    "pct": round(pct_val, 2),
                    "turnoverOku": tv_oku,
                })
                added += 1
                if len(stocks) >= limit:
                    log_diag(f"OK YahooJP[{label}]: {len(stocks)}件 (全{max(total_count, len(stocks))}件)")
                    return stocks, max(total_count, len(stocks))

        if added == 0:
            soup = BeautifulSoup(html, "html.parser")
            body_txt = normalize_symbols(soup.get_text(" ", strip=True))
            if page == 1 and total_count == 0:
                m_tot = re.search(r"全\s*([\d,]+)\s*件|([\d,]+)\s*件中", body_txt)
                if m_tot:
                    total_count = int((m_tot.group(1) or m_tot.group(2)).replace(",", ""))
            for tr in soup.select("table tr"):
                a = tr.select_one("a[href*='/quote/']")
                if not a:
                    continue
                cm = re.search(r"/quote/([0-9A-Z]{4})", a.get("href", ""))
                if not cm:
                    continue
                code = cm.group(1)
                if code in seen:
                    continue
                row_txt = normalize_symbols(tr.get_text(" ", strip=True))
                name = a.get_text(" ", strip=True).replace("(株)", "").strip()
                pct_m = re.search(r"([+-]?\d+(?:\.\d+)?)\s*%", row_txt)
                pct_val = float(pct_m.group(1)) if pct_m else 0.0
                price_str = ""
                for td in tr.select("td"):
                    t = normalize_symbols(td.get_text(" ", strip=True))
                    if "%" in t or code in t or not re.search(r"\d", t):
                        continue
                    cand = re.search(r"^([\d,]+(?:\.\d+)?)$", t)
                    if cand:
                        price_str = format_price_str(cand.group(1))
                        if price_str:
                            break
                if not price_str:
                    continue
                seen.add(code)
                stocks.append({
                    "code": code,
                    "name": name,
                    "market": "P",
                    "sector": "東証プライム",
                    "price": price_str,
                    "pct": round(pct_val, 2),
                    "turnoverOku": 0,
                })
                added += 1
                if len(stocks) >= limit:
                    log_diag(f"OK YahooJP-HTML[{label}]: {len(stocks)}件 (全{max(total_count, len(stocks))}件)")
                    return stocks, max(total_count, len(stocks))

        if added == 0:
            break

    log_diag(f"OK YahooJP[{label}]: {len(stocks)}件 (全{max(total_count, len(stocks))}件)")
    return stocks, max(total_count, len(stocks))


def enrich_change_pct(items, label: str = ""):
    """年初来高値・安値リストの pct(0.0) を Yahoo Finance API で並列補完する"""
    if not items:
        return items

    def fetch_one(item):
        if item.get("pct") not in (None, 0, 0.0):
            return item
        code = str(item.get("code", "")).strip()
        if not code:
            return item
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{code}.T?range=2d&interval=1d"
        try:
            r = requests.get(
                url,
                headers={"User-Agent": HEADERS["User-Agent"], "Accept": "application/json"},
                timeout=6,
            )
            if r.status_code == 200:
                res_list = r.json().get("chart", {}).get("result") or []
                if res_list:
                    meta = res_list[0].get("meta") or {}
                    price = meta.get("regularMarketPrice")
                    prev = meta.get("chartPreviousClose") or meta.get("previousClose")
                    if price is not None and prev is not None and float(prev) > 0:
                        item["pct"] = round((float(price) - float(prev)) / float(prev) * 100.0, 2)
        except Exception:
            pass
        return item

    with ThreadPoolExecutor(max_workers=8) as ex:
        enriched = list(ex.map(fetch_one, items))

    filled = sum(1 for x in enriched if x.get("pct") not in (None, 0, 0.0))
    log_diag(f"OK 騰落率補完[{label}]: {filled}/{len(enriched)}件")
    return enriched


ACTIVIST_KEYWORDS = [
    "旧村上", "村上ファンド", "シティインデックス", "南青山", "レノ",
    "エフィッシモ", "オアシス", "ダルトン", "ストラテジックキャピタル",
    "3Dインベストメント", "シルチェスター", "バリューアクト", "エリオット",
    "ファラロン", "ひびき・パース", "アクティビスト", "物言う株主",
    "大量保有", "変更報告書", "5％超", "5%超", "買い増し"
]


def fetch_activist_holdings():
    """Yahoo!ファイナンスニュースからアクティビスト大量保有・買い増し記事を抽出"""
    urls = [
        "https://finance.yahoo.co.jp/news/bus_all",
        "https://finance.yahoo.co.jp/news/stocks",
        "https://finance.yahoo.co.jp/news/market",
    ]
    results = []
    seen = set()
    for url in urls:
        try:
            html = safe_get(url, sleep_sec=0.3, timeout=10).text
            soup = BeautifulSoup(html, "html.parser")
            for a in soup.select("a[href*='/news/detail/']"):
                title = normalize_symbols(a.get_text(" ", strip=True))
                href = a.get("href", "").strip()
                if not title or len(title) < 8:
                    continue
                full_url = href if href.startswith("http") else f"https://finance.yahoo.co.jp{href}"
                if full_url in seen:
                    continue
                if any(k in title for k in ACTIVIST_KEYWORDS):
                    if any(w in title for w in ("保有", "買い増し", "買増", "%", "取得", "提案", "報告")):
                        seen.add(full_url)
                        parent_txt = a.parent.get_text(" ", strip=True) if a.parent else ""
                        tm = re.search(r"(\d{1,2}/\d{1,2}\s+\d{1,2}:\d{2}|\d{1,2}:\d{2})", parent_txt)
                        results.append({
                            "time": tm.group(1) if tm else "",
                            "title": title,
                            "url": full_url,
                            "source": "Yahoo!ファイナンス",
                        })
        except Exception as e:
            log_diag(f"WARN アクティビスト取得({url}) 失敗: {e}")
    log_diag(f"OK アクティビスト大量保有: {len(results)}件")
    return results[:15]


SECTOR_ALIASES = [
    ("水産・農林業", ["水産・農林業"]),
    ("鉱業", ["鉱業"]),
    ("建設業", ["建設業"]),
    ("食料品", ["食料品"]),
    ("繊維製品", ["繊維製品", "繊維業"]),
    ("パルプ・紙", ["パルプ・紙"]),
    ("化学", ["化学工業", "化学"]),
    ("医薬品", ["医薬品"]),
    ("石油・石炭", ["石油・石炭製品", "石油・石炭"]),
    ("ゴム製品", ["ゴム製品"]),
    ("ガラス・土石", ["ガラス・土石製品", "ガラス・土石"]),
    ("鉄鋼", ["鉄鋼"]),
    ("非鉄金属", ["非鉄金属"]),
    ("金属製品", ["金属製品"]),
    ("機械", ["機械"]),
    ("電気機器", ["電気機器"]),
    ("輸送用機器", ["輸送用機器"]),
    ("精密機器", ["精密機器"]),
    ("その他製品", ["その他製品"]),
    ("電気・ガス", ["電力・ガス業", "電気・ガス"]),
    ("陸運業", ["陸運業"]),
    ("海運業", ["海運業"]),
    ("空運業", ["空運業"]),
    ("倉庫・運輸", ["倉庫・運輸関連業", "倉庫・運輸"]),
    ("情報・通信業", ["情報・通信業"]),
