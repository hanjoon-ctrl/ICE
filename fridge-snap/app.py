"""
냉장고 스냅 (Fridge Snap)
-------------------------
사진 한 장으로 냉장고 속 품목·개수·유통기한을 정리하는 Render 배포용 웹앱.

- GET  /               : static/index.html (모바일 퍼스트 UI)
- GET  /api/health     : 서버·AI 키 상태 확인
- POST /api/analyze    : 이미지 업로드 → Gemini 또는 OpenAI Vision 분석 → JSON

환경변수
- GEMINI_API_KEY : Google AI Studio 키 (있으면 우선 사용)
- OPENAI_API_KEY : OpenAI 키 (Gemini가 없거나 실패할 때 사용)
- GEMINI_MODEL   : 기본 gemini-2.5-flash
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

APP_VERSION = "1.0.0"
MAX_UPLOAD_BYTES = 12 * 1024 * 1024   # 12MB
MAX_IMAGE_SIDE = 1600                 # 긴 변 기준 축소 (전송량·토큰 절약)
ANALYZE_TIMEOUT = (10, 95)            # (connect, read)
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
7. 영수증 사진이면 영수증의 품목과 수량을 읽고, 유통기한은 규칙 2로 추정한다.
8. 설명, 인사말, 마크다운 없이 아래 형식의 JSON 객체 하나만 출력한다.

{{"items":[{{"name":"대파","qty":1,"unit":"단","expiry":"{today_str}","confidence_note":"권장 보관일 기준 추정"}}]}}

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
                            "confidence_note": {"type": "STRING"},
                        },
                        "required": ["name", "qty", "unit", "expiry"],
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
        note = str(raw.get("confidence_note") or raw.get("note") or "").strip()[:60]

        expiry = _clean_date(raw.get("expiry") or raw.get("expiration") or raw.get("expiry_date"))
        if expiry is None:
            days, label = estimate_shelf_life(name)
            expiry = today + timedelta(days=days if days else 7)
            note = note or label or "권장 보관일 기준 추정"

        key = (name.replace(" ", "").lower(), unit)
        if key in merged:
            merged[key]["qty"] = min(999, merged[key]["qty"] + qty)
            if expiry < date.fromisoformat(merged[key]["expiry"]):
                merged[key]["expiry"] = expiry.isoformat()
        else:
            merged[key] = {
                "name": name,
                "emoji": emoji_for(name),
                "qty": qty,
                "unit": unit,
                "expiry": expiry.isoformat(),
                "confidence_note": note,
            }

    items = list(merged.values())
    items.sort(key=lambda it: (it["expiry"], it["name"]))
    return items


DEMO_RAW = [
    ("우유", 1, "팩", 2, "라벨 판독(예시)"),
    ("계란", 10, "구", 18, "권장 보관일 기준 추정(예시)"),
    ("대파", 1, "단", 5, "권장 보관일 기준 추정(예시)"),
    ("삼겹살", 1, "팩", 1, "라벨 판독(예시)"),
    ("두부", 1, "모", 4, "권장 보관일 기준 추정(예시)"),
    ("김치", 1, "통", 25, "권장 보관일 기준 추정(예시)"),
]


def demo_items(today: date) -> list[dict]:
    items = []
    for name, qty, unit, days, note in DEMO_RAW:
        items.append(
            {
                "name": name,
                "emoji": emoji_for(name),
                "qty": qty,
                "unit": unit,
                "expiry": (today + timedelta(days=days)).isoformat(),
                "confidence_note": note,
            }
        )
    items.sort(key=lambda it: (it["expiry"], it["name"]))
    return items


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
        return jsonify(
            ok=True,
            demo=True,
            provider=None,
            model=None,
            notice="아직 AI 키가 없어 예시 데이터로 보여드려요. Render에 GEMINI_API_KEY를 넣으면 사진을 실제로 분석합니다.",
            items=demo_items(today),
            count=len(demo_items(today)),
            elapsed=round(time.time() - started, 2),
        )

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
            if exc.status in (401, 403, 429):
                # 키 문제·한도 초과는 다른 프로바이더로 넘겨 본다
                continue
            continue

    if text is None:
        return (
            jsonify(
                ok=False,
                code="ai_failed",
                error=errors[0] if errors else "AI 분석에 실패했어요. 잠시 후 다시 시도해 주세요.",
                details=errors[1:] or None,
            ),
            502,
        )

    try:
        data = parse_json_text(text)
    except AIError as exc:
        return jsonify(ok=False, code="bad_ai_json", error=exc.message), 502

    items = normalize_items(data, today)
    return jsonify(
        ok=True,
        demo=False,
        provider=used_provider,
        model=used_model,
        items=items,
        count=len(items),
        note=(errors[0] if errors else None),
        elapsed=round(time.time() - started, 2),
    )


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
