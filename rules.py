"""자동차관리법 시행규칙 별지 제82호 기준 골격/외판 판정 룰 엔진.

AI(Vision 모델)는 글자와 기호만 JSON으로 추출하고,
사고이력(골격) / 단순수리(외판) 판정은 이 코드가 100% 결정적으로 수행한다.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional

# 주요 골격(프레임) 부위 — 교환(X) 또는 판금·용접(W) 시 법정 기준 '사고이력 있음'
MAJOR_FRAME_PARTS = {
    "프론트패널",
    "크로스멤버",
    "인사이드패널",
    "사이드멤버",
    "휠하우스",
    "대시패널",
    "필러패널",
    "플로어패널",
    "리어패널",
    "트렁크플로어",
    "패키지트레이",
    "루프패널",       # 절단·용접(W) 시 사고
    "쿼터패널",       # 절단·용접(W) 시 사고
    "사이드실패널",   # 절단·용접(W) 시 사고
}

# 외판 부위 — 교환(X)·판금(W)은 일반적으로 '단순수리'(사고이력 미포함)
OUTER_PANEL_PARTS = {
    "후드",
    "프론트휀더",
    "프론트펜더",
    "도어",
    "프론트도어",
    "리어도어",
    "트렁크리드",
    "라디에이터서포트",
    "범퍼",
}

SYMBOL_MAP = {
    "X": "교환",
    "W": "판금·용접",
    "C": "부식",
    "A": "흠집",
    "U": "요철",
    "T": "손상",
}

# 법정 기준: 절단·용접(W)일 때만 사고로 분류되는 조건부 부위
CONDITIONAL_ACCIDENT_PARTS = {"쿼터패널", "루프패널", "사이드실패널"}


@dataclass
class RepairItem:
    part: str
    symbols: List[str]  # 예: ["X"], ["W"], ["X", "W"]


def _normalize_part(name: str) -> str:
    return "".join(name.replace("(좌)", "").replace("(우)", "").replace("좌", "").replace("우", "").split())


def classify_repairs(items: List[RepairItem]) -> Dict:
    frame_repairs: List[Dict] = []
    outer_repairs: List[Dict] = []
    unknown_parts: List[Dict] = []
    has_accident = False

    for item in items:
        norm = _normalize_part(item.part)
        syms = [s.upper().strip() for s in item.symbols if s.strip()]
        sym_desc = " · ".join(f"{s}({SYMBOL_MAP.get(s, '기타')})" for s in syms)

        entry = {"part": item.part, "symbols": syms, "label": sym_desc}

        if any(p in norm for p in OUTER_PANEL_PARTS):
            outer_repairs.append(entry)
        elif any(p in norm for p in CONDITIONAL_ACCIDENT_PARTS):
            if "W" in syms:
                frame_repairs.append(entry)
                has_accident = True
            else:
                outer_repairs.append(entry)
        elif any(p in norm for p in MAJOR_FRAME_PARTS):
            frame_repairs.append(entry)
            if "X" in syms or "W" in syms:
                has_accident = True
        else:
            unknown_parts.append(entry)

    return {
        "accident_history": "있음" if has_accident else "없음",
        "frame_count": len(frame_repairs),
        "outer_count": len(outer_repairs),
        "frame_repairs": frame_repairs,
        "outer_repairs": outer_repairs,
        "unknown_parts": unknown_parts,
    }


def build_dealer_questions(classification: Dict, leaks: List[str], missing_fields: List[str]) -> List[Dict]:
    qs: List[Dict] = []

    for r in classification["frame_repairs"][:2]:
        qs.append({
            "question": f'"{r["part"]}에 {r["label"]} 표기가 있는데, 어떤 사고였는지 아시나요?"',
            "why": "주요 골격 수리 이력 확인 · 회피 시 정비 영수증·카히스토리 금액 확인 요청",
        })

    if leaks:
        qs.append({
            "question": f'"{" / ".join(leaks)} 표기가 있는데, 출고 전 조치나 보증 대상인지 확인 부탁드려요."',
            "why": "인도 후 추가 수리 비용 방지",
        })

    if missing_fields:
        qs.append({
            "question": f'"사진에서 안 보이는 {", ".join(missing_fields)} 칸 원본을 다시 볼 수 있을까요?"',
            "why": "서류 유효기간·보증유형 누락 확인",
        })

    for r in classification["outer_repairs"][:1]:
        qs.append({
            "question": f'"{r["part"]} {r["label"]}은 단순 접촉 때문이었나요? 내부 지지대 쪽은 괜찮나요?"',
            "why": "외판 수리 안쪽의 추가 손상 여부 확인",
        })

    # 기본 필수 질문으로 최대 5개 채우기
    defaults = [
        {
            "question": '"보험 처리 안 하고 자비 수리한 이력이 있는지 알고 계신가요?"',
            "why": "카히스토리에 남지 않는 사고 이력 확인",
        },
        {
            "question": '"계약 전 제가 지정한 정비소에서 하체 점검 받아볼 수 있을까요?"',
            "why": "누유·부식 실차 확인 (거절 시 주의 신호)",
        },
        {
            "question": '"성능점검 보험사보증 가입 확인서를 계약서와 함께 받을 수 있나요?"',
            "why": "30일/2,000km 법정 보증 근거 확보",
        },
    ]
    for d in defaults:
        if len(qs) >= 5:
            break
        qs.append(d)

    return qs[:5]


def build_negotiation_note(classification: Dict, leaks: List[str]) -> str:
    parts: List[str] = []
    if classification["frame_count"] > 0:
        parts.append(f"골격 수리 {classification['frame_count']}곳")
    if classification["outer_count"] > 0:
        parts.append(f"외판 수리 {classification['outer_count']}곳")
    if leaks:
        parts.append(f"미세누유/불량({', '.join(leaks)})")

    if not parts:
        return "기록부상 특이 수리 이력은 보이지 않지만, 실차 상태와 동급 시세 기준으로 소소한 조율 여지가 있는지 문의드립니다."

    joined = ", ".join(parts)
    return (
        f"기록부상 {joined} 표기가 확인됩니다. "
        "동급 연식·주행거리 매물 대비 해당 이력이 가격에 반영된 금액인지 확인하고 싶습니다."
    )


if __name__ == "__main__":
    sample = [
        RepairItem("리어패널", ["W"]),
        RepairItem("후드", ["X"]),
        RepairItem("프론트휀더(좌)", ["X"]),
    ]
    res = classify_repairs(sample)
    print("분류:", res)
    print("질문:", build_dealer_questions(res, ["로커커버 미세누유"], ["차대번호", "보증유형"]))
    print("협상:", build_negotiation_note(res, ["로커커버 미세누유"]))
