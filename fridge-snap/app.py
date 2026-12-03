"""
냉장고 스냅 (Fridge Snap) v2
----------------------------
사진 한 장으로 냉장고 속 품목·개수·유통기한을 정리하고, 같은 구도의 일러스트 위에
말풍선으로 보여 주는 Render 배포용 웹앱.

- GET  /               : static/index.html (모바일 퍼스트 UI)
- GET  /api/health     : 서버·AI 키 상태 확인
- POST /api/analyze    : 이미지 업로드 → (병렬) 품목 분석 + 일러스트 변환 → JSON

환경변수
- GEMINI_API_KEY : Google AI Studio 키 (있으면 우선 사용)
- OPENAI_API_KEY : OpenAI 키 (Gemini가 없거나 실패할 때 사용)
- GEMINI_MODEL   : 기본 gemini-2.5-flash
- GEMINI_IMAGE_MODEL : (선택) 일러스트 변환 모델. 비워두면 지원 모델을 순차 시도
- OPENAI_MODEL   : 기본 gpt-4o-mini
- OPENAI_BASE_URL: (선택) OpenAI 호환 엔드포인트
- RATE_LIMIT_PER_HOUR : IP당 시간당 분석 횟수 (기본 30)
"""

from __future__ import annotations

import base64
import io
import json
import os
import re
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone

import requests
from flask import Flask, jsonify, request, send_from_directory

try:
    from PIL import Image, ImageOps
except ImportError:  # pragma: no cover - Pillow는 requirements.txt에 포함
    Image = None
    ImageOps = None

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "static")


def _load_dotenv(path: str) -> None:
    """로컬 실행 편의용 아주 작은 .env 로더 (python-dotenv 불필요)."""
    if not os.path.exists(path):
        return
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                key = key.strip()
                value = value.strip().strip('"').strip("'")
                if key and value:
                    os.environ.setdefault(key, value)
    except OSError:
        pass


_load_dotenv(os.path.join(BASE_DIR, ".env"))
KST = timezone(timedelta(hours=9))

APP_VERSION = "2.0.0"
MAX_UPLOAD_BYTES = 12 * 1024 * 1024   # 12MB
MAX_IMAGE_SIDE = 1600                 # 긴 변 기준 축소 (전송량·토큰 절약)
ILLUSTRATION_MAX_SIDE = 1280          # 일러스트 응답 축소 (모바일 전송량 절약)
ANALYZE_TIMEOUT = (10, 95)            # (connect, read)
ILLUSTRATION_TIMEOUT = (10, 75)       # 이미지 생성은 조금 더 길게
try:
    RATE_LIMIT_PER_HOUR = int(os.environ.get("RATE_LIMIT_PER_HOUR", "30"))
except ValueError:
    RATE_LIMIT_PER_HOUR = 30

GEMINI_API = "https://generativelanguage.googleapis.com/v1beta/models"

app = Flask(__name__, static_folder="static", static_url_path="/static")
app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_BYTES + 2 * 1024 * 1024
try:  # Flask 3
    app.json.ensure_ascii = False
except Exception:  # pragma: no cover
    pass


# ---------------------------------------------------------------------------
# 공통 유틸
# ---------------------------------------------------------------------------
class AIError(Exception):
    """사용자에게 그대로 보여 줄 수 있는 AI 호출 오류."""

    def __init__(self, message: str, status: int = 502):
        super().__init__(message)
        self.message = message
        self.status = status


def _now_kst() -> datetime:
    return datetime.now(KST)


def _today_kst() -> date:
    return _now_kst().date()


def _client_ip() -> str:
    forwarded = request.headers.get("X-Forwarded-For", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.remote_addr or "unknown"


_rate_lock = threading.Lock()
_rate_hits: dict[str, deque] = {}


def _rate_check(ip: str) -> tuple[bool, int]:
    """아주 단순한 인메모리 레이트 리밋 (무료 배포 시 API 키 보호용)."""
    if RATE_LIMIT_PER_HOUR <= 0:
        return True, 0
    now = time.time()
    with _rate_lock:
        q = _rate_hits.setdefault(ip, deque())
        while q and now - q[0] > 3600:
            q.popleft()
        if len(q) >= RATE_LIMIT_PER_HOUR:
            wait_min = max(1, int((3600 - (now - q[0])) / 60) + 1)
            return False, wait_min
        q.append(now)
        if len(_rate_hits) > 4000:  # 메모리 보호
            for key in list(_rate_hits)[:1000]:
                if not _rate_hits[key]:
                    del _rate_hits[key]
    return True, 0


# ---------------------------------------------------------------------------
# 이미지 준비: EXIF(위치정보 포함) 제거 + 축소 + JPEG 재인코딩
# ---------------------------------------------------------------------------
def _prepare_image(raw: bytes) -> bytes:
    if Image is None:
        return raw
    try:
        img = Image.open(io.BytesIO(raw))
        if ImageOps is not None:
            img = ImageOps.exif_transpose(img)
        img = img.convert("RGB")
    except Exception:
        raise ValueError("이미지를 읽지 못했어요. JPG·PNG 사진으로 다시 시도해 주세요.")

    w, h = img.size
    if max(w, h) > MAX_IMAGE_SIDE:
        scale = MAX_IMAGE_SIDE / float(max(w, h))
        img = img.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.LANCZOS)

    out = io.BytesIO()
    img.save(out, format="JPEG", quality=85, optimize=True, progressive=True)
    return out.getvalue()


# ---------------------------------------------------------------------------
# 보관일 추정 표 (모델이 날짜를 못 줄 때 서버가 보완; 모두 '추정'으로 표기)
# ---------------------------------------------------------------------------
SHELF_LIFE: list[tuple[tuple[str, ...], int, str]] = [
    (("대파", "쪽파", "실파", "파"), 7, "대파 냉장 7일 추정"),
    (("삼겹살", "목살", "돼지고기"), 3, "돼지고기 냉장 3일 추정"),
    (("소고기", "한우", "등심", "안심", "불고기"), 3, "소고기 냉장 3일 추정"),
    (("닭고기", "닭가슴살", "닭다리", "닭"), 2, "닭고기 냉장 2일 추정"),
    (("두부", "순두부"), 7, "두부 냉장 7일 추정"),
    (("우유",), 7, "우유 개봉 후 7일 추정"),
    (("요거트", "요구르트", "요플레"), 10, "요거트 냉장 10일 추정"),
    (("계란", "달걀"), 21, "계란 냉장 3주 추정"),
    (("양파",), 21, "양파 냉장 3주 추정"),
    (("감자",), 21, "감자 냉장 3주 추정"),
    (("당근",), 14, "당근 냉장 2주 추정"),
    (("오이",), 7, "오이 냉장 7일 추정"),
    (("상추", "깻잎", "시금치", "배추", "채소", "나물"), 5, "잎채소 냉장 5일 추정"),
    (("버섯",), 7, "버섯 냉장 7일 추정"),
    (("토마토",), 7, "토마토 냉장 7일 추정"),
    (("김치", "장아찌"), 30, "김치 냉장 30일 추정"),
    (("생선", "고등어", "연어", "참치", "갈치"), 2, "생선 냉장 2일 추정"),
    (("새우", "조개", "오징어", "해물"), 2, "해산물 냉장 2일 추정"),
    (("만두",), 180, "냉동만두 6개월 추정"),
    (("식빵", "빵"), 5, "빵 5일 추정"),
    (("떡",), 3, "떡 냉장 3일 추정"),
    (("밥", "쌀"), 2, "밥 냉장 2일 추정"),
    (("라면", "국수"), 180, "라면 6개월 추정"),
    (("햄", "소시지", "베이컨"), 7, "가공육 냉장 7일 추정"),
    (("치즈",), 14, "치즈 냉장 2주 추정"),
    (("버터",), 30, "버터 냉장 1개월 추정"),
    (("주스", "음료"), 7, "음료 개봉 후 7일 추정"),
]

EMOJI_MAP: list[tuple[tuple[str, ...], str]] = [
    (("우유",), "🥛"),
    (("계란", "달걀"), "🥚"),
    (("치즈",), "🧀"),
    (("버터",), "🧈"),
    (("요거트", "요구르트", "요플레"), "🍶"),
    (("삼겹살", "목살", "돼지고기", "소고기", "한우", "고기", "불고기"), "🥩"),
    (("닭",), "🍗"),
    (("생선", "고등어", "연어", "참치", "갈치", "조기"), "🐟"),
    (("새우", "조개", "오징어", "해물"), "🦐"),
    (("두부", "순두부"), "🍲"),
    (("김치", "장아찌", "반찬"), "🫙"),
    (("대파", "쪽파", "실파"), "🌿"),
    (("상추", "깻잎", "시금치", "배추", "채소", "나물", "양배추"), "🥬"),
    (("당근",), "🥕"),
    (("토마토",), "🍅"),
    (("버섯",), "🍄"),
    (("오이",), "🥒"),
    (("양파", "마늘", "감자", "고구마"), "🧅"),
    (("사과",), "🍎"),
    (("바나나",), "🍌"),
    (("딸기",), "🍓"),
    (("포도",), "🍇"),
    (("귤", "오렌지", "레몬"), "🍊"),
    (("수박", "참외", "멜론"), "🍉"),
    (("빵",), "🍞"),
    (("떡",), "🍡"),
    (("밥", "쌀"), "🍚"),
    (("라면", "국수", "면"), "🍜"),
    (("만두",), "🥟"),
    (("햄", "소시지"), "🌭"),
    (("베이컨",), "🥓"),
    (("맥주", "소주", "막걸리", "와인"), "🍺"),
    (("주스", "음료", "콜라", "사이다", "커피"), "🥤"),
    (("물",), "💧"),
    (("간장", "고추장", "된장", "소스", "양념", "참기름", "식용유"), "🧂"),
    (("과일",), "🍎"),
]


def emoji_for(name: str) -> str:
    for keys, emoji in EMOJI_MAP:
        if any(k in name for k in keys):
            return emoji
    return "🧊"


def estimate_shelf_life(name: str) -> tuple[int | None, str]:
    for keys, days, label in SHELF_LIFE:
        if any(k in name for k in keys):
            return days, label
    return None, ""


# ---------------------------------------------------------------------------
# 프롬프트
# ---------------------------------------------------------------------------
def build_prompt(today: date) -> str:
    today_str = today.isoformat()
    weekday = "월화수목금토일"[today.weekday()]
    return f"""너는 냉장고 정리 도우미다. 사진은 냉장고 내부, 식재료, 포장 라벨, 장바구니, 영수증 중 하나다.
사진에서 실제로 확인되는 식품만 정리해서 JSON으로만 답한다.

오늘 날짜: {today_str} ({weekday})

규칙:
1. 포장지에 유통기한·소비기한·제조일이 보이면 그 날짜를 그대로 읽어 YYYY-MM-DD로 적는다. (제조일만 보이면 보관일을 더해 계산)
2. 날짜가 안 보이는 신선식품은 오늘({today_str}) 기준 일반적인 냉장 보관일수로 추정해 YYYY-MM-DD로 채운다.
   예: 대파 7일, 삼겹살 3일, 두부 7일, 우유 개봉 후 7일, 계란 3주, 양파·감자 3주, 상추 5일, 김치 30일.
3. 같은 품목이 여러 개면 하나로 합쳐 qty에 개수를 적는다. (예: 계란 10구 → qty 10, unit "구")
4. 흐릿하거나 확실하지 않아 알아볼 수 없는 것은 넣지 않는다. 냉장고 문·선반·봉투 같은 것은 품목이 아니다.
5. qty는 1 이상의 정수. unit은 개, 팩, 단, 모, 병, 봉, 캔, 장, 구, 통, 컵, g, ml 중 알맞은 것.
6. confidence_note는 "라벨 판독" 또는 "권장 보관일 기준 추정"처럼 12자 안팎으로 짧게.
7. x, y: 사진 안에서 그 품목이 보이고 실제로 놓여 있는 위치를 가로·세로 비율(%)로 적는다. 왼쪽 위가 (0,0), 오른쪽 아래가 (100,100), 정수. 말풍선이 이 자리에 붙으니 최대한 정확히.
8. note: 보관·활용 팁을 20자 안팎의 짧은 한 줄로. 예: "냉장 보관 · 개봉 후 3일", "냉동 보관 · 6개월", "키친타월에 싸서 냉장".
9. 영수증 사진이면 영수증의 품목과 수량을 읽고, 유통기한은 규칙 2로 추정하며 x, y는 사진 안 대략의 위치로 적는다.
10. 설명, 인사말, 마크다운 없이 아래 형식의 JSON 객체 하나만 출력한다.

{{"items":[{{"name":"대파","qty":1,"unit":"단","expiry":"{today_str}","x":28,"y":52,"note":"키친타월에 싸서 냉장","confidence_note":"권장 보관일 기준 추정"}}]}}

품목이 없으면 {{"items":[]}} 만 출력한다."""


# ---------------------------------------------------------------------------
# AI 프로바이더
# ---------------------------------------------------------------------------
def _active_provider() -> tuple[str, str] | None:
    if os.environ.get("GEMINI_API_KEY", "").strip():
        return "gemini", os.environ.get("GEMINI_MODEL", "").strip() or "gemini-2.5-flash"
    if os.environ.get("OPENAI_API_KEY", "").strip():
        return "openai", os.environ.get("OPENAI_MODEL", "").strip() or "gpt-4o-mini"
    return None


def _gemini_models() -> list[str]:
    primary = os.environ.get("GEMINI_MODEL", "").strip() or "gemini-2.5-flash"
    models = [primary]
    for m in ("gemini-2.5-flash", "gemini-2.0-flash", "gemini-flash-latest"):
        if m not in models:
            models.append(m)
    return models


def _gemini_payload(prompt: str, b64: str, mime: str, model: str, rich: bool) -> dict:
    config: dict = {
        "temperature": 0.2,
        "maxOutputTokens": 4096,
        "responseMimeType": "application/json",
    }
    if rich:
        config["responseSchema"] = {
            "type": "OBJECT",
            "properties": {
                "items": {
                    "type": "ARRAY",
                    "items": {
                        "type": "OBJECT",
                        "properties": {
                            "name": {"type": "STRING"},
                            "qty": {"type": "NUMBER"},
                            "unit": {"type": "STRING"},
                            "expiry": {"type": "STRING"},
                            "x": {"type": "NUMBER"},
                            "y": {"type": "NUMBER"},
                            "note": {"type": "STRING"},
                            "confidence_note": {"type": "STRING"},
                        },
                        "required": ["name", "qty", "unit", "expiry", "x", "y"],
                    },
                }
            },
            "required": ["items"],
        }
        if model.startswith("gemini-2.5"):
            # 2.5 flash는 thinking이 기본 ON → 지연·토큰 절약을 위해 끔
            config["thinkingConfig"] = {"thinkingBudget": 0}
    return {
        "contents": [
            {
                "role": "user",
                "parts": [
                    {"text": prompt},
                    {"inlineData": {"mimeType": mime, "data": b64}},
                ],
            }
        ],
        "generationConfig": config,
    }


def _upstream_detail(resp: requests.Response) -> str:
    try:
        data = resp.json()
    except Exception:
        return (resp.text or "").strip()[:200]
    err = data.get("error") if isinstance(data, dict) else None
    if isinstance(err, dict):
        return str(err.get("message") or err)[:200]
    return json.dumps(data, ensure_ascii=False)[:200]


def call_gemini(b64: str, mime: str, prompt: str) -> tuple[str, str]:
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    last_detail = ""
    for model in _gemini_models():
        url = f"{GEMINI_API}/{model}:generateContent"
        for rich in (True, False):
            payload = _gemini_payload(prompt, b64, mime, model, rich)
            try:
                resp = requests.post(
                    url,
                    headers={"x-goog-api-key": key, "Content-Type": "application/json"},
                    json=payload,
                    timeout=ANALYZE_TIMEOUT,
                )
            except requests.RequestException:
                raise AIError("AI 서버에 연결하지 못했어요. 잠시 후 다시 시도해 주세요.")
            if resp.status_code == 200:
                data = resp.json()
                cands = data.get("candidates") or []
                if not cands:
                    reason = ((data.get("promptFeedback") or {}).get("blockReason") or "").strip()
                    if reason:
                        raise AIError("사진이 AI 안전 정책에 걸려 분석되지 않았어요. 다른 사진으로 시도해 주세요.", 400)
                    raise AIError("AI가 사진에서 아무것도 찾지 못했어요. 밝은 곳에서 다시 찍어 주세요.")
                parts = ((cands[0].get("content") or {}).get("parts") or [])
                text = "".join(p.get("text", "") for p in parts if isinstance(p, dict))
                if not text.strip():
                    finish = cands[0].get("finishReason")
                    if finish == "SAFETY":
                        raise AIError("사진이 AI 안전 정책에 걸려 분석되지 않았어요.", 400)
                    raise AIError("AI 응답이 비어 있어요. 다시 시도해 주세요.")
                return text, model
            last_detail = _upstream_detail(resp)
            lowered = last_detail.lower()
            if resp.status_code in (401, 403) or "api_key_invalid" in lowered or "api key not valid" in lowered or "api key expired" in lowered:
                raise AIError("Gemini API 키가 유효하지 않아요. Render 환경변수 GEMINI_API_KEY를 확인해 주세요.", 401)
            if resp.status_code == 429:
                raise AIError("Gemini 무료 사용량 한도를 넘었어요. 잠시 후 다시 시도해 주세요.", 429)
            if resp.status_code in (400, 404):
                continue  # 더 단순한 요청 또는 다음 모델로
            raise AIError(f"Gemini 오류({resp.status_code}): {last_detail}", 502)
    raise AIError(f"Gemini 모델을 사용할 수 없어요 ({last_detail or 'model not found'}).", 502)


def call_openai(b64: str, mime: str, prompt: str) -> tuple[str, str]:
    key = os.environ.get("OPENAI_API_KEY", "").strip()
    base = (os.environ.get("OPENAI_BASE_URL", "").strip().rstrip("/") or "https://api.openai.com/v1")
    model = os.environ.get("OPENAI_MODEL", "").strip() or "gpt-4o-mini"
    payload = {
        "model": model,
        "temperature": 0.2,
        "max_tokens": 2000,
        "response_format": {"type": "json_object"},
        "messages": [
            {
                "role": "system",
                "content": "너는 냉장고 사진을 정리하는 도우미다. 요청한 JSON 객체만 출력한다.",
            },
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:{mime};base64,{b64}", "detail": "high"},
                    },
                ],
            },
        ],
    }
    try:
        resp = requests.post(
            f"{base}/chat/completions",
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            json=payload,
            timeout=ANALYZE_TIMEOUT,
        )
        if resp.status_code == 400 and "response_format" in (resp.text or ""):
            payload.pop("response_format", None)
            resp = requests.post(
                f"{base}/chat/completions",
                headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                json=payload,
                timeout=ANALYZE_TIMEOUT,
            )
    except requests.RequestException:
        raise AIError("AI 서버에 연결하지 못했어요. 잠시 후 다시 시도해 주세요.")

    if resp.status_code != 200:
        detail = _upstream_detail(resp)
        if resp.status_code in (401, 403):
            raise AIError("OpenAI API 키가 유효하지 않아요. Render 환경변수 OPENAI_API_KEY를 확인해 주세요.", 401)
        if resp.status_code == 429:
            raise AIError("OpenAI 사용량 한도를 넘었어요. 잠시 후 다시 시도해 주세요.", 429)
        raise AIError(f"OpenAI 오류({resp.status_code}): {detail}", 502)

    try:
        data = resp.json()
        content = data["choices"][0]["message"]["content"]
    except Exception:
        raise AIError("OpenAI 응답을 읽지 못했어요. 다시 시도해 주세요.")
    return str(content or ""), model


# ---------------------------------------------------------------------------
# 일러스트 변환 (Gemini 이미지 모델)
# ---------------------------------------------------------------------------
DEFAULT_IMAGE_MODELS = (
    "gemini-2.5-flash-image",
    "gemini-2.5-flash-image-preview",
    "gemini-3.1-flash-image",
    "gemini-2.0-flash-exp-image-generation",
    "gemini-2.0-flash-preview-image-generation",
)

ASPECT_RATIOS = (
    (21 / 9, "21:9"), (16 / 9, "16:9"), (3 / 2, "3:2"), (4 / 3, "4:3"), (1.0, "1:1"),
    (4 / 5, "4:5"), (3 / 4, "3:4"), (2 / 3, "2:3"), (9 / 16, "9:16"), (5 / 4, "5:4"),
)


def _aspect_ratio_for(raw: bytes) -> str | None:
    """입력 사진과 가장 가까운 지원 비율(일러스트가 구도를 유지하도록)."""
    w, h = _image_size(raw)
    if not w or not h:
        return None
    ratio = w / float(h)
    best = min(ASPECT_RATIOS, key=lambda pair: abs(pair[0] - ratio))
    return best[1]

ILLUSTRATION_PROMPT = """Redraw the refrigerator photo that comes with this message as a bright, cute, clean 2D illustration (Korean sticker-book / webtoon style, flat vector look, soft thick outlines, pastel colors).

Hard requirements:
1. Keep the exact same composition and framing as the photo. Same shelves, drawers, door bins, same camera angle, same aspect ratio.
2. Every food package stays in the SAME position, same size relative to the others, same count. Do NOT move, add, remove or crop anything.
3. Keep each package recognizable by its silhouette and color, but simplify details into flat shapes with gentle highlights.
4. Bright warm lighting, cheerful and tidy mood. Plain simple background where the frame shows the fridge wall.
5. Absolutely NO text, letters, labels, logos, watermarks, people, hands or photo-realistic texture.

Return only the image."""


def _image_models() -> list[str]:
    primary = os.environ.get("GEMINI_IMAGE_MODEL", "").strip()
    models = [primary] if primary else []
    for m in DEFAULT_IMAGE_MODELS:
        if m not in models:
            models.append(m)
    return models


def _extract_inline_image(data: dict):
    """Gemini 응답에서 첫 inlineData 이미지를 꺼낸다."""
    for cand in data.get("candidates") or []:
        content = cand.get("content") or {}
        for part in content.get("parts") or []:
            if not isinstance(part, dict):
                continue
            inline = part.get("inlineData") or part.get("inline_data")
            if isinstance(inline, dict) and inline.get("data"):
                mime = inline.get("mimeType") or inline.get("mime_type") or "image/png"
                try:
                    return base64.b64decode(inline["data"]), str(mime)
                except Exception:
                    return None
    return None


def call_gemini_illustration(b64: str, mime: str, aspect: str | None = None) -> tuple[bytes, str, str]:
    """사진 → 일러스트. 지원 모델을 순차로 시도하고 (이미지 바이트, MIME, 모델)을 돌려준다."""
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not key:
        raise AIError("GEMINI_API_KEY가 없어 일러스트를 만들 수 없어요.", 400)

    last_detail = ""
    for model in _image_models():
        config: dict = {"responseModalities": ["IMAGE", "TEXT"]}
        if aspect and (model.startswith("gemini-2.5-flash-image") or model.startswith("gemini-3")):
            config["imageConfig"] = {"aspectRatio": aspect}
        payload = {
            "contents": [
                {
                    "role": "user",
                    "parts": [
                        {"text": ILLUSTRATION_PROMPT},
                        {"inlineData": {"mimeType": mime, "data": b64}},
                    ],
                }
            ],
            "generationConfig": config,
        }
        url = f"{GEMINI_API}/{model}:generateContent"
        try:
            resp = requests.post(
                url,
                headers={"x-goog-api-key": key, "Content-Type": "application/json"},
                json=payload,
                timeout=ILLUSTRATION_TIMEOUT,
            )
        except requests.RequestException:
            raise AIError("일러스트 서버에 연결하지 못했어요.")

        if resp.status_code == 200:
            found = _extract_inline_image(resp.json())
            if found:
                return found[0], found[1], model
            last_detail = "응답에 이미지가 없음"
            continue

        last_detail = _upstream_detail(resp)
        lowered = last_detail.lower()
        if resp.status_code in (401, 403) or "api key not valid" in lowered or "api_key_invalid" in lowered:
            raise AIError("Gemini API 키가 유효하지 않아요.", 401)
        if resp.status_code == 429:
            raise AIError("이미지 생성 무료 한도를 넘었어요.", 429)
        # 400·404·500 등은 다음 모델로
    raise AIError(f"이미지 생성 모델을 사용할 수 없어요 ({last_detail[:120]})")


def _image_size(raw: bytes) -> tuple[int, int]:
    if Image is None:
        return 0, 0
    try:
        with Image.open(io.BytesIO(raw)) as img:
            return int(img.size[0]), int(img.size[1])
    except Exception:
        return 0, 0


def _data_url(raw: bytes, mime: str, max_side: int, quality: int = 84) -> tuple[str, int, int]:
    """이미지 바이트를 화면·저장에 쓰기 좋은 data URL로 바꾼다(축소 + JPEG)."""
    if Image is not None:
        try:
            img = Image.open(io.BytesIO(raw))
            img.load()
            has_alpha = img.mode in ("RGBA", "LA", "P")
            img = img.convert("RGBA" if has_alpha else "RGB")
            w, h = img.size
            if max(w, h) > max_side:
                scale = max_side / float(max(w, h))
                img = img.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.LANCZOS)
            if has_alpha:
                bg = Image.new("RGB", img.size, (255, 255, 255))
                bg.paste(img, mask=img.split()[-1])
                img = bg
            out = io.BytesIO()
            img.save(out, format="JPEG", quality=quality, optimize=True, progressive=True)
            return (
                "data:image/jpeg;base64," + base64.b64encode(out.getvalue()).decode("ascii"),
                img.size[0],
                img.size[1],
            )
        except Exception:
            pass
    w, h = _image_size(raw)
    return "data:" + mime + ";base64," + base64.b64encode(raw).decode("ascii"), w, h


def _fallback_photo(prepared: bytes) -> tuple[str, int, int]:
    """일러스트 변환이 안 될 때 그대로 보여 줄 원본 사진(가볍게 축소)."""
    return _data_url(prepared, "image/jpeg", max_side=1200, quality=82)


def _illustrate(prepared: bytes) -> dict:
    """일러스트 생성은 어떤 경우에도 예외를 올리지 않고 폴백 정보를 담아 돌려준다."""
    started = time.time()
    b64 = base64.b64encode(prepared).decode("ascii")
    try:
        raw, mime, model = call_gemini_illustration(b64, "image/jpeg", _aspect_ratio_for(prepared))
        url, w, h = _data_url(raw, mime, ILLUSTRATION_MAX_SIDE)
        if w == 0 or h == 0:
            w, h = _image_size(prepared)
        return {
            "illustration": url,
            "illustration_fallback": False,
            "illustration_model": model,
            "illustration_reason": None,
            "image_size": {"width": w, "height": h},
            "illustration_elapsed": round(time.time() - started, 2),
        }
    except AIError as exc:
        reason = exc.message
    except Exception as exc:  # pragma: no cover - 방어적
        reason = f"일러스트 생성 오류: {exc}"

    url, w, h = _fallback_photo(prepared)
    return {
        "illustration": url,
        "illustration_fallback": True,
        "illustration_model": None,
        "illustration_reason": reason,
        "image_size": {"width": w, "height": h},
        "illustration_elapsed": round(time.time() - started, 2),
    }


# ---------------------------------------------------------------------------
# 응답 파싱
# ---------------------------------------------------------------------------
def parse_json_text(text: str):
    s = (text or "").strip()
    s = re.sub(r"^```(?:json)?\s*", "", s)
    s = re.sub(r"\s*```$", "", s).strip()
    for candidate in (s,):
        try:
            return json.loads(candidate)
        except Exception:
            pass
    start, end = s.find("{"), s.rfind("}")
    if start >= 0 and end > start:
        chunk = s[start : end + 1]
        for candidate in (chunk, re.sub(r",\s*([}\]])", r"\1", chunk)):
            try:
                return json.loads(candidate)
            except Exception:
                pass
    raise AIError("AI 응답을 JSON으로 읽지 못했어요. 다시 시도해 주세요.")


def _clean_date(value) -> date | None:
    s = str(value or "").strip()
    if not s:
        return None
    m = re.search(r"(20\d{2})\s*[.\-/년]\s*(\d{1,2})\s*[.\-/월]\s*(\d{1,2})", s)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    m = re.search(r"(\d{1,2})\s*[.\-/월]\s*(\d{1,2})", s)  # 연도 없는 12/31
    if m:
        today = _today_kst()
        try:
            d = date(today.year, int(m.group(1)), int(m.group(2)))
        except ValueError:
            return None
        if (today - d).days > 30:  # 이미 지난 날짜면 내년 라벨로 해석
            try:
                d = date(today.year + 1, int(m.group(1)), int(m.group(2)))
            except ValueError:
                return None
        return d
    return None


def normalize_items(raw_items, today: date) -> list[dict]:
    if isinstance(raw_items, dict):
        raw_items = raw_items.get("items") or raw_items.get("foods") or []
    if not isinstance(raw_items, list):
        return []

    merged: dict[tuple[str, str], dict] = {}
    for raw in raw_items[:40]:
        if not isinstance(raw, dict):
            continue
        name = str(raw.get("name") or raw.get("item") or raw.get("food") or "").strip()
        name = re.sub(r"\s+", " ", name)[:40]
        if not name:
            continue
        try:
            qty = int(round(float(str(raw.get("qty", raw.get("count", 1))).replace("개", "").strip() or 1)))
        except Exception:
            qty = 1
        qty = max(1, min(qty, 999))
        unit = str(raw.get("unit") or "").strip()[:4] or "개"
        tip = re.sub(r"\s+", " ", str(raw.get("note") or raw.get("tip") or "")).strip()[:40]
        confidence = str(raw.get("confidence_note") or "").strip()[:60]
        x = _coord(raw.get("x") if raw.get("x") is not None else raw.get("left"))
        y = _coord(raw.get("y") if raw.get("y") is not None else raw.get("top"))

        expiry = _clean_date(raw.get("expiry") or raw.get("expiration") or raw.get("expiry_date"))
        if expiry is None:
            days, label = estimate_shelf_life(name)
            expiry = today + timedelta(days=days if days else 7)
            tip = tip or label
            confidence = confidence or "권장 보관일 기준 추정"

        key = (name.replace(" ", "").lower(), unit)
        if key in merged:
            merged[key]["qty"] = min(999, merged[key]["qty"] + qty)
            if expiry < date.fromisoformat(merged[key]["expiry"]):
                merged[key]["expiry"] = expiry.isoformat()
            if merged[key].get("x") is None and x is not None:
                merged[key]["x"], merged[key]["y"] = x, y
            if not merged[key].get("note"):
                merged[key]["note"] = tip
        else:
            merged[key] = {
                "name": name,
                "emoji": emoji_for(name),
                "qty": qty,
                "unit": unit,
                "expiry": expiry.isoformat(),
                "x": x,
                "y": y,
                "note": tip,
                "confidence_note": confidence,
            }

    items = list(merged.values())
    items.sort(key=lambda it: (it["expiry"], it["name"]))
    _fill_missing_positions(items)
    return items


def _coord(value) -> int | None:
    """0~100 비율 좌표를 1~99 정수로 정리. 값이 없으면 None."""
    if value is None:
        return None
    try:
        num = float(str(value).replace("%", "").replace(",", ".").strip())
    except Exception:
        return None
    if num != num:  # NaN
        return None
    return max(1, min(99, int(round(num))))


# 말풍선 좌표가 비어 있을 때 겹치지 않게 퍼뜨릴 자리 (%)
SPREAD_SPOTS = [
    (26, 22), (68, 20), (32, 44), (70, 42), (24, 64),
    (66, 62), (48, 32), (18, 40), (82, 36), (44, 78), (76, 76),
]


def _fill_missing_positions(items: list[dict]) -> None:
    idx = 0
    for it in items:
        if it.get("x") is None or it.get("y") is None:
            it["x"], it["y"] = SPREAD_SPOTS[idx % len(SPREAD_SPOTS)]
            idx += 1


# (이름, 수량, 단위, 남은 일수, 한 줄 설명, x%, y%) — 좌표는 데모 일러스트의 음식 위치와 일치
DEMO_RAW = [
    ("우유", 1, "팩", 2, "개봉 후 3일 안에", 26, 22),
    ("계란", 10, "구", 18, "냉장 보관 · 3주", 66, 23),
    ("대파", 1, "단", 5, "키친타월에 싸서 냉장", 31, 50),
    ("삼겹살", 1, "팩", 1, "냉장 3일 · 냉동 1개월", 69, 50),
    ("두부", 1, "모", 4, "개봉 후 물에 담아 냉장", 34, 73),
    ("김치", 1, "통", 25, "냉장 숙성 · 30일", 67, 72),
]

DEMO_STAGE_W, DEMO_STAGE_H = 720, 960


def demo_items(today: date) -> list[dict]:
    items = []
    for name, qty, unit, days, tip, x, y in DEMO_RAW:
        items.append(
            {
                "name": name,
                "emoji": emoji_for(name),
                "qty": qty,
                "unit": unit,
                "expiry": (today + timedelta(days=days)).isoformat(),
                "x": x,
                "y": y,
                "note": tip,
                "confidence_note": "예시 데이터",
            }
        )
    items.sort(key=lambda it: (it["expiry"], it["name"]))
    return items


def _food_milk() -> str:
    return """<g>
  <ellipse cx="0" cy="52" rx="38" ry="7" fill="#0f172a" opacity=".07"/>
  <path d="M-26 -24 L0 -50 L26 -24 L26 44 Q26 52 18 52 L-18 52 Q-26 52 -26 44 Z" fill="#ffffff" stroke="#2b4a4a" stroke-width="4" stroke-linejoin="round"/>
  <path d="M-26 -24 L0 -50 L26 -24 Z" fill="#dff1fb" stroke="#2b4a4a" stroke-width="4" stroke-linejoin="round"/>
  <rect x="-26" y="0" width="52" height="24" fill="#7ec8e8" stroke="#2b4a4a" stroke-width="3"/>
  <path d="M-8 20 Q-5 6 0 6 Q5 6 8 20 Z" fill="#ffffff"/>
  <path d="M-13 -12 H13" stroke="#9dd7ee" stroke-width="3" stroke-linecap="round"/>
</g>"""


def _food_eggs() -> str:
    eggs = "".join(
        f'<ellipse cx="{cx}" cy="0" rx="12" ry="16" fill="#fdf3e0" stroke="#2b4a4a" stroke-width="3"/>'
        for cx in (-44, -22, 0, 22, 44)
    )
    return f"""<g>
  <ellipse cx="0" cy="48" rx="58" ry="7" fill="#0f172a" opacity=".07"/>
  {eggs}
  <rect x="-60" y="2" width="120" height="44" rx="12" fill="#efe2c8" stroke="#2b4a4a" stroke-width="4"/>
  <path d="M-60 18 H60" stroke="#d8c4a3" stroke-width="3"/>
  <path d="M-46 34 H46" stroke="#e4d3b6" stroke-width="3" stroke-linecap="round"/>
</g>"""


def _food_leek() -> str:
    return """<g>
  <ellipse cx="0" cy="62" rx="42" ry="8" fill="#0f172a" opacity=".07"/>
  <g stroke="#2b4a4a" stroke-width="3.5" stroke-linejoin="round">
    <rect x="-38" y="-56" width="13" height="104" rx="6" fill="#6cc985"/>
    <rect x="-22" y="-64" width="13" height="112" rx="6" fill="#55b673"/>
    <rect x="-6" y="-56" width="13" height="104" rx="6" fill="#6cc985"/>
    <rect x="10" y="-46" width="13" height="94" rx="6" fill="#55b673"/>
    <rect x="24" y="-34" width="12" height="82" rx="6" fill="#6cc985"/>
  </g>
  <rect x="-42" y="16" width="82" height="16" rx="7" fill="#f4e3c3" stroke="#2b4a4a" stroke-width="3"/>
  <g stroke="#2b4a4a" stroke-width="3">
    <rect x="-33" y="34" width="13" height="22" rx="5" fill="#f8fbf1"/>
    <rect x="-9" y="34" width="13" height="22" rx="5" fill="#f8fbf1"/>
    <rect x="15" y="34" width="13" height="22" rx="5" fill="#f8fbf1"/>
  </g>
</g>"""


def _food_pork() -> str:
    return """<g>
  <ellipse cx="0" cy="52" rx="58" ry="7" fill="#0f172a" opacity=".07"/>
  <rect x="-58" y="-38" width="116" height="84" rx="14" fill="#fdeff1" stroke="#2b4a4a" stroke-width="4"/>
  <rect x="-48" y="-28" width="96" height="64" rx="10" fill="#f2a9b1"/>
  <path d="M-40 6 Q-26 -12 -12 6 Q2 24 16 6 Q30 -12 40 4" fill="none" stroke="#ffe3e6" stroke-width="8" stroke-linecap="round"/>
  <path d="M-48 -28 L-18 -28 L-48 12 Z" fill="#ffffff" opacity=".45"/>
</g>"""


def _food_tofu() -> str:
    return """<g>
  <ellipse cx="0" cy="42" rx="50" ry="7" fill="#0f172a" opacity=".07"/>
  <rect x="-52" y="-34" width="104" height="72" rx="10" fill="#ffffff" stroke="#2b4a4a" stroke-width="4"/>
  <path d="M-52 -14 H52" stroke="#2b4a4a" stroke-width="3"/>
  <rect x="-52" y="-34" width="104" height="20" rx="10" fill="#bfe3f5" stroke="#2b4a4a" stroke-width="4"/>
  <rect x="-36" y="-2" width="44" height="28" rx="5" fill="#f7fbfb" stroke="#cfe6e8" stroke-width="3"/>
  <path d="M-28 8 H20" stroke="#dceff0" stroke-width="3" stroke-linecap="round"/>
</g>"""


def _food_kimchi() -> str:
    return """<g>
  <ellipse cx="0" cy="52" rx="42" ry="7" fill="#0f172a" opacity=".07"/>
  <rect x="-38" y="-30" width="76" height="82" rx="14" fill="#fff7ef" stroke="#2b4a4a" stroke-width="4"/>
  <path d="M-38 4 Q-38 -4 -30 -4 H30 Q38 -4 38 4 V44 Q38 52 30 52 H-30 Q-38 52 -38 44 Z" fill="#e2604f" stroke="#2b4a4a" stroke-width="3"/>
  <rect x="-42" y="-44" width="84" height="18" rx="8" fill="#7fb7a7" stroke="#2b4a4a" stroke-width="4"/>
  <path d="M-22 6 Q-12 16 -22 26" fill="none" stroke="#ffffff" stroke-width="4" opacity=".45" stroke-linecap="round"/>
</g>"""


DEMO_FOODS = [
    ("milk", 26, 22, 1.40, _food_milk),
    ("eggs", 66, 23, 1.35, _food_eggs),
    ("leek", 31, 50, 1.40, _food_leek),
    ("pork", 69, 50, 1.40, _food_pork),
    ("tofu", 34, 73, 1.45, _food_tofu),
    ("kimchi", 67, 72, 1.40, _food_kimchi),
]


def demo_illustration_svg() -> str:
    """데모 모드에서 쓰는 예시 일러스트(냉장고 안 풍경). 좌표는 DEMO_RAW와 같다."""
    W, H = DEMO_STAGE_W, DEMO_STAGE_H
    foods = "".join(
        f'<g transform="translate({round(x / 100 * W)} {round(y / 100 * H)}) scale({scale})">{build()}</g>'
        for _name, x, y, scale, build in DEMO_FOODS
    )
    return f"""<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}">
<defs>
  <linearGradient id="wall" x1="0" y1="0" x2="0" y2="1">
    <stop offset="0" stop-color="#bfe9e2"/><stop offset="1" stop-color="#eef7f5"/>
  </linearGradient>
  <linearGradient id="cavity" x1="0" y1="0" x2="0" y2="1">
    <stop offset="0" stop-color="#ffffff"/><stop offset=".55" stop-color="#f4fbfb"/><stop offset="1" stop-color="#e6f4f4"/>
  </linearGradient>
  <radialGradient id="lamp" cx=".5" cy=".5" r=".5">
    <stop offset="0" stop-color="#ffffff" stop-opacity=".95"/><stop offset="1" stop-color="#ffffff" stop-opacity="0"/>
  </radialGradient>
  <linearGradient id="steel" x1="0" y1="0" x2="1" y2="1">
    <stop offset="0" stop-color="#e7eef2"/><stop offset="1" stop-color="#cfdde3"/>
  </linearGradient>
</defs>
<rect width="{W}" height="{H}" fill="url(#wall)"/>
<rect x="34" y="24" width="652" height="912" rx="46" fill="url(#steel)" stroke="#2b4a4a" stroke-width="6"/>
<rect x="58" y="48" width="604" height="864" rx="32" fill="url(#cavity)" stroke="#2b4a4a" stroke-width="3"/>
<ellipse cx="360" cy="120" rx="250" ry="90" fill="url(#lamp)"/>
<rect x="66" y="52" width="588" height="26" rx="13" fill="#ffffff" opacity=".75"/>
<rect x="64" y="298" width="592" height="14" rx="7" fill="#cbe7ea" stroke="#2b4a4a" stroke-width="3"/>
<rect x="64" y="578" width="592" height="14" rx="7" fill="#cbe7ea" stroke="#2b4a4a" stroke-width="3"/>
<rect x="74" y="776" width="572" height="124" rx="20" fill="#e2f2f2" fill-opacity=".9" stroke="#2b4a4a" stroke-width="4"/>
<rect x="76" y="782" width="568" height="16" rx="8" fill="#ffffff" opacity=".8"/>
<rect x="300" y="796" width="120" height="9" rx="4.5" fill="#2b4a4a" opacity=".28"/>
{foods}
<rect x="58" y="48" width="604" height="864" rx="32" fill="none" stroke="#2b4a4a" stroke-width="3"/>
</svg>"""


def _demo_illustration_data_url() -> tuple[str, int, int]:
    svg = demo_illustration_svg()
    encoded = base64.b64encode(svg.encode("utf-8")).decode("ascii")
    return "data:image/svg+xml;base64," + encoded, DEMO_STAGE_W, DEMO_STAGE_H


# ---------------------------------------------------------------------------
# 품목 분석 (블로킹) — 스레드풀에서 일러스트 생성과 병렬 실행된다
# ---------------------------------------------------------------------------
def _analyze_items(prepared: bytes, today: date) -> dict:
    active = _active_provider()
    if active is None:
        return {"text": None, "provider": None, "model": None, "errors": ["AI 키가 없어요."]}

    prompt = build_prompt(today)
    b64 = base64.b64encode(prepared).decode("ascii")
    mime = "image/jpeg"
    providers = [active[0]]
    if active[0] == "gemini" and os.environ.get("OPENAI_API_KEY", "").strip():
        providers.append("openai")
    elif active[0] == "openai" and os.environ.get("GEMINI_API_KEY", "").strip():
        providers.append("gemini")

    text = None
    used_provider = used_model = None
    errors: list[str] = []
    for provider in providers:
        try:
            if provider == "gemini":
                text, used_model = call_gemini(b64, mime, prompt)
            else:
                text, used_model = call_openai(b64, mime, prompt)
            used_provider = provider
            break
        except AIError as exc:
            errors.append(exc.message)
            continue
    return {"text": text, "provider": used_provider, "model": used_model, "errors": errors}


# ---------------------------------------------------------------------------
# 라우트
# ---------------------------------------------------------------------------
@app.after_request
def _headers(resp):
    if request.path in ("/", "/index.html"):
        resp.headers["Cache-Control"] = "no-cache, max-age=0"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    return resp


@app.get("/")
def index():
    return send_from_directory(STATIC_DIR, "index.html")


@app.get("/favicon.ico")
def favicon():
    return ("", 204)


@app.get("/api/health")
def health():
    active = _active_provider()
    return jsonify(
        ok=True,
        service="fridge-snap",
        version=APP_VERSION,
        demo=active is None,
        provider=active[0] if active else None,
        model=active[1] if active else None,
        illustration="demo-svg" if active is None else "gemini-image",
        image_models=[] if active is None else _image_models(),
        time=_now_kst().isoformat(timespec="seconds"),
    )


@app.post("/api/analyze")
def analyze():
    started = time.time()
    allowed, wait_min = _rate_check(_client_ip())
    if not allowed:
        return (
            jsonify(ok=False, code="rate_limited", error=f"요청이 너무 잦아요. 약 {wait_min}분 뒤에 다시 시도해 주세요."),
            429,
        )

    raw = b""
    file = request.files.get("image") or request.files.get("file")
    if file is not None:
        raw = file.read(MAX_UPLOAD_BYTES + 1)
    elif (request.content_type or "").startswith("image/") and request.data:
        raw = request.data

    if not raw:
        return jsonify(ok=False, code="no_image", error="사진이 첨부되지 않았어요. 다시 선택해 주세요."), 400
    if len(raw) > MAX_UPLOAD_BYTES:
        return jsonify(ok=False, code="too_large", error="사진이 너무 커요(12MB 이하). 다시 시도해 주세요."), 413

    try:
        prepared = _prepare_image(raw)
    except ValueError as exc:
        return jsonify(ok=False, code="bad_image", error=str(exc)), 400

    today = _today_kst()
    active = _active_provider()
    if active is None:
        items = demo_items(today)
        url, w, h = _demo_illustration_data_url()
        return jsonify(
            ok=True,
            demo=True,
            provider=None,
            model=None,
            notice="AI 키가 없어 예시 일러스트로 보여드려요. Render에 GEMINI_API_KEY를 넣으면 찍은 사진 그대로 그리고, 품목·위치를 실제로 읽습니다.",
            items=items,
            count=len(items),
            illustration=url,
            illustration_fallback=True,
            illustration_model="demo",
            illustration_reason=None,
            image_size={"width": w, "height": h},
            elapsed=round(time.time() - started, 2),
        )

    # 품목 분석과 일러스트 변환은 서로 기다릴 필요가 없어 병렬로 돌린다.
    with ThreadPoolExecutor(max_workers=2, thread_name_prefix="fridge") as pool:
        items_future = pool.submit(_analyze_items, prepared, today)
        ill_future = pool.submit(_illustrate, prepared)
        try:
            analysis = items_future.result()
        except Exception as exc:  # pragma: no cover - 방어적
            analysis = {"text": None, "provider": None, "model": None, "errors": [f"분석 오류: {exc}"]}
        illustration = ill_future.result()

    if analysis.get("text") is None:
        payload = {
            "ok": False,
            "code": "ai_failed",
            "error": (analysis.get("errors") or ["AI 분석에 실패했어요. 잠시 후 다시 시도해 주세요."])[0],
            "details": (analysis.get("errors") or [])[1:] or None,
        }
        payload.update(illustration)
        return jsonify(payload), 502

    try:
        data = parse_json_text(analysis["text"])
    except AIError as exc:
        payload = {"ok": False, "code": "bad_ai_json", "error": exc.message}
        payload.update(illustration)
        return jsonify(payload), 502

    items = normalize_items(data, today)
    payload = {
        "ok": True,
        "demo": False,
        "provider": analysis.get("provider"),
        "model": analysis.get("model"),
        "items": items,
        "count": len(items),
        "note": ((analysis.get("errors") or [None])[0]),
        "elapsed": round(time.time() - started, 2),
    }
    payload.update(illustration)
    return jsonify(payload)


@app.errorhandler(413)
def _too_large(_e):
    return jsonify(ok=False, code="too_large", error="사진이 너무 커요(12MB 이하). 다시 시도해 주세요."), 413


@app.errorhandler(404)
def _not_found(_e):
    if request.path.startswith("/api/"):
        return jsonify(ok=False, code="not_found", error="없는 API 주소예요."), 404
    return send_from_directory(STATIC_DIR, "index.html")


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")), debug=True)
