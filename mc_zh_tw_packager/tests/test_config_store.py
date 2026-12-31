"""`config_store.py` 單元測試：配置保存、敏感欄位剔除與規則文字解析。"""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from src.config_store import (
    ApiSettings,
    AppSettings,
    format_conversion_rules_text,
    format_ignore_terms_text,
    load_settings,
    parse_conversion_rules_text,
    parse_ignore_terms_text,
    save_settings,
)


class TestConfigStore(unittest.TestCase):
    """驗證本機配置保存與機密過濾安全保證。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.config_path = Path(self._tmp.name) / "user_settings.json"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_save_and_load_roundtrip_without_secrets(self) -> None:
        settings = AppSettings(
            api=ApiSettings(
                model="gemini-3.8-flash",
                batch_size=25,
                max_batch_chars=2500,
                request_interval_seconds=6.5,
                max_retries=4,
                custom_prompt="魔法風格",
                deduplicate_within_mod=True,
            ),
            update_mode=True,
            mc_version="1.21.4",
            ignore_terms=["Malum", "Botania", "malum"],
            custom_conversion_rules={"魔力": "瑪那", "附魔台": "附魔臺"},
        )
        save_settings(settings, self.config_path)

        raw = json.loads(self.config_path.read_text(encoding="utf-8"))
        self.assertNotIn("api_key", raw)
        self.assertNotIn("api_key", raw["api_config"])
        self.assertEqual(raw["ignore_terms"], ["Malum", "Botania"])

        loaded = load_settings(self.config_path)
        self.assertTrue(loaded.update_mode)
        self.assertEqual(loaded.mc_version, "1.21.4")
        self.assertEqual(loaded.api.model, "gemini-3.8-flash")
        self.assertEqual(loaded.api.batch_size, 25)
        self.assertEqual(loaded.api.custom_prompt, "魔法風格")
        self.assertEqual(loaded.custom_conversion_rules, {"魔力": "瑪那", "附魔台": "附魔臺"})

    def test_load_strips_accidental_secret_fields_and_handles_corrupted_json(self) -> None:
        self.config_path.write_text(
            json.dumps(
                {
                    "api_key": "SHOULD_NOT_LOAD",
                    "api_config": {
                        "model": "gemini-3.5-flash-lite",
                        "x-goog-api-key": "SHOULD_NOT_LOAD",
                        "batch_size": -5,
                    },
                }
            ),
            encoding="utf-8",
        )
        loaded = load_settings(self.config_path)
        self.assertEqual(loaded.api.batch_size, 40)
        self.assertNotIn("api_key", loaded.to_dict())
        self.assertNotIn("x-goog-api-key", loaded.to_dict()["api_config"])

        self.config_path.write_text("{corrupted json", encoding="utf-8")
        fallback = load_settings(self.config_path)
        self.assertEqual(fallback.api.batch_size, 40)

    def test_parse_and_format_ignore_terms_and_conversion_rules(self) -> None:
        terms = parse_ignore_terms_text("Malum, Botania\nmalum；Ars Nouveau")
        self.assertEqual(terms, ["Malum", "Botania", "Ars Nouveau"])
        self.assertEqual(format_ignore_terms_text(terms), "Malum\nBotania\nArs Nouveau")

        rules = parse_conversion_rules_text(
            "# 註解行\n魔力=瑪那\n附魔台=>附魔臺\n"
        )
        self.assertEqual(rules, {"魔力": "瑪那", "附魔台": "附魔臺"})
        self.assertEqual(format_conversion_rules_text(rules), "魔力=瑪那\n附魔台=附魔臺")

        with self.assertRaises(ValueError):
            parse_conversion_rules_text("無效規則行")


if __name__ == "__main__":
    unittest.main()
