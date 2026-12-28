#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
전비나침반 — 2027 전기차 보조금·충전비 vs 유류비 계산기 (solar-battery-ev-calc) 로컬 검증

실행 (프로젝트 루트 기준):
    python3 tests/verify_app.py
"""
import functools
import io
import json
import math
import os
import re
import socket
import threading
import urllib.request
import xml.etree.ElementTree as ET
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
REPORT_PATH = os.path.join(HERE, "report.json")
URL = "https://koreansumilim.github.io/solar-battery-ev-calc/"
VERIFY_CODE = "mgAqCzNkf-Hafx-MFRhesnmiX5JUXHTx2pTtI01GIb0"
GC_SRC = "//gc.zgo.at/count.js"
GC_DATA = "https://koreansumilim.goatcounter.com/count"
STORAGE_KEY = "ev_compass_v1"
DISCLOSURE = "이 포스팅은 쿠팡 파트너스 활동의 일환으로, 이에 따른 일정액의 수수료를 제공받습니다."
FINDER = "https://koreansumilim.github.io/ai-income-finder/"

BUNDLED_LIBS = "/workspace/.local/chromium-deps/root/usr/lib/x86_64-linux-gnu"
if os.path.isdir(BUNDLED_LIBS):
    cur = os.environ.get("LD_LIBRARY_PATH", "")
    if BUNDLED_LIBS not in cur:
        os.environ["LD_LIBRARY_PATH"] = BUNDLED_LIBS + (":" + cur if cur else "")

from playwright.sync_api import sync_playwright  # noqa: E402

results = []
metrics = {}


def check(cid, name, cond, detail=""):
    ok = bool(cond)
    results.append({"id": cid, "name": name, "ok": ok, "detail": str(detail)[:500]})
    print(f"[{'PASS' if ok else 'FAIL'}] {cid} — {name}" + (f" :: {detail}" if detail else ""))
    return ok


# ============================================================================
# 파이썬 독립 레퍼런스 구현 (페이지 JS 와 같은 정의를 독립적으로 다시 쓴 것)
# ============================================================================
def js_round(x):
    return math.floor(x + 0.5) if x >= 0 else -math.floor(-x + 0.5)


def comma(n):
    neg = n < 0
    s = str(abs(js_round(n)))
    s = re.sub(r"\B(?=(\d{3})+(?!\d))", ",", s)
    return ("-" if neg else "") + s


def won(n):
    return comma(n) + "원"


def ref_subsidy(basis="2027", price=42000000, cap=5800000, local_pct=30, local_manual=0):
    if basis == "2026":
        lo, hi = 53000000, 85000000
    else:
        lo, hi = 50000000, 80000000
    if price < lo:
        rate = 1
    elif price < hi:
        rate = 0.5
    else:
        rate = 0
    national = js_round(cap * rate)
    local = js_round(local_manual) if local_pct == "custom" else js_round(national * local_pct / 100.0)
    total = min(price, national + local)
    return {"rate": rate, "national": national, "local": local, "total": total, "net": max(0, price - total)}


def ref_compute(basis="2027", ev_price=42000000, cap=5800000, local_pct=30, local_manual=0,
                ev_eff=5.5, ev_rate=325.6, ev_maint=0, ice_price=28000000, ice_eff=12.0, ice_fuel=1805.33,
                ice_maint=0, km=15000, years=5):
    sub = ref_subsidy(basis, ev_price, cap, local_pct, local_manual)
    ev_energy = km / ev_eff * ev_rate
    ice_energy = km / ice_eff * ice_fuel
    annual_save = (ice_energy + ice_maint) - (ev_energy + ev_maint)
    gap = sub["net"] - ice_price
    if gap <= 0:
        be = 0
    elif annual_save > 0:
        be = gap / annual_save
    else:
        be = None
    ev_total = lambda y: sub["net"] + (ev_energy + ev_maint) * y
    ice_total = lambda y: ice_price + (ice_energy + ice_maint) * y
    return {"sub": sub, "ev_energy": ev_energy, "ice_energy": ice_energy, "annual_save": annual_save,
            "monthly_save": annual_save / 12.0, "gap": gap, "be": be,
            "net_at": lambda y: ice_total(y) - ev_total(y),
            "ev_total": ev_total, "ice_total": ice_total}


def fmt_be(be):
    if be == 0:
        return "즉시"
    if be is None:
        return "회수 불가"
    return f"{js_round(be * 10) / 10:.1f}년"


# ============================================================================
# 로컬 HTTP 서버 · 트래커
# ============================================================================
class QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


def start_server():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
    httpd = ThreadingHTTPServer(("127.0.0.1", port), functools.partial(QuietHandler, directory=ROOT))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, f"http://127.0.0.1:{port}"


class Tracker:
    def __init__(self, base):
        self.base = base
        self.console_errors, self.page_errors, self.failed_requests = [], [], []
        self.external_requests, self.gc_requests, self.requests = [], [], []

    def attach(self, page, label=""):
        page.on("console", lambda m: self.console_errors.append(f"{label}: {m.text}") if m.type == "error" else None)
        page.on("pageerror", lambda e: self.page_errors.append(f"{label}: {e}"))
        page.on("requestfailed", lambda r: None if ("goatcounter" in r.url or "gc.zgo.at" in r.url)
                else self.failed_requests.append(f"{label}: {r.url}"))

        def on_req(r):
            url = r.url
            self.requests.append(url)
            if "goatcounter" in url or "gc.zgo.at" in url:
                self.gc_requests.append(f"{label}: {url}")
                return
            if not (url.startswith(self.base) or url.startswith("data:") or url.startswith("blob:")):
                self.external_requests.append(f"{label}: {url}")
        page.on("request", on_req)


def txt(pg, sel):
    return pg.inner_text(sel).replace("\n", "").replace(" ", "").strip()


def run():
    httpd, base = start_server()
    tracker = Tracker(base)
    try:
        # ================= 정적 검사 =================
        with io.open(os.path.join(ROOT, "index.html"), encoding="utf-8") as fh:
            html = fh.read()
        with urllib.request.urlopen(base + "/index.html", timeout=10) as r:
            check("http_index", "로컬 index.html HTTP 200", r.status == 200 and len(html) > 30000, len(html))
        check("title", "title: 2027 전기차 보조금·충전비 vs 유류비 계산기 | 전비나침반",
              "<title>2027 전기차 보조금·충전비 vs 유류비 계산기 | 전비나침반 — 손익분기·월 절약액</title>" in html)
        check("meta_desc_kw", "description·keywords에 핵심 키워드(전기차 보조금 계산기·전기차 충전비 계산·전비나침반)",
              all(k in html for k in ["전기차 보조금 계산기", "2027 전기차 보조금", "전기차 충전비 계산", "전비나침반", "km/kWh"]))
        check("canonical", "canonical = 배포 URL (1개)", html.count('rel="canonical"') == 1
              and f'<link rel="canonical" href="{URL}">' in html)
        check("og_url_image", "og:url = 배포 URL · og:image = previews/og.png (1200x630)",
              f'<meta property="og:url" content="{URL}">' in html
              and f'content="{URL}previews/og.png"' in html
              and 'og:image:width" content="1200"' in html and 'og:image:height" content="630"' in html)
        check("og_title_desc", "og:title·og:description·og:site_name·twitter 카드 존재",
              'property="og:title"' in html and 'property="og:description"' in html
              and 'property="og:site_name" content="전비나침반"' in html and 'name="twitter:card"' in html)
        check("google_verify", "google-site-verification 메타 = GSC 실제 값",
              html.count('name="google-site-verification"') == 1 and f'content="{VERIFY_CODE}"' in html)
        check("robots_meta", "robots index,follow · lang=ko",
              '<meta name="robots" content="index, follow">' in html and '<html lang="ko">' in html)
        check("goatcounter_once", "GoatCounter 표준 태그 1회 (koreansumilim) · </body> 직전",
              html.count("data-goatcounter=") == 1
              and f'<script data-goatcounter="{GC_DATA}" async src="{GC_SRC}"></script>\n</body>' in html)
        check("no_placeholders", "placeholder 문구 0건 (광고 자리·TODO·XXXXXX·seoullocallab)",
              all(x not in html for x in ["광고 자리", "TODO", "XXXXXX", "seoullocallab.goatcounter"]))
        html_no_gc = html.replace(f'<script data-goatcounter="{GC_DATA}" async src="{GC_SRC}"></script>', "")
        html_no_gc = html_no_gc.replace(f'<link rel="canonical" href="{URL}">', "")
        check("no_external_resources", "외부 CSS/JS/폰트/이미지 요청 0 (GoatCounter 예외)",
              not re.search(r'<(?:link|script|img)[^>]+(?:href|src)="(?:https?:)?//', html_no_gc)
              and "fonts.googleapis" not in html and "cdn." not in html)
        anchors = set(re.findall(r'<a [^>]*href="(http[^"]*)"[^>]*>', html))
        allowed = {FINDER, "https://ev.or.kr/nportal/buySupprt/initSubsiGuideAction.do",
                   "https://ev.or.kr/", "https://www.korea.kr/briefing/policyBriefingView.do?newsId=156737993",
                   "https://www.yna.co.kr/view/AKR20260831182800530", "https://cyber.kepco.co.kr/",
                   "https://www.opinet.co.kr/", "https://min24.energy.or.kr/"}
        check("external_anchors", "본문 외부 링크는 공식 출처(ev.or.kr·정책브리핑·연합뉴스·한전·오피넷·에너지공단)와 AI 진단기뿐",
              anchors <= allowed and FINDER in anchors
              and "https://ev.or.kr/nportal/buySupprt/initSubsiGuideAction.do" in anchors, sorted(anchors - allowed))
        check("finder_banner", "AI 부수익 진단기 배너: #ai-kit-banner · target=_blank rel=noopener",
              'id="ai-kit-banner"' in html and f'href="{FINDER}" target="_blank" rel="noopener"' in html
              and "AI 부수익" in html and "1분 무료 진단 해보기" in html)
        check("adsense_removed", "AdSense placeholder 슬롯·data-ad-slot 0건", "data-ad-slot" not in html and "adsbygoogle" not in html)
        check("coupang_slots_hidden", "쿠팡 파트너스 중간·하단 슬롯 hidden · 링크 없음",
              'data-aff-slot="coupang-mid"' in html and 'data-aff-slot="coupang-bottom"' in html
              and html.count('data-aff-slot="coupang-') == 2
              and 'aria-label="쿠팡 파트너스 추천 상품" hidden' in html and "link.coupang.com" not in html)
        check("disclosure_kept", "쿠팡 파트너스 대가성 문구 유지(2곳)", html.count(DISCLOSURE) == 2, html.count(DISCLOSURE))
        check("site_config", "SITE_CONFIG: GoatCounter enabled · AI 배너 enabled · 쿠팡 2종 enabled:false",
              "goatcounter: { enabled: true, siteCode: 'koreansumilim' }" in html
              and "coupangMidBanner: { enabled: false, url: '' }" in html
              and "coupangBanner: { enabled: false, url: '' }" in html
              and "aiKitBanner: { enabled: true, url: 'https://koreansumilim.github.io/ai-income-finder/' }" in html)
        check("disclaimer", "면책 문구 유지 — 참고용 모의계산 · 실제 금액과 다를 수 있음",
              "참고용 모의계산입니다." in html and "실제 금액과 다를 수 있어요" in html)
        check("sources", "공식 출처·기준값: 2026 580/530/200만 · 2027 예고 5,000만/8,000만 · 충전 295/325.6/393.1 · 오피넷 1,805.33",
              all(k in html for k in ["580", "530", "200", "5,300만", "5,000만", "8,000만", "295.0", "325.6", "393.1",
                                      "1,805.33", "1,797.93", "2조 1,403억", "43만 대", "기준 확인일 2026-12-29"]))
        check("storage_key", "localStorage 키 ev_compass_v1", f"var KEY = '{STORAGE_KEY}';" in html)
        check("presets", "충전요금 프리셋 5종 · 유종 3종 · 보유기간 4종",
              all(k in html for k in ['data-rate="295"', 'data-rate="325.6"', 'data-rate="348.4"', 'data-rate="393.1"',
                                      'data-rate="80.7"', 'data-fuel="gas"', 'data-fuel="diesel"', 'data-fuel="hybrid"',
                                      'data-years="3"', 'data-years="5"', 'data-years="7"', 'data-years="10"']))
        check("a2hs_markup", "a2hs 슬롯 · a2hs.js 로드 · manifest/apple-touch-link",
              'class="a2hs-slot" data-a2hs data-a2hs-lang="ko"' in html and '<script src="a2hs.js"></script>' in html
              and '<link rel="manifest" href="manifest.webmanifest">' in html
              and '<link rel="apple-touch-icon" href="icons/apple-touch-icon.png">' in html)
        check("a2hs_shared_bytes", "a2hs.js = projects/shared/a2hs.js 와 바이트 동일",
              open(os.path.join(ROOT, "a2hs.js"), "rb").read() == open("/workspace/projects/shared/a2hs.js", "rb").read())
        check("assets_exist", "favicon.svg · icons 3종 · manifest · previews/og.png 존재",
              all(os.path.isfile(os.path.join(ROOT, p)) for p in
                  ["favicon.svg", "icons/icon-192.png", "icons/icon-512.png", "icons/apple-touch-icon.png",
                   "manifest.webmanifest", "previews/og.png"]))
        with urllib.request.urlopen(base + "/manifest.webmanifest", timeout=10) as r:
            mf = json.loads(r.read().decode())
        check("manifest", "manifest: name·short_name 전비나침반 · display standalone · icons 2종 · lang ko",
              "전비나침반" in mf["name"] and mf["short_name"] == "전비나침반" and mf["display"] == "standalone"
              and len(mf["icons"]) == 2 and mf["lang"] == "ko")
        with urllib.request.urlopen(base + "/robots.txt", timeout=10) as r:
            robots = r.read().decode()
        check("robots_txt", "robots.txt: Allow / + Sitemap URL",
              "User-agent: *" in robots and "Allow: /" in robots and f"Sitemap: {URL}sitemap.xml" in robots)
        sitemap = urllib.request.urlopen(base + "/sitemap.xml", timeout=10).read().decode()
        root = ET.fromstring(sitemap)
        ns = {"sm": "http://www.sitemaps.org/schemas/sitemap/0.9"}
        locs = [u.find("sm:loc", ns).text for u in root.findall("sm:url", ns)]
        check("sitemap_xml", "sitemap.xml: URL 1개 = 배포 URL · lastmod 2026-12-29",
              locs == [URL] and "<lastmod>2026-12-29</lastmod>" in sitemap)
        check("nojekyll", ".nojekyll 존재", os.path.isfile(os.path.join(ROOT, ".nojekyll")))

        lds = re.findall(r'<script type="application/ld\+json"[^>]*>(.*?)</script>', html, re.S)
        types, faq_n, ld_ok = [], 0, True
        for raw in lds:
            try:
                obj = json.loads(raw)
            except Exception:
                ld_ok = False
                continue
            types.append(obj.get("@type"))
            if obj.get("@type") == "FAQPage":
                faq_n = len(obj.get("mainEntity", []))
        check("jsonld", "JSON-LD WebApplication + FAQPage 8문항 (파싱 가능)",
              ld_ok and "WebApplication" in types and "FAQPage" in types and faq_n == 8, (types, faq_n))

        # ================= Playwright =================
        with sync_playwright() as p:
            browser = p.chromium.launch()
            ctx = browser.new_context(viewport={"width": 390, "height": 844}, locale="ko-KR", timezone_id="Asia/Seoul",
                                      permissions=["clipboard-read", "clipboard-write"])
            pg = ctx.new_page()
            tracker.attach(pg, "mobile")
            pg.goto(base + "/index.html", wait_until="networkidle")
            pg.wait_for_timeout(200)

            # ---- 기본값 = 파이썬 레퍼런스 교차검증 ----
            r0 = ref_compute()
            check("def_verdict", f"기본 결과: 5년 기준 전기차 383,313원 저렴",
                  "383,313원" in txt(pg, "#verdict") and "더저렴해요" in txt(pg, "#verdict"), txt(pg, "#verdict"))
            check("def_verdict_eq_ref", "기본 verdict = 파이썬 레퍼런스 계산",
                  won(r0["net_at"](5)) == "383,313원" and f"보유5년기준,전기차가{won(r0['net_at'](5))}더저렴해요" == txt(pg, "#verdict"),
                  won(r0["net_at"](5)))
            check("def_monthly", "월 절약액 114,055원 (= 1,368,662.5 ÷ 12 반올림)",
                  txt(pg, "#monthly-save") == won(r0["monthly_save"]) == "114,055원", txt(pg, "#monthly-save"))
            check("def_breakeven", "손익분기 4.7년 (차액 6,460,000 ÷ 연 절약 1,368,662.5)",
                  txt(pg, "#breakeven") == fmt_be(r0["be"]) == "4.7년", txt(pg, "#breakeven"))
            check("def_year_energy", "1년 에너지비 888,000원 (= 15,000 ÷ 5.5 × 325.6)",
                  txt(pg, "#year-energy") == won(r0["ev_energy"]) == "888,000원", txt(pg, "#year-energy"))
            check("def_ten_year", "10년 누적 순이익 7,226,625원",
                  txt(pg, "#ten-year-net") == won(r0["net_at"](10)) == "7,226,625원", txt(pg, "#ten-year-net"))
            check("def_subsidy_readout", "기본 보조금: 국비 5,800,000 · 지자체 1,740,000 · 총 7,540,000 · 실구매 34,460,000",
                  txt(pg, "#national-out") == "5,800,000원" and txt(pg, "#local-out") == "1,740,000원"
                  and txt(pg, "#subsidy-total") == "7,540,000원" and txt(pg, "#ev-net") == "34,460,000원")
            check("def_rate_badge", "2027 예고 기준 4,200만 차량 → 100% 지급 구간",
                  "100%지급구간" in txt(pg, "#rate-badge"), txt(pg, "#rate-badge"))
            check("def_ice_preview", "내연기관 1년 유류비 2,256,663원 · 100km당 15,044원",
                  txt(pg, "#ice-year-preview") == won(r0["ice_energy"]) == "2,256,663원"
                  and txt(pg, "#ice-100km") == "15,044원", (txt(pg, "#ice-year-preview"), txt(pg, "#ice-100km")))
            check("def_bd_totals", "상세 내역 5년: 전기차 38,900,000원 vs 내연기관 39,283,313원",
                  txt(pg, "#bd-ev-total") == won(r0["ev_total"](5)) == "38,900,000원"
                  and txt(pg, "#bd-ice-total") == won(r0["ice_total"](5)) == "39,283,313원",
                  (txt(pg, "#bd-ev-total"), txt(pg, "#bd-ice-total")))

            # ---- 2026 확정 기준과 2027 예고 차이 (5,200만 차량) ----
            pg.fill("#ev-price", "52000000"); pg.wait_for_timeout(100)
            r27 = ref_compute(basis="2027", ev_price=52000000)
            check("rate_2027_half", "2027 예고: 5,200만 차량 → 50% 구간 · 국비 2,900,000 · 지자체 870,000 · 실구매 48,230,000",
                  "50%지급구간" in txt(pg, "#rate-badge") and txt(pg, "#national-out") == won(r27["sub"]["national"]) == "2,900,000원"
                  and txt(pg, "#local-out") == "870,000원" and txt(pg, "#ev-net") == "48,230,000원",
                  (txt(pg, "#rate-badge"), txt(pg, "#national-out"), txt(pg, "#ev-net")))
            pg.click('#basis-toggle button[data-basis="2026"]'); pg.wait_for_timeout(100)
            r26 = ref_compute(basis="2026", ev_price=52000000)
            check("rate_2026_full", "2026 확정: 5,200만 차량 → 100% 구간 · 국비 5,800,000 · 실구매 44,460,000",
                  "100%지급구간" in txt(pg, "#rate-badge") and txt(pg, "#national-out") == won(r26["sub"]["national"]) == "5,800,000원"
                  and txt(pg, "#ev-net") == "44,460,000원", (txt(pg, "#rate-badge"), txt(pg, "#ev-net")))
            pg.fill("#ev-price", "82000000"); pg.wait_for_timeout(100)
            check("rate_2026_half_82m", "2026 확정: 8,200만 차량 → 50% 구간 · 국비 2,900,000",
                  "50%지급구간" in txt(pg, "#rate-badge") and txt(pg, "#national-out") == "2,900,000원")
            pg.click('#basis-toggle button[data-basis="2027"]'); pg.wait_for_timeout(100)
            check("rate_2027_zero_82m", "2027 예고: 8,200만 차량 → 지원 대상 아님(0%) · 국비 0원 · 경고 안내",
                  "지원대상아님" in txt(pg, "#rate-badge") and txt(pg, "#national-out") == "0원"
                  and pg.locator("#result-note").is_visible() and "보조금이 0원" in pg.inner_text("#result-note"),
                  (txt(pg, "#rate-badge"), txt(pg, "#national-out")))

            # 초기화 후 국고보조금 상한/지자체 직접 입력/프리셋
            pg.click("#btn-reset"); pg.wait_for_timeout(100)
            check("reset_defaults", "초기화 → 2027 기준 · 실구매 34,460,000원 복귀",
                  txt(pg, "#ev-net") == "34,460,000원" and txt(pg, "#monthly-save") == "114,055원")
            pg.select_option("#national-tier", "5300000"); pg.wait_for_timeout(100)
            check("tier_small", "국고보조금 상한 소형(530만) → 국비 5,300,000 · 지자체 1,590,000 · 총 6,890,000",
                  txt(pg, "#national-out") == "5,300,000원" and txt(pg, "#local-out") == "1,590,000원"
                  and txt(pg, "#subsidy-total") == "6,890,000원")
            pg.select_option("#national-tier", "custom"); pg.wait_for_timeout(100)
            check("tier_custom_shows", "국고보조금 '직접 입력' → 입력칸 표시",
                  pg.locator("#national-manual-wrap").is_visible())
            pg.fill("#national-manual", "4000000"); pg.wait_for_timeout(100)
            check("tier_custom_value", "국고보조금 직접 4,000,000 → 국비 4,000,000 · 지자체 1,200,000",
                  txt(pg, "#national-out") == "4,000,000원" and txt(pg, "#local-out") == "1,200,000원")
            pg.click('#local-chips .chip[data-pct="custom"]'); pg.wait_for_timeout(100)
            pg.fill("#local-manual", "1000000"); pg.wait_for_timeout(100)
            check("local_custom", "지자체 보조금 직접 1,000,000 → 총 보조금 5,000,000 · 실구매 37,000,000",
                  txt(pg, "#local-out") == "1,000,000원" and txt(pg, "#subsidy-total") == "5,000,000원"
                  and txt(pg, "#ev-net") == "37,000,000원")
            pg.click('#local-chips .chip[data-pct="50"]'); pg.wait_for_timeout(100)
            check("local_50pct", "지자체 50% → 국비 4,000,000의 50% = 2,000,000",
                  txt(pg, "#local-out") == "2,000,000원")

            # ---- 충전단가/유종 프리셋 ----
            pg.click("#btn-reset"); pg.wait_for_timeout(100)
            pg.click('#rate-chips .chip[data-rate="295"]'); pg.wait_for_timeout(100)
            rr = ref_compute(ev_rate=295)
            check("rate_chip_295", "완속 295원/kWh → 1년 충전비 804,545원 · 월 절약 121,010원",
                  pg.input_value("#ev-rate") == "295" and txt(pg, "#year-energy") == won(rr["ev_energy"]) == "804,545원"
                  and txt(pg, "#monthly-save") == won(rr["monthly_save"]) == "121,010원",
                  (txt(pg, "#year-energy"), txt(pg, "#monthly-save")))
            pg.click('#fuel-chips .chip[data-fuel="diesel"]'); pg.wait_for_timeout(100)
            rd = ref_compute(ev_rate=295, ice_eff=15, ice_fuel=1797.93)
            check("fuel_diesel", "디젤: 유가 1,797.93 · 연비 15 → 1년 유류비 1,797,930원",
                  pg.input_value("#ice-fuel") == "1797.93" and pg.input_value("#ice-eff") == "15"
                  and txt(pg, "#ice-year-preview") == won(rd["ice_energy"]) == "1,797,930원", txt(pg, "#ice-year-preview"))
            pg.click('#fuel-chips .chip[data-fuel="hybrid"]'); pg.wait_for_timeout(100)
            rh = ref_compute(ev_rate=295, ice_eff=20, ice_fuel=1805.33)
            check("fuel_hybrid", "하이브리드: 연비 20 · 유가 1,805.33 → 1년 유류비 1,353,998원",
                  pg.input_value("#ice-eff") == "20" and txt(pg, "#ice-year-preview") == won(rh["ice_energy"]) == "1,353,998원"
                  and txt(pg, "#monthly-save") == won(rh["monthly_save"]),
                  (txt(pg, "#ice-year-preview"), txt(pg, "#monthly-save")))
            pg.click('#fuel-chips .chip[data-fuel="gas"]'); pg.wait_for_timeout(100)
            check("fuel_gas", "가솔린 복귀: 연비 12 · 유가 1,805.33",
                  pg.input_value("#ice-eff") == "12" and pg.input_value("#ice-fuel") == "1805.33")

            # ---- 직접 입력: 전비·충전단가·주행거리·가격·유지비 ----
            pg.click("#btn-reset"); pg.wait_for_timeout(100)
            pg.fill("#ev-eff", "6.3"); pg.wait_for_timeout(100)
            re1 = ref_compute(ev_eff=6.3)
            check("eff_input", "전비 6.3(아이오닉6) → 1년 충전비 775,238원",
                  txt(pg, "#year-energy") == won(re1["ev_energy"]) == "775,238원", txt(pg, "#year-energy"))
            pg.fill("#annual-km", "20000"); pg.wait_for_timeout(100)
            re2 = ref_compute(ev_eff=6.3, km=20000)
            check("km_input", "연 20,000km → 월 절약·손익분기 재계산(레퍼런스 일치)",
                  txt(pg, "#monthly-save") == won(re2["monthly_save"]) and txt(pg, "#breakeven") == fmt_be(re2["be"]),
                  (txt(pg, "#monthly-save"), txt(pg, "#breakeven")))
            pg.fill("#ev-maint", "600000"); pg.fill("#ice-maint", "900000"); pg.wait_for_timeout(100)
            re3 = ref_compute(ev_eff=6.3, km=20000, ev_maint=600000, ice_maint=900000)
            check("maint_input", "기타 유지비 EV 60만 / ICE 90만 반영 → 월 절약·손익분기 재계산",
                  txt(pg, "#monthly-save") == won(re3["monthly_save"]) and txt(pg, "#breakeven") == fmt_be(re3["be"]),
                  (txt(pg, "#monthly-save"), txt(pg, "#breakeven")))
            pg.fill("#ev-price", "60000000"); pg.wait_for_timeout(100)
            check("50pct_note", "기본가 6,000만(2027) → 50% 구간 · 안내 문구 '50%만 지급되는 구간'",
                  "50%지급구간" in txt(pg, "#rate-badge")
                  and "50%만 지급되는 구간" in pg.inner_text("#result-note"), pg.inner_text("#result-note"))

            # ---- 보유기간 전환 ----
            pg.click("#btn-reset"); pg.wait_for_timeout(100)
            pg.click('#period-seg button[data-years="3"]'); pg.wait_for_timeout(100)
            r3 = ref_compute(years=3)
            check("period_3y", "보유기간 3년 → 내연기관이 2,354,013원 더 저렴 · 차트 3년 선택 표시",
                  "내연기관이" in txt(pg, "#verdict") and won(-r3["net_at"](3)) == "2,354,013원"
                  and "보유3년기준,내연기관이" + won(-r3["net_at"](3)) + "더저렴해요" == txt(pg, "#verdict")
                  and "3년(선택기간)" in txt(pg, "#chart"), (txt(pg, "#verdict"), txt(pg, "#chart")[:80]))
            check("period_3y_note", "3년 보유 시 손익분기(4.7년)가 기간보다 길다는 안내",
                  pg.locator("#result-note").is_visible() and "손익분기(4.7년)" in pg.inner_text("#result-note"))
            pg.click('#period-seg button[data-years="10"]'); pg.wait_for_timeout(100)
            r10 = ref_compute(years=10)
            check("period_10y", "보유기간 10년 → 전기차 7,226,625원 저렴 · 차트 1/3/5/10년 4행",
                  f"보유10년기준,전기차가{won(r10['net_at'](10))}더저렴해요" == txt(pg, "#verdict")
                  and pg.locator("#chart .chart-row").count() == 4,
                  (txt(pg, "#verdict"), pg.locator("#chart .chart-row").count()))
            pg.click('#period-seg button[data-years="5"]'); pg.wait_for_timeout(100)
            check("period_5y_rows", "보유기간 5년 → 차트 1/3/5년 3행", pg.locator("#chart .chart-row").count() == 3)

            # ---- 손익분기 회수 불가 케이스 ----
            pg.fill("#ev-price", "90000000"); pg.fill("#ice-price", "20000000"); pg.wait_for_timeout(100)
            check("breakeven_impossible", "고가 EV(9,000만, 2027 0%)·저가 ICE → 차액 크고, 손익분기 표시(년) 유지",
                  txt(pg, "#breakeven").endswith("년") and "지원대상아님" in txt(pg, "#rate-badge"),
                  txt(pg, "#breakeven"))
            pg.fill("#ice-eff", "120"); pg.wait_for_timeout(100)  # 연비 120 → 절약액이 커도 차액 회수 오래 걸림
            pg.click("#btn-reset"); pg.wait_for_timeout(100)

            # ---- 복사 ----
            pg.click("#btn-copy"); pg.wait_for_timeout(200)
            clip = pg.evaluate("navigator.clipboard.readText()")
            check("copy_result", "결과 복사: 전비나침반 · 월 절약액 114,055원 · 손익분기 4.7년 · #전비나침반",
                  "🧭 전비나침반" in clip and "월 절약액: 114,055원" in clip and "손익분기: 4.7년" in clip
                  and "보조금 7,540,000원" in clip and "#전비나침반" in clip, clip[:180])
            check("copy_toast", "복사 후 토스트 표시", pg.locator("#toast.show").count() == 1)

            # ---- localStorage 저장/복원 ----
            pg.fill("#ev-price", "45000000"); pg.fill("#ev-eff", "5.0"); pg.wait_for_timeout(100)
            saved = pg.evaluate(f"JSON.parse(localStorage.getItem('{STORAGE_KEY}'))")
            check("storage_saved", "localStorage 저장: evPrice 45000000 · evEff 5 · basis 2027",
                  saved and saved.get("evPrice") == 45000000 and saved.get("evEff") == 5 and saved.get("basis") == "2027", saved)
            pg.reload(wait_until="networkidle"); pg.wait_for_timeout(200)
            check("storage_restore", "새로고침 후 복원: 실구매가·기본값 유지(evEff 5)",
                  pg.input_value("#ev-eff") == "5" and pg.input_value("#ev-price") == "45000000",
                  (pg.input_value("#ev-eff"), pg.input_value("#ev-price")))
            pg.click("#btn-reset"); pg.wait_for_timeout(100)
            check("reset_clears", "초기화 후 기본값 복원", pg.input_value("#ev-price") == "42000000"
                  and txt(pg, "#monthly-save") == "114,055원")

            # ---- FAQ · a2hs · 레이아웃 ----
            check("faq_count", "FAQ details 8문항 · 첫 항목 열림",
                  pg.locator("details").count() == 8 and pg.locator("details").first.get_attribute("open") is not None)
            check("a2hs_button", "a2hs '홈 화면에 추가' 버튼 노출 1개",
                  pg.locator(".a2hs-slot .a2hs-btn").count() == 1 and pg.locator(".a2hs-slot .a2hs-btn").is_visible()
                  and "홈 화면에 추가" in pg.locator(".a2hs-slot .a2hs-btn").inner_text())
            check("ai_banner_visible", "AI 진단기 배너 노출 · 링크/속성",
                  pg.locator("#ai-kit-banner").is_visible() and pg.locator("#ai-kit-cta").get_attribute("href") == FINDER
                  and pg.locator("#ai-kit-cta").get_attribute("target") == "_blank"
                  and pg.locator("#ai-kit-cta").get_attribute("rel") == "noopener")
            check("coupang_hidden_dom", "쿠팡 슬롯 2개 DOM에 있지만 hidden(미노출)",
                  pg.locator('[data-aff-slot="coupang-mid"]').count() == 1 and not pg.locator('[data-aff-slot="coupang-mid"]').is_visible()
                  and pg.locator('[data-aff-slot="coupang-bottom"]').count() == 1 and not pg.locator('[data-aff-slot="coupang-bottom"]').is_visible())
            check("footer_disclaimer", "푸터 참고용 모의계산·기준 확인일 2026-12-29·브라우저 저장 안내",
                  "참고용 모의계산입니다" in pg.inner_text("footer") and "2026-12-29" in pg.inner_text("footer")
                  and "브라우저에만 저장" in pg.inner_text("footer"))

            sw = pg.evaluate("document.documentElement.scrollWidth"); iw = pg.evaluate("window.innerWidth")
            check("mobile390_hscroll", "모바일 390 가로 스크롤 0", sw <= iw, f"{sw}/{iw}")
            check("mobile390_1col", "모바일 390: 전기차/내연기관 비교 보드 1열 스택",
                  pg.evaluate("getComputedStyle(document.querySelector('.board')).gridTemplateColumns.split(' ').length") == 1)
            pg.screenshot(path=os.path.join(HERE, "preview_mobile.png"), full_page=True)
            pg.set_viewport_size({"width": 320, "height": 700}); pg.wait_for_timeout(150)
            sw320 = pg.evaluate("document.documentElement.scrollWidth"); iw320 = pg.evaluate("window.innerWidth")
            check("mobile320_hscroll", "모바일 320 가로 스크롤 0", sw320 <= iw320, f"{sw320}/{iw320}")
            ctx.close()

            # ---- 데스크톱 1280 ----
            ctx2 = browser.new_context(viewport={"width": 1280, "height": 900}, locale="ko-KR", timezone_id="Asia/Seoul")
            pg2 = ctx2.new_page()
            tracker.attach(pg2, "desktop")
            pg2.goto(base + "/index.html", wait_until="networkidle"); pg2.wait_for_timeout(200)
            sw2 = pg2.evaluate("document.documentElement.scrollWidth"); iw2 = pg2.evaluate("window.innerWidth")
            check("desktop_hscroll", "데스크톱 1280 가로 스크롤 0", sw2 <= iw2, f"{sw2}/{iw2}")
            cols = pg2.evaluate("getComputedStyle(document.querySelector('.board')).gridTemplateColumns.split(' ').length")
            check("desktop_2col", "데스크톱 2컬럼 비교 보드 레이아웃", cols == 2, cols)
            check("desktop_default", "데스크톱 기본값 동일(월 114,055원)", txt(pg2, "#monthly-save") == "114,055원")
            pg2.screenshot(path=os.path.join(HERE, "preview_desktop.png"), full_page=True)
            ctx2.close()

            # ================= 네트워크 위생 =================
            check("net_console", "콘솔 에러 0", len(tracker.console_errors) == 0, tracker.console_errors[:3])
            check("net_pageerror", "페이지 예외 0", len(tracker.page_errors) == 0, tracker.page_errors[:3])
            check("net_failed", "실패 요청 0 (GoatCounter 제외)", len(tracker.failed_requests) == 0, tracker.failed_requests[:3])
            check("net_external", "외부 요청 GoatCounter 외 0건", len(tracker.external_requests) == 0, tracker.external_requests[:5])
            gc_hosts = {r.split(": ", 1)[1].split("?")[0] for r in tracker.gc_requests}
            check("net_goatcounter", "GoatCounter 요청 실제 발생(count.js 또는 count beacon)",
                  any("gc.zgo.at/count.js" in u for u in gc_hosts) or any("goatcounter.com/count" in u for u in gc_hosts),
                  sorted(gc_hosts))
            metrics["requests_total"] = len(tracker.requests)
            metrics["goatcounter_requests"] = len(tracker.gc_requests)

            browser.close()
    finally:
        try:
            httpd.shutdown(); httpd.server_close()
        except Exception:
            pass

    passed = sum(1 for r in results if r["ok"])
    failed = [r for r in results if not r["ok"]]
    report = {"total": len(results), "passed": passed, "failed": len(failed), "results": results,
              "metrics": metrics, "generated_at": datetime_now()}
    with open(REPORT_PATH, "w", encoding="utf-8") as fh:
        json.dump(report, fh, ensure_ascii=False, indent=2)
    print(f"\n== {passed}/{len(results)} passed ==")
    for f in failed:
        print("FAILED:", f["id"], f["name"], "::", f["detail"])
    return 0 if not failed else 1


def datetime_now():
    from datetime import datetime, timedelta, timezone
    return datetime.now(timezone(timedelta(hours=9))).isoformat()


if __name__ == "__main__":
    raise SystemExit(run())
