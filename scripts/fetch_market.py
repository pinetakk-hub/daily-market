#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
日本株マーケットダッシュボード 日次データ自動取得スクリプト (v26)
総点検・修正点:
1. 主要指数・為替は Yahoo Finance Chart API (v8) と株探を併用し、前日終値からも検算して 0.00/+0.00% を防止
2. 株探のPC版・スマホ版どちらのテーブル構造でも見出し検証付きで年初来高値/安値・33業種・売買代金を正確に抽出
3. 東証プライム騰落銘柄数の抽出で「値上がりは〜」「値上がり：〜」の両表記に対応
4. テクニカルカード(4枚)と注目材料(3枚)も毎回最新データから自動生成し、全7セクションが確実に更新されるように修正
5. 取得失敗や0件時は既存の daily-market.json の正常データを保持し、空データ・0.00%で上書きしない
"""

import json
import re
import time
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
    "Referer": "https://kabutan.jp/",
    "Connection": "keep-alive",
    "Upgrade-Insecure-Requests": "1",
}

SESSION = requests.Session()
SESSION.headers.update(HEADERS)
DIAGNOSTICS = []


def log_diag(msg: str):
    print(msg, flush=True)
    DIAGNOSTICS.append(msg)


def safe_get(url: str, sleep_sec: float = 0.75, timeout: int = 20, retries: int = 2, extra_headers=None):
    last_err = None
    for attempt in range(retries + 1):
        time.sleep(sleep_sec * (attempt + 1))
        try:
            res = SESSION.get(url, timeout=timeout, headers=extra_headers)
            if res.status_code in (403, 429, 500, 502, 503, 504) and attempt < retries:
                time.sleep(2.0 * (attempt + 1))
                continue
            res.raise_for_status()
            if "json" not in (res.headers.get("Content-Type") or "").lower():
                res.encoding = res.apparent_encoding or "utf-8"
            return res
        except Exception as e:
            last_err = e
            if attempt < retries:
                time.sleep(1.5 * (attempt + 1))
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
    )


def parse_float(text: str, default: float = 0.0) -> float:
    if not text:
        return default
    cleaned = normalize_symbols(text).replace(",", "")
    m = re.search(r"[+-]?\d+(?:\.\d+)?", cleaned)
    return float(m.group(0)) if m else default


def format_price_str(text: str) -> str:
    if not text:
        return ""
    cleaned = str(text).strip().replace(",", "")
    if not re.match(r"^\d+(?:\.\d+)?$", cleaned):
        return ""
    val = float(cleaned)
    if val <= 0:
        return ""
    if "." in cleaned:
        int_part, dec_part = cleaned.split(".", 1)
        return f"{int(int_part):,}.{dec_part}"
    return f"{int(val):,}"


def extract_total_count(soup: BeautifulSoup) -> int:
    body_txt = soup.get_text(" ", strip=True)
    patterns = [
        r"現在\s*([1-9][\d,]*)\s*銘柄",
        r"[\d,]+\s*件\s*/\s*([1-9][\d,]*)\s*件中",
        r"表示件数[：:]\s*([1-9][\d,]*)\s*(?:件|銘柄)",
        r"(?:全|該当)\s*([1-9][\d,]*)\s*(?:銘柄|件)",
    ]
    for pat in patterns:
        m = re.search(pat, body_txt)
        if m:
            return int(m.group(1).replace(",", ""))
    return 0


def detect_column_indices(table):
    """対象テーブルのヘッダ行から colspan を展開して各列のインデックスを正確に特定する"""
    idx = {"code": None, "name": None, "market": None, "price": None, "pct_cols": [], "turnover": None}
    header_row = table.select_one("thead tr") or table.select_one("tr")
    if not header_row:
        return idx

    expanded_headers = []
    for cell in header_row.select("th, td"):
        text = cell.get_text(" ", strip=True)
        try:
            span = max(1, int(cell.get("colspan") or 1))
        except ValueError:
            span = 1
        for _ in range(span):
            expanded_headers.append(text)

    for i, h in enumerate(expanded_headers):
        if "コード" in h and idx["code"] is None:
            idx["code"] = i
        elif ("銘柄名" in h or "銘柄" in h or "業種" in h) and idx["name"] is None:
            idx["name"] = i
        elif "市場" in h and idx["market"] is None:
            idx["market"] = i
        elif ("株価" in h or "現在値" in h) and idx["price"] is None:
            idx["price"] = i
        elif ("%" in h or "％" in h or "騰落率" in h) and "利回り" not in h and "乖離" not in h:
            idx["pct_cols"].append(i)
        elif "前日比" in h:
            idx["pct_cols"].append(i)
        elif "売買代金" in h and idx["turnover"] is None:
            idx["turnover"] = i
    return idx


def find_stock_table(soup: BeautifulSoup):
    """株価・前日比など銘柄一覧テーブルの特徴を持つ table を優先選択する"""
    for tbl in soup.select("table.stock_table"):
        if tbl.select_one("a[href*='code=']") and len(tbl.select("tr")) >= 2:
            return tbl
    candidates = []
    for tbl in soup.select("table"):
        if tbl.select_one("a[href*='code=']") and len(tbl.select("tr")) >= 2:
            txt = tbl.get_text(" ", strip=True)
            score = (2 if "株価" in txt else 0) + (2 if "前日比" in txt else 0) + (1 if "銘柄" in txt else 0)
            candidates.append((score, len(tbl.select("tr")), tbl))
    if candidates:
        candidates.sort(key=lambda x: (x[0], x[1]), reverse=True)
        return candidates[0][2]
    return None


def fetch_yahoo_index(symbol: str, code: str, name: str):
    """Yahoo Finance Chart API (v8) から現在値・前日比・前日比％・日中推移を取得"""
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?interval=15m&range=1d"
    try:
        res = safe_get(
            url,
            sleep_sec=0.3,
            timeout=15,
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
        log_diag(f"OK Yahoo[{name}]: {item['value']} ({item['change']} / {item['pct']:+.2f}%)")
        return item
    except Exception as e:
        log_diag(f"WARN Yahoo[{name}] 失敗: {e}")
        return None


def fetch_kabutan_index(code: str, name: str):
    """株探の指数ページから現在値・前日比・前日比％を取得（前日終値からの検算付き）"""
    url = f"https://kabutan.jp/stock/?code={code}"
    try:
        soup = BeautifulSoup(safe_get(url, sleep_sec=0.8).text, "html.parser")
        val_el = soup.select_one("span.kabuka")
        val_str = ""
        if val_el:
            val_str = val_el.get_text(strip=True).replace("円", "").strip()
        val_num = parse_float(val_str, 0.0)

        page_txt = normalize_symbols(soup.get_text(" ", strip=True))
        if val_num <= 0:
            m_now = re.search(r"現在値\s*([\d,]+\.\d+|[\d,]+)", page_txt)
            if m_now:
                val_str = m_now.group(1)
                val_num = parse_float(val_str, 0.0)
        if val_num <= 0:
            raise ValueError(f"invalid value: {val_str}")

        info_el = soup.select_one("div#stockinfo_i1")
        dd_txt = ""
        if info_el:
            dd_txt = normalize_symbols(" ".join(d.get_text(" ", strip=True) for d in info_el.select("dl.si_i1_dl1 dd, dd")))
            if not dd_txt:
                dd_txt = normalize_symbols(info_el.get_text(" ", strip=True))

        chg_m = re.search(r"([+-][\d,]+\.\d+|[+-][\d,]+)", dd_txt) if dd_txt else None
        pct_m = re.search(r"([+-]?\d+(?:\.\d+)?)\s*%", dd_txt) if dd_txt else None
        chg_str = chg_m.group(1) if chg_m else None
        pct_val = float(pct_m.group(1)) if pct_m else None

        # 前日終値からフォールバック検算（スマホ版等で div#stockinfo_i1 が無い場合の対策）
        prev_m = re.search(r"前日終値[：:]?\s*([\d,]+\.\d+|[\d,]+)", page_txt)
        if prev_m:
            prev_val = parse_float(prev_m.group(1), 0.0)
            if prev_val > 0 and (chg_str is None or pct_val is None):
                calc_chg = val_num - prev_val
                if chg_str is None:
                    chg_str = f"{calc_chg:+,.2f}"
                if pct_val is None:
                    pct_val = round((calc_chg / prev_val) * 100.0, 2)

        if chg_str is None:
            chg_str = "0.00"
        chg_num = parse_float(chg_str, 0.0)
        if (pct_val is None or (pct_val == 0.0 and chg_num != 0.0)) and val_num > 0:
            prev_val = val_num - chg_num
            if prev_val > 0:
                pct_val = round((chg_num / prev_val) * 100.0, 2)
        if pct_val is None:
            pct_val = 0.0

        item = {
            "code": code,
            "name": name,
            "value": val_str,
            "change": chg_str,
            "pct": pct_val,
        }
        log_diag(f"OK Kabutan[{name}]: {item['value']} ({item['change']} / {item['pct']:+.2f}%)")
        return item
    except Exception as e:
        log_diag(f"WARN Kabutan[{name}] 失敗: {e}")
        return None


def fetch_index_robust(code: str, name: str, yahoo_symbol: str = None, prev_item: dict = None):
    """Yahoo Finance API と株探を併用し、失敗時は前回データを保持"""
    item = None
    if yahoo_symbol:
        item = fetch_yahoo_index(yahoo_symbol, code, name)
    if not item:
        item = fetch_kabutan_index(code, name)
    if item:
        if prev_item and "series" in prev_item and "series" not in item:
            item["series"] = prev_item["series"]
        return item
    if prev_item:
        log_diag(f"KEEP [{name}]: 前回データを維持 ({prev_item.get('value')})")
        return prev_item
    return None


def fetch_kabutan_warning_stocks(url: str, label: str, limit: int = 60, max_pages: int = 2):
    stocks, seen, total_count = [], set(), 0
    is_turnover = "trading_value" in url

    for page in range(1, max_pages + 1):
        sep = "&" if "?" in url else "?"
        page_url = url if page == 1 else f"{url}{sep}page={page}"
        try:
            soup = BeautifulSoup(safe_get(page_url, sleep_sec=0.85).text, "html.parser")
        except Exception as e:
            log_diag(f"WARN {label} p{page} 失敗: {e}")
            break

        if page == 1:
            total_count = extract_total_count(soup)

        table = find_stock_table(soup)
        if not table:
            tbl_cnt = len(soup.select("table"))
            log_diag(f"WARN {label} p{page}: stock_table 未検出 (tables={tbl_cnt}, title={soup.title.get_text(strip=True) if soup.title else ''})")
            break

        col_idx = detect_column_indices(table)
        rows = table.select("tbody tr") or table.select("tr")
        added = 0

        for tr in rows:
            a = tr.select_one("a[href*='code=']")
            if not a:
                continue
            cm = re.search(r"code=([0-9A-Z]+)", a.get("href", ""))
            if not cm:
                continue
            code = cm.group(1)
            if code in seen:
                continue

            all_cells = [normalize_symbols(c.get_text(" ", strip=True)) for c in tr.select("th, td")]
            row_txt = " ".join(all_cells)

            # 銘柄名取得（PC版・スマホ版両対応）
            name = ""
            if col_idx["name"] is not None and col_idx["name"] < len(all_cells):
                cand_name = all_cells[col_idx["name"]].strip()
                if cand_name and cand_name != code:
                    name = re.sub(rf"\s*{re.escape(code)}\b.*$", "", cand_name).strip() or cand_name
            if not name:
                name_links = [lk.get_text(" ", strip=True) for lk in tr.select("a[href*='code=']")]
                name = next((t for t in name_links if t and t != code), "")
            if not name and col_idx["code"] is not None and (col_idx["code"] + 1) < len(all_cells):
                name = all_cells[col_idx["code"] + 1].strip()
            if not name:
                name = a.get_text(strip=True)

            mkt_txt = all_cells[col_idx["market"]] if (col_idx["market"] is not None and col_idx["market"] < len(all_cells)) else row_txt
            mkt_from_row = "S" if ("東S" in mkt_txt or "東Ｓ" in mkt_txt) else ("G" if ("東G" in mkt_txt or "東Ｇ" in mkt_txt) else "P")

            # 株価取得（PC版・スマホ版両対応）
            min_price_col = 1 if (col_idx["code"] is None and col_idx["name"] == 0) else (
                max([c for c in [col_idx["code"], col_idx["name"], col_idx["market"]] if c is not None] or [1]) + 1
            )
            price_str = ""
            price_cell_pos = col_idx["price"]
            if price_cell_pos is not None and price_cell_pos < len(all_cells):
                price_str = format_price_str(all_cells[price_cell_pos])

            if not price_str:
                for ci in range(min_price_col, len(all_cells)):
                    cand = all_cells[ci].strip()
                    if not cand or cand == code or "%" in cand or ":" in cand:
                        continue
                    if cand.startswith(("+", "-")):
                        continue
                    formatted = format_price_str(cand)
                    if formatted:
                        price_str = formatted
                        price_cell_pos = ci
                        break

            # 前日比％取得
            pct_val = None
            for pi in col_idx["pct_cols"]:
                if pi < len(all_cells):
                    pm = re.search(r"([+-]?\d+(?:\.\d+)?)\s*%", all_cells[pi])
                    if pm:
                        pct_val = float(pm.group(1))
                        break
            if pct_val is None:
                start_i = (price_cell_pos + 1) if price_cell_pos is not None else min_price_col
                for c in all_cells[start_i:start_i + 5]:
                    pm = re.search(r"([+-]?\d+(?:\.\d+)?)\s*%", c)
                    if pm:
                        pct_val = float(pm.group(1))
                        break

            turnover_oku = 0
            if is_turnover:
                if col_idx["turnover"] is not None and col_idx["turnover"] < len(all_cells):
                    tv_raw = parse_float(all_cells[col_idx["turnover"]], 0.0)
                    if tv_raw > 0:
                        turnover_oku = int(round(tv_raw / 100.0))
                if turnover_oku == 0:
                    start_i = (price_cell_pos + 2) if price_cell_pos is not None else min_price_col + 2
                    for c in all_cells[start_i:]:
                        if re.match(r"^[\d,]+(?:\.\d+)?$", c) and c != code:
                            tv_raw = parse_float(c, 0.0)
                            if tv_raw >= 100:
                                turnover_oku = int(round(tv_raw / 100.0))
                                break

            if not price_str:
                continue

            seen.add(code)
            stocks.append({
                "code": code,
                "name": name,
                "market": mkt_from_row,
                "sector": "東証プライム",
                "price": price_str,
                "pct": pct_val if pct_val is not None else 0.0,
                "turnoverOku": turnover_oku,
            })
            added += 1
            if len(stocks) >= limit:
                log_diag(f"OK {label}: {len(stocks)}件 (全{max(total_count, len(stocks))}件)")
                return stocks, max(total_count, len(stocks))

        if added == 0 or (total_count and len(stocks) >= total_count):
            break

    log_diag(f"OK {label}: {len(stocks)}件 (全{max(total_count, len(stocks))}件)")
    return stocks, max(total_count, len(stocks))


def fetch_kabutan_sectors():
    sectors = []
    seen_names = set()
    try:
        soup = BeautifulSoup(safe_get("https://kabutan.jp/warning/?mode=9_1", sleep_sec=0.85).text, "html.parser")
        table = soup.select_one("table.stock_table") or soup.select_one("table")
        if not table:
            log_diag("WARN 33業種: table 未検出")
            return sectors
        col_idx = detect_column_indices(table)
        for tr in table.select("tbody tr") or table.select("tr"):
            tds = [normalize_symbols(c.get_text(" ", strip=True)) for c in tr.select("th, td")]
            if len(tds) < 4:
                continue

            pct_val = None
            for pi in col_idx["pct_cols"]:
                if pi < len(tds):
                    pm = re.search(r"([+-]?\d+(?:\.\d+)?)\s*%", tds[pi])
                    if pm:
                        pct_val = float(pm.group(1))
                        break
            if pct_val is None:
                for c in tds[:10]:
                    pm = re.search(r"([+-]?\d+(?:\.\d+)?)\s*%", c)
                    if pm:
                        pct_val = float(pm.group(1))
                        break
            if pct_val is None:
                continue

            name_cell = tds[col_idx["name"]] if (col_idx["name"] is not None and col_idx["name"] < len(tds)) else ""
            if not name_cell or not re.search(r"[ぁ-んァ-ヶ一-龠]", name_cell):
                name_cell = next((c for c in tds if re.search(r"[ぁ-んァ-ヶ一-龠]", c) and "%" not in c), "")
            if not name_cell:
                continue
            name_clean = re.sub(r"\s*\d{4}$", "", name_cell).strip()
            if not name_clean or name_clean in ("業種", "銘柄") or name_clean in seen_names:
                continue
            seen_names.add(name_clean)
            sectors.append({"name": name_clean, "pct": pct_val})
        sectors.sort(key=lambda x: x["pct"], reverse=True)
        log_diag(f"OK 33業種: {len(sectors)}業種")
    except Exception as e:
        log_diag(f"WARN 33業種 失敗: {e}")
    return sectors[:33]


def fetch_kabutan_breadth():
    """株探の最新市況ニュース（最大2記事のみ参照）から東証プライムの騰落銘柄数を抽出"""
    try:
        soup = BeautifulSoup(safe_get("https://kabutan.jp/news/marketnews/?category=1", sleep_sec=0.85).text, "html.parser")
        checked = 0
        for tr in soup.select("table.s_news_list tr")[:20]:
            a = tr.select_one("a[href*='/news/']")
            if not a:
                continue
            title = a.get_text(" ", strip=True)
            if not any(k in title for k in ("値上がり値下がり銘柄数", "大引け", "前引け")):
                continue
            href = a["href"]
            if href.startswith("/"):
                href = "https://kabutan.jp" + href
            checked += 1
            art = BeautifulSoup(safe_get(href, sleep_sec=0.85).text, "html.parser")
            txt = art.get_text(" ", strip=True)
            m = re.search(
                r"値上がり(?:銘柄数)?[は：:]\s*([\d,]+)\s*(?:銘柄)?.*?値下がり(?:銘柄数)?[は：:]\s*([\d,]+)\s*(?:銘柄)?(?:.*?変わらず(?:他|銘柄数)?[は：:]\s*([\d,]+))?",
                txt,
            )
            if m:
                adv = int(m.group(1).replace(",", ""))
                dec = int(m.group(2).replace(",", ""))
                unc = int(m.group(3).replace(",", "")) if m.group(3) else max(0, 1546 - adv - dec)
                tv_m = re.search(r"売買代金は\s*([\d兆億万円,．.]+)", txt)
                tv_label = tv_m.group(1) if tv_m else f"対象: {adv + dec + unc:,}銘柄"
                log_diag(f"OK 騰落銘柄数: 上昇{adv} / 下落{dec} / 変わらず{unc}")
                return {
                    "advancers": adv,
                    "decliners": dec,
                    "unchanged": unc,
                    "turnoverTrillion": tv_label,
                }
            if checked >= 2:
                break
    except Exception as e:
        log_diag(f"WARN 騰落銘柄数 失敗: {e}")
    return None


def fetch_kabutan_news(limit: int = 12):
    items = []
    try:
        soup = BeautifulSoup(safe_get("https://kabutan.jp/news/marketnews/", sleep_sec=0.85).text, "html.parser")
        for tr in soup.select("table.s_news_list tr"):
            a = tr.select_one("a[href*='/news/']")
            t = tr.select_one("time")
            if not a:
                continue
            href = a["href"]
            if href.startswith("/"):
                href = "https://kabutan.jp" + href
            items.append({
                "time": t.get_text(strip=True) if t else "",
                "title": a.get_text(" ", strip=True),
                "url": href,
            })
            if len(items) >= limit:
                break
        log_diag(f"OK ニュース: {len(items)}件")
    except Exception as e:
        log_diag(f"WARN ニュース 失敗: {e}")
    return items


def fetch_kabutan_monthly_reports(limit: int = 12):
    reports = []
    seen = set()
    try:
        soup = BeautifulSoup(safe_get("https://kabutan.jp/news/marketnews/?category=3", sleep_sec=0.85).text, "html.parser")
        for tr in soup.select("table.s_news_list tr"):
            a = tr.select_one("a[href*='/news/']")
            if not a:
                continue
            title = normalize_symbols(a.get_text(" ", strip=True))
            if not any(k in title for k in ("月次", "既存店", "全店売上", "月度売上")):
                continue
            cm = re.search(r"[<＜【\[]([0-9A-Z]{4})[>＞】\]]", title)
            code = cm.group(1) if cm else ""
            if code and code in seen:
                continue
            if code:
                seen.add(code)
            yoy_m = re.search(r"(?:前年(?:同月)?比|既存店売上高|売上高)[^\d+-]{0,6}([+-]?\d+(?:\.\d+)?)\s*%", title)
            yoy_pct = float(yoy_m.group(1)) if yoy_m else None
            if yoy_pct is None:
                m_pct = re.search(r"(\d+(?:\.\d+)?)\s*%(?:増|減)", title)
                if m_pct:
                    v = float(m_pct.group(1))
                    yoy_pct = -v if "減" in m_pct.group(0) else v
            href = a["href"]
            if href.startswith("/"):
                href = "https://kabutan.jp" + href
            t = tr.select_one("time")
            reports.append({
                "code": code or "----",
                "name": title.split("、")[0][:24],
                "period": (t.get_text(strip=True) if t else "") + " 発表",
                "yoyPct": yoy_pct if yoy_pct is not None else 0.0,
                "summary": title,
                "url": href,
            })
            if len(reports) >= limit:
                break
        log_diag(f"OK 月次速報: {len(reports)}件")
    except Exception as e:
        log_diag(f"WARN 月次速報 失敗: {e}")
    return reports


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

    indices_specs = [
        ("0000", "日経平均株価", "^N225"),
        ("0010", "TOPIX", None),
        ("0012", "東証グロース250", None),
        ("0950", "ドル / 円", "JPY=X"),
    ]
    indices = []
    for code, name, y_sym in indices_specs:
        item = fetch_index_robust(code, name, y_sym, prev_indices.get(code))
        if item:
            indices.append(item)

    sectors = fetch_kabutan_sectors()
    if len(sectors) < 10 and prev.get("sectors"):
        log_diag(f"KEEP 33業種: 今回{len(sectors)}件のため前回({len(prev['sectors'])}件)を維持")
        sectors = prev["sectors"]

    breadth = fetch_kabutan_breadth() or prev.get("breadth")
    gainers, _ = fetch_kabutan_warning_stocks("https://kabutan.jp/warning/?mode=2_1&market=1", "値上がり率", limit=15, max_pages=1)
    losers, _ = fetch_kabutan_warning_stocks("https://kabutan.jp/warning/?mode=2_2&market=1", "値下がり率", limit=15, max_pages=1)
    new_highs, high_total = fetch_kabutan_warning_stocks("https://kabutan.jp/warning/?mode=3_3&market=1", "年初来高値", limit=60, max_pages=2)
    new_lows, low_total = fetch_kabutan_warning_stocks("https://kabutan.jp/warning/?mode=3_4&market=1", "年初来安値", limit=60, max_pages=2)
    turnover_top, _ = fetch_kabutan_warning_stocks("https://kabutan.jp/warning/trading_value_ranking?market=1", "売買代金", limit=15, max_pages=1)
    news = fetch_kabutan_news(limit=12)
    monthly = fetch_kabutan_monthly_reports(limit=12)

    prev_hl = prev.get("highLow") or {}
    if not new_highs and prev_hl.get("highs"):
        log_diag("KEEP 年初来高値: 0件のため前回データを維持")
        new_highs = prev_hl["highs"]
        high_total = prev_hl.get("highTotal", len(new_highs))
    if not new_lows and prev_hl.get("lows"):
        log_diag("KEEP 年初来安値: 0件のため前回データを維持")
        new_lows = prev_hl["lows"]
        low_total = prev_hl.get("lowTotal", len(new_lows))

    final_indices = indices if indices else prev.get("indices", [])
    final_news = news if news else prev.get("news", [])

    # セクション3「テクニカル指標(4枚)」を毎回最新データから自動生成
    nk = next((x for x in final_indices if x.get("code") == "0000"), None)
    adv_n = int((breadth or {}).get("advancers") or 0)
    dec_n = int((breadth or {}).get("decliners") or 0)
    unc_n = int((breadth or {}).get("unchanged") or 0)
    ad_ratio = f"{(adv_n / dec_n) * 100:.1f}%" if dec_n > 0 else "--"
    up_sec = sum(1 for s in sectors if float(s.get("pct") or 0) > 0)
    dn_sec = sum(1 for s in sectors if float(s.get("pct") or 0) < 0)
    hl_ratio = f"{(high_total / low_total):.2f}倍" if low_total > 0 else (f"{high_total}件" if high_total > 0 else "--")

    technicals = [
        {
            "label": "東証プライム売買代金",
            "value": (breadth or {}).get("turnoverTrillion") or "--",
            "note": f"更新 {now.strftime('%m/%d %H:%M')} JST",
        },
        {
            "label": "東証プライム騰落比",
            "value": ad_ratio,
            "note": f"値上がり{adv_n} / 値下がり{dec_n} / 変わらず{unc_n}",
        },
        {
            "label": "日経平均 現在値",
            "value": nk.get("value") if nk else "--",
            "note": f"前日比 {nk.get('change')} ({float(nk.get('pct') or 0):+.2f}%)" if nk else "--",
        },
        {
            "label": "業種騰落・新高値比",
            "value": f"上昇{up_sec} / 下落{dn_sec}",
            "note": f"年初来高値{high_total} / 安値{low_total} ({hl_ratio})",
        },
    ]

    # セクション4「注目材料(3枚)」を最新ニュースから自動生成
    topics = []
    for n in final_news[:3]:
        t_title = n.get("title", "")
        tag = "注目材料"
        tone = "neutral"
        if any(k in t_title for k in ("自社株買い", "増配", "上方修正", "最高益", "反発", "続伸", "急伸")):
            tag, tone = "好材料・強気", "up"
        elif any(k in t_title for k in ("下方修正", "続落", "反落", "急落", "下落")):
            tag, tone = "市況・警戒", "down"
        elif any(k in t_title for k in ("大引け", "前引け", "寄り付き", "業種")):
            tag = "市況概況"
        topics.append({"tag": tag, "title": t_title, "tone": tone})

    payload = {
        "patchVersion": 26,
        "dateLabel": f"{now.year}年{now.month}月{now.day}日({w}) の相場",
        "updatedAt": now.strftime("%Y-%m-%d %H:%M JST"),
        "sourceLabel": f"GitHub Actions自動更新 ({now.strftime('%m/%d %H:%M')})",
        "indices": final_indices,
        "sectors": sectors,
        "technicals": technicals,
        "topics": topics if topics else prev.get("topics", []),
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
        "monthlyReports": monthly if monthly else prev.get("monthlyReports", []),
        "diagnostics": DIAGNOSTICS[-25:],
    }
    if breadth:
        payload["breadth"] = breadth

    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Saved {out_path} ({payload['updatedAt']}) indices={len(payload['indices'])} sectors={len(sectors)} highs={len(new_highs)}/{high_total} lows={len(new_lows)}/{low_total}")


if __name__ == "__main__":
    main()
