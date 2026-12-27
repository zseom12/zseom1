"""기록부팩폭 — 상세 리포트 PDF(reportlab) · 현장용 요약 PNG(Pillow) 생성기.

Render 무료 플랜(512MB RAM, 0.1 CPU)에서도 안전하도록
브라우저/헤드리스/WeasyPrint 없이 순수 파이썬(ReportLab + Pillow)과
내장 한글 폰트 서브셋(Noto Sans KR, SIL OFL)만으로 PDF·PNG를 만든다.
"""
from __future__ import annotations

import io
from pathlib import Path
from typing import Any, Dict, List
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_LEFT, TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas as rl_canvas
from reportlab.platypus import (
    BaseDocTemplate,
    CondPageBreak,
    Frame,
    KeepTogether,
    PageTemplate,
    Paragraph,
    Spacer,
    Table,
    TableStyle,
)

BASE_DIR = Path(__file__).resolve().parent
FONTS_DIR = BASE_DIR / "fonts"

FONT_FILES = {
    "r": "NotoSansKR-Regular.ttf",
    "b": "NotoSansKR-Bold.ttf",
    "xb": "NotoSansKR-ExtraBold.ttf",
}

DISCLAIMER = (
    "자동차관리법 시행규칙 별지 제82호(2023-06-09 개정) 기준 참고용 리포트이며, "
    "최종 계약·법적 책임은 당사자에게 있습니다."
)

# ---------------------------------------------------------------- colors
BLUE = "#1D6CFF"
BLUE_DARK = "#1454CC"
BLUE_SOFT = "#E8F0FF"
INK = "#0F172A"
SUB = "#475569"
MUTED = "#64748B"
LINE = "#E4E9F2"
SOFT = "#F0F4FA"
OK = "#059669"
OK_SOFT = "#ECFDF5"
WARN = "#D97706"
WARN_SOFT = "#FFFBEB"
DANGER = "#DC2626"
DANGER_SOFT = "#FEF2F2"
WHITE = "#FFFFFF"

CATEGORY_LABELS = {
    "frame": "주요 골격",
    "conditional": "조건부(쿼터·루프·사이드실)",
    "outer": "외판",
    "leak": "누유",
    "other": "기타",
}

CATEGORY_COLORS = {
    "frame": DANGER,
    "conditional": WARN,
    "outer": BLUE_DARK,
    "leak": WARN,
    "other": MUTED,
}

DEFAULT_CHECKLIST = [
    "계약서 특약란에 '고지되지 않은 골격 수리·침수·주행거리 조작 발견 시 계약 해제 및 전액 환불' 문구를 넣습니다.",
    "성능점검 보증 유형(보험사보증 / 매매업자 보증)과 30일·2,000km 보증 기간을 계약서에 기재합니다.",
    "카히스토리·보험개발원 사고이력과 기록부 수리 내역을 대조합니다.",
    "인도 전 리프트 하부 점검(누유·부식·용접 자국)과 10분 시운전을 진행합니다.",
    "잔금·명의이전·보험 승계 일정과 매도비·취등록세 포함 총액을 확인합니다.",
]

SYMBOL_LEGEND = (
    "기호 해설 · X 교환 · W 판금·용접 · XW 교환+판금 동시 표기(중첩) · C 부식 · "
    "A 흠집 · U 요철 · T 손상 · 미세누유(엔진·미션 오일 누유 의심)"
)


# ---------------------------------------------------------------- fonts
_FONTS_READY = False


def _ensure_fonts() -> None:
    global _FONTS_READY
    if _FONTS_READY:
        return
    pdfmetrics.registerFont(TTFont("NotoKR", str(FONTS_DIR / FONT_FILES["r"])))
    pdfmetrics.registerFont(TTFont("NotoKR-Bold", str(FONTS_DIR / FONT_FILES["b"])))
    pdfmetrics.registerFont(TTFont("NotoKR-XBold", str(FONTS_DIR / FONT_FILES["xb"])))
    from reportlab.pdfbase.pdfmetrics import registerFontFamily

    registerFontFamily(
        "NotoKR",
        normal="NotoKR",
        bold="NotoKR-Bold",
        italic="NotoKR",
        boldItalic="NotoKR-Bold",
    )
    _FONTS_READY = True


def _c(hex_str: str):
    return colors.HexColor(hex_str)


# ---------------------------------------------------------------- normalize
def _to_int(value: Any) -> int:
    try:
        if isinstance(value, bool):
            return int(value)
        if isinstance(value, (int, float)):
            return int(value)
        digits = "".join(ch for ch in str(value) if ch.isdigit())
        return int(digits) if digits else 0
    except Exception:
        return 0


def _infer_category(part: str, code: str, given: str) -> str:
    if given in CATEGORY_LABELS:
        return given
    p = "".join(part.replace("(좌)", "").replace("(우)", "").replace("좌", "").replace("우", "").split())
    up = code.upper()
    if "누유" in code or "누수" in code or "leak" in given.lower():
        return "leak"
    if any(k in p for k in ("쿼터패널", "루프패널", "사이드실패널")):
        return "conditional"
    if any(k in p for k in ("후드", "휀더", "펜더", "도어", "트렁크리드", "범퍼", "라디에이터서포트")):
        return "outer"
    if any(k in p for k in ("프론트패널", "크로스멤버", "인사이드패널", "사이드멤버", "휠하우스", "대시패널", "필러패널", "플로어패널", "리어패널", "트렁크플로어", "패키지트레이")):
        return "frame"
    return "other" if up else "other"


def normalize_payload(raw: Dict[str, Any]) -> Dict[str, Any]:
    """프론트에서 올라온 리포트 JSON을 안전한 기본값과 함께 정규화한다."""
    raw = raw or {}
    mode = str(raw.get("mode") or "single").lower()
    if mode not in ("single", "compare"):
        mode = "single"

    repairs: List[Dict[str, Any]] = []
    for r in raw.get("repairs") or []:
        if not isinstance(r, dict):
            continue
        part = str(r.get("part") or "").strip()[:60]
        code = str(r.get("code") or "").strip()[:24]
        if not part and not code:
            continue
        level = str(r.get("level") or "").strip().lower()
        if level not in ("ok", "warn", "danger"):
            level = "warn"
        cat = _infer_category(part, code, str(r.get("category") or "").strip().lower())
        repairs.append(
            {
                "part": part or "부위 미상",
                "code": code or "-",
                "category": cat,
                "category_label": CATEGORY_LABELS[cat],
                "level": level,
                "note": str(r.get("note") or "").strip()[:220],
                "risk": str(r.get("risk") or "").strip()[:220],
            }
        )
    repairs = repairs[:20]

    leaks = [str(x).strip()[:80] for x in (raw.get("leaks") or []) if str(x).strip()][:10]

    questions: List[Dict[str, str]] = []
    for q in raw.get("questions") or []:
        if isinstance(q, dict):
            qq = str(q.get("q") or q.get("question") or "").strip()[:220]
            why = str(q.get("why") or "").strip()[:220]
        else:
            qq = str(q).strip()[:220]
            why = ""
        if qq:
            questions.append({"q": qq, "why": why})
    questions = questions[:5]

    checklist = [str(x).strip()[:240] for x in (raw.get("checklist") or []) if str(x).strip()][:8]
    if not checklist:
        checklist = list(DEFAULT_CHECKLIST)

    missing = [str(x).strip()[:60] for x in (raw.get("missing_fields") or []) if str(x).strip()][:10]

    frame_count = sum(1 for r in repairs if r["category"] == "frame")
    outer_count = sum(1 for r in repairs if r["category"] == "outer" or r["category"] == "conditional")
    leak_count = len(leaks) + sum(1 for r in repairs if r["category"] == "leak")

    if "frame_count" in raw and raw.get("frame_count") is not None:
        frame_count = _to_int(raw.get("frame_count"))
    if "outer_count" in raw and raw.get("outer_count") is not None:
        outer_count = _to_int(raw.get("outer_count"))
    if "leak_count" in raw and raw.get("leak_count") is not None:
        leak_count = _to_int(raw.get("leak_count"))

    accident = str(raw.get("accident_history") or "").strip()
    if accident not in ("있음", "없음"):
        accident = "있음" if frame_count > 0 else ("없음" if repairs or raw.get("repairs") is not None else "확인 필요")

    grade = str(raw.get("grade") or "warn").strip().lower()
    if grade not in ("ok", "warn", "danger"):
        grade = "warn"
    grade_text = str(raw.get("grade_text") or {"ok": "양호 · 진행 추천", "warn": "주의 · 정밀 확인", "danger": "재촬영 필요"}[grade]).strip()[:30]

    score = raw.get("score")
    if isinstance(score, (int, float)) and not isinstance(score, bool):
        score_text = f"{int(score)}점"
    else:
        score_text = str(score or "-").strip()[:10]

    compare: List[Dict[str, Any]] = []
    for c in raw.get("compare") or []:
        if not isinstance(c, dict):
            continue
        cg = str(c.get("grade") or "warn").lower()
        if cg not in ("ok", "warn", "danger"):
            cg = "warn"
        compare.append(
            {
                "name": str(c.get("name") or "후보").strip()[:40],
                "subtitle": str(c.get("subtitle") or "").strip()[:80],
                "grade": cg,
                "grade_text": str(c.get("grade_text") or "").strip()[:30],
                "score": str(c.get("score") or "-").strip()[:10],
                "accident_history": str(c.get("accident_history") or "확인 필요").strip()[:12],
                "frame": str(c.get("frame") or "-").strip()[:60],
                "outer": str(c.get("outer") or "-").strip()[:60],
                "leak": str(c.get("leak") or "-").strip()[:60],
                "action": str(c.get("action") or "-").strip()[:80],
                "summary": str(c.get("summary") or "").strip()[:220],
            }
        )
    compare = compare[:3]

    return {
        "mode": mode,
        "car_name": str(raw.get("car_name") or "내 차량").strip()[:60] or "내 차량",
        "subtitle": str(raw.get("subtitle") or "").strip()[:120],
        "grade": grade,
        "grade_text": grade_text,
        "score": score_text,
        "accident_history": accident,
        "frame_count": frame_count,
        "outer_count": outer_count,
        "leak_count": leak_count,
        "summary": str(raw.get("summary") or "").strip()[:400],
        "repairs": repairs,
        "leaks": leaks,
        "warranty_note": str(raw.get("warranty_note") or "").strip()[:400],
        "missing_fields": missing,
        "questions": questions,
        "negotiation": str(raw.get("negotiation") or "").strip()[:500],
        "checklist": checklist,
        "compare": compare,
        "checked_at": str(raw.get("checked_at") or "").strip()[:40],
    }


def _grade_colors(grade: str):
    if grade == "ok":
        return OK, OK_SOFT
    if grade == "danger":
        return DANGER, DANGER_SOFT
    return WARN, WARN_SOFT


# ================================================================ PDF
def _p(text: str, style: ParagraphStyle) -> Paragraph:
    safe = escape(text or "").replace("\n", "<br/>")
    return Paragraph(safe, style)


def _styles() -> Dict[str, ParagraphStyle]:
    base = dict(fontName="NotoKR", textColor=_c(INK), wordWrap="CJK")
    return {
        "band_l": ParagraphStyle("band_l", fontName="NotoKR-Bold", fontSize=11, leading=14, textColor=colors.white),
        "band_r": ParagraphStyle("band_r", fontName="NotoKR", fontSize=8, leading=11, textColor=_c("#DCE8FF"), alignment=TA_RIGHT),
        "title": ParagraphStyle("title", fontName="NotoKR-XBold", fontSize=19, leading=24, textColor=_c(INK), wordWrap="CJK"),
        "subtitle": ParagraphStyle("subtitle", fontName="NotoKR", fontSize=9.5, leading=13, textColor=_c(MUTED), wordWrap="CJK"),
        "grade": ParagraphStyle("grade", fontName="NotoKR-Bold", fontSize=11, leading=14, alignment=TA_RIGHT, wordWrap="CJK"),
        "score": ParagraphStyle("score", fontName="NotoKR-XBold", fontSize=18, leading=22, alignment=TA_RIGHT, textColor=_c(BLUE)),
        "stat_label": ParagraphStyle("stat_label", fontName="NotoKR", fontSize=8, leading=10.5, textColor=_c(MUTED), alignment=TA_CENTER),
        "stat_val": ParagraphStyle("stat_val", fontName="NotoKR-XBold", fontSize=14, leading=18, alignment=TA_CENTER, textColor=_c(INK)),
        "sec": ParagraphStyle("sec", fontName="NotoKR-XBold", fontSize=12.5, leading=16, textColor=_c(INK), spaceBefore=2),
        "body": ParagraphStyle("body", fontName="NotoKR", fontSize=9.2, leading=14.2, textColor=_c(INK), wordWrap="CJK"),
        "small": ParagraphStyle("small", fontName="NotoKR", fontSize=8.2, leading=11.6, textColor=_c(MUTED), wordWrap="CJK"),
        "label_blue": ParagraphStyle("label_blue", fontName="NotoKR-Bold", fontSize=8.6, leading=11, textColor=_c(BLUE), wordWrap="CJK"),
        "summary": ParagraphStyle("summary", fontName="NotoKR-Bold", fontSize=10.2, leading=15, textColor=_c("#163366"), wordWrap="CJK"),
        "th": ParagraphStyle("th", fontName="NotoKR-Bold", fontSize=8.4, leading=11, textColor=colors.white, wordWrap="CJK"),
        "td": ParagraphStyle("td", fontName="NotoKR", fontSize=8.4, leading=11.8, textColor=_c(INK), wordWrap="CJK"),
        "td_b": ParagraphStyle("td_b", fontName="NotoKR-Bold", fontSize=8.6, leading=11.8, textColor=_c(INK), wordWrap="CJK"),
        "td_small": ParagraphStyle("td_small", fontName="NotoKR", fontSize=7.7, leading=10.4, textColor=_c(SUB), wordWrap="CJK"),
        "q": ParagraphStyle("q", fontName="NotoKR-Bold", fontSize=9.6, leading=13.4, textColor=_c(INK), wordWrap="CJK"),
        "why": ParagraphStyle("why", fontName="NotoKR", fontSize=8.2, leading=11.4, textColor=_c(MUTED), wordWrap="CJK"),
        "nego": ParagraphStyle("nego", fontName="NotoKR-Bold", fontSize=9.8, leading=15, textColor=_c("#163366"), wordWrap="CJK"),
        "legend": ParagraphStyle("legend", fontName="NotoKR", fontSize=7.8, leading=11, textColor=_c(SUB), wordWrap="CJK"),
    }


def _section_title(st: Dict[str, ParagraphStyle], text: str) -> Table:
    p = Paragraph(f'<font color="{BLUE}"><b>■</b></font>  {escape(text)}', st["sec"])
    t = Table([[p]], colWidths=[515])
    t.setStyle(TableStyle([
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
    ]))
    return t


def _band(st: Dict[str, ParagraphStyle], right_text: str) -> Table:
    t = Table(
        [[
            Paragraph(f'기록부팩폭  <font color="#DCE8FF">|</font>  상세 판독 리포트', st["band_l"]),
            Paragraph(escape(right_text), st["band_r"]),
        ]],
        colWidths=[260, 255],
    )
    t.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), _c(BLUE)),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (0, 0), 12),
        ("RIGHTPADDING", (1, 0), (1, 0), 12),
        ("TOPPADDING", (0, 0), (-1, -1), 7),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
    ]))
    return t


def _stat_row(st: Dict[str, ParagraphStyle], d: Dict[str, Any]) -> Table:
    acc = d["accident_history"]
    acc_color = DANGER if acc == "있음" else (OK if acc == "없음" else WARN)
    acc_bg = DANGER_SOFT if acc == "있음" else (OK_SOFT if acc == "없음" else WARN_SOFT)
    frame = d["frame_count"]
    outer = d["outer_count"]
    leak = d["leak_count"]

    labels = ["법정 사고이력", "골격 수리", "외판 수리", "누유"]
    vals = [
        (acc, acc_color),
        (f"{frame}곳", DANGER if frame > 0 else OK),
        (f"{outer}곳", WARN if outer > 0 else OK),
        ("없음" if leak == 0 else f"{leak}건", WARN if leak > 0 else OK),
    ]
    bgs = [acc_bg, SOFT, SOFT, SOFT]

    row0 = [Paragraph(l, st["stat_label"]) for l in labels]
    row1 = [Paragraph(f'<font color="{vals[i][1]}">{escape(vals[i][0])}</font>', st["stat_val"]) for i in range(4)]
    t = Table([row0, row1], colWidths=[128.75] * 4)
    style = [
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("ALIGN", (0, 0), (-1, -1), "CENTER"),
        ("TOPPADDING", (0, 0), (-1, 0), 8),
        ("BOTTOMPADDING", (0, 0), (-1, 0), 1),
        ("TOPPADDING", (0, 1), (-1, 1), 0),
        ("BOTTOMPADDING", (0, 1), (-1, 1), 9),
        ("LEFTPADDING", (0, 0), (-1, -1), 6),
        ("RIGHTPADDING", (0, 0), (-1, -1), 6),
        ("LINEAFTER", (0, 0), (-2, -1), 0.6, colors.white),
    ]
    for i in range(4):
        style.append(("BACKGROUND", (i, 0), (i, 1), _c(bgs[i])))
    t.setStyle(TableStyle(style))
    return t


def _boxed(paragraph: Paragraph, bg: str, border: str | None = None, pad: int = 9) -> Table:
    t = Table([[paragraph]], colWidths=[515])
    style = [
        ("BACKGROUND", (0, 0), (-1, -1), _c(bg)),
        ("LEFTPADDING", (0, 0), (-1, -1), 11),
        ("RIGHTPADDING", (0, 0), (-1, -1), 11),
        ("TOPPADDING", (0, 0), (-1, -1), pad),
        ("BOTTOMPADDING", (0, 0), (-1, -1), pad),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
    ]
    if border:
        style.append(("BOX", (0, 0), (-1, -1), 0.6, _c(border)))
    t.setStyle(TableStyle(style))
    return t


def _repairs_table(st: Dict[str, ParagraphStyle], d: Dict[str, Any]) -> Table:
    head = ["부위", "구분", "기호", "해석", "리스크 · 체크 포인트"]
    rows = [[Paragraph(h, st["th"]) for h in head]]
    for r in d["repairs"]:
        cat_color = CATEGORY_COLORS.get(r["category"], MUTED)
        rows.append([
            Paragraph(escape(r["part"]), st["td_b"]),
            Paragraph(f'<font color="{cat_color}"><b>{escape(r["category_label"])}</b></font>', st["td_small"]),
            Paragraph(f'<b>{escape(r["code"])}</b>', st["td_b"]),
            Paragraph(escape(r["note"] or "-"), st["td_small"]),
            Paragraph(escape(r["risk"] or "-"), st["td_small"]),
        ])
    if len(rows) == 1:
        rows.append([
            Paragraph("기록부상 수리·누유 표기 없음 — 별지 제82호 판독 결과 특이 이력이 확인되지 않았습니다.", st["td"]), "", "", "", "",
        ])

    t = Table(rows, colWidths=[76, 62, 46, 152, 179], repeatRows=1)
    style = [
        ("BACKGROUND", (0, 0), (-1, 0), _c(BLUE_DARK)),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("GRID", (0, 0), (-1, -1), 0.5, _c(LINE)),
        ("LEFTPADDING", (0, 0), (-1, -1), 6),
        ("RIGHTPADDING", (0, 0), (-1, -1), 6),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
    ]
    for i in range(1, len(rows)):
        if i % 2 == 0:
            style.append(("BACKGROUND", (0, i), (-1, i), _c("#F8FAFD")))
    t.setStyle(TableStyle(style))
    if len(rows) == 2 and d["repairs"] == []:
        t.setStyle(TableStyle([("SPAN", (0, 1), (-1, 1))]))
    return t


def _bullets(items: List[str], st: Dict[str, ParagraphStyle]) -> Table:
    rows = [[Paragraph(f'<font color="{BLUE}"><b>•</b></font>  {escape(t)}', st["body"])] for t in items]
    t = Table(rows, colWidths=[515])
    t.setStyle(TableStyle([
        ("LEFTPADDING", (0, 0), (-1, -1), 2),
        ("RIGHTPADDING", (0, 0), (-1, -1), 2),
        ("TOPPADDING", (0, 0), (-1, -1), 2.5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 2.5),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
    ]))
    return t


def _questions_table(st: Dict[str, ParagraphStyle], questions: List[Dict[str, str]]) -> Table:
    rows = []
    for i, q in enumerate(questions, 1):
        qline = Paragraph(f'<font color="{BLUE}"><b>□</b></font>  <font color="{BLUE}"><b>{i}.</b></font>  {escape(q["q"])}', st["q"])
        why = Paragraph(f'<font color="{BLUE_DARK}"><b>왜 물어봐야 하나</b></font> — {escape(q["why"] or "현장에서 실물로 확인이 필요한 항목입니다.")}', st["why"])
        rows.append([qline, why])
    if not rows:
        rows = [[Paragraph("기록부상 특이 사항이 없어 기본 현장 확인 질문만 제공합니다.", st["body"]), ""]]
    t = Table(rows, colWidths=[300, 215])
    t.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LINEBELOW", (0, 0), (-1, -2), 0.5, _c(LINE)),
        ("BOX", (0, 0), (-1, -1), 0.6, _c(LINE)),
        ("LEFTPADDING", (0, 0), (-1, -1), 9),
        ("RIGHTPADDING", (0, 0), (-1, -1), 8),
        ("TOPPADDING", (0, 0), (-1, -1), 6),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
    ]))
    return t


def _compare_table(st: Dict[str, ParagraphStyle], compare: List[Dict[str, Any]]) -> Table:
    n = len(compare)
    col_w = (515 - 70) / n
    head = [Paragraph("항목", st["th"])] + [Paragraph(escape(c["name"]), st["th"]) for c in compare]
    rows = [head]

    def row(label: str, cells: List[str], bold: bool = False):
        rows.append([Paragraph(label, st["td_b"])] + [Paragraph(cell, st["td"] if bold else st["td_small"]) for cell in cells])

    grades = []
    for c in compare:
        gc, _ = _grade_colors(c["grade"])
        grades.append(f'<font color="{gc}"><b>{escape(c["grade_text"] or c["grade"])}</b></font> · {escape(c["score"])}')
    row("판정 등급", grades, bold=True)
    row("법정 사고이력", [escape(c["accident_history"]) for c in compare], bold=True)
    row("골격(주요 뼈대)", [escape(c["frame"]) for c in compare])
    row("외판 교환·수리", [escape(c["outer"]) for c in compare])
    row("누유·누수", [escape(c["leak"]) for c in compare])
    row("현장 액션", [escape(c["action"]) for c in compare])
    if any(c["summary"] for c in compare):
        row("한 줄 결론", [escape(c["summary"] or "-") for c in compare])

    t = Table(rows, colWidths=[70] + [col_w] * n, repeatRows=1)
    style = [
        ("BACKGROUND", (0, 0), (-1, 0), _c(BLUE_DARK)),
        ("BACKGROUND", (0, 1), (0, -1), _c(SOFT)),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("GRID", (0, 0), (-1, -1), 0.5, _c(LINE)),
        ("LEFTPADDING", (0, 0), (-1, -1), 5),
        ("RIGHTPADDING", (0, 0), (-1, -1), 5),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
    ]
    t.setStyle(TableStyle(style))
    return t


def _story_single(d: Dict[str, Any], st: Dict[str, ParagraphStyle]) -> List[Any]:
    story: List[Any] = []
    story.append(_band(st, "자동차관리법 시행규칙 별지 제82호(2023-06-09 개정) 기준"))
    story.append(Spacer(1, 10))

    gc, gs = _grade_colors(d["grade"])
    title_cell = [Paragraph(escape(d["car_name"]), st["title"])]
    if d["subtitle"]:
        title_cell.append(Paragraph(escape(d["subtitle"]), st["subtitle"]))
    right_cell = [
        Paragraph(f'<font color="{gc}">{escape(d["grade_text"])}</font>', st["grade"]),
        Paragraph(escape(d["score"]), st["score"]),
    ]
    t = Table([[title_cell, right_cell]], colWidths=[365, 150])
    t.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("BACKGROUND", (1, 0), (1, 0), _c(gs)),
        ("LEFTPADDING", (0, 0), (0, 0), 0),
        ("RIGHTPADDING", (1, 0), (1, 0), 10),
        ("TOPPADDING", (0, 0), (-1, -1), 8),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
    ]))
    story.append(t)
    story.append(Spacer(1, 8))

    story.append(_stat_row(st, d))
    story.append(Spacer(1, 10))

    # 한 줄 결론
    summary_text = d["summary"] or _default_summary(d)
    summ = Table(
        [[Paragraph("한 줄 결론", st["label_blue"])], [Paragraph(escape(summary_text), st["summary"])]],
        colWidths=[515],
    )
    summ.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), _c(BLUE_SOFT)),
        ("BOX", (0, 0), (-1, -1), 0.7, _c("#C9DDFF")),
        ("LEFTPADDING", (0, 0), (-1, -1), 11),
        ("RIGHTPADDING", (0, 0), (-1, -1), 11),
        ("TOPPADDING", (0, 0), (-1, 0), 8),
        ("BOTTOMPADDING", (0, 0), (-1, 0), 1),
        ("TOPPADDING", (0, 1), (-1, 1), 0),
        ("BOTTOMPADDING", (0, 1), (-1, 1), 9),
    ]))
    story.append(summ)
    story.append(Spacer(1, 12))

    # 1. 상세 판독표
    story.append(_section_title(st, "1. 별지 제82호 기준 상세 판독표"))
    story.append(Spacer(1, 3))
    story.append(_repairs_table(st, d))
    story.append(Spacer(1, 4))
    story.append(_boxed(Paragraph(escape(SYMBOL_LEGEND), st["legend"]), SOFT, pad=6))
    story.append(Spacer(1, 12))

    # 2. 누유·보증·서류 누락
    story.append(CondPageBreak(150))
    story.append(_section_title(st, "2. 누유 · 보증 · 서류 누락 점검 안내"))
    story.append(Spacer(1, 3))
    items: List[str] = []
    if d["leaks"]:
        items.append(
            f"누유 표기: {' / '.join(d['leaks'])} — 엔진·미션 미세누유는 인도 후 진행될 수 있으니 "
            "출고 전 조치(정비 또는 가격 반영) 여부를 계약서에 문장으로 남기세요."
        )
    else:
        items.append("누유 표기 없음 — 그래도 인도 전 리프트 하부(엔진·미션 오일팬, 로커커버) 육안 확인을 권장합니다.")
    if d["missing_fields"]:
        items.append(f"사진에서 확인되지 않은 칸: {', '.join(d['missing_fields'])} — 원본 기록부로 값을 대조하세요.")
    else:
        items.append("차대번호·점검일자·보증유형까지 확인된 상태 — 누락 칸 없음.")
    warranty_txt = (
        "성능점검일로부터 30일 또는 주행 2,000km 이내 고장은 성능점검 보증(보험사보증 또는 매매업자 보증) 대상 여부를 "
        "확인하세요. 계약서에 보증 유형과 보증기간을 반드시 기재해야 합니다."
    )
    if d["warranty_note"]:
        warranty_txt += f" ({d['warranty_note']})"
    items.append(warranty_txt)
    story.append(_bullets(items, st))
    story.append(Spacer(1, 12))

    # 3. 현장 질문 5개 (표 전체를 한 페이지에 유지)
    q_count = len(d["questions"]) or 5
    story.append(KeepTogether([
        _section_title(st, f"3. 현장 질문 {q_count}개 체크리스트"),
        Spacer(1, 3),
        _questions_table(st, d["questions"]),
        Spacer(1, 12),
    ]))

    # 4. 협상 멘트 + 체크리스트
    story.append(CondPageBreak(150))
    story.append(_section_title(st, "4. 복붙용 가격 협상 멘트 · 계약 전 필수 체크리스트"))
    story.append(Spacer(1, 3))
    nego_text = d["negotiation"] or "기록부상 확인된 수리·누유 이력을 근거로 동급 시세 대비 가격 조정 여지가 있는지 문의드립니다."
    nego = Table(
        [[Paragraph("복붙용 가격 협상 멘트", st["label_blue"])], [Paragraph(escape(nego_text), st["nego"])]],
        colWidths=[515],
    )
    nego.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), _c(BLUE_SOFT)),
        ("BOX", (0, 0), (-1, -1), 0.7, _c("#C9DDFF")),
        ("LEFTPADDING", (0, 0), (-1, -1), 11),
        ("RIGHTPADDING", (0, 0), (-1, -1), 11),
        ("TOPPADDING", (0, 0), (-1, 0), 8),
        ("BOTTOMPADDING", (0, 0), (-1, 0), 1),
        ("TOPPADDING", (0, 1), (-1, 1), 1),
        ("BOTTOMPADDING", (0, 1), (-1, 1), 9),
    ]))
    story.append(nego)
    story.append(Spacer(1, 6))
    story.append(Paragraph(f'<font color="{BLUE}"><b>계약 전 필수 체크리스트</b></font>', st["body"]))
    story.append(Spacer(1, 2))
    checklist = [f"□  {c}" for c in d["checklist"]]
    story.append(_bullets(checklist, st))

    if d["compare"]:
        story.append(Spacer(1, 12))
        story.append(CondPageBreak(170))
        story.append(_section_title(st, "5. 3대 비교 요약"))
        story.append(Spacer(1, 3))
        story.append(_compare_table(st, d["compare"]))

    story.append(Spacer(1, 12))
    story.append(_boxed(Paragraph(escape(DISCLAIMER), st["small"]), SOFT, pad=7))
    return story


def _story_compare(d: Dict[str, Any], st: Dict[str, ParagraphStyle]) -> List[Any]:
    story: List[Any] = []
    story.append(_band(st, "자동차관리법 시행규칙 별지 제82호(2023-06-09 개정) 기준"))
    story.append(Spacer(1, 10))
    story.append(Paragraph(escape(d["car_name"] or "3대 비교 리포트"), st["title"]))
    if d["subtitle"]:
        story.append(Paragraph(escape(d["subtitle"]), st["subtitle"]))
    story.append(Spacer(1, 10))

    story.append(_section_title(st, "1. 3대 나란히 비교표"))
    story.append(Spacer(1, 3))
    story.append(_compare_table(st, d["compare"]))
    story.append(Spacer(1, 12))

    story.append(CondPageBreak(160))
    story.append(_section_title(st, "2. 차량별 한 줄 결론"))
    story.append(Spacer(1, 3))
    rows = []
    for c in d["compare"]:
        gc, gs = _grade_colors(c["grade"])
        rows.append([
            Paragraph(f'<font color="{gc}"><b>{escape(c["name"])}</b></font>', st["td_b"]),
            Paragraph(f'<font color="{gc}"><b>{escape(c["grade_text"] or c["grade"])}</b></font> · {escape(c["score"])}', st["td_b"]),
            Paragraph(escape(c["summary"] or c["action"] or "-"), st["td_small"]),
        ])
    ct = Table(rows, colWidths=[130, 100, 285])
    ct.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LINEBELOW", (0, 0), (-1, -2), 0.5, _c(LINE)),
        ("BOX", (0, 0), (-1, -1), 0.6, _c(LINE)),
        ("LEFTPADDING", (0, 0), (-1, -1), 8),
        ("RIGHTPADDING", (0, 0), (-1, -1), 8),
        ("TOPPADDING", (0, 0), (-1, -1), 7),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
    ]))
    story.append(ct)
    story.append(Spacer(1, 12))

    story.append(CondPageBreak(150))
    story.append(_section_title(st, "3. 3대 공통 계약 전 필수 체크리스트"))
    story.append(Spacer(1, 3))
    story.append(_bullets([f"□  {c}" for c in d["checklist"]], st))
    story.append(Spacer(1, 10))
    story.append(_boxed(Paragraph(escape(SYMBOL_LEGEND), st["legend"]), SOFT, pad=6))
    story.append(Spacer(1, 12))
    story.append(_boxed(Paragraph(escape(DISCLAIMER), st["small"]), SOFT, pad=7))
    return story


def _default_summary(d: Dict[str, Any]) -> str:
    if d["accident_history"] == "있음":
        return (
            f"법정 기준 사고이력 있음 — 골격 수리 {d['frame_count']}곳, 외판 수리 {d['outer_count']}곳, "
            f"누유 {d['leak_count']}건. 정비 영수증과 하부 점검 없이는 계약을 권하지 않습니다."
        )
    if d["accident_history"] == "없음":
        return (
            f"법정 기준 사고이력 없음 — 외판 수리 {d['outer_count']}곳, 누유 {d['leak_count']}건. "
            "수리 영수증과 실차 상태만 확인되면 진행할 수 있는 후보입니다."
        )
    return "사진만으로 판단이 어려운 항목이 있습니다. 원본 기록부로 확인한 뒤 계약을 진행하세요."


class _NumberedCanvas(rl_canvas.Canvas):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._saved_pages: List[Dict[str, Any]] = []

    def showPage(self):  # noqa: N802
        self._saved_pages.append(dict(self.__dict__))
        self._startPage()

    def save(self):
        total = len(self._saved_pages)
        for state in self._saved_pages:
            self.__dict__.update(state)
            self._draw_footer(total)
            super().showPage()
        super().save()

    def _draw_footer(self, total: int) -> None:
        self.saveState()
        w, h = A4
        self.setStrokeColor(_c(LINE))
        self.setLineWidth(0.6)
        self.line(40, 40, w - 40, 40)
        self.setFont("NotoKR", 6.9)
        self.setFillColor(_c(MUTED))
        self.drawString(40, 29, DISCLAIMER)
        self.setFont("NotoKR-Bold", 7.4)
        self.setFillColor(_c(BLUE))
        self.drawRightString(w - 40, 29, f"{self._pageNumber} / {total}")
        if self._pageNumber > 1:
            self.setFont("NotoKR-Bold", 7.2)
            self.setFillColor(_c(BLUE))
            self.drawString(40, h - 26, "기록부팩폭 · 상세 판독 리포트")
            self.setFont("NotoKR", 7.2)
            self.setFillColor(_c(MUTED))
            self.drawRightString(w - 40, h - 26, "자동차관리법 시행규칙 별지 제82호(2023-06-09 개정) 기준")
        self.restoreState()


def build_report_pdf(raw: Dict[str, Any]) -> bytes:
    """A4 PDF 바이트 반환 (브라우저·헤드리스 엔진 없이 ReportLab만 사용)."""
    _ensure_fonts()
    d = normalize_payload(raw)
    st = _styles()

    buf = io.BytesIO()
    doc = BaseDocTemplate(
        buf,
        pagesize=A4,
        leftMargin=40,
        rightMargin=40,
        topMargin=40,
        bottomMargin=50,
        title=f"기록부팩폭 상세 판독 리포트 - {d['car_name']}",
        author="기록부팩폭",
        subject="자동차관리법 시행규칙 별지 제82호 기준 중고차 성능점검기록부 판독 리포트",
    )
    frame = Frame(40, 50, A4[0] - 80, A4[1] - 90, id="main", leftPadding=0, rightPadding=0, topPadding=0, bottomPadding=0)
    doc.addPageTemplates([PageTemplate(id="report", frames=[frame])])

    if d["mode"] == "compare" and d["compare"]:
        story = _story_compare(d, st)
    else:
        story = _story_single(d, st)

    doc.build(story, canvasmaker=_NumberedCanvas)
    return buf.getvalue()


# ================================================================ PNG


def build_summary_png(raw: Dict[str, Any]) -> bytes:
    """1080×1600 현장용 요약 카드 PNG 바이트 반환 (Pillow만 사용)."""
    from PIL import Image, ImageDraw, ImageFont

    d = normalize_payload(raw)
    W, H = 1080, 1600
    M = 56
    img = Image.new("RGB", (W, H), WHITE)
    dr = ImageDraw.Draw(img)

    def F(key: str, size: int):
        return ImageFont.truetype(str(FONTS_DIR / FONT_FILES[key]), size)

    def tw(text: str, font) -> float:
        return dr.textlength(text, font=font)

    def wrap(text: str, font, maxw: float) -> List[str]:
        lines: List[str] = []
        for para in str(text).split("\n"):
            words = para.split(" ")
            cur = ""
            for w in words:
                cand = (cur + " " + w).strip()
                if tw(cand, font) <= maxw:
                    cur = cand
                    continue
                if cur:
                    lines.append(cur)
                if tw(w, font) <= maxw:
                    cur = w
                else:
                    chunk = ""
                    for ch in w:
                        if tw(chunk + ch, font) <= maxw:
                            chunk += ch
                        else:
                            if chunk:
                                lines.append(chunk)
                            chunk = ch
                    cur = chunk
            lines.append(cur)
        return lines or [""]

    def fit_font(key: str, size: int, text: str, maxw: float, min_size: int = 20):
        while size > min_size and tw(text, F(key, size)) > maxw:
            size -= 1
        return F(key, size)

    # ---- header
    dr.rectangle([0, 0, W, 252], fill=BLUE)
    dr.rounded_rectangle([M, 42, M + 54, 42 + 54], radius=15, fill=WHITE)
    dr.text((M + 27, 69), "X", font=F("xb", 32), fill=BLUE, anchor="mm")
    dr.text((M + 70, 42), "기록부팩폭", font=F("xb", 34), fill=WHITE)
    dr.text((M + 70, 84), "현장용 요약 카드", font=F("r", 22), fill="#CFE0FF")
    dr.text((W - M, 58), "자동차관리법 별지 제82호 기준", font=F("r", 21), fill="#DCE8FF", anchor="ra")

    name_font = fit_font("xb", 50, d["car_name"], W - 2 * M, min_size=30)
    dr.text((M, 132), d["car_name"], font=name_font, fill=WHITE)
    if d["subtitle"]:
        sub_font = fit_font("r", 23, d["subtitle"], W - 2 * M, min_size=16)
        dr.text((M, 200), d["subtitle"], font=sub_font, fill="#DCE8FF")

    # ---- grade / score card
    gc_hex, gs_hex = _grade_colors(d["grade"])
    card_top, card_bot = 274, 432
    dr.rounded_rectangle([M + 2, card_top + 5, W - M + 2, card_bot + 5], radius=28, fill="#E9EEF6")
    dr.rounded_rectangle([M, card_top, W - M, card_bot], radius=28, fill=WHITE, outline=LINE, width=2)

    g_font = F("b", 31)
    pill_text = d["grade_text"]
    pill_w = int(tw(pill_text, g_font)) + 46
    dr.rounded_rectangle([M + 28, card_top + 28, M + 28 + pill_w, card_top + 28 + 58], radius=29, fill=gs_hex, outline=gc_hex, width=2)
    dr.text((M + 28 + pill_w / 2, card_top + 28 + 29), pill_text, font=g_font, fill=gc_hex, anchor="mm")

    acc = d["accident_history"]
    acc_col = DANGER if acc == "있음" else (OK if acc == "없음" else WARN)
    acc_x = M + 30
    dr.text((acc_x, card_top + 102), "법정 기준 사고이력", font=F("r", 21), fill=MUTED)
    acc_x += int(tw("법정 기준 사고이력", F("r", 21))) + 14
    dr.text((acc_x, card_top + 96), acc, font=F("xb", 30), fill=acc_col)
    if d["missing_fields"]:
        acc_x += int(tw(acc, F("xb", 30))) + 16
        dr.text((acc_x, card_top + 102), f"서류 누락 {len(d['missing_fields'])}칸", font=F("b", 21), fill=WARN)

    dr.text((W - M - 30, card_top + 24), "1차 판독 점수", font=F("r", 21), fill=MUTED, anchor="ra")
    dr.text((W - M - 30, card_top + 54), d["score"], font=F("xb", 62), fill=BLUE, anchor="ra")

    # ---- stat tiles
    y = 458
    tile_h = 132
    gap = 16
    tile_w = (W - 2 * M - gap * 3) // 4
    stats = [
        ("법정 사고이력", acc, acc_col),
        ("골격 수리", f"{d['frame_count']}곳", DANGER if d["frame_count"] > 0 else OK),
        ("외판 수리", f"{d['outer_count']}곳", WARN if d["outer_count"] > 0 else OK),
        ("누유", "없음" if d["leak_count"] == 0 else f"{d['leak_count']}건", WARN if d["leak_count"] > 0 else OK),
    ]
    for i, (label, val, col) in enumerate(stats):
        x0 = M + i * (tile_w + gap)
        dr.rounded_rectangle([x0, y, x0 + tile_w, y + tile_h], radius=24, fill=SOFT)
        dr.text((x0 + tile_w / 2, y + 34), label, font=F("r", 22), fill=MUTED, anchor="mm")
        vf = fit_font("xb", 36, val, tile_w - 24, min_size=24)
        dr.text((x0 + tile_w / 2, y + 84), val, font=vf, fill=col, anchor="mm")
    y += tile_h + 22

    # ---- 한 줄 결론
    summary_text = d["summary"] or _default_summary(d)
    s_font = F("b", 28)
    s_lines = wrap(summary_text, s_font, W - 2 * M - 56)
    s_lh = 39
    box_h = 54 + len(s_lines) * s_lh + 16
    dr.rounded_rectangle([M, y, W - M, y + box_h], radius=24, fill=BLUE_SOFT, outline="#C9DDFF", width=2)
    dr.text((M + 28, y + 16), "한 줄 결론", font=F("b", 22), fill=BLUE)
    ty = y + 50
    for ln in s_lines:
        dr.text((M + 28, ty), ln, font=s_font, fill="#163366")
        ty += s_lh
    y += box_h + 22

    # ---- 핵심 판독 포인트
    footer_top = H - 72
    dr.text((M, y), "핵심 판독 포인트", font=F("xb", 30), fill=INK)
    y += 42

    repairs = d["repairs"][:4]
    level_colors = {"ok": (OK, OK_SOFT), "warn": (WARN, WARN_SOFT), "danger": (DANGER, DANGER_SOFT)}
    cat_text_color = {"frame": DANGER, "conditional": WARN, "outer": BLUE_DARK, "leak": WARN, "other": MUTED}

    if not repairs:
        dr.rounded_rectangle([M, y, W - M, y + 96], radius=20, fill=OK_SOFT, outline="#A7F3D0", width=2)
        dr.text((M + 26, y + 26), "기록부상 수리·누유 표기 없음", font=F("b", 28), fill=OK)
        dr.text((M + 26, y + 64), "별지 제82호 판독 결과 특이 이력이 확인되지 않았습니다.", font=F("r", 21), fill=SUB)
        y += 96 + 18
    else:
        for r in repairs:
            lc, lbg = level_colors.get(r["level"], (WARN, WARN_SOFT))
            note_font = F("r", 21)
            note_lines = wrap(r["note"] or "-", note_font, W - 2 * M - 210)[:2]
            item_h = 12 + 34 + 2 + len(note_lines) * 28 + 12
            dr.rounded_rectangle([M, y, W - M, y + item_h], radius=18, fill=WHITE, outline=LINE, width=2)
            pf = fit_font("b", 27, r["part"], 380, min_size=19)
            dr.text((M + 22, y + 10), r["part"], font=pf, fill=INK)
            part_w = int(tw(r["part"], pf))
            cat_txt = r["category_label"]
            cc = cat_text_color.get(r["category"], MUTED)
            dr.text((M + 22 + part_w + 14, y + 16), cat_txt, font=F("b", 20), fill=cc)
            cf = F("b", 23)
            code_txt = r["code"]
            cw = int(tw(code_txt, cf)) + 32
            dr.rounded_rectangle([W - M - 20 - cw, y + 10, W - M - 20, y + 10 + 40], radius=20, fill=lbg, outline=lc, width=2)
            dr.text((W - M - 20 - cw / 2, y + 10 + 20), code_txt, font=cf, fill=lc, anchor="mm")
            ny = y + 48
            for ln in note_lines:
                dr.text((M + 22, ny), ln, font=note_font, fill=SUB)
                ny += 28
            y += item_h + 8

    # ---- 현장 질문 (남는 공간만큼 최대 3개)
    y += 8
    remaining = footer_top - y
    qf = F("b", 24)
    wf = F("r", 20)
    q_blocks = []
    for i, q in enumerate(d["questions"][:3], 1):
        q_lines = wrap(q["q"], qf, W - 2 * M - 78)[:2]
        why_lines = wrap(q["why"], wf, W - 2 * M - 80)[:1] if q["why"] else []
        qh = len(q_lines) * 33 + (30 if why_lines else 0) + 12
        q_blocks.append((i, q_lines, why_lines, qh))
    fit_count = 0
    used = 46  # heading
    for blk in q_blocks:
        if used + blk[3] <= remaining:
            used += blk[3]
            fit_count += 1
        else:
            break
    if fit_count > 0:
        dr.text((M, y), f"현장 질문 TOP {fit_count}", font=F("xb", 30), fill=INK)
        y += 46
        for i, q_lines, why_lines, qh in q_blocks[:fit_count]:
            dr.ellipse([M, y + 2, M + 34, y + 36], fill=BLUE)
            dr.text((M + 17, y + 19), str(i), font=F("b", 22), fill=WHITE, anchor="mm")
            for j, ln in enumerate(q_lines):
                dr.text((M + 48, y + j * 33), ln, font=qf, fill=INK)
            if why_lines:
                wy = y + len(q_lines) * 33 + 2
                dr.text((M + 48, wy), "왜: " + why_lines[0], font=wf, fill=MUTED)
            y += qh

    # ---- 복붙용 협상 멘트 (공간이 남을 때만)
    rem = footer_top - y
    if d["negotiation"] and rem > 150:
        y += 10
        rem = footer_top - y
        nf = F("b", 23)
        n_lines = wrap(d["negotiation"], nf, W - 2 * M - 56)[:5]
        nh = 48 + len(n_lines) * 33 + 14
        if nh <= rem:
            dr.rounded_rectangle([M, y, W - M, y + nh], radius=22, fill=BLUE_SOFT, outline="#C9DDFF", width=2)
            dr.text((M + 28, y + 14), "복붙용 가격 협상 멘트", font=F("b", 22), fill=BLUE)
            ny = y + 46
            for ln in n_lines:
                dr.text((M + 28, ny), ln, font=nf, fill="#163366")
                ny += 33
            y += nh

    # ---- footer
    dr.line([M, H - 70, W - M, H - 70], fill=LINE, width=2)
    dr.text((M, H - 56), "자동차관리법 시행규칙 별지 제82호(2023-06-09 개정) 기준 참고용 리포트", font=F("r", 19), fill=MUTED)
    dr.text((W - M, H - 56), "car-check-factcheck.onrender.com", font=F("b", 19), fill=BLUE, anchor="ra")
    dr.text((M, H - 30), "최종 계약·법적 책임은 당사자에게 있습니다.", font=F("r", 19), fill=MUTED)

    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()
