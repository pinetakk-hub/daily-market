#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
日本株マーケットダッシュボード 日次データ自動取得スクリプト (v18)
修正点:
1. 年初来高値・安値URLを正しい株探モードへ修正 (mode=3_3: 年初来高値, mode=3_4: 年初来安値, market=1: 東証プライム)
2. テーブルヘッダ解析を強化（「前日比」セル内に額と%が同居するレイアウトにも対応）
3. 株探の該当件数パースを強化（「表示件数：43 件」「20件 / 43件中」「149銘柄」に対応）
4. 主要4指数・為替および月次売上速報ニュースの自動抽出処理を搭載
"""

import json
import re
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path
import requests
from bs4 import BeautifulSoup

JST = timezone(timedelta(hours=9))
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Accept-Language": "ja,en-US;q=0.9,en;q=0.8",
}
SESSION = requests.Session()
SESSION.headers.update(HEADERS)
STOCK_META_CACHE = {}


def safe_get(url: str, timeout: int = 15, sleep_sec: float = 0.25):
    time.sleep(sleep_sec)
    resp = SESSION.get(url, timeout=timeout)
    resp.raise_for_status()
    resp.encoding = resp.apparent_encoding or "utf-8"
    return resp


def parse_float(text: str, default: float = 0.0) -> float:
    if not text:
        return default
    cleaned = re.sub(r"[^0-9+\-\.]", "", str(text).replace(",", ""))
    try:
        return float(cleaned)
    except ValueError:
        return default


def format_price_str(val_str: str) -> str:
    """株価文字列を正規化（例: '1,234.5'）。不正値（空や記号のみ）は空文字を返す"""
    if not val_str:
        return ""
    s = val_str.strip().replace("円", "")
    if not re.match(r"^\d{1,3}(?:,\d{3})*(?:\.\d+)?$|^\d+(?:\.\d+)?$", s):
        return ""
    num = parse_float(s, -1.0)
    if num <= 0:
        return ""
    return f"{num:,.1f}" if "." in s and not s.endswith(".0") else f"{int(round(num)):,}"


def fetch_stock_meta(code: str):
    if code in STOCK_META_CACHE:
        return STOCK_META_CACHE[code]
    default = {"price": "0", "pct": 0.0, "capOku": 0, "sector": "東証プライム", "market": "P"}
    try:
        soup = BeautifulSoup(safe_get(f"https://kabutan.jp/stock/?code={code}", sleep_sec=0.15).text, "html.parser")
        txt = soup.get_text(" ", strip=True)
        price_el = soup.select_one("span.kabuka")
        price_str = format_price_str(price_el.get_text(strip=True)) if price_el else ""

        # 前日比%は株価ボックス内のdd/spanから優先取得（利回り誤検出を防止）
        pct_val = 0.0
        diff_box = soup.select_one("dl.si_i1_dl1, div.si_i1_2")
        if diff_box:
            pm = re.search(r"([+-]?\d+(?:\.\d+)?)%", diff_box.get_text(" ", strip=True))
            if pm:
                pct_val = float(pm.group(1))

        cap_oku = 0
        cap_m = re.search(r"時価総額\s*([0-9,\.]+)(兆|億)円", txt)
        if cap_m:
            v = parse_float(cap_m.group(1), 0.0)
            cap_oku = int(round(v * 10000)) if cap_m.group(2) == "兆" else int(round(v))

        sec_el = soup.select_one("div#stockinfo_i2 a[href*='themes'], div#stockinfo_i2 div a")
        sector = sec_el.get_text(strip=True) if sec_el else "東証プライム"

        mkt = "P"
        mkt_el = soup.select_one("span.market")
        if mkt_el:
            mt = mkt_el.get_text(strip=True)
            if "Ｓ" in mt or "S" in mt:
                mkt = "S"
            elif "Ｇ" in mt or "G" in mt:
                mkt = "G"

        res = {
            "price": price_str or "0",
            "pct": pct_val,
            "capOku": cap_oku,
            "sector": sector,
            "market": mkt,
        }
        STOCK_META_CACHE[code] = res
        return res
    except Exception:
        STOCK_META_CACHE[code] = default
        return default


def detect_column_indices(soup: BeautifulSoup):
    """テーブルヘッダから各列のインデックスを正確に特定する"""
    idx = {"price": None, "pct": None, "diff": None, "turnover": None, "market": None}
    header_row = soup.select_one("table.stock_table thead tr, table thead tr")
    if not header_row:
        return idx
    headers = [th.get_text(" ", strip=True) for th in header_row.select("th, td")]
    for i, h in enumerate(headers):
        if "株価" in h or "現在値" in h:
            idx["price"] = i
        elif ("%" in h or "％" in h or "騰落率" in h) and "利回り" not in h and "乖離" not in h:
            idx["pct"] = i
        elif "前日比" in h:
            idx["diff"] = i
        elif "売買代金" in h:
            idx["turnover"] = i
        elif "市場" in h:
            idx["market"] = i
    # 専用の%列がない場合（例: 「前日比」列に "+30.0 +2.07%" が入る構成）は diff 列を pct 抽出対象に使う
    if idx["pct"] is None and idx["diff"] is not None:
        idx["pct"] = idx["diff"]
    return idx


def extract_total_count(soup: BeautifulSoup) -> int:
    """株探ページの正確な該当銘柄総数を抽出する"""
    candidates = []
    for sel in ["div.pagination", "div.pager", "p.result", "div.result_count", "div#main"]:
        el = soup.select_one(sel)
        if el:
            candidates.append(el.get_text(" ", strip=True))
    candidates.append(soup.get_text(" ", strip=True))

    patterns = [
        r"\d+\s*(?:[〜～\-]\s*\d+\s*)?件\s*/\s*([\d,]+)\s*件中",
        r"表示件数[：:]\s*([\d,]+)\s*件",
        r"該当件数[：:]\s*([\d,]+)\s*件",
        r"全\s*([\d,]+)\s*(?:件|銘柄)",
        r"([\d,]+)\s*件中\s*\d+\s*[〜～\-]\s*\d+\s*件",
        r"([\d,]+)\s*銘柄",
    ]
    for text in candidates:
        for pat in patterns:
            m = re.search(pat, text)
            if m:
                val = int(m.group(1).replace(",", ""))
                if val > 0:
                    return val
    return 0


def fetch_kabutan_warning_stocks(url: str, limit: int = 80, max_pages: int = 6, enrich_meta: bool = False):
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

        col_idx = detect_column_indices(soup)
        added = 0

        for tr in soup.select("table.stock_table tbody tr, table tbody tr"):
            a = tr.select_one("a[href*='/stock/?code=']")
            if not a:
                continue
            cm = re.search(r"code=([0-9A-Z]+)", a["href"])
            if not cm:
                continue
            code = cm.group(1)
            if code in seen:
                continue

            # 銘柄名（コード以外のリンクテキストを採用）
            name_links = [lk.get_text(" ", strip=True) for lk in tr.select("a[href*='/stock/?code=']")]
            name = next((t for t in name_links if t and t != code), a.get_text(strip=True))

            all_cells = [c.get_text(" ", strip=True) for c in tr.select("th, td")]
            row_txt = " ".join(all_cells)

            # 市場区分
            mkt_txt = all_cells[col_idx["market"]] if (col_idx["market"] is not None and col_idx["market"] < len(all_cells)) else row_txt
            mkt_from_row = "S" if ("東S" in mkt_txt or "東Ｓ" in mkt_txt) else ("G" if ("東G" in mkt_txt or "東Ｇ" in mkt_txt) else "P")

            # 株価（ヘッダ特定列を最優先し、順位列の誤取得を防止）
            price_str = ""
            if col_idx["price"] is not None and col_idx["price"] < len(all_cells):
                price_str = format_price_str(all_cells[col_idx["price"]])

            # 騰落率（ヘッダ特定列を最優先し、配当利回りの誤取得を防止）
            pct_val = None
            if col_idx["pct"] is not None and col_idx["pct"] < len(all_cells):
                cell_txt = all_cells[col_idx["pct"]]
                pm = re.search(r"([+-]?\d+(?:\.\d+)?)%", cell_txt)
                if not pm:
                    pm = re.search(r"([+-]?\d+(?:\.\d+)?)$", cell_txt)
                if pm:
                    pct_val = float(pm.group(1))
            if pct_val is None:
                # 株価列の直後付近にある%付き数値（利回りは通常末尾なので前方優先）
                start_i = (col_idx["price"] + 1) if col_idx["price"] is not None else 0
                for c in all_cells[start_i:start_i + 4]:
                    pm = re.search(r"([+-]?\d+(?:\.\d+)?)%", c)
                    if pm:
                        pct_val = float(pm.group(1))
                        break

            # 売買代金（百万円 -> 億円）
            turnover_oku = 0
            if is_turnover and col_idx["turnover"] is not None and col_idx["turnover"] < len(all_cells):
                tv_raw = parse_float(all_cells[col_idx["turnover"]], 0.0)
                if tv_raw > 0:
                    turnover_oku = int(round(tv_raw / 100.0))

            meta = fetch_stock_meta(code) if enrich_meta else None
            if not price_str and meta:
                price_str = meta.get("price", "")
            if not price_str:
                continue

            seen.add(code)
            stocks.append({
                "code": code,
                "name": name,
                "market": meta["market"] if meta else mkt_from_row,
                "sector": meta["sector"] if meta else "東証プライム",
                "capOku": meta["capOku"] if meta else 0,
                "price": price_str,
                "pct": pct_val if pct_val is not None else (meta["pct"] if meta else 0.0),
                "turnoverOku": turnover_oku,
            })
            added += 1
            if len(stocks) >= limit:
                break

        if added == 0 or len(stocks) >= limit or (total_count > 0 and len(stocks) >= total_count):
            break

    final_total = max(total_count, len(stocks))
    return stocks, final_total


def fetch_kabutan_index(code: str, name: str, display_code: str):
    """株探の指数・為替ページから現在値・前日比・騰落率を取得する"""
    try:
        soup = BeautifulSoup(safe_get(f"https://kabutan.jp/stock/?code={code}", sleep_sec=0.2).text, "html.parser")
        price_el = soup.select_one("span.kabuka")
        val_str = price_el.get_text(strip=True).replace("円", "") if price_el else ""
        diff_box = soup.select_one("dl.si_i1_dl1, div.si_i1_2")
        diff_str, pct_val = "0.00", 0.0
        if diff_box:
            txt = diff_box.get_text(" ", strip=True)
            dm = re.search(r"([+-]\d{1,3}(?:,\d{3})*(?:\.\d+)?)", txt)
            if not dm:
                dm = re.search(r"前日比\s*([+-]?\d{1,3}(?:,\d{3})*(?:\.\d+)?)", txt)
            pm = re.search(r"([+-]?\d+(?:\.\d+)?)%", txt)
            if dm:
                diff_str = dm.group(1)
            if pm:
                pct_val = float(pm.group(1))
        if val_str:
            return {"name": name, "code": display_code, "value": val_str, "diff": diff_str, "pct": pct_val, "spark": []}
    except Exception:
        pass
    return None


def fetch_kabutan_monthly_reports(limit: int = 20):
    """株探の材料ニュースから月次売上・既存店速報を自動抽出する"""
    reports, seen = [], set()
    keywords = ("月次", "既存店", "売上速報", "売上高")
    for page in range(1, 4):
        url = f"https://kabutan.jp/news/marketnews/?category=2&page={page}"
        try:
            soup = BeautifulSoup(safe_get(url, sleep_sec=0.2).text, "html.parser")
        except Exception:
            break
        for tr in soup.select("table.s_news_list tr, div.news_list tr"):
            a = tr.select_one("a[href*='/news/']")
            if not a:
                continue
            title = a.get_text(" ", strip=True)
            if not any(k in title for k in ("月次", "既存店")):
                continue
            if not any(k in title for k in keywords):
                continue
            time_el = tr.select_one("time, td.news_time")
            pub_time = time_el.get_text(" ", strip=True) if time_el else ""
            # タイトルから銘柄コードや前年比%を簡易抽出
            code_m = re.search(r"[<＜\(（]([0-9A-Z]{4})[>＞\)）]", title)
            code = code_m.group(1) if code_m else ""
            dedup_key = code or title[:24]
            if dedup_key in seen:
                continue
            seen.add(dedup_key)

            month_m = re.search(r"(\d{1,2})月(?:度)?", title)
            target_month = f"{month_m.group(1)}月度" if month_m else "最新月次"

            yoy_pct = None
            pm = re.search(r"([0-9]+(?:\.[0-9]+)?)[％%](増|減)", title)
            if pm:
                v = float(pm.group(1))
                yoy_pct = v if pm.group(2) == "増" else -v

            href = a.get("href", "")
            news_url = href if href.startswith("http") else f"https://kabutan.jp{href}"
            reports.append({
                "code": code or "----",
                "name": title.split("、")[0][:18],
                "targetMonth": target_month,
                "sameStorePct": yoy_pct,
                "allStorePct": None,
                "publishedAt": pub_time,
                "summary": title,
                "url": news_url,
            })
            if len(reports) >= limit:
                return reports
    return reports


def main():
    now = datetime.now(JST)
    weekdays = ["月", "火", "水", "木", "金", "土", "日"]
    w = weekdays[now.weekday()]

    # 主要4指数・為替（株探コード: 0000=日経平均, 0010=TOPIX, 0012=東証グロース250, 0950=ドル円）
    indices = []
    for k_code, label, d_code in [
        ("0000", "日経平均株価", "N225"),
        ("0010", "TOPIX", "TOPIX"),
        ("0012", "東証グロース250", "G250"),
        ("0950", "ドル / 円", "USDJPY"),
    ]:
        item = fetch_kabutan_index(k_code, label, d_code)
        if item:
            indices.append(item)

    # 年初来高値・年初来安値（株探: mode=3_3 が年初来高値、mode=3_4 が年初来安値、market=1 が東証プライム）
    new_highs, new_high_total = fetch_kabutan_warning_stocks(
        "https://kabutan.jp/warning/?mode=3_3&market=1", limit=80, max_pages=6
    )
    new_lows, new_low_total = fetch_kabutan_warning_stocks(
        "https://kabutan.jp/warning/?mode=3_4&market=1", limit=80, max_pages=6
    )

    # 値上がり率・値下がり率上位（東証プライム）
    gainers, _ = fetch_kabutan_warning_stocks(
        "https://kabutan.jp/warning/?mode=2_1&market=1", limit=20, max_pages=2
    )
    losers, _ = fetch_kabutan_warning_stocks(
        "https://kabutan.jp/warning/?mode=2_2&market=1", limit=20, max_pages=2
    )

    # 売買代金上位（東証プライム）
    turnover, _ = fetch_kabutan_warning_stocks(
        "https://kabutan.jp/warning/trading_value_ranking?market=1", limit=20, max_pages=2
    )

    # 月次売上・既存店速報の自動抽出
    monthly_reports = fetch_kabutan_monthly_reports(limit=20)

    payload = {
        "patchVersion": 18,
        "dateLabel": f"{now.year}年{now.month}月{now.day}日({w}) の相場",
        "updatedAt": now.strftime("%Y-%m-%d %H:%M JST"),
        "sourceLabel": f"GitHub Actions自動更新 ({now.strftime('%Y/%m/%d %H:%M')})",
        "indices": indices,
        "highLow": {
            "marketScope": "東証プライム",
            "newHighTotal": new_high_total,
            "newLowTotal": new_low_total,
            "newHighs": new_highs,
            "newLows": new_lows,
        },
        "topGainers": gainers,
        "topLosers": losers,
        "turnoverTop": turnover,
        "monthlyReports": monthly_reports,
    }

    out_path = Path("daily-market.json")
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Saved {out_path}: indices={len(indices)}, high={new_high_total}({len(new_highs)}), low={new_low_total}({len(new_lows)}), monthly={len(monthly_reports)}")


if __name__ == "__main__":
    main()
