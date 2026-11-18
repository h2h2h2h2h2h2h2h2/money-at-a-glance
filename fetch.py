"""증시 지표를 받아서 data.json으로 저장. GitHub Actions가 하루 2번 실행하고, index.html이 이 파일을 읽어서 보여줌.
저점 판정 기준은 07-시장저점-지표검증 결과 기준. 이 사이트는 이격도 약한 신호(-8%)를 뺐음 (08 폰알림은 아직 -8%).

사용법:
  python fetch.py         # data.json 새로 쓰기
  python fetch.py --test  # 계산·판정 로직 점검만
"""
import csv
import io
import json
import sys
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

KST = timezone(timedelta(hours=9))
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36"

# (화면 묶음, 이름, 야후 티커, 단위, 한 줄 설명)
# 단위 "%p"는 금리라서 변화를 %가 아니라 차이(%p)로 보여줌
TICKERS = [
    ("미국 지수", "S&P500", "^GSPC", "pt", "미국 대표 500개 기업. 미국 증시의 기준"),
    ("미국 지수", "나스닥", "^IXIC", "pt", "기술주 중심. 애플·엔비디아 같은 회사가 많음"),
    ("미국 지수", "다우", "^DJI", "pt", "미국 대형 우량주 30개"),
    ("미국 지수", "러셀2000", "^RUT", "pt", "미국 중소형주 2000개. 경기에 더 민감함"),
    ("미국 지수", "필라델피아 반도체", "^SOX", "pt", "미국 반도체 회사 30개. 한국 반도체주와 같이 움직이는 편"),
    ("금리", "미국 10년물 금리", "^TNX", "%p", "오르면 주식엔 보통 부담. 대출·채권 금리의 기준"),
    ("달러·환율", "달러인덱스", "DX-Y.NYB", "pt", "주요 통화 대비 달러 힘. 오르면 달러 강세"),
    ("달러·환율", "원/달러 환율", "KRW=X", "원", "1달러가 몇 원인지. 오르면 원화 약세"),
    ("달러·환율", "엔/달러 환율", "JPY=X", "엔", "1달러가 몇 엔인지"),
    ("원자재", "WTI 유가", "CL=F", "$", "미국 원유 1배럴 가격. 물가에 영향"),
    ("원자재", "금", "GC=F", "$", "1온스 가격. 불안할 때 몰리는 안전자산"),
    ("원자재", "구리", "HG=F", "$", "1파운드 가격. 경기 따라 움직여서 '닥터 코퍼'라고 부름"),
    ("세계 증시", "코스피", "^KS11", "pt", "한국 유가증권시장 전체"),
    ("세계 증시", "코스닥", "^KQ11", "pt", "한국 중소·기술주 시장"),
    ("세계 증시", "니케이225", "^N225", "pt", "일본 대표 225개 기업"),
    ("세계 증시", "상하이종합", "000001.SS", "pt", "중국 상하이 시장 전체"),
    ("세계 증시", "유로스톡스50", "^STOXX50E", "pt", "유럽 대표 50개 기업"),
    ("코인", "비트코인", "BTC-USD", "$", "대표 코인. 주말에도 거래됨"),
    ("코인", "이더리움", "ETH-USD", "$", "시가총액 2위 코인. 앱·토큰을 올리는 플랫폼"),
    ("코인", "솔라나", "SOL-USD", "$", "빠르고 수수료 싼 플랫폼 코인"),
]

# FRED(미국 연준 무료 데이터) — 열쇠 없이 CSV로 받음
FRED = [
    ("금리", "미국 2년물 금리", "DGS2", "%p", "기준금리 예상을 빨리 반영하는 금리"),
    ("심리·위험", "하이일드 스프레드", "BAMLH0A0HYM2", "%p", "위험한 회사채에 붙는 추가 이자. 급등하면 시장이 겁먹은 것"),
]

# 지표별 (신호 조건, 강한 신호 조건). 신호 조건 None = 약한 단계 없음
# 07 검증: 이격도 -10%는 1년 승률 77%로 아무 날(80%)보다 낮아서 뺌
RULES = {
    "VIX": (lambda v: v >= 36, lambda v: v >= 60),
    "이격도": (None, lambda v: v <= -24),
    "RSI": (lambda v: v <= 30, lambda v: v < 22),
}

FG_KO = {"extreme fear": "극단적 공포", "fear": "공포", "neutral": "중립", "greed": "탐욕", "extreme greed": "극단적 탐욕"}


def judge(name, value):
    blue, red = RULES[name]
    if red(value):
        return "strong"
    return "signal" if blue and blue(value) else "calm"


def change(last, prev, unit):
    return last - prev if unit in ("%p", "점") else (last / prev - 1) * 100


def quote(close, unit):
    """종가 줄 하나(pandas Series) → 오늘 값·전일 대비 변화."""
    last, prev = float(close.iloc[-1]), float(close.iloc[-2])
    return {"value": last, "chg": change(last, prev, unit), "date": close.index[-1].strftime("%Y-%m-%d")}


def low_signals(spx, vix):
    # 200일선 이격도 = (종가 ÷ 200일 평균 − 1) × 100
    gap = (spx.iloc[-1] / spx.rolling(200).mean().iloc[-1] - 1) * 100
    # RSI(14) Wilder 방식 — 08 alert.py와 같은 계산
    d = spx.diff()
    up = d.clip(lower=0).ewm(alpha=1 / 14, adjust=False).mean()
    down = (-d.clip(upper=0)).ewm(alpha=1 / 14, adjust=False).mean()
    rsi = 100 - 100 / (1 + up.iloc[-1] / down.iloc[-1])
    vals = {"VIX": float(vix.iloc[-1]), "이격도": float(gap), "RSI": float(rsi)}
    return {k: {"value": v, "state": judge(k, v)} for k, v in vals.items()}


def get(url, headers=None, tries=2, timeout=60):
    """인터넷에서 글자 받아오기. 느린 곳이 있어서 한 번 실패하면 한 번 더 해봄"""
    req = urllib.request.Request(url, headers={"User-Agent": UA, **(headers or {})})
    for i in range(tries):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read().decode("utf-8")
        except Exception:
            if i == tries - 1:
                raise


def parse_fred(text, unit):
    """FRED CSV → 마지막 두 값. 휴일은 값이 빈칸이나 '.'이라 건너뜀."""
    rows = [r for r in csv.reader(io.StringIO(text))][1:]
    rows = [(d, float(v)) for d, v in rows if v not in ("", ".")]
    (_, prev), (date, last) = rows[-2], rows[-1]
    return {"value": last, "chg": change(last, prev, unit), "date": date}


def parse_fear_greed(text):
    fg = json.loads(text)["fear_and_greed"]
    score, prev = float(fg["score"]), float(fg["previous_close"])
    return {
        "value": score, "chg": score - prev, "date": fg["timestamp"][:10],
        "note": FG_KO.get(fg["rating"], fg["rating"]),
    }


def extras():
    """야후 말고 다른 곳에서 받는 것들. 하나 실패해도 나머지는 계속."""
    out = []
    # 최근 두 달치만 받음 (전체 기록은 1976년부터라 큼)
    # 11-18 확인: GitHub 서버에서는 FRED 주소가 아예 응답이 없음(시간 초과). 업데이트가 느려지지 않게 15초만 기다리고 포기
    # → 고치려면 FRED 공식 API(무료 열쇠 필요)로 바꾸기
    since = (datetime.now(KST) - timedelta(days=60)).strftime("%Y-%m-%d")
    for group, name, sid, unit, desc in FRED:
        try:
            q = parse_fred(get(f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={sid}&cosd={since}",
                               tries=1, timeout=15), unit)
            out.append({"group": group, "name": name, "unit": unit, "desc": desc, **q})
        except Exception as e:
            print(f"⚠️ {name}(FRED {sid}) 실패: {e}")
    try:
        # CNN은 그냥 부르면 봇이라고 막아서 브라우저처럼 보이게 Referer를 붙임
        text = get("https://production.dataviz.cnn.io/index/fearandgreed/graphdata",
                   {"Referer": "https://edition.cnn.com/", "Origin": "https://edition.cnn.com"})
        out.append({"group": "심리·위험", "name": "CNN 공포탐욕지수", "unit": "점",
                    "desc": "0(극단적 공포)~100(극단적 탐욕). 여러 심리 지표를 합친 점수", **parse_fear_greed(text)})
    except Exception as e:
        print(f"⚠️ 공포탐욕지수 실패: {e}")
    return out


def fetch():
    import yfinance as yf

    syms = [t[2] for t in TICKERS] + ["^VIX", "^IRX"]
    # 한 번에 받기. 비트코인은 주말에도 거래돼서 날짜가 안 맞는 칸이 비니까, 종목별로 dropna
    df = yf.download(syms, period="2y", progress=False, auto_adjust=False)["Close"]
    quotes = []
    for group, name, sym, unit, desc in TICKERS:
        close = df[sym].dropna()
        if len(close) < 2:  # 하나 실패해도 나머지는 보여주기
            print(f"⚠️ {name}({sym}) 데이터 없음")
            continue
        quotes.append({"group": group, "name": name, "unit": unit, "desc": desc, **quote(close, unit)})
    # 장단기 금리차 = 10년물 − 3개월물 (07 검증과 같은 방식). 마이너스(역전)면 침체 예고
    spread = (df["^TNX"] - df["^IRX"]).dropna()
    if len(spread) >= 2:
        q = quote(spread, "%p")
        q["note"] = "역전: 침체 예고" if q["value"] < 0 else "정상"
        quotes.append({"group": "금리", "name": "장단기 금리차 (10년-3개월)", "unit": "%p",
                       "desc": "마이너스(역전)가 되면 보통 1~2년 뒤 경기침체가 옴. 저점이 아니라 미리 알려주는 지표", **q})
    quotes += extras()
    # 화면 묶음 순서 고정
    order = ["미국 지수", "심리·위험", "금리", "달러·환율", "원자재", "세계 증시", "코인"]
    quotes.sort(key=lambda q: order.index(q["group"]))
    return {
        "updated": datetime.now(KST).strftime("%Y-%m-%d %H:%M"),
        "low": low_signals(df["^GSPC"].dropna(), df["^VIX"].dropna()),
        "quotes": quotes,
    }


def selftest(with_pandas=True):
    assert judge("VIX", 20) == "calm" and judge("VIX", 36) == "signal" and judge("VIX", 60) == "strong"
    assert judge("이격도", -8) == "calm" and judge("이격도", -23.9) == "calm" and judge("이격도", -24) == "strong"
    assert judge("RSI", 22) == "signal" and judge("RSI", 21.9) == "strong"
    assert abs(change(4.0, 4.1, "%p") + 0.1) < 1e-9 and abs(change(110, 100, "pt") - 10) < 1e-9
    fred = "observation_date,DGS2\n2026-11-12,4.86\n2026-11-13,4.88\n2026-11-14,\n2026-11-16,4.83\n"
    q = parse_fred(fred, "%p")
    assert q["date"] == "2026-11-16" and abs(q["chg"] + 0.05) < 1e-9  # 빈칸(휴일) 건너뜀
    fg = parse_fear_greed('{"fear_and_greed":{"score":24.7,"rating":"extreme fear",'
                          '"timestamp":"2026-11-18T01:59:47+00:00","previous_close":25.2}}')
    assert fg["note"] == "극단적 공포" and abs(fg["chg"] + 0.5) < 1e-9
    if with_pandas:
        import pandas as pd

        s = pd.Series([100.0, 110.0], index=pd.to_datetime(["2026-01-01", "2026-01-02"]))
        assert abs(quote(s, "pt")["chg"] - 10) < 1e-9 and abs(quote(s, "%p")["chg"] - 10) < 1e-9
        up = pd.Series(range(1, 260), dtype=float)  # 꾸준히 오르기만 하면 RSI 100, 200일선 위
        lo = low_signals(up, pd.Series([15.0]))
        assert lo["RSI"]["value"] > 99 and lo["이격도"]["value"] > 0 and lo["VIX"]["state"] == "calm"
    print("selftest OK")


if __name__ == "__main__":
    if "--test" in sys.argv:
        selftest(with_pandas="--no-pandas" not in sys.argv)
        sys.exit()
    data = fetch()
    if len(data["quotes"]) < len(TICKERS) // 2:
        sys.exit("데이터를 절반도 못 받음 — 기존 data.json 유지")  # 야후 막힘 등. 빈 화면 방지
    out = Path(__file__).with_name("data.json")
    out.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"저장 완료: {out.name} ({data['updated']}, {len(data['quotes'])}개)")
