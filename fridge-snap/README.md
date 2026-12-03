# 🧊 냉장고 스냅 (Fridge Snap)

냉장고 사진 한 장을 올리면 **품목 · 개수 · 유통기한**을 AI가 읽어서 정리해 주는 웹앱입니다.
휴대폰 브라우저에서 바로 카메라가 열리고, 목록은 그 휴대폰 브라우저에만 저장됩니다.
Render 무료 플랜에 그대로 올릴 수 있게 만들었습니다.

- 📸 **카메라로 찍기 / 앨범에서 고르기** — 사진을 고르면 바로 분석 시작
- 🧾 **포장 라벨의 날짜를 그대로 판독**, 날짜가 없는 신선식품은 권장 보관일로 추정
- ✏️ 분석 결과를 **한 번에 확인·수정·제외**한 뒤 목록에 추가
- ➖➕ **개수 조절**, 🚦 **D-day 배지**(만료 빨강 / D-3 이하 주황 / 여유 초록)
- 💾 새로고침해도 유지되는 로컬 저장(localStorage), `+ 직접 추가`
- 🔑 **Gemini 또는 OpenAI** 아무 키나 하나만 넣으면 동작 (키가 없으면 데모 모드로 UI 체험)
- 🔒 사진은 서버에 저장하지 않고, 분석 직후 버립니다. 위치정보(EXIF)도 제거한 뒤 전송합니다.

---

## 1. 폴더 구성

```
fridge-snap/
├─ app.py              # Flask 서버: 화면 서빙 + /api/analyze + /api/health
├─ static/index.html   # 모바일 퍼스트 UI (프레임워크 없음, 파일 하나)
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
cp .env.example .env        # 키를 넣으면 실제 분석, 비워두면 데모 모드
python app.py               # http://localhost:5000
```

> 휴대폰 카메라는 `https://` 또는 `localhost` 에서만 열립니다. 로컬에서 휴대폰으로 테스트하려면 배포 후 주소로 접속하는 게 가장 간단합니다.

---

## 3. Gemini 무료 API 키 발급 (1분)

1. **https://aistudio.google.com/apikey** 접속 → 구글 계정으로 로그인
2. **「Create API key」** 클릭 → 프로젝트 선택(없으면 자동 생성) → 키 생성
3. `AIza...` 로 시작하는 키를 **복사** (한 번만 보이니 메모)

> 무료 등급으로도 하루 수백 장 수준의 분석이 가능합니다. 무료 한도를 넘으면 앱에 "사용량 한도를 넘었어요" 안내가 뜹니다.
> OpenAI를 쓰고 싶다면 **https://platform.openai.com/api-keys** 에서 키를 만들면 됩니다(유료 크레딧 필요).

---

## 4. GitHub에 올리고 Render에 배포 (3단계)

### ① GitHub에 올리기

GitHub에서 새 저장소(예: `fridge-snap`)를 만들고, 이 폴더에서:

```bash
git init
git add .
git commit -m "냉장고 스냅 v1"
git branch -M main
git remote add origin https://github.com/<내아이디>/fridge-snap.git
git push -u origin main
```

> `.env` 는 `.gitignore` 에 있어 올라가지 않습니다. 키는 절대 코드에 넣지 마세요.

### ② Render에서 Blueprint 배포

1. **https://dashboard.render.com** → **New +** → **Blueprint**
2. 방금 만든 GitHub 저장소 선택 → **Connect**
3. `render.yaml` 을 읽어 서비스가 자동으로 잡힙니다. 화면에 뜨는 **GEMINI_API_KEY** 칸에 3번에서 복사한 키를 붙여넣기
   (OpenAI를 쓸 거면 `OPENAI_API_KEY` 에 넣고 Gemini 칸은 비워두면 됩니다)
4. **Apply / Deploy** 클릭 → 2~3분 뒤 `https://fridge-snap-xxxx.onrender.com` 주소가 나옵니다

### ③ 주소 공유

나온 주소를 카카오톡으로 보내면 **누구나 접속해서 자기 냉장고를 찍고 쓸 수 있습니다.**
휴대폰 브라우저에서 주소를 연 뒤 **「홈 화면에 추가」** 해두면 앱처럼 쓸 수 있습니다.

> **Blueprint 대신 수동 배포**를 원하면: New + → **Web Service** → 저장소 선택 →
> Build Command `pip install -r requirements.txt`, Start Command
> `gunicorn app:app --bind 0.0.0.0:$PORT --workers 1 --threads 8 --timeout 120`,
> Environment에 `GEMINI_API_KEY` 추가 → Create.

---

## 5. 환경변수

| 이름 | 필수 | 설명 |
|---|---|---|
| `GEMINI_API_KEY` | ① 또는 ② | Google AI Studio 키. 있으면 우선 사용 |
| `OPENAI_API_KEY` | ① 또는 ② | OpenAI 키. Gemini가 없거나 실패하면 대신 사용 |
| `GEMINI_MODEL` | 선택 | 기본 `gemini-2.5-flash` (실패 시 `gemini-2.0-flash` 자동 재시도) |
| `OPENAI_MODEL` | 선택 | 기본 `gpt-4o-mini` |
| `OPENAI_BASE_URL` | 선택 | OpenAI 호환 서버 주소 (기본 `https://api.openai.com/v1`) |
| `RATE_LIMIT_PER_HOUR` | 선택 | IP당 시간당 분석 횟수, 기본 30 (내 키 보호용) |

> 키를 **둘 다** 넣으면 Gemini를 먼저 쓰고, 한도·오류 시 OpenAI로 자동 전환합니다.

## 6. 무료 플랜 참고

- Render 무료 웹 서비스는 **15분간 접속이 없으면 잠들고**, 다음 접속 때 깨는 데 **30~60초** 걸립니다.
- 메모리 512MB라 gunicorn 워커 1개 + 스레드 8개로 설정해 두었습니다.
- 사진은 12MB까지, 서버에서 긴 변 1600px JPEG로 줄여 AI에 보냅니다(전송량·비용 절약).

## 7. 문제가 생기면

| 증상 | 확인할 것 |
|---|---|
| 상단에 **데모 모드** 표시 | Render → Environment 에 `GEMINI_API_KEY` 가 있는지, 저장 후 재배포됐는지 |
| `API 키가 유효하지 않아요` | 키 앞뒤 공백, 키를 만든 프로젝트가 맞는지 |
| `무료 사용량 한도를 넘었어요` | 잠시 후 재시도 또는 OpenAI 키 추가 |
| 카메라가 안 열림 | 주소가 `https://` 인지(배포 주소는 자동 HTTPS), 브라우저 카메라 권한 허용 |
| 첫 접속이 느림 | 무료 플랜 슬립 해제 시간(30~60초) — 정상입니다 |
| 배포가 리전 오류로 실패 | `render.yaml` 의 `region: singapore` 줄을 지우고 다시 Apply |

## 8. API (직접 써보고 싶을 때)

```bash
curl https://<내주소>.onrender.com/api/health

curl -X POST https://<내주소>.onrender.com/api/analyze \
  -F "image=@fridge.jpg"
```

```json
{
  "ok": true,
  "demo": false,
  "provider": "gemini",
  "items": [
    { "name": "대파", "qty": 1, "unit": "단", "expiry": "2026-12-10",
      "emoji": "🌿", "confidence_note": "권장 보관일 기준 추정" }
  ],
  "count": 1
}
```

키가 없으면 `demo: true` 와 예시 품목이, 오류면 `ok: false` 와 `error` 메시지가 돌아옵니다.

## 9. 개인정보

- 업로드한 사진은 **서버 디스크에 저장하지 않습니다.** 메모리에서 축소·재인코딩해 AI에 전달하고 응답과 함께 버립니다.
- 재인코딩 과정에서 **촬영 위치·기기 정보(EXIF)가 제거**됩니다.
- 목록은 서버가 아니라 **그 브라우저의 localStorage** 에만 남습니다. 브라우저 데이터를 지우면 목록도 지워집니다.
- 사진은 선택한 AI 제공자(Google 또는 OpenAI)의 API로 전송되며, 각 사의 API 약관이 적용됩니다.

---

즐거운 냉장고 정리 되세요! 🧊
