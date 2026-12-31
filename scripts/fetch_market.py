#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
日本株マーケットダッシュボード 日次データ自動取得スクリプト (v57)
- 大量保有（5%ルール・アクティビスト）の取得精度を4段構成へ刷新：
  1) 株探「会社開示情報」(https://kabutan.jp/disclosures/) を最大5ページ走査し、大量保有報告書・変更報告書・主要株主異動の適時開示を抽出＋PDF本文(tdnet-pdf.kabutan.jp)から株主名・保有比率・アクティビスト判定を自動解析
  2) 株探「市場ニュース 5％カテゴリ」を Playwright実クリック ＋ s.kabutan.jp(category_org_id=12) / kabutan.jp/news/?category=12 の両経路で取得し、各記事詳細から提出者・共同保有者・前回→今回比率・義務発生日を精密抽出
  3) Google News RSS の株探5%ルール記事（直近10日）＋ Yahoo!ファイナンスのアクティビスト関連速報で漏れを補完
  4) 連休・休場日を挟んでも空にならないよう最大14日分を保持し、時価総額1,000億円以上の報告は「今日のトピック」にも自動統合
- 主要指数4枠目は「S&P 500 (^GSPC)」・地合い15指標（日米10年債・ドル円・金・原油含む）
- 大きく動いた銘柄の「材料・ニュース」5ソース横断探索・モメンタムスコア TOP5・売買代金ランキング（株探）・東証33業種・月次統合
"""

import io
import json
import math
import re
import time
import unicodedata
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

SECTOR_ALIASES = [
    ("水産・農林業", ["水産・農林業", "水産農林"]),
    ("鉱業", ["鉱業"]),
    ("建設業", ["建設業"]),
    ("食料品", ["食料品"]),
    ("繊維製品", ["繊維製品", "繊維業"]),
    ("パルプ・紙", ["パルプ・紙", "パルプ紙"]),
    ("化学", ["化学工業", "化学"]),
    ("医薬品", ["医薬品"]),
    ("石油・石炭", ["石油・石炭製品", "石油・石炭", "石油石炭"]),
    ("ゴム製品", ["ゴム製品"]),
    ("ガラス・土石", ["ガラス・土石製品", "ガラス・土石", "ガラス土石", "ガラス土"]),
    ("鉄鋼", ["鉄鋼"]),
    ("非鉄金属", ["非鉄金属"]),
    ("金属製品", ["金属製品"]),
    ("機械", ["機械"]),
    ("電気機器", ["電気機器"]),
    ("輸送用機器", ["輸送用機器", "輸送機器"]),
    ("精密機器", ["精密機器"]),
    ("その他製品", ["その他製品", "他製品"]),
    ("電気・ガス", ["電気・ガス業", "電力・ガス業", "電気・ガス", "電気ガス"]),
    ("陸運業", ["陸運業"]),
    ("海運業", ["海運業"]),
    ("空運業", ["空運業"]),
    ("倉庫・運輸", ["倉庫・運輸関連業", "倉庫・運輸", "倉庫運輸"]),
    ("情報・通信業", ["情報・通信業", "情報通信"]),
    ("卸売業", ["卸売業"]),
    ("小売業", ["小売業"]),
    ("銀行業", ["銀行業"]),
    ("証券・商品", ["証券・商品先物取引業", "証券・商品", "証券先物", "証券業"]),
    ("保険業", ["保険業"]),
    ("その他金融業", ["その他金融業", "他金融"]),
    ("不動産業", ["不動産業"]),
    ("サービス業", ["サービス業", "サービス"]),
]

SESSION = requests.Session()
SESSION.headers.update(HEADERS)
DIAGNOSTICS = []
META_CACHE = {}
CHART_CACHE = {}
TDNET_BY_CODE = {}


def log_diag(msg: str):
    print(msg, flush=True)
    DIAGNOSTICS.append(msg)


def safe_get(url: str, sleep_sec: float = 0.25, timeout: int = 12, retries: int = 1, extra_headers=None):
    last_err = None
    for attempt in range(retries + 1):
        if sleep_sec > 0:
            time.sleep(sleep_sec * (attempt + 1))
        try:
            res = SESSION.get(url, timeout=timeout, headers=extra_headers)
            if res.status_code in (429, 500, 502, 503, 504) and attempt < retries:
                time.sleep(1.5 * (attempt + 1))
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
        val = mcap_yen / 1e12
        return f"{val:.2f}兆円" if val < 10 else f"{val:.1f}兆円"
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


def find_col(headers, keywords, exclude=None):
    exclude = exclude or []
    for idx, h in enumerate(headers):
        h_norm = h.replace(" ", "").replace("　", "")
        if any(ex in h_norm for ex in exclude):
            continue
        if any(kw in h_norm for kw in keywords):
            return idx
    return None


def extract_pct_from_yahoo_item(it: dict, ranking_type: str = "") -> float:
    """Yahoo!ファイナンスJSON要素から前日比％を網羅的に抽出・逆算"""
    if not isinstance(it, dict):
        return 0.0

    # 1. 前日比（円）と符号ヒント
    chg_num = 0.0
    for ck in ("changePrice", "priceChange", "dayChange", "netChange", "diff"):
        cv = it.get(ck)
        if cv is not None and not isinstance(cv, (dict, list)) and str(cv).strip() not in ("", "-", "--", "---"):
            parsed = parse_float(str(cv), 0.0)
            if parsed != 0.0:
                chg_num = parsed
                break
    sign_hint = str(
        it.get("priceChangeSign") or it.get("changeSign") or it.get("upDown") or it.get("changePriceSign") or ""
    ).lower()
    is_neg = (chg_num < 0) or (sign_hint in ("-", "minus", "down")) or (ranking_type == "down")

    # 2. 率キーの直接抽出
    val = 0.0
    preferred_keys = (
        "changePriceRate", "priceChangeRate", "changeRate", "percentChange",
        "fluctuationRate", "dayChangeRate", "priceChangePercent", "rate",
        "changeRatio", "upDownRate", "ratio", "pct",
    )
    for k in preferred_keys:
        v = it.get(k)
        if v is not None and not isinstance(v, (dict, list)) and str(v).strip() not in ("", "-", "--", "---"):
            parsed = parse_float(str(v), 0.0)
            if parsed != 0.0 and -60.0 <= parsed <= 100.0:
                val = parsed
                break

    # 3. ネスト辞書内を探索
    if val == 0.0:
        for v in it.values():
            if isinstance(v, dict):
                for sk in preferred_keys:
                    sv = v.get(sk)
                    if sv is not None and not isinstance(sv, (dict, list)) and str(sv).strip() not in ("", "-", "--", "---"):
                        parsed = parse_float(str(sv), 0.0)
                        if parsed != 0.0 and -60.0 <= parsed <= 100.0:
                            val = parsed
                            break
                if val != 0.0:
                    break

    # 4. 現在値と前日終値（または前日比円）から逆算
    price_raw = it.get("price") or it.get("closePrice") or it.get("tradePrice") or it.get("displayPrice") or it.get("savePrice")
    p = parse_float(str(price_raw or ""), 0.0)
    if val == 0.0 and p > 0:
        for pk in ("previousPrice", "previousClose", "prevClose", "previousClosePrice", "basePrice"):
            pv = it.get(pk)
            if pv is not None:
                prev_p = parse_float(str(pv), 0.0)
                if prev_p > 0 and prev_p != p:
                    val = ((p - prev_p) / prev_p) * 100.0
                    break
    if val == 0.0 and p > 0 and chg_num != 0.0:
        prev_p = p - chg_num
        if prev_p > 0:
            val = (chg_num / prev_p) * 100.0

    if val > 0 and is_neg:
        val = -val
    return round(val, 2)


def extract_html_table_pct_map(soup: BeautifulSoup, ranking_type: str = ""):
    """HTMLテーブル／リスト各行から {code: pct} と {code: turnoverOku} を直接抽出"""
    pct_map = {}
    tv_map = {}
    pct_re = re.compile(r"([+-]?\d+(?:\.\d+)?)\s*%")

    for row in soup.select("table tr, li"):
        links = row.select("a[href*='/quote/']")
        if not links or (row.name == "li" and len(links) > 2):
            continue
        a = links[0]
        cm = re.search(r"/quote/([0-9A-Z]{4})", a.get("href", ""))
        if not cm:
            continue
        code = cm.group(1)

        found_pct = None
        cells = row.select("td") if row.name == "tr" else row.select("span, div")
        for cell in cells:
            txt = normalize_symbols(cell.get_text(" ", strip=True))
            if "%" not in txt or len(txt) > 30:
                continue
            m = pct_re.search(txt)
            if m:
                v = float(m.group(1))
                if -60.0 <= v <= 100.0:
                    if ranking_type == "down" and v > 0:
                        v = -v
                    found_pct = round(v, 2)
                    break

        if found_pct is not None and code not in pct_map:
            pct_map[code] = found_pct

        if "tradingValue" in ranking_type and code not in tv_map:
            row_txt = normalize_symbols(row.get_text(" ", strip=True))
            m_sen = re.search(r"([\d,]+)\s*千円", row_txt)
            m_hyaku = re.search(r"([\d,]+)\s*百万円", row_txt)
            if m_hyaku:
                tv_map[code] = int(round(float(m_hyaku.group(1).replace(",", "")) / 100.0))
            elif m_sen:
                tv_map[code] = int(round(float(m_sen.group(1).replace(",", "")) / 100000.0))

    return pct_map, tv_map


def fetch_chart_history(code: str, sleep_sec: float = 0.22):
    """
    Yahoo Finance 1か月日足APIから最新の株価・前日比％・5日騰落率・直近売買代金系列を一括取得。
    429レート制限対策（ウェイト＋query1/query2ローテーション＋バックオフ）を組み込み。
    """
    if not code or not re.match(r"^[0-9A-Z]{4}$", code):
        return None
    if code in CHART_CACHE:
        return CHART_CACHE[code]

    hosts = ("query1.finance.yahoo.com", "query2.finance.yahoo.com")
    start_h = sum(ord(c) for c in code) % 2

    for attempt in range(3):
        if sleep_sec > 0:
            time.sleep(sleep_sec * (attempt + 1))
        host = hosts[(start_h + attempt) % 2]
        url = f"https://{host}/v8/finance/chart/{code}.T?range=1mo&interval=1d"
        try:
            r = requests.get(
                url,
                headers={
                    "User-Agent": HEADERS["User-Agent"],
                    "Accept": "application/json",
                    "Referer": "https://finance.yahoo.com/",
                },
                timeout=8,
            )
            if r.status_code == 429:
                time.sleep(1.5 * (attempt + 1))
                continue
            if r.status_code != 200:
                continue

            res_list = r.json().get("chart", {}).get("result") or []
            if not res_list:
                continue
            res0 = res_list[0]
            meta = res0.get("meta") or {}
            reg_price = meta.get("regularMarketPrice")
            reg_time = meta.get("regularMarketTime")
            reg_vol = meta.get("regularMarketVolume")

            timestamps = res0.get("timestamp") or []
            q0 = ((res0.get("indicators") or {}).get("quote") or [{}])[0]
            closes = q0.get("close") or []
            volumes = q0.get("volume") or []

            daily_map = {}
            for ts, cl, vo in zip(timestamps, closes, volumes):
                if ts is None or cl is None:
                    continue
                d_str = datetime.fromtimestamp(ts, JST).strftime("%Y-%m-%d")
                daily_map[d_str] = {
                    "date": d_str,
                    "close": float(cl),
                    "volume": float(vo or 0.0),
                }
            daily_list = [daily_map[k] for k in sorted(daily_map.keys())]
            if not daily_list and reg_price is None:
                continue

            if reg_price is not None and float(reg_price) > 0:
                reg_date = datetime.fromtimestamp(reg_time, JST).strftime("%Y-%m-%d") if reg_time else (
                    daily_list[-1]["date"] if daily_list else datetime.now(JST).strftime("%Y-%m-%d")
                )
                if daily_list and daily_list[-1]["date"] == reg_date:
                    daily_list[-1]["close"] = float(reg_price)
                    if reg_vol is not None and float(reg_vol) > daily_list[-1]["volume"]:
                        daily_list[-1]["volume"] = float(reg_vol)
                elif not daily_list or reg_date > daily_list[-1]["date"]:
                    daily_list.append({
                        "date": reg_date,
                        "close": float(reg_price),
                        "volume": float(reg_vol or 0.0),
                    })

            price_f = daily_list[-1]["close"]
            prev_f = daily_list[-2]["close"] if len(daily_list) >= 2 else None
            if prev_f is None:
                for pk in ("regularMarketPreviousClose", "previousClose", "chartPreviousClose"):
                    pv = meta.get(pk)
                    if pv is not None and float(pv) > 0:
                        prev_f = float(pv)
                        break

            pct_1d = round((price_f - prev_f) / prev_f * 100.0, 2) if (prev_f and prev_f > 0) else 0.0
            pct_5d = None
            if len(daily_list) >= 6 and daily_list[-6]["close"] > 0:
                pct_5d = round((price_f - daily_list[-6]["close"]) / daily_list[-6]["close"] * 100.0, 2)

            result = {
                "price": format_price_str(price_f),
                "priceNum": price_f,
                "pct": pct_1d,
                "pct5d": pct_5d,
                "daily": daily_list[-10:],
            }
            CHART_CACHE[code] = result
            return result
        except Exception:
            continue

    # 最終フォールバック：Yahoo!ファイナンス日本の個別銘柄ページから前日比％を抽出
    try:
        r = requests.get(f"https://finance.yahoo.co.jp/quote/{code}.T", headers=HEADERS, timeout=7)
        if r.status_code == 200:
            txt = normalize_symbols(BeautifulSoup(r.text, "html.parser").get_text(" ", strip=True))
            m = re.search(r"前日比\s*([+-]?[\d,]+(?:\.\d+)?)\s*\(\s*([+-]?\d+(?:\.\d+)?)\s*%\s*\)", txt)
            if m:
                pct_fb = round(float(m.group(2)), 2)
                result = {"price": "", "priceNum": 0.0, "pct": pct_fb, "pct5d": None, "daily": []}
                CHART_CACHE[code] = result
                return result
    except Exception:
        pass

    return None


# --- モメンタムスコア TOP5 計算ロジック ---

ETF_REIT_NAME_KW = (
    "ETF", "ETN", "REIT", "リート", "投資法人", "インデックス", "レバレッジ",
    "インバース", "ダブルブル", "ベア", "NEXT FUNDS", "MAXIS", "iシェアーズ",
    "グローバルX", "GX", "One ETF", "NF", "上場", "日経レバ", "日経平均",
    "TOPIX", "S&P500", "NASDAQ", "米国債", "金価格", "原油", "純金", "純銀",
)


def is_etf_or_reit(code: str, name: str) -> bool:
    """ETF・ETN・REIT・インフラファンド等を除外（個別銘柄のみを対象とする）"""
    if not code:
        return True
    n_up = normalize_symbols(name or "").upper()
    if any(k.upper() in n_up for k in ETF_REIT_NAME_KW):
        return True
    if code.isdigit():
        c_num = int(code)
        if (
            (1300 <= c_num <= 1399)
            or (1470 <= c_num <= 1499)
            or (1540 <= c_num <= 1699)
            or (2030 <= c_num <= 2099)
            or (2510 <= c_num <= 2649)
            or (8951 <= c_num <= 8987)
            or (9280 <= c_num <= 9289)
        ):
            return True
    return False


def compute_momentum_top5(now_jst: datetime, turnover_pool, gainers, losers):
    """
    モメンタムスコア TOP5 を算出：
    - 対象：東証全市場の売買代金上位からETF・REIT等を除外した個別銘柄50社
    - 必須条件：本日の売買代金 > 直近5日平均（売買代金の増加）
    - スコア：増加幅40% + 継続性25% + 株価モメンタム35%
    - 条件クリアが5件に満たない場合は、スコア上位で補完（cleared=False / 参考表示）
    """
    candidates = []
    seen = set()

    def add_pool(lst):
        for it in lst or []:
            code = str(it.get("code") or "").strip()
            name = str(it.get("name") or "").strip()
            if not re.match(r"^[0-9A-Z]{4}$", code) or code in seen:
                continue
            if is_etf_or_reit(code, name):
                continue
            seen.add(code)
            candidates.append(dict(it))
            if len(candidates) >= 50:
                return

    add_pool(turnover_pool)
    if len(candidates) < 50:
        add_pool(gainers)
    if len(candidates) < 50:
        mc_sorted = sorted(
            [
                {
                    "code": c,
                    "name": m.get("name", ""),
                    "price": m.get("price", ""),
                    "pct": m.get("pct", 0.0),
                    "marketCap": m.get("marketCap", 0.0),
                    "market": m.get("market", "P"),
                    "turnoverOku": 0,
                    "turnoverYen": 0.0,
                }
                for c, m in META_CACHE.items()
                if m.get("name") and m.get("marketCap", 0.0) >= 1e11
            ],
            key=lambda x: x["marketCap"],
            reverse=True,
        )
        add_pool(mc_sorted)

    codes = [c["code"] for c in candidates]
    with ThreadPoolExecutor(max_workers=3) as ex:
        list(ex.map(lambda c: fetch_chart_history(c, sleep_sec=0.18), codes))

    today_str = now_jst.strftime("%Y-%m-%d")
    is_premarket = (now_jst.hour < 9)
    scored = []

    for it in candidates:
        code = it["code"]
        hist = CHART_CACHE.get(code)
        daily = (hist or {}).get("daily") or []

        pct_from_it = it.get("pct")
        pct1 = float(
            pct_from_it
            if (pct_from_it not in (None, 0, 0.0))
            else ((hist or {}).get("pct") if (hist and hist.get("pct") is not None) else 0.0)
        )
        pct5 = (hist or {}).get("pct5d")
        price_str = it.get("price") or (hist or {}).get("price") or ""

        today_tv_yen = 0.0
        prev5_tvs = []

        if len(daily) >= 5:
            last_row = daily[-1]
            if is_premarket and last_row["date"] < today_str:
                today_tv_yen = 0.0
                prev5_rows = daily[-5:]
            else:
                rank_tv_yen = float(it.get("turnoverYen") or 0.0)
                if rank_tv_yen <= 0 and float(it.get("turnoverOku") or 0.0) > 0:
                    rank_tv_yen = float(it.get("turnoverOku")) * 1e8
                est_tv = last_row["close"] * last_row["volume"]
                today_tv_yen = rank_tv_yen if rank_tv_yen > 0 else est_tv

                if last_row["date"] >= today_str and len(daily) >= 6:
                    prev5_rows = daily[-6:-1]
                elif len(daily) >= 6 and est_tv > 0 and today_tv_yen > 0 and abs(est_tv - today_tv_yen) / max(est_tv, today_tv_yen) < 0.25:
                    prev5_rows = daily[-6:-1]
                else:
                    prev5_rows = daily[-5:]

            prev5_tvs = [r["close"] * r["volume"] for r in prev5_rows if r["close"] > 0 and r["volume"] > 0]

        avg5_tv_yen = (sum(prev5_tvs) / len(prev5_tvs)) if prev5_tvs else 0.0
        tv_ratio = (today_tv_yen / avg5_tv_yen) if (today_tv_yen > 0 and avg5_tv_yen > 0) else None
        cleared = bool(today_tv_yen > 0 and avg5_tv_yen > 0 and today_tv_yen > avg5_tv_yen)

        # 1) 増加幅スコア (0〜100 × 40%)
        if tv_ratio is not None and tv_ratio > 1.0:
            inc_raw = min(100.0, math.log2(tv_ratio) * 100.0)
        else:
            inc_raw = 0.0

        # 2) 継続性スコア (0〜100 × 25%)
        cont_raw = 0.0
        if prev5_tvs and len(prev5_tvs) >= 4:
            series_tv = list(prev5_tvs)
            if today_tv_yen > 0:
                series_tv.append(today_tv_yen)
            inc_days = sum(1 for j in range(1, len(series_tv)) if series_tv[j] > series_tv[j - 1])
            step_cnt = max(1, len(series_tv) - 1)
            day_score = (inc_days / step_cnt) * 60.0
            recent_avg = sum(series_tv[-2:]) / 2.0
            earlier_avg = sum(series_tv[:-2]) / max(1, len(series_tv) - 2)
            trend_ratio = (recent_avg / earlier_avg) if earlier_avg > 0 else 1.0
            trend_score = max(0.0, min(40.0, (trend_ratio - 0.85) * 45.0))
            cont_raw = min(100.0, day_score + trend_score)

        # 3) 株価モメンタムスコア (0〜100 × 35%)
        if pct5 is not None:
            m_val = pct1 * 0.40 + float(pct5) * 0.60
        else:
            m_val = pct1
        price_raw = max(0.0, min(100.0, 50.0 + 50.0 * math.tanh(m_val / 14.0)))

        total_score = round(inc_raw * 0.40 + cont_raw * 0.25 + price_raw * 0.35, 1)
        mc = float(it.get("marketCap") or (META_CACHE.get(code) or {}).get("marketCap") or 0.0)

        scored.append({
            "code": code,
            "name": it.get("name") or (META_CACHE.get(code) or {}).get("name") or code,
            "market": it.get("market") or "P",
            "marketCap": mc,
            "marketCapLabel": format_mcap_ja(mc),
            "price": price_str,
            "pct": round(pct1, 2),
            "pct5d": round(float(pct5), 2) if pct5 is not None else None,
            "turnoverOku": int(round(today_tv_yen / 1e8)) if today_tv_yen > 0 else 0,
            "turnoverRatio": round(tv_ratio, 2) if tv_ratio is not None else None,
            "score": total_score,
            "cleared": cleared,
        })

    cleared_list = sorted([x for x in scored if x["cleared"]], key=lambda x: (x["score"], x["pct"]), reverse=True)
    fallback_list = sorted([x for x in scored if not x["cleared"]], key=lambda x: (x["score"], x["pct"]), reverse=True)

    top5 = (cleared_list + fallback_list)[:5]
    for idx, row in enumerate(top5, start=1):
        row["rank"] = idx

    payload = {
        "asOf": now_jst.strftime("%H:%M"),
        "totalScanned": len(candidates),
        "clearedCount": len(cleared_list),
        "items": top5,
    }
    log_diag(
        f"OK モメンタムTOP5: 対象{len(candidates)}社 / クリア{len(cleared_list)}件 / "
        f"1位={top5[0]['name'] if top5 else '--'}({top5[0]['score'] if top5 else 0})"
    )
    return payload


def match_sector_canonical(text: str, exact: bool = False):
    t = normalize_symbols(text).replace(" ", "").replace("　", "").strip()
    if not t:
        return None
    if exact:
        for canonical, aliases in SECTOR_ALIASES:
            if t in aliases:
                return canonical
        return None

    matched = []
    for canonical, aliases in SECTOR_ALIASES:
        if any(a in t for a in aliases):
            matched.append(canonical)
    if len(matched) == 1:
        return matched[0]
    return None


def parse_gyoushu_html(html: str):
    soup = BeautifulSoup(html, "html.parser")
    found_rank = {}
    found_table = {}

    multi_period_tables = set()
    for tbl in soup.select("table"):
        trs = tbl.select("tr")
        headers = []
        for tr in trs[:3]:
            cols = [normalize_symbols(c.get_text(" ", strip=True)) for c in tr.select("th, td")]
            if any("1日" in c for c in cols) and any("5日" in c or "1か月" in c for c in cols):
                headers = cols
                break
        if not headers:
            continue
        multi_period_tables.add(tbl)
        day1_idx = find_col(headers, ["1日"])
        if day1_idx is None:
            continue
        for tr in trs:
            cols = [normalize_symbols(c.get_text(" ", strip=True)) for c in tr.select("th, td")]
            if len(cols) <= day1_idx:
                continue
            canonical = match_sector_canonical(cols[0], exact=True)
            if not canonical:
                continue
            cell = cols[day1_idx].strip()
            if not re.search(r"\d", cell):
                continue
            val = parse_float(cell, 999.0)
            if -25.0 <= val <= 25.0:
                found_table[canonical] = round(val, 2)

    pct_re = re.compile(r"([+-]?\d+(?:\.\d+)?)\s*%")
    for el in soup.select("tr, li, div, a"):
        if any(p in multi_period_tables for p in el.parents) or el in multi_period_tables:
            continue
        if el.name == "tr" and len(el.select("td, th")) >= 6:
            continue
        txt = normalize_symbols(el.get_text(" ", strip=True))
        if not txt or len(txt) > 75 or "%" not in txt:
            continue
        pct_matches = pct_re.findall(txt)
        if len(pct_matches) != 1:
            continue
        canonical = match_sector_canonical(txt, exact=False)
        if not canonical or canonical in found_rank:
            continue
        val = float(pct_matches[0])
        if -25.0 <= val <= 25.0:
            found_rank[canonical] = round(val, 2)

    merged = dict(found_table)
    merged.update(found_rank)

    if len(merged) < 20:
        full_txt = normalize_symbols(soup.get_text("\n", strip=True))
        start_i = full_txt.find("33業種")
        end_i = full_txt.find("業種別株価指数 変化率一覧")
        sub_txt = full_txt[start_i:end_i] if (start_i != -1 and end_i > start_i) else full_txt
        for canonical, aliases in SECTOR_ALIASES:
            if canonical in merged:
                continue
            for alias in aliases:
                m = re.search(rf"{re.escape(alias)}[^\n%]{{0,35}}?([+-]?\d+(?:\.\d+)?)\s*%", sub_txt)
                if m:
                    val = float(m.group(1))
                    if -25.0 <= val <= 25.0:
                        merged[canonical] = round(val, 2)
                        break

    result = [{"name": k, "pct": v} for k, v in merged.items()]
    result.sort(key=lambda x: x["pct"], reverse=True)
    return result


def fetch_kabutan_sectors():
    """株探の東証【業種別】騰落ランキング(HTML)から全33業種の騰落率を直接取得（JS不要の確実なバックアップ）"""
    url = "https://kabutan.jp/warning/?mode=9_1"
    found = {}
    pct_re = re.compile(r"([+-]?\d+(?:\.\d+)?)\s*%")
    try:
        html = safe_get(url, sleep_sec=0.25, timeout=12, retries=1).text
        soup = BeautifulSoup(html, "html.parser")
        for tr in soup.select("table tr"):
            cols = [normalize_symbols(c.get_text(" ", strip=True)) for c in tr.select("th, td")]
            if len(cols) < 5:
                continue
            canonical = match_sector_canonical(cols[0], exact=True)
            if not canonical:
                continue
            for c in cols[1:]:
                if "%" not in c:
                    continue
                m = pct_re.search(c)
                if m:
                    val = float(m.group(1))
                    if -25.0 <= val <= 25.0:
                        found[canonical] = round(val, 2)
                        break
        result = [{"name": k, "pct": v} for k, v in found.items()]
        result.sort(key=lambda x: x["pct"], reverse=True)
        log_diag(f"OK 東証33業種(株探バックアップ): {len(result)}業種")
        return result
    except Exception as e:
        log_diag(f"WARN 東証33業種(株探バックアップ) 失敗: {e}")
        return []


def fetch_kabutan_trading_value_ranking(limit: int = 80, max_pages: int = 4):
    """株探 本日の売買代金ランキング(全市場: kabutan.jp/warning/trading_value_ranking)から最大80件を確実に取得"""
    stocks = []
    seen = set()
    pct_re = re.compile(r"([+-]?\d+(?:\.\d+)?)\s*%")
    mkt_map = {"東P": "P", "東S": "S", "東G": "G", "東E": "E", "東Ｅ": "E", "東R": "R", "東Ｒ": "R"}

    for page in range(1, max_pages + 1):
        url = f"https://kabutan.jp/warning/trading_value_ranking?page={page}"
        try:
            html = safe_get(url, sleep_sec=0.25, timeout=12, retries=1).text
        except Exception as e:
            log_diag(f"WARN 株探売買代金 page={page} 失敗: {e}")
            break

        soup = BeautifulSoup(html, "html.parser")
        added = 0
        for tr in soup.select("table tr"):
            a_code = tr.select_one("a[href*='/stock/?code=']")
            if not a_code:
                continue
            cm = re.search(r"code=([0-9A-Z]{4})", a_code.get("href", ""))
            if not cm:
                continue
            code = cm.group(1)
            if code in seen:
                continue

            cells = [normalize_symbols(c.get_text(" ", strip=True)) for c in tr.select("th, td")]
            if len(cells) < 6:
                continue

            name = ""
            th_name = tr.select_one("th.tal, th a, td.tal a, td.tal")
            if th_name:
                cand_name = normalize_symbols(th_name.get_text(" ", strip=True))
                if cand_name and cand_name != code and not re.match(r"^[0-9A-Z]{4}$", cand_name):
                    name = cand_name
            if not name:
                for c in cells:
                    if c and c != code and not re.match(r"^[0-9A-Z]{4}$", c) and c not in mkt_map and not re.match(r"^[+-]?[\d,.]+%?$", c):
                        name = c
                        break
            if not name:
                name = code

            mkt = "P"
            row_joined = " ".join(cells)
            for mk_raw, mk_short in mkt_map.items():
                if mk_raw in row_joined:
                    mkt = mk_short
                    break

            pct_idx = None
            pct_val = 0.0
            for idx, c in enumerate(cells):
                if "%" not in c or "ー" in c or "倍" in c:
                    continue
                m = pct_re.search(c)
                if m:
                    v = float(m.group(1))
                    if -60.0 <= v <= 100.0:
                        pct_idx = idx
                        pct_val = round(v, 2)
                        break

            price_str = ""
            tv_oku = 0
            tv_yen = 0.0
            if pct_idx is not None:
                num_before = []
                for c in cells[:pct_idx]:
                    if c == code or "東" in c or "%" in c:
                        continue
                    cleaned = c.replace(",", "").strip()
                    if re.match(r"^\d+(?:\.\d+)?$", cleaned):
                        num_before.append(cleaned)
                if num_before:
                    price_str = format_price_str(num_before[0])

                for c in cells[pct_idx + 1:]:
                    cleaned = c.replace(",", "").strip()
                    if re.match(r"^\d+(?:\.\d+)?$", cleaned):
                        tv_hyakuman = float(cleaned)
                        if tv_hyakuman > 0:
                            tv_yen = tv_hyakuman * 1e6
                            tv_oku = int(round(tv_hyakuman / 100.0))
                            break

            if not price_str:
                continue

            seen.add(code)
            stocks.append({
                "code": code,
                "name": name.replace("(株)", "").strip(),
                "market": mkt,
                "sector": "東証プライム" if mkt == "P" else ("東証スタンダード" if mkt == "S" else ("東証グロース" if mkt == "G" else f"東証{mkt}")),
                "price": price_str,
                "pct": pct_val,
                "turnoverOku": tv_oku,
                "turnoverYen": tv_yen,
            })
            entry = META_CACHE.setdefault(code, {
                "name": name.replace("(株)", "").strip(),
                "marketCap": 0.0,
                "price": price_str,
                "pct": pct_val,
                "pct_verified": True,
                "market": mkt,
            })
            entry["price"] = price_str
            entry["pct"] = pct_val
            entry["pct_verified"] = True
            if not entry.get("name"):
                entry["name"] = name.replace("(株)", "").strip()

            added += 1
            if len(stocks) >= limit:
                log_diag(f"OK 株探売買代金ランキング: {len(stocks)}件 (％取得済={sum(1 for x in stocks if x['pct'] != 0)}件)")
                return stocks

        if added == 0:
            break

    log_diag(f"OK 株探売買代金ランキング: {len(stocks)}件 (％取得済={sum(1 for x in stocks if x['pct'] != 0)}件)")
    return stocks


MOVER_NEWS_EXCLUDE_KW = (
    "ゴールデンクロス", "デッドクロス", "MACD", "ＭＡＣＤ", "パラボリック",
    "かぶたんプレミアム", "株探プレミアム", "利益成長",
    "テクニカル", "移動平均線", "一目均衡", "ボリンジャー", "RSI",
    "ストキャスティクス", "寄前【成行注文】", "本日の【", "明日の株式相場",
    "株式相場見通し", "日経平均は", "東証大引け", "東証前引け",
)

MOVER_DIRECT_REASON_KW = (
    "急伸", "急落", "続伸", "続落", "反発", "反落", "大幅高", "大幅安",
    "ストップ高", "ストップ安", "年初来高値", "年初来安値", "買われる", "売られる",
    "好感", "嫌気", "材料視", "ポジティブ", "ネガティブ", "警戒", "懸念", "期待",
    "上方修正", "下方修正", "増配", "減配", "自社株", "消却", "TOB", "公開買付",
    "買収", "売却", "子会社化", "提携", "合弁", "目標株価", "レーティング",
    "格上げ", "格下げ", "投資判断", "決算", "増益", "減益", "黒字", "赤字",
    "月次", "既存店", "受注", "承認", "治験", "新薬", "開発", "増資", "売出し",
    "大量保有", "買い増し", "分割", "優待", "規制", "関税", "再開発", "投資額",
)

MOVER_DIGEST_KW = (
    "話題株ダイジェスト", "話題株ピックアップ", "前日に動いた銘柄",
    "今週の【", "本日の注目銘柄", "動いた株・できた株", "レーティング日報",
)


def clean_company_name_tokens(name: str):
    if not name:
        return []
    base = unicodedata.normalize("NFKC", str(name)).strip()
    base = re.sub(r"\(株\)|株式会社", "", base).strip()
    tokens = []
    if len(base) >= 2:
        tokens.append(base)
    short = re.sub(r"(?:ホールディングス|ホールディング|グループ本社|グループ|フィナンシャル|コーポレーション|ジャパン|HD|G)$", "", base).strip()
    short = re.sub(r"[・\s]+$", "", short).strip()
    if len(short) >= 2 and short not in tokens:
        tokens.append(short)
    head = re.split(r"[・\s　]", base)[0].strip()
    if len(head) >= 3 and head not in tokens:
        tokens.append(head)
    return tokens


def format_relative_time_label(dt_obj: datetime, now_jst: datetime) -> str:
    today_d = now_jst.date()
    yest_d = today_d - timedelta(days=1)
    if dt_obj.date() == today_d:
        return f"今日 {dt_obj.strftime('%H:%M')}"
    if dt_obj.date() == yest_d:
        return f"昨日 {dt_obj.strftime('%H:%M')}"
    return dt_obj.strftime("%m/%d %H:%M")


def parse_jp_news_datetime(text: str, now_jst: datetime, iso_attr: str = ""):
    if iso_attr:
        try:
            s = iso_attr.strip().replace("Z", "+00:00")
            dt = datetime.fromisoformat(s)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=JST)
            else:
                dt = dt.astimezone(JST)
            return dt
        except Exception:
            pass

    norm = normalize_symbols(text or "")
    m_ymd = re.search(r"(\d{2,4})[/-](\d{1,2})[/-](\d{1,2})(?:\s*\([^)]+\))?\s+(\d{1,2}:\d{2})", norm)
    if m_ymd:
        try:
            yy = int(m_ymd.group(1))
            yy = 2000 + yy if yy < 100 else yy
            hh, mm = map(int, m_ymd.group(4).split(":"))
            return datetime(yy, int(m_ymd.group(2)), int(m_ymd.group(3)), hh, mm, tzinfo=JST)
        except Exception:
            pass

    m_jp = re.search(r"(\d{1,2})月(\d{1,2})日[^\d]{0,8}(\d{1,2}:\d{2})", norm)
    if m_jp:
        try:
            hh, mm = map(int, m_jp.group(3).split(":"))
            dt = datetime(now_jst.year, int(m_jp.group(1)), int(m_jp.group(2)), hh, mm, tzinfo=JST)
            if dt > now_jst + timedelta(days=3):
                dt = dt.replace(year=now_jst.year - 1)
            return dt
        except Exception:
            pass

    m_md = re.search(r"(?<!\d)(\d{1,2})/(\d{1,2})(?:\s*\([^)]+\))?\s+(\d{1,2}:\d{2})", norm)
    if m_md:
        try:
            hh, mm = map(int, m_md.group(3).split(":"))
            dt = datetime(now_jst.year, int(m_md.group(1)), int(m_md.group(2)), hh, mm, tzinfo=JST)
            if dt > now_jst + timedelta(days=3):
                dt = dt.replace(year=now_jst.year - 1)
            return dt
        except Exception:
            pass

    m_hm = re.search(r"(?<!\d)(\d{1,2}):(\d{2})(?!\d)", norm)
    if m_hm:
        try:
            hh, mm = int(m_hm.group(1)), int(m_hm.group(2))
            if 0 <= hh <= 23 and 0 <= mm <= 59:
                dt = now_jst.replace(hour=hh, minute=mm, second=0, microsecond=0)
                if dt > now_jst + timedelta(minutes=30):
                    dt = dt - timedelta(days=1)
                return dt
        except Exception:
            pass

    m_donly = re.search(r"(\d{2,4})[/-](\d{1,2})[/-](\d{1,2})", norm)
    if m_donly:
        try:
            yy = int(m_donly.group(1))
            yy = 2000 + yy if yy < 100 else yy
            return datetime(yy, int(m_donly.group(2)), int(m_donly.group(3)), 15, 0, tzinfo=JST)
        except Exception:
            pass

    return None


def score_mover_reason(reason: dict, tokens, code: str) -> float:
    title = unicodedata.normalize("NFKC", str(reason.get("title") or ""))
    kind = str(reason.get("kind") or "")
    time_lbl = str(reason.get("time") or "")
    score = 0.0

    if kind == "材料":
        score += 28.0
    elif kind == "決算":
        score += 26.0
    elif kind == "開示":
        score += 24.0
    elif kind in ("5%", "月次"):
        score += 22.0
    elif kind == "報道":
        score += 20.0
    else:
        score += 12.0

    hit_cnt = sum(1 for kw in MOVER_DIRECT_REASON_KW if kw in title)
    score += min(35.0, hit_cnt * 12.0)

    if "---" in title or "――" in title or "──" in title:
        score += 18.0

    if code and code in title:
        score += 8.0
    elif any(tok in title for tok in tokens):
        score += 10.0

    if time_lbl.startswith("今日"):
        score += 16.0
    elif time_lbl.startswith("昨日"):
        score += 9.0

    if any(dg in title for dg in MOVER_DIGEST_KW):
        score -= 22.0

    return score


def fetch_kabutan_stock_news(code: str, name: str, now_jst: datetime, max_items: int = 3):
    if not code or not re.match(r"^[0-9A-Z]{4}$", code):
        return []
    url = f"https://kabutan.jp/stock/news?code={code}"
    reasons = []
    seen_titles = set()
    tokens = clean_company_name_tokens(name)

    try:
        res = safe_get(url, sleep_sec=0.1, timeout=8, retries=0)
        soup = BeautifulSoup(res.text, "html.parser")

        for tr in soup.select("table.s_news_list tr, table tr"):
            a = tr.select_one("a[href*='/news/'], a[href*='/disclosures/']")
            if not a:
                continue
            title = normalize_symbols(a.get_text(" ", strip=True))
            if not title or len(title) < 8:
                continue
            if any(ng in title for ng in MOVER_NEWS_EXCLUDE_KW):
                continue

            row_txt = normalize_symbols(tr.get_text(" ", strip=True))
            if "プレミアム" in row_txt:
                continue

            href = a.get("href", "").strip()
            ctg_el = tr.select_one("[class*='ctg'], .newslist_ctg, td.ctg")
            ctg_cls = " ".join(ctg_el.get("class", [])) if ctg_el else ""
            ctg_txt = normalize_symbols(ctg_el.get_text(" ", strip=True)) if ctg_el else ""
            title_nfkc = unicodedata.normalize("NFKC", title)

            kind = ""
            if "/disclosures/" in href or "開示" in ctg_txt or "ctg3" in ctg_cls or "開示" in row_txt[:25]:
                kind = "開示"
            elif "決算" in ctg_txt or "修正" in ctg_txt or "ctg4" in ctg_cls:
                kind = "決算"
            elif "5%" in ctg_txt or "5％" in ctg_txt or "大量保有" in title:
                kind = "5%"
            elif "材料" in ctg_txt or "ctg2" in ctg_cls or "---" in title:
                kind = "材料"
            elif "注目" in ctg_txt or "特集" in ctg_txt or "ctg5" in ctg_cls:
                kind = "注目"
            elif "市況" in ctg_txt or "ctg1" in ctg_cls:
                if code in title_nfkc or any(tok in title_nfkc for tok in tokens):
                    kind = "材料"
                else:
                    continue
            else:
                if code in title_nfkc or any(tok in title_nfkc for tok in tokens) or any(k in title_nfkc for k in MOVER_DIRECT_REASON_KW):
                    kind = "材料"
                else:
                    continue

            time_el = tr.select_one("time")
            iso_attr = time_el.get("datetime", "") if time_el else ""
            time_txt = time_el.get_text(" ", strip=True) if time_el else row_txt
            dt_obj = parse_jp_news_datetime(time_txt, now_jst, iso_attr=iso_attr)
            if dt_obj is None:
                dt_obj = parse_jp_news_datetime(row_txt, now_jst)
            if dt_obj is None:
                continue

            if (now_jst - dt_obj).total_seconds() > 6 * 86400:
                continue

            key = re.sub(r"\s+", "", title_nfkc)[:18]
            if key in seen_titles:
                continue
            seen_titles.add(key)

            full_url = href if href.startswith("http") else f"https://kabutan.jp{href}"
            reasons.append({
                "kind": kind,
                "time": format_relative_time_label(dt_obj, now_jst),
                "title": title,
                "url": full_url,
            })
            if len(reasons) >= max_items:
                break
    except Exception:
        pass
    return reasons


def fetch_yahoo_stock_news(code: str, name: str, now_jst: datetime, max_items: int = 3):
    if not code or not re.match(r"^[0-9A-Z]{4}$", code):
        return []
    url = f"https://finance.yahoo.co.jp/quote/{code}.T/news"
    reasons = []
    seen_titles = set()
    tokens = clean_company_name_tokens(name)

    try:
        res = safe_get(url, sleep_sec=0.12, timeout=8, retries=0)
        html = res.text
        soup = BeautifulSoup(html, "html.parser")

        candidates = []
        for a in soup.select("a[href*='/news/detail/']"):
            title = normalize_symbols(a.get_text(" ", strip=True))
            href = a.get("href", "").strip()
            if not title or len(title) < 10:
                continue
            parent_txt = normalize_symbols(a.parent.get_text(" ", strip=True) if a.parent else "")
            if a.parent and a.parent.parent and not re.search(r"\d{1,2}:\d{2}|\d{1,2}/\d{1,2}", parent_txt):
                parent_txt = normalize_symbols(a.parent.parent.get_text(" ", strip=True))
            full_url = href if href.startswith("http") else f"https://finance.yahoo.co.jp{href}"
            candidates.append((title, parent_txt, full_url))

        if not candidates:
            state = extract_preloaded_state(html)
            if isinstance(state, dict):
                def walk_news(obj):
                    found = []
                    if isinstance(obj, dict):
                        if ("headline" in obj or "title" in obj) and ("url" in obj or "link" in obj or "newsUrl" in obj):
                            t = normalize_symbols(str(obj.get("headline") or obj.get("title") or "").strip())
                            u = str(obj.get("url") or obj.get("link") or obj.get("newsUrl") or "").strip()
                            d = str(obj.get("date") or obj.get("publishedAt") or obj.get("datetime") or "")
                            if t and u:
                                found.append((t, d, u))
                        for v in obj.values():
                            found.extend(walk_news(v))
                    elif isinstance(obj, list):
                        for v in obj:
                            found.extend(walk_news(v))
                    return found
                candidates.extend(walk_news(state))

        for title, ctx_txt, full_url in candidates:
            if any(ng in title for ng in MOVER_NEWS_EXCLUDE_KW):
                continue
            clean_t = re.sub(r"\s*(?:フィスコ|株探|みんかぶ|トレーダーズ・ウェブ|時事通信|ロイター|Bloomberg|モーニングスター).*$", "", title).strip()
            clean_t = re.sub(r"\s*\d{1,2}/\d{1,2}(?:\([^)]+\))?\s*\d{1,2}:\d{2}.*$", "", clean_t).strip()
            if len(clean_t) < 10:
                continue

            title_nfkc = unicodedata.normalize("NFKC", clean_t)
            is_related = (code in title_nfkc) or any(tok in title_nfkc for tok in tokens) or ("---" in clean_t)
            if not is_related:
                continue

            dt_obj = parse_jp_news_datetime(ctx_txt, now_jst)
            if dt_obj is None:
                dt_obj = parse_jp_news_datetime(title, now_jst)
            if dt_obj is not None and (now_jst - dt_obj).total_seconds() > 6 * 86400:
                continue

            time_lbl = format_relative_time_label(dt_obj, now_jst) if dt_obj else "直近"
            key = re.sub(r"\s+", "", title_nfkc)[:18]
            if key in seen_titles:
                continue
            seen_titles.add(key)

            if any(k in title_nfkc for k in ("決算", "上方修正", "下方修正", "増益", "減益")):
                kind = "決算"
            elif any(k in title_nfkc for k in ("大量保有", "5%超", "5％超", "買い増し")):
                kind = "5%"
            elif any(k in title_nfkc for k in ("月次", "既存店")):
                kind = "月次"
            elif any(k in title_nfkc for k in MOVER_DIGEST_KW):
                kind = "注目"
            else:
                kind = "材料"

            reasons.append({
                "kind": kind,
                "time": time_lbl,
                "title": clean_t,
                "url": full_url,
            })
            if len(reasons) >= max_items:
                break
    except Exception:
        pass
    return reasons


def fetch_google_stock_reason_news(code: str, name: str, now_jst: datetime, max_items: int = 2):
    tokens = clean_company_name_tokens(name)
    if not tokens:
        return []
    primary_name = tokens[0]
    if len(primary_name) <= 4 and re.match(r"^[A-Za-z0-9]+$", primary_name):
        name_q = f'("{primary_name}" 株 OR "{code}")'
    else:
        name_q = f'"{primary_name}"'

    query = (
        f'{name_q} '
        '(急伸 OR 急落 OR 反発 OR 続伸 OR 続落 OR 上方修正 OR 下方修正 OR 増配 OR 自社株 OR '
        '目標株価 OR レーティング OR 決算 OR 買収 OR 売却 OR 提携 OR 月次 OR 高値 OR 安値) when:6d'
    )
    rss_url = f"https://news.google.com/rss/search?q={quote_plus(query)}&hl=ja&gl=JP&ceid=JP:ja"
    reasons = []
    seen_titles = set()

    try:
        res = safe_get(rss_url, sleep_sec=0.14, timeout=8, retries=0)
        root = ET.fromstring(res.content)
        max_age_sec = 6 * 86400

        for item in root.findall(".//item"):
            raw_title = normalize_symbols((item.findtext("title") or "").strip())
            link = (item.findtext("link") or "").strip()
            pub = (item.findtext("pubDate") or "").strip()
            if not raw_title or not link or not pub:
                continue

            clean_t = re.sub(r"\s*-\s*[^-]+$", "", raw_title).strip()
            if len(clean_t) < 10 or any(ng in clean_t for ng in MOVER_NEWS_EXCLUDE_KW):
                continue
            if re.search(r"[ｦ-ﾟ]", clean_t) or len(re.findall(r"[ぁ-ん一-龥]", clean_t)) < 5:
                continue

            title_nfkc = unicodedata.normalize("NFKC", clean_t)
            if not (code in title_nfkc or any(tok in title_nfkc for tok in tokens)):
                continue

            try:
                dt = parsedate_to_datetime(pub).astimezone(JST)
            except Exception:
                continue
            if (now_jst.timestamp() - dt.timestamp()) > max_age_sec:
                continue

            key = re.sub(r"\s+", "", title_nfkc)[:18]
            if key in seen_titles:
                continue
            seen_titles.add(key)

            kind = "決算" if any(k in title_nfkc for k in ("決算", "上方修正", "下方修正")) else (
                "材料" if any(k in title_nfkc for k in MOVER_DIRECT_REASON_KW) else "報道"
            )
            reasons.append({
                "kind": kind,
                "time": format_relative_time_label(dt, now_jst),
                "title": clean_t,
                "url": link,
            })
            if len(reasons) >= max_items:
                break
    except Exception:
        pass
    return reasons


# --- 時価総額ランキング一括取得 ---

def fetch_mcap_map_from_yahoo(max_pages: int = 18):
    loaded = 0
    for page in range(1, max_pages + 1):
        url = f"https://finance.yahoo.co.jp/stocks/ranking/marketCapitalHigh?market=all&page={page}"
        try:
            html = safe_get(url, sleep_sec=0.22, timeout=10, retries=1).text
        except Exception as e:
            log_diag(f"WARN 時価総額一覧 page={page} 失敗: {e}")
            break

        soup = BeautifulSoup(html, "html.parser")
        html_pct_map, _ = extract_html_table_pct_map(soup, "marketCapitalHigh")

        page_items = []
        seen_page = set()
        state = extract_preloaded_state(html)
        if isinstance(state, dict):
            def find_items(obj):
                found = []
                if isinstance(obj, dict):
                    if ("code" in obj or "stockCode" in obj) and ("name" in obj or "stockName" in obj) and any(
                        k in obj for k in ("marketCapital", "marketCapitalization", "totalMarketValue", "marketCap")
                    ):
                        found.append(obj)
                    for v in obj.values():
                        found.extend(find_items(v))
                elif isinstance(obj, list):
                    for v in obj:
                        found.extend(find_items(v))
                return found

            for it in find_items(state):
                code = str(it.get("code") or it.get("stockCode") or "").replace(".T", "").strip()
                if not re.match(r"^[0-9A-Z]{4}$", code) or code in seen_page:
                    continue
                raw_mc = it.get("marketCapital") or it.get("marketCapitalization") or it.get("totalMarketValue") or it.get("marketCap")
                val = parse_float(str(raw_mc or ""), 0.0)
                if val <= 0:
                    continue
                mcap_yen = val * 1e6 if val < 1e9 else val
                name = str(it.get("name") or it.get("stockName") or "").replace("(株)", "").strip()
                price_str = format_price_str(it.get("price") or it.get("closePrice") or it.get("tradePrice") or it.get("displayPrice") or it.get("savePrice"))
                pct_val = extract_pct_from_yahoo_item(it, "marketCapitalHigh")
                if pct_val == 0.0 and code in html_pct_map:
                    pct_val = html_pct_map[code]
                mkt_raw = str(it.get("marketName") or it.get("market") or "")
                mkt = "S" if ("STD" in mkt_raw or "スタンダード" in mkt_raw) else ("G" if ("GRT" in mkt_raw or "グロース" in mkt_raw) else "P")
                seen_page.add(code)
                page_items.append({"code": code, "name": name, "marketCap": mcap_yen, "price": price_str, "pct": pct_val, "market": mkt})

        if page == 1 and page_items and page_items[0]["marketCap"] < 1e13:
            page_items = []
            seen_page = set()

        if not page_items:
            tbl = soup.select_one("table")
            if tbl:
                ths = [normalize_symbols(th.get_text(" ", strip=True)) for th in tbl.select("thead th, tr:first-child th")]
                mc_col = find_col(ths, ["時価総額"])
                for tr in tbl.select("tbody tr, tr"):
                    a = tr.select_one("a[href*='/quote/']")
                    if not a:
                        continue
                    cm = re.search(r"/quote/([0-9A-Z]{4})", a.get("href", ""))
                    if not cm:
                        continue
                    code = cm.group(1)
                    if code in seen_page:
                        continue
                    tds = [normalize_symbols(td.get_text(" ", strip=True)) for td in tr.select("td")]
                    row_txt = " ".join(tds)
                    val = 0.0
                    m_hyaku = re.search(r"([\d,]+(?:\.\d+)?)\s*百万円", row_txt)
                    if m_hyaku:
                        val = float(m_hyaku.group(1).replace(",", ""))
                    elif mc_col is not None and mc_col < len(tds):
                        val = parse_float(tds[mc_col], 0.0)
                    else:
                        for t in reversed(tds):
                            if "%" in t or code in t or ":" in t:
                                continue
                            m_num = re.search(r"^([\d,]{5,})(?:\s|$)", t.strip())
                            if m_num:
                                val = float(m_num.group(1).replace(",", ""))
                                break
                    if val <= 0:
                        continue
                    mcap_yen = val * 1e6 if val < 1e9 else val
                    pct_val = html_pct_map.get(code, 0.0)
                    price_str = ""
                    for t in tds:
                        if "%" in t or code in t or "百万円" in t or ":" in t:
                            continue
                        cand = re.search(r"^([\d,]+(?:\.\d+)?)(?:\s|$|円)", t.strip())
                        if cand:
                            p_val = float(cand.group(1).replace(",", ""))
                            if 1 <= p_val < val:
                                price_str = format_price_str(cand.group(1))
                                if price_str:
                                    break
                    mkt = "S" if ("東証STD" in row_txt or "スタンダード" in row_txt) else ("G" if ("東証GRT" in row_txt or "グロース" in row_txt) else "P")
                    seen_page.add(code)
                    page_items.append({
                        "code": code,
                        "name": a.get_text(" ", strip=True).replace("(株)", "").strip(),
                        "marketCap": mcap_yen,
                        "price": price_str,
                        "pct": pct_val,
                        "market": mkt,
                    })

        if not page_items:
            break

        for it in page_items:
            META_CACHE[it["code"]] = {
                "name": it["name"],
                "marketCap": it["marketCap"],
                "price": it["price"],
                "pct": it["pct"],
                "pct_verified": it["pct"] != 0.0,
                "market": it["market"],
            }
            loaded += 1

        if page_items[-1]["marketCap"] < 8e10:
            break

    log_diag(f"OK 時価総額ランキング一括取得: {loaded}社ロード")
    return loaded


def fetch_yahoo_api_index(symbol: str, code: str, name: str):
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?interval=15m&range=1d"
    try:
        res = safe_get(
            url,
            sleep_sec=0.15,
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
            sleep_sec=0.15,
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


def fetch_macro_indicator_yahoo(symbol: str, label: str, decimals: int = 2, valid_range=(0.0, 1e9)):
    for host in ("query1.finance.yahoo.com", "query2.finance.yahoo.com"):
        url = f"https://{host}/v8/finance/chart/{symbol}?interval=1d&range=3mo"
        try:
            res = safe_get(
                url,
                sleep_sec=0.15,
                timeout=10,
                retries=1,
                extra_headers={"Accept": "application/json", "Referer": "https://finance.yahoo.com/"},
            )
            result = (res.json().get("chart", {}).get("result") or [None])[0]
            if not result:
                continue
            meta = result.get("meta") or {}
            reg_price = meta.get("regularMarketPrice")
            reg_time = meta.get("regularMarketTime")

            timestamps = result.get("timestamp") or []
            closes = (((result.get("indicators") or {}).get("quote") or [{}])[0].get("close")) or []
            daily_by_date = {}
            for ts, cl in zip(timestamps, closes):
                if ts is None or cl is None:
                    continue
                val_f = float(cl)
                if valid_range[0] <= val_f <= valid_range[1]:
                    d_str = datetime.fromtimestamp(ts, JST).strftime("%Y-%m-%d")
                    daily_by_date[d_str] = val_f
            daily_list = sorted(daily_by_date.items(), key=lambda x: x[0])

            if reg_price is not None:
                rp = float(reg_price)
                if valid_range[0] <= rp <= valid_range[1]:
                    reg_date = datetime.fromtimestamp(reg_time, JST).strftime("%Y-%m-%d") if reg_time else (
                        daily_list[-1][0] if daily_list else datetime.now(JST).strftime("%Y-%m-%d")
                    )
                    if daily_list and daily_list[-1][0] == reg_date:
                        daily_list[-1] = (reg_date, rp)
                    elif not daily_list or reg_date > daily_list[-1][0]:
                        daily_list.append((reg_date, rp))

            if not daily_list:
                continue

            cur_date, cur_val = daily_list[-1]
            prev_val = daily_list[-2][1] if len(daily_list) >= 2 else None
            if prev_val is None:
                for pk in ("regularMarketPreviousClose", "previousClose", "chartPreviousClose"):
                    pv = meta.get(pk)
                    if pv is not None and valid_range[0] <= float(pv) <= valid_range[1]:
                        prev_val = float(pv)
                        break

            chg = round(cur_val - prev_val, decimals) if prev_val is not None else 0.0
            pct = round((cur_val - prev_val) / prev_val * 100.0, 2) if (prev_val and prev_val != 0) else 0.0
            series = [round(v, decimals) for _, v in daily_list[-40:]]
            date_disp = cur_date[5:].replace("-", "/")

            log_diag(f"OK マクロ[{label}]: {cur_val:.{decimals}f} ({chg:+.{decimals}f} / {pct:+.2f}%)")
            return {
                "date": date_disp,
                "value": round(cur_val, decimals),
                "change": chg,
                "pct": pct,
                "series": series,
            }
        except Exception:
            continue
    log_diag(f"WARN マクロ[{label}]({symbol}) 取得失敗")
    return None


def fetch_jp10y_from_mof():
    url = "https://www.mof.go.jp/jgbs/reference/interest_rate/jgbcm.csv"
    try:
        res = safe_get(url, sleep_sec=0.15, timeout=10, retries=1)
        try:
            text = res.content.decode("cp932")
        except Exception:
            text = res.content.decode("utf-8", errors="ignore")

        rows = []
        col_10y = None
        for ln in text.splitlines():
            cols = [c.strip() for c in ln.split(",")]
            if not cols:
                continue
            if col_10y is None:
                for idx, c in enumerate(cols):
                    if c == "10年":
                        col_10y = idx
                        break
                continue
            if len(cols) <= col_10y:
                continue
            d_raw = cols[0]
            v_raw = cols[col_10y]
            if not d_raw or v_raw in ("", "-"):
                continue
            try:
                v_num = float(v_raw)
            except Exception:
                continue
            if -1.0 <= v_num <= 10.0:
                m_d = re.search(r"(\d+)\.(\d+)$", d_raw)
                d_label = f"{int(m_d.group(1))}/{int(m_d.group(2))}" if m_d else d_raw
                rows.append((d_label, round(v_num, 3)))

        if rows:
            cur_date, cur_val = rows[-1]
            prev_val = rows[-2][1] if len(rows) >= 2 else cur_val
            chg = round(cur_val - prev_val, 3)
            pct = round((cur_val - prev_val) / abs(prev_val) * 100.0, 2) if prev_val else 0.0
            log_diag(f"OK 財務省CSV[日10年国債]: {cur_val:.3f}% ({cur_date}, {len(rows)}日分)")
            return {
                "date": cur_date,
                "value": cur_val,
                "change": chg,
                "pct": pct,
                "series": [v for _, v in rows[-40:]],
            }
    except Exception as e:
        log_diag(f"WARN 財務省CSV[日10年国債] 取得失敗: {e}")
    return None


def fetch_with_playwright_indicators():
    out = {}
    topix_pw = None
    sectors_pw = []
    five_pct_pw = []
    try:
        from playwright.sync_api import sync_playwright
    except Exception as e:
        log_diag(f"WARN Playwright未導入: {e}")
        return out, topix_pw, sectors_pw, five_pct_pw

    date_re = re.compile(r"^\d{2,4}[/-]\d{1,2}[/-]\d{1,2}|^\d{1,2}[/-]\d{1,2}")

    def read_data_table(page, url: str, click_text: str = None):
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=22000)
            page.wait_for_timeout(2000)
            if click_text:
                try:
                    page.get_by_text(click_text, exact=True).first.click(timeout=2000)
                    page.wait_for_timeout(700)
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

            # 1. 騰落レシオ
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

            # 7. 投資部門別売買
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

            # 8. 東証33業種 騰落率
            try:
                page.goto("https://nikkei225jp.com/chart/gyoushu.php", wait_until="domcontentloaded", timeout=25000)
                try:
                    page.wait_for_load_state("networkidle", timeout=8000)
                except Exception:
                    pass
                page.wait_for_timeout(2500)
                sectors_pw = parse_gyoushu_html(page.content())
                if len(sectors_pw) < 25:
                    try:
                        page.get_by_text("ランキングを再読み込み").first.click(timeout=2000)
                        page.wait_for_timeout(2500)
                        retry_sectors = parse_gyoushu_html(page.content())
                        if len(retry_sectors) > len(sectors_pw):
                            sectors_pw = retry_sectors
                    except Exception:
                        pass
                log_diag(f"OK 東証33業種(gyoushu.php): {len(sectors_pw)}業種")
            except Exception as e:
                log_diag(f"WARN 東証33業種(gyoushu.php) 失敗: {e}")

            # 9. 世界の株価(sekai-kabuka.com)から日米10年国債・ドル円・ゴールド・原油のリアルタイム値を取得
            try:
                page.goto("https://sekai-kabuka.com/pc-index.html", wait_until="domcontentloaded", timeout=22000)
                page.wait_for_timeout(2200)
                raw_macro = page.evaluate(
                    """() => {
                        const targets = {
                            jp10y: ['日本国債10年'],
                            us10y: ['米国債10年'],
                            usdjpy: ['ドル円'],
                            gold: ['ゴールド'],
                            crudeOil: ['WTI原油', '原油']
                        };
                        const out = {};
                        const allEls = Array.from(document.querySelectorAll('a, div, td, li, tr'));
                        for (const [key, kws] of Object.entries(targets)) {
                            let best = null;
                            for (const el of allEls) {
                                const txt = (el.innerText || '').trim();
                                if (!txt || txt.length > 140) continue;
                                if (!kws.some(kw => txt.includes(kw))) continue;
                                if (!/[\\d]/.test(txt)) continue;
                                const lines = txt.split(/\\n+/).map(s => s.trim()).filter(Boolean);
                                if (lines.length >= 2 && (!best || txt.length < best.txt.length)) {
                                    best = { txt, lines };
                                }
                            }
                            if (best) out[key] = best.lines;
                        }
                        return out;
                    }"""
                )
                macro_rt = {}
                valid_ranges = {
                    "jp10y": (-1.0, 10.0),
                    "us10y": (0.5, 12.0),
                    "usdjpy": (70.0, 260.0),
                    "gold": (1000.0, 10000.0),
                    "crudeOil": (15.0, 250.0),
                }
                for key, lines in (raw_macro or {}).items():
                    lo, hi = valid_ranges[key]
                    val_num = None
                    pct_num = None
                    for ln in lines:
                        ln_n = normalize_symbols(ln).replace(",", "")
                        if "%" in ln_n and pct_num is None:
                            mp = re.search(r"([+-]?\d+(?:\.\d+)?)\s*%", ln_n)
                            if mp:
                                pv = float(mp.group(1))
                                if -30.0 <= pv <= 30.0:
                                    pct_num = round(pv, 2)
                            continue
                        if "1万円" in ln_n or "チャート" in ln_n:
                            continue
                        mv = re.search(r"^\s*(\d+(?:\.\d{1,3})?)\s*$", ln_n)
                        if not mv:
                            mv = re.search(r"(?<![.\d])(\d+(?:\.\d{1,3})?)(?![.\d%年])", ln_n)
                        if mv:
                            cand = float(mv.group(1))
                            if lo <= cand <= hi:
                                val_num = cand
                    if val_num is not None:
                        macro_rt[key] = {"value": val_num, "pct": pct_num}
                if macro_rt:
                    out["macroRealtime"] = macro_rt
                    log_diag(f"OK 世界の株価リアルタイム取得: {list(macro_rt.keys())}")
            except Exception as e:
                log_diag(f"WARN 世界の株価(sekai-kabuka.com) 取得失敗: {e}")

            # 10. 株探「５％」カテゴリをブラウザ実操作で取得（URL仕様変更・JS遷移に完全対応）
            try:
                seen_pw_5 = set()
                for target_u in (
                    "https://s.kabutan.jp/market_news/?category_org_id=12",
                    "https://kabutan.jp/news/marketnews/",
                ):
                    try:
                        page.goto(target_u, wait_until="domcontentloaded", timeout=20000)
                        page.wait_for_timeout(1500)
                        if "marketnews" in target_u and "category_org_id" not in target_u:
                            # 「５％」または「5%」タブを探して直接クリック
                            clicked = False
                            for txt_cand in ("５％", "5%", "5％"):
                                try:
                                    loc = page.get_by_role("link", name=txt_cand, exact=True).first
                                    if loc.count() > 0:
                                        loc.click(timeout=2500)
                                        page.wait_for_timeout(1800)
                                        clicked = True
                                        break
                                except Exception:
                                    pass
                            if not clicked:
                                try:
                                    page.locator("a", has_text=re.compile(r"^[5５][%％]$")).first.click(timeout=2500)
                                    page.wait_for_timeout(1800)
                                except Exception:
                                    pass

                        soup_5 = BeautifulSoup(page.content(), "html.parser")
                        for el in soup_5.select("table tr, li, article, div"):
                            a = el.select_one("a[href*='b=n'], a[href*='/market_news/n'], a[href*='/news/marketnews/']")
                            if not a:
                                continue
                            t = normalize_symbols(a.get_text(" ", strip=True))
                            if len(t) < 10:
                                continue
                            if not any(k in t for k in ("保有割合", "大量保有報告書", "変更報告書", "5％", "5%")):
                                continue
                            href = a.get("href", "").strip()
                            # スマホ版リンク(/market_news/nXXXX)もPC版詳細URLへ正規化
                            m_bid = re.search(r"(n\d{10,})", href)
                            if m_bid:
                                norm_url = f"https://kabutan.jp/news/marketnews/?b={m_bid.group(1)}"
                            else:
                                norm_url = href if href.startswith("http") else f"https://kabutan.jp{href}"
                            if norm_url in seen_pw_5:
                                continue
                            seen_pw_5.add(norm_url)
                            time_el = el.select_one("time")
                            iso_attr = time_el.get("datetime", "") if time_el else ""
                            ctx_txt = normalize_symbols(time_el.get_text(" ", strip=True) if time_el else el.get_text(" ", strip=True))
                            five_pct_pw.append({
                                "url": norm_url,
                                "title": t,
                                "rawTime": ctx_txt[:40],
                                "isoTime": iso_attr,
                            })
                        if len(five_pct_pw) >= 15:
                            break
                    except Exception:
                        continue
                log_diag(f"OK Playwright株探5%取得: {len(five_pct_pw)}件")
            except Exception as e:
                log_diag(f"WARN Playwright株探5%取得失敗: {e}")

            browser.close()
    except Exception as e:
        log_diag(f"WARN Playwright全体失敗: {e}")

    log_diag(f"OK Playwright地合い指標取得(v57): {list(out.keys())}")
    return out, topix_pw, sectors_pw, five_pct_pw


def compute_sentiment_indicators(nk_item, topix_item, breadth, high_total, low_total, prev_sentiment, pw_ext):
    """地合い10指標＋マクロ5指標（日米10年国債・ドル円・金・原油）を集計して返す"""
    sentiment = dict(prev_sentiment or {})
    old_flows = sentiment.get("investorFlows") or {}
    if old_flows and not any(it.get("name") == "海外投資家" for it in (old_flows.get("items") or [])):
        sentiment.pop("investorFlows", None)

    macro_rt = (pw_ext or {}).get("macroRealtime") or {}
    for k, v in (pw_ext or {}).items():
        if k == "macroRealtime":
            continue
        if v:
            sentiment[k] = v

    # 日経平均の移動平均乖離率（25/75/200日）と RSI(14日) を算出
    nk_closes = fetch_daily_closes("^N225", "1y")
    if len(nk_closes) >= 30:
        cur = nk_closes[-1]
        ma25 = sum(nk_closes[-25:]) / 25.0
        dev25 = round((cur - ma25) / ma25 * 100.0, 2)
        dev75 = round((cur - (sum(nk_closes[-75:]) / 75.0)) / (sum(nk_closes[-75:]) / 75.0) * 100.0, 2) if len(nk_closes) >= 75 else None
        dev200 = round((cur - (sum(nk_closes[-200:]) / 200.0)) / (sum(nk_closes[-200:]) / 200.0) * 100.0, 2) if len(nk_closes) >= 200 else None
        dev_series = [
            round((nk_closes[i] - (sum(nk_closes[i - 24 : i + 1]) / 25.0)) / (sum(nk_closes[i - 24 : i + 1]) / 25.0) * 100.0, 2)
            for i in range(max(25, len(nk_closes) - 40), len(nk_closes))
        ]
        sentiment["maDeviation"] = {
            "dev25": dev25,
            "dev75": dev75,
            "dev200": dev200,
            "status": "過熱" if dev25 >= 5.0 else ("売られすぎ" if dev25 <= -5.0 else "中立"),
            "nkPrice": f"{cur:,.2f}",
            "series": dev_series,
        }

        def calc_rsi(arr, period=14):
            if len(arr) <= period:
                return None
            gains = [max(0.0, arr[j] - arr[j - 1]) for j in range(1, len(arr))]
            losses = [max(0.0, arr[j - 1] - arr[j]) for j in range(1, len(arr))]
            avg_g, avg_l = sum(gains[-period:]) / period, sum(losses[-period:]) / period
            return 100.0 if avg_l == 0 else round(100.0 - (100.0 / (1.0 + avg_g / avg_l)), 1)

        rsi_now, rsi_prev = calc_rsi(nk_closes, 14), calc_rsi(nk_closes[:-1], 14)
        rsi_series = [
            x
            for x in (calc_rsi(nk_closes[: i + 1], 14) for i in range(max(15, len(nk_closes) - 40), len(nk_closes)))
            if x is not None
        ]
        if rsi_now is not None:
            sentiment["rsi14"] = {
                "value": rsi_now,
                "change": round(rsi_now - rsi_prev, 1) if rsi_prev is not None else 0.0,
                "status": "買われすぎ" if rsi_now >= 70 else ("売られすぎ" if rsi_now <= 30 else "中立"),
                "series": rsi_series,
            }

    # 新高値・新安値 差引推移
    prev_hl = (prev_sentiment or {}).get("highLowDiff") or {}
    hl_series = list(prev_hl.get("series") or [])
    diff_now = int(high_total or 0) - int(low_total or 0)
    if not hl_series or hl_series[-1] != diff_now:
        hl_series.append(diff_now)
    sentiment["highLowDiff"] = {
        "highs": int(high_total or 0),
        "lows": int(low_total or 0),
        "diff": diff_now,
        "prevHighs": prev_hl.get("highs", int(high_total or 0)),
        "prevLows": prev_hl.get("lows", int(low_total or 0)),
        "series": hl_series[-40:],
    }

    if breadth and "touraku" in sentiment:
        sentiment["touraku"]["advancers"] = int(breadth.get("advancers") or 0)
        sentiment["touraku"]["decliners"] = int(breadth.get("decliners") or 0)

    # マクロ5指標（日本10年国債・米国10年国債・ドル円・ゴールド・原油）
    now_md = datetime.now(JST).strftime("%m/%d")
    prev_jp10 = (prev_sentiment or {}).get("jp10y") or {}
    mof_jp10 = fetch_jp10y_from_mof()
    rt_jp10 = macro_rt.get("jp10y")
    jp10_series = list(prev_jp10.get("series") or [])
    if mof_jp10 and mof_jp10.get("series"):
        if jp10_series and len(mof_jp10["series"]) < 15:
            merged_s = jp10_series[:-len(mof_jp10["series"])] + mof_jp10["series"]
            jp10_series = merged_s[-40:]
        else:
            jp10_series = mof_jp10["series"][-40:]

    if rt_jp10 and rt_jp10.get("value") is not None:
        val_j = round(float(rt_jp10["value"]), 3)
        pct_j = rt_jp10.get("pct")
        prev_v = jp10_series[-2] if (len(jp10_series) >= 2 and abs(jp10_series[-1] - val_j) < 0.0005) else (jp10_series[-1] if jp10_series else val_j)
        if pct_j is not None and (100.0 + pct_j) != 0:
            est_prev = val_j / (1.0 + pct_j / 100.0)
            chg_j = round(val_j - est_prev, 3)
        else:
            chg_j = round(val_j - prev_v, 3)
            pct_j = round((val_j - prev_v) / abs(prev_v) * 100.0, 2) if prev_v else 0.0
        if not jp10_series or abs(jp10_series[-1] - val_j) > 0.0005:
            jp10_series.append(val_j)
        sentiment["jp10y"] = {
            "date": now_md,
            "value": val_j,
            "change": chg_j,
            "pct": round(float(pct_j or 0.0), 2),
            "series": jp10_series[-40:],
        }
    elif mof_jp10:
        mof_jp10["series"] = jp10_series[-40:]
        sentiment["jp10y"] = mof_jp10

    macro_specs = [
        ("us10y", "^TNX", "米10年国債", 3, (0.5, 12.0)),
        ("usdjpy", "JPY=X", "ドル円", 2, (70.0, 260.0)),
        ("gold", "GC=F", "ゴールド", 1, (1000.0, 10000.0)),
        ("crudeOil", "CL=F", "WTI原油", 2, (15.0, 250.0)),
    ]
    for key, sym, lbl, dec, vrange in macro_specs:
        fetched = fetch_macro_indicator_yahoo(sym, lbl, decimals=dec, valid_range=vrange)
        rt_item = macro_rt.get(key)
        if fetched:
            sentiment[key] = fetched
        elif rt_item and rt_item.get("value") is not None:
            prev_m = (prev_sentiment or {}).get(key) or {}
            s_arr = list(prev_m.get("series") or [])
            val_m = round(float(rt_item["value"]), dec)
            pct_m = float(rt_item.get("pct") or 0.0)
            est_prev = val_m / (1.0 + pct_m / 100.0) if (100.0 + pct_m) != 0 else val_m
            chg_m = round(val_m - est_prev, dec)
            if not s_arr or abs(s_arr[-1] - val_m) > 1e-4:
                s_arr.append(val_m)
            sentiment[key] = {
                "date": now_md,
                "value": val_m,
                "change": chg_m,
                "pct": round(pct_m, 2),
                "series": s_arr[-40:],
            }

    return sentiment


# --- 個別銘柄メタデータ補完＆前日比％全件一括補完 ---

def fetch_stock_meta_for_code(code: str, need_price: bool = True, need_mcap: bool = True):
    if not code or not re.match(r"^[0-9A-Z]{4}$", code):
        return {}
    cached = dict(META_CACHE.get(code) or {})
    has_mc = cached.get("marketCap", 0.0) > 0
    has_pr = bool(cached.get("price")) and bool(cached.get("pct_verified"))
    if (not need_mcap or has_mc) and (not need_price or has_pr):
        return cached

    meta_out = {
        "name": cached.get("name", ""),
        "marketCap": cached.get("marketCap", 0.0),
        "price": cached.get("price", ""),
        "pct": cached.get("pct", 0.0),
        "pct_verified": bool(cached.get("pct_verified")),
        "market": cached.get("market", "P"),
    }

    if need_price and not has_pr:
        chart_res = fetch_chart_history(code, sleep_sec=0.2)
        if chart_res:
            if chart_res.get("price"):
                meta_out["price"] = chart_res["price"]
            meta_out["pct"] = chart_res["pct"]
            meta_out["pct_verified"] = True

    if need_mcap and not has_mc:
        try:
            r = requests.get(f"https://finance.yahoo.co.jp/quote/{code}.T", headers=HEADERS, timeout=6)
            if r.status_code == 200:
                txt = normalize_symbols(BeautifulSoup(r.text, "html.parser").get_text(" ", strip=True))
                m_cap = re.search(r"時価総額[^\d]{0,20}([\d,]+(?:\.\d+)?)\s*(百万円|億円|兆円)", txt)
                if m_cap:
                    val = float(m_cap.group(1).replace(",", ""))
                    unit = m_cap.group(2)
                    mult = 1e6 if unit == "百万円" else (1e8 if unit == "億円" else 1e12)
                    meta_out["marketCap"] = val * mult
                if "東証PRM" in txt or "東証プライム" in txt:
                    meta_out["market"] = "P"
                elif "東証STD" in txt or "東証スタンダード" in txt:
                    meta_out["market"] = "S"
                elif "東証GRT" in txt or "東証グロース" in txt:
                    meta_out["market"] = "G"
        except Exception:
            pass

    META_CACHE[code] = meta_out
    return meta_out


def attach_mcap_and_pct(items, max_fetch_missing: int = 35):
    if not items:
        return items

    missing_codes = []
    for it in items:
        code = str(it.get("code") or "").strip()
        if not re.match(r"^[0-9A-Z]{4}$", code):
            continue
        cached = META_CACHE.get(code)
        if cached and cached.get("marketCap", 0.0) > 0:
            it["marketCap"] = cached["marketCap"]
            it["marketCapLabel"] = format_mcap_ja(cached["marketCap"])
            if it.get("pct") in (None, 0, 0.0) and cached.get("pct_verified"):
                it["pct"] = cached["pct"]
        elif code not in missing_codes and len(missing_codes) < max_fetch_missing:
            missing_codes.append(code)

    if missing_codes:
        with ThreadPoolExecutor(max_workers=4) as ex:
            list(ex.map(lambda c: fetch_stock_meta_for_code(c, need_price=True, need_mcap=True), missing_codes))

    for it in items:
        code = str(it.get("code") or "").strip()
        cached = META_CACHE.get(code)
        if cached:
            if not it.get("marketCap") and cached.get("marketCap", 0.0) > 0:
                it["marketCap"] = cached["marketCap"]
                it["marketCapLabel"] = format_mcap_ja(cached["marketCap"])
            if it.get("pct") in (None, 0, 0.0) and cached.get("pct_verified"):
                it["pct"] = cached["pct"]
        it.setdefault("marketCap", 0.0)
        it.setdefault("marketCapLabel", format_mcap_ja(it["marketCap"]))
    return items


def enrich_all_missing_pct(stock_lists):
    need_codes = []
    seen_need = set()
    for lst in stock_lists:
        for it in lst or []:
            code = str(it.get("code") or "").strip()
            if not re.match(r"^[0-9A-Z]{4}$", code):
                continue
            if it.get("pct") not in (None, 0, 0.0):
                entry = META_CACHE.setdefault(code, {
                    "name": it.get("name", ""), "marketCap": it.get("marketCap", 0.0),
                    "price": it.get("price", ""), "pct": 0.0, "pct_verified": False,
                    "market": it.get("market", "P"),
                })
                if not entry.get("pct_verified"):
                    entry["pct"] = it["pct"]
                    entry["pct_verified"] = True
                continue
            cached = META_CACHE.get(code) or {}
            if cached.get("pct_verified"):
                it["pct"] = cached.get("pct", 0.0)
                continue
            if code in CHART_CACHE:
                it["pct"] = CHART_CACHE[code].get("pct", 0.0)
                continue
            if code not in seen_need:
                seen_need.add(code)
                need_codes.append(code)

    if need_codes:
        def fetch_one(c):
            res = fetch_chart_history(c, sleep_sec=0.22)
            if res:
                entry = META_CACHE.setdefault(c, {"name": "", "marketCap": 0.0, "price": "", "pct": 0.0, "pct_verified": False, "market": "P"})
                entry["pct"] = res["pct"]
                entry["pct_verified"] = True
                if res.get("price") and not entry.get("price"):
                    entry["price"] = res["price"]
                return True
            return False

        with ThreadPoolExecutor(max_workers=3) as ex:
            results = list(ex.map(fetch_one, need_codes))
        ok_cnt = sum(1 for x in results if x)
        log_diag(f"OK 前日比％全件補完(429対策済): 対象={len(need_codes)}社 / 成功={ok_cnt}社")

    for lst in stock_lists:
        for it in lst or []:
            code = str(it.get("code") or "").strip()
            ch = CHART_CACHE.get(code)
            cached = META_CACHE.get(code)
            if it.get("pct") in (None, 0, 0.0):
                if ch and ch.get("pct") is not None:
                    it["pct"] = ch["pct"]
                elif cached and cached.get("pct_verified"):
                    it["pct"] = cached.get("pct", 0.0)
            if not it.get("price"):
                if ch and ch.get("price"):
                    it["price"] = ch["price"]
                elif cached and cached.get("price"):
                    it["price"] = cached["price"]


# --- TDnet 適時開示＋月次網羅判定・売上増減抽出＋「今日のトピック」 ---

TOPIC_CATEGORIES = [
    ("buyback", "自社株買い", "取得決定・ToSTNeT・消却"),
    ("earnings", "決算発表", "決算短信・決算開示"),
    ("dividend", "配当(増配・減配)", "配当予想の修正・記念配"),
    ("guidance", "業績修正", "上方修正・下方修正・差異"),
    ("offering", "増資・売出し", "公募・第三者割当・新株予約権など"),
    ("activist", "大量保有(5%ルール)", "主要株主の異動・大量保有"),
    ("split", "株式分割", "株式分割・株式併合"),
    ("ma", "M&A・TOB・提携", "子会社化・TOB・業務提携"),
    ("index_other", "指数・市場変更・優待", "市場区分変更・株主優待"),
]

MONTHLY_EXCLUDE_KW = (
    "訂正", "自己株式", "自社株", "決算短信", "四半期", "通期決算",
    "株主総会", "配当", "業績予想", "新株予約権", "行使状況", "転換社債",
    "人事", "役員", "ETF", "ETN", "分配金", "基準価額", "日々", "信託財産",
    "上場廃止", "公募", "売出", "借入", "資産の取得", "資産の譲渡",
)

MONTHLY_DIRECT_KW = (
    "月次", "既存店", "全店売上", "月度売上", "月間売上", "月別売上",
    "月間実績", "月間KPI", "マンスリーレポート", "マンスリー・レポート",
    "売上高速報", "売上速報", "営業概況", "月間データ", "月間業績",
    "月間受注", "月間販売", "月間稼働", "月間取扱", "月間取引",
)

MONTHLY_METRIC_KW = (
    "売上", "業績", "営業", "受注", "販売", "実績", "速報", "概況",
    "推移", "報告", "KPI", "稼働", "取扱高", "取引高", "流通総額",
    "GMV", "ARR", "預かり資産", "運用資産", "残高", "契約", "顧客数",
    "会員数", "店舗", "来店", "客数", "客単価", "輸送", "出荷",
    "生産", "成約", "売買代金", "入居率", "RevPAR", "レブパー", "ホテル",
)

MONTH_PREFIX_RE = re.compile(r"(?:20\d{2}年)?\s*(?:1[0-2]|[1-9])月(?:度|分|の)")
MONTH_DIRECT_METRIC_RE = re.compile(
    r"(?:20\d{2}年)?\s*(?:1[0-2]|[1-9])月\s*(?:度|分|の)?\s*"
    r"(?:売上|業績|営業|受注|販売|実績|速報|概況|推移|KPI|稼働|取扱|取引|流通|残高|契約|入居|輸送|出荷|生産|成約|店舗)"
)


def is_monthly_disclosure(title: str) -> bool:
    if not title:
        return False
    if any(ng in title for ng in MONTHLY_EXCLUDE_KW):
        return False
    if any(k in title for k in MONTHLY_DIRECT_KW):
        return True
    if MONTH_DIRECT_METRIC_RE.search(title):
        return True
    if MONTH_PREFIX_RE.search(title) and any(k in title for k in MONTHLY_METRIC_KW):
        return True
    return False


def classify_tdnet_disclosure(title: str):
    if not title or any(ng in title for ng in ("訂正", "質疑応答", "書き起こし")):
        return None, "", False

    if any(k in title for k in ("自己株式", "自社株")):
        if "消却" in title:
            return "buyback", "消却", False
        if "取得状況" in title or "取得結果" in title:
            if "終了" in title:
                return "buyback", "取得状況", False
            return "buyback", "取得状況", True
        if "ToSTNeT" in title or "立会外" in title:
            return "buyback", "ToSTNeT", False
        if any(k in title for k in ("取得に係る事項", "取得に関するお知らせ", "取得枠", "自社株買い")):
            return "buyback", "取得決定", False
        return None, "", False

    if is_monthly_disclosure(title):
        return "monthly", "月次", False

    if "説明資料" in title:
        return None, "", False

    if any(k in title for k in ("決算短信", "四半期決算", "通期決算", "決算発表予定", "決算の開示予定")):
        return "earnings", "決算", False

    if any(k in title for k in ("業績予想の修正", "上方修正", "下方修正", "業績予想と実績との差異", "業績予想に関するお知らせ")):
        tag = "上方修正" if "上方" in title else ("下方修正" if "下方" in title else "業績修正")
        return "guidance", tag, False

    if any(k in title for k in ("配当予想の修正", "剰余金の配当", "増配", "減配", "記念配", "特別配", "期末配当", "中間配当")):
        tag = "増配" if any(k in title for k in ("増配", "記念配", "特別配")) else ("減配" if "減配" in title else "配当")
        return "dividend", tag, False

    if any(k in title for k in ("公募", "第三者割当", "新株予約権", "新株式発行", "株式の売出し", "売出価格", "ハイブリッド", "劣後特約", "転換社債", "社債型種類株式")):
        tag = "売出し" if "売出" in title else ("社債等" if any(k in title for k in ("社債", "ハイブリッド", "劣後")) else "増資等")
        return "offering", tag, False

    if any(k in title for k in ("主要株主", "大量保有", "筆頭株主", "親会社等")):
        return "activist", "大量保有", False

    if any(k in title for k in ("株式分割", "株式の分割", "株式併合")):
        return "split", "分割" if "分割" in title else "併合", False

    if any(k in title for k in ("公開買付", "TOB", "子会社化", "株式の取得", "株式取得", "吸収合併", "経営統合", "資本業務提携", "業務提携", "事業譲渡", "買収")):
        tag = "TOB" if any(k in title for k in ("公開買付", "TOB")) else ("提携" if "提携" in title else "M&A")
        return "ma", tag, False

    if any(k in title for k in ("株主優待", "市場区分", "プライム市場", "上場維持基準")):
        tag = "優待" if "優待" in title else "市場変更"
        return "index_other", tag, False

    return None, "", False


def extract_pdf_text(pdf_url: str, max_pages: int = 2) -> str:
    if not pdf_url:
        return ""
    try:
        from pypdf import PdfReader
    except Exception:
        return ""
    try:
        res = safe_get(pdf_url, sleep_sec=0.08, timeout=9, retries=0)
        reader = PdfReader(io.BytesIO(res.content))
        parts = []
        for p in reader.pages[:max_pages]:
            txt = p.extract_text() or ""
            if txt:
                parts.append(txt)
        return normalize_symbols("\n".join(parts))
    except Exception:
        return ""


def summarize_earnings_pdf(pdf_text: str) -> str:
    if not pdf_text:
        return ""
    lines = [re.sub(r"\s+", " ", ln).strip() for ln in pdf_text.splitlines() if len(ln.strip()) >= 6]
    priority_kw = (
        "取得し得る株式の総数", "取得価額の総額", "上限", "消却する株式",
        "発行済株式総数に対する割合", "公開買付価格", "買付価格", "買収", "子会社化",
        "上方修正", "下方修正", "増配", "減配", "年間配当", "期末配当",
        "営業利益", "経常利益", "親会社株主に帰属する当期純利益", "売上高",
        "億円", "百万円", "分割", "%",
    )
    ng_kw = (
        "問い合わせ先", "電話番号", "コード番号", "代表者", "証券コード",
        "上場取引所", "問合せ先", "役職・氏名", "URL", "http", "各位",
    )
    picked = []
    for ln in lines:
        if len(ln) > 140:
            ln = ln[:140]
        if any(ng in ln for ng in ng_kw):
            continue
        if re.search(r"\d", ln) and any(k in ln for k in priority_kw):
            if ln not in picked:
                picked.append(ln)
                if len(picked) >= 2:
                    break
    summary = " / ".join(picked)
    return (summary[:130] + "…") if len(summary) > 130 else summary


def extract_monthly_metrics(pdf_text: str, title: str = "") -> dict:
    combined = normalize_symbols(f"{title}\n{pdf_text or ''}")
    norm = combined.replace("▲", "-").replace("△", "-")

    yoy_pct = None
    yoy_raw = None
    metric_label = ""
    trend = "unknown"

    def interpret_pct(raw_str: str, ctx_str: str = ""):
        s = raw_str.strip()
        val = float(s)
        has_sign = s.startswith(("+", "-"))
        if has_sign:
            return round(val, 1), None
        if "増" in ctx_str:
            return round(abs(val), 1), None
        if "減" in ctx_str:
            return round(-abs(val), 1), None
        if 50.0 <= val <= 250.0:
            return round(val - 100.0, 1), round(val, 1)
        if 0.0 <= val < 50.0:
            return round(val, 1), None
        return None, None

    patterns = [
        ("既存店", r"既存店(?:売上高?|売上)?[^\n%]{0,35}?([+-]?\d{1,3}(?:\.\d+)?)\s*%(\s*[増減])?"),
        ("全店", r"全店(?:売上高?|売上)?[^\n%]{0,35}?([+-]?\d{1,3}(?:\.\d+)?)\s*%(\s*[増減])?"),
        ("売上高", r"(?:連結|単体|月次|全社)?(?:売上高|売上|受注高|取扱高|取引高|流通総額)[^\n%]{0,35}?([+-]?\d{1,3}(?:\.\d+)?)\s*%(\s*[増減])?"),
        ("前年比", r"(?:前年同月比|前年同期比|前年比|対前年|YoY)[^\n%]{0,35}?([+-]?\d{1,3}(?:\.\d+)?)\s*%(\s*[増減])?"),
    ]
    for lbl, pat in patterns:
        m = re.search(pat, norm, re.I)
        if m:
            yoy, raw_v = interpret_pct(m.group(1), m.group(2) or "")
            if yoy is not None and -95.0 <= yoy <= 300.0:
                yoy_pct = yoy
                yoy_raw = raw_v
                metric_label = lbl
                break

    if yoy_pct is None and pdf_text:
        for ln in norm.splitlines():
            clean_ln = re.sub(r"\s+", " ", ln).strip()
            if not clean_ln or len(clean_ln) > 160:
                continue
            for lbl, kw in (("既存店", "既存店"), ("全店", "全店"), ("前年比", "前年同月比"), ("前年比", "前年比")):
                if kw in clean_ln:
                    nums = re.findall(r"(?<![\d/.-])([+-]?\d{2,3}\.\d)(?![\d/.-])", clean_ln)
                    cands = [n for n in nums if (n.startswith(("+", "-")) and -90.0 <= float(n) <= 200.0) or (60.0 <= float(n) <= 190.0)]
                    if cands:
                        yoy, raw_v = interpret_pct(cands[-1] if len(cands) <= 6 else cands[0])
                        if yoy is not None:
                            yoy_pct = yoy
                            yoy_raw = raw_v
                            metric_label = lbl
                            break
            if yoy_pct is not None:
                break

    if yoy_pct is not None:
        trend = "up" if yoy_pct > 0 else ("down" if yoy_pct < 0 else "flat")
    else:
        up_hits = len(re.findall(r"前年(?:同月|同期)?を?上回|増収|増加|伸長|好調|プラス|過去最高|堅調", norm))
        down_hits = len(re.findall(r"前年(?:同月|同期)?を?下回|減収|減少|マイナス|苦戦|軟調|落ち込", norm))
        if up_hits > down_hits and up_hits >= 1:
            trend = "up"
        elif down_hits > up_hits and down_hits >= 1:
            trend = "down"

    summary = ""
    if pdf_text:
        lines = [re.sub(r"\s+", " ", ln).strip() for ln in pdf_text.splitlines() if len(ln.strip()) >= 8]
        picked = []
        for ln in lines:
            if re.search(r"\d", ln) and any(k in ln for k in ("既存店", "全店", "前年", "売上", "受注", "稼働", "残高", "取扱", "%")):
                if not any(ng in ln for ng in ("問い合わせ先", "電話番号", "代表取締役", "コード番号", "お知らせいたします")):
                    picked.append(ln)
                    if len(picked) >= 2:
                        break
        summary = " / ".join(picked)
        if len(summary) > 115:
            summary = summary[:115] + "…"

    return {
        "detail": summary,
        "yoyPct": yoy_pct,
        "yoyRawPct": yoy_raw,
        "metricLabel": metric_label,
        "trend": trend,
    }


def fetch_tdnet_topics_and_monthly(now_jst: datetime, mcap_loaded_count: int, activist_holdings=None):
    date_str = now_jst.strftime("%Y%m%d")
    raw_disclosures = []
    monthly_all = []
    seen_urls = set()
    scanned_pages = 0
    TDNET_BY_CODE.clear()

    for page_no in range(1, 31):
        url = f"https://www.release.tdnet.info/inbs/I_list_{page_no:03d}_{date_str}.html"
        try:
            res = safe_get(url, sleep_sec=0.14, timeout=10, retries=0)
        except Exception:
            break
        soup = BeautifulSoup(res.text, "html.parser")
        rows = soup.select("table#main-list-table tr") or soup.select("table tr")
        if not rows:
            break
        scanned_pages += 1
        found_pdf_in_page = False

        for tr in rows:
            a = tr.select_one("a[href$='.pdf']")
            if not a:
                continue
            found_pdf_in_page = True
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

            cat_id, sub_tag, is_status_only = classify_tdnet_disclosure(title)
            if not cat_id:
                continue
            seen_urls.add(pdf_url)

            TDNET_BY_CODE.setdefault(code, []).append({
                "kind": "開示",
                "time": f"今日 {time_str}",
                "tag": sub_tag,
                "title": title,
                "url": pdf_url,
            })

            if cat_id == "monthly":
                monthly_all.append({
                    "code": code,
                    "name": name,
                    "period": f"今日 {time_str}",
                    "title": title,
                    "detail": "",
                    "summary": title,
                    "yoyPct": None,
                    "yoyRawPct": None,
                    "metricLabel": "",
                    "trend": "unknown",
                    "url": pdf_url,
                })
                continue

            raw_disclosures.append({
                "code": code,
                "name": name,
                "catId": cat_id,
                "tag": sub_tag,
                "isStatusOnly": is_status_only,
                "time": f"今日 {time_str}",
                "rawTime": time_str,
                "title": title,
                "detail": "",
                "url": pdf_url,
            })

        if not found_pdf_in_page:
            break

    monthly_missing_codes = list({m["code"] for m in monthly_all if not (META_CACHE.get(m["code"]) or {}).get("marketCap")})[:50]
    if monthly_missing_codes:
        with ThreadPoolExecutor(max_workers=4) as ex:
            list(ex.map(lambda c: fetch_stock_meta_for_code(c, need_price=True, need_mcap=True), monthly_missing_codes))

    if mcap_loaded_count < 300:
        unique_codes = list({r["code"] for r in raw_disclosures})
        missing = [c for c in unique_codes if not (META_CACHE.get(c) or {}).get("marketCap")][:50]
        if missing:
            with ThreadPoolExecutor(max_workers=4) as ex:
                list(ex.map(lambda c: fetch_stock_meta_for_code(c, need_price=True, need_mcap=True), missing))

    target_recs = [r for r in raw_disclosures if (META_CACHE.get(r["code"]) or {}).get("marketCap", 0.0) >= 1e11]

    need_pr_codes = list({r["code"] for r in target_recs if not (META_CACHE.get(r["code"]) or {}).get("pct_verified")})[:50]
    if need_pr_codes:
        with ThreadPoolExecutor(max_workers=3) as ex:
            list(ex.map(lambda c: fetch_stock_meta_for_code(c, need_price=True, need_mcap=False), need_pr_codes))

    target_recs.sort(key=lambda r: (META_CACHE.get(r["code"]) or {}).get("marketCap", 0.0), reverse=True)

    def attach_pdf_detail(rec):
        if rec["isStatusOnly"]:
            return rec
        pdf_txt = extract_pdf_text(rec["url"], max_pages=2)
        rec["detail"] = summarize_earnings_pdf(pdf_txt)
        return rec

    with ThreadPoolExecutor(max_workers=6) as ex:
        head_recs = list(ex.map(attach_pdf_detail, target_recs[:35]))
    target_recs = head_recs + target_recs[35:]

    existing_activist_keys = {
        (r["code"], re.sub(r"\s+", "", r["title"])[:14])
        for r in target_recs
        if r.get("catId") == "activist"
    }
    for ah in activist_holdings or []:
        t = str(ah.get("title") or "")
        code = str(ah.get("code") or "").strip()
        if not re.match(r"^[0-9A-Z]{4}$", code):
            cm = re.search(r"[<＜【\[\(（]([0-9A-Z]{4})[>＞】\]\)）]", t)
            code = cm.group(1) if cm else ""
        if not code:
            continue
        meta = META_CACHE.get(code) or {}
        mcap_v = float(ah.get("marketCap") or meta.get("marketCap") or 0.0)
        if mcap_v < 1e11:
            continue

        action = str(ah.get("action") or "")
        if action in ("新規5%超", "買い増し", "減少", "5%未満", "変更"):
            sub_tag = action
        elif any(k in t for k in ("買い増し", "買増", "増加")):
            sub_tag = "買い増し"
        elif any(k in t for k in ("5%未満", "5％未満")):
            sub_tag = "5%未満"
        elif any(k in t for k in ("減少", "売却")):
            sub_tag = "減少"
        else:
            sub_tag = "新規5%超"

        holder = str(ah.get("holder") or "").strip()
        report_type = str(ah.get("reportType") or "").strip()
        disp_title = f"{holder} {report_type}".strip() if holder else t
        if ah.get("isActivist") and holder and "アクティビスト" not in disp_title:
            disp_title = f"★ {disp_title}"

        detail_parts = []
        if ah.get("ratioText"):
            detail_parts.append(f"保有比率 {ah['ratioText']}")
        if ah.get("obligationDate"):
            detail_parts.append(f"義務発生日 {ah['obligationDate']}")
        if ah.get("coHolders"):
            detail_parts.append(f"共同保有: {ah['coHolders']}")
        detail_txt = " ／ ".join(detail_parts)

        tm_s = str(ah.get("time") or "").strip()
        disp_tm = f"今日 {tm_s}" if re.match(r"^\d{1,2}:\d{2}$", tm_s) else (tm_s or "速報")
        dedup_k = (code, re.sub(r"\s+", "", disp_title)[:14])
        if dedup_k in existing_activist_keys:
            continue
        existing_activist_keys.add(dedup_k)

        target_recs.append({
            "code": code,
            "name": ah.get("name") or meta.get("name") or t.split("について")[0][:16],
            "catId": "activist",
            "tag": sub_tag,
            "badgeType": "5%",
            "isStatusOnly": False,
            "time": disp_tm,
            "rawTime": tm_s,
            "title": disp_title,
            "detail": detail_txt,
            "url": ah.get("url") or "",
        })

    def enrich_monthly(item):
        pdf_txt = extract_pdf_text(item["url"], max_pages=2)
        m = extract_monthly_metrics(pdf_txt, title=item.get("title", ""))
        item["yoyPct"] = m["yoyPct"]
        item["yoyRawPct"] = m["yoyRawPct"]
        item["metricLabel"] = m["metricLabel"]
        item["trend"] = m["trend"]
        item["detail"] = m["detail"]
        item["summary"] = f"{item['title']}｜{m['detail']}" if m["detail"] else item["title"]
        return item

    with ThreadPoolExecutor(max_workers=6) as ex:
        enriched_m_head = list(ex.map(enrich_monthly, monthly_all[:45]))
    for rest in monthly_all[45:]:
        m = extract_monthly_metrics("", title=rest.get("title", ""))
        rest["yoyPct"] = m["yoyPct"]
        rest["yoyRawPct"] = m["yoyRawPct"]
        rest["metricLabel"] = m["metricLabel"]
        rest["trend"] = m["trend"]
    monthly_all = enriched_m_head + monthly_all[45:]
    monthly_all = attach_mcap_and_pct(monthly_all, max_fetch_missing=50)

    categories_out = []
    empty_categories = []
    total_topic_companies = 0

    for cat_id, label, sub in TOPIC_CATEGORIES:
        recs_in_cat = [r for r in target_recs if r["catId"] == cat_id]
        if not recs_in_cat:
            empty_categories.append(label)
            continue

        by_code = {}
        for r in recs_in_cat:
            by_code.setdefault(r["code"], []).append(r)

        companies = []
        status_only_companies = []
        for code, dlist in by_code.items():
            meta = META_CACHE.get(code) or {}
            comp_obj = {
                "code": code,
                "name": dlist[0]["name"],
                "market": meta.get("market", "P"),
                "marketCap": meta.get("marketCap", 0.0),
                "marketCapLabel": format_mcap_ja(meta.get("marketCap", 0.0)),
                "price": meta.get("price", ""),
                "pct": meta.get("pct", 0.0),
                "disclosures": [
                    {
                        "time": d["time"],
                        "tag": d["tag"],
                        "badgeType": d.get("badgeType", "開示"),
                        "title": d["title"],
                        "detail": d["detail"],
                        "url": d["url"],
                    }
                    for d in dlist
                ],
            }
            if cat_id == "buyback" and all(d["isStatusOnly"] for d in dlist):
                status_only_companies.append(comp_obj)
            else:
                companies.append(comp_obj)

        companies.sort(key=lambda x: x["marketCap"], reverse=True)
        status_only_companies.sort(key=lambda x: x["marketCap"], reverse=True)

        if not companies and not status_only_companies:
            empty_categories.append(label)
            continue

        total_topic_companies += len(companies)
        categories_out.append({
            "id": cat_id,
            "label": label,
            "sub": sub,
            "count": len(companies),
            "companies": companies,
            "statusOnly": status_only_companies,
        })

    topics_payload = {
        "minMcapLabel": "時価総額1,000億円以上",
        "totalCount": total_topic_companies,
        "categories": categories_out,
        "emptyCategories": empty_categories,
    }
    up_m = sum(1 for x in monthly_all if x.get("trend") == "up")
    dn_m = sum(1 for x in monthly_all if x.get("trend") == "down")
    log_diag(f"OK TDnet走査({scanned_pages}p): トピック={total_topic_companies}社 / 月次={len(monthly_all)}件(増{up_m}/減{dn_m})")
    return topics_payload, monthly_all


# --- 複数ソース相場ニュース ---

NEWS_EXCLUDE_KEYWORDS = (
    "話題株ピックアップ", "【夕刊】", "【朝刊】", "【昼刊】", "【特集】",
    "動いた株・できた株", "本日の【", "明日の", "今週の", "来週の",
    "ダイジェスト", "まとめ", "一覧", "ランキング", "スケジュール",
    "注目トピックス", "材料株", "前場の注目", "後場の注目",
    "225オプション", "225先物", "先物ミニ", "手口情報", "権利行使価格",
    "ウエルスアドバイザー", "出来高変化率", "PTS", "銘柄レーダー",
    "きょうの株価材料", "テクニカル", "レーティング", "目標株価",
    "株価チャート", "リアルタイムチャート", "銘柄情報",
)

NEWS_EXCLUDE_LOWER = (
    "stock price", "price quote", "quote", "exchange rate",
    "currency", "bloomberg.com", "market cap", "ticker",
)

US_NEWS_KW = (
    "米国株", "米株", "NYダウ", "ダウ", "ナスダック", "S&P", "米ブリストル", "ゴールドマン",
    "エヌビディア", "アップル", "マイクロソフト", "アマゾン", "メタ", "テスラ", "オラクル",
    "ブロードコム", "アルファベット", "オープンAI", "OpenAI", "米成長率", "米経済", "米景気",
    "米雇用", "米CPI", "米PPI", "米小売", "米金利", "米国債", "ウォール街", "FRB", "FOMC", "トランプ",
)
MACRO_NEWS_KW = (
    "マクロ", "日銀", "FRB", "FOMC", "ECB", "利上げ", "利下げ", "政策金利", "金利",
    "国債", "財政", "財務相", "為替", "ドル円", "ドル安", "ドル高", "円安", "円高",
    "CPI", "PPI", "GDP", "インフレ", "物価", "短観", "関税", "中国経済", "成長率",
    "原油", "金価格", "中東", "G20", "歳出", "経常収支", "貿易統計", "金融政策",
)
JP_NEWS_KW = (
    "日本市況", "日経平均", "東証", "TOPIX", "日本株", "東京株式", "自社株", "増配",
    "上方修正", "下方修正", "トヨタ", "ソニー", "ソフトバンク", "任天堂", "ファーストリテ",
    "キーエンス", "日立", "三菱", "三井", "住友", "みずほ", "半導体株", "値がさ株",
)


def classify_news_tags(title: str, default_tag: str = "日本株"):
    tags = []
    if any(k in title for k in JP_NEWS_KW):
        tags.append("日本株")
    if any(k in title for k in US_NEWS_KW) or re.search(r"^米[ァ-ヶ一-龥A-Z]", title):
        tags.append("米国株")
    if any(k in title for k in MACRO_NEWS_KW):
        tags.append("マクロ")
    if not tags:
        tags.append(default_tag)
    return tags[:2]


def is_informative_headline(title: str) -> bool:
    if not title or len(title) < 12:
        return False
    if any(ng in title for ng in NEWS_EXCLUDE_KEYWORDS):
        return False
    low = title.lower()
    if any(ng in low for ng in NEWS_EXCLUDE_LOWER):
        return False
    if re.search(r"[ｦ-ﾟ]", title):
        return False
    if re.search(r"\b[A-Z]{3}\s+to\s+[A-Z]{3}\b", title):
        return False
    ja_chars = len(re.findall(r"[ぁ-ん一-龥]", title))
    if ja_chars < 6:
        return False
    ascii_letters = len(re.findall(r"[A-Za-z]", title))
    if ascii_letters > len(title) * 0.45:
        return False
    if title.count("、") >= 3 and not re.search(r"(\d|円|%|増|減|高|安|上|下|修正|増配|自社株|利上げ|利下げ|決算|金利|関税)", title):
        return False
    return True


def fetch_multi_source_news(yahoo_news):
    sources = [
        ("Bloomberg", "マクロ", "site:bloomberg.co.jp/news (日銀 OR 財務相 OR 国債 OR 為替 OR ドル OR FRB OR 金利 OR 成長率) -Quote -\"Exchange Rate\" when:2d", 7),
        ("Bloomberg", "米国株", "site:bloomberg.co.jp/news (米国株 OR 米 OR ゴールドマン OR AI OR 半導体 OR 株価急落 OR 株価急伸) -Quote when:2d", 6),
        ("Bloomberg", "日本株", "site:bloomberg.co.jp/news (日本市況 OR 日本株 OR 日経平均 OR 東証) -Quote when:2d", 5),
        ("日経", "日本株", "site:nikkei.com (日経平均 OR 東証 OR 米国株 OR 関税 OR 日銀 OR 半導体 OR AI OR 決算) when:2d", 7),
        ("Reuters", "マクロ", "site:jp.reuters.com (東京株式 OR 米国株式 OR 日銀 OR FRB OR 為替 OR 関税) when:2d", 6),
        ("株探", "日本株", "site:kabutan.jp (日経平均 OR 上方修正 OR 増配 OR 自社株買い) when:2d", 4),
    ]
    now_jst = datetime.now(JST)
    max_age_sec = 84 * 3600
    collected = []
    seen_titles = set()

    for media, default_tag, query, limit in sources:
        rss_url = f"https://news.google.com/rss/search?q={quote_plus(query)}&hl=ja&gl=JP&ceid=JP:ja"
        try:
            res = safe_get(rss_url, sleep_sec=0.2, timeout=10)
            root = ET.fromstring(res.content)
            count = 0
            for item in root.findall(".//item"):
                raw_title = normalize_symbols((item.findtext("title") or "").strip())
                link = (item.findtext("link") or "").strip()
                pub = (item.findtext("pubDate") or "").strip()
                if not raw_title or not link or not pub:
                    continue
                clean_title = re.sub(r"\s*-\s*[^-]+$", "", raw_title).strip()
                clean_title = re.sub(r"\s*-\s*(?:Bloomberg|Reuters|日本経済新聞|株探)$", "", clean_title, flags=re.I).strip()
                key = re.sub(r"\s+", "", clean_title)[:18]
                if not is_informative_headline(clean_title) or key in seen_titles:
                    continue

                try:
                    dt = parsedate_to_datetime(pub).astimezone(JST)
                    ts = dt.timestamp()
                except Exception:
                    continue
                if (now_jst.timestamp() - ts) > max_age_sec:
                    continue

                seen_titles.add(key)
                time_str = dt.strftime("%H:%M") if dt.date() == now_jst.date() else dt.strftime("%m/%d %H:%M")

                collected.append({
                    "time": time_str,
                    "tags": classify_news_tags(clean_title, default_tag),
                    "title": clean_title,
                    "url": link,
                    "source": media,
                    "_ts": ts,
                })
                count += 1
                if count >= limit:
                    break
        except Exception as e:
            log_diag(f"WARN ニュース[{media}/{default_tag}] 失敗: {e}")

    y_count = 0
    for yn in yahoo_news or []:
        t = (yn.get("title") or "").strip()
        key = re.sub(r"\s+", "", t)[:18]
        if not is_informative_headline(t) or key in seen_titles:
            continue
        seen_titles.add(key)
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
            "tags": classify_news_tags(t, "日本株"),
            "title": t,
            "url": yn.get("url") or "",
            "source": "Yahoo",
            "_ts": ts,
        })
        y_count += 1
        if y_count >= 3:
            break

    collected.sort(key=lambda x: x.get("_ts", 0.0), reverse=True)
    log_diag(f"OK ニュース統合(v55.1): {len(collected[:30])}件")
    return [
        {"time": x["time"], "tags": x["tags"], "title": x["title"], "url": x["url"], "source": x["source"]}
        for x in collected[:30]
    ]


def fetch_yahoo_jp_ranking(ranking_type: str, label: str, limit: int = 50, max_pages: int = 2):
    """Yahoo!ファイナンス日本の東証プライムランキングから銘柄・価格・前日比％・売買代金を確実に抽出"""
    stocks, seen, total_count = [], set(), 0
    is_turnover = "tradingValue" in ranking_type
    extra_q = "&term=daily" if ranking_type in ("up", "down", "tradingValueHigh") else ""

    for page in range(1, max_pages + 1):
        url = f"https://finance.yahoo.co.jp/stocks/ranking/{ranking_type}?market=tokyo1{extra_q}&page={page}"
        try:
            html = safe_get(url, sleep_sec=0.3, timeout=12).text
        except Exception:
            break

        soup = BeautifulSoup(html, "html.parser")
        html_pct_map, html_tv_map = extract_html_table_pct_map(soup, ranking_type)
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
                pct_val = extract_pct_from_yahoo_item(it, ranking_type)
                if pct_val == 0.0 and code in html_pct_map:
                    pct_val = html_pct_map[code]
                tv_oku = 0
                if is_turnover:
                    tv_raw = parse_float(str(it.get("tradingValue") or it.get("value") or 0), 0.0)
                    tv_oku = int(round(tv_raw / 1e8)) if tv_raw >= 1e8 else (int(round(tv_raw / 1e5)) if tv_raw >= 1e5 else 0)
                    if tv_oku == 0 and code in html_tv_map:
                        tv_oku = html_tv_map[code]
                seen.add(code)
                stocks.append({
                    "code": code,
                    "name": name.replace("(株)", "").strip(),
                    "market": "P",
                    "sector": "東証プライム",
                    "price": price_str,
                    "pct": pct_val,
                    "turnoverOku": tv_oku,
                })
                added += 1
                if len(stocks) >= limit:
                    log_diag(f"OK ランキング[{label}]: {len(stocks)}件 (％取得済={sum(1 for x in stocks if x['pct'] != 0)}件)")
                    return stocks, max(total_count, len(stocks))

        if added == 0:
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
                pct_val = html_pct_map.get(code, 0.0)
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
                    "name": a.get_text(" ", strip=True).replace("(株)", "").strip(),
                    "market": "P",
                    "sector": "東証プライム",
                    "price": price_str,
                    "pct": pct_val,
                    "turnoverOku": html_tv_map.get(code, 0),
                })
                added += 1
                if len(stocks) >= limit:
                    log_diag(f"OK ランキングHTML[{label}]: {len(stocks)}件 (％取得済={sum(1 for x in stocks if x['pct'] != 0)}件)")
                    return stocks, max(total_count, len(stocks))
        if added == 0:
            break

    log_diag(f"OK ランキング[{label}]: {len(stocks)}件 (％取得済={sum(1 for x in stocks if x['pct'] != 0)}件)")
    return stocks, max(total_count, len(stocks))


def merge_large_cap_movers(gainers, losers):
    """時価総額1,000億円以上の値動き銘柄を大幅高安リストへ自動マージ（大型株の取りこぼし防止）"""
    g_codes = {x["code"] for x in gainers}
    l_codes = {x["code"] for x in losers}
    for code, m in META_CACHE.items():
        if not m.get("pct_verified"):
            continue
        mc = m.get("marketCap", 0.0)
        pct = float(m.get("pct", 0.0) or 0.0)
        name = m.get("name", "")
        price = m.get("price", "")
        if mc < 1e11 or not name or not price:
            continue
        item = {
            "code": code,
            "name": name,
            "market": m.get("market", "P"),
            "sector": "東証プライム",
            "price": price,
            "pct": round(pct, 2),
            "turnoverOku": 0,
            "marketCap": mc,
            "marketCapLabel": format_mcap_ja(mc),
        }
        if pct >= 1.5 and code not in g_codes:
            gainers.append(item)
            g_codes.add(code)
        elif pct <= -1.5 and code not in l_codes:
            losers.append(item)
            l_codes.add(code)

    gainers.sort(key=lambda x: float(x.get("pct", 0.0)), reverse=True)
    losers.sort(key=lambda x: float(x.get("pct", 0.0)))
    return gainers[:80], losers[:80]


def attach_mover_reasons(gainers, losers, now_jst: datetime, extra_news=None, activist_holdings=None, monthly_reports=None):
    """
    大きく動いた銘柄の値動き根拠（材料・開示・報道）を5ソース横断で探索・優先度付きで最大2件付与：
    1) 当日TDnet開示 ＋ 取得済みの相場ニュース・大量保有・月次とのクロス照合（0秒）
    2) 株探 個別銘柄ニュース（最大50社）
    3) Yahoo!ファイナンス 個別銘柄ニュース（株探で有力根拠がない最大35社）
    4) Google News RSS 個別材料検索（それでも根拠不足の最大20社）
    """
    monthly_by_code = {}
    for m in monthly_reports or []:
        c = str(m.get("code") or "").strip()
        if re.match(r"^[0-9A-Z]{4}$", c):
            monthly_by_code.setdefault(c, []).append(m)

    pool_items = {}
    for lst in (gainers, losers):
        for it in lst:
            code = str(it.get("code") or "").strip()
            name = str(it.get("name") or "").strip()
            tokens = clean_company_name_tokens(name)
            base_reasons = []

            for d in (TDNET_BY_CODE.get(code) or [])[:2]:
                base_reasons.append({"kind": "開示", "time": d["time"], "title": d["title"], "url": d["url"]})

            for m in (monthly_by_code.get(code) or [])[:1]:
                t_lbl = m.get("title") or m.get("summary") or ""
                if m.get("yoyPct") is not None:
                    t_lbl = f"月次({m.get('metricLabel') or '前年比'} {m['yoyPct']:+.1f}%) {t_lbl}"
                base_reasons.append({"kind": "月次", "time": m.get("period") or "今日", "title": t_lbl, "url": m.get("url") or ""})

            for ah in activist_holdings or []:
                ah_code = str(ah.get("code") or "").strip()
                at = unicodedata.normalize("NFKC", str(ah.get("title") or ""))
                if (ah_code and ah_code == code) or (code in at) or any(tok in at for tok in tokens if len(tok) >= 3):
                    holder = str(ah.get("holder") or "").strip()
                    ratio_txt = str(ah.get("ratioText") or "").strip()
                    action = str(ah.get("action") or "").strip()
                    if holder and ratio_txt:
                        ah_title = f"{holder}（{action} {ratio_txt}）"
                    else:
                        ah_title = ah.get("title") or ""
                    base_reasons.append({
                        "kind": "5%",
                        "time": ah.get("time") or "速報",
                        "title": ah_title,
                        "url": ah.get("url") or "",
                    })
                    break

            for nw in extra_news or []:
                nt = unicodedata.normalize("NFKC", str(nw.get("title") or ""))
                if code in nt or any(tok in nt for tok in tokens if len(tok) >= 3):
                    base_reasons.append({"kind": "報道", "time": nw.get("time") or "", "title": nw.get("title") or "", "url": nw.get("url") or ""})
                    break

            it["reasons"] = base_reasons
            if code and code not in pool_items:
                pool_items[code] = {"code": code, "name": name, "tokens": tokens}

    target_codes = []
    seen_t = set()

    def pick_codes(lst):
        buckets = [
            lst[:15],
            [x for x in lst if x.get("marketCap", 0) >= 1e11][:12],
            [x for x in lst if x.get("marketCap", 0) >= 5e11][:12],
        ]
        for b in buckets:
            for it in b:
                c = str(it.get("code") or "").strip()
                if c and c in pool_items and c not in seen_t and len(target_codes) < 50:
                    seen_t.add(c)
                    target_codes.append(c)

    pick_codes(gainers)
    pick_codes(losers)

    ext_reasons = {c: [] for c in target_codes}

    if target_codes:
        def run_kabutan(c):
            return c, fetch_kabutan_stock_news(c, pool_items[c]["name"], now_jst, max_items=3)

        with ThreadPoolExecutor(max_workers=5) as ex:
            for c, rs in ex.map(run_kabutan, target_codes):
                if rs:
                    ext_reasons[c].extend(rs)

    def has_strong_reason(code_str):
        cands = ext_reasons.get(code_str, [])
        toks = pool_items[code_str]["tokens"]
        return any(score_mover_reason(r, toks, code_str) >= 48.0 for r in cands)

    need_yahoo = [c for c in target_codes if not has_strong_reason(c)][:35]
    if need_yahoo:
        def run_yahoo(c):
            return c, fetch_yahoo_stock_news(c, pool_items[c]["name"], now_jst, max_items=3)

        with ThreadPoolExecutor(max_workers=5) as ex:
            for c, rs in ex.map(run_yahoo, need_yahoo):
                if rs:
                    ext_reasons[c].extend(rs)

    need_google = [
        c for c in target_codes
        if not ext_reasons.get(c) and not (TDNET_BY_CODE.get(c)) and not monthly_by_code.get(c)
    ][:20]
    if need_google:
        def run_google(c):
            return c, fetch_google_stock_reason_news(c, pool_items[c]["name"], now_jst, max_items=2)

        with ThreadPoolExecutor(max_workers=5) as ex:
            for c, rs in ex.map(run_google, need_google):
                if rs:
                    ext_reasons[c].extend(rs)

    attached_cnt = 0
    for lst in (gainers, losers):
        for it in lst:
            code = str(it.get("code") or "").strip()
            tokens = (pool_items.get(code) or {}).get("tokens") or clean_company_name_tokens(it.get("name", ""))
            combined = list(ext_reasons.get(code) or []) + list(it.get("reasons") or [])

            deduped = []
            seen_k = set()
            for r in combined:
                t_norm = unicodedata.normalize("NFKC", str(r.get("title") or ""))
                k = re.sub(r"[\s・\-―ー]+", "", t_norm)[:16]
                if k and k not in seen_k:
                    seen_k.add(k)
                    deduped.append(r)

            deduped.sort(key=lambda r: score_mover_reason(r, tokens, code), reverse=True)
            it["reasons"] = deduped[:2]
            if it["reasons"]:
                attached_cnt += 1

    log_diag(
        f"OK 値動き根拠ニュース多段探索(v56): 対象{len(target_codes)}社 "
        f"(Yahoo補完{len(need_yahoo)}社 / Google補完{len(need_google)}社) → 根拠付与={attached_cnt}件"
    )


ACTIVIST_INVESTOR_KW = (
    # 旧村上ファンド系
    "旧村上", "村上ファンド", "村上世彰", "村上貴輝", "野村絢",
    "シティインデックス", "南青山不動産", "レノ", "エスグラント", "オフィスサポート", "MI2", "C&I",
    # 主要アクティビスト・物言う株主
    "エフィッシモ", "Effissimo", "オアシス", "Oasis", "ダルトン", "Dalton",
    "ストラテジックキャピタル", "Strategic Capital", "3Dインベストメント", "3D Investment",
    "シルチェスター", "Silchester", "バリューアクト", "ValueAct", "エリオット", "Elliott",
    "ファラロン", "Farallon", "ひびき・パース", "Hibiki",
    "アセット・バリュー・インベスターズ", "Asset Value Investors", "AVI", "サード・ポイント", "Third Point",
    "パリサー", "Palliser", "いちごアセット", "光通信", "リム・アドバイザーズ", "LIM Advisors",
    "ブランデス", "Brandes", "ニッポン・アクティブ", "Nippon Active", "タイヨウ・ファンド", "Taiyo",
    "ナナホシ", "ファンドノート", "fundnote", "カタリスト", "ロング・コリドー", "WILL FIELD",
    "ミダスキャピタル", "日本成長投資アライアンス", "インテグラル", "ベインキャピタル",
    "カーライル", "KKR", "MBK", "エンデバー・ユナイテッド", "アクティビスト", "物言う株主",
    # 著名個人投資家・注目大株主
    "五味大輔", "片山晃", "井村俊哉", "Kaihou",
)

INSTITUTIONAL_INVESTOR_KW = (
    "ブラックロック", "BlackRock", "バンガード", "Vanguard", "野村証券", "野村証", "野村アセット",
    "三菱UFJ", "三菱ＵＦＪ", "三井住友", "みずほ", "大和アセット", "フィデリティ", "Fidelity",
    "キャピタル・リサーチ", "JPモルガン", "モルガン・スタンレー", "ゴールドマン", "UBS",
    "バークレイズ", "ステート・ストリート", "ベイリー・ギフォード", "シュローダー", "インベスコ",
    "アセットマネジメント", "投資顧問", "キャピタル", "パートナーズ", "ファンド", "アセット",
)

ACTIVIST_NEWS_KW = [
    "大量保有", "変更報告書", "5％超", "5%超", "5％未満", "5%未満", "保有割合",
    "買い増し", "旧村上", "シティインデックス", "エフィッシモ", "オアシス", "ダルトン",
    "ストラテジックキャピタル", "3Dインベストメント", "シルチェスター", "バリューアクト",
    "エリオット", "アセット・バリュー", "いちごアセット", "アクティビスト", "物言う株主",
]


def classify_investor_type(holder: str, co_holders: str = "", title: str = ""):
    """提出者・共同保有者・見出しからアクティビスト／機関投資家を判定"""
    combined = unicodedata.normalize("NFKC", f"{holder} {co_holders} {title}")
    combined_low = combined.lower()
    for kw in ACTIVIST_INVESTOR_KW:
        if kw.lower() in combined_low:
            return True, "アクティビスト"
    for kw in INSTITUTIONAL_INVESTOR_KW:
        if kw.lower() in combined_low:
            return False, "機関・ファンド"
    return False, "個人・事業法人"


def infer_5pct_action(title: str, prev_ratio=None, new_ratio=None) -> str:
    """5%ルールの見出し・保有割合変化から区分を判定"""
    t = unicodedata.normalize("NFKC", title or "")
    if "5%未満" in t or (new_ratio is not None and new_ratio < 5.0):
        return "5%未満"
    if "5%を超えた" in t or "新たに5%" in t or "[大量保有報告書]" in t:
        return "新規5%超"
    if "増加した" in t or "買い増し" in t or "買増" in t or "取得" in t:
        return "買い増し"
    if "減少した" in t or "売却" in t:
        return "減少"
    if "主要株主" in t or "筆頭株主" in t:
        if prev_ratio is not None and new_ratio is not None:
            return "買い増し" if new_ratio > prev_ratio else ("減少" if new_ratio < prev_ratio else "異動")
        return "主要株主異動"
    if prev_ratio is not None and new_ratio is not None:
        if new_ratio > prev_ratio:
            return "買い増し"
        if new_ratio < prev_ratio:
            return "減少"
    return "変更"


DISCLOSURE_5PCT_KW = (
    "大量保有", "変更報告書", "主要株主", "筆頭株主",
    "親会社以外の支配株主", "その他の関係会社", "5%ルール", "5％ルール",
)

DISCLOSURE_5PCT_EXCLUDE_KW = (
    "訂正", "自己株式", "自社株", "新株予約権", "譲渡制限付", "ストックオプション",
    "配当", "業績予想", "決算短信", "人事", "役員",
)


def parse_kabutan_disclosure_5pct_pdf(disc_url: str, code: str, name: str, market: str, title: str, time_lbl: str):
    """
    株探の会社開示情報(https://kabutan.jp/disclosures/pdf/YYYYMMDD/1401.../)に紐づく
    適時開示PDF(tdnet-pdf.kabutan.jp)を読み取り、株主名・保有比率・アクティビスト判定を抽出する。
    """
    out = {
        "code": code,
        "name": name,
        "market": market or "P",
        "holder": "",
        "coHolders": "",
        "action": infer_5pct_action(title),
        "prevRatio": None,
        "newRatio": None,
        "ratioText": "",
        "obligationDate": "",
        "reportType": "会社開示",
        "detail": "",
        "time": time_lbl or "速報",
        "title": title,
        "url": disc_url,
        "source": "株探 会社開示",
    }

    # 株探のPDF閲覧URLから直接PDFファイルURLを組み立てる
    pdf_url = ""
    m_pdf = re.search(r"/disclosures/pdf/(\d{8})/([0-9A-Za-z_-]+)", disc_url)
    if m_pdf:
        pdf_url = f"https://tdnet-pdf.kabutan.jp/{m_pdf.group(1)}/{m_pdf.group(2)}.pdf"
    elif disc_url.lower().endswith(".pdf"):
        pdf_url = disc_url

    pdf_txt = extract_pdf_text(pdf_url, max_pages=2) if pdf_url else ""
    if pdf_txt:
        norm = unicodedata.normalize("NFKC", pdf_txt)

        # 提出者・異動株主名の抽出
        holder_pats = (
            r"(?:名称|氏名|商号又は名称|提出者|異動する株主|当該株主の名称)[^\n:：]{0,12}[:：\s]+([^\n]{2,45})",
            r"([一-龥ァ-ヶA-Za-z0-9・＆&.,\-\s]{3,40}?(?:株式会社|合同会社|ファンド|キャピタル|インベストメント|パートナーズ|アセット|マネジメント|インベスターズ|証券|銀行|L\.P\.|LLC|Ltd\.|Limited|Inc\.))",
        )
        for pat in holder_pats:
            mh = re.search(pat, norm)
            if mh:
                cand = re.sub(r"\s+", " ", mh.group(1)).strip(" 　:：()（）")
                if cand and cand != name and not any(ng in cand for ng in ("所在地", "代表者", "事業内容", "証券コード", "上場取引所")):
                    out["holder"] = cand[:42]
                    break

        # 保有比率（異動前→異動後）の抽出
        m_pair = re.search(r"(\d{1,2}\.\d{1,2})\s*%[^\d%\n]{0,20}(?:→|から|⇒)\s*(\d{1,2}\.\d{1,2})\s*%", norm)
        if m_pair:
            p_v, n_v = round(float(m_pair.group(1)), 2), round(float(m_pair.group(2)), 2)
            out["prevRatio"], out["newRatio"] = p_v, n_v
            diff = round(n_v - p_v, 2)
            out["ratioText"] = f"{p_v:.2f}% → {n_v:.2f}% ({diff:+.2f}pt)"
        else:
            pcts = [float(x) for x in re.findall(r"(\d{1,2}\.\d{2})\s*%", norm) if 0.0 < float(x) <= 95.0]
            if len(pcts) >= 2 and pcts[0] != pcts[1]:
                p_v, n_v = round(pcts[0], 2), round(pcts[1], 2)
                out["prevRatio"], out["newRatio"] = p_v, n_v
                diff = round(n_v - p_v, 2)
                out["ratioText"] = f"{p_v:.2f}% → {n_v:.2f}% ({diff:+.2f}pt)"
            elif len(pcts) == 1:
                out["newRatio"] = round(pcts[0], 2)
                out["ratioText"] = f"{pcts[0]:.2f}%"

        # 異動日・義務発生日
        m_dt = re.search(r"(?:異動年月日|報告義務発生日|提出日)[^\d]{0,10}(20\d{2}[年/-]\d{1,2}[月/-]\d{1,2})", norm)
        if m_dt:
            d_s = re.sub(r"[年月]", "/", m_dt.group(1)).replace("-", "/")
            out["obligationDate"] = d_s

        # PDF抜粋テキスト（1行）
        picked_lines = []
        for ln in norm.splitlines():
            clean_ln = re.sub(r"\s+", " ", ln).strip()
            if len(clean_ln) < 10 or len(clean_ln) > 120:
                continue
            if any(ng in clean_ln for ng in ("問い合わせ先", "電話番号", "コード番号", "各位", "上場取引所", "代表者")):
                continue
            if any(k in clean_ln for k in ("大量保有", "変更報告書", "主要株主", "筆頭株主", "議決権", "保有割合", "所有割合", "%")):
                picked_lines.append(clean_ln)
                if len(picked_lines) >= 2:
                    break
        if picked_lines:
            detail_s = " / ".join(picked_lines)
            out["detail"] = (detail_s[:120] + "…") if len(detail_s) > 120 else detail_s

    out["action"] = infer_5pct_action(title, out["prevRatio"], out["newRatio"])
    is_act, inv_tag = classify_investor_type(out["holder"], out["coHolders"], f"{title} {out['detail']}")
    out["isActivist"] = is_act
    out["investorTag"] = inv_tag
    return out


def fetch_kabutan_disclosures_large_holding(now_jst: datetime, max_pages: int = 5):
    """
    ご指定の株探「会社開示情報」(https://kabutan.jp/disclosures/) を最大5ページ走査し、
    大量保有報告書・変更報告書・主要株主の異動に関する開示を漏れなく収集・PDF解析する。
    """
    raw_hits = []
    seen_urls = set()
    max_age_sec = 14 * 86400
    mkt_map = {"東P": "P", "東S": "S", "東G": "G", "東証P": "P", "東証S": "S", "東証G": "G"}

    for page_no in range(1, max_pages + 1):
        # PC版・スマホ版の両方の構造に対応できるよう順番に試行
        page_urls = [
            f"https://kabutan.jp/disclosures/?page={page_no}",
            f"https://s.kabutan.jp/disclosures/?page={page_no}",
        ]
        html = ""
        for u in page_urls:
            try:
                html = safe_get(u, sleep_sec=0.18, timeout=11, retries=0).text
                if html and ("/disclosures/pdf/" in html or "開示" in html):
                    break
            except Exception:
                continue
        if not html:
            break

        soup = BeautifulSoup(html, "html.parser")
        rows_found_in_page = 0

        for el in soup.select("table tr, li, article"):
            a_pdf = el.select_one("a[href*='/disclosures/pdf/'], a[href*='tdnet-pdf.kabutan.jp']")
            if not a_pdf:
                continue
            rows_found_in_page += 1
            title = normalize_symbols(a_pdf.get_text(" ", strip=True))
            if not title or len(title) < 8:
                continue
            title_nfkc = unicodedata.normalize("NFKC", title)
            if not any(k in title_nfkc for k in DISCLOSURE_5PCT_KW):
                continue
            if any(ng in title_nfkc for ng in DISCLOSURE_5PCT_EXCLUDE_KW):
                continue
            # 英語のみの重複開示はスキップ
            if len(re.findall(r"[ぁ-ん一-龥]", title_nfkc)) < 4:
                continue

            href = a_pdf.get("href", "").strip()
            full_url = href if href.startswith("http") else f"https://kabutan.jp{href}"
            if full_url in seen_urls:
                continue

            row_txt = normalize_symbols(el.get_text(" ", strip=True))
            code = ""
            a_stk = el.select_one("a[href*='/stock/?code='], a[href*='/stocks/']")
            if a_stk:
                cm = re.search(r"(?:code=|/stocks/)([0-9A-Z]{4})", a_stk.get("href", ""))
                if cm:
                    code = cm.group(1)
            if not code:
                cm = re.search(r"\b([0-9][0-9A-Z]{3})\b", row_txt)
                if cm and not cm.group(1).startswith("202"):
                    code = cm.group(1)

            # 社名の抽出
            name = ""
            if a_stk:
                st_txt = normalize_symbols(a_stk.get_text(" ", strip=True))
                if st_txt and st_txt != code:
                    name = st_txt
            if not name and "、" in title:
                name = title.split("、", 1)[0].strip()[:24]
                title = title.split("、", 1)[1].strip()
            elif not name and code and code in META_CACHE:
                name = META_CACHE[code].get("name", "")

            mkt = "P"
            for mk_k, mk_v in mkt_map.items():
                if mk_k in row_txt:
                    mkt = mk_v
                    break

            time_el = el.select_one("time")
            iso_attr = time_el.get("datetime", "") if time_el else ""
            time_txt = time_el.get_text(" ", strip=True) if time_el else row_txt
            dt_obj = parse_jp_news_datetime(time_txt, now_jst, iso_attr=iso_attr) or parse_jp_news_datetime(row_txt, now_jst)
            if dt_obj is None:
                m_url_d = re.search(r"/(\d{4})(\d{2})(\d{2})/", full_url)
                if m_url_d:
                    try:
                        dt_obj = datetime(int(m_url_d.group(1)), int(m_url_d.group(2)), int(m_url_d.group(3)), 15, 30, tzinfo=JST)
                    except Exception:
                        pass
            if dt_obj is not None and (now_jst - dt_obj).total_seconds() > max_age_sec:
                continue

            seen_urls.add(full_url)
            raw_hits.append({
                "url": full_url,
                "code": code,
                "name": name,
                "market": mkt,
                "title": title,
                "time": format_relative_time_label(dt_obj, now_jst) if dt_obj else "開示",
                "_ts": dt_obj.timestamp() if dt_obj else now_jst.timestamp(),
            })

        if rows_found_in_page == 0 or len(raw_hits) >= 20:
            break

    parsed_results = []
    if raw_hits:
        def worker_disc(item):
            rec = parse_kabutan_disclosure_5pct_pdf(
                item["url"], item["code"], item["name"], item["market"], item["title"], item["time"]
            )
            rec["_ts"] = item["_ts"]
            return rec

        with ThreadPoolExecutor(max_workers=4) as ex:
            parsed_results = list(ex.map(worker_disc, raw_hits[:20]))

    log_diag(f"OK 株探会社開示(kabutan.jp/disclosures/)大量保有・主要株主異動: {len(parsed_results)}件")
    return parsed_results


def parse_kabutan_5pct_detail(url: str, fallback_title: str, fallback_time: str):
    """株探の5%ルール個別記事から発行会社・コード・提出者・共同保有者・保有比率・義務発生日を精密抽出"""
    title_norm = normalize_symbols(fallback_title or "")
    out = {
        "code": "",
        "name": "",
        "market": "P",
        "holder": "",
        "coHolders": "",
        "action": infer_5pct_action(title_norm),
        "prevRatio": None,
        "newRatio": None,
        "ratioText": "",
        "obligationDate": "",
        "reportType": "",
        "time": fallback_time or "速報",
        "title": title_norm,
        "url": url,
        "source": "株探5%ルール",
    }

    m_rt = re.search(r"(\[(?:大量保有報告書|変更報告書[^\]]*)\])", title_norm)
    if m_rt:
        out["reportType"] = m_rt.group(1)

    m_hd = re.search(r"^(.+?)について、(.+?)は保有割合", title_norm)
    if m_hd:
        out["name"] = m_hd.group(1).strip()
        out["holder"] = m_hd.group(2).strip()

    try:
        res = safe_get(url, sleep_sec=0.12, timeout=9, retries=0)
        soup = BeautifulSoup(res.text, "html.parser")
        body_el = soup.select_one("div.body, article, #news_contents, main") or soup
        txt = normalize_symbols(body_el.get_text("\n", strip=True))
        txt_nfkc = unicodedata.normalize("NFKC", txt)

        # 1. 発行会社・銘柄コード・市場区分
        m_iss = re.search(r"■発行会社\s*[:：]\s*([^\n<＜]+?)\s*[<＜]([0-9A-Z]{4})[>＞](?:\s*\[([^\]]+)\])?", txt_nfkc)
        if not m_iss:
            m_iss = re.search(r"([^\n<＜]{2,30}?)\s*[<＜]([0-9A-Z]{4})[>＞](?:\s*\[([^\]]+)\])?\s*について", txt_nfkc)
        if m_iss:
            out["name"] = m_iss.group(1).strip().replace("(株)", "")
            out["code"] = m_iss.group(2).strip()
            mkt_s = m_iss.group(3) or ""
            if "東証S" in mkt_s or "東証Ｓ" in mkt_s:
                out["market"] = "S"
            elif "東証G" in mkt_s or "東証Ｇ" in mkt_s:
                out["market"] = "G"
            else:
                out["market"] = "P"

        # 2. 提出者
        m_sub = re.search(r"■提出者\s*[:：]\s*([^\n]+)", txt_nfkc)
        if m_sub:
            out["holder"] = m_sub.group(1).strip()

        # 3. 義務発生日・保有割合（前回→今回）
        m_row = re.search(
            r"(20\d{2}/\d{1,2}/\d{1,2})\s+([―\-－ー]|\d+(?:\.\d+)?)\s*%\s*→\s*(\d+(?:\.\d+)?)\s*%",
            txt_nfkc,
        )
        if m_row:
            out["obligationDate"] = m_row.group(1)
            p_raw = m_row.group(2)
            n_val = round(float(m_row.group(3)), 2)
            out["newRatio"] = n_val
            if re.match(r"^\d+(?:\.\d+)?$", p_raw):
                p_val = round(float(p_raw), 2)
                out["prevRatio"] = p_val
                diff = round(n_val - p_val, 2)
                diff_s = f" ({diff:+.2f}pt)" if diff != 0 else ""
                out["ratioText"] = f"{p_val:.2f}% → {n_val:.2f}%{diff_s}"
            else:
                out["ratioText"] = f"新規 → {n_val:.2f}%"
        else:
            m_pair = re.search(r"(\d+(?:\.\d+)?)\s*%\s*→\s*(\d+(?:\.\d+)?)\s*%", txt_nfkc)
            m_single = re.search(r"保有比率は\s*(\d+(?:\.\d+)?)\s*%", txt_nfkc)
            if m_pair:
                p_val, n_val = round(float(m_pair.group(1)), 2), round(float(m_pair.group(2)), 2)
                out["prevRatio"], out["newRatio"] = p_val, n_val
                diff = round(n_val - p_val, 2)
                out["ratioText"] = f"{p_val:.2f}% → {n_val:.2f}% ({diff:+.2f}pt)"
            elif m_single:
                n_val = round(float(m_single.group(1)), 2)
                out["newRatio"] = n_val
                out["ratioText"] = f"{n_val:.2f}%"

        # 4. 提出者および共同保有者（共同保有者にアクティビストがいる場合も拾う）
        m_co = re.search(r"■提出者および共同保有者\s*\n(.*?)(?:\n※|\n株探ニュース|\n▶|$)", txt_nfkc, re.S)
        if m_co:
            co_names = []
            for ln in m_co.group(1).splitlines():
                m_c = re.match(r"^\(\d+\)\s*(.+?)(?:\s+[―\-\d].*|$)", ln.strip())
                if m_c:
                    cn = m_c.group(1).strip()
                    if cn and cn != out["holder"] and cn not in co_names:
                        co_names.append(cn)
            if co_names:
                out["coHolders"] = "・".join(co_names[:4])

    except Exception:
        pass

    out["action"] = infer_5pct_action(out["title"], out["prevRatio"], out["newRatio"])
    is_act, inv_tag = classify_investor_type(out["holder"], out["coHolders"], out["title"])
    out["isActivist"] = is_act
    out["investorTag"] = inv_tag
    return out


def fetch_activist_holdings(now_jst: datetime = None, five_pct_pw=None):
    """
    大量保有（5%ルール・アクティビスト）を4段構成で高精度取得：
    1) Playwrightで株探「５％」タブを実クリックして得た一覧 ＋ s.kabutan.jp(category_org_id=12) / kabutan.jp/news/?category=12
    2) ユーザー指定の株探「会社開示情報」(https://kabutan.jp/disclosures/) から大量保有・主要株主異動開示＋PDF解析
    3) Google News RSS の株探5%ルール記事（直近10日）で漏れを補完
    4) Yahoo!ファイナンスニュースの著名アクティビスト関連速報を補完
    """
    if now_jst is None:
        now_jst = datetime.now(JST)

    raw_entries = []
    seen_urls = set()
    max_age_sec = 14 * 86400  # 連休・年末年始を挟んでも直近営業日の報告が残るよう14日以内を対象

    # --- 1A. Playwright実クリック取得分を最優先投入 ---
    for pw_it in five_pct_pw or []:
        u = pw_it.get("url") or ""
        t = pw_it.get("title") or ""
        if not u or not t or u in seen_urls:
            continue
        dt_obj = parse_jp_news_datetime(pw_it.get("rawTime", ""), now_jst, iso_attr=pw_it.get("isoTime", ""))
        if dt_obj is None:
            m_bid = re.search(r"b=n(\d{4})(\d{2})(\d{2})", u)
            if m_bid:
                try:
                    dt_obj = datetime(int(m_bid.group(1)), int(m_bid.group(2)), int(m_bid.group(3)), 15, 0, tzinfo=JST)
                except Exception:
                    pass
        if dt_obj is not None and (now_jst - dt_obj).total_seconds() > max_age_sec:
            continue
        seen_urls.add(u)
        raw_entries.append({
            "url": u,
            "title": t,
            "time": format_relative_time_label(dt_obj, now_jst) if dt_obj else "直近",
            "_ts": dt_obj.timestamp() if dt_obj else now_jst.timestamp(),
        })

    # --- 1B. 株探「5％」カテゴリ直接HTTP取得（正しいURL: s.kabutan.jp?category_org_id=12 / kabutan.jp/news/?category=12） ---
    if len(raw_entries) < 20:
        five_pct_urls = [
            "https://s.kabutan.jp/market_news/?category_org_id=12",
            "https://kabutan.jp/news/?category=12",
        ]
        for base_url in five_pct_urls:
            hit_any_in_base = False
            for page_no in range(1, 4):
                sep = "&" if "?" in base_url else "?"
                page_url = base_url if page_no == 1 else f"{base_url}{sep}page={page_no}"
                try:
                    html = safe_get(page_url, sleep_sec=0.2, timeout=12, retries=0).text
                except Exception:
                    break
                soup = BeautifulSoup(html, "html.parser")
                page_added = 0

                for el in soup.select("table tr, li, article"):
                    a = el.select_one("a[href*='b=n'], a[href*='/market_news/n'], a[href*='/news/marketnews/']")
                    if not a:
                        continue
                    title = normalize_symbols(a.get_text(" ", strip=True))
                    if not title or len(title) < 10:
                        continue
                    if not any(k in title for k in ("保有割合", "大量保有報告書", "変更報告書", "5％", "5%")):
                        continue

                    href = a.get("href", "").strip()
                    m_bid = re.search(r"(n\d{10,})", href)
                    full_url = f"https://kabutan.jp/news/marketnews/?b={m_bid.group(1)}" if m_bid else (
                        href if href.startswith("http") else f"https://kabutan.jp{href}"
                    )
                    if full_url in seen_urls:
                        continue

                    row_txt = normalize_symbols(el.get_text(" ", strip=True))
                    time_el = el.select_one("time")
                    iso_attr = time_el.get("datetime", "") if time_el else ""
                    time_txt = time_el.get_text(" ", strip=True) if time_el else row_txt
                    dt_obj = parse_jp_news_datetime(time_txt, now_jst, iso_attr=iso_attr) or parse_jp_news_datetime(row_txt, now_jst)
                    if dt_obj is None and m_bid:
                        m_d = re.match(r"n(\d{4})(\d{2})(\d{2})", m_bid.group(1))
                        if m_d:
                            try:
                                dt_obj = datetime(int(m_d.group(1)), int(m_d.group(2)), int(m_d.group(3)), 15, 0, tzinfo=JST)
                            except Exception:
                                pass
                    if dt_obj is not None and (now_jst - dt_obj).total_seconds() > max_age_sec:
                        continue

                    seen_urls.add(full_url)
                    ts_val = dt_obj.timestamp() if dt_obj else now_jst.timestamp()
                    time_lbl = format_relative_time_label(dt_obj, now_jst) if dt_obj else "直近"
                    raw_entries.append({"url": full_url, "title": title, "time": time_lbl, "_ts": ts_val})
                    page_added += 1
                    hit_any_in_base = True

                if page_added == 0 or len(raw_entries) >= 40:
                    break
            if hit_any_in_base and len(raw_entries) >= 15:
                break

    # --- 2. Google News RSS の株探5%ルール記事で補完（直近10日） ---
    if len(raw_entries) < 15:
        q = 'site:kabutan.jp/news/marketnews ("大量保有報告書" OR "変更報告書") when:10d'
        rss_url = f"https://news.google.com/rss/search?q={quote_plus(q)}&hl=ja&gl=JP&ceid=JP:ja"
        try:
            res = safe_get(rss_url, sleep_sec=0.2, timeout=10, retries=0)
            root = ET.fromstring(res.content)
            for item in root.findall(".//item"):
                raw_t = normalize_symbols((item.findtext("title") or "").strip())
                link = (item.findtext("link") or "").strip()
                pub = (item.findtext("pubDate") or "").strip()
                clean_t = re.sub(r"\s*-\s*株探.*$", "", raw_t).strip()
                if not clean_t or not link or link in seen_urls:
                    continue
                if not any(k in clean_t for k in ("保有割合", "大量保有", "変更報告書")):
                    continue
                try:
                    dt = parsedate_to_datetime(pub).astimezone(JST)
                    ts_val = dt.timestamp()
                    time_lbl = format_relative_time_label(dt, now_jst)
                except Exception:
                    ts_val = now_jst.timestamp()
                    time_lbl = "直近"
                if (now_jst.timestamp() - ts_val) > max_age_sec:
                    continue
                seen_urls.add(link)
                raw_entries.append({"url": link, "title": clean_t, "time": time_lbl, "_ts": ts_val})
                if len(raw_entries) >= 35:
                    break
        except Exception as e:
            log_diag(f"WARN GoogleRSS 5%ルール補完失敗: {e}")

    # 株探5%ルール個別記事を並列解析（最大30件）
    structured = []
    if raw_entries:
        raw_entries.sort(key=lambda x: x.get("_ts", 0.0), reverse=True)
        targets = raw_entries[:30]

        def worker(entry):
            detail = parse_kabutan_5pct_detail(entry["url"], entry["title"], entry["time"])
            detail["_ts"] = entry.get("_ts", 0.0)
            return detail

        with ThreadPoolExecutor(max_workers=5) as ex:
            structured = list(ex.map(worker, targets))

    # --- 3. 株探「会社開示情報」(https://kabutan.jp/disclosures/) の大量保有・主要株主異動を統合 ---
    disc_items = fetch_kabutan_disclosures_large_holding(now_jst, max_pages=5)
    seen_title_keys = {
        re.sub(r"\s+", "", unicodedata.normalize("NFKC", x.get("title", "")))[:16]
        for x in structured
    }
    for di in disc_items:
        t_key = re.sub(r"\s+", "", unicodedata.normalize("NFKC", di.get("title", "")))[:16]
        if di["url"] in seen_urls or (t_key and t_key in seen_title_keys):
            continue
        seen_urls.add(di["url"])
        if t_key:
            seen_title_keys.add(t_key)
        structured.append(di)

    # --- 4. Yahoo!ファイナンスニュースからもアクティビスト関連の重要報道を補完 ---
    for url in (
        "https://finance.yahoo.co.jp/news/bus_all",
        "https://finance.yahoo.co.jp/news/stocks",
        "https://finance.yahoo.co.jp/news/market",
    ):
        try:
            soup = BeautifulSoup(safe_get(url, sleep_sec=0.2, timeout=10, retries=0).text, "html.parser")
            for a in soup.select("a[href*='/news/detail/']"):
                title = normalize_symbols(a.get_text(" ", strip=True))
                href = a.get("href", "").strip()
                if not title or len(title) < 10:
                    continue
                full_url = href if href.startswith("http") else f"https://finance.yahoo.co.jp{href}"
                t_key = re.sub(r"\s+", "", unicodedata.normalize("NFKC", title))[:16]
                if full_url in seen_urls or t_key in seen_title_keys:
                    continue
                if any(k in title for k in ACTIVIST_NEWS_KW) and any(
                    w in title for w in ("保有", "買い増し", "買増", "%", "取得", "提案", "報告")
                ):
                    seen_urls.add(full_url)
                    seen_title_keys.add(t_key)
                    tm = re.search(
                        r"(\d{1,2}/\d{1,2}\s+\d{1,2}:\d{2}|\d{1,2}:\d{2})",
                        a.parent.get_text(" ", strip=True) if a.parent else "",
                    )
                    cm = re.search(r"[<＜【\[\(（]([0-9A-Z]{4})[>＞】\]\)）]", title)
                    code = cm.group(1) if cm else ""
                    is_act, inv_tag = classify_investor_type("", "", title)
                    structured.append({
                        "code": code,
                        "name": (META_CACHE.get(code) or {}).get("name", "") if code else "",
                        "market": (META_CACHE.get(code) or {}).get("market", "P") if code else "P",
                        "holder": "",
                        "coHolders": "",
                        "action": infer_5pct_action(title),
                        "prevRatio": None,
                        "newRatio": None,
                        "ratioText": "",
                        "obligationDate": "",
                        "reportType": "ニュース",
                        "detail": "",
                        "isActivist": is_act,
                        "investorTag": inv_tag,
                        "time": tm.group(1) if tm else "速報",
                        "title": title,
                        "url": full_url,
                        "source": "Yahoo!ファイナンス",
                        "_ts": now_jst.timestamp() - 3600,
                    })
        except Exception:
            continue

    # 時系列降順で整列し、時価総額・株価を補完
    structured.sort(key=lambda x: x.get("_ts", 0.0), reverse=True)
    structured = attach_mcap_and_pct(structured[:45], max_fetch_missing=25)
    for x in structured:
        x.pop("_ts", None)
        code = x.get("code") or ""
        if code and code in META_CACHE:
            if not x.get("name") and META_CACHE[code].get("name"):
                x["name"] = META_CACHE[code]["name"]
            if not x.get("price") and META_CACHE[code].get("price"):
                x["price"] = META_CACHE[code]["price"]

    act_cnt = sum(1 for x in structured if x.get("isActivist"))
    log_diag(f"OK 大量保有5%ルール＋会社開示統合(v57): 全{len(structured)}件 (アクティビスト={act_cnt}件 / 開示={len(disc_items)}件)")
    return structured


def parse_sectors_from_text(art_txt: str):
    """市況記事テキストから東証33業種騰落率をフォールバック抽出"""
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
    """Yahoo!ファイナンスから市況ニュース・騰落銘柄数・フォールバック用業種/月次を取得"""
    news_items, monthly_reports, sectors = [], [], []
    breadth = None
    seen_urls = set()
    kabutan_sector_urls, fisco_sector_urls = [], []

    for lurl in (
        "https://finance.yahoo.co.jp/news/market",
        "https://finance.yahoo.co.jp/news/market?page=2",
        "https://finance.yahoo.co.jp/news/stocks",
    ):
        try:
            soup = BeautifulSoup(safe_get(lurl, sleep_sec=0.25, timeout=12).text, "html.parser")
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
                if any(k in title for k in ("月次", "既存店", "全店売上", "月度売上")) and len(monthly_reports) < 15:
                    cm = re.search(r"[<＜【\[]([0-9A-Z]{4})[>＞】\]]", title)
                    m_info = extract_monthly_metrics("", title=title)
                    monthly_reports.append({
                        "code": cm.group(1) if cm else "----",
                        "name": title.split("、")[0][:24],
                        "period": (time_str + " 配信").strip(),
                        "title": title,
                        "detail": "",
                        "summary": title,
                        "yoyPct": m_info["yoyPct"],
                        "yoyRawPct": m_info["yoyRawPct"],
                        "metricLabel": m_info["metricLabel"],
                        "trend": m_info["trend"],
                        "url": href,
                    })
        except Exception:
            continue

    for art_url in kabutan_sector_urls[:2]:
        try:
            art_txt = normalize_symbols(
                BeautifulSoup(safe_get(art_url, sleep_sec=0.25, timeout=12).text, "html.parser").get_text("\n", strip=True)
            )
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
                parsed = parse_sectors_from_text(
                    normalize_symbols(
                        BeautifulSoup(safe_get(art_url, sleep_sec=0.25, timeout=12).text, "html.parser").get_text("\n", strip=True)
                    )
                )
                if len(parsed) > len(sectors):
                    sectors = parsed
                if len(sectors) >= 30:
                    break
            except Exception:
                continue

    return news_items, sectors, breadth, monthly_reports


def load_previous_json(path: Path):
    """前回の daily-market.json を読み込む（フォールバック＆キャッシュ引き継ぎ用）"""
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

    for code, mc in (prev.get("mcapCache") or {}).items():
        if re.match(r"^[0-9A-Z]{4}$", str(code)) and isinstance(mc, (int, float)) and mc > 0:
            META_CACHE[code] = {
                "name": "",
                "marketCap": float(mc),
                "price": "",
                "pct": 0.0,
                "pct_verified": False,
                "market": "P",
            }

    now = datetime.now(JST)
    w = WEEKDAYS_JA[now.weekday()]

    # 1. 時価総額ランキング一括取得＆Playwright地合い・業種・5%ルール取得
    mcap_loaded = fetch_mcap_map_from_yahoo(max_pages=18)
    pw_ext, topix_pw, sectors_pw, five_pct_pw = fetch_with_playwright_indicators()

    # 2. 主要指数（日経平均・TOPIX・東証グロース250ETF・S&P 500）
    nk = fetch_yahoo_api_index("^N225", "0000", "日経平均株価") or prev_indices.get("0000")
    topix = (
        topix_pw
        or fetch_yahoo_api_index("^TOPX", "0010", "TOPIX")
        or fetch_yahoo_api_index("1306.T", "0010", "TOPIX連動ETF")
        or prev_indices.get("0010")
    )
    growth = fetch_yahoo_api_index("2516.T", "0012", "東証グロース250ETF") or prev_indices.get("0012")
    sp500 = (
        fetch_yahoo_api_index("^GSPC", "0951", "S&P 500")
        or fetch_yahoo_api_index("SPY", "0951", "S&P 500 ETF")
        or prev_indices.get("0951")
    )
    indices = [x for x in (nk, topix, growth, sp500) if x]

    # 3. 相場ニュース・東証33業種・騰落銘柄数
    yahoo_news, yahoo_sectors, breadth, yahoo_monthly = fetch_yahoo_jp_news_and_sectors()
    multi_news = fetch_multi_source_news(yahoo_news)

    if len(sectors_pw) >= 15:
        sectors = sectors_pw
    else:
        kabutan_sectors = fetch_kabutan_sectors()
        if len(kabutan_sectors) >= 15:
            sectors = kabutan_sectors
        elif len(yahoo_sectors) >= 15:
            sectors = yahoo_sectors
        else:
            sectors = prev.get("sectors", [])

    if not breadth and prev.get("breadth"):
        breadth = prev["breadth"]

    # 4. 大量保有（株探5%ルール＋株探会社開示情報＋RSS＋Yahoo!）→ トピック・月次へ連携
    activist_holdings = fetch_activist_holdings(now, five_pct_pw=five_pct_pw)
    if not activist_holdings and prev.get("activistHoldings"):
        activist_holdings = prev["activistHoldings"]

    topics, tdnet_monthly = fetch_tdnet_topics_and_monthly(now, mcap_loaded, activist_holdings=activist_holdings)
    if not topics.get("categories") and prev.get("topics") and prev.get("topics", {}).get("categories") and now.hour < 11:
        topics = prev["topics"]

    monthly = tdnet_monthly if tdnet_monthly else attach_mcap_and_pct(yahoo_monthly, max_fetch_missing=15)

    # 5. ランキング取得（大幅高安・年初来高安・売買代金）
    gainers, _ = fetch_yahoo_jp_ranking("up", "値上がり率", limit=50, max_pages=1)
    losers, _ = fetch_yahoo_jp_ranking("down", "値下がり率", limit=50, max_pages=1)
    new_highs, high_total = fetch_yahoo_jp_ranking("yearToDateHigh", "年初来高値", limit=60, max_pages=2)
    new_lows, low_total = fetch_yahoo_jp_ranking("yearToDateLow", "年初来安値", limit=60, max_pages=2)

    kabutan_tv_all = fetch_kabutan_trading_value_ranking(limit=80, max_pages=4)
    if kabutan_tv_all:
        turnover_top = kabutan_tv_all[:40]
        momentum_pool = kabutan_tv_all
    else:
        turnover_top, _ = fetch_yahoo_jp_ranking("tradingValueHigh", "売買代金", limit=40, max_pages=1)
        momentum_pool = turnover_top

    gainers = attach_mcap_and_pct(gainers, max_fetch_missing=20)
    losers = attach_mcap_and_pct(losers, max_fetch_missing=20)
    new_highs = attach_mcap_and_pct(new_highs, max_fetch_missing=20)
    new_lows = attach_mcap_and_pct(new_lows, max_fetch_missing=20)
    turnover_top = attach_mcap_and_pct(turnover_top, max_fetch_missing=20)
    if momentum_pool is not turnover_top:
        attach_mcap_and_pct(momentum_pool[40:], max_fetch_missing=15)

    # 6. モメンタムスコア TOP5 算出
    momentum_top5 = compute_momentum_top5(now, momentum_pool, gainers, losers)

    # 7. 前日比％の欠損を全件補完＋大型株マージ＋値動き理由ニュース付与
    enrich_all_missing_pct([gainers, losers, new_highs, new_lows, turnover_top])
    gainers, losers = merge_large_cap_movers(gainers, losers)
    attach_mover_reasons(
        gainers,
        losers,
        now,
        extra_news=multi_news,
        activist_holdings=activist_holdings,
        monthly_reports=monthly,
    )

    prev_hl = prev.get("highLow") or {}
    if not new_highs and prev_hl.get("highs"):
        new_highs, high_total = prev_hl["highs"], prev_hl.get("highTotal", len(prev_hl["highs"]))
    if not new_lows and prev_hl.get("lows"):
        new_lows, low_total = prev_hl["lows"], prev_hl.get("lowTotal", len(prev_hl["lows"]))

    sentiment = compute_sentiment_indicators(nk, topix, breadth, high_total, low_total, prev.get("sentiment"), pw_ext)

    mcap_cache_out = {
        c: int(round(m["marketCap"]))
        for c, m in sorted(META_CACHE.items(), key=lambda kv: kv[1].get("marketCap", 0.0), reverse=True)[:1500]
        if m.get("marketCap", 0.0) >= 1e10
    }

    payload = {
        "patchVersion": 57,
        "dateLabel": f"{now.year}年{now.month}月{now.day}日({w}) の相場",
        "updatedAt": now.strftime("%Y-%m-%d %H:%M JST"),
        "sourceLabel": f"GitHub Actions自動更新 ({now.strftime('%m/%d %H:%M')})",
        "indices": indices,
        "momentumTop5": momentum_top5,
        "sentiment": sentiment,
        "sectors": sectors,
        "topics": topics,
        "activistHoldings": activist_holdings,
        "monthlyReports": monthly if monthly else prev.get("monthlyReports", []),
        "topGainers": gainers if gainers else prev.get("topGainers", []),
        "topLosers": losers if losers else prev.get("topLosers", []),
        "highLow": {"highTotal": high_total, "lowTotal": low_total, "highs": new_highs, "lows": new_lows},
        "turnoverTop": turnover_top if turnover_top else prev.get("turnoverTop", []),
        "news": multi_news if multi_news else prev.get("news", []),
        "mcapCache": mcap_cache_out,
        "diagnostics": DIAGNOSTICS[-30:],
    }
    if breadth:
        payload["breadth"] = breadth

    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(
        f"Saved {out_path} ({payload['updatedAt']}) v57 "
        f"activist={len(activist_holdings)} "
        f"sectors={len(sectors)} "
        f"turnover={len(turnover_top)}"
    )


if __name__ == "__main__":
    main()
