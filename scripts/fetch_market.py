#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
日本株マーケットダッシュボード 日次データ自動取得スクリプト (v31)
- 主要指数・為替
- 相場全体の指標（地合い）：25日/75日/200日線乖離率、RSI(14日)、NT倍率、新高値/新安値差引、騰落比、日経VI
- 大型株の好材料決算ピックアップ（上方修正・増配・自社株買い ＋ 時価総額判定）
- 大量保有（5%ルール・アクティビスト）
- 月次速報
- 値上がり率/値下がり率・年初来高値/安値（％補完）・売買代金・東証33業種・ニュース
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


def safe_get(url: str, sleep_sec: float = 0.35, timeout: int = 12, retries: int = 1, extra_headers=None):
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


def format_mcap_ja(mcap_yen: float) -> str:
    if not mcap_yen or mcap_yen <= 0:
        return ""
    if mcap_yen >= 1e12:
        return f"{mcap_yen / 1e12:.2f}兆円"
    return f"{int(round(mcap_yen / 1e8)):,}億円"


def extract_preloaded_state(html: str):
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


def fetch_daily_closes(symbol: str, range_str: str = "1y"):
    """Yahoo Finance API から日足終値配列を取得（地合い指標計算用）"""
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?interval=1d&range={range_str}"
    try:
        res = safe_get(
            url,
            sleep_sec=0.2,
            timeout=12,
            retries=1,
            extra_headers={"Accept": "application/json", "Referer": "https://finance.yahoo.com/"},
        )
        result = (res.json().get("chart", {}).get("result") or [None])[0]
        if not result:
            return []
        closes = (((result.get("indicators") or {}).get("quote") or [{}])[0].get("close")) or []
        return [float(x) for x in closes if x is not None]
    except Exception as e:
        log_diag(f"WARN 日足取得({symbol}) 失敗: {e}")
        return []


def compute_sentiment_indicators(nk_item, topix_item, breadth, high_total, low_total, news_items):
    """相場全体の指標（地合い）を自動計算して返す"""
    sentiment = {}
    nk_closes = fetch_daily_closes("^N225", "1y")

    # 1. 日経平均 25日・75日・200日線乖離率
    if len(nk_closes) >= 30:
        cur = nk_closes[-1]
        ma25 = sum(nk_closes[-25:]) / 25.0
        dev25 = round((cur - ma25) / ma25 * 100.0, 2)
        dev75 = round((cur - (sum(nk_closes[-75:]) / 75.0)) / (sum(nk_closes[-75:]) / 75.0) * 100.0, 2) if len(nk_closes) >= 75 else None
        dev200 = round((cur - (sum(nk_closes[-200:]) / 200.0)) / (sum(nk_closes[-200:]) / 200.0) * 100.0, 2) if len(nk_closes) >= 200 else None

        dev_series = []
        start_i = max(25, len(nk_closes) - 40)
        for i in range(start_i, len(nk_closes)):
            m25 = sum(nk_closes[i - 24 : i + 1]) / 25.0
            dev_series.append(round((nk_closes[i] - m25) / m25 * 100.0, 2))

        status = "過熱" if dev25 >= 5.0 else ("売られすぎ" if dev25 <= -5.0 else "中立")
        sentiment["maDeviation"] = {
            "dev25": dev25,
            "dev75": dev75,
            "dev200": dev200,
            "status": status,
            "nkPrice": f"{cur:,.2f}",
            "series": dev_series,
        }

        # 2. 日経平均 RSI (14日)
        def calc_rsi(arr, period=14):
            if len(arr) <= period:
                return None
            gains, losses = [], []
            for j in range(1, len(arr)):
                diff = arr[j] - arr[j - 1]
                gains.append(max(0.0, diff))
                losses.append(max(0.0, -diff))
            avg_g = sum(gains[-period:]) / period
            avg_l = sum(losses[-period:]) / period
            if avg_l == 0:
                return 100.0
            rs = avg_g / avg_l
            return round(100.0 - (100.0 / (1.0 + rs)), 1)

        rsi_now = calc_rsi(nk_closes, 14)
        rsi_prev = calc_rsi(nk_closes[:-1], 14)
        rsi_series = []
        for i in range(max(15, len(nk_closes) - 40), len(nk_closes)):
            r = calc_rsi(nk_closes[: i + 1], 14)
            if r is not None:
                rsi_series.append(r)

        if rsi_now is not None:
            r_status = "買われすぎ" if rsi_now >= 70 else ("売られすぎ" if rsi_now <= 30 else "中立")
            sentiment["rsi14"] = {
                "value": rsi_now,
                "change": round(rsi_now - rsi_prev, 1) if rsi_prev is not None else 0.0,
                "status": r_status,
                "series": rsi_series,
            }

    # 3. NT倍率（日経平均 ÷ TOPIX）
    nk_val = parse_float((nk_item or {}).get("value", ""), 0.0)
    topix_val = parse_float((topix_item or {}).get("value", ""), 0.0)
    if nk_val > 0 and topix_val > 500:
        nt_now = round(nk_val / topix_val, 2)
        nk_prev = nk_val - parse_float((nk_item or {}).get("change", ""), 0.0)
        tp_prev = topix_val - parse_float((topix_item or {}).get("change", ""), 0.0)
        nt_prev = round(nk_prev / tp_prev, 2) if tp_prev > 0 else nt_now
        sentiment["ntRatio"] = {
            "value": nt_now,
            "change": round(nt_now - nt_prev, 2),
            "prev": nt_prev,
        }

    # 4. 日経VI（ニュースタイトルから最新値を抽出）
    vi_val = None
    for n in news_items or []:
        t = n.get("title", "")
        if "日経VI" in t or "ボラティリティ" in t:
            m = re.search(r"(\d{2}\.\d{1,2})", t)
            if m:
                vi_val = float(m.group(1))
                break
    if vi_val is not None:
        vi_status = "不安心理が強い(30以上)" if vi_val >= 30 else ("警戒圏(20以上)" if vi_val >= 20 else "落ち着き")
        sentiment["nikkeiVI"] = {"value": vi_val, "status": vi_status}

    # 5. 新高値・新安値 差し引き
    sentiment["highLowDiff"] = {
        "highs": int(high_total or 0),
        "lows": int(low_total or 0),
        "diff": int(high_total or 0) - int(low_total or 0),
    }

    # 6. 騰落比（当日）
    if breadth:
        adv = int(breadth.get("advancers") or 0)
        dec = int(breadth.get("decliners") or 0)
        unc = int(breadth.get("unchanged") or 0)
        ratio = round((adv / dec) * 100.0, 2) if dec > 0 else 0.0
        b_status = "値上がり優勢" if ratio >= 110 else ("値下がり優勢" if ratio <= 90 else "拮抗")
        sentiment["breadthRatio"] = {
            "value": ratio,
            "advancers": adv,
            "decliners": dec,
            "unchanged": unc,
            "status": b_status,
        }

    return sentiment


def fetch_yahoo_jp_quote(yf_code: str, code: str, name: str):
    url = f"https://finance.yahoo.co.jp/quote/{yf_code}"
    try:
        html = safe_get(url, sleep_sec=0.35, timeout=12).text
        soup = BeautifulSoup(html, "html.parser")
        txt = normalize_symbols(soup.get_text(" ", strip=True))
        price_val, chg_val, pct_val = None, None, None

        patterns = [
            rf"{re.escape(yf_code)}[^0-9]{{0,40}}([\d,]+\.\d+)[^0-9+-]{{0,20}}([+-][\d,]+\.\d+)[^0-9+-]{{0,15}}\(?([+-]?\d+\.\d+)%\)?",
            r"国内指数[^0-9]{0,20}([\d,]+\.\d+)[^0-9+-]{0,20}([+-][\d,]+\.\d+)[^0-9+-]{0,15}\(?([+-]?\d+\.\d+)%\)?",
            r"([\d,]+\.\d+)\s*([+-][\d,]+\.\d+)\s*\(?([+-]?\d+\.\d+)%\)?",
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
    except Exception as e:
        log_diag(f"WARN YahooJP[{name}]({yf_code}) 失敗: {e}")
    return None


def fetch_yahoo_jp_ranking(ranking_type: str, label: str, limit: int = 50, max_pages: int = 2):
    stocks, seen, total_count = [], set(), 0
    is_turnover = "tradingValue" in ranking_type
    extra_q = "&term=daily" if ranking_type in ("up", "down", "tradingValueHigh") else ""

    for page in range(1, max_pages + 1):
        url = f"https://finance.yahoo.co.jp/stocks/ranking/{ranking_type}?market=tokyo1{extra_q}&page={page}"
        try:
            html = safe_get(url, sleep_sec=0.4, timeout=12).text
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
                    has_code = "code" in obj or "stockCode" in obj
                    has_name = "name" in obj or "stockName" in obj
                    has_price = any(k in obj for k in ("price", "closePrice", "tradePrice", "displayPrice", "savePrice"))
                    if has_code and has_name and has_price:
                        found.append(obj)
                    for v in obj.values():
                        found.extend(find_ranking_items(v))
                elif isinstance(obj, list):
                    for v in obj:
                        found.extend(find_ranking_items(v))
                return found

            for it in find_ranking_items(state):
                code = str(it.get("code") or it.get("stockCode") or "").replace(".T", "").strip()
                if not re.match(r"^[0-9A-Z]{4}$", code) or code in seen:
                    continue
                name = str(it.get("name") or it.get("stockName") or "").strip()
                price_raw = (
                    it.get("price") or it.get("closePrice") or it.get("tradePrice")
                    or it.get("displayPrice") or it.get("savePrice")
                )
                price_str = format_price_str(price_raw)
                if not name or not price_str:
                    continue
                pct_raw = it.get("priceChangeRate")
                if pct_raw is None:
                    pct_raw = it.get("changeRate") or it.get("percentChange") or it.get("changePriceRate") or 0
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
                    cand = re.search(r"^([\d,]+(?:\.\d+)?)(?:\s|$|円)", t)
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


def fetch_stock_meta_for_code(code: str):
    """銘柄コードから時価総額（Yahoo!ファイナンス日本）と株価・騰落率（v8 chart）を取得"""
    if not code or not re.match(r"^[0-9A-Z]{4}$", code):
        return {}
    meta_out = {"marketCap": 0.0, "price": "", "pct": 0.0}

    # 1. 株価・騰落率（認証不要の v8 chart API）
    try:
        r = requests.get(
            f"https://query1.finance.yahoo.com/v8/finance/chart/{code}.T?range=2d&interval=1d",
            headers={"User-Agent": HEADERS["User-Agent"], "Accept": "application/json"},
            timeout=6,
        )
        if r.status_code == 200:
            res_list = r.json().get("chart", {}).get("result") or []
            if res_list:
                m = res_list[0].get("meta") or {}
                price = m.get("regularMarketPrice")
                prev = m.get("chartPreviousClose") or m.get("previousClose")
                if price is not None:
                    meta_out["price"] = format_price_str(price)
                if price is not None and prev is not None and float(prev) > 0:
                    meta_out["pct"] = round((float(price) - float(prev)) / float(prev) * 100.0, 2)
    except Exception:
        pass

    # 2. 時価総額（Yahoo!ファイナンス日本ページから抽出）
    try:
        r = requests.get(
            f"https://finance.yahoo.co.jp/quote/{code}.T",
            headers=HEADERS,
            timeout=8,
        )
        if r.status_code == 200:
            txt = normalize_symbols(BeautifulSoup(r.text, "html.parser").get_text(" ", strip=True))
            m_cap = re.search(r"時価総額[^\d]{0,15}([\d,]+)\s*百万円", txt)
            if m_cap:
                meta_out["marketCap"] = float(m_cap.group(1).replace(",", "")) * 1e6
    except Exception:
        pass

    return meta_out


def fetch_large_cap_good_earnings():
    """決算速報・日本株ニュースから上方修正・増配・自社株買いを抽出し、大型株を優先ピックアップ"""
    urls = [
        "https://finance.yahoo.co.jp/news/kessan",
        "https://finance.yahoo.co.jp/news/kessan?page=2",
        "https://finance.yahoo.co.jp/news/stocks",
    ]
    candidates = []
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

                tags = []
                if any(k in title for k in ("上方修正", "増額")):
                    tags.append("上方修正")
                if any(k in title for k in ("増配", "配当増額", "記念配", "特別配")):
                    tags.append("増配")
                if any(k in title for k in ("自社株買い", "自己株式の取得", "自己株取得", "自社株消却")):
                    tags.append("自社株買い")

                if not tags:
                    continue
                if any(ng in title for ng in ("至らず", "見送り", "下方修正", "減配")):
                    continue

                seen.add(full_url)
                cm = re.search(r"[<＜【\[（(]([0-9A-Z]{4})[>＞】\]）)]", title)
                code = cm.group(1) if cm else ""
                parent_txt = a.parent.get_text(" ", strip=True) if a.parent else ""
                tm = re.search(r"(\d{1,2}/\d{1,2}\s+\d{1,2}:\d{2}|\d{1,2}:\d{2})", parent_txt)

                candidates.append({
                    "code": code,
                    "name": title.split("、")[0].split("が")[0][:20],
                    "tags": tags,
                    "time": tm.group(1) if tm else "",
                    "title": title,
                    "url": full_url,
                    "marketCap": 0.0,
                    "marketCapLabel": "",
                    "price": "",
                    "pct": 0.0,
                })
        except Exception as e:
            log_diag(f"WARN 好材料決算取得({url}) 失敗: {e}")

    def enrich(item):
        if item["code"]:
            meta = fetch_stock_meta_for_code(item["code"])
            if meta:
                item["marketCap"] = meta.get("marketCap", 0.0)
                item["marketCapLabel"] = format_mcap_ja(item["marketCap"])
                item["price"] = meta.get("price", "")
                item["pct"] = meta.get("pct", 0.0)
        return item

    with ThreadPoolExecutor(max_workers=6) as ex:
        enriched = list(ex.map(enrich, candidates[:30]))

    large_caps = [x for x in enriched if x["marketCap"] >= 1e11]
    large_caps.sort(key=lambda x: x["marketCap"], reverse=True)
    final_list = large_caps if large_caps else enriched
    log_diag(f"OK 好材料決算ピックアップ: 全{len(enriched)}件中 大型株{len(large_caps)}件")
    return final_list[:15]


ACTIVIST_KEYWORDS = [
    "旧村上", "村上ファンド", "シティインデックス", "南青山", "レノ",
    "エフィッシモ", "オアシス", "ダルトン", "ストラテジックキャピタル",
    "3Dインベストメント", "シルチェスター", "バリューアクト", "エリオット",
    "ファラロン", "ひびき・パース", "アクティビスト", "物言う株主",
    "大量保有", "変更報告書", "5％超", "5%超", "買い増し"
]


def fetch_activist_holdings():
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
    log_diag(f"OK 大量保有・アクティビスト: {len(results)}件")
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
    ("卸売業", ["卸売業"]),
    ("小売業", ["小売業"]),
    ("銀行業", ["銀行業"]),
    ("証券・商品", ["証券・商品", "証券業"]),
    ("保険業", ["保険業"]),
    ("その他金融業", ["その他金融業"]),
    ("不動産業", ["不動産業"]),
    ("サービス業", ["サービス業"]),
]


def parse_sectors_from_text(art_txt: str):
    found = []
    for canonical, aliases in SECTOR_ALIASES:
        val = None
        for alias in aliases:
            m_fisco = re.search(rf"{re.escape(alias)}\s*/\s*[\d,.]+\s*/\s*([+-]?\s*\d+\.\d+)", art_txt)
            if m_fisco:
                val = float(m_fisco.group(1).replace(" ", ""))
                break
            m_kabu = re.search(rf"{re.escape(alias)}\s+([+-]?\d+\.\d+)", art_txt)
            if m_kabu:
                cand = float(m_kabu.group(1))
                if -25.0 <= cand <= 25.0:
                    val = cand
                    break
        if val is not None:
            found.append({"name": canonical, "pct": round(val, 2)})
    found.sort(key=lambda x: x["pct"], reverse=True)
    return found


def fetch_yahoo_jp_news_and_sectors():
    news_items = []
    monthly_reports = []
    sectors = []
    breadth = None
    seen_urls = set()

    list_urls = [
        "https://finance.yahoo.co.jp/news/market",
        "https://finance.yahoo.co.jp/news/market?page=2",
        "https://finance.yahoo.co.jp/news/stocks",
    ]

    kabutan_sector_urls = []
    fisco_sector_urls = []
    summary_urls = []

    for lurl in list_urls:
        try:
            html = safe_get(lurl, sleep_sec=0.35, timeout=12).text
            soup = BeautifulSoup(html, "html.parser")
            for a in soup.select("a[href*='/news/detail/']"):
                href = a.get("href", "").strip()
                if not href:
                    continue
                if href.startswith("/"):
                    href = "https://finance.yahoo.co.jp" + href
                if href in seen_urls:
                    continue
                title = normalize_symbols(a.get_text(" ", strip=True))
                if len(title) < 8:
                    continue
                seen_urls.add(href)

                parent_txt = a.parent.get_text(" ", strip=True) if a.parent else ""
                tm = re.search(r"(\d{1,2}:\d{2})", parent_txt)
                time_str = tm.group(1) if tm else ""

                if "【業種】騰落ランキング" in title:
                    kabutan_sector_urls.append(href)
                elif "東証業種別ランキング" in title:
                    fisco_sector_urls.append(href)
                if "日経平均" in title and any(k in title for k in ("大引け", "前引け", "相場概況", "続落", "続伸", "反発", "反落")):
                    summary_urls.append(href)

                if len(news_items) < 20:
                    news_items.append({"time": time_str, "title": title, "url": href})

                if any(k in title for k in ("月次", "既存店", "全店売上", "月度売上")) and len(monthly_reports) < 10:
                    cm = re.search(r"[<＜【\[]([0-9A-Z]{4})[>＞】\]]", title)
                    code = cm.group(1) if cm else "----"
                    yoy_m = re.search(r"([+-]?\d+(?:\.\d+)?)\s*%", title)
                    yoy_pct = float(yoy_m.group(1)) if yoy_m else 0.0
                    monthly_reports.append({
                        "code": code,
                        "name": title.split("、")[0][:24],
                        "period": (time_str + " 配信").strip(),
                        "yoyPct": yoy_pct,
                        "summary": title,
                        "url": href,
                    })
        except Exception as e:
            log_diag(f"WARN YahooJPニュース一覧({lurl}) 失敗: {e}")

    for art_url in kabutan_sector_urls[:2]:
        try:
            art_html = safe_get(art_url, sleep_sec=0.35, timeout=12).text
            art_txt = normalize_symbols(BeautifulSoup(art_html, "html.parser").get_text("\n", strip=True))
            if not breadth:
                bm = re.search(
                    r"値上がり:\s*([\d,]+)\s*銘柄.*?値下がり:\s*([\d,]+)\s*銘柄(?:.*?変わらず他?:\s*([\d,]+)\s*銘柄)?",
                    art_txt,
                    re.S,
                )
                if bm:
                    adv = int(bm.group(1).replace(",", ""))
                    dec = int(bm.group(2).replace(",", ""))
                    unc = int(bm.group(3).replace(",", "")) if bm.group(3) else max(0, 1546 - adv - dec)
                    breadth = {
                        "advancers": adv,
                        "decliners": dec,
                        "unchanged": unc,
                        "turnoverTrillion": f"対象: {adv + dec + unc:,}銘柄",
                    }
                    log_diag(f"OK YahooJP騰落銘柄数: 上昇{adv} / 下落{dec} / 変わらず{unc}")
            if len(sectors) < 25:
                parsed = parse_sectors_from_text(art_txt)
                if len(parsed) > len(sectors):
                    sectors = parsed
            if breadth and len(sectors) >= 30:
                break
        except Exception as e:
            log_diag(f"WARN YahooJP株探業種記事失敗: {e}")

    if len(sectors) < 30:
        for art_url in fisco_sector_urls[:2]:
            try:
                art_html = safe_get(art_url, sleep_sec=0.35, timeout=12).text
                art_txt = normalize_symbols(BeautifulSoup(art_html, "html.parser").get_text("\n", strip=True))
                parsed = parse_sectors_from_text(art_txt)
                if len(parsed) > len(sectors):
                    sectors = parsed
                if len(sectors) >= 30:
                    break
            except Exception as e:
                log_diag(f"WARN YahooJPフィスコ業種記事失敗: {e}")

    for s_url in summary_urls[:2]:
        try:
            s_html = safe_get(s_url, sleep_sec=0.35, timeout=12).text
            s_txt = normalize_symbols(BeautifulSoup(s_html, "html.parser").get_text(" ", strip=True))
            tv_m = re.search(r"売買代金は\s*([\d兆億万円,．.]+)", s_txt)
            if tv_m and breadth:
                breadth["turnoverTrillion"] = tv_m.group(1)
                break
        except Exception:
            pass

    log_diag(f"OK YahooJPニュース: {len(news_items)}件 / 33業種: {len(sectors)}件 / 月次: {len(monthly_reports)}件")
    return news_items, sectors, breadth, monthly_reports


def load_previous_json(path: Path):
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def is_valid_index(item: dict) -> bool:
    if not isinstance(item, dict):
        return False
    val = parse_float(item.get("value", ""), 0.0)
    chg = parse_float(item.get("change", ""), 0.0)
    pct = float(item.get("pct") or 0.0)
    return val > 0 and not (chg == 0.0 and pct == 0.0)


def main():
    out_path = Path("daily-market.json")
    prev = load_previous_json(out_path)
    prev_indices = {i.get("code"): i for i in (prev.get("indices") or []) if isinstance(i, dict)}

    now = datetime.now(JST)
    w = WEEKDAYS_JA[now.weekday()]

    # 1. 主要4指数・為替
    nk = fetch_yahoo_api_index("^N225", "0000", "日経平均株価") or (
        prev_indices.get("0000") if is_valid_index(prev_indices.get("0000")) else None
    )
    topix = (
        fetch_yahoo_jp_quote("998405.T", "0010", "TOPIX")
        or fetch_yahoo_api_index("^TOPX", "0010", "TOPIX")
        or fetch_yahoo_api_index("1306.T", "0010", "TOPIX連動ETF")
        or (prev_indices.get("0010") if is_valid_index(prev_indices.get("0010")) else None)
    )
    growth = (
        fetch_yahoo_jp_quote("998407.O", "0012", "東証グロース250")
        or fetch_yahoo_api_index("2516.T", "0012", "東証グロース250ETF")
        or (prev_indices.get("0012") if is_valid_index(prev_indices.get("0012")) else None)
    )
    usdjpy = fetch_yahoo_api_index("JPY=X", "0950", "ドル / 円") or (
        prev_indices.get("0950") if is_valid_index(prev_indices.get("0950")) else None
    )
    indices = [x for x in (nk, topix, growth, usdjpy) if x]

    # 2. ニュース・33業種・騰落銘柄数・月次速報
    news, sectors, breadth, monthly = fetch_yahoo_jp_news_and_sectors()
    if len(sectors) < 10 and prev.get("sectors"):
        sectors = prev["sectors"]
    if not breadth and prev.get("breadth"):
        breadth = prev["breadth"]

    # 3. 大型株 好材料決算（上方修正・増配・自社株買い）＆ 大量保有
    good_earnings = fetch_large_cap_good_earnings()
    activist_holdings = fetch_activist_holdings()

    # 4. 東証プライム各種ランキング
    gainers, _ = fetch_yahoo_jp_ranking("up", "値上がり率", limit=15, max_pages=1)
    losers, _ = fetch_yahoo_jp_ranking("down", "値下がり率", limit=15, max_pages=1)
    new_highs, high_total = fetch_yahoo_jp_ranking("yearToDateHigh", "年初来高値", limit=60, max_pages=2)
    new_lows, low_total = fetch_yahoo_jp_ranking("yearToDateLow", "年初来安値", limit=60, max_pages=2)
    new_highs = enrich_change_pct(new_highs, "年初来高値")
    new_lows = enrich_change_pct(new_lows, "年初来安値")
    turnover_top, _ = fetch_yahoo_jp_ranking("tradingValueHigh", "売買代金", limit=20, max_pages=1)

    prev_hl = prev.get("highLow") or {}
    if not new_highs and prev_hl.get("highs"):
        new_highs = prev_hl["highs"]
        high_total = prev_hl.get("highTotal", len(new_highs))
    if not new_lows and prev_hl.get("lows"):
        new_lows = prev_hl["lows"]
        low_total = prev_hl.get("lowTotal", len(new_lows))

    final_news = news if news else prev.get("news", [])

    # 5. 相場全体の指標（地合い）を計算
    sentiment = compute_sentiment_indicators(nk, topix, breadth, high_total, low_total, final_news)

    payload = {
        "patchVersion": 31,
        "dateLabel": f"{now.year}年{now.month}月{now.day}日({w}) の相場",
        "updatedAt": now.strftime("%Y-%m-%d %H:%M JST"),
        "sourceLabel": f"GitHub Actions自動更新 ({now.strftime('%m/%d %H:%M')})",
        "indices": indices,
        "sentiment": sentiment,
        "sectors": sectors,
        "goodEarnings": good_earnings,
        "activistHoldings": activist_holdings,
        "monthlyReports": monthly if monthly else prev.get("monthlyReports", []),
        "topGainers": gainers if gainers else prev.get("topGainers", []),
        "topLosers": losers if losers else prev.get("topLosers", []),
        "highLow": {
            "highTotal": high_total,
            "lowTotal": low_total,
            "highs": new_highs,
            "lows": new_lows,
        },
        "turnoverTop": turnover_top if turnover_top else prev.get("turnoverTop", []),
        "news": final_news,
        "diagnostics": DIAGNOSTICS[-25:],
    }
    if breadth:
        payload["breadth"] = breadth

    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(
        f"Saved {out_path} ({payload['updatedAt']}) v31 indices={len(indices)} "
        f"earnings={len(good_earnings)} activist={len(activist_holdings)} "
        f"highs={len(new_highs)}/{high_total} lows={len(new_lows)}/{low_total}"
    )


if __name__ == "__main__":
    main()
