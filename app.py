"""중고차 기록부 팩폭 — FastAPI 백엔드 스켈레톤.

핵심 설계:
1) /api/guard   : 무료 0원(해상도/크기 체크) -> 흐리면 결제 전 차단
2) /api/payment/confirm : 토스페이먼츠 승인 검증 (시크릿 키는 환경변수 TOSS_SECRET_KEY)
3) /api/analyze : 결제 완료 토큰이 있을 때만 고성능 Vision API 호출 + rules.py 룰 엔진 실행
4) 일일 IP 가드 호출 상한 & 분석 직후 원본 이미지 즉시 메모리 폐기
"""
from __future__ import annotations

import base64
import json
import os
import re
import time
from collections import defaultdict
from typing import Dict, List, Optional

import httpx
from pathlib import Path

from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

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
