#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
東京カンテイの公表PDFから、中古マンションの数値を自動で取り込む。

1) data/market.csv の6列（都心23区・都心6区・城南・城西6区・城北・城東11区・大阪6区・名古屋3区）
   出典: https://www.kantei.ne.jp/wp-content/uploads/c{YYYYMM}.pdf（1本に直近3か月分）
2) data/kantei_indicators.csv（東京23区・大阪市・名古屋市の価格・流通戸数・価格改定シェア・値下げ率）
   出典: https://www.kantei.ne.jp/wp-content/uploads/market-index.pdf（直近13か月分、毎月上書き）

安全のための決まり（docs/MARKET_DATA.md 3-3・3-5 と同じ考え方）
- PDFの表が読めない・月の並びが想定と違う → 何も書かずにエラー終了
- すでにCSVにある月の値が新しいPDFと1つでも違う → 何も書かずにエラー終了（人が確認する）
- 新規＋継続＝総計にならない／東京23区の価格が market.csv の都心23区と違う → 何も書かずにエラー終了
- 新しい月が無ければ何もしない（毎日動かしても同じ結果になる）

GitHub Actions 上で実行する前提（ネット接続あり）。
ローカルでPDFを使って試すとき: python scripts/update_kantei.py --c-pdf c202611.pdf --index-pdf market-index.pdf
"""

import argparse
import csv
import io
import logging
import re
import sys
import unicodedata
from datetime import datetime, timedelta, timezone

MARKET = "data/market.csv"
INDICATORS = "data/kantei_indicators.csv"
C_URL = "https://www.kantei.ne.jp/wp-content/uploads/c{ym}.pdf"
INDEX_URL = "https://www.kantei.ne.jp/wp-content/uploads/market-index.pdf"
UA = {"User-Agent": "Mozilla/5.0 (KIRIN Insights monthly data update; GitHub Actions)"}

# market.csv の列名 → PDFの行ラベル（NFKC正規化・空白除去後）
MARKET_COLS = [
    ("都心23区", "東京23区"),
    ("都心6区", "都心6区"),
    ("城南・城西6区", "城南・城西6区"),
    ("城北・城東11区", "城北・城東11区"),
    ("大阪6区", "大阪市中心6区"),
    ("名古屋3区", "名古屋市中心3区"),
]
INDEX_AREAS = ["東京23区", "大阪市", "名古屋市"]
INDEX_ROWS = ["70㎡価格", "流通戸数(新規)", "流通戸数(継続)", "流通戸数(総計)", "価格改定シェア", "値下げ率"]
# PDFの文字はNFKC正規化して比べる（「㎡」は「m2」になる）
NFKC = lambda s: unicodedata.normalize("NFKC", s)

JST = timezone(timedelta(hours=9))


class DataError(Exception):
    pass


# ---------------------------------------------------------------- PDF → 行

def pdf_lines(pdf_bytes):
    """PDFの各ページを「同じ高さの文字を左から並べた行」のリストにする。
    返り値: [[(行テキスト, [語, ...]), ...] ページごと]
    語は文字の間隔が空いたところで区切る。テキストはNFKC正規化済み。"""
    from pdfminer.high_level import extract_pages
    from pdfminer.layout import LTChar, LAParams

    def walk(obj):
        if isinstance(obj, LTChar):
            yield obj
        elif hasattr(obj, "__iter__"):
            for o in obj:
                yield from walk(o)

    pages = []
    for page in extract_pages(io.BytesIO(pdf_bytes), laparams=LAParams()):
        chars = [c for c in walk(page) if c.get_text().strip()]
        rows = []  # [y, [chars]]
        for c in sorted(chars, key=lambda c: -c.y0):
            for r in rows:
                if abs(r[0] - c.y0) <= 1.5:
                    r[1].append(c)
                    break
            else:
                rows.append([c.y0, [c]])
        lines = []
        for _, cs in sorted(rows, key=lambda r: -r[0]):
            cs.sort(key=lambda c: c.x0)
            words, cur, prev = [], "", None
            for c in cs:
                if prev is not None and c.x0 - prev.x1 > max(prev.size, c.size) * 0.6:
                    words.append(cur)
                    cur = ""
                cur += c.get_text()
                prev = c
            words.append(cur)
            words = [unicodedata.normalize("NFKC", w) for w in words]
            lines.append((" ".join(words), words))
        pages.append(lines)
    return pages


NUM = re.compile(r"^-?\d{1,3}(,\d{3})*(\.\d+)?%?$")


def num(s):
    return float(s.replace(",", "").replace("%", ""))


def label_of(words):
    """行の先頭の数値でない部分（空白を除いてつなげる）"""
    out = []
    for w in words:
        if NUM.match(w):
            break
        out.append(w)
    return "".join(out).replace(" ", "")


def numbers_of(words):
    return [w for w in words if NUM.match(w)]


def ym_add(ym, k):
    y, m = int(ym[:4]), int(ym[5:7])
    m += k
    while m > 12:
        y, m = y + 1, m - 12
    while m < 1:
        y, m = y - 1, m + 12
    return f"{y:04d}-{m:02d}"


# ---------------------------------------------------------------- c{YYYYMM}.pdf

def parse_c_pdf(pdf_bytes, ym):
    """c{YYYYMM}.pdf から {年月: {market列名: 価格(int)}} を返す（3か月分）。ym は 'YYYY-MM'（PDFの最新月）"""
    pages = pdf_lines(pdf_bytes)
    months = [ym_add(ym, -2), ym_add(ym, -1), ym]
    want_m = [f"{int(m[5:7])}月" for m in months]
    found = {}
    for lines in pages:
        in_table = False
        for text, words in lines:
            compact = text.replace(" ", "")
            # 見出しは「9月 10月 11月」。1月をまたぐと「2026年1月 2月 3月」のように年が付く
            if re.fullmatch(r"((\d{4}年)?\d{1,2}月){3}", compact):
                got = re.findall(r"(?:(\d{4})年)?(\d{1,2})月", compact)
                if [f"{int(mo)}月" for _, mo in got] != want_m:
                    raise DataError(f"表の月が想定と違う: {compact}（想定 {want_m}）")
                for (yr, _), m in zip(got, months):
                    if yr and yr != m[:4]:
                        raise DataError(f"表の年が想定と違う: {compact}（想定 {months}）")
                in_table = True
                continue
            if not in_table:
                continue
            if compact.startswith("※"):
                in_table = False
                continue
            lab = label_of(words)
            for col, pdf_label in MARKET_COLS:
                if lab == pdf_label:
                    nums = numbers_of(words)
                    if len(nums) != 3 or any("%" in n or "." in n for n in nums):
                        raise DataError(f"{pdf_label} の行の数字が3つの整数でない: {nums}")
                    if col in found:
                        raise DataError(f"{pdf_label} の行が2回ある")
                    found[col] = [int(num(n)) for n in nums]
    missing = [c for c, _ in MARKET_COLS if c not in found]
    if missing:
        raise DataError(f"PDFで見つからない行: {missing}")
    out = {m: {} for m in months}
    for col, vals in found.items():
        for m, v in zip(months, vals):
            if not (500 <= v <= 100000):
                raise DataError(f"{col} {m} の値が範囲外: {v}")
            out[m][col] = v
    return out


# ---------------------------------------------------------------- market-index.pdf

def parse_index_pdf(pdf_bytes):
    """market-index.pdf から (発表日 'YYYY-MM-DD', {(年月, エリア): {項目: 値}}) を返す"""
    pages = pdf_lines(pdf_bytes)
    pub = None
    data = {}
    for lines in pages:
        area, years, months = None, None, None
        rows = {}
        for text, words in lines:
            compact = text.replace(" ", "")
            if pub is None:
                m = re.search(r"(\d{4})年(\d{1,2})月(\d{1,2})日", compact)
                if m:
                    pub = f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
            m = re.fullmatch(r"【(.+)】", compact)
            if m:
                area = m.group(1)
                continue
            if re.fullmatch(r"(\d{4}年)+", compact):
                years = [int(y) for y in re.findall(r"(\d{4})年", compact)]
                continue
            if re.fullmatch(r"(\d{1,2}月){6,}", compact):
                months = [int(x) for x in re.findall(r"(\d{1,2})月", compact)]
                continue
            lab = label_of(words)
            for r in INDEX_ROWS:
                if lab == NFKC(r) and months:
                    rows[r] = numbers_of(words)
        if area is None and not rows:
            continue
        if area not in INDEX_AREAS:
            raise DataError(f"想定外のエリア: {area}")
        if not years or not months:
            raise DataError(f"{area}: 年・月の見出しが読めない")
        # 月の並びに年を割り当てる（12月→1月で年が進む）
        yms, y = [], years[0]
        for i, mo in enumerate(months):
            if i and mo < months[i - 1]:
                y += 1
            yms.append(f"{y:04d}-{mo:02d}")
        if y != years[-1]:
            raise DataError(f"{area}: 年の見出し {years} と月の並び {months} が合わない")
        for r in INDEX_ROWS:
            if r not in rows:
                raise DataError(f"{area}: 「{r}」の行が見つからない")
            if len(rows[r]) != len(yms):
                raise DataError(f"{area}: 「{r}」の数字の数 {len(rows[r])} が月の数 {len(yms)} と違う")
        for i, ym in enumerate(yms):
            rec = {
                "price": int(num(rows["70㎡価格"][i])),
                "new": int(num(rows["流通戸数(新規)"][i])),
                "cont": int(num(rows["流通戸数(継続)"][i])),
                "total": int(num(rows["流通戸数(総計)"][i])),
                "share": f"{num(rows['価格改定シェア'][i]):.1f}",
                "cut": f"{num(rows['値下げ率'][i]):.1f}",
            }
            if rec["new"] + rec["cont"] != rec["total"]:
                raise DataError(f"{area} {ym}: 新規＋継続≠総計 {rec}")
            data[(ym, area)] = rec
    if pub is None:
        raise DataError("発表日が読めない")
    got_areas = {a for _, a in data}
    if got_areas != set(INDEX_AREAS):
        raise DataError(f"エリアがそろわない: {got_areas}")
    return pub, data


# ---------------------------------------------------------------- 取得

def fetch(url):
    import requests
    r = requests.get(url, headers=UA, timeout=60)
    if r.status_code == 404:
        return None
    r.raise_for_status()
    if not r.content.startswith(b"%PDF"):
        raise DataError(f"PDFではない応答: {url}")
    return r.content


# ---------------------------------------------------------------- market.csv

def update_market(rows, c_pdfs):
    """c_pdfs: {YYYY-MM: bytes}。rows を直接書き換え、変更内容のリストを返す"""
    h = rows[0]
    idx = {col: h.index(col) for col, _ in MARKET_COLS}
    by_ym = {r[0].strip(): r for r in rows[1:] if r and r[0].strip()}
    changes = []
    for ym in sorted(c_pdfs):
        parsed = parse_c_pdf(c_pdfs[ym], ym)
        for m in sorted(parsed):
            r = by_ym.get(m)
            if r is None:
                r = [""] * len(h)
                r[0] = m
                rows.append(r)
                by_ym[m] = r
                changes.append(f"{m}: 行を追加")
            r.extend([""] * (len(h) - len(r)))
            for col, v in parsed[m].items():
                cell = r[idx[col]].strip()
                new = f"{v:,}"
                if cell:
                    if int(cell.replace(",", "")) != v:
                        raise DataError(f"照合不一致 market.csv {m} {col}: CSV {cell} / PDF {new}（c{ym.replace('-', '')}.pdf）")
                else:
                    r[idx[col]] = new
                    changes.append(f"{m} {col} = {new}")
    return changes


def last_filled_month(rows):
    h = rows[0]
    idx = [h.index(col) for col, _ in MARKET_COLS]
    done = [r[0].strip() for r in rows[1:]
            if r and r[0].strip() and all(len(r) > i and r[i].strip() for i in idx)]
    return max(done)


# ---------------------------------------------------------------- kantei_indicators.csv

def update_indicators(rows, pub, data, market_rows, today):
    h = rows[0]
    existing = {(r[0], r[1]): r for r in rows[1:] if r}
    m_h = market_rows[0]
    i23 = m_h.index("都心23区")
    m23 = {r[0].strip(): r[i23].strip() for r in market_rows[1:] if r and len(r) > i23 and r[i23].strip()}
    changes = []
    for (ym, area), rec in data.items():
        if area == "東京23区" and ym in m23 and int(m23[ym].replace(",", "")) != rec["price"]:
            raise DataError(f"東京23区 {ym}: market-index.pdf {rec['price']} と market.csv 都心23区 {m23[ym]} が違う")
        vals = [str(rec["price"]), str(rec["new"]), str(rec["cont"]), str(rec["total"]), rec["share"], rec["cut"]]
        old = existing.get((ym, area))
        if old is not None:
            if old[2:8] != vals:
                raise DataError(f"照合不一致 kantei_indicators.csv {ym} {area}: CSV {old[2:8]} / PDF {vals}")
            continue
    last = max(r[0] for r in rows[1:] if r) if len(rows) > 1 else "0000-00"
    new_yms = sorted({ym for ym, _ in data if ym > last})
    for ym in new_yms:
        for area in INDEX_AREAS:
            rec = data[(ym, area)]
            rows.append([ym, area, str(rec["price"]), str(rec["new"]), str(rec["cont"]), str(rec["total"]),
                         rec["share"], rec["cut"], f"東京カンテイ market-index.pdf（{pub}発表）", today])
            changes.append(f"{ym} {area} を追加")
    # PDFより古い月で、CSVにない月（取り逃し）は埋められないので知らせるだけ
    return changes


# ---------------------------------------------------------------- main

def main():
    logging.getLogger("pdfminer").setLevel(logging.ERROR)   # 「テキスト抽出不可」フラグの警告を出さない
    ap = argparse.ArgumentParser()
    ap.add_argument("--c-pdf", action="append", default=[], help="試験用: ローカルの c{YYYYMM}.pdf（複数可）")
    ap.add_argument("--index-pdf", help="試験用: ローカルの market-index.pdf")
    ap.add_argument("--dry-run", action="store_true", help="書き込まずに結果だけ表示")
    a = ap.parse_args()

    today = datetime.now(JST).strftime("%Y-%m-%d")
    this_month = datetime.now(JST).strftime("%Y-%m")

    market_rows = list(csv.reader(open(MARKET, newline="", encoding="utf-8")))
    ind_rows = list(csv.reader(open(INDICATORS, newline="", encoding="utf-8")))

    # --- c{YYYYMM}.pdf を集める
    c_pdfs = {}
    if a.c_pdf:
        for p in a.c_pdf:
            m = re.search(r"c(\d{4})(\d{2})\.pdf$", p)
            c_pdfs[f"{m.group(1)}-{m.group(2)}"] = open(p, "rb").read()
    else:
        ym = ym_add(last_filled_month(market_rows), 1)
        while ym < this_month:            # 進行中の月の分は出ない
            b = fetch(C_URL.format(ym=ym.replace("-", "")))
            if b is None:
                print(f"c{ym.replace('-', '')}.pdf はまだ公表されていない")
                break
            c_pdfs[ym] = b
            ym = ym_add(ym, 1)

    # --- market-index.pdf
    if a.index_pdf:
        idx_bytes = open(a.index_pdf, "rb").read()
    else:
        idx_bytes = fetch(INDEX_URL)
        if idx_bytes is None:
            raise DataError("market-index.pdf が見つからない（URLが変わった可能性）")

    m_changes = update_market(market_rows, c_pdfs)
    pub, data = parse_index_pdf(idx_bytes)
    i_changes = update_indicators(ind_rows, pub, data, market_rows, today)

    print(f"market-index.pdf 発表日 {pub}、{len(data)}件（{min(k[0] for k in data)}〜{max(k[0] for k in data)}）を照合")
    for c in m_changes + i_changes:
        print("  " + c)
    if not (m_changes or i_changes):
        print("新しいデータなし")
        return
    if a.dry_run:
        print("（--dry-run のため書き込みなし）")
        return
    with open(MARKET, "w", newline="", encoding="utf-8") as f:
        csv.writer(f, lineterminator="\r\n").writerows(market_rows)   # market.csv は CRLF
    with open(INDICATORS, "w", newline="", encoding="utf-8") as f:
        csv.writer(f, lineterminator="\n").writerows(ind_rows)        # こちらは LF


if __name__ == "__main__":
    try:
        main()
    except DataError as e:
        print("エラー（何も書き込んでいない）:", e, file=sys.stderr)
        sys.exit(1)
