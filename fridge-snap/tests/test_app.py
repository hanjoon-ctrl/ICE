"""냉장고 스냅 v2 백엔드 테스트 (API 키 없이 mock으로 전 경로 검증).

실행:
    cd projects/fridge-snap
    python3 -m unittest discover -s tests -v
"""

import base64
import io
import json
import os
import sys
import threading
import time
import unittest
from datetime import date, timedelta

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)

import app as fridge  # noqa: E402
from PIL import Image  # noqa: E402


def make_jpeg(size=(320, 240)):
    img = Image.new("RGB", size, (210, 225, 230))
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    return buf.getvalue()


def make_png(size=(96, 128)):
    img = Image.new("RGB", size, (250, 240, 220))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


PNG_BYTES = make_png()


class FakeResp:
    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload
        self.text = json.dumps(payload, ensure_ascii=False) if isinstance(payload, dict) else str(payload)

    def json(self):
        if isinstance(self._payload, dict):
            return self._payload
        raise ValueError("not json")


def gemini_payload(text):
    return {"candidates": [{"content": {"parts": [{"text": text}]}, "finishReason": "STOP"}]}


def gemini_image_payload(raw=PNG_BYTES, mime="image/png"):
    return {
        "candidates": [
            {
                "content": {
                    "parts": [
                        {"text": "Here you go"},
                        {
                            "inlineData": {
                                "mimeType": mime,
                                "data": base64.b64encode(raw).decode("ascii"),
                            }
                        },
                    ]
                },
                "finishReason": "STOP",
            }
        ]
    }


def openai_payload(text):
    return {"choices": [{"message": {"content": text}}]}


def is_image_request(kwargs) -> bool:
    config = (kwargs.get("json") or {}).get("generationConfig") or {}
    return "responseModalities" in config


class FridgeSnapTests(unittest.TestCase):
    def setUp(self):
        fridge.app.config["TESTING"] = True
        self.client = fridge.app.test_client()
        self._env = {k: os.environ.get(k) for k in
                     ("GEMINI_API_KEY", "OPENAI_API_KEY", "GEMINI_MODEL", "OPENAI_MODEL",
                      "GEMINI_IMAGE_MODEL", "OPENAI_BASE_URL")}
        for k in self._env:
            os.environ.pop(k, None)
        fridge._rate_hits.clear()
        self._orig_post = fridge.requests.post
        self._orig_limit = fridge.RATE_LIMIT_PER_HOUR

    def tearDown(self):
        fridge.requests.post = self._orig_post
        fridge.RATE_LIMIT_PER_HOUR = self._orig_limit
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def post_image(self, name="fridge.jpg"):
        return self.client.post(
            "/api/analyze",
            data={"image": (io.BytesIO(make_jpeg()), name)},
            content_type="multipart/form-data",
        )

    # ---------- 기본 화면/상태 ----------
    def test_index_served(self):
        res = self.client.get("/")
        self.assertEqual(res.status_code, 200)
        body = res.get_data(as_text=True)
        self.assertIn("냉장고 스냅", body)
        self.assertIn('capture="environment"', body)
        self.assertIn("/api/analyze", body)
        self.assertIn("bubbleLayer", body)
        self.assertIn("이미지로 저장", body)

    def test_health_demo_without_keys(self):
        res = self.client.get("/api/health")
        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertTrue(data["ok"])
        self.assertTrue(data["demo"])
        self.assertIsNone(data["provider"])
        self.assertEqual(data["illustration"], "demo-svg")

    def test_health_with_key_lists_image_models(self):
        os.environ["GEMINI_API_KEY"] = "test-key"
        data = self.client.get("/api/health").get_json()
        self.assertFalse(data["demo"])
        self.assertEqual(data["illustration"], "gemini-image")
        self.assertIn("gemini-2.5-flash-image", data["image_models"])

    # ---------- 데모 모드 ----------
    def test_analyze_demo_without_keys(self):
        res = self.post_image()
        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertTrue(data["ok"])
        self.assertTrue(data["demo"])
        self.assertEqual(data["count"], 6)
        self.assertTrue(all("expiry" in it and "emoji" in it for it in data["items"]))
        self.assertIn("GEMINI_API_KEY", data["notice"])
        # 말풍선 좌표와 설명
        for it in data["items"]:
            self.assertIsInstance(it["x"], int)
            self.assertIsInstance(it["y"], int)
            self.assertTrue(1 <= it["x"] <= 99 and 1 <= it["y"] <= 99)
            self.assertTrue(it["note"])
        xs = {(it["x"], it["y"]) for it in data["items"]}
        self.assertEqual(len(xs), len(data["items"]))  # 좌표가 겹치지 않게 퍼져 있음
        # 데모 일러스트(SVG data URL)
        self.assertTrue(data["illustration"].startswith("data:image/svg+xml;base64,"))
        self.assertTrue(data["illustration_fallback"])
        self.assertEqual(data["illustration_model"], "demo")
        self.assertEqual(data["image_size"], {"width": 720, "height": 960})
        svg = base64.b64decode(data["illustration"].split(",", 1)[1]).decode("utf-8")
        self.assertIn("<svg", svg)
        self.assertIn("viewBox", svg)

    def test_demo_svg_has_food_shapes(self):
        svg = fridge.demo_illustration_svg()
        self.assertEqual(svg.count("<g transform=\"translate("), 6)
        self.assertIn("stroke=\"#2b4a4a\"", svg)

    # ---------- Gemini 경로 ----------
    def test_analyze_gemini_success_with_illustration(self):
        os.environ["GEMINI_API_KEY"] = "test-key"
        today = fridge._today_kst()
        expiry = (today + timedelta(days=3)).isoformat()
        text = "```json\n" + json.dumps({
            "items": [
                {"name": "대파", "qty": 2, "unit": "단", "expiry": expiry, "x": 28, "y": 52,
                 "note": "키친타월에 싸서 냉장", "confidence_note": "라벨 판독"},
                {"name": "계란", "qty": "10", "unit": "구", "expiry": "", "x": 70, "y": 30},
            ]
        }, ensure_ascii=False) + "\n```"

        calls = []

        def fake_post(url, **kwargs):
            calls.append((url, kwargs))
            if is_image_request(kwargs):
                return FakeResp(200, gemini_image_payload())
            return FakeResp(200, gemini_payload(text))

        fridge.requests.post = fake_post
        res = self.post_image()
        data = res.get_json()
        self.assertEqual(res.status_code, 200)
        self.assertTrue(data["ok"])
        self.assertFalse(data["demo"])
        self.assertEqual(data["provider"], "gemini")
        self.assertEqual(data["count"], 2)

        names = {it["name"]: it for it in data["items"]}
        self.assertEqual(names["대파"]["qty"], 2)
        self.assertEqual(names["대파"]["expiry"], expiry)
        self.assertEqual(names["대파"]["x"], 28)
        self.assertEqual(names["대파"]["note"], "키친타월에 싸서 냉장")
        self.assertEqual(names["계란"]["qty"], 10)
        self.assertEqual(names["계란"]["expiry"], (today + timedelta(days=21)).isoformat())
        self.assertIn("추정", names["계란"]["confidence_note"])

        # 일러스트 응답
        self.assertFalse(data["illustration_fallback"])
        self.assertEqual(data["illustration_model"], "gemini-2.5-flash-image")
        self.assertTrue(data["illustration"].startswith("data:image/jpeg;base64,"))
        self.assertEqual(data["image_size"]["width"], 96)
        self.assertEqual(data["image_size"]["height"], 128)

        # 요청 모양: 이미지 호출은 responseModalities, 텍스트 호출은 responseSchema
        image_calls = [c for c in calls if is_image_request(c[1])]
        text_calls = [c for c in calls if not is_image_request(c[1])]
        self.assertEqual(len(image_calls), 1)
        self.assertTrue(image_calls[0][0].endswith("gemini-2.5-flash-image:generateContent"))
        self.assertEqual(image_calls[0][1]["json"]["generationConfig"]["responseModalities"], ["IMAGE", "TEXT"])
        self.assertEqual(image_calls[0][1]["json"]["generationConfig"]["imageConfig"]["aspectRatio"], "4:3")
        self.assertIn("inlineData", image_calls[0][1]["json"]["contents"][0]["parts"][1])
        self.assertIn("responseSchema", text_calls[0][1]["json"]["generationConfig"])
        props = text_calls[0][1]["json"]["generationConfig"]["responseSchema"]["properties"]["items"]["items"]["properties"]
        self.assertIn("x", props)
        self.assertIn("y", props)
        self.assertIn("note", props)

    def test_gemini_400_then_plain_retry(self):
        os.environ["GEMINI_API_KEY"] = "test-key"
        text = json.dumps({"items": [{"name": "우유", "qty": 1, "unit": "팩",
                                      "expiry": fridge._today_kst().isoformat(), "x": 20, "y": 30}]},
                          ensure_ascii=False)
        seen = {"text": 0}

        def fake_post(url, **kwargs):
            if is_image_request(kwargs):
                return FakeResp(400, {"error": {"message": "responseModalities not supported"}})
            seen["text"] += 1
            if seen["text"] == 1:
                return FakeResp(400, {"error": {"message": "Invalid JSON payload received. Unknown name thinkingConfig"}})
            return FakeResp(200, gemini_payload(text))

        fridge.requests.post = fake_post
        data = self.post_image().get_json()
        self.assertTrue(data["ok"], data)
        self.assertEqual(seen["text"], 2)
        # 일러스트는 실패 → 원본 사진 폴백
        self.assertTrue(data["illustration_fallback"])
        self.assertTrue(data["illustration"].startswith("data:image/jpeg;base64,"))
        self.assertIn("이미지 생성", data["illustration_reason"])

    def test_gemini_429_falls_back_to_openai(self):
        os.environ["GEMINI_API_KEY"] = "test-key"
        os.environ["OPENAI_API_KEY"] = "sk-test"
        text = json.dumps({"items": [{"name": "두부", "qty": 1, "unit": "모",
                                      "expiry": fridge._today_kst().isoformat(), "x": 40, "y": 60}]},
                          ensure_ascii=False)

        def fake_post(url, **kwargs):
            if "generativelanguage" in url:
                return FakeResp(429, {"error": {"message": "quota"}})
            return FakeResp(200, openai_payload(text))

        fridge.requests.post = fake_post
        data = self.post_image().get_json()
        self.assertTrue(data["ok"], data)
        self.assertEqual(data["provider"], "openai")
        self.assertIn("한도", data["note"])
        self.assertTrue(data["illustration_fallback"])

    def test_image_model_404_falls_through_to_next_model(self):
        os.environ["GEMINI_API_KEY"] = "test-key"
        os.environ["GEMINI_IMAGE_MODEL"] = "gemini-2.5-flash-image"
        text = json.dumps({"items": [{"name": "김치", "qty": 1, "unit": "통",
                                      "expiry": fridge._today_kst().isoformat(), "x": 50, "y": 50}]},
                          ensure_ascii=False)
        image_urls = []

        def fake_post(url, **kwargs):
            if is_image_request(kwargs):
                image_urls.append(url)
                if "gemini-2.5-flash-image:" in url:
                    return FakeResp(404, {"error": {"message": "models/gemini-2.5-flash-image is not found"}})
                return FakeResp(200, gemini_image_payload())
            return FakeResp(200, gemini_payload(text))

        fridge.requests.post = fake_post
        data = self.post_image().get_json()
        self.assertTrue(data["ok"], data)
        self.assertFalse(data["illustration_fallback"])
        self.assertEqual(data["illustration_model"], "gemini-2.5-flash-image-preview")
        self.assertEqual(len(image_urls), 2)

    def test_openai_only_path(self):
        os.environ["OPENAI_API_KEY"] = "sk-test"
        text = json.dumps({"items": [{"name": "김치", "qty": 1, "unit": "통",
                                      "expiry": fridge._today_kst().isoformat(), "x": 30, "y": 70}]},
                          ensure_ascii=False)

        def fake_post(url, **kwargs):
            self.assertIn("/chat/completions", url)
            body = kwargs["json"]
            self.assertEqual(body["messages"][1]["content"][1]["image_url"]["url"][:23], "data:image/jpeg;base64,")
            return FakeResp(200, openai_payload(text))

        fridge.requests.post = fake_post
        data = self.post_image().get_json()
        self.assertTrue(data["ok"], data)
        self.assertEqual(data["provider"], "openai")
        # Gemini 키가 없으니 일러스트는 사진 폴백
        self.assertTrue(data["illustration_fallback"])
        self.assertTrue(data["illustration"].startswith("data:image/jpeg;base64,"))

    # ---------- 병렬 실행 ----------
    def test_illustration_runs_in_parallel_with_item_analysis(self):
        os.environ["GEMINI_API_KEY"] = "test-key"
        text = json.dumps({"items": [{"name": "대파", "qty": 1, "unit": "단",
                                      "expiry": fridge._today_kst().isoformat(), "x": 25, "y": 40}]},
                          ensure_ascii=False)
        starts = {}
        lock = threading.Lock()

        def fake_post(url, **kwargs):
            kind = "illustration" if is_image_request(kwargs) else "items"
            with lock:
                starts.setdefault(kind, time.time())
            time.sleep(0.25)
            if kind == "illustration":
                return FakeResp(200, gemini_image_payload())
            return FakeResp(200, gemini_payload(text))

        fridge.requests.post = fake_post
        res = self.post_image()
        data = res.get_json()
        self.assertTrue(data["ok"], data)
        self.assertIn("items", starts)
        self.assertIn("illustration", starts)
        self.assertLess(abs(starts["illustration"] - starts["items"]), 0.12,
                        "품목 분석과 일러스트 변환이 동시에 시작되지 않았습니다")

    # ---------- 오류 처리 ----------
    def test_gemini_invalid_key_400_friendly(self):
        os.environ["GEMINI_API_KEY"] = "bad-key"

        def fake_post(url, **kwargs):
            return FakeResp(400, {"error": {"message": "API key not valid. Please pass a valid API key.",
                                            "status": "INVALID_ARGUMENT"}})

        fridge.requests.post = fake_post
        data = self.post_image().get_json()
        self.assertFalse(data["ok"])
        self.assertIn("유효하지 않", data["error"])
        # 분석이 실패해도 사진은 응답에 담겨 온다
        self.assertTrue(str(data.get("illustration", "")).startswith("data:image/jpeg;base64,"))

    def test_analyze_without_image(self):
        res = self.client.post("/api/analyze", data={}, content_type="multipart/form-data")
        self.assertEqual(res.status_code, 400)
        self.assertFalse(res.get_json()["ok"])

    def test_analyze_bad_image_bytes(self):
        res = self.client.post("/api/analyze", data={"image": (io.BytesIO(b"not-an-image"), "x.jpg")},
                               content_type="multipart/form-data")
        self.assertEqual(res.status_code, 400)
        self.assertIn("이미지", res.get_json()["error"])

    def test_rate_limit(self):
        fridge.RATE_LIMIT_PER_HOUR = 1
        first = self.post_image()
        second = self.post_image()
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 429)
        self.assertEqual(second.get_json()["code"], "rate_limited")

    # ---------- 파서/정규화 단위 테스트 ----------
    def test_parse_json_fenced_and_trailing_comma(self):
        data = fridge.parse_json_text('```json\n{"items":[{"name":"a",},]}\n```')
        self.assertEqual(data["items"][0]["name"], "a")

    def test_parse_json_raises_friendly(self):
        with self.assertRaises(fridge.AIError):
            fridge.parse_json_text("죄송하지만 사진을 볼 수 없습니다")

    def test_normalize_merges_and_estimates(self):
        today = date(2026, 12, 3)
        items = fridge.normalize_items([
            {"name": "삼겹살", "qty": 1, "unit": "팩", "expiry": "2026.12.05", "x": 62, "y": 48},
            {"name": "삼겹살", "qty": 2, "unit": "팩", "expiry": "2026-12-04"},
            {"name": "대파", "qty": 1, "unit": "단"},
            {"name": "", "qty": 1},
        ], today)
        self.assertEqual(len(items), 2)
        pork = [it for it in items if it["name"] == "삼겹살"][0]
        self.assertEqual(pork["qty"], 3)
        self.assertEqual(pork["expiry"], "2026-12-04")  # 더 이른 날짜 유지
        self.assertEqual((pork["x"], pork["y"]), (62, 48))  # 처음 좌표 유지
        leek = [it for it in items if it["name"] == "대파"][0]
        self.assertEqual(leek["expiry"], "2026-12-10")  # 대파 7일 추정
        self.assertEqual(leek["emoji"], "🌿")
        # 좌표가 없던 항목에도 말풍선 자리가 채워진다
        self.assertTrue(1 <= leek["x"] <= 99 and 1 <= leek["y"] <= 99)

    def test_normalize_clamps_coordinates_and_keeps_note(self):
        today = date(2026, 12, 3)
        items = fridge.normalize_items([
            {"name": "우유", "qty": 1, "unit": "팩", "expiry": "2026-12-05", "x": 140, "y": -20,
             "note": "개봉 후 3일", "confidence_note": "라벨 판독"},
        ], today)
        it = items[0]
        self.assertEqual(it["x"], 99)
        self.assertEqual(it["y"], 1)
        self.assertEqual(it["note"], "개봉 후 3일")
        self.assertEqual(it["confidence_note"], "라벨 판독")

    def test_spread_positions_are_unique_for_many_items(self):
        today = date(2026, 12, 3)
        raw = [{"name": "품목%d" % i, "qty": 1, "unit": "개"} for i in range(6)]
        items = fridge.normalize_items(raw, today)
        coords = [(it["x"], it["y"]) for it in items]
        self.assertEqual(len(coords), 6)
        self.assertEqual(len(set(coords)), 6)

    def test_clean_date_variants(self):
        self.assertEqual(fridge._clean_date("2026년 12월 25일"), date(2026, 12, 25))
        self.assertEqual(fridge._clean_date("2026/1/5"), date(2026, 1, 5))
        self.assertEqual(fridge._clean_date("12/31"), date(2026, 12, 31))
        self.assertIsNone(fridge._clean_date("곧"))

    def test_image_is_downscaled_and_exif_stripped(self):
        from PIL import Image as PILImage
        big = make_jpeg((3000, 2000))
        out = fridge._prepare_image(big)
        img = PILImage.open(io.BytesIO(out))
        self.assertLessEqual(max(img.size), fridge.MAX_IMAGE_SIDE)
        self.assertEqual(img.format, "JPEG")

    def test_image_bytes_are_shrunk_for_data_url(self):
        url, w, h = fridge._data_url(make_png((1400, 900)), "image/png", 800)
        self.assertTrue(url.startswith("data:image/jpeg;base64,"))
        self.assertEqual(max(w, h), 800)
        raw = base64.b64decode(url.split(",", 1)[1])
        self.assertEqual(Image.open(io.BytesIO(raw)).format, "JPEG")

    def test_aspect_ratio_matches_photo(self):
        self.assertEqual(fridge._aspect_ratio_for(make_jpeg((320, 240))), "4:3")
        self.assertEqual(fridge._aspect_ratio_for(make_jpeg((240, 320))), "3:4")
        self.assertEqual(fridge._aspect_ratio_for(make_jpeg((200, 200))), "1:1")
        self.assertIsNone(fridge._aspect_ratio_for(b"not-an-image"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
