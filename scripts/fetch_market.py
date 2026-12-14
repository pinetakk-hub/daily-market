#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
日本株マーケットダッシュボード 日次データ自動取得スクリプト (v41)
- 騰落レシオの列ズレ修正（ヘッダー認識＋符号なし小数の厳密抽出で「値下がり銘柄数」の誤読を完全防止）
- 相場ニュース：マクロ・日銀、世界情勢、日経、Bloomberg、株探＋Yahooから内容のわかる重要ニュースのみ厳選
- TDnet（東証適時開示）から好材料決算・月次速報を直接取得し、PDF本文から具体的な数字を自動抜粋
- Playwright (Chromium) により地合い全10指標＋投資部門別売買（海外投資家〜証券自己）を正確に抽出
- 大量保有・各種東証プライムランキング（全％補完）
"""

import io
import json
import re
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import quote_plus

import requests
from bs4 import BeautifulSoup

JST = timezone(timedelta(hours=9))
WEEKDAYS_JA = ["月", "火", "水", "木", "金", "土", "日"]
Z2H_DIGITS = str.maketrans("０１２３４５６７８９．", "0123456789.")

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
            ctype = (res.headers.get("Content-Type") or "").lower()
            if "json" not in ctype and "xml" not in ctype and "pdf" not in ctype:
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
        .translate(Z2H_DIGITS)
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


def find_col(headers, keywords, exclude=None):
    exclude = exclude or []
    for idx, h in enumerate(headers):
        h_norm = h.replace(" ", "").replace(" ", "")
        if any(ex in h_norm for ex in exclude):
            continue
        if any(kw in h_norm for kw in keywords):
            return idx
    return None


def fetch_with_playwright_indicators():
    out = {}
    topix_pw = None
    try:
        from playwright.sync_api import sync_playwright
    except Exception as e:
        log_diag(f"WARN Playwright未導入: {e}")
        return out, topix_pw

    date_re = re.compile(r"^\d{2,4}[/-]\d{1,2}[/-]\d{1,2}|^\d{1,2}[/-]\d{1,2}")

    def read_data_table(page, url: str, click_text: str = None):
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=25000)
            page.wait_for_timeout(2500)
            if click_text:
                try:
                    page.get_by_text(click_text, exact=True).first.click(timeout=2000)
                    page.wait_for_timeout(800)
                except Exception:
                    pass
            html = page.content()
            soup = BeautifulSoup(html, "html.parser")
            best_headers, best_rows = [], []
            for tbl in soup.select("table"):
                trs = tbl.select("tr")
                headers, data_rows = [], []
                for tr in trs:
                    cols = []
                    for c in tr.select("th, td"):
                        txt = normalize_symbols(c.get_text(" ", strip=True))
                        span = int(c.get("colspan") or 1)
                        cols.extend([txt] * span)
                    if not cols:
                        continue
                    if date_re.match(cols[0]):
                        data_rows.append(cols)
                    elif not data_rows and len(cols) >= 3:
                        headers = cols
                if len(data_rows) > len(best_rows):
                    best_headers, best_rows = headers, data_rows
            return best_headers, best_rows, normalize_symbols(soup.get_text(" ", strip=True))
        except Exception as e:
            log_diag(f"WARN PW取得({url}) 失敗: {e}")
            return [], [], ""

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context(user_agent=HEADERS["User-Agent"], locale="ja-JP")
            page = context.new_page()

            # 1. 騰落レシオ（ヘッダー認識＋符号なし小数の厳密抽出で「値下がり銘柄数」の誤読を防止）
            headers, rows, _ = read_data_table(page, "https://nikkei225jp.com/data/touraku.php")
            touraku_list = []
            h_i25 = find_col(headers, ["25日"], exclude=["225", "変化"])
            h_i15 = find_col(headers, ["15日"], exclude=["225", "変化"])
            h_i10 = find_col(headers, ["10日"], exclude=["225", "変化"])
            h_i6 = find_col(headers, ["6日"], exclude=["225", "変化"])
            has_all_hdr = all(i is not None for i in (h_i25, h_i15, h_i10, h_i6))
            dec_ratio_re = re.compile(r"^\d{2,3}\.\d{1,2}%?$")

            for cols in rows:
                r25 = r15 = r10 = r6 = None
                if has_all_hdr and len(cols) >= len(headers):
                    offset = len(cols) - len(headers)
                    c25 = cols[h_i25 + offset].strip()
                    c15 = cols[h_i15 + offset].strip()
                    c10 = cols[h_i10 + offset].strip()
                    c6 = cols[h_i6 + offset].strip()
                    if all(dec_ratio_re.match(c) for c in (c25, c15, c10, c6)):
                        r25, r15, r10, r6 = (parse_float(c) for c in (c25, c15, c10, c6))

                if r6 is None:
                    ratios = [
                        parse_float(c)
                        for c in cols[1:]
                        if dec_ratio_re.match(c.strip()) and 10.0 <= parse_float(c, 0.0) <= 999.0
                    ]
                    if len(ratios) >= 4:
                        r25, r15, r10, r6 = ratios[-4], ratios[-3], ratios[-2], ratios[-1]

                if r6 is not None:
                    touraku_list.append({"date": cols[0], "r25": r25, "r15": r15, "r10": r10, "r6": r6})

            if touraku_list:
                cur = touraku_list[0]
                prev_r = touraku_list[1]["r6"] if len(touraku_list) > 1 else cur["r6"]
                out["touraku"] = {
                    "date": cur["date"],
                    "r6": cur["r6"],
                    "change": round(cur["r6"] - prev_r, 2),
                    "r25": cur["r25"],
                    "r15": cur["r15"],
                    "r10": cur["r10"],
                    "status": "値上がり優勢" if cur["r6"] >= 110 else ("値下がり優勢" if cur["r6"] <= 90 else "中立"),
                    "series": [x["r6"] for x in reversed(touraku_list[:40])],
                }
                log_diag(f"OK 騰落レシオ({cur['date']}): 6日={cur['r6']} 10日={cur['r10']} 15日={cur['r15']} 25日={cur['r25']}")

            # 2. 日経VI（恐怖指数）
            headers, rows, full_txt = read_data_table(page, "https://nikkei225jp.com/data/vix.php")
            vi_idx = find_col(headers, ["日本VI", "日経VI", "NKvi", "VI"])
            vi_list = []
            for cols in rows:
                if vi_idx is not None and vi_idx < len(cols):
                    v = parse_float(cols[vi_idx], 0.0)
                    if 5.0 < v < 120.0:
                        vi_list.append({"date": cols[0], "val": v})
            if vi_list:
                cur = vi_list[0]
                prev_v = vi_list[1]["val"] if len(vi_list) > 1 else cur["val"]
                out["nikkeiVI"] = {
                    "date": cur["date"],
                    "value": cur["val"],
                    "change": round(cur["val"] - prev_v, 2),
                    "status": "不安心理が強い(30以上)" if cur["val"] >= 30 else ("警戒圏(20以上)" if cur["val"] >= 20 else "落ち着き"),
                    "series": [x["val"] for x in reversed(vi_list[:40])],
                }
            else:
                m_vi = re.search(r"日本VI[^\d]{0,30}(\d{2}\.\d{1,2})", full_txt)
                if m_vi:
                    v = float(m_vi.group(1))
                    out["nikkeiVI"] = {
                        "date": "最新",
                        "value": v,
                        "change": 0.0,
                        "status": "不安心理が強い(30以上)" if v >= 30 else ("警戒圏(20以上)" if v >= 20 else "落ち着き"),
                        "series": [],
                    }

            # 3. 空売り比率
            headers, rows, _ = read_data_table(page, "https://nikkei225jp.com/data/karauri.php")
            tot_idx = find_col(headers, ["合計", "空売り比率", "比率"], exclude=["変化", "規制"])
            reg_idx = find_col(headers, ["規制あり", "規制有", "あり"])
            noreg_idx = find_col(headers, ["規制なし", "規制無", "なし"])
            kr_list = []
            for cols in rows:
                if tot_idx is not None and tot_idx < len(cols):
                    total_r = parse_float(cols[tot_idx], 0.0)
                else:
                    cands = [parse_float(c, 0.0) for c in cols[1:] if 20.0 <= parse_float(c, 0.0) <= 65.0]
                    total_r = cands[0] if cands else 0.0
                if 15.0 < total_r < 80.0:
                    kr_list.append({
                        "date": cols[0],
                        "total": total_r,
                        "reg": parse_float(cols[reg_idx], 0.0) if (reg_idx is not None and reg_idx < len(cols)) else 0.0,
                        "noreg": parse_float(cols[noreg_idx], 0.0) if (noreg_idx is not None and noreg_idx < len(cols)) else 0.0,
                    })
            if kr_list:
                cur = kr_list[0]
                prev_k = kr_list[1]["total"] if len(kr_list) > 1 else cur["total"]
                out["shortRatio"] = {
                    "date": cur["date"],
                    "value": cur["total"],
                    "change": round(cur["total"] - prev_k, 1),
                    "reg": cur["reg"],
                    "noreg": cur["noreg"],
                    "status": "高水準(40%以上)" if cur["total"] >= 40.0 else "通常水準",
                    "series": [x["total"] for x in reversed(kr_list[:40])],
                }

            # 4. 日経平均 PER・EPS・PBR・益回り・配当利回り
            headers, rows, _ = read_data_table(page, "https://nikkei225jp.com/data/per.php")
            per_idx = find_col(headers, ["PER"]) or 4
            pbr_idx = find_col(headers, ["PBR"]) or 5
            eps_idx = find_col(headers, ["EPS"]) or 6
            ey_idx = find_col(headers, ["益回り"]) or 8
            div_idx = find_col(headers, ["配当利回り", "配当"]) or 9
            per_list = []
            for cols in rows:
                if len(cols) > max(per_idx, pbr_idx, eps_idx):
                    per_v = parse_float(cols[per_idx], 0.0)
                    eps_v = parse_float(cols[eps_idx], 0.0)
                    pbr_v = parse_float(cols[pbr_idx], 0.0)
                    ey_v = parse_float(cols[ey_idx], 0.0) if ey_idx < len(cols) else (round(100.0 / per_v, 2) if per_v > 0 else 0.0)
                    div_v = parse_float(cols[div_idx], 0.0) if div_idx < len(cols) else 0.0
                    if 5.0 < per_v < 50.0:
                        per_list.append({"date": cols[0], "per": per_v, "eps": eps_v, "pbr": pbr_v, "ey": ey_v, "div": div_v})
            if per_list:
                cur = per_list[0]
                out["perEps"] = {
                    "date": cur["date"],
                    "per": cur["per"],
                    "eps": int(round(cur["eps"])),
                    "pbr": cur["pbr"],
                    "divYield": cur["div"],
                    "earningsYield": cur["ey"],
                    "series": [x["per"] for x in reversed(per_list[:40])],
                }

            # 5. NT倍率
            headers, rows, _ = read_data_table(page, "https://nikkei225jp.com/data/nt.php")
            nt_idx = find_col(headers, ["NT倍率", "NT"])
            tp_idx = find_col(headers, ["TOPIX"])
            nt_list = []
            for cols in rows:
                if nt_idx is not None and nt_idx < len(cols):
                    v = parse_float(cols[nt_idx], 0.0)
                else:
                    cands = [parse_float(c, 0.0) for c in cols[1:] if 10.0 <= parse_float(c, 0.0) <= 22.0]
                    v = cands[0] if cands else 0.0
                if 10.0 <= v <= 22.0:
                    nt_list.append({"date": cols[0], "val": v})
                    if not topix_pw and tp_idx is not None and tp_idx < len(cols):
                        tp_v = parse_float(cols[tp_idx], 0.0)
                        if tp_v > 1000:
                            topix_pw = {"code": "0010", "name": "TOPIX", "value": f"{tp_v:,.2f}", "change": "+0.00", "pct": 0.0}
            if nt_list:
                cur = nt_list[0]
                prev_nt = nt_list[1]["val"] if len(nt_list) > 1 else cur["val"]
                out["ntRatio"] = {
                    "date": cur["date"],
                    "value": round(cur["val"], 2),
                    "change": round(cur["val"] - prev_nt, 2),
                    "prev": round(prev_nt, 2),
                }

            # 6. 信用残・信用評価損益率
            headers, rows, _ = read_data_table(page, "https://nikkei225jp.com/data/sinyou.php")
            pl_idx = find_col(headers, ["評価損益", "損益率"])
            buy_idx = find_col(headers, ["買残", "買い残"], exclude=["前週比", "増減", "変化"])
            sell_idx = find_col(headers, ["売残", "売り残"], exclude=["前週比", "増減", "変化"])
            rat_idx = find_col(headers, ["信用倍率", "倍率"])
            sy_list = []
            for cols in rows:
                pl_v = parse_float(cols[pl_idx], 999.0) if (pl_idx is not None and pl_idx < len(cols)) else 999.0
                if pl_v == 999.0:
                    for c in cols[1:]:
                        if "%" in c or (-40.0 <= parse_float(c, 999.0) <= 5.0 and "." in c):
                            pl_v = parse_float(c, 999.0)
                            break
                buy_v = parse_float(cols[buy_idx], 0.0) if (buy_idx is not None and buy_idx < len(cols)) else 0.0
                sell_v = parse_float(cols[sell_idx], 0.0) if (sell_idx is not None and sell_idx < len(cols)) else 0.0
                rat_v = parse_float(cols[rat_idx], 0.0) if (rat_idx is not None and rat_idx < len(cols)) else 0.0
                if buy_v > 500000:
                    buy_v = buy_v / 100.0
                if sell_v > 200000:
                    sell_v = sell_v / 100.0
                if buy_v > 0 and -50.0 <= pl_v <= 20.0:
                    sy_list.append({"date": cols[0], "buy": buy_v, "sell": sell_v, "ratio": rat_v, "pl": pl_v})
            if sy_list:
                cur = sy_list[0]
                prev_s = sy_list[1] if len(sy_list) > 1 else cur
                out["marginBalance"] = {
                    "date": cur["date"],
                    "buyOku": int(round(cur["buy"])),
                    "sellOku": int(round(cur["sell"])),
                    "ratio": round(cur["ratio"], 2),
                    "prevRatio": round(prev_s["ratio"], 2),
                    "buyChgPct": round((cur["buy"] - prev_s["buy"]) / prev_s["buy"] * 100.0, 2) if prev_s["buy"] > 0 else 0.0,
                    "sellChgPct": round((cur["sell"] - prev_s["sell"]) / prev_s["sell"] * 100.0, 2) if prev_s["sell"] > 0 else 0.0,
                    "series": [x["buy"] for x in reversed(sy_list[:30])],
                }
                out["marginPL"] = {
                    "date": cur["date"],
                    "value": round(cur["pl"], 2),
                    "change": round(cur["pl"] - prev_s["pl"], 2),
                    "status": "底値圏(-20%以下)" if cur["pl"] <= -20 else ("過熱圏(-3%以上)" if cur["pl"] >= -3 else "中立"),
                    "series": [x["pl"] for x in reversed(sy_list[:30])],
                }

            # 7. 投資部門別売買（億円ボタンをクリックして5主体を確実に取得）
            headers, rows, _ = read_data_table(page, "https://nikkei225jp.com/data/shutai.php", click_text="億円")
            if rows:
                cur = rows[0]
                labels = ["海外投資家", "個人", "投資信託", "信託銀行", "証券自己"]
                start_idx = 3 if len(cur) >= 8 else 1
                raw_items = []
                for i, lbl in enumerate(labels):
                    idx = start_idx + i
                    if idx < len(cur):
                        raw_items.append((lbl, parse_float(cur[idx], 0.0)))
                if raw_items:
                    max_abs = max(abs(v) for _, v in raw_items)
                    scale = 100.0 if max_abs > 50000 else 1.0
                    out["investorFlows"] = {
                        "date": cur[0],
                        "items": [{"name": lbl, "valueOku": int(round(v / scale))} for lbl, v in raw_items],
                    }
                    log_diag(f"OK 投資部門別({cur[0]}): {out['investorFlows']['items']}")

            browser.close()
    except Exception as e:
        log_diag(f"WARN Playwright全体失敗: {e}")

    log_diag(f"OK Playwright地合い指標取得(v41): {list(out.keys())}")
    return out, topix_pw


def compute_sentiment_indicators(nk_item, topix_item, breadth, high_total, low_total, prev_sentiment, pw_ext):
    sentiment = dict(prev_sentiment or {})
    old_flows = sentiment.get("investorFlows") or {}
    if old_flows and not any(it.get("name") == "海外投資家" for it in (old_flows.get("items") or [])):
        sentiment.pop("investorFlows", None)

    for k, v in (pw_ext or {}).items():
        if v:
            sentiment[k] = v

    nk_closes = fetch_daily_closes("^N225", "1y")
    if len(nk_closes) >= 30:
        cur = nk_closes[-1]
        ma25 = sum(nk_closes[-25:]) / 25.0
        dev25 = round((cur - ma25) / ma25 * 100.0, 2)
        dev75 = round((cur - (sum(nk_closes[-75:]) / 75.0)) / (sum(nk_closes[-75:]) / 75.0) * 100.0, 2) if len(nk_closes) >= 75 else None
        dev200 = round((cur - (sum(nk_closes[-200:]) / 200.0)) / (sum(nk_closes[-200:]) / 200.0) * 100.0, 2) if len(nk_closes) >= 200 else None
        dev_series = [round((nk_closes[i] - (sum(nk_closes[i - 24 : i + 1]) / 25.0)) / (sum(nk_closes[i - 24 : i + 1]) / 25.0) * 100.0, 2) for i in range(max(25, len(nk_closes) - 40), len(nk_closes))]
        sentiment["maDeviation"] = {
            "dev25": dev25, "dev75": dev75, "dev200": dev200,
            "status": "過熱" if dev25 >= 5.0 else ("売られすぎ" if dev25 <= -5.0 else "中立"),
            "nkPrice": f"{cur:,.2f}", "series": dev_series,
        }

        def calc_rsi(arr, period=14):
            if len(arr) <= period:
                return None
            gains = [max(0.0, arr[j] - arr[j - 1]) for j in range(1, len(arr))]
            losses = [max(0.0, arr[j - 1] - arr[j]) for j in range(1, len(arr))]
            avg_g, avg_l = sum(gains[-period:]) / period, sum(losses[-period:]) / period
            return 100.0 if avg_l == 0 else round(100.0 - (100.0 / (1.0 + avg_g / avg_l)), 1)

        rsi_now, rsi_prev = calc_rsi(nk_closes, 14), calc_rsi(nk_closes[:-1], 14)
        rsi_series = [x for x in (calc_rsi(nk_closes[: i + 1], 14) for i in range(max(15, len(nk_closes) - 40), len(nk_closes))) if x is not None]
        if rsi_now is not None:
            sentiment["rsi14"] = {
                "value": rsi_now,
                "change": round(rsi_now - rsi_prev, 1) if rsi_prev is not None else 0.0,
                "status": "買われすぎ" if rsi_now >= 70 else ("売られすぎ" if rsi_now <= 30 else "中立"),
                "series": rsi_series,
            }

    prev_hl = (prev_sentiment or {}).get("highLowDiff") or {}
    hl_series = list(prev_hl.get("series") or [])
    diff_now = int(high_total or 0) - int(low_total or 0)
    if not hl_series or hl_series[-1] != diff_now:
        hl_series.append(diff_now)
    sentiment["highLowDiff"] = {
        "highs": int(high_total or 0), "lows": int(low_total or 0), "diff": diff_now,
        "prevHighs": prev_hl.get("highs", int(high_total or 0)),
        "prevLows": prev_hl.get("lows", int(low_total or 0)),
        "series": hl_series[-40:],
    }

    if breadth and "touraku" in sentiment:
        sentiment["touraku"]["advancers"] = int(breadth.get("advancers") or 0)
        sentiment["touraku"]["decliners"] = int(breadth.get("decliners") or 0)

    return sentiment


# --- TDnet 適時開示＋PDF数字抽出 ---

def extract_pdf_text(pdf_url: str, max_pages: int = 2) -> str:
    if not pdf_url:
        return ""
    try:
        from pypdf import PdfReader
    except Exception:
        return ""
    try:
        res = safe_get(pdf_url, sleep_sec=0.15, timeout=10, retries=0)
        reader = PdfReader(io.BytesIO(res.content))
        parts = []
        for p in reader.pages[:max_pages]:
            txt = p.extract_text() or ""
            if txt:
                parts.append(txt)
        return normalize_symbols("\n".join(parts))
    except Exception:
        return ""


def summarize_tdnet_pdf(pdf_text: str, mode: str = "earnings") -> tuple:
    """PDF本文から具体的な数字を含む要点と、月次の場合は前年比％を抽出"""
    if not pdf_text:
        return "", 0.0
    lines = [re.sub(r"\s+", " ", ln).strip() for ln in pdf_text.splitlines() if len(ln.strip()) >= 8]
    if mode == "monthly":
        yoy = 0.0
        m_yoy = re.search(r"(?:既存店|全店)[^\n]{0,25}?(\d{2,3}(?:\.\d+)?)\s*%", pdf_text)
        if m_yoy:
            val = float(m_yoy.group(1))
            yoy = round(val - 100.0, 1) if val >= 50.0 else round(val, 1)
        picked = []
        for ln in lines:
            if re.search(r"\d", ln) and any(k in ln for k in ("既存店", "全店", "前年", "売上", "%")):
                if not any(ng in ln for ng in ("問い合わせ先", "電話番号", "代表取締役")):
                    picked.append(ln)
                    if len(picked) >= 2:
                        break
        summary = " / ".join(picked)
        return (summary[:120] + "…") if len(summary) > 120 else summary, yoy

    picked = []
    for ln in lines:
        if re.search(r"\d", ln) and any(k in ln for k in ("上方修正", "増配", "配当", "上限", "取得価額", "億円", "百万円", "営業利益", "経常利益", "純利益", "%")):
            if not any(ng in ln for ng in ("問い合わせ先", "電話番号", "コード番号", "代表者")):
                picked.append(ln)
                if len(picked) >= 2:
                    break
    summary = " / ".join(picked)
    return (summary[:120] + "…") if len(summary) > 120 else summary, 0.0


def fetch_tdnet_disclosures(now_jst: datetime):
    """TDnet当日一覧（最大5ページ＝500件）から好材料決算と月次速報を直接取得"""
    date_str = now_jst.strftime("%Y%m%d")
    earnings_cands, monthly_cands = [], []
    seen_urls = set()

    for page_no in range(1, 6):
        url = f"https://www.release.tdnet.info/inbs/I_list_{page_no:03d}_{date_str}.html"
        try:
            res = safe_get(url, sleep_sec=0.25, timeout=10, retries=0)
        except Exception:
            break
        soup = BeautifulSoup(res.text, "html.parser")
        rows = soup.select("table#main-list-table tr") or soup.select("table tr")
        if not rows:
            break

        for tr in rows:
            a = tr.select_one("a[href$='.pdf']")
            if not a:
                continue
            href = a.get("href", "").strip()
            pdf_url = href if href.startswith("http") else f"https://www.release.tdnet.info/inbs/{href}"
            if pdf_url in seen_urls:
                continue

            cols = [normalize_symbols(td.get_text(" ", strip=True)) for td in tr.select("td")]
            if len(cols) < 4:
                continue
            time_str = cols[0][:5]
            code = re.sub(r"[^0-9A-Z]", "", cols[1])[:4]
            name = cols[2].strip()
            title = normalize_symbols(a.get_text(" ", strip=True))
            if not code or len(code) != 4:
                continue

            tags = []
            if any(k in title for k in ("上方修正", "増額", "業績予想の修正")):
                tags.append("上方修正")
            if any(k in title for k in ("増配", "記念配", "特別配", "配当予想の修正")):
                tags.append("増配")
            if any(k in title for k in ("自己株式取得", "自己株式の取得", "自社株買い", "自己株式の消却")):
                tags.append("自社株買い")
            if tags and not any(ng in title for ng in ("下方修正", "減配", "無配", "中止", "終了", "取得状況")):
                seen_urls.add(pdf_url)
                earnings_cands.append({
                    "code": code,
                    "name": name,
                    "tags": tags,
                    "time": time_str,
                    "title": f"{name}：{title}",
                    "detail": "",
                    "url": pdf_url,
                    "marketCap": 0.0,
                    "marketCapLabel": "",
                    "price": "",
                    "pct": 0.0,
                })
                continue

            if any(k in title for k in ("月次", "既存店", "売上高", "売上速報", "営業概況")) and not any(ng in title for ng in ("訂正", "説明資料")):
                seen_urls.add(pdf_url)
                monthly_cands.append({
                    "code": code,
                    "name": name,
                    "period": f"{time_str} TDnet",
                    "yoyPct": 0.0,
                    "summary": title,
                    "url": pdf_url,
                })

    def enrich_earning(item):
        pdf_txt = extract_pdf_text(item["url"], max_pages=2)
        if "業績予想の修正" in item["title"] and "上方修正" not in item["title"]:
            if any(w in pdf_txt for w in ("下方修正", "減額")) and not any(w in pdf_txt for w in ("上方修正", "増額")):
                return None
        detail, _ = summarize_tdnet_pdf(pdf_txt, mode="earnings")
        item["detail"] = detail
        meta = fetch_stock_meta_for_code(item["code"])
        if meta:
            item["marketCap"] = meta.get("marketCap", 0.0)
            item["marketCapLabel"] = format_mcap_ja(item["marketCap"])
            item["price"] = meta.get("price", "")
            item["pct"] = meta.get("pct", 0.0)
        return item

    def enrich_monthly(item):
        pdf_txt = extract_pdf_text(item["url"], max_pages=1)
        detail, yoy = summarize_tdnet_pdf(pdf_txt, mode="monthly")
        item["yoyPct"] = yoy
        if detail:
            item["summary"] = f"{item['summary']}｜{detail}"
        return item

    with ThreadPoolExecutor(max_workers=6) as ex:
        enriched_e = [x for x in ex.map(enrich_earning, earnings_cands[:20]) if x is not None]
        enriched_m = list(ex.map(enrich_monthly, monthly_cands[:12]))

    large_caps = [x for x in enriched_e if x["marketCap"] >= 1e11]
    large_caps.sort(key=lambda x: x["marketCap"], reverse=True)
    final_e = (large_caps if large_caps else enriched_e)[:15]
    log_diag(f"OK TDnet取得: 好材料決算={len(final_e)}件 / 月次={len(enriched_m)}件")
    return final_e, enriched_m


# --- 複数ソース相場ニュース（マクロ経済・世界情勢・超大型ニュースを優先、手口やまとめ記事を除外） ---

NEWS_EXCLUDE_KEYWORDS = (
    "話題株ピックアップ", "【夕刊】", "【朝刊】", "【昼刊】", "【特集】",
    "動いた株・できた株", "本日の【", "明日の", "今週の", "来週の",
    "ダイジェスト", "まとめ", "一覧", "ランキング", "スケジュール",
    "注目トピックス", "材料株", "前場の注目", "後場の注目",
    "225オプション", "225先物", "先物ミニ", "手口情報", "権利行使価格",
    "ウエルスアドバイザー", "出来高変化率", "PTS", "銘柄レーダー",
    "きょうの株価材料", "テクニカル", "レーティング", "目標株価",
)


def is_informative_headline(title: str) -> bool:
    if not title or len(title) < 12:
        return False
    if any(ng in title for ng in NEWS_EXCLUDE_KEYWORDS):
        return False
    if title.count("、") >= 3 and not re.search(r"(\d|円|%|増|減|高|安|上|下|修正|増配|自社株|利上げ|利下げ|決算|金利|関税)", title):
        return False
    return True


def fetch_multi_source_news(yahoo_news):
    sources = [
        ("マクロ・日銀", "site:bloomberg.co.jp OR site:jp.reuters.com (日銀 OR FRB OR FOMC OR 利上げ OR 利下げ OR CPI OR GDP OR 金利 OR 為替) when:2d", 6),
        ("世界情勢", "site:nikkei.com OR site:jp.reuters.com OR site:bloomberg.co.jp (関税 OR トランプ OR 中国経済 OR 中東 OR ウクライナ OR G20 OR 米国株) when:2d", 6),
        ("日経", "site:nikkei.com (日経平均 OR 東証 OR 決算 OR 増配 OR 自社株買い OR M&A OR 半導体 OR AI) when:2d", 6),
        ("Bloomberg", "site:bloomberg.co.jp (日本株 OR 日経平均 OR トヨタ OR ソフトバンク OR ソニー OR エヌビディア OR 大型買収) when:2d", 5),
        ("株探", "site:kabutan.jp (日経平均 OR 上方修正 OR 増配 OR 自社株買い) when:2d", 4),
    ]
    now_jst = datetime.now(JST)
    collected = []
    seen_titles = set()

    for label, query, limit in sources:
        rss_url = f"https://news.google.com/rss/search?q={quote_plus(query)}&hl=ja&gl=JP&ceid=JP:ja"
        try:
            res = safe_get(rss_url, sleep_sec=0.25, timeout=10)
            root = ET.fromstring(res.content)
            count = 0
            for item in root.findall(".//item"):
                raw_title = normalize_symbols((item.findtext("title") or "").strip())
                link = (item.findtext("link") or "").strip()
                pub = (item.findtext("pubDate") or "").strip()
                if not raw_title or not link:
                    continue
                clean_title = re.sub(r"\s*-\s*[^-]+$", "", raw_title).strip()
                if not is_informative_headline(clean_title) or clean_title[:18] in seen_titles:
                    continue
                seen_titles.add(clean_title[:18])

                ts = 0.0
                time_str = "--:--"
                if pub:
                    try:
                        dt = parsedate_to_datetime(pub).astimezone(JST)
                        ts = dt.timestamp()
                        time_str = dt.strftime("%H:%M") if dt.date() == now_jst.date() else dt.strftime("%m/%d %H:%M")
                    except Exception:
                        pass

                collected.append({
                    "time": time_str,
                    "title": f"【{label}】{clean_title}",
                    "url": link,
                    "source": label,
                    "_ts": ts,
                })
                count += 1
                if count >= limit:
                    break
            log_diag(f"OK ニュース[{label}]: {count}件")
        except Exception as e:
            log_diag(f"WARN ニュース[{label}] 失敗: {e}")

    y_count = 0
    for yn in yahoo_news or []:
        t = (yn.get("title") or "").strip()
        if not is_informative_headline(t) or t[:18] in seen_titles:
            continue
        seen_titles.add(t[:18])
        t_str = yn.get("time") or "--:--"
        ts = now_jst.timestamp() - (y_count * 900)
        m_hm = re.match(r"^(\d{1,2}):(\d{2})$", t_str)
        if m_hm:
            try:
                dt = now_jst.replace(hour=int(m_hm.group(1)), minute=int(m_hm.group(2)), second=0, microsecond=0)
                if dt > now_jst:
                    dt = dt - timedelta(days=1)
                ts = dt.timestamp()
            except Exception:
                pass
        collected.append({
            "time": t_str,
            "title": f"【Yahoo】{t}",
            "url": yn.get("url") or "",
            "source": "Yahoo",
            "_ts": ts,
        })
        y_count += 1
        if y_count >= 3:
            break

    collected.sort(key=lambda x: x.get("_ts", 0.0), reverse=True)
    return [{"time": x["time"], "title": x["title"], "url": x["url"], "source": x["source"]} for x in collected[:25]]


def fetch_yahoo_jp_ranking(ranking_type: str, label: str, limit: int = 50, max_pages: int = 2):
    stocks, seen, total_count = [], set(), 0
    is_turnover = "tradingValue" in ranking_type
    extra_q = "&term=daily" if ranking_type in ("up", "down", "tradingValueHigh") else ""

    for page in range(1, max_pages + 1):
        url = f"https://finance.yahoo.co.jp/stocks/ranking/{ranking_type}?market=tokyo1{extra_q}&page={page}"
        try:
            html = safe_get(url, sleep_sec=0.4, timeout=12).text
        except Exception:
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
                    if ("code" in obj or "stockCode" in obj) and ("name" in obj or "stockName" in obj) and any(k in obj for k in ("price", "closePrice", "tradePrice", "displayPrice", "savePrice")):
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
                price_str = format_price_str(it.get("price") or it.get("closePrice") or it.get("tradePrice") or it.get("displayPrice") or it.get("savePrice"))
                if not name or not price_str:
                    continue
                pct_val = parse_float(str(it.get("priceChangeRate") or it.get("changeRate") or it.get("percentChange") or 0), 0.0)
                tv_oku = 0
                if is_turnover:
                    tv_raw = parse_float(str(it.get("tradingValue") or it.get("value") or 0), 0.0)
                    tv_oku = int(round(tv_raw / 1e8)) if tv_raw >= 1e8 else (int(round(tv_raw / 1e5)) if tv_raw >= 1e5 else 0)
                seen.add(code)
                stocks.append({"code": code, "name": name.replace("(株)", "").strip(), "market": "P", "sector": "東証プライム", "price": price_str, "pct": round(pct_val, 2), "turnoverOku": tv_oku})
                added += 1
                if len(stocks) >= limit:
                    return stocks, max(total_count, len(stocks))

        if added == 0:
            soup = BeautifulSoup(html, "html.parser")
            if page == 1 and total_count == 0:
                m_tot = re.search(r"全\s*([\d,]+)\s*件|([\d,]+)\s*件中", normalize_symbols(soup.get_text(" ", strip=True)))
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
                pct_m = re.search(r"([+-]?\d+(?:\.\d+)?)\s*%", row_txt)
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
                stocks.append({"code": code, "name": a.get_text(" ", strip=True).replace("(株)", "").strip(), "market": "P", "sector": "東証プライム", "price": price_str, "pct": round(float(pct_m.group(1)) if pct_m else 0.0, 2), "turnoverOku": 0})
                added += 1
                if len(stocks) >= limit:
                    return stocks, max(total_count, len(stocks))
        if added == 0:
            break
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
        try:
            r = requests.get(f"https://query1.finance.yahoo.com/v8/finance/chart/{code}.T?range=2d&interval=1d", headers={"User-Agent": HEADERS["User-Agent"], "Accept": "application/json"}, timeout=6)
            if r.status_code == 200:
                res_list = r.json().get("chart", {}).get("result") or []
                if res_list:
                    meta = res_list[0].get("meta") or {}
                    price, prev = meta.get("regularMarketPrice"), meta.get("chartPreviousClose") or meta.get("previousClose")
                    if price is not None and prev is not None and float(prev) > 0:
                        item["pct"] = round((float(price) - float(prev)) / float(prev) * 100.0, 2)
        except Exception:
            pass
        return item

    with ThreadPoolExecutor(max_workers=8) as ex:
        return list(ex.map(fetch_one, items))


def fetch_stock_meta_for_code(code: str):
    if not code or not re.match(r"^[0-9A-Z]{4}$", code):
        return {}
    meta_out = {"marketCap": 0.0, "price": "", "pct": 0.0}
    try:
        r = requests.get(f"https://query1.finance.yahoo.com/v8/finance/chart/{code}.T?range=2d&interval=1d", headers={"User-Agent": HEADERS["User-Agent"], "Accept": "application/json"}, timeout=6)
        if r.status_code == 200:
            res_list = r.json().get("chart", {}).get("result") or []
            if res_list:
                m = res_list[0].get("meta") or {}
                price, prev = m.get("regularMarketPrice"), m.get("chartPreviousClose") or m.get("previousClose")
                if price is not None:
                    meta_out["price"] = format_price_str(price)
                if price is not None and prev is not None and float(prev) > 0:
                    meta_out["pct"] = round((float(price) - float(prev)) / float(prev) * 100.0, 2)
    except Exception:
        pass
    try:
        r = requests.get(f"https://finance.yahoo.co.jp/quote/{code}.T", headers=HEADERS, timeout=8)
        if r.status_code == 200:
            m_cap = re.search(r"時価総額[^\d]{0,15}([\d,]+)\s*百万円", normalize_symbols(BeautifulSoup(r.text, "html.parser").get_text(" ", strip=True)))
            if m_cap:
                meta_out["marketCap"] = float(m_cap.group(1).replace(",", "")) * 1e6
    except Exception:
        pass
    return meta_out


def fetch_yahoo_fallback_good_earnings():
    candidates, seen = [], set()
    for url in ("https://finance.yahoo.co.jp/news/kessan", "https://finance.yahoo.co.jp/news/stocks"):
        try:
            soup = BeautifulSoup(safe_get(url, sleep_sec=0.3, timeout=10).text, "html.parser")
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
                if not tags or any(ng in title for ng in ("至らず", "見送り", "下方修正", "減配")):
                    continue
                seen.add(full_url)
                cm = re.search(r"[<＜【\[（(]([0-9A-Z]{4})[>＞】\]）)]", title)
                tm = re.search(r"(\d{1,2}/\d{1,2}\s+\d{1,2}:\d{2}|\d{1,2}:\d{2})", a.parent.get_text(" ", strip=True) if a.parent else "")
                candidates.append({"code": cm.group(1) if cm else "", "name": title.split("、")[0].split("が")[0][:20], "tags": tags, "time": tm.group(1) if tm else "", "title": title, "detail": "", "url": full_url, "marketCap": 0.0, "marketCapLabel": "", "price": "", "pct": 0.0})
        except Exception:
            continue
    return candidates[:10]


ACTIVIST_KEYWORDS = [
    "旧村上", "村上ファンド", "シティインデックス", "南青山", "レノ", "エフィッシモ",
    "オアシス", "ダルトン", "ストラテジックキャピタル", "3Dインベストメント", "シルチェスター",
    "バリューアクト", "エリオット", "ファラロン", "ひびき・パース", "アクティビスト",
    "物言う株主", "大量保有", "変更報告書", "5％超", "5%超", "買い増し"
]


def fetch_activist_holdings():
    results, seen = [], set()
    for url in ("https://finance.yahoo.co.jp/news/bus_all", "https://finance.yahoo.co.jp/news/stocks", "https://finance.yahoo.co.jp/news/market"):
        try:
            soup = BeautifulSoup(safe_get(url, sleep_sec=0.3, timeout=10).text, "html.parser")
            for a in soup.select("a[href*='/news/detail/']"):
                title = normalize_symbols(a.get_text(" ", strip=True))
                href = a.get("href", "").strip()
                if not title or len(title) < 8:
                    continue
                full_url = href if href.startswith("http") else f"https://finance.yahoo.co.jp{href}"
                if full_url in seen:
                    continue
                if any(k in title for k in ACTIVIST_KEYWORDS) and any(w in title for w in ("保有", "買い増し", "買増", "%", "取得", "提案", "報告")):
                    seen.add(full_url)
                    tm = re.search(r"(\d{1,2}/\d{1,2}\s+\d{1,2}:\d{2}|\d{1,2}:\d{2})", a.parent.get_text(" ", strip=True) if a.parent else "")
                    results.append({"time": tm.group(1) if tm else "", "title": title, "url": full_url, "source": "Yahoo!ファイナンス"})
        except Exception:
            continue
    return results[:15]


SECTOR_ALIASES = [
    ("水産・農林業", ["水産・農林業"]), ("鉱業", ["鉱業"]), ("建設業", ["建設業"]),
    ("食料品", ["食料品"]), ("繊維製品", ["繊維製品", "繊維業"]), ("パルプ・紙", ["パルプ・紙"]),
    ("化学", ["化学工業", "化学"]), ("医薬品", ["医薬品"]), ("石油・石炭", ["石油・石炭製品", "石油・石炭"]),
    ("ゴム製品", ["ゴム製品"]), ("ガラス・土石", ["ガラス・土石製品", "ガラス・土石"]), ("鉄鋼", ["鉄鋼"]),
    ("非鉄金属", ["非鉄金属"]), ("金属製品", ["金属製品"]), ("機械", ["機械"]),
    ("電気機器", ["電気機器"]), ("輸送用機器", ["輸送用機器"]), ("精密機器", ["精密機器"]),
    ("その他製品", ["その他製品"]), ("電気・ガス", ["電力・ガス業", "電気・ガス"]), ("陸運業", ["陸運業"]),
    ("海運業", ["海運業"]), ("空運業", ["空運業"]), ("倉庫・運輸", ["倉庫・運輸関連業", "倉庫・運輸"]),
    ("情報・通信業", ["情報・通信業"]), ("卸売業", ["卸売業"]), ("小売業", ["小売業"]),
    ("銀行業", ["銀行業"]), ("証券・商品", ["証券・商品", "証券業"]), ("保険業", ["保険業"]),
    ("その他金融業", ["その他金融業"]), ("不動産業", ["不動産業"]), ("サービス業", ["サービス業"]),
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
            if m_kabu and -25.0 <= float(m_kabu.group(1)) <= 25.0:
                val = float(m_kabu.group(1))
                break
        if val is not None:
            found.append({"name": canonical, "pct": round(val, 2)})
    found.sort(key=lambda x: x["pct"], reverse=True)
    return found


def fetch_yahoo_jp_news_and_sectors():
    news_items, monthly_reports, sectors = [], [], []
    breadth = None
    seen_urls = set()
    kabutan_sector_urls, fisco_sector_urls = [], []

    for lurl in ("https://finance.yahoo.co.jp/news/market", "https://finance.yahoo.co.jp/news/market?page=2", "https://finance.yahoo.co.jp/news/stocks"):
        try:
            soup = BeautifulSoup(safe_get(lurl, sleep_sec=0.35, timeout=12).text, "html.parser")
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
                tm = re.search(r"(\d{1,2}:\d{2})", a.parent.get_text(" ", strip=True) if a.parent else "")
                time_str = tm.group(1) if tm else ""
                if "【業種】騰落ランキング" in title:
                    kabutan_sector_urls.append(href)
                elif "東証業種別ランキング" in title:
                    fisco_sector_urls.append(href)
                if len(news_items) < 20:
                    news_items.append({"time": time_str, "title": title, "url": href})
                if any(k in title for k in ("月次", "既存店", "全店売上", "月度売上")) and len(monthly_reports) < 10:
                    cm = re.search(r"[<＜【\[]([0-9A-Z]{4})[>＞】\]]", title)
                    yoy_m = re.search(r"([+-]?\d+(?:\.\d+)?)\s*%", title)
                    monthly_reports.append({"code": cm.group(1) if cm else "----", "name": title.split("、")[0][:24], "period": (time_str + " 配信").strip(), "yoyPct": float(yoy_m.group(1)) if yoy_m else 0.0, "summary": title, "url": href})
        except Exception:
            continue

    for art_url in kabutan_sector_urls[:2]:
        try:
            art_txt = normalize_symbols(BeautifulSoup(safe_get(art_url, sleep_sec=0.35, timeout=12).text, "html.parser").get_text("\n", strip=True))
            if not breadth:
                bm = re.search(r"値上がり:\s*([\d,]+)\s*銘柄.*?値下がり:\s*([\d,]+)\s*銘柄(?:.*?変わらず他?:\s*([\d,]+)\s*銘柄)?", art_txt, re.S)
                if bm:
                    adv, dec = int(bm.group(1).replace(",", "")), int(bm.group(2).replace(",", ""))
                    unc = int(bm.group(3).replace(",", "")) if bm.group(3) else max(0, 1546 - adv - dec)
                    breadth = {"advancers": adv, "decliners": dec, "unchanged": unc, "turnoverTrillion": f"対象: {adv + dec + unc:,}銘柄"}
            if len(sectors) < 25:
                parsed = parse_sectors_from_text(art_txt)
                if len(parsed) > len(sectors):
                    sectors = parsed
            if breadth and len(sectors) >= 30:
                break
        except Exception:
            continue

    if len(sectors) < 30:
        for art_url in fisco_sector_urls[:2]:
            try:
                parsed = parse_sectors_from_text(normalize_symbols(BeautifulSoup(safe_get(art_url, sleep_sec=0.35, timeout=12).text, "html.parser").get_text("\n", strip=True)))
                if len(parsed) > len(sectors):
                    sectors = parsed
                if len(sectors) >= 30:
                    break
            except Exception:
                continue

    return news_items, sectors, breadth, monthly_reports


def load_previous_json(path: Path):
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def main():
    out_path = Path("daily-market.json")
    prev = load_previous_json(out_path)
    prev_indices = {i.get("code"): i for i in (prev.get("indices") or []) if isinstance(i, dict)}

    now = datetime.now(JST)
    w = WEEKDAYS_JA[now.weekday()]

    pw_ext, topix_pw = fetch_with_playwright_indicators()

    nk = fetch_yahoo_api_index("^N225", "0000", "日経平均株価") or prev_indices.get("0000")
    topix = topix_pw or fetch_yahoo_api_index("^TOPX", "0010", "TOPIX") or fetch_yahoo_api_index("1306.T", "0010", "TOPIX連動ETF") or prev_indices.get("0010")
    growth = fetch_yahoo_api_index("2516.T", "0012", "東証グロース250ETF") or prev_indices.get("0012")
    usdjpy = fetch_yahoo_api_index("JPY=X", "0950", "ドル / 円") or prev_indices.get("0950")
    indices = [x for x in (nk, topix, growth, usdjpy) if x]

    yahoo_news, sectors, breadth, yahoo_monthly = fetch_yahoo_jp_news_and_sectors()
    multi_news = fetch_multi_source_news(yahoo_news)
    if len(sectors) < 10 and prev.get("sectors"):
        sectors = prev["sectors"]
    if not breadth and prev.get("breadth"):
        breadth = prev["breadth"]

    tdnet_earnings, tdnet_monthly = fetch_tdnet_disclosures(now)
    good_earnings = tdnet_earnings if tdnet_earnings else fetch_yahoo_fallback_good_earnings()
    monthly = tdnet_monthly if tdnet_monthly else yahoo_monthly

    activist_holdings = fetch_activist_holdings()

    gainers, _ = fetch_yahoo_jp_ranking("up", "値上がり率", limit=15, max_pages=1)
    losers, _ = fetch_yahoo_jp_ranking("down", "値下がり率", limit=15, max_pages=1)
    new_highs, high_total = fetch_yahoo_jp_ranking("yearToDateHigh", "年初来高値", limit=60, max_pages=2)
    new_lows, low_total = fetch_yahoo_jp_ranking("yearToDateLow", "年初来安値", limit=60, max_pages=2)
    turnover_top, _ = fetch_yahoo_jp_ranking("tradingValueHigh", "売買代金", limit=20, max_pages=1)

    gainers = enrich_change_pct(gainers, "値上がり率")
    losers = enrich_change_pct(losers, "値下がり率")
    new_highs = enrich_change_pct(new_highs, "年初来高値")
    new_lows = enrich_change_pct(new_lows, "年初来安値")
    turnover_top = enrich_change_pct(turnover_top, "売買代金")

    prev_hl = prev.get("highLow") or {}
    if not new_highs and prev_hl.get("highs"):
        new_highs, high_total = prev_hl["highs"], prev_hl.get("highTotal", len(prev_hl["highs"]))
    if not new_lows and prev_hl.get("lows"):
        new_lows, low_total = prev_hl["lows"], prev_hl.get("lowTotal", len(prev_hl["lows"]))

    sentiment = compute_sentiment_indicators(nk, topix, breadth, high_total, low_total, prev.get("sentiment"), pw_ext)

    payload = {
        "patchVersion": 41,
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
        "highLow": {"highTotal": high_total, "lowTotal": low_total, "highs": new_highs, "lows": new_lows},
        "turnoverTop": turnover_top if turnover_top else prev.get("turnoverTop", []),
        "news": multi_news if multi_news else prev.get("news", []),
        "diagnostics": DIAGNOSTICS[-25:],
    }
    if breadth:
        payload["breadth"] = breadth

    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Saved {out_path} ({payload['updatedAt']}) v41 earnings={len(good_earnings)} monthly={len(monthly)} news={len(multi_news)}")


if __name__ == "__main__":
    main()
