"""증시 지표를 받아서 data.json으로 저장. GitHub Actions가 매일 실행하고, index.html이 이 파일을 읽어서 보여줌.
저점 판정 기준은 08-시장저점-폰알림/alert.py · market-briefing 스킬과 같음 (바꾸면 셋 다 같이).

사용법:
  python fetch.py         # data.json 새로 쓰기
  python fetch.py --test  # 계산·판정 로직 점검만
"""
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

# (화면 묶음, 이름, 야후 티커, 단위) — 단위 "%p"는 금리라서 변화를 %가 아니라 차이(%p)로 보여줌
TICKERS = [
    ("미국", "S&P500", "^GSPC", "pt"),
    ("미국", "나스닥", "^IXIC", "pt"),
    ("미국", "미국 10년물 금리", "^TNX", "%p"),
    ("한국", "코스피", "^KS11", "pt"),
    ("한국", "코스닥", "^KQ11", "pt"),
    ("한국", "원/달러 환율", "KRW=X", "원"),
    ("기타", "금", "GC=F", "$"),
    ("기타", "비트코인", "BTC-USD", "$"),
]

# 지표별 (신호 조건, 강한 신호 조건) — alert.py RULES와 같음
RULES = {
    "VIX": (lambda v: v >= 36, lambda v: v >= 60),
    "이격도": (lambda v: v <= -8, lambda v: v <= -24),
    "RSI": (lambda v: v <= 30, lambda v: v < 22),
}


def judge(name, value):
    blue, red = RULES[name]
    return "strong" if red(value) else "signal" if blue(value) else "calm"


def quote(close, unit):
    """종가 줄 하나 → 오늘 값·전일 대비 변화."""
    last, prev = float(close.iloc[-1]), float(close.iloc[-2])
    chg = last - prev if unit == "%p" else (last / prev - 1) * 100
    return {"value": last, "chg": chg, "date": close.index[-1].strftime("%Y-%m-%d")}


def low_signals(spx, vix):
    # 200일선 이격도 = (종가 ÷ 200일 평균 − 1) × 100
    gap = (spx.iloc[-1] / spx.rolling(200).mean().iloc[-1] - 1) * 100
    # RSI(14) Wilder 방식 — alert.py와 같은 계산
    d = spx.diff()
    up = d.clip(lower=0).ewm(alpha=1 / 14, adjust=False).mean()
    down = (-d.clip(upper=0)).ewm(alpha=1 / 14, adjust=False).mean()
    rsi = 100 - 100 / (1 + up.iloc[-1] / down.iloc[-1])
    vals = {"VIX": float(vix.iloc[-1]), "이격도": float(gap), "RSI": float(rsi)}
    return {k: {"value": v, "state": judge(k, v)} for k, v in vals.items()}


def fetch():
    import yfinance as yf

    syms = [t[2] for t in TICKERS] + ["^VIX"]
    # 한 번에 받기. 비트코인은 주말에도 거래돼서 날짜가 안 맞는 칸이 비니까, 종목별로 dropna
    df = yf.download(syms, period="2y", progress=False, auto_adjust=False)["Close"]
    quotes = []
    for group, name, sym, unit in TICKERS:
        close = df[sym].dropna()
        if len(close) < 2:  # 하나 실패해도 나머지는 보여주기
            print(f"⚠️ {name}({sym}) 데이터 없음")
            continue
        quotes.append({"group": group, "name": name, "unit": unit, **quote(close, unit)})
    return {
        "updated": datetime.now(timezone(timedelta(hours=9))).strftime("%Y-%m-%d %H:%M"),
        "low": low_signals(df["^GSPC"].dropna(), df["^VIX"].dropna()),
        "quotes": quotes,
    }


def selftest():
    import pandas as pd

    assert judge("VIX", 20) == "calm" and judge("VIX", 36) == "signal" and judge("VIX", 60) == "strong"
    assert judge("이격도", -8) == "signal" and judge("이격도", -30) == "strong"
    assert judge("RSI", 22) == "signal" and judge("RSI", 21.9) == "strong"
    s = pd.Series([100.0, 110.0], index=pd.to_datetime(["2026-01-01", "2026-01-02"]))
    assert abs(quote(s, "pt")["chg"] - 10) < 1e-9  # 지수는 % 변화
    assert abs(quote(s, "%p")["chg"] - 10) < 1e-9  # 금리는 차이 (100→110 = +10%p)
    s2 = pd.Series([4.0, 4.1], index=s.index)
    assert abs(quote(s2, "%p")["chg"] - 0.1) < 1e-9 and abs(quote(s2, "pt")["chg"] - 2.5) < 1e-9
    # 꾸준히 오르기만 하면 RSI 100, 200일선 위
    up = pd.Series(range(1, 260), dtype=float)
    lo = low_signals(up, pd.Series([15.0]))
    assert lo["RSI"]["value"] > 99 and lo["이격도"]["value"] > 0 and lo["VIX"]["state"] == "calm"
    print("selftest OK")


if __name__ == "__main__":
    if "--test" in sys.argv:
        selftest()
        sys.exit()
    data = fetch()
    if len(data["quotes"]) < len(TICKERS) // 2:
        sys.exit("데이터를 절반도 못 받음 — 기존 data.json 유지")  # 야후 막힘 등. 빈 화면 방지
    out = Path(__file__).with_name("data.json")
    out.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"저장 완료: {out.name} ({data['updated']}, {len(data['quotes'])}개)")
