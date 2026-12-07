#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
日本株マーケットダッシュボード 日次データ自動取得スクリプト (v21)
修正点:
1. 全角符号(＋/－/％)を正規化し、主要指数の前日比％が +0.00% になるバグを修正（未取得時は現在値と前日比から逆算）
2. 東証33業種で上昇業種が抜けるバグを修正し、全33業種を確実に抽出
3. PC版株探テーブル構造・東証プライム騰落銘柄数・年初来高値/安値・月次速報に対応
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
        "Chrome/128.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "ja,en-US;q=0.9,en;q=0.8",
}

SESSION = requests.Session()
SESSION.headers.update(HEADERS)
STOCK_META_CACHE = {}


def safe_get(url: str, sleep_sec: float = 0.25, timeout: int = 15):
    time.sleep(sleep_sec)
    res = SESSION.get(url, timeout=timeout)
    res.raise_for_status()
    res.encoding = res.apparent_encoding or "utf-8"
    return res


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
    """ページ内から銘柄リンクを含むメインの stock_table を特定する"""
    for tbl in soup.select("table.stock_table"):
        if tbl.select_one("a[href*='/stock/?code=']"):
            return tbl
    for tbl in soup.select("table"):
        if tbl.select_one("a[href*='/stock/?code=']"):
            return tbl
    return None


def fetch_stock_meta(code: str):
    if code in STOCK_META_CACHE:
        return STOCK_META_CACHE[code]
    default = {"price": "0", "pct": 0.0, "capOku": 0, "sector": "東証プライム", "market": "P"}
    try:
        soup = BeautifulSoup(safe_get(f"https://kabutan.jp/stock/?code={code}", sleep_sec=0.12).text, "html.parser")
        txt = soup.get_text(" ", strip=True)
        price_el = soup.select_one("span.kabuka")
        pct_m = re.search(r"([+-]?\d+\.\d+)%", txt)
        sec_el = soup.select_one("div#stockinfo_i2 a[href*='themes'], div#stockinfo_i2 div a")
        mkt = "S" if "東証Ｓ" in txt or "東S" in txt else ("G" if "東証Ｇ" in txt or "東G" in txt else "P")
        meta = {
            "price": format_price_str(price_el.get_text(strip=True)) if price_el else "0",
            "pct": float(pct_m.group(1)) if pct_m else 0.0,
            "capOku": 0,
            "sector": sec_el.get_text(strip=True) if sec_el else "東証プライム",
            "market": mkt,
        }
        STOCK_META_CACHE[code] = meta
        return meta
    except Exception:
        return default


def fetch_kabutan_warning_stocks(url: str, limit: int = 60, max_pages: int = 4, enrich_meta: bool = False):
    stocks, seen, total_count = [], set(), 0
    is_turnover = "trading_value" in url

    for page in range(1, max_pages + 1):
        sep = "&" if "?" in url else "?"
        page_url = url if page == 1 else f"{url}{sep}page={page}"
        try:
            soup = BeautifulSoup(safe_get(page_url).text, "html.parser")
        except Exception:
            break

        if page == 1:
            total_count = extract_total_count(soup)

        table = find_stock_table(soup)
        if not table:
            break

        col_idx = detect_column_indices(table)
        rows = table.select("tbody tr") or table.select("tr")
        added = 0

        for tr in rows:
            a = tr.select_one("a[href*='/stock/?code=']")
            if not a:
                continue
            cm = re.search(r"code=([0-9A-Z]+)", a["href"])
            if not cm:
                continue
            code = cm.group(1)
            if code in seen:
                continue

            all_cells = [c.get_text(" ", strip=True) for c in tr.select("th, td")]
            row_txt = " ".join(all_cells)

            # 銘柄名取得: PC版はコード列のみにリンクがあるため、銘柄名列のセルを最優先
            name = ""
            if col_idx["name"] is not None and col_idx["name"] < len(all_cells):
                cand_name = all_cells[col_idx["name"]].strip()
                if cand_name and cand_name != code:
                    name = re.sub(rf"\b{re.escape(code)}\b.*$", "", cand_name).strip() or cand_name
            if not name:
                name_links = [lk.get_text(" ", strip=True) for lk in tr.select("a[href*='/stock/?code=']")]
                name = next((t for t in name_links if t and t != code), "")
            if not name and col_idx["code"] is not None and (col_idx["code"] + 1) < len(all_cells):
                name = all_cells[col_idx["code"] + 1].strip()
            if not name:
                name = a.get_text(strip=True)

            mkt_txt = all_cells[col_idx["market"]] if (col_idx["market"] is not None and col_idx["market"] < len(all_cells)) else row_txt
            mkt_from_row = "S" if ("東S" in mkt_txt or "東Ｓ" in mkt_txt) else ("G" if ("東G" in mkt_txt or "東Ｇ" in mkt_txt) else "P")

            # 株価取得（必ず銘柄名・市場列より後ろから取得し、順位やコードを誤認しない）
            min_price_col = max([c for c in [col_idx["code"], col_idx["name"], col_idx["market"]] if c is not None] or [1]) + 1
            price_str = ""
            price_cell_pos = col_idx["price"]
            if price_cell_pos is not None and price_cell_pos < len(all_cells):
                price_str = format_price_str(all_cells[price_cell_pos])

            if not price_str:
                for ci in range(min_price_col, len(all_cells)):
                    cand = all_cells[ci].strip()
                    if not cand or cand == code or "%" in cand or "％" in cand or ":" in cand:
                        continue
                    if cand.startswith(("+", "-", "＋", "－")):
                        continue
                    formatted = format_price_str(cand)
                    if formatted:
                        price_str = formatted
                        price_cell_pos = ci
                        break

            # 前日比％取得（colspan=2 の両列を確認）
            pct_val = None
            for pi in col_idx["pct_cols"]:
                if pi < len(all_cells):
                    pm = re.search(r"([+-]?\d+(?:\.\d+)?)\s*[%％]", all_cells[pi])
                    if pm:
                        pct_val = float(pm.group(1))
                        break
            if pct_val is None:
                start_i = (price_cell_pos + 1) if price_cell_pos is not None else min_price_col
                for c in all_cells[start_i:start_i + 5]:
                    pm = re.search(r"([+-]?\d+(?:\.\d+)?)\s*[%％]", c)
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

            meta = fetch_stock_meta(code) if enrich_meta else None
            if (not price_str or price_str == "0") and meta:
                price_str = meta.get("price", "0")
            if not price_str:
                continue

            seen.add(code)
            stocks.append({
                "code": code,
                "name": name,
                "market": meta["market"] if meta else mkt_from_row,
                "sector": meta["sector"] if meta else "東証プライム",
                "price": price_str,
                "pct": pct_val if pct_val is not None else (meta["pct"] if meta else 0.0),
                "turnoverOku": turnover_oku,
            })
            added += 1
            if len(stocks) >= limit:
                return stocks, max(total_count, len(stocks))

        if added == 0 or (total_count and len(stocks) >= total_count):
            break

    return stocks, max(total_count, len(stocks))


def fetch_kabutan_index(code: str, name: str, fallback_val: str):
    try:
        soup = BeautifulSoup(safe_get(f"https://kabutan.jp/stock/?code={code}", sleep_sec=0.2).text, "html.parser")
        val_el = soup.select_one("span.kabuka")
        val_str = val_el.get_text(strip=True).replace("円", "") if val_el else fallback_val
        info_el = soup.select_one("div#stockinfo_i1") or soup
        dd_txt = normalize_symbols(" ".join(d.get_text(" ", strip=True) for d in info_el.select("dl.si_i1_dl1 dd, dd")))
        chg_m = re.search(r"([+-][\d,]+\.\d+|[+-][\d,]+)", dd_txt)
        pct_m = re.search(r"([+-]?\d+(?:\.\d+)?)\s*%", dd_txt)
        chg_str = chg_m.group(1) if chg_m else "0.00"
        pct_val = float(pct_m.group(1)) if pct_m else None

        # ％が取れなかった場合は現在値と前日比から正確に逆算する
        val_num = parse_float(val_str, 0.0)
        chg_num = parse_float(chg_str, 0.0)
        if (pct_val is None or (pct_val == 0.0 and chg_num != 0.0)) and val_num > 0:
            prev_val = val_num - chg_num
            if prev_val > 0:
                pct_val = round((chg_num / prev_val) * 100.0, 2)
        if pct_val is None:
            pct_val = 0.0

        return {
            "code": code,
            "name": name,
            "value": val_str,
            "change": chg_str,
            "pct": pct_val,
        }
    except Exception:
        return {"code": code, "name": name, "value": fallback_val, "change": "0.00", "pct": 0.0}


def fetch_kabutan_sectors():
    sectors = []
    seen_names = set()
    try:
        soup = BeautifulSoup(safe_get("https://kabutan.jp/warning/?mode=9_1").text, "html.parser")
        table = soup.select_one("table.stock_table") or soup.select_one("table")
        if not table:
            return sectors
        col_idx = detect_column_indices(table)
        for tr in table.select("tbody tr") or table.select("tr"):
            tds = [normalize_symbols(c.get_text(" ", strip=True)) for c in tr.select("th, td")]
            if len(tds) < 4:
                continue

            # 行内で前日比％（最初に出現する％値。利回りは末尾列のため誤認しない）を抽出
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
    except Exception:
        pass
    return sectors[:33]


def fetch_kabutan_breadth():
    """株探の最新市況ニュースから東証プライムの値上がり/値下がり/変わらず銘柄数を抽出"""
    try:
        soup = BeautifulSoup(safe_get("https://kabutan.jp/news/marketnews/?category=1").text, "html.parser")
        for tr in soup.select("table.s_news_list tr")[:15]:
            a = tr.select_one("a[href*='/news/']")
            if not a:
                continue
            title = a.get_text(" ", strip=True)
            if not any(k in title for k in ("値上がり値下がり銘柄数", "時の日経平均は", "前引け", "大引け")):
                continue
            href = a["href"]
            if href.startswith("/"):
                href = "https://kabutan.jp" + href
            art = BeautifulSoup(safe_get(href, sleep_sec=0.2).text, "html.parser")
            txt = art.get_text(" ", strip=True)
            m = re.search(r"値上がり(?:銘柄数)?は\s*([\d,]+).*?値下がり(?:銘柄数)?は\s*([\d,]+)(?:.*?変わらず(?:銘柄数)?は\s*([\d,]+))?", txt)
            if m:
                adv = int(m.group(1).replace(",", ""))
                dec = int(m.group(2).replace(",", ""))
                unc = int(m.group(3).replace(",", "")) if m.group(3) else max(0, 1546 - adv - dec)
                return {
                    "advancers": adv,
                    "decliners": dec,
                    "unchanged": unc,
                    "turnoverTrillion": f"対象: {adv + dec + unc:,}銘柄",
                }
    except Exception:
        pass
    return None


def fetch_kabutan_news(limit: int = 12):
    items = []
    try:
        soup = BeautifulSoup(safe_get("https://kabutan.jp/news/marketnews/").text, "html.parser")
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
    except Exception:
        pass
    return items


def fetch_kabutan_monthly_reports(limit: int = 12):
    reports = []
    seen = set()
    try:
        soup = BeautifulSoup(safe_get("https://kabutan.jp/news/marketnews/?category=3").text, "html.parser")
        for tr in soup.select("table.s_news_list tr"):
            a = tr.select_one("a[href*='/news/']")
            if not a:
                continue
            title = a.get_text(" ", strip=True)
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
    except Exception:
        pass
    return reports


def main():
    now = datetime.now(JST)
    w = WEEKDAYS_JA[now.weekday()]

    indices = [
        fetch_kabutan_index("0000", "日経平均株価", "59,801.62"),
        fetch_kabutan_index("0010", "TOPIX", "3,908.51"),
        fetch_kabutan_index("0012", "東証グロース250", "693.32"),
        fetch_kabutan_index("0950", "ドル / 円", "160.77"),
    ]
    sectors = fetch_kabutan_sectors()
    breadth = fetch_kabutan_breadth()
    gainers, _ = fetch_kabutan_warning_stocks("https://kabutan.jp/warning/?mode=2_1&market=1", limit=15, max_pages=1)
    losers, _ = fetch_kabutan_warning_stocks("https://kabutan.jp/warning/?mode=2_2&market=1", limit=15, max_pages=1)
    new_highs, high_total = fetch_kabutan_warning_stocks("https://kabutan.jp/warning/?mode=3_3&market=1", limit=60, max_pages=3)
    new_lows, low_total = fetch_kabutan_warning_stocks("https://kabutan.jp/warning/?mode=3_4&market=1", limit=60, max_pages=3)
    turnover_top, _ = fetch_kabutan_warning_stocks("https://kabutan.jp/warning/trading_value_ranking?market=1", limit=15, max_pages=1)
    news = fetch_kabutan_news(limit=12)
    monthly = fetch_kabutan_monthly_reports(limit=12)

    payload = {
        "patchVersion": 21,
        "dateLabel": f"{now.year}年{now.month}月{now.day}日({w}) の相場",
        "updatedAt": now.strftime("%Y-%m-%d %H:%M JST"),
        "sourceLabel": f"GitHub Actions自動更新 ({now.strftime('%m/%d %H:%M')})",
        "indices": indices,
        "sectors": sectors,
        "topGainers": gainers,
        "topLosers": losers,
        "highLow": {
            "highTotal": high_total,
            "lowTotal": low_total,
            "highs": new_highs,
            "lows": new_lows,
        },
        "turnoverTop": turnover_top,
        "news": news,
        "monthlyReports": monthly,
    }
    if breadth:
        payload["breadth"] = breadth

    out_path = Path("daily-market.json")
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Saved {out_path} ({payload['updatedAt']}) highs={len(new_highs)}/{high_total} lows={len(new_lows)}/{low_total}")


if __name__ == "__main__":
    main()
