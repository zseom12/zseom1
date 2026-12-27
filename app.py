"""중고차 기록부 팩폭 — FastAPI 백엔드 스켈레톤.

핵심 설계:
1) /api/guard   : 무료 0원(해상도/크기 체크) -> 흐리면 결제 전 차단
2) /api/payment/confirm : 토스페이먼츠 승인 검증 (시크릿 키는 환경변수 TOSS_SECRET_KEY)
3) /api/analyze : 결제 완료 토큰이 있을 때만 고성능 Vision API 호출 + rules.py 룰 엔진 실행
4) 일일 IP 가드 호출 상한 & 분석 직후 원본 이미지 즉시 메모리 폐기
"""
from __future__ import annotations

import base64
import hashlib
import html as html_lib
import json
import os
import re
import time
from collections import defaultdict
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote, urljoin, urlparse

import httpx
from pathlib import Path

from fastapi import Body, FastAPI, File, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import report as report_gen
from rules import RepairItem, build_dealer_questions, build_negotiation_note, classify_repairs

BASE_DIR = Path(__file__).resolve().parent

app = FastAPI(title="중고차 기록부 팩폭 API", version="0.2.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=[os.getenv("ALLOWED_ORIGIN", "*")],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

WEB_DIR = BASE_DIR / "web"
ASSETS_DIR = WEB_DIR / "assets"
GUIDES_DIR = WEB_DIR / "guides"
if ASSETS_DIR.exists():
    app.mount("/assets", StaticFiles(directory=str(ASSETS_DIR)), name="assets")

_GUIDE_SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


def _web_file(path: Path, media_type: str) -> FileResponse:
    if not path.is_file():
        raise HTTPException(status_code=404, detail="페이지를 찾을 수 없습니다.")
    return FileResponse(path, media_type=media_type)


@app.api_route("/", methods=["GET", "HEAD"])
async def serve_home():
    index_path = WEB_DIR / "index.html"
    if index_path.exists():
        return FileResponse(index_path, media_type="text/html; charset=utf-8")
    return {"ok": True, "service": "중고차 기록부 팩폭 API"}


# ---- 기호·부위 사전 (SEO 정적 가이드) ----------------------------------------
# /guides, /guides/ → 목록 / /guides/{slug} 및 /guides/{slug}.html → 개별 가이드
# (clean URL 과 .html URL 모두 200 OK, GET·HEAD 지원)
@app.api_route("/guides", methods=["GET", "HEAD"])
@app.api_route("/guides/", methods=["GET", "HEAD"])
async def serve_guides_index():
    return _web_file(GUIDES_DIR / "index.html", "text/html; charset=utf-8")


@app.api_route("/guides/{slug}", methods=["GET", "HEAD"])
async def serve_guide_page(slug: str):
    name = slug[:-5] if slug.endswith(".html") else slug
    if not _GUIDE_SLUG_RE.fullmatch(name):
        raise HTTPException(status_code=404, detail="페이지를 찾을 수 없습니다.")
    return _web_file(GUIDES_DIR / f"{name}.html", "text/html; charset=utf-8")


@app.api_route("/robots.txt", methods=["GET", "HEAD"])
async def serve_robots():
    return _web_file(WEB_DIR / "robots.txt", "text/plain; charset=utf-8")


@app.api_route("/sitemap.xml", methods=["GET", "HEAD"])
async def serve_sitemap():
    return _web_file(WEB_DIR / "sitemap.xml", "application/xml; charset=utf-8")


@app.api_route("/health", methods=["GET", "HEAD"])
async def health():
    return {"ok": True}


class WaitlistRequest(BaseModel):
    contact: str
    plan: str = "9900"
    note: Optional[str] = ""


_waitlist_entries: List[Dict] = []


@app.post("/api/waitlist")
async def register_waitlist(req: WaitlistRequest):
    contact = req.contact.strip()
    if len(contact) < 3 or len(contact) > 120:
        raise HTTPException(status_code=400, detail="이메일 또는 카톡 아이디를 정확히 입력해 주세요.")
    entry = {
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
        "plan": req.plan,
        "contact": contact,
        "note": (req.note or "").strip()[:200],
    }
    _waitlist_entries.append(entry)
    print(f"[WAITLIST] {json.dumps(entry, ensure_ascii=False)}", flush=True)
    return {"ok": True, "count": len(_waitlist_entries)}

TOSS_SECRET_KEY = os.getenv("TOSS_SECRET_KEY", "")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
MAX_GUARD_PER_IP_DAY = int(os.getenv("MAX_GUARD_PER_IP_DAY", "5"))

# 운영 시 Redis 등으로 교체
_ip_counts: Dict[str, List[float]] = defaultdict(list)
_paid_orders: Dict[str, Dict] = {}


def _check_rate_limit(ip: str) -> None:
    now = time.time()
    day_ago = now - 86400
    _ip_counts[ip] = [t for t in _ip_counts[ip] if t > day_ago]
    if len(_ip_counts[ip]) >= MAX_GUARD_PER_IP_DAY:
        raise HTTPException(status_code=429, detail="오늘 무료 점검 한도를 모두 사용했습니다.")
    _ip_counts[ip].append(now)


@app.post("/api/guard")
async def guard_image(request: Request, file: UploadFile = File(...)):
    """결제 전 0원 선명도·용량·형식 가드."""
    ip = request.client.host if request.client else "unknown"
    _check_rate_limit(ip)

    if not file.content_type or not file.content_type.startswith("image/"):
        return {"ok": False, "reason": "이미지 파일(JPG/PNG/HEIC)만 업로드할 수 있습니다."}

    raw = await file.read()
    size_kb = len(raw) / 1024
    # 초저해상도·캡처 열화 차단 (실서비스에서는 OpenCV Laplacian 분산으로 블러 검출 추가)
    if size_kb < 45:
        return {
            "ok": False,
            "size_kb": round(size_kb, 1),
            "reason": "사진 용량/해상도가 너무 낮아 X·W 기호 오독 위험이 큽니다. 밝은 곳에서 다시 촬영해 주세요.",
        }
    return {
        "ok": True,
        "size_kb": round(size_kb, 1),
        "message": "기본 해상도 확인 통과. 결제 후 정밀 판독이 실행됩니다.",
    }


class PaymentConfirmReq(BaseModel):
    payment_key: str
    order_id: str
    amount: int  # 4900 (1대) 또는 9900 (3대 비교권)


@app.post("/api/payment/confirm")
async def confirm_payment(req: PaymentConfirmReq):
    """토스페이먼츠 결제 승인 검증."""
    if req.amount not in (4900, 9900):
        raise HTTPException(status_code=400, detail="유효하지 않은 결제 금액입니다.")
    if not TOSS_SECRET_KEY:
        raise HTTPException(status_code=503, detail="TOSS_SECRET_KEY 환경변수가 설정되지 않았습니다.")

    auth = base64.b64encode(f"{TOSS_SECRET_KEY}:".encode()).decode()
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.post(
            "https://api.tosspayments.com/v1/payments/confirm",
            headers={"Authorization": f"Basic {auth}", "Content-Type": "application/json"},
            json={
                "paymentKey": req.payment_key,
                "orderId": req.order_id,
                "amount": req.amount,
            },
        )
    if resp.status_code != 200:
        raise HTTPException(status_code=400, detail=f"결제 승인 실패: {resp.text}")

    credits = 3 if req.amount == 9900 else 1
    _paid_orders[req.order_id] = {"credits": credits, "amount": req.amount, "ts": time.time()}
    return {"ok": True, "order_id": req.order_id, "credits": credits}


EXTRACTION_SYSTEM_PROMPT = """
당신은 한국 자동차관리법 별지 제82호 '중고자동차 성능·상태점검기록부'에서 글자와 기호만 그대로 추출하는 파서다.
규칙:
1) 해석하지 말고 적힌 그대로만 JSON으로 반환하라.
2) 흐리거나 가려져 안 보이는 칸은 절대 추측하지 말고 반드시 null 로 반환하라.
3) 기호는 X, W, C, A, U, T 중 실제로 보이는 것만 배열로 넣어라.
4) 수리비 추정이나 '사세요/마세요' 판단을 절대 넣지 마라.
JSON 스키마:
{
  "vin": string|null,
  "check_date": string|null,
  "warranty_type": string|null,
  "mileage_km": number|null,
  "repairs": [{"part": string, "symbols": [string]}],
  "leaks_or_defects": [string]
}
""".strip()


@app.post("/api/analyze")
async def analyze_report(order_id: str, file: UploadFile = File(...)):
    """결제 완료된 주문(order_id)에 대해서만 정밀 Vision 추출 + rules.py 판정 실행."""
    order = _paid_orders.get(order_id)
    if not order or order["credits"] <= 0:
        raise HTTPException(status_code=402, detail="유효한 결제 크레딧이 없습니다.")
    if not OPENAI_API_KEY:
        raise HTTPException(status_code=503, detail="OPENAI_API_KEY 환경변수가 설정되지 않았습니다.")

    raw = await file.read()
    b64 = base64.b64encode(raw).decode()
    # 분석 직후 원본 바이트 참조 해제 (서버 미저장 원칙)
    del raw

    payload = {
        "model": os.getenv("VISION_MODEL", "gpt-5.5"),
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": EXTRACTION_SYSTEM_PROMPT},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "이 성능·상태점검기록부에서 지정된 JSON만 추출하세요."},
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:{file.content_type};base64,{b64}", "detail": "high"},
                    },
                ],
            },
        ],
    }

    async with httpx.AsyncClient(timeout=45) as client:
        resp = await client.post(
            "https://api.openai.com/v1/chat/completions",
            headers={"Authorization": f"Bearer {OPENAI_API_KEY}"},
            json=payload,
        )
    if resp.status_code != 200:
        raise HTTPException(status_code=502, detail=f"판독 API 오류: {resp.status_code}")

    extracted = json.loads(resp.json()["choices"][0]["message"]["content"])
    repair_items = [RepairItem(r["part"], r.get("symbols", [])) for r in extracted.get("repairs", [])]
    classification = classify_repairs(repair_items)

    missing_fields: List[str] = []
    if not extracted.get("vin"):
        missing_fields.append("차대번호")
    if not extracted.get("check_date"):
        missing_fields.append("점검일자")
    if not extracted.get("warranty_type"):
        missing_fields.append("보증유형")

    leaks = extracted.get("leaks_or_defects", [])
    order["credits"] -= 1

    return {
        "disclaimer": "참고용 서류 해석이며 정식 차량 점검·법률 판단·수리비 산정이 아닙니다.",
        "extracted": extracted,
        "classification": classification,
        "missing_fields": missing_fields,
        "dealer_questions": build_dealer_questions(classification, leaks, missing_fields),
        "negotiation_note": build_negotiation_note(classification, leaks),
        "remaining_credits": order["credits"],
    }


# ================================================================ 상세 리포트 (PDF / PNG)
# Render 무료 플랜(512MB RAM, 0.1 CPU) 보호를 위해 ReportLab + Pillow + 내장 폰트 서브셋만 사용.
# Chromium/Playwright/WeasyPrint 같은 헤드리스 엔진은 전혀 사용하지 않는다.
_MAX_REPORT_PAYLOAD = 64 * 1024  # 64KB
_report_cache: Dict[str, Tuple[str, bytes]] = {}
_REPORT_CACHE_MAX = 24


def _report_cache_get(key: str) -> Optional[bytes]:
    hit = _report_cache.get(key)
    return hit[1] if hit else None


def _report_cache_put(key: str, kind: str, data: bytes) -> None:
    if len(_report_cache) >= _REPORT_CACHE_MAX:
        _report_cache.pop(next(iter(_report_cache)))
    _report_cache[key] = (kind, data)


def _attachment_header(filename_ascii: str, filename_kr: str) -> str:
    return f"attachment; filename=\"{filename_ascii}\"; filename*=UTF-8''{quote(filename_kr)}"


async def _read_report_payload(request: Request) -> Dict[str, Any]:
    raw = await request.body()
    if len(raw) > _MAX_REPORT_PAYLOAD:
        raise HTTPException(status_code=413, detail="리포트 요청 데이터가 너무 큽니다.")
    try:
        payload = json.loads(raw.decode("utf-8") or "{}")
    except Exception:
        raise HTTPException(status_code=400, detail="리포트 요청 형식이 올바르지 않습니다.")
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="리포트 요청 형식이 올바르지 않습니다.")
    return payload


def _safe_filename_part(text: str, fallback: str = "report") -> str:
    cleaned = re.sub(r"[^\w가-힣·()\s-]+", "", text).strip().replace(" ", "_")
    return cleaned[:40] or fallback


@app.post("/api/report/pdf")
async def report_pdf_endpoint(request: Request):
    """A4 상세 리포트 PDF (1대 판독 또는 3대 비교) 반환."""
    payload = await _read_report_payload(request)
    key = "pdf:" + hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
    cached = _report_cache_get(key)
    if cached is not None:
        pdf = cached
    else:
        try:
            pdf = report_gen.build_report_pdf(payload)
        except Exception as exc:  # pragma: no cover - 방어적 오류 처리
            print(f"[REPORT PDF ERROR] {exc}", flush=True)
            raise HTTPException(status_code=500, detail="PDF 리포트 생성 중 오류가 발생했습니다.")
        _report_cache_put(key, "application/pdf", pdf)
    name = payload.get("car_name") or "상세리포트"
    filename_kr = f"기록부팩폭_{_safe_filename_part(str(name))}.pdf"
    return Response(
        content=pdf,
        media_type="application/pdf",
        headers={
            "Content-Disposition": _attachment_header("car-check-report.pdf", filename_kr),
            "Cache-Control": "no-store",
            "X-Report-Bytes": str(len(pdf)),
        },
    )


@app.post("/api/report/png")
async def report_png_endpoint(request: Request):
    """1080×1600 현장용 요약 카드 PNG 반환."""
    payload = await _read_report_payload(request)
    key = "png:" + hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
    cached = _report_cache_get(key)
    if cached is not None:
        img = cached
    else:
        try:
            img = report_gen.build_summary_png(payload)
        except Exception as exc:  # pragma: no cover - 방어적 오류 처리
            print(f"[REPORT PNG ERROR] {exc}", flush=True)
            raise HTTPException(status_code=500, detail="요약 이미지 생성 중 오류가 발생했습니다.")
        _report_cache_put(key, "image/png", img)
    name = payload.get("car_name") or "요약카드"
    filename_kr = f"기록부팩폭_{_safe_filename_part(str(name))}_요약.png"
    return Response(
        content=img,
        media_type="image/png",
        headers={
            "Content-Disposition": _attachment_header("car-check-summary.png", filename_kr),
            "Cache-Control": "no-store",
            "X-Report-Bytes": str(len(img)),
        },
    )


# ================================================================ 매물 URL 확인 (엔카·KB차차차·케이카·헤이딜러)
# 화이트리스트 도메인만 서버에서 읽는다(SSRF 방지). 봇 차단·로그인 벽이면 솔직하게 fetched:false로 돌려준다.
PLATFORMS: Dict[str, Dict[str, Any]] = {
    "encar.com": {
        "key": "encar",
        "label": "엔카",
        "id_regexes": [r"(?i)carid=(\d+)", r"(?i)car_id=(\d+)", r"/car/(\d+)"],
    },
    "kbchachacha.com": {
        "key": "kbchachacha",
        "label": "KB차차차",
        "id_regexes": [r"(?i)carseq=(\d+)", r"(?i)car_seq=(\d+)", r"/detail/(?:kbc/)?(\d+)"],
    },
    "kcar.com": {
        "key": "kcar",
        "label": "케이카",
        "id_regexes": [r"(?i)i_scarcd=([A-Za-z0-9_-]+)", r"(?i)(?:carid|carid2|vcid|carcode)=([A-Za-z0-9_-]+)", r"/detail/([A-Za-z0-9_-]+)", r"/(\d{6,})"],
    },
    "heydealer.com": {
        "key": "heydealer",
        "label": "헤이딜러",
        "id_regexes": [r"(?i)(?:carid|car_id|vehicleid|vehicle_id|auctionid)=([A-Za-z0-9_-]+)", r"(?i)/market/cars/([A-Za-z0-9_-]+)", r"/auction/([A-Za-z0-9_-]+)", r"/cars/(\d+)", r"/(\d{5,})"],
    },
}

_FETCH_TIMEOUT_S = 7.0
_FETCH_MAX_BYTES = 400_000
_FETCH_MAX_REDIRECTS = 3
_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


class FetchUrlRequest(BaseModel):
    url: str


def _match_platform(host: str) -> Optional[Tuple[str, Dict[str, Any]]]:
    host = host.lower().strip(".")
    if not host or host.replace(".", "").isdigit():
        return None  # IP 주소 직접 입력 차단
    for domain, info in PLATFORMS.items():
        if host == domain or host.endswith("." + domain):
            return domain, info
    return None


def _extract_car_id(info: Dict[str, Any], url: str) -> Optional[str]:
    for pattern in info["id_regexes"]:
        m = re.search(pattern, url)
        if m:
            return m.group(1)
    return None


def _decode_html(body: bytes, content_type: str) -> str:
    charset = "utf-8"
    m = re.search(r"charset=([\w-]+)", content_type or "", re.I)
    if m:
        charset = m.group(1)
    else:
        head = body[:4096].decode("ascii", errors="ignore").lower()
        m2 = re.search(r"charset=[\"']?([\w-]+)", head)
        if m2:
            charset = m2.group(1)
    if charset.lower() in ("euc-kr", "ks_c_5601-1987", "cp949"):
        charset = "cp949"
    try:
        return body.decode(charset, errors="replace")
    except LookupError:
        return body.decode("utf-8", errors="replace")


def _meta_attrs(tag: str) -> Dict[str, str]:
    attrs: Dict[str, str] = {}
    for m in re.finditer(r"([a-zA-Z:_-]+)\s*=\s*(?:\"([^\"]*)\"|'([^']*)'|([^\s>]+))", tag):
        key = m.group(1).lower()
        val = m.group(2) if m.group(2) is not None else (m.group(3) if m.group(3) is not None else m.group(4))
        attrs[key] = html_lib.unescape(val or "")
    return attrs


def _parse_listing_meta(page: str, base_url: str) -> Dict[str, str]:
    metas: Dict[str, str] = {}
    for m in re.finditer(r"<meta\b[^>]*>", page, re.I | re.S):
        attrs = _meta_attrs(m.group(0))
        key = (attrs.get("property") or attrs.get("name") or "").strip().lower()
        content = (attrs.get("content") or "").strip()
        if key and content and key not in metas:
            metas[key] = content
    og_title = (metas.get("og:title") or "").strip()
    title = og_title
    if not title:
        mt = re.search(r"<title[^>]*>(.*?)</title>", page, re.I | re.S)
        if mt:
            title = html_lib.unescape(re.sub(r"\s+", " ", mt.group(1))).strip()
    desc = metas.get("og:description") or metas.get("description") or ""
    image = metas.get("og:image") or ""
    if image.startswith("//"):
        image = "https:" + image
    elif image.startswith("/"):
        image = urljoin(base_url, image)
    return {"title": title[:200], "og_title": og_title[:200], "description": desc[:300], "image": image[:500]}


@app.post("/api/fetch-url")
async def fetch_listing_url(req: FetchUrlRequest):
    """엔카·KB차차차·케이카·헤이딜러 매물 URL을 확인한다.

    - 허용 도메인(공식 서브도메인 포함)만 서버에서 읽는다. 그 외/사설 IP/내부 호스트는 400.
    - 봇 차단·로그인 벽·타임아웃이면 거짓 성공 없이 fetched:false + reason을 돌려준다.
    """
    raw_url = (req.url or "").strip()
    if not raw_url or len(raw_url) > 500:
        raise HTTPException(status_code=400, detail="확인할 매물 링크(URL)를 입력해 주세요.")
    if "://" not in raw_url:
        raw_url = "https://" + raw_url

    parsed = urlparse(raw_url)
    if parsed.scheme not in ("http", "https"):
        raise HTTPException(status_code=400, detail="http/https 매물 링크만 확인할 수 있어요.")
    if parsed.username or parsed.password:
        raise HTTPException(status_code=400, detail="허용된 중고차 매물 링크가 아니에요.")
    matched = _match_platform(parsed.hostname or "")
    if not matched:
        raise HTTPException(
            status_code=400,
            detail="현재는 엔카(encar.com) · KB차차차(kbchachacha.com) · 케이카(kcar.com) · 헤이딜러(heydealer.com) 매물 링크만 확인할 수 있어요.",
        )
    domain, info = matched
    listing_url = parsed._replace(scheme="https", fragment="").geturl()
    car_id = _extract_car_id(info, listing_url)

    result: Dict[str, Any] = {
        "ok": True,
        "platform": info["key"],
        "platform_label": info["label"],
        "domain": domain,
        "car_id": car_id,
        "listing_url": listing_url,
        "inspection_hint_url": listing_url,
        "fetched": False,
        "blocked": False,
        "reason": "",
        "title": "",
        "description": "",
        "image": "",
        "checked_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    if not car_id:
        result["reason"] = "주소에서 매물 번호를 찾지 못했어요. 매물 상세 페이지 링크인지 확인해 주세요."
        return result

    headers = {
        "User-Agent": _BROWSER_UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
        "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.6,en;q=0.5",
        "Cache-Control": "no-cache",
        "Upgrade-Insecure-Requests": "1",
    }
    timeout = httpx.Timeout(_FETCH_TIMEOUT_S, connect=5.0, read=_FETCH_TIMEOUT_S)
    current = listing_url
    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=False, headers=headers) as client:
            for hop in range(_FETCH_MAX_REDIRECTS + 1):
                async with client.stream("GET", current) as resp:
                    status = resp.status_code
                    if status in (301, 302, 303, 307, 308) and resp.headers.get("location"):
                        nxt = urljoin(current, resp.headers["location"])
                        nxt_host = urlparse(nxt).hostname or ""
                        if urlparse(nxt).scheme not in ("http", "https") or not _match_platform(nxt_host):
                            result["reason"] = "매물 페이지가 허용되지 않은 주소로 이동해 자동 읽기를 멈췄어요."
                            return result
                        if hop >= _FETCH_MAX_REDIRECTS:
                            result["reason"] = "페이지 이동이 반복돼 자동 읽기를 멈췄어요."
                            return result
                        current = nxt
                        continue
                    if status in (401, 403, 407, 429, 430):
                        result["reason"] = f"사이트 보안이 자동 읽기를 막고 있어요(HTTP {status})."
                        return result
                    if status == 404:
                        result["reason"] = "매물 페이지를 찾을 수 없어요(HTTP 404). 판매 완료되었거나 삭제된 매물일 수 있어요."
                        return result
                    if status >= 400:
                        result["reason"] = f"매물 페이지가 HTTP {status}로 응답해 자동 읽기를 멈췄어요."
                        return result
                    chunks: List[bytes] = []
                    total = 0
                    async for chunk in resp.aiter_bytes():
                        chunks.append(chunk)
                        total += len(chunk)
                        if total >= _FETCH_MAX_BYTES:
                            break
                    body = b"".join(chunks)
                    page = _decode_html(body, resp.headers.get("content-type", ""))
                    meta = _parse_listing_meta(page, current)
                    result["listing_url"] = current
                    result["inspection_hint_url"] = current
                    generic_titles = {
                        info["label"], info["label"].replace(" ", ""), domain, "www." + domain,
                    }
                    head = page[:4000].lower()
                    looks_blocked = (
                        len(body) < 600
                        or "recaptcha" in head
                        or "co_error" in head
                        or "access denied" in head
                        or "error" in (meta["title"] or "").lower()
                    )
                    meaningful = bool(meta["og_title"]) or (
                        bool(meta["title"])
                        and meta["title"] not in generic_titles
                        and len(body) > 3000
                        and not looks_blocked
                    )
                    if meaningful:
                        result.update(
                            {
                                "fetched": True,
                                "title": meta["title"],
                                "description": meta["description"],
                                "image": meta["image"],
                                "reason": "",
                                "blocked": False,
                            }
                        )
                    else:
                        result["blocked"] = looks_blocked
                        if looks_blocked:
                            result["reason"] = "사이트 보안 확인(봇 차단·캡차)으로 자동 읽기가 막혀 있어요."
                        else:
                            result["reason"] = "페이지는 열렸지만 매물 정보를 읽지 못했어요. 화면을 스크립트로 그려서 자동 읽기가 막힌 상태예요."
                    return result
    except httpx.TimeoutException:
        result["reason"] = "응답이 7초 안에 오지 않아 자동 읽기를 멈췄어요."
    except httpx.RequestError:
        result["reason"] = "네트워크 오류로 매물 페이지를 읽지 못했어요."
    except Exception as exc:  # pragma: no cover - 방어적 오류 처리
        print(f"[FETCH URL ERROR] {exc}", flush=True)
        result["reason"] = "매물 페이지를 읽는 중 예상하지 못한 오류가 있었어요."
    return result
