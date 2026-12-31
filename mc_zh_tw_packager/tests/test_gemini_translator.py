"""`GeminiTranslator` 與緊湊 ID 陣列編解碼的離線單元測試。

全程透過注入 `http_post` 替身模擬 HTTP 回應，絕不發出真實網路連線。
"""

from __future__ import annotations

import json
import threading
import unittest

from src.packer import redact_secrets
from src.translator import (
    GeminiTranslator,
    HttpPostResponse,
    build_system_instruction,
    decode_compact_batch,
    encode_compact_batch,
    split_smart_batches,
)


def _ok_gemini_response(
    translated_pairs: list[list[object]],
    *,
    prompt_tokens: int = 120,
    candidates_tokens: int = 45,
    total_tokens: int = 165,
    headers: dict[str, str] | None = None,
) -> HttpPostResponse:
    body = {
        "candidates": [
            {
                "content": {
                    "parts": [{"text": json.dumps(translated_pairs, ensure_ascii=False)}],
                    "role": "model",
                },
                "finishReason": "STOP",
            }
        ],
        "usageMetadata": {
            "promptTokenCount": prompt_tokens,
            "candidatesTokenCount": candidates_tokens,
            "totalTokenCount": total_tokens,
        },
    }
    return HttpPostResponse(
        status_code=200,
        body_text=json.dumps(body, ensure_ascii=False),
        headers=headers or {},
    )


class TestCompactEncodingAndBatching(unittest.TestCase):
    """驗證緊湊數字 ID 編碼、安全解碼與智慧分批切塊。"""

    def test_encode_strips_keys_and_decode_reassembles(self) -> None:
        batch = {
            "attribute.name.malum.arcane_resonance": "Arcane Resonance",
            "item.malum.spirit_jar": "Spirit Jar %1$s",
        }
        ordered_keys, payload = encode_compact_batch(batch)

        # 確認原始長鍵名未出現在送出的 JSON 字串中
        self.assertNotIn("attribute.name.malum.arcane_resonance", payload)
        self.assertNotIn("item.malum.spirit_jar", payload)
        self.assertEqual(
            json.loads(payload),
            [[0, "Arcane Resonance"], [1, "Spirit Jar %1$s"]],
        )

        # 即使模型意外包覆 Markdown 圍欄或包含無效 ID/bool ID，仍應安全解析
        raw_reply = '```json\n[[0,"奧術諧振"],[true,"錯誤布林"],[99,"越界"]]\n```'
        decoded, missing = decode_compact_batch(raw_reply, ordered_keys)
        self.assertEqual(decoded, {"attribute.name.malum.arcane_resonance": "奧術諧振"})
        self.assertEqual(missing, ["item.malum.spirit_jar"])

    def test_split_smart_batches_by_items_and_chars(self) -> None:
        entries = {
            "k1": "a" * 10,
            "k2": "b" * 10,
            "k3": "c" * 25,  # 超過 max_chars=22，應獨立成批
            "k4": "d" * 5,
            "k5": "e" * 5,
            "k6": "f" * 5,
        }
        batches = split_smart_batches(entries, max_items=2, max_chars=22)
        self.assertEqual(
            [list(b.keys()) for b in batches],
            [["k1", "k2"], ["k3"], ["k4", "k5"], ["k6"]],
        )

    def test_build_system_instruction_appends_custom_prompt(self) -> None:
        instruction = build_system_instruction("此模組包偏向魔法向，須留意翻譯風格。")
        self.assertIn("台灣繁體中文", instruction)
        self.assertIn("此模組包偏向魔法向", instruction)


class TestGeminiTranslatorMocked(unittest.TestCase):
    """透過模擬 HTTP 呼叫驗證金鑰隔離、重試退避、取消與用量紀錄。"""

    def test_header_auth_usage_tracking_and_custom_prompt(self) -> None:
        captured_requests: list[tuple[str, dict[str, str], dict[str, object]]] = []
        logs: list[tuple[str, str]] = []
        fake_key = "AIzaFakeTestKeyForUnitTestsOnly1234567890"

        def mock_post(url: str, headers: dict[str, str], body_bytes: bytes, timeout: float) -> HttpPostResponse:
            _ = timeout
            parsed_body = json.loads(body_bytes.decode("utf-8"))
            captured_requests.append((url, headers, parsed_body))
            return _ok_gemini_response(
                [[0, "奧術水晶"], [1, "§b法術彈 %s"]],
                prompt_tokens=100,
                candidates_tokens=30,
                total_tokens=130,
                headers={"x-ratelimit-remaining-requests": "14"},
            )

        translator = GeminiTranslator(
            fake_key,
            model="gemini-3.5-flash-lite",
            batch_size=10,
            request_interval_seconds=0.0,
            custom_prompt="此模組包偏向魔法向",
            log_callback=lambda level, msg: logs.append((level, msg)),
            http_post=mock_post,
        )

        # repr 不得洩漏金鑰
        self.assertNotIn(fake_key, repr(translator))
        self.assertIn("[REDACTED]", repr(translator))

        result = translator.translate_entries(
            {
                "item.demo.arcane_crystal": "Arcane Crystal",
                "item.demo.spell_bolt": "§bSpell Bolt %s",
            }
        )

        self.assertEqual(
            result,
            {
                "item.demo.arcane_crystal": "奧術水晶",
                "item.demo.spell_bolt": "§b法術彈 %s",
            },
        )
        self.assertEqual(len(captured_requests), 1)
        url, headers, parsed_body = captured_requests[0]
        # 金鑰必須置於 x-goog-api-key 標頭，不可出現在 URL 查詢字串
        self.assertNotIn(fake_key, url)
        self.assertEqual(headers.get("x-goog-api-key"), fake_key)
        self.assertIn("此模組包偏向魔法向", json.dumps(parsed_body, ensure_ascii=False))

        # 驗證 Token 用量與速率限制標頭皆已紀錄且未洩漏金鑰
        combined_logs = "\n".join(msg for _, msg in logs)
        self.assertNotIn(fake_key, combined_logs)
        self.assertIn("輸入=100", combined_logs)
        self.assertIn("輸出=30", combined_logs)
        self.assertIn("總計=130", combined_logs)
        self.assertIn("x-ratelimit-remaining-requests=14", combined_logs)
        self.assertEqual(translator.total_usage.total_tokens, 130)

    def test_429_retry_succeeds_and_fatal_401_aborts_immediately(self) -> None:
        logs: list[tuple[str, str]] = []
        attempts = 0
        fake_key = "AIzaFakeSecretKey9876543210abcdefghijk"

        def mock_429_then_ok(
            url: str, headers: dict[str, str], body_bytes: bytes, timeout: float
        ) -> HttpPostResponse:
            nonlocal attempts
            _ = (url, headers, body_bytes, timeout)
            attempts += 1
            if attempts == 1:
                return HttpPostResponse(
                    status_code=429,
                    body_text=json.dumps({"error": {"status": "RESOURCE_EXHAUSTED", "message": "Quota"}}),
                    headers={"Retry-After": "0"},
                )
            return _ok_gemini_response([[0, "鐵錠"]])

        translator = GeminiTranslator(
            fake_key,
            batch_size=1,
            request_interval_seconds=0.0,
            max_retries=2,
            log_callback=lambda level, msg: logs.append((level, msg)),
            http_post=mock_429_then_ok,
        )
        result = translator.translate_entries({"item.iron": "Iron Ingot"})
        self.assertEqual(attempts, 2)
        self.assertEqual(result["item.iron"], "鐵錠")
        self.assertIn("HTTP 429", "\n".join(msg for _, msg in logs))

        # 401 金鑰無效應立即中止，不再呼叫第二批
        fatal_calls = 0

        def mock_401(
            url: str, headers: dict[str, str], body_bytes: bytes, timeout: float
        ) -> HttpPostResponse:
            nonlocal fatal_calls
            _ = (url, headers, body_bytes, timeout)
            fatal_calls += 1
            return HttpPostResponse(
                status_code=401,
                body_text=json.dumps(
                    {"error": {"status": "UNAUTHENTICATED", "message": f"bad key {fake_key}"}}
                ),
                headers={},
            )

        fatal_logs: list[str] = []
        fatal_translator = GeminiTranslator(
            fake_key,
            batch_size=1,
            request_interval_seconds=0.0,
            log_callback=lambda _lvl, msg: fatal_logs.append(msg),
            http_post=mock_401,
        )
        fallback = fatal_translator.translate_entries({"k1": "One", "k2": "Two"})
        self.assertEqual(fatal_calls, 1)
        self.assertEqual(fallback, {"k1": "One", "k2": "Two"})
        joined_fatal = "\n".join(fatal_logs)
        self.assertNotIn(fake_key, joined_fatal)
        self.assertIn("[REDACTED]", joined_fatal)

    def test_cancel_event_stops_remaining_batches(self) -> None:
        cancel_event = threading.Event()
        calls = 0

        def mock_cancel_after_first(
            url: str, headers: dict[str, str], body_bytes: bytes, timeout: float
        ) -> HttpPostResponse:
            nonlocal calls
            _ = (url, headers, body_bytes, timeout)
            calls += 1
            cancel_event.set()
            return _ok_gemini_response([[0, "第一筆"]])

        translator = GeminiTranslator(
            "AIzaFakeCancelTestKey1234567890abcdef",
            batch_size=1,
            request_interval_seconds=0.0,
            cancel_event=cancel_event,
            http_post=mock_cancel_after_first,
        )
        result = translator.translate_entries({"a": "First", "b": "Second"})
        self.assertEqual(calls, 1)
        self.assertTrue(translator.was_cancelled)
        self.assertEqual(result, {"a": "第一筆", "b": "Second"})

    def test_invalid_api_key_and_model_rejected(self) -> None:
        with self.assertRaises(ValueError):
            GeminiTranslator("   ")
        with self.assertRaises(ValueError):
            GeminiTranslator("AIzaValidChars123456789012345\r\nX-Injected: 1")
        with self.assertRaises(ValueError):
            GeminiTranslator("AIzaValidChars123456789012345", model="../bad")

    def test_module_prefix_added_and_sanitized(self) -> None:
        captured_user_texts: list[str] = []
        logs: list[str] = []

        def mock_post(
            url: str, headers: dict[str, str], body_bytes: bytes, timeout: float
        ) -> HttpPostResponse:
            _ = (url, headers, timeout)
            parsed_body = json.loads(body_bytes.decode("utf-8"))
            captured_user_texts.append(parsed_body["contents"][0]["parts"][0]["text"])
            return _ok_gemini_response([[0, "奧術諧振"]], prompt_tokens=50, candidates_tokens=20, total_tokens=70)

        translator = GeminiTranslator(
            "AIzaFakeModTagTestKey1234567890abcdef",
            batch_size=10,
            request_interval_seconds=0.0,
            log_callback=lambda _lvl, msg: logs.append(msg),
            http_post=mock_post,
        )
        translator.translate_entries(
            {"attr.arcane": "Arcane Resonance"},
            context={"namespace": "malum\n[evil]"},
        )
        translator.translate_entries(
            {"item.mana": "Mana Gem"},
            context={"namespace": "botania"},
        )

        # 驗證模組標註出現在緊湊 JSON 陣列之前且已清洗不安全字元
        self.assertTrue(captured_user_texts[0].startswith("[所屬模組: malumevil]\n[[0,"))
        self.assertTrue(captured_user_texts[1].startswith("[所屬模組: botania]\n[[0,"))
        # 驗證跨模組累計 Token 用量
        self.assertEqual(translator.total_usage.total_tokens, 140)
        self.assertTrue(any("[模組 botania]" in line for line in logs))

    def test_redact_secrets_masks_header_key(self) -> None:
        masked = redact_secrets("x-goog-api-key: some_secret_token_999")
        self.assertNotIn("some_secret_token_999", masked)
        self.assertIn("[REDACTED]", masked)


if __name__ == "__main__":
    unittest.main()
