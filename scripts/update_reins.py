#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
東日本レインズ「月例速報 Market Watch」データ編（PDF）から、
中古マンションの成約・新規登録・在庫の月次データを読み取り、data/reins.csv に入れる。

- 出典：公益財団法人 東日本不動産流通機構 https://www.reins.or.jp/library/
  データ編のPDF：https://www.reins.or.jp/pdf/trend/mw/MW_{YYYYMM}data.pdf
  （2009〜2013年は mw_{YYYYMM}.pdf）
- 1つのPDFに直近13か月分の表がある。読むのは「Ⅰ．中古マンションレポート」の
  「１．首都圏・都県別概況」と「３．地域別概況」（価格帯別の表は使わない）。
- 1行＝年月×エリア×区分（成約／新規登録／在庫）。項目は件数・㎡単価・坪単価・価格・専有面積・築年数。
  坪単価＝㎡単価×3.305785（1坪＝400/121㎡）。
- 同じ年月・エリア・区分の値がCSVにすでにあり、PDFと違うときは、何も書かずにエラーで止まる
  （レインズの訂正なら、確かめてからCSVを直す）。--allow-revise を付けると新しいPDFの値で上書きする。

使い方：
  python scripts/update_reins.py                 # 次の月のPDFがあれば取り込む（GitHub Actions 用）
  python scripts/update_reins.py --pdf MW_202611data.pdf --ym 2026-11 --dry-run   # 手元のPDFで試す
  python scripts/update_reins.py --backfill      # 2009年からの各年12月のPDF＋最新のPDFで、CSVを一から作る
"""

import argparse
import csv
import io
import os
import re
import subprocess
import sys
import tempfile
import unicodedata
import urllib.request
from datetime import date

CSV_PATH = "data/reins.csv"
HEADER = ["年月", "エリア", "区分", "件数", "㎡単価（万円）", "坪単価（万円）", "価格（万円）", "専有面積（㎡）", "築年数（年）", "出典PDF"]
TSUBO = 400 / 121  # 1坪 = 3.305785...㎡
KINDS = {"（１）": "成約", "（２）": "新規登録", "（３）": "在庫"}
NUM = r"(?:-?[\d,]+(?:\.\d+)?|-)"  # 「-」だけの欄（前年比なし。2022年の表など）も1つの値として数える


def pdf_urls(ym):
    y, m = ym.split("-")
    base = "https://www.reins.or.jp/pdf/trend/mw/"
    return [f"{base}MW_{y}{m}data.pdf", f"{base}mw_{y}{m}.pdf"]


def pdf_to_text(path):
    return subprocess.run(["pdftotext", "-layout", path, "-"], check=True, capture_output=True).stdout.decode("utf-8", "replace")


def norm(s):
    return unicodedata.normalize("NFKC", s)


def area_name(line, section):
    s = norm(line.strip().lstrip("○〇").strip())
    s = re.split(r"[（(]", s)[0].strip()
    s = re.sub(r"\s+", " ", s)
    if section == 3 and s.startswith("東京都 "):
        s = s[len("東京都 "):]        # 都心3区・城東地区 など
    return s


def parse(text):
    """PDFの文字から {(年月, エリア, 区分): [件数, ㎡単価, 価格, 面積, 築年数]} を返す。"""
    out = {}
    section, kind, area, year, last_m = 0, None, None, None, None
    for raw in text.splitlines():
        line = raw.rstrip()
        t = norm(line).strip()
        if out and (t.startswith("Ⅱ") or "中古戸建住宅レポート" in t):
            break  # マンションの部分だけ読む（先頭の目次では止めない）
        m = re.match(r"^([１２３123])[．.]", line.strip())
        if m:
            section = {"１": 1, "1": 1, "２": 2, "2": 2, "３": 3, "3": 3}[m.group(1)]
            continue
        for k, v in KINDS.items():
            if k in line and "状況" in line:
                kind, area, year = v, None, None
        if line.strip().startswith(("○", "〇")):
            area, year, last_m = area_name(line, section), None, None
            continue
        if section not in (1, 3) or not kind or not area:
            continue
        mm = re.match(r"^\s*(?:(\d\d)/)?(\d\d)\s+(" + NUM + r"(?:\s+" + NUM + r")+)\s*$", norm(line))
        if not mm:
            if re.match(r"^\s*(?:\d\d/)?\d\d\s+[\d,]+\s", norm(line)):
                raise ValueError(f"表の行が読めません：{area} {kind} {line.strip()}")
            continue
        yy, mo = mm.group(1), int(mm.group(2))
        if yy:
            year = 2000 + int(yy)
        elif year is None:
            continue
        elif last_m is not None and mo < last_m:
            year += 1
        last_m = mo
        nums = [None if x == "-" else float(x.replace(",", "")) for x in mm.group(3).split()]
        if len(nums) != 12 or not 1 <= mo <= 12 or None in (nums[0], nums[2], nums[5], nums[8], nums[11]):
            raise ValueError(f"表の行の形が想定と違います：{area} {kind} {line.strip()}")
        # 件数, 前年比, ㎡単価, 前年比, 前月比, 価格, 前年比, 前月比, 面積, 前年比, 前月比, 築年数
        out[(f"{year}-{mo:02d}", area, kind)] = [nums[0], nums[2], nums[5], nums[8], nums[11]]
    return out


def fmt_row(ym, area, kind, v, src):
    cnt, sqm, price, menseki, age = v
    return [ym, area, kind, f"{int(cnt)}", f"{sqm:.2f}", f"{sqm * TSUBO:.2f}", f"{int(price)}", f"{menseki:.2f}", f"{age:.2f}", src]


def load_csv():
    if not os.path.exists(CSV_PATH):
        return {}
    rows = list(csv.reader(open(CSV_PATH, newline="", encoding="utf-8")))
    return {(r[0], r[1], r[2]): r for r in rows[1:] if r}


def save_csv(data):
    order = {"成約": 0, "新規登録": 1, "在庫": 2}
    keys = sorted(data, key=lambda k: (k[0], area_order(k[1]), order.get(k[2], 9)))
    with open(CSV_PATH, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(HEADER)
        for k in keys:
            w.writerow(data[k])


AREA_ORDER = ["首都圏", "東京都", "都心3区", "城東地区", "城南地区", "城西地区", "城北地区", "多摩地区", "埼玉県", "千葉県", "神奈川県"]


def area_order(a):
    return (AREA_ORDER.index(a), a) if a in AREA_ORDER else (len(AREA_ORDER), a)


def merge(data, parsed, src, allow_revise=False):
    added, diffs = 0, []
    for (ym, area, kind), v in parsed.items():
        row = fmt_row(ym, area, kind, v, src)
        old = data.get((ym, area, kind))
        if old is None:
            data[(ym, area, kind)] = row; added += 1
        elif old[3:9] != row[3:9]:
            diffs.append((ym, area, kind, old[3:9], row[3:9]))
            if allow_revise:
                data[(ym, area, kind)] = row
    return added, diffs


def download(ym):
    """その月のデータ編PDFを一時ファイルに落とす。無ければ None。"""
    for u in pdf_urls(ym):
        try:
            with urllib.request.urlopen(urllib.request.Request(u, headers={"User-Agent": "Mozilla/5.0"}), timeout=120) as r:
                body = r.read()
            if body[:4] != b"%PDF":
                continue
            tmp = tempfile.NamedTemporaryFile(suffix=".pdf", delete=False); tmp.write(body); tmp.close()
            return tmp.name, os.path.basename(u)
        except Exception as e:
            print("取得できず:", u, e)
    return None


def next_month(ym):
    y, m = map(int, ym.split("-"))
    return f"{y + (m == 12)}-{(m % 12) + 1:02d}"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--pdf", help="手元のPDFを読む")
    ap.add_argument("--ym", help="そのPDFの対象年月（例 2026-11）")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--allow-revise", action="store_true", help="CSVと違う値があれば新しいPDFの値で上書きする")
    ap.add_argument("--backfill", action="store_true", help="過去分をまとめて取り込む（各年12月のPDF＋最新のPDF）")
    a = ap.parse_args()

    data = load_csv()
    if not data and not a.pdf:
        a.backfill = True   # reins.csv がまだ無いときは、過去分から作る
    if a.backfill:
        # 各年12月のPDF（2009〜去年）＋公表済みのいちばん新しい月のPDF
        jobs, done = [], set()
        today = date.today()
        for y in range(2009, today.year):
            f = download(f"{y}-12")
            if f:
                jobs.append((f"{y}-12", f[0], f[1])); done.add(f"{y}-12")
        y, m = today.year, today.month
        for _ in range(12):
            y, m = (y - 1, 12) if m == 1 else (y, m - 1)
            ym = f"{y}-{m:02d}"
            if ym in done:
                break
            f = download(ym)
            if f:
                jobs.append((ym, f[0], f[1])); break
        jobs.sort(key=lambda j: j[0])
    elif a.pdf:
        jobs = [(a.ym or "", a.pdf, os.path.basename(a.pdf))]
    else:
        ym = next_month(max(k[0] for k in data))
        today = date.today().strftime("%Y-%m")
        if ym >= today:
            print(f"{ym} は月が終わっていないので何もしない"); return
        f = download(ym)
        jobs = [(ym, f[0], f[1])] if f else []
        if not jobs:
            print(f"{ym} のデータ編はまだ公表されていない"); return

    for ym, path, src in jobs:
        parsed = parse(pdf_to_text(path))
        if not parsed:
            sys.exit(f"{src}：表が見つかりません（PDFの形が変わった可能性）")
        months = sorted({k[0] for k in parsed})
        if ym and months[-1] != ym and not a.backfill:
            sys.exit(f"{src}：最新月が {months[-1]} で、想定の {ym} と違います")
        for need in ("首都圏", "東京都", "都心3区", "城南地区"):
            if not any(k[1] == need and k[0] == months[-1] for k in parsed):
                sys.exit(f"{src}：{need} の表が見つかりません")
        added, diffs = merge(data, parsed, src, a.allow_revise)
        print(f"{src}: {months[0]}〜{months[-1]} {len(parsed)}件を読んだ。新規 {added}件、CSVと違う値 {len(diffs)}件")
        for d in diffs[:20]:
            print("  違い:", d)
        if diffs and not a.allow_revise:
            sys.exit("CSVにある値とPDFが違うので止めた（確かめてから --allow-revise で上書き）")
    if not a.dry_run:
        save_csv(data)
        print("書き込んだ:", CSV_PATH)


if __name__ == "__main__":
    main()
