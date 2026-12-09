"""국내 공모주 청약 일정을 받아서 ipo.json으로 저장. index.html 공모주 탭이 이 파일을 읽음.

구조 (나중에 38 → DART로 바꿀 때 [가져오기]만 갈아끼우면 되게 나눔)
  [가져오기] 38커뮤니케이션 페이지 → 공모주별 원재료(dict)
  [정리·계산] 원재료 → 청약 상태·D-day·최소 청약금 → ipo.json

출처: 38커뮤니케이션 (http://www.38.co.kr). https는 사이트 보안설정이 오래돼서 접속이 막힘.
법적고지가 허락 없는 재배포를 막음 → 혼자 볼 때만 이 출처 사용, 같이 보게 되면 DART로 교체.

폰 알림 (ntfy, 08 폰알림과 같은 채널) — 기관경쟁률 ALERT_RATIO(500:1) 넘는 공모주에 대해 두 번:
  1) 새로 넘었을 때 한 번 ('새로'는 지금 사이트에 올라가 있는 ipo.json = 직전 값과 비교)
  2) 청약 첫날 오전 11시에 한 번 더 (청약할 수 있는 시간. ipo-alert.yml이 --today-alert로 따로 실행)

사용법:
  python fetch_ipo.py                # ipo.json 새로 쓰기 (+ NTFY_TOPIC 있으면 '새로 넘음' 알림)
  python fetch_ipo.py --today-alert  # 사이트의 ipo.json을 읽어서 '오늘 청약 시작' 알림만 (파일·배포 X)
  python fetch_ipo.py --test         # 계산 로직 점검만
"""
import base64
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path

KST = timezone(timedelta(hours=9))
BASE = "http://www.38.co.kr"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36"

MIN_SHARES = 10  # DART에서 최소 주수를 못 찾았을 때만 쓰는 추정값 (실제는 증권사마다 10/20/50/100주 등)
DEPOSIT = 0.5  # 청약 증거금률 50%
KEEP_PAST_DAYS = 7  # 청약 끝나고 일주일까지는 '최근 마감'으로 보여줌
ALERT_RATIO = 500  # 기관경쟁률이 이 값보다 높으면 폰 알림 (11-18: 800 → 500)
SITE = "https://h2h2h2h2h2h2h2h2.github.io/money-at-a-glance"  # 11-30 Netlify → GitHub Pages


# ───────────── [가져오기] 38커뮤니케이션 ─────────────

class Tables(HTMLParser):
    """HTML 안의 '가장 안쪽' 표들만 모음. 칸 하나 = [글자, 첫 링크]
    (38 페이지는 표 안에 표가 겹겹이 있어서, 진짜 데이터 표는 제일 안쪽에 있음)"""

    def __init__(self):
        super().__init__()
        self.stack, self.tables = [], []

    def cell(self):
        if self.stack and self.stack[-1]["rows"] and self.stack[-1]["rows"][-1]:
            return self.stack[-1]["rows"][-1][-1]

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "table":
            if self.stack:
                self.stack[-1]["inner"] = True
            self.stack.append({"attrs": a, "rows": [], "inner": False})
        elif not self.stack:
            return
        elif tag == "tr":
            self.stack[-1]["rows"].append([])
        elif tag in ("td", "th") and self.stack[-1]["rows"]:
            self.stack[-1]["rows"][-1].append(["", None])
        elif tag == "a" and self.cell() is not None and not self.cell()[1]:
            self.cell()[1] = a.get("href")

    def handle_data(self, data):
        c = self.cell()
        if c is not None:
            c[0] += data

    def handle_endtag(self, tag):
        if tag == "table" and self.stack:
            tb = self.stack.pop()
            if not tb["inner"]:
                tb["rows"] = [[(" ".join(t.split()), h) for t, h in r] for r in tb["rows"]]
                tb["rows"] = [r for r in tb["rows"] if any(t for t, _ in r)]
                self.tables.append(tb)


def tables(html):
    p = Tables()
    p.feed(html)
    return p.tables


def table_by_summary(html, summary):
    for tb in tables(html):
        if tb["attrs"].get("summary") == summary:
            return tb["rows"]
    raise ValueError(f"'{summary}' 표를 못 찾음 (38 페이지 구조가 바뀌었을 수 있음)")


def no_of(href):
    """링크 '/html/fund/?o=v&no=2361' → '2361' (두 표를 이어붙이는 열쇠)"""
    m = re.search(r"no=(\d+)", href or "")
    return m.group(1) if m else None


def parse_schedule(html):
    """공모청약일정 표 → [{no, name, period, fixed, band, retail_ratio, brokers}]"""
    out = []
    for r in table_by_summary(html, "공모주 청약일정")[1:]:  # 첫 줄은 제목
        if len(r) < 6 or not no_of(r[0][1]):
            continue
        t = [x for x, _ in r]
        out.append({"no": no_of(r[0][1]), "name": t[0], "period": t[1], "fixed": t[2],
                    "band": t[3], "retail_ratio": t[4], "brokers": t[5]})
    return out


def parse_forecast(html):
    """수요예측결과 표 → {no: {forecast_date, fixed, inst_ratio, lockup}}"""
    out = {}
    for r in table_by_summary(html, "수요예측결과")[1:]:
        if len(r) < 8 or not no_of(r[0][1]):
            continue
        t = [x for x, _ in r]
        out[no_of(r[0][1])] = {"forecast_date": t[1], "fixed": t[3], "inst_ratio": t[5], "lockup": t[6]}
    return out


def parse_detail(html):
    """상세 페이지 → {market, industry, listing}. '이름 | 값' 칸이 나란히 있는 표에서 찾음"""
    want = {"시장구분": "market", "업종": "industry", "신규상장일": "listing"}
    out = {}
    for tb in tables(html):
        for r in tb["rows"]:
            t = [x for x, _ in r]
            for i, key in enumerate(t[:-1]):
                if key in want and want[key] not in out:
                    out[want[key]] = t[i + 1]
    return out


def get(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read().decode("cp949", "replace")  # 38은 옛날 한글 방식(EUC-KR)


def fetch_38(today):
    rows = parse_schedule(get(f"{BASE}/html/fund/index.htm?o=k"))
    forecast = parse_forecast(get(f"{BASE}/html/fund/index.htm?o=r1"))
    raw = []
    for r in rows:
        f = forecast.get(r["no"], {})
        r.update(f, fixed=f.get("fixed") or r["fixed"])  # 확정공모가는 수요예측 결과 쪽이 더 빨리 올라옴
        _, end = parse_period(r["period"], today.year)
        if not end or end < today - timedelta(days=KEEP_PAST_DAYS):
            continue  # 오래된 건 상세 페이지 안 받음 (사이트 부담 줄이기)
        try:
            time.sleep(0.5)  # 사이트에 부담 안 주게 천천히
            r.update(parse_detail(get(f"{BASE}/html/fund/?o=v&no={r['no']}")))
        except Exception as e:
            print(f"⚠️ {r['name']} 상세 페이지 실패: {e}")
        r["url"] = f"{BASE}/html/fund/?o=v&no={r['no']}"
        raw.append(r)
    return raw


# ───────────── [가져오기] DART 최소 청약 주수 (12-09 추가) ─────────────
# 38에는 최소 청약 주수가 없어서, 금감원 전자공시(DART) 투자설명서의 '청약단위' 표에서 읽음.
# 예) "[신영증권㈜의 청약주식별 청약단위] 청약주식수 청약단위 50주 이상 ~ 100주 이하 10주 ..." → 신영증권 최소 50주
# API 키 없이 공시 검색 화면을 그대로 씀. 실패하면 10주 추정으로 돌아감 (사이트는 계속 업데이트)

DART = "https://dart.fss.or.kr"
UNIT_RE = re.compile(r"[【\[]\s*([^【】\[\]]{2,60}?)\s*[】\]]\s*청약\s*주식\s*수\s*청약\s*단위\s*([\d,]+)\s*주\s*이상")
ALIAS = {"비엔케이": "BNK", "엔에이치": "NH", "케이비": "KB", "아이비케이": "IBK", "디비": "DB",
         "에스케이": "SK", "아이엠": "IM", "유비에스": "UBS"}


def strip_tags(h):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", h).replace("&nbsp;", " ")).strip()


def broker_key(b):
    """'비엔케이투자증권㈜' → 'BNK', '한국투자증권' → '한국' (38과 DART의 증권사 이름 맞추기)"""
    k = re.sub(r"\s|㈜|\(주\)|주식회사", "", b or "")
    k = re.sub(r"(투자증권|증권)$", "", k)
    for ko, en in ALIAS.items():
        k = k.replace(ko, en)
    return k.upper()


def corp_key(n):
    """회사 이름 맞추기. 스팩: DART '우리투자제1호기업인수목적' = 38 '우리투자스팩1호'"""
    k = re.sub(r"\s|㈜|\(주\)|주식회사|\(구[^)]*\)", "", n or "")  # '범한메카텍(구.두산메카텍)' → '범한메카텍'
    for ko, en in ALIAS.items():  # DART '비엔케이제4호...' = 38 'BNK스팩4호'
        k = k.replace(ko, en)
    return re.sub(r"제?(\d+)호기업인수목적(회사)?", r"스팩\1호", k)


def parse_units(text):
    """투자설명서 글자 → {증권사: 최소 주수}. 표 제목에 증권사 이름이 없으면 키는 ''"""
    out = {}
    for label, n in UNIT_RE.findall(text):
        b = re.search(r"[가-힣A-Za-z]+증권", re.sub(r"㈜|\(주\)|주식회사", "", label))
        out.setdefault(b.group() if b else "", int(n.replace(",", "")))
    return out


def parse_dart_list(html):
    """공시 검색 결과 → [(회사명, 접수번호)] (최신순)"""
    out = []
    for tr in html.split("<tr")[1:]:
        m = re.search(r"rcpNo=(\d+)", tr)
        n = re.match(r"\d+\s+\S\s+(.+?)\s+(?:\[[^\]]*\]\s*)*(?:투자설명서|증권신고서)", strip_tags("<tr" + tr))
        if m and n:
            out.append((n.group(1), m.group(1)))
    return out


def dart_get(url, data=None):
    h = {"User-Agent": UA, "X-Requested-With": "XMLHttpRequest"}
    if data:
        h["Content-Type"] = "application/x-www-form-urlencoded; charset=UTF-8"
    with urllib.request.urlopen(urllib.request.Request(url, data=data, headers=h), timeout=30) as r:
        return r.read().decode("utf-8", "replace")


def dart_search(report, start, end):
    out = []
    for page in range(1, 4):  # 한 페이지 100건, 채권 투자설명서도 섞여 있어서 최대 3페이지
        body = urllib.parse.urlencode({"currentPage": page, "maxResults": 100, "maxLinks": 10, "sort": "date",
                                       "series": "desc", "option": "report", "textCrpNm": "", "reportName": report,
                                       "startDate": start, "endDate": end}).encode()
        rows = parse_dart_list(dart_get(f"{DART}/dsab007/detailSearch.ax", body))
        out += rows
        if len(rows) < 100:
            break
        time.sleep(0.3)
    return out


def dart_units(rcp):
    """공시 1개의 'I. 모집 또는 매출에 관한 일반사항' 부분만 읽어서 청약단위 표 찾기"""
    m = dart_get(f"{DART}/dsaf001/main.do?rcpNo={rcp}")
    dcm = re.search(r"node\d+\['dcmNo'\]\s*=\s*\"(\d+)\"", m).group(1)
    nodes = [(t, int(e)) for t, e in re.findall(
        r"node\d+\['text'\]\s*=\s*\"([^\"]*)\";[\s\S]*?node\d+\['eleId'\]\s*=\s*\"(\d+)\"", m)]
    s = next(e for t, e in nodes if re.match(r"I\.\s*모집 또는 매출에 관한 일반사항", t))
    e = next((e for t, e in nodes if re.match(r"II\.\s*증권의 주요 권리", t)), s + 6)
    out = {}
    for i in range(s, e):
        time.sleep(0.3)
        t = strip_tags(dart_get(f"{DART}/report/viewer.do?rcpNo={rcp}&dcmNo={dcm}&eleId={i}&offset=0&length=0&dtd=dart4.xsd"))
        for k, v in parse_units(t).items():
            out.setdefault(k, v)
    return out


def fetch_dart_units(raw, today):
    """→ {38 회사명: {증권사: 최소 주수}}. 투자설명서(청약 직전) 우선, 없으면 증권신고서(수요예측 전)"""
    start, end = (today - timedelta(days=60)).strftime("%Y%m%d"), today.strftime("%Y%m%d")
    latest = {}
    for report in ("투자설명서", "증권신고서(지분증권)"):
        try:
            for corp, rcp in dart_search(report, start, end):
                latest.setdefault(corp_key(corp), rcp)  # 최신순이라 처음 나온 게 최신(정정본)
        except Exception as e:
            print(f"⚠️ DART {report} 검색 실패: {e}")
    out = {}
    for r in raw:
        rcp = latest.get(corp_key(r["name"]))
        if not rcp:
            print(f"ℹ️ {r['name']}: DART 공시 못 찾음 → 10주 추정")
            continue
        try:
            out[r["name"]] = dart_units(rcp)
            print(f"DART {r['name']} {rcp}: {out[r['name']]}")
        except Exception as e:
            print(f"⚠️ {r['name']} DART 청약단위 실패: {e}")
    return out


def min_by_broker(brokers, units, price):
    """증권사별 최소 주수·최소 청약금 (DART에서 찾은 것만)"""
    units = dict(units or {})
    if "" in units and len(brokers) == 1:  # 표 제목에 증권사 이름이 없어도 단독 주관이면 그 증권사 것
        units.setdefault(brokers[0], units[""])
    known = {broker_key(k): v for k, v in units.items() if k}
    return [{"broker": b, "shares": known[broker_key(b)],
             "amount": int(price * known[broker_key(b)] * DEPOSIT) if price else None}
            for b in brokers if broker_key(b) in known]


# ───────────── [정리·계산] ─────────────

def num(s):
    """'19,000' → 19000. 숫자 없으면 None"""
    m = re.search(r"\d[\d,]*(?:\.\d+)?", s or "")
    if not m:
        return None
    v = float(m.group().replace(",", ""))
    return int(v) if v.is_integer() else v


def parse_period(s, this_year):
    """'2026.11.27~11.30' → (시작일, 종료일). 끝 날짜엔 연도가 없어서, 12월→1월 넘어가면 다음 해로"""
    m = re.match(r"(\d{4})\.(\d{1,2})\.(\d{1,2})\s*~\s*(?:(\d{4})\.)?(\d{1,2})\.(\d{1,2})", s or "")
    if not m:
        return None, None
    y, mo, d, y2, mo2, d2 = m.groups()
    start = date(int(y), int(mo), int(d))
    end = date(int(y2 or y), int(mo2), int(d2))
    if end < start:
        end = date(end.year + 1, end.month, end.day)
    return start, end


def ratio(s):
    """'173.42:1' 이나 '187.10' → 173.42. 없으면 None (38은 ':1'을 붙일 때도 있고 안 붙일 때도 있음)"""
    v = num((s or "").split(":")[0])
    return float(v) if v else None


def build(raw, today, units=None):
    items = []
    for r in raw:
        start, end = parse_period(r.get("period"), today.year)
        if not start:
            continue
        band = [num(x) for x in (r.get("band") or "").split("~")]
        band_low, band_high = (band + [None, None])[:2]
        fixed = num(r.get("fixed"))
        # 최소 청약금 = 공모가 × 최소 주수 × 50%. 확정 전엔 희망가 맨 위 값으로 계산
        # 최소 주수는 DART 청약단위 표(증권사별). 못 찾으면 10주로 추정하고 min_source='추정'
        price, basis = (fixed, "확정") if fixed else (band_high, "희망가 상단")
        brokers = [b.strip() for b in (r.get("brokers") or "").split(",") if b.strip()]
        by_broker = min_by_broker(brokers, (units or {}).get(r["name"]), price) if price else []
        min_amount = min(x["amount"] for x in by_broker) if by_broker else int(price * MIN_SHARES * DEPOSIT) if price else None
        status = "청약중" if start <= today <= end else "청약예정" if today < start else "청약마감"
        lockup = r.get("lockup")
        listing = r.get("listing") or ""
        items.append({
            "name": r["name"],
            "spac": "스팩" in r["name"],
            "market": r.get("market"),
            "industry": r.get("industry"),
            "start": start.isoformat(), "end": end.isoformat(),
            "status": status,
            # 청약예정은 시작까지, 청약중·마감은 마감일까지 남은 날 (마감은 음수)
            "dday": (start - today).days if status == "청약예정" else (end - today).days,
            "band_low": band_low, "band_high": band_high, "fixed": fixed,
            "inst_ratio": ratio(r.get("inst_ratio")),
            "lockup": lockup if lockup not in ("", "-", None) else None,
            "retail_ratio": ratio(r.get("retail_ratio")),
            "brokers": brokers,
            "min_amount": min_amount,  # 가장 싼 증권사 기준
            "min_basis": basis if price else None,
            "min_source": ("DART" if by_broker else "추정") if price else None,
            "min_by_broker": by_broker,
            "listing": listing.replace(".", "-") if re.match(r"\d{4}\.\d{2}\.\d{2}$", listing) else None,
            "url": r.get("url"),
        })
    # 청약중 → 청약예정(빠른 순) → 최근 마감(최근 순)
    rank = {"청약중": 0, "청약예정": 1, "청약마감": 2}
    items.sort(key=lambda x: (rank[x["status"]], -x["dday"] if x["status"] == "청약마감" else x["start"]))
    return items


# ───────────── [폰 알림] ─────────────

def hot(items):
    """청약 예정·청약 중이면서 기관경쟁률이 기준보다 높은 것들"""
    return [x for x in items if x["status"] in ("청약예정", "청약중") and (x["inst_ratio"] or 0) > ALERT_RATIO]


def new_hot(items, prev_items):
    """이번에 새로 기준을 넘은 것만 (직전 값에서 이미 넘었던 종목은 빼서 같은 알림 반복 방지)"""
    seen = {(x["name"], x["start"]) for x in hot(prev_items)}
    return [x for x in hot(items) if (x["name"], x["start"]) not in seen]


def alert_text(x):
    md = lambda d: f"{int(d[5:7])}/{int(d[8:10])}"
    price = f"{x['fixed']:,}원" if x["fixed"] else f"희망 {x['band_low']:,}~{x['band_high']:,}원"
    lines = [
        f"{x['name']} {x['inst_ratio']:,.2f}:1" + (f" (확약 {x['lockup']})" if x["lockup"] else ""),
        f"청약 {md(x['start'])}~{md(x['end'])} · {', '.join(x['brokers'])}",
        f"공모가 {price}",
    ]
    if x.get("min_by_broker"):
        lines.append("최소 " + " / ".join(f"{re.sub(r'(투자)?증권$', '', m['broker'])} {m['shares']}주 {m['amount']:,}원"
                                         for m in x["min_by_broker"]))
    elif x["min_amount"]:
        lines.append(f"최소 {x['min_amount']:,}원~ (10주 추정, 증권사 공지 확인)")
    return "\n".join(lines)


def prev_snapshot():
    """직전 값 = 저장소에 저장돼 있는 ipo.json → (공모주 목록, 업데이트 날짜 'YYYY-MM-DD').
    매 실행 끝에 GitHub 저장소에 다시 저장됨(update.yml). 사이트 배포가 막혀도 중복 알림 안 나게
    (11-26: Netlify 배포가 막혔을 때 사이트 쪽 값이 멈춰서, 같은 알림이 반복될 위험이 있었음)"""
    try:
        j = json.loads(Path(__file__).with_name("ipo.json").read_text(encoding="utf-8"))
        return j["items"], j["updated"][:10]
    except Exception as e:
        print(f"⚠️ 직전 ipo.json 못 읽음: {e}")
        return [], None


def fresh_alerts(items, prev, today):
    """[하루 2번 업데이트 때] 기준을 새로 넘은 것 → [(제목, 내용)]"""
    fresh = new_hot(items, prev)
    if not fresh:
        return []
    body = "\n\n".join(("오늘 청약 중!\n" if x["start"] <= today.isoformat() else "") + alert_text(x)
                       for x in fresh)
    return [(f"공모주 기관경쟁률 {ALERT_RATIO}:1 넘음 ({len(fresh)}개)", body)]


def today_alerts(items, today):
    """[청약 첫날 11시] 오늘 청약을 시작하는 기준 초과 공모주 → [(제목, 내용)]
    11시 실행은 하루 한 번뿐이라 중복 걱정 없음"""
    lst = [x for x in hot(items) if x["start"] == today.isoformat()]
    if not lst:
        return []
    names = ", ".join(x["name"] for x in lst)
    body = "지금 청약할 수 있어요 (보통 오후 4시 마감, 증권사 공지 확인)\n\n" + "\n\n".join(alert_text(x) for x in lst)
    return [(f"오늘 청약 시작: {names}", body)]


def send(topic, title, body):
    req = urllib.request.Request(
        f"https://ntfy.sh/{topic}",
        data=body.encode("utf-8"),
        headers={
            # HTTP 헤더는 한글을 못 받아서, ntfy가 지원하는 RFC2047 방식으로 감쌈 (08 alert.py와 같음)
            "Title": "=?UTF-8?B?" + base64.b64encode(title.encode()).decode() + "?=",
            "Priority": "high",
            "Tags": "moneybag",
            "Click": f"{SITE}/#ipo",  # 알림 누르면 사이트 공모주 탭으로
        },
    )
    urllib.request.urlopen(req, timeout=20).read()


def notify(alerts, none_msg):
    topic = os.environ.get("NTFY_TOPIC")
    if not topic:
        print("NTFY_TOPIC 없음 → 알림 건너뜀")
        return
    if not alerts:
        print(none_msg)
    for title, body in alerts:
        send(topic, title, body)
        print(f"→ 알림 보냄: {title}")


def selftest():
    t = date(2026, 11, 18)
    assert parse_period("2026.11.27~11.30", 2026) == (date(2026, 11, 27), date(2026, 11, 30))
    assert parse_period("2026.12.30~01.02", 2026) == (date(2026, 12, 30), date(2027, 1, 2))  # 해 넘김
    assert parse_period("-", 2026) == (None, None)
    assert ratio("173.42:1") == 173.42 and ratio("187.10") == 187.10 and ratio("") is None and ratio("-") is None
    assert num("19,000") == 19000 and num("-") is None and num("19,000 원") == 19000
    raw = [
        {"name": "가나다", "period": "2026.11.18~11.19", "band": "19,000~23,000", "fixed": "19,000",
         "inst_ratio": "173.42:1", "lockup": "0.57%", "brokers": "유진투자증권,신영증권", "listing": "2026.11.30"},
        {"name": "라마바", "period": "2026.11.23~11.24", "band": "18,000~25,000", "fixed": "-",
         "inst_ratio": "", "lockup": "-", "brokers": "삼성증권", "listing": "-"},
        {"name": "어제끝스팩1호", "period": "2026.11.16~11.17", "band": "2,000~2,000", "fixed": "2,000",
         "brokers": "우리투자증권"},
        {"name": "날짜없음", "period": "-"},
    ]
    a, b, c = build(raw, t)
    assert a["status"] == "청약중" and a["dday"] == 1 and a["min_amount"] == 95_000 and a["min_basis"] == "확정"
    assert a["inst_ratio"] == 173.42 and a["brokers"] == ["유진투자증권", "신영증권"] and a["listing"] == "2026-11-30"
    assert b["status"] == "청약예정" and b["dday"] == 5 and b["min_amount"] == 125_000 and b["min_basis"] == "희망가 상단"
    assert b["inst_ratio"] is None and b["lockup"] is None and b["listing"] is None
    assert c["status"] == "청약마감" and c["spac"] and c["min_amount"] == 10_000
    html = ('<table summary="공모주 청약일정"><tr><td>종목명</td><td>일정</td></tr>'
            '<tr><td><a href="/html/fund/?o=v&no=12">가나다</a></td><td>2026.11.18~11.19</td><td>-</td>'
            '<td>1,000~2,000</td><td></td><td>KB증권</td><td></td></tr></table>')
    assert parse_schedule(html) == [{"no": "12", "name": "가나다", "period": "2026.11.18~11.19", "fixed": "-",
                                     "band": "1,000~2,000", "retail_ratio": "", "brokers": "KB증권"}]
    d = parse_detail("<table><tr><td>시장구분</td><td>코스닥</td><td>종목코드</td><td>1</td></tr>"
                     "<tr><td>업종</td><td>식품 제조업</td></tr></table>")
    assert d == {"market": "코스닥", "industry": "식품 제조업"}
    # 폰 알림: 기준 '초과'만 (딱 기준값은 안 보냄), 마감된 건 제외, 직전에 이미 넘었던 건 다시 안 보냄
    hi = dict(b, inst_ratio=1023.5, lockup="12.3%")
    eq = dict(b, name="딱기준", inst_ratio=float(ALERT_RATIO))
    done = dict(c, inst_ratio=1500.0)
    assert [x["name"] for x in hot([a, hi, eq, done])] == ["라마바"]
    assert new_hot([hi], []) == [hi] and new_hot([hi], [hi]) == []
    assert new_hot([hi], [b]) == [hi]  # 직전엔 경쟁률 없었음 → 새로 넘은 것
    assert alert_text(hi).startswith("라마바 1,023.50:1 (확약 12.3%)\n청약 11/23~11/24 · 삼성증권")
    # 알림 계획: 라마바 청약 첫날 = 11/23
    d0, d1 = date(2026, 11, 20), date(2026, 11, 23)
    p = fresh_alerts([hi], [b], d0)  # 11/20 저녁: 새로 넘음 → 1번
    assert len(p) == 1 and p[0][0].startswith("공모주 기관경쟁률") and "청약 중!" not in p[0][1]
    assert fresh_alerts([hi], [hi], d0) == []  # 다음 업데이트: 안 보냄
    # 11시 실행은 사이트의 ipo.json을 읽음 → 상태가 어제 기준 '청약예정'이어도 잡혀야 함
    assert today_alerts([hi], d0) == []  # 청약 첫날이 아님
    p = today_alerts([hi], d1)
    assert len(p) == 1 and p[0][0] == "오늘 청약 시작: 라마바" and "지금 청약할 수 있어요" in p[0][1]
    assert today_alerts([b], d1) == []  # 기준 못 넘으면 안 보냄
    assert "청약 중!" in fresh_alerts([hi], [b], d1)[0][1]  # 첫날에 처음 넘으면 표시
    # DART 최소 청약 주수 (12-09 추가, 실제 투자설명서 문구 형식)
    assert parse_units("[신영증권㈜의 청약주식별 청약단위] 청약주식수 청약단위 50주 이상 ~ 100주 이하 10주") == {"신영증권": 50}
    assert parse_units("【 한국투자증권㈜의 청약주식별 청약단위 】 청약주식수 청약단위 20주 이상 ~ 100주 이하 10주 "
                       "【㈜비엔케이투자증권의 청약주식별 청약단위】 청약주식수 청약단위 50주 이상") == {"한국투자증권": 20, "비엔케이투자증권": 50}
    assert parse_units("[청약주식별 청약단위] 청약주식수 청약단위 100주 이상") == {"": 100}
    assert broker_key("BNK투자증권") == broker_key("비엔케이투자증권") == "BNK"
    assert broker_key("NH투자증권") == "NH" and broker_key("미래에셋증권") == "미래에셋"
    assert corp_key("우리투자제1호기업인수목적") == "우리투자스팩1호"
    assert corp_key("비엔케이제4호기업인수목적") == corp_key("BNK스팩4호")
    assert corp_key("범한메카텍(구.두산메카텍)") == corp_key("범한메카텍")
    lst = parse_dart_list('<table><tr><th>번호</th></tr><tr><td>1</td><td><span>기</span> <a>인터엑스</a></td>'
                          '<td><a href="/dsaf001/main.do?rcpNo=20261208000139">[기재정정] 투자설명서</a></td></tr></table>')
    assert lst == [("인터엑스", "20261208000139")], lst
    ix = dict(raw[0], name="인터엑스", fixed="8,000", brokers="한국투자증권,BNK투자증권")
    sp = dict(raw[2], name="우리투자스팩1호", period="2026.11.18~11.19")
    x1, x2 = build([ix, sp], t, {"인터엑스": {"한국투자증권": 20, "비엔케이투자증권": 50},
                                 "우리투자스팩1호": {"": 100}})
    assert x1["min_amount"] == 80_000 and x1["min_source"] == "DART" and [m["shares"] for m in x1["min_by_broker"]] == [20, 50]
    assert x2["min_amount"] == 100_000 and x2["min_by_broker"][0]["broker"] == "우리투자증권"
    assert "최소 한국 20주 80,000원 / BNK 50주 200,000원" in alert_text(dict(x1, inst_ratio=600.0))
    assert a["min_source"] == "추정" and "10주 추정" in alert_text(dict(a, inst_ratio=600.0))
    print("selftest OK")


if __name__ == "__main__":
    if "--test" in sys.argv:
        selftest()
        sys.exit()
    today = datetime.now(KST).date()
    if "--today-alert" in sys.argv:
        site_items, _ = prev_snapshot()  # 38을 다시 안 긁고, 저장소에 있는 오늘 아침 값 사용
        notify(today_alerts(site_items, today), f"오늘({today}) 청약 시작하는 {ALERT_RATIO}:1 초과 공모주 없음")
        sys.exit()
    raw = fetch_38(today)
    try:
        units = fetch_dart_units(raw, today)
    except Exception as e:  # DART가 막혀도 사이트 업데이트는 계속 (10주 추정으로)
        print(f"⚠️ DART 최소 주수 실패: {e}")
        units = {}
    items = build(raw, today, units)
    if not items:
        sys.exit("공모주를 하나도 못 받음 — 기존 ipo.json 유지")  # 38 막힘·구조 변경 등. 빈 화면 방지
    prev, _ = prev_snapshot()  # 덮어쓰기 전에 직전 값 읽어두기
    out = Path(__file__).with_name("ipo.json")
    data = {"updated": datetime.now(KST).strftime("%Y-%m-%d %H:%M"), "source": "38커뮤니케이션",
            "source_url": f"{BASE}/html/fund/index.htm?o=k", "items": items}
    out.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"저장 완료: {out.name} ({data['updated']}, {len(items)}개)")
    try:
        notify(fresh_alerts(items, prev, today), f"기관경쟁률 {ALERT_RATIO}:1 새로 넘은 공모주 없음")
    except Exception as e:  # 알림이 실패해도 사이트 업데이트는 계속
        print(f"⚠️ 알림 실패: {e}")
