"""`translator.py` 單元測試：隔離介面協定、MarkerStubTranslator 分批與錯誤降級鉤子。"""

from __future__ import annotations

import unittest

from src.checker import validate_format_tokens
from src.translator import BaseTranslator, MarkerStubTranslator, TranslatorProtocol


class _FailingBatchTranslator(BaseTranslator):
    """測試用子類別：特定批次會拋出例外以驗證降級鉤子。"""

    def __init__(self, *, batch_size: int = 2) -> None:
        super().__init__(batch_size=batch_size)
        self.errors: list[tuple[list[str], str]] = []

    def _translate_batch(
        self,
        batch: dict[str, str],
        context: dict[str, str] | None = None,
    ) -> dict[str, str]:
        _ = context
        if "fail_key" in batch:
            raise RuntimeError("simulated API failure")
        return {key: f"[OK] {value}" for key, value in batch.items()}

    def on_batch_error(
        self,
        batch: dict[str, str],
        error: Exception,
        context: dict[str, str] | None = None,
    ) -> dict[str, str]:
        self.errors.append((list(batch.keys()), str(error)))
        return super().on_batch_error(batch, error, context)


class TestTranslatorStub(unittest.TestCase):
    """驗證隔離式翻譯介面與預設 `MarkerStubTranslator`。"""

    def test_implements_protocol(self) -> None:
        translator = MarkerStubTranslator()
        self.assertIsInstance(translator, TranslatorProtocol)

    def test_marker_prefix_and_format_token_preservation(self) -> None:
        """加上標記前綴後應完整保留所有佔位符與樣式碼。"""
        translator = MarkerStubTranslator(marker_prefix="[TODO_TW] ")
        source = {
            "msg.welcome": "§bWelcome %1$s!\\nCount: %d ({0})",
            "msg.empty_call": "Hello %s",
        }
        translated = translator.translate_entries(source, context={"namespace": "demo"})

        self.assertEqual(set(translated.keys()), set(source.keys()))
        for key, original in source.items():
            self.assertTrue(translated[key].startswith("[TODO_TW] "))
            validation = validate_format_tokens(original, translated[key])
            self.assertTrue(validation.is_valid, f"key={key} 格式碼損壞：{validation}")

        # 冪等性：不重複疊加前綴
        second_pass = translator.translate_entries(translated)
        self.assertEqual(second_pass, translated)

    def test_batch_splitting(self) -> None:
        """5 筆條目以 batch_size=2 呼叫時應切分為 3 批（2, 2, 1）。"""
        translator = MarkerStubTranslator(batch_size=2)
        entries = {f"k{i}": f"value {i}" for i in range(5)}
        context = {"namespace": "batch_mod", "source_lang": "en_us"}

        result = translator.translate_entries(entries, context=context)

        self.assertEqual(len(result), 5)
        self.assertEqual(translator.batch_count, 3)
        self.assertEqual([len(batch) for batch in translator.last_batches], [2, 2, 1])
        self.assertEqual(translator.last_contexts[0], context)

    def test_empty_entries_and_invalid_batch_size(self) -> None:
        translator = MarkerStubTranslator()
        self.assertEqual(translator.translate_entries({}), {})
        self.assertEqual(translator.batch_count, 0)

        with self.assertRaises(ValueError):
            MarkerStubTranslator(batch_size=0)

    def test_error_fallback_hook_keeps_other_batches(self) -> None:
        """單一批次失敗時由降級鉤子安全保留原文，其他批次仍正常翻譯。"""
        translator = _FailingBatchTranslator(batch_size=2)
        entries = {
            "ok_1": "One",
            "ok_2": "Two",
            "fail_key": "Three",
            "ok_3": "Four",
        }
        result = translator.translate_entries(entries)

        self.assertEqual(result["ok_1"], "[OK] One")
        self.assertEqual(result["ok_2"], "[OK] Two")
        self.assertEqual(result["fail_key"], "Three")
        self.assertEqual(result["ok_3"], "Four")
        self.assertEqual(len(translator.errors), 1)
        self.assertEqual(translator.errors[0][0], ["fail_key", "ok_3"])


if __name__ == "__main__":
    unittest.main()
