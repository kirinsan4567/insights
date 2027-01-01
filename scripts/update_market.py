#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
data/market.csv の「ドル円レート」「10年国債金利（長期金利）」列を、
外部の一次データから月末営業日の値で自動更新する。

- ドル円 : FRED DEXJPUS（日次）→ 各月の月末営業日
- 10年国債: 財務省 jgbcme_all.csv（全期間）＋ jgbcme.csv（今年分）→ 月末営業日

既存行は該当2列だけ更新。まだCSVに無い「完了した月」があれば、
年月・ドル円・10年国債だけ入れた行を末尾に追加（他列は空欄＝手で埋める）。
GitHub Actions 上で実行する前提（ネット接続あり）。

あわせて data/manual.csv（手入力の値）を market.csv に反映する。
- 1行＝「年月,項目,値,備考」。項目は market.csv の列名（例：政策金利）。
- 値が空なら値は変えず、備考だけ足す。備考は同じ文がまだ無いときだけ先頭に足す。
- その年月の行が無ければ作る。何度実行しても結果は同じ。
- 外部データの取得に失敗しても、手入力分の反映は行う。
"""

import csv
import io
import sys
from datetime import datetime, timezone

import pandas as pd
import requests

MARKET = "data/market.csv"
FX_URL = "https://fred.stlouisfed.org/graph/fredgraph.csv?id=DEXJPUS"
JGB_ALL = "https://www.mof.go.jp/english/policy/jgbs/reference/interest_rate/historical/jgbcme_all.csv"
JGB_CUR = "https://www.mof.go.jp/english/policy/jgbs/reference/interest_rate/jgbcme.csv"
BOJ_NOTE = "ドル円：日銀17時値（FRED未公表のため暫定）"
MANUAL = "data/manual.csv"
NOTE_SEP = "／"


def month_end_map_from_daily(df, date_col, val_col, ndigits):
    df = df.copy()
    df[date_col] = pd.to_datetime(df[date_col], errors="coerce")
    df[val_col] = pd.to_numeric(df[val_col], errors="coerce")
    df = df.dropna(subset=[date_col, val_col])
    df["_ym"] = df[date_col].dt.to_period("M").astype(str)
    m = df.sort_values(date_col).groupby("_ym").tail(1)
    out = {k: round(float(v), ndigits) for k, v in zip(m["_ym"], m[val_col])}
    # 最新の月は、月末の値まで出そろっているときだけ使う。
    # （FREDは週1回まとめて公表するので、月初には前月末の値がまだ無いことがある。
    #   そのとき月の途中の値で上書きしないようにする。2026年11月にこの問題が起きた）
    last_date = df[date_col].max()
    last_ym = last_date.to_period("M")
    month_end = last_ym.to_timestamp(how="end").normalize()
    if (month_end - last_date.normalize()).days > 4:
        out.pop(str(last_ym), None)
        print(f"  {last_ym} は最終データ日が {last_date.date()} で月末まで出ていないため使わない")
    return out


def fetch_fx():
    r = requests.get(FX_URL, timeout=30)
    r.raise_for_status()
    df = pd.read_csv(io.StringIO(r.content.decode("utf-8")))
    return month_end_map_from_daily(df, df.columns[0], df.columns[1], 2)


def norm_col(c):
    s = str(c).strip().lower()
    for w in ("years", "year", "年", "y"):
        s = s.replace(w, "")
    return s.strip()


def fetch_jgb():
    frames = []
    for u in (JGB_ALL, JGB_CUR):
        try:
            r = requests.get(u, timeout=30)
            r.raise_for_status()
            try:
                text = r.content.decode("utf-8-sig")
            except UnicodeDecodeError:
                text = r.content.decode("shift_jis", errors="replace")
            frames.append(pd.read_csv(io.StringIO(text)))
        except Exception as e:
            print("JGB取得スキップ:", u, e, file=sys.stderr)
    if not frames:
        raise RuntimeError("JGBデータを取得できませんでした")
    df = pd.concat(frames, ignore_index=True)
    date_col = df.columns[0]
    ten = next((c for c in df.columns if norm_col(c) == "10"), None)
    if ten is None and len(df.columns) > 10:
        ten = df.columns[10]
    return month_end_map_from_daily(df, date_col, ten, 3)


def find_col(h, name):
    name = name.strip()
    for j, x in enumerate(h):
        if x.strip() == name:
            return j
    hits = [j for j, x in enumerate(h) if name in x]
    if len(hits) == 1:
        return hits[0]
    raise KeyError(f"manual.csv の項目「{name}」に合う列が1つに決まりません（候補 {len(hits)}件）")


def apply_manual(rows):
    """data/manual.csv の手入力値を rows（market.csv）に反映する。反映したセル数を返す。"""
    try:
        m = list(csv.DictReader(open(MANUAL, newline="", encoding="utf-8-sig")))
    except FileNotFoundError:
        return 0
    h = rows[0]
    i_note = next(j for j, x in enumerate(h) if "備考" in x)
    changed = 0
    for e in m:
        ym = (e.get("年月") or "").strip()
        item = (e.get("項目") or "").strip()
        val = (e.get("値") or "").strip()
        note = (e.get("備考") or "").strip()
        if not ym or not item:
            continue
        col = find_col(h, item)
        row = next((r for r in rows[1:] if r and r[0].strip() == ym), None)
        if row is None:
            row = [""] * len(h)
            row[0] = ym
            rows.append(row)
            body = sorted([r for r in rows[1:] if r and r[0].strip()], key=lambda r: r[0].strip())
            rows[1:] = body
        row.extend([""] * (len(h) - len(row)))
        if val and row[col] != val:
            row[col] = val; changed += 1
        if note and note not in row[i_note]:
            row[i_note] = NOTE_SEP.join(x for x in (note, row[i_note]) if x); changed += 1
    print(f"manual.csv 反映: {changed}セル")
    return changed


def main():
    rows = list(csv.reader(open(MARKET, newline="", encoding="utf-8")))
    h = rows[0]
    apply_manual(rows)

    fetch_error = None
    try:
        fx = fetch_fx()
        jgb = fetch_jgb()
        print(f"取得: ドル円 {len(fx)}件 / 10年国債 {len(jgb)}件")
    except Exception as e:
        fetch_error = e
        fx, jgb = {}, {}
        print("外部データの取得に失敗（手入力分だけ反映する）:", e, file=sys.stderr)
    i_fx = next(j for j, x in enumerate(h) if "ドル円" in x)
    i_jgb = next(j for j, x in enumerate(h) if "10年国債" in x)
    existing = {r[0].strip() for r in rows[1:] if r and r[0].strip()}

    i_note = next(j for j, x in enumerate(h) if "備考" in x)
    changed = 0
    for r in rows[1:]:
        if not r or not r[0].strip():
            continue
        ym = r[0].strip()
        r.extend([""] * (len(h) - len(r)))
        if ym in fx and r[i_fx] != f"{fx[ym]:.2f}":
            r[i_fx] = f"{fx[ym]:.2f}"; changed += 1
        if ym in fx and BOJ_NOTE in r[i_note]:
            # FREDの月末値が入ったので、日銀17時値の暫定の備考を消す
            parts = [x.strip() for x in r[i_note].split(" / ") if BOJ_NOTE not in x]
            r[i_note] = " / ".join(x for x in parts if x); changed += 1
        if ym in jgb and r[i_jgb] != f"{jgb[ym]:.3f}":
            r[i_jgb] = f"{jgb[ym]:.3f}"; changed += 1

    now_ym = datetime.now(timezone.utc).strftime("%Y-%m")
    new_months = sorted((set(fx) & set(jgb)) - existing)
    appended = 0
    for ym in new_months:
        if ym >= now_ym:      # 進行中の月は未確定なので追加しない
            continue
        row = [""] * len(h)
        row[0] = ym
        row[i_fx] = f"{fx[ym]:.2f}"
        row[i_jgb] = f"{jgb[ym]:.3f}"
        rows.append(row)
        appended += 1

    with open(MARKET, "w", newline="", encoding="utf-8") as f:
        csv.writer(f, quoting=csv.QUOTE_MINIMAL, lineterminator="\r\n").writerows(rows)

    print(f"更新セル: {changed} / 追加行: {appended}")
    for r in [x for x in rows[1:] if x and x[0].strip()][-3:]:
        print("  ", r[0].strip(), "ドル円=", r[i_fx], "10年=", r[i_jgb])
    if fetch_error:
        # 失敗で止めると、手入力分のコミットまで行われないので、警告だけ出して続ける
        print(f"::warning::外部データの取得に失敗したため、ドル円・10年国債は更新していません: {fetch_error}")


if __name__ == "__main__":
    main()
