"""`checker.py` 單元測試：鍵集合差異、無效值偵測、未翻候選與格式碼保護。"""

from __future__ import annotations

import unittest

from src.checker import (
    check_translation_integrity,
    extract_format_tokens,
    should_ignore_identical_to_english,
    validate_format_tokens,
)


class TestChecker(unittest.TestCase):
    """驗證翻譯完整性檢查與格式碼保護 helper。"""

    def test_same_length_different_keys_detected_as_incomplete(self) -> None:
        """即使鍵總數相同（缺 1 新鍵、多 1 舊鍵），仍必須判定為不完整。"""
        en_data = {"item.keep": "Iron", "item.new_key": "New Gem"}
        zh_data = {"item.keep": "鐵", "item.old_key": "舊寶石"}

        self.assertEqual(len(en_data), len(zh_data))
        report = check_translation_integrity(en_data, zh_data)

        self.assertFalse(report.is_complete)
        self.assertEqual(report.missing_keys, ["item.new_key"])
        self.assertEqual(report.extra_keys, ["item.old_key"])
        self.assertEqual(report.keys_needing_translation, ["item.new_key"])

    def test_invalid_values_detected(self) -> None:
        """正確偵測 None、空字串、純空白與非字串值。"""
        en_data = {
            "k_none": "None test",
            "k_empty": "Empty test",
            "k_space": "Space test",
            "k_num": "Number test",
            "k_ok": "Valid",
        }
        zh_data = {
            "k_none": None,
            "k_empty": "",
            "k_space": "   \t ",
            "k_num": 123,
            "k_ok": "有效",
        }
        report = check_translation_integrity(en_data, zh_data)

        self.assertFalse(report.is_complete)
        self.assertEqual(
            report.invalid_value_keys,
            {
                "k_empty": "empty",
                "k_none": "none",
                "k_num": "non_string",
                "k_space": "whitespace",
            },
        )
        self.assertEqual(
            report.keys_needing_translation,
            ["k_empty", "k_none", "k_num", "k_space"],
        )

    def test_untranslated_identical_to_en_vs_allowed_terms(self) -> None:
        """區分真正未翻譯的英文句與合理免翻的單位／數值／佔位符。"""
        en_data = {
            "item.sword": "Diamond Sword",
            "label.fps": "FPS",
            "label.ratio": "%1$s / %2$s",
            "label.url": "https://example.com",
            "label.percent": "50%",
            "label.ok": "Energy",
        }
        zh_data = {
            "item.sword": "Diamond Sword",
            "label.fps": "FPS",
            "label.ratio": "%1$s / %2$s",
            "label.url": "https://example.com",
            "label.percent": "50%",
            "label.ok": "能量",
        }
        report = check_translation_integrity(en_data, zh_data)

        self.assertFalse(report.is_complete)
        self.assertEqual(report.untranslated_keys, ["item.sword"])
        self.assertTrue(should_ignore_identical_to_english("F12"))
        self.assertTrue(should_ignore_identical_to_english("120 RF"))
        self.assertFalse(should_ignore_identical_to_english("Iron Ingot"))

    def test_extract_and_validate_format_tokens(self) -> None:
        """驗證 %s、%1$s、%d、{0}、§ 樣式碼、換行與 %% 之擷取與比對。"""
        source = "§aPlayer %1$s dealt %d damage ({0})\\n50% chance %s %%"
        tokens = extract_format_tokens(source)
        self.assertEqual(tokens, ["§a", "%1$s", "%d", "{0}", "\\n", "%s", "%%"])

        # 允許調整位置佔位符順序
        reordered = "§a對 {0} 造成 %d 點傷害的是 %1$s\\n50% 機率 %s %%"
        self.assertTrue(validate_format_tokens(source, reordered).is_valid)

        # 遺漏格式碼與多出佔位符必須被偵測
        broken = "玩家 %1$s 造成傷害 %2$s"
        result = validate_format_tokens(source, broken)
        self.assertFalse(result.is_valid)
        self.assertIn("§a", result.missing_tokens)
        self.assertIn("%d", result.missing_tokens)
        self.assertIn("%2$s", result.extra_tokens)


if __name__ == "__main__":
    unittest.main()
