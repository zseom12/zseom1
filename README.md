# 중고차 기록부 팩폭 — 실제 배포·출시 패키지

## 파일 구성
- `rules.py` : 자동차관리법 별지 제82호 기준 **골격/외판 분류 룰 엔진** + 딜러 질문/협상 문장 생성기 (AI 환각 차단)
- `app.py` : FastAPI 백엔드 (`/api/guard` 0원 가드 · `/api/payment/confirm` 토스페이먼츠 승인 · `/api/analyze` 결제 후 정밀 판독, `detail: "high"` 고정 · `/api/report/pdf` 상세 리포트 PDF · `/api/report/png` 현장용 요약 카드 PNG · `/api/fetch-url` 엔카·KB차차차·케이카·헤이딜러 매물 URL 확인)
- `report.py` : ReportLab + Pillow 기반 PDF(A4 2쪽)·PNG(1080×1600) 생성기. 헤드리스 브라우저 없이 Render 무료 플랜(512MB·0.1 CPU)에서 동작하도록 설계
- `fonts/` : Noto Sans KR 서브셋 3종(Regular/Bold/ExtraBold, SIL OFL 1.1 — `fonts/OFL.txt`). 한글 전체 음절 + 라틴/기호 포함

## 로컬 테스트
```bash
pip install fastapi uvicorn httpx python-multipart pydantic reportlab pillow
python3 rules.py
uvicorn app:app --reload
```

## 출시 전 필수 체크리스트
1. **돈 0원 수요 검증 먼저:** 쇼츠·스레드에서 공개 매물 기록부 분석 콘텐츠로 300명 유입 → 결제 버튼 클릭률 **3% 이상** 확인 후 PG 계약 진행.
2. **사업자·통신판매업:** 개인사업자 등록 (연 매출 4,800만 원 미만 간이과세자 부가세 면제 검토) → 통신판매업 신고.
   - *참고:* 직장 외 사업소득이 **연 2,000만 원 초과**하면 건강보험 소득월액보험료가 별도 고지될 수 있음.
3. **PG 심사 (토스페이먼츠):**
   - 가입비 220,000원(VAT 별도) · 연관리비 110,000원(VAT 별도) · 일반 3.4%(VAT 별도)
   - 하단에 **사업자정보·통신판매업 번호·고객센터·이용약관·환불규정("열람 후 단순변심 제한 / 오판독 시 100% 환불")** 필수 노출.
4. **개인정보처리방침 (국외 이전 고지 필수):**
   - 이전 받는 업체(OpenAI 또는 Google) · 국가(미국 등) · 항목(성능점검기록부 이미지) · 보유기간(분석 즉시 메모리 파기, 서버 미저장).
5. **테스트셋 30장 검증:**
   - 엔카/KB차차차 저해상도 캡처본, `XW`/`WC` 중첩 기호, 특기사항 수기 메모, 2023-06-09 개정 전/후 양식 혼재 케이스 통과 여부 확인.
