# 🧊 냉장고 스냅 (Fridge Snap) v2

냉장고 사진 한 장을 올리면, **사진 구도 그대로의 일러스트** 위에 각 재료 위치마다
**품목 · 유통기한 · 한 줄 설명 말풍선**을 붙여 주는 웹앱입니다.
말풍선은 눌러서 바로 고칠 수 있고, 완성된 화면은 **PNG 이미지 한 장으로 저장**됩니다.
휴대폰 브라우저에서 카메라가 바로 열리고, 목록과 마지막 스냅은 그 브라우저에만 저장됩니다.
Render 무료 플랜에 그대로 올릴 수 있게 만들었습니다.

- 🎨 **일러스트 변환** — 찍은 사진의 구도·물건 배치를 유지한 밝고 귀여운 2D 일러스트 (Gemini 이미지 모델)
- 💬 **말풍선 스냅 뷰** — 품목 이모지·이름, `D-day` 배지, 유통기한, 짧은 설명이 재료 위치에 붙음
  - 말풍선끼리 겹치지 않게 자동으로 자리 보정, 탭하면 바로 수정
- 🖼️ **이미지로 저장** — 배경 일러스트 + 말풍선을 canvas로 고해상도 합성해 `fridge-snap-YYYYMMDD.png`로 다운로드
- ✏️ **말풍선 수정 시트** — 품목명 · 개수(`− / +`) · 유통기한 · 한 줄 설명 수정 및 삭제
- 🧾 **품목 분석** — 포장 라벨의 날짜를 그대로 판독, 날짜가 없는 신선식품은 권장 보관일로 추정,
  사진 안 위치(`x`,`y`)와 보관 팁(`note`)까지 함께 추출
- 📋 **하단 초심플 목록** — `총 N종 · 임박 M개`, 유통기한 임박순, 개수 조절, `D-day` 배지
- 🔑 **Gemini 키 하나**로 분석과 일러스트 모두 동작 (키가 없으면 데모 일러스트로 UI 체험)
- 🛟 **안전한 폴백** — 이미지 생성이 실패(무료 한도·모델 미지원·키 권한 등)해도 분석은 그대로 성공하고,
  원본 사진 위에 말풍선을 올려 보여 줍니다 (`illustration_fallback: true`)
- 🔒 사진은 서버에 저장하지 않고, 분석 직후 버립니다. 위치정보(EXIF)도 제거한 뒤 전송합니다.

---

## 1. 폴더 구성

```
fridge-snap/
├─ app.py              # Flask 서버: 화면 서빙 + /api/analyze(품목 분석·일러스트 병렬) + /api/health
├─ static/index.html   # 모바일 퍼스트 UI (프레임워크 없음, 파일 하나)
├─ tests/test_app.py   # mock 기반 백엔드 테스트
├─ requirements.txt    # flask, gunicorn, requests, pillow
├─ render.yaml         # Render Blueprint (한 번에 배포)
├─ .env.example        # 환경변수 예시
└─ README.md
```

## 2. 내 PC에서 먼저 실행해 보기 (선택)

```bash
cd fridge-snap
python3 -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env        # 키를 넣으면 실제 분석·일러스트, 비워두면 데모 모드
python app.py               # http://localhost:5000
```

테스트:

```bash
python3 -m unittest discover -s tests -v
```

> 휴대폰 카메라는 `https://` 또는 `localhost` 에서만 열립니다.

---

## 3. Gemini 무료 API 키 발급 (1분)

1. **https://aistudio.google.com/apikey** 접속 → 구글 계정으로 로그인
2. **「Create API key」** 클릭 → 프로젝트 선택(없으면 자동 생성) → 키 생성
3. `AIza...` 로 시작하는 키를 **복사**

> **일러스트 변환은 이미지 생성 모델이라 무료 등급에 포함되지 않을 수 있습니다.**
> 그 경우에도 앱은 멈추지 않고 원본 사진 위에 말풍선을 올려 정상 동작하며, 화면에
> "원본 사진 사용"이라고 표시됩니다. 이미지 모델을 쓰려면 결제가 활성화된 키가 필요합니다.
> OpenAI를 쓰고 싶다면 **https://platform.openai.com/api-keys** 에서 키를 만들면 됩니다
> (OpenAI 키만 있으면 품목 분석은 되지만 일러스트는 사진 폴백입니다).

---

## 4. GitHub에 올리고 Render에 배포 (3단계)

### ① GitHub에 올리기

이미 `hanjoon-ctrl/ICE` 저장소의 `fridge-snap/` 폴더에 올려 두셨다면, 아래 **v2에서 바뀐 파일**만
같은 경로에 다시 올리면 됩니다.

| 파일 | 바뀐 내용 |
|---|---|
| `fridge-snap/app.py` | 일러스트 변환(병렬 실행·폴백), 품목 좌표/설명, 데모 일러스트, v2 API |
| `fridge-snap/static/index.html` | 말풍선 스냅 뷰, 수정 시트, 이미지로 저장, localStorage v2 |
| `fridge-snap/tests/test_app.py` | v2 테스트 24개 |
| `fridge-snap/README.md` | v2 안내 |
| `fridge-snap/render.yaml` | 타임아웃 180초, `GEMINI_IMAGE_MODEL` 항목 추가 |
| `fridge-snap/.env.example` | `GEMINI_IMAGE_MODEL` 추가 |

새 저장소에 올리는 경우:

```bash
git init
git add .
git commit -m "냉장고 스냅 v2 — 일러스트 + 말풍선"
git branch -M main
git remote add origin https://github.com/<내아이디>/ICE.git
git push -u origin main
```

> `.env` 는 `.gitignore` 에 있어 올라가지 않습니다. 키는 절대 코드에 넣지 마세요.

### ② Render에서 Blueprint 배포

1. **https://dashboard.render.com** → **New +** → **Blueprint**
2. 저장소 선택 → **Connect** → `render.yaml` 을 읽어 서비스가 자동으로 잡힘
3. 화면에 뜨는 **GEMINI_API_KEY** 칸에 키를 붙여넣기 (OpenAI를 쓸 거면 `OPENAI_API_KEY`)
4. **Apply / Deploy** → 2~3분 뒤 `https://fridge-snap-xxxx.onrender.com` 주소 생성

> **Blueprint 대신 수동 배포**: New + → **Web Service** → 저장소 선택 →
> Build `pip install -r requirements.txt`,
> Start `gunicorn app:app --bind 0.0.0.0:$PORT --workers 1 --threads 8 --timeout 180`,
> Environment에 `GEMINI_API_KEY` 추가 → Create.

### ③ 주소 공유

나온 주소를 카카오톡으로 보내면 **누구나 접속해서 자기 냉장고를 찍고 쓸 수 있습니다.**
휴대폰 브라우저에서 **「홈 화면에 추가」** 하면 앱처럼 쓸 수 있습니다.

---

## 5. 환경변수

| 이름 | 필수 | 설명 |
|---|---|---|
| `GEMINI_API_KEY` | ① 또는 ② | Google AI Studio 키. 품목 분석 + 일러스트 변환 |
| `OPENAI_API_KEY` | ① 또는 ② | OpenAI 키. Gemini가 없거나 실패하면 분석을 대신 수행 (일러스트는 사진 폴백) |
| `GEMINI_MODEL` | 선택 | 품목 분석 모델, 기본 `gemini-2.5-flash` |
| `GEMINI_IMAGE_MODEL` | 선택 | 일러스트 모델을 직접 지정. 비워두면 `gemini-2.5-flash-image` → `gemini-2.5-flash-image-preview` → `gemini-3.1-flash-image` → `gemini-2.0-flash-exp-image-generation` 순으로 시도 |
| `OPENAI_MODEL` | 선택 | 기본 `gpt-4o-mini` |
| `OPENAI_BASE_URL` | 선택 | OpenAI 호환 서버 주소 |
| `RATE_LIMIT_PER_HOUR` | 선택 | IP당 시간당 분석 횟수, 기본 30 (내 키 보호용) |

> 키를 **둘 다** 넣으면 Gemini를 먼저 쓰고, 한도·오류 시 OpenAI로 자동 전환합니다.

## 6. 동작 방식

```
사진 업로드 → 서버에서 EXIF 제거·1600px JPEG로 축소
   ├─ (스레드 1) 품목 분석: Gemini 2.5 Flash → 이름·개수·단위·유통기한·위치(x,y%)·한 줄 설명
   └─ (스레드 2) 일러스트 변환: Gemini 이미지 모델 → 같은 구도의 2D 일러스트
        두 작업은 ThreadPoolExecutor로 병렬 실행 (체감 대기 약 절반)
→ JSON 응답: items[] + illustration(data URL) + image_size
→ 화면: 일러스트 위에 말풍선 배치(겹침 보정) → 탭해서 수정 → canvas로 PNG 저장
```

> 새로 찍은 스냅은 그 사진 기준으로 목록을 **새로 정리**합니다(이전 목록은 교체되고, 말풍선 좌표도 새 사진 기준).
> 일러스트는 저장용으로 한 번 더 축소해 localStorage에 넣고, 저장할 때는 원본 해상도로 다시 그립니다.

### v2 API 응답 예시

```json
{
  "ok": true,
  "demo": false,
  "provider": "gemini",
  "model": "gemini-2.5-flash",
  "items": [
    { "name": "대파", "emoji": "🌿", "qty": 1, "unit": "단", "expiry": "2026-12-10",
      "x": 28, "y": 52, "note": "키친타월에 싸서 냉장",
      "confidence_note": "권장 보관일 기준 추정" }
  ],
  "count": 1,
  "illustration": "data:image/jpeg;base64,...",
  "illustration_fallback": false,
  "illustration_model": "gemini-2.5-flash-image",
  "illustration_reason": null,
  "image_size": { "width": 960, "height": 1280 },
  "elapsed": 9.4
}
```

- `illustration_fallback: true` — 일러스트를 못 만들어 **원본 사진**을 배경으로 돌려준 상태.
  `illustration_reason` 에 사유(한도 초과·모델 미지원 등)가 담깁니다. 말풍선은 정상 동작합니다.
- `x`, `y` — 사진 안 품목 위치를 0~100 비율로. 좌표가 없으면 서버가 겹치지 않게 퍼뜨립니다.
- 키가 없으면 `demo: true`, 예시 SVG 일러스트 + 예시 품목 6개가 돌아옵니다.

```bash
curl https://<내주소>.onrender.com/api/health

curl -X POST https://<내주소>.onrender.com/api/analyze \
  -F "image=@fridge.jpg"
```

## 7. 무료 플랜 참고

- Render 무료 웹 서비스는 **15분간 접속이 없으면 잠들고**, 다음 접속 때 깨는 데 **30~60초** 걸립니다.
- 메모리 512MB라 gunicorn 워커 1개 + 스레드 8개로 설정했습니다.
- 사진은 12MB까지, 서버에서 긴 변 1600px JPEG로 줄여 AI에 보냅니다.
- **일러스트 변환은 이미지 1장당 과금되는 유료 기능**(Gemini 2.5 Flash Image 기준 약 $0.039/장)입니다.
  분석 요청 1번에 1장이 생성되고, 실패하면 과금되지 않습니다. `RATE_LIMIT_PER_HOUR`로 호출량을 조절하세요.

## 8. 문제가 생기면

| 증상 | 확인할 것 |
|---|---|
| 상단에 **데모 모드** 표시 | Render → Environment 에 `GEMINI_API_KEY` 가 있는지, 저장 후 재배포됐는지 |
| 말풍선은 뜨는데 **"원본 사진 사용"** | 이미지 모델 한도·권한 문제. 결제 활성화된 키인지, `GEMINI_IMAGE_MODEL` 이 맞는지 |
| `API 키가 유효하지 않아요` | 키 앞뒤 공백, 키를 만든 프로젝트가 맞는지 |
| `무료 사용량 한도를 넘었어요` | 잠시 후 재시도 또는 OpenAI 키 추가 |
| 카메라가 안 열림 | 주소가 `https://` 인지(배포 주소는 자동 HTTPS), 브라우저 카메라 권한 허용 |
| 첫 접속이 느림 | 무료 플랜 슬립 해제 시간(30~60초) — 정상입니다 |
| 이미지 저장이 안 됨 | iOS 사파리는 다운로드 위치가 "파일" 앱입니다. 다시 누르면 저장됩니다 |
| 말풍선이 겹침 | 화면을 세로로 돌리거나 말풍선을 눌러 내용을 줄이면 자동 재배치됩니다 |

## 9. 개인정보

- 업로드한 사진은 **서버 디스크에 저장하지 않습니다.** 메모리에서 축소·재인코딩해 AI에 전달하고 응답과 함께 버립니다.
- 재인코딩 과정에서 **촬영 위치·기기 정보(EXIF)가 제거**됩니다.
- 일러스트와 목록은 서버가 아니라 **그 브라우저의 localStorage** 에만 남습니다(일러스트는 저장용으로 한 번 더 축소).
  브라우저 데이터를 지우면 함께 지워집니다.
- 사진은 선택한 AI 제공자(Google 또는 OpenAI)의 API로 전송되며, 각 사의 API 약관이 적용됩니다.

---

즐거운 냉장고 정리 되세요! 🧊
