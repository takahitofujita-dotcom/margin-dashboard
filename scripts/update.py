"""信用需給ダッシュボード 更新スクリプト

1. トレーダーズ・ウェブ「信用残の推移」（二市場・一般＋制度）を取得
2. 日経平均の週足終値を取得（yfinance → 失敗時 stooq）
3. data/margin.csv に蓄積し、data/dashboard.json を生成

使い方:
    python scripts/update.py              # 最新1ページ（直近100週）を取得して追記
    python scripts/update.py --pages 13   # 初回：全履歴をバックフィル
    python scripts/update.py --html-dir mock/  # 保存済みHTMLで動作確認（ネット不要）
"""
from __future__ import annotations

import argparse
import io
import json
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import requests
from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
CSV_PATH = DATA / "margin.csv"
JSON_PATH = DATA / "dashboard.json"
JST = timezone(timedelta(hours=9))

TRADERS_URL = "https://www.traders.co.jp/margin_derivatives/margin_transition"
UA = {"User-Agent": "Mozilla/5.0 (personal margin dashboard; weekly fetch)"}
COLS = ["date", "sell_sh", "sell_sh_chg", "sell_amt", "sell_amt_chg",
        "buy_sh", "buy_sh_chg", "buy_amt", "buy_amt_chg", "pl_rate", "ratio"]
DATE_RE = re.compile(r"^\d{4}/\d{1,2}/\d{1,2}$")

BOTTOM_LINE = -20.0   # 底入れ目安
TOP_LINE = -3.0       # 天井警戒の目安


# ---------------------------------------------------------------- 取得
def num(s: str):
    s = s.replace(",", "").replace("+", "").replace("−", "-").replace("▲", "-").strip()
    if s in ("", "-", "—", "－"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def parse_traders(html: str) -> list[dict]:
    """表の見出し構造に依存せず、『日付で始まり11セル以上ある行』を拾う。
    単位：株数=百万株、金額=億円、評価損益率=%、信用倍率=倍"""
    soup = BeautifulSoup(html, "lxml")
    rows = []
    for tr in soup.find_all("tr"):
        cells = [c.get_text(strip=True) for c in tr.find_all(["td", "th"])]
        if len(cells) < 11 or not DATE_RE.match(cells[0]):
            continue
        rec = {"date": datetime.strptime(cells[0], "%Y/%m/%d").strftime("%Y-%m-%d")}
        for k, v in zip(COLS[1:], cells[1:11]):
            rec[k] = num(v)
        rows.append(rec)
    return rows


def validate(rows: list[dict]) -> None:
    """列ずれ（サイトのレイアウト変更）を検知したら止める"""
    if not rows:
        raise RuntimeError("信用残の行が1件も取れませんでした（ページ構造が変わった可能性）")
    for r in rows[:20]:
        if r["buy_amt"] is None or r["sell_amt"] is None:
            raise RuntimeError(f"金額が空です: {r}")
        if not (10_000 < r["buy_amt"] < 300_000):          # 1兆〜30兆円
            raise RuntimeError(f"買い残金額が想定外です（列ずれ？）: {r}")
        if r["pl_rate"] is not None and not (-60 < r["pl_rate"] < 30):
            raise RuntimeError(f"評価損益率が想定外です（列ずれ？）: {r}")
        if r["ratio"] is not None and not (0 < r["ratio"] < 100):
            raise RuntimeError(f"信用倍率が想定外です（列ずれ？）: {r}")


def fetch_traders(pages: int, html_dir: Path | None) -> pd.DataFrame:
    rows = []
    for p in range(1, pages + 1):
        if html_dir:
            f = html_dir / f"page{p}.html"
            if not f.exists():
                break
            html = f.read_text(encoding="utf-8")
        else:
            url = TRADERS_URL if p == 1 else f"{TRADERS_URL}/{p}"
            res = requests.get(url, headers=UA, timeout=30)
            res.raise_for_status()
            res.encoding = res.apparent_encoding or "utf-8"
            html = res.text
            time.sleep(2)  # 先方サーバーへの配慮
        got = parse_traders(html)
        print(f"  page {p}: {len(got)} 行")
        if not got:
            break
        rows += got
    validate(rows)
    return pd.DataFrame(rows, columns=COLS)


def fetch_nikkei_weekly() -> pd.Series:
    """日経平均の週足終値（金曜基準、週の最終営業日の終値）"""
    try:
        import yfinance as yf
        df = yf.download("^N225", period="3y", interval="1d", progress=False, auto_adjust=False)
        close = df["Close"]
        if isinstance(close, pd.DataFrame):
            close = close.iloc[:, 0]
        close = close.dropna()
        if len(close) < 50:
            raise RuntimeError("yfinance data too short")
        src = "yfinance"
    except Exception as e:  # noqa: BLE001
        print(f"  yfinance 失敗 → stooq: {e}")
        res = requests.get("https://stooq.com/q/d/l/?s=^nkx&i=d", headers=UA, timeout=30)
        res.raise_for_status()
        df = pd.read_csv(io.StringIO(res.text), parse_dates=["Date"], index_col="Date")
        close = df["Close"].dropna()
        src = "stooq"
    close.index = pd.to_datetime(close.index).tz_localize(None)
    weekly = close.resample("W-FRI").last().dropna()
    # 取引中の週（金曜の大引け前）は「終値」ではないので外す
    now = datetime.now(JST)
    cutoff = pd.Timestamp(now.date()) - pd.Timedelta(days=0 if now.hour * 60 + now.minute >= 15 * 60 + 45 else 1)
    weekly = weekly[weekly.index <= cutoff]
    print(f"  日経平均 {len(weekly)} 週（{src}）")
    return weekly


# ---------------------------------------------------------------- 集計
def merge_history(new: pd.DataFrame) -> pd.DataFrame:
    if CSV_PATH.exists():
        old = pd.read_csv(CSV_PATH, dtype={"date": str})
        # 新しく取れた値で上書き。ただし新側が空（損益率の公表前など）なら旧値を残す
        both = pd.concat([old, new]).groupby("date", as_index=False).last()
        new_idx = new.set_index("date")
        both = both.set_index("date")
        for d in new_idx.index:
            for c in COLS[1:]:
                v = new_idx.at[d, c]
                if pd.notna(v):
                    both.at[d, c] = v
        df = both.reset_index()
    else:
        df = new.copy()
    return df.sort_values("date").reset_index(drop=True)


def streak(values: list[float]) -> int:
    """末尾から同じ向きの変化が何週続いたか（＋増加／−減少）"""
    n, sign = 0, 0
    for a, b in zip(values[-2::-1], values[::-1]):
        s = (b > a) - (b < a)
        if s == 0 or (sign and s != sign):
            break
        sign, n = s, n + 1
    return n * sign


def build_json(df: pd.DataFrame, nikkei: pd.Series | None) -> dict:
    df = df.copy()
    pl = df.dropna(subset=["pl_rate"]).reset_index(drop=True)
    if len(pl) < 2:
        raise RuntimeError("評価損益率のデータが足りません")
    last, prev = pl.iloc[-1], pl.iloc[-2]
    bal = df.dropna(subset=["buy_amt"]).reset_index(drop=True)
    blast, bprev = bal.iloc[-1], bal.iloc[-2]

    # --- 評価損益率のコメント
    pl_d = last.pl_rate - prev.pl_rate
    badges, pl_notes = [], []
    if last.pl_rate <= BOTTOM_LINE and prev.pl_rate > BOTTOM_LINE:
        earlier = (pl.pl_rate.iloc[:-1] <= BOTTOM_LINE).any()
        badges.append(("再び " if earlier else "") + "-20%割れ")
    elif last.pl_rate <= BOTTOM_LINE:
        n = 0
        for v in pl.pl_rate[::-1]:
            if v > BOTTOM_LINE:
                break
            n += 1
        badges.append(f"-20%以下 {n}週目")
    elif last.pl_rate >= TOP_LINE:
        badges.append(f"{TOP_LINE:.0f}%以上（天井警戒圏）")

    since = pl[pl.date >= (pd.Timestamp(last.date) - pd.DateOffset(years=2)).strftime("%Y-%m-%d")]
    if last.pl_rate <= pl.pl_rate.min():
        pl_notes.append("収録期間で最悪の水準")
    elif last.pl_rate <= since.pl_rate.min():
        pl_notes.append("過去2年で最悪の水準")
    elif last.pl_rate >= since.pl_rate.max():
        pl_notes.append("過去2年で最も良い水準")

    zone = ("底入れ目安圏（-20%以下）" if last.pl_rate <= BOTTOM_LINE
            else "天井警戒圏（-3%以上）" if last.pl_rate >= TOP_LINE
            else "中立圏")

    # --- 買い残・倍率
    buy_d = blast.buy_amt - bprev.buy_amt
    st = streak(bal.buy_amt.tolist())
    buy_note = (f"{abs(st)}週連続で買い残{'増加' if st > 0 else '減少'}" if abs(st) >= 2
                else f"買い残は前週比{'増加' if buy_d > 0 else '減少'}")
    peak_win = bal[bal.date >= (pd.Timestamp(blast.date) - pd.DateOffset(years=1)).strftime("%Y-%m-%d")]
    peak = peak_win.loc[peak_win.buy_amt.idxmax()]

    r_d = blast.ratio - bprev.ratio if pd.notna(blast.ratio) and pd.notna(bprev.ratio) else None
    ratio_note = ("前週比 {:+.2f}倍".format(r_d) + ("（ほぼ横ばい）" if abs(r_d) < 0.05 else "")
                  if r_d is not None else "")

    # --- 総括
    worse, up = pl_d < 0, buy_d > 0
    summary = {
        (True, False): "含み損拡大と信用買い残の減少が同時進行（投げ・整理が進む局面）",
        (True, True): "含み損拡大の中で買い残が増加（ナンピン・しこり増に注意）",
        (False, True): "含み損改善と買い残増加（買い意欲が回復）",
        (False, False): "含み損改善と買い残の整理が同時進行（需給は軽くなる方向）",
    }[(worse, up)]

    # --- 日経平均
    nk_weeks, nk_by_date = [], {}
    if nikkei is not None and len(nikkei):
        chg = nikkei.diff()
        for d, c in nikkei.items():
            nk_by_date[d.strftime("%Y-%m-%d")] = float(c)
        for d in nikkei.index[-8:]:
            nk_weeks.append({"date": d.strftime("%Y-%m-%d"), "close": round(float(nikkei[d]), 2),
                             "chg": round(float(chg[d]), 2),
                             "pct": round(float(chg[d] / (nikkei[d] - chg[d]) * 100), 2)})

    def nk_for(date_str: str):
        d = pd.Timestamp(date_str)
        fri = d + pd.offsets.Week(weekday=4) if d.weekday() != 4 else d
        return nk_by_date.get(fri.strftime("%Y-%m-%d"))

    series = [{
        "d": r.date,
        "pl": None if pd.isna(r.pl_rate) else round(float(r.pl_rate), 2),
        "buy": None if pd.isna(r.buy_amt) else round(float(r.buy_amt), 1),
        "sell": None if pd.isna(r.sell_amt) else round(float(r.sell_amt), 1),
        "ratio": None if pd.isna(r.ratio) else round(float(r.ratio), 2),
        "nk": nk_for(r.date),
    } for r in df.itertuples()]

    return {
        "generated_at": datetime.now(JST).strftime("%Y-%m-%d %H:%M JST"),
        "as_of": last.date,
        "balance_as_of": blast.date,
        "pl": {"value": round(float(last.pl_rate), 2), "prev": round(float(prev.pl_rate), 2),
               "diff": round(float(pl_d), 2), "badges": badges, "notes": pl_notes, "zone": zone},
        "buy": {"value": round(float(blast.buy_amt), 1), "prev": round(float(bprev.buy_amt), 1),
                "diff": round(float(buy_d), 1), "pct": round(float(buy_d / bprev.buy_amt * 100), 2),
                "note": buy_note, "peak": {"d": peak.date, "v": round(float(peak.buy_amt), 1)}},
        "ratio": {"value": None if pd.isna(blast.ratio) else round(float(blast.ratio), 2),
                  "prev": None if pd.isna(bprev.ratio) else round(float(bprev.ratio), 2),
                  "note": ratio_note},
        "nikkei": nk_weeks,
        "summary": summary,
        "series": series,
        "source": "信用残・評価損益率：トレーダーズ・ウェブ（東証・名証二市場、一般＋制度）／日経平均：Yahoo Finance",
    }


# ---------------------------------------------------------------- main
def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--pages", type=int, default=1)
    ap.add_argument("--html-dir", type=Path)
    ap.add_argument("--no-nikkei", action="store_true")
    a = ap.parse_args()

    DATA.mkdir(exist_ok=True)
    print("信用残を取得中…")
    new = fetch_traders(a.pages, a.html_dir)
    df = merge_history(new)
    df.to_csv(CSV_PATH, index=False)
    print(f"  蓄積 {len(df)} 週（{df.date.iloc[0]}〜{df.date.iloc[-1]}）")

    nikkei = None
    if not a.no_nikkei:
        print("日経平均を取得中…")
        try:
            nikkei = fetch_nikkei_weekly()
        except Exception as e:  # noqa: BLE001  日経が取れなくても信用部分は更新する
            print(f"  日経平均の取得に失敗（スキップ）: {e}")

    out = build_json(df, nikkei)
    JSON_PATH.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"dashboard.json 生成：評価損益率 {out['pl']['value']}%（{out['as_of']}）／{out['summary']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
