"""`pipeline.py`、`packer.py` 與 `main.py` 端到端單元測試。

涵蓋驗收標準：
- 5-1 完整與缺漏補齊（含同長度不同鍵集合）
- 5-2 簡繁轉換（注入替身必測；若環境已安裝 OpenCC 亦執行真實 `s2twp` 測試）
- 5-3 僅有英文檔翻譯產生
- 5-4 損壞 `.jar`、無語言檔、壞掉的 JSON 與缺相依皆寫入 `build.log` 且不中斷整批流程
- `pack.mcmeta` 與 `config/pack_formats.json` 版本對應正確
- 原始 `.jar` 雜湊值與修改時間不變
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import tempfile
import unittest
import zipfile

from src.main import main as cli_main, resolve_pack_format
from src.packer import load_pack_formats, redact_secrets
from src.pipeline import (
    NamespaceStatus,
    OpenCCConverter,
    TranslationPipeline,
    is_opencc_available,
)
from src.translator import MarkerStubTranslator


def _sha256(file_path: Path) -> str:
    return hashlib.sha256(file_path.read_bytes()).hexdigest()


def _create_jar(jar_path: Path, files: dict[str, str | bytes]) -> None:
    with zipfile.ZipFile(jar_path, "w") as archive:
        for member_name, content in files.items():
            data = content.encode("utf-8") if isinstance(content, str) else content
            archive.writestr(member_name, data)


class _StubS2twpConverter:
    """測試用簡易簡繁詞彙替身（於未安裝 OpenCC 時驗證 5-2 流程串接）。"""

    _TABLE = str.maketrans({"软": "軟", "体": "體", "铁": "鐵", "矿": "礦", "电": "電"})

    def convert(self, text: str) -> str:
        return text.translate(self._TABLE).replace("软件", "軟體").replace("视频", "影片")


class TestPipeline(unittest.TestCase):
    """驗證 5-1 ～ 5-4 狀態機、`pack.mcmeta`、`build.log` 與容錯能力。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base_dir = Path(self._tmp.name)
        self.mods_dir = self.base_dir / "mods"
        self.output_dir = self.base_dir / "output"
        self.mods_dir.mkdir()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_full_state_machine_and_resilience(self) -> None:
        """在同一批次中同時驗證 5-1、5-2、5-3、5-4 與原始檔案唯讀不變性。"""
        # 5-1 完整
        jar_5_1_ok = self.mods_dir / "wrong_name_a.jar"
        _create_jar(
            jar_5_1_ok,
            {
                "assets/mod_complete/lang/en_us.json": json.dumps({"a": "Hello", "b": "%s"}),
                "assets/mod_complete/lang/zh_tw.json": json.dumps({"a": "你好", "b": "%s"}),
            },
        )
        # 5-1 不完整（故意維持 len(zh) == len(en) 但鍵名不同）
        jar_5_1_patch = self.mods_dir / "mod_patch.jar"
        _create_jar(
            jar_5_1_patch,
            {
                "assets/mod_patch/lang/en_us.json": json.dumps(
                    {"keep": "Iron", "new_item": "§bCrystal %1$s"}
                ),
                "assets/mod_patch/lang/zh_tw.json": json.dumps(
                    {"keep": "鐵", "old_item": "舊物品"}
                ),
            },
        )
        # 5-2 無 zh_tw，有 zh_cn（缺 1 鍵）
        jar_5_2 = self.mods_dir / "mod_sc.jar"
        _create_jar(
            jar_5_2,
            {
                "assets/mod_sc/lang/en_us.json": json.dumps(
                    {"item.ore": "Iron Ore", "item.missing": "New Wire"}
                ),
                "assets/mod_sc/lang/zh_cn.json": json.dumps(
                    {"item.ore": "铁矿"}
                ),
            },
        )
        # 5-3 僅有 en_us
        jar_5_3 = self.mods_dir / "mod_en.jar"
        _create_jar(
            jar_5_3,
            {
                "assets/mod_en/lang/en_us.json": json.dumps({"gui.open": "Open %s"}),
            },
        )
        # 5-4 損壞 .jar
        jar_broken = self.mods_dir / "broken.jar"
        jar_broken.write_bytes(b"corrupted jar bytes")

        # 5-4 無語言檔 .jar
        jar_empty = self.mods_dir / "no_lang.jar"
        _create_jar(jar_empty, {"META-INF/MANIFEST.MF": "Manifest-Version: 1.0\n"})

        # 5-4 損壞 JSON
        jar_bad_json = self.mods_dir / "bad_json.jar"
        _create_jar(jar_bad_json, {"assets/bad_json/lang/en_us.json": "{not valid json"})

        # 記錄所有原始 .jar 的 SHA-256 與 mtime_ns
        original_stats = {
            jar: (_sha256(jar), jar.stat().st_mtime_ns)
            for jar in self.mods_dir.glob("*.jar")
        }

        pack_formats = load_pack_formats()
        pipeline = TranslationPipeline(
            translator=MarkerStubTranslator(marker_prefix="[TODO_TW] ", batch_size=2),
            converter=_StubS2twpConverter(),
        )
        summary = pipeline.run(
            mods_dir=self.mods_dir,
            output_dir=self.output_dir,
            pack_format=pack_formats["1.20.4"],
        )

        # 驗證 pack.mcmeta
        mcmeta = json.loads((self.output_dir / "pack.mcmeta").read_text(encoding="utf-8"))
        self.assertEqual(mcmeta["pack"]["pack_format"], 22)

        # 驗證 5-1 完整（真實 namespace 為 mod_complete，而非 wrong_name_a）
        out_complete = json.loads(
            (self.output_dir / "assets/mod_complete/lang/zh_tw.json").read_text(encoding="utf-8")
        )
        self.assertEqual(out_complete, {"a": "你好", "b": "%s"})

        # 驗證 5-1 補齊
        out_patch = json.loads(
            (self.output_dir / "assets/mod_patch/lang/zh_tw.json").read_text(encoding="utf-8")
        )
        self.assertEqual(out_patch["keep"], "鐵")
        self.assertEqual(out_patch["new_item"], "[TODO_TW] §bCrystal %1$s")
        self.assertEqual(out_patch["old_item"], "舊物品")

        # 驗證 5-2 簡繁轉換 + 缺漏補齊
        out_sc = json.loads(
            (self.output_dir / "assets/mod_sc/lang/zh_tw.json").read_text(encoding="utf-8")
        )
        self.assertEqual(out_sc["item.ore"], "鐵礦")
        self.assertEqual(out_sc["item.missing"], "[TODO_TW] New Wire")

        # 驗證 5-3 英文整份送交翻譯介面
        out_en = json.loads(
            (self.output_dir / "assets/mod_en/lang/zh_tw.json").read_text(encoding="utf-8")
        )
        self.assertEqual(out_en["gui.open"], "[TODO_TW] Open %s")

        # 驗證 5-4 狀態與 build.log
        status_by_ns = {item.namespace: item.status for item in summary.results}
        self.assertEqual(status_by_ns["mod_complete"], NamespaceStatus.ST_5_1_COMPLETE)
        self.assertEqual(status_by_ns["mod_patch"], NamespaceStatus.ST_5_1_PATCHED)
        self.assertEqual(status_by_ns["mod_sc"], NamespaceStatus.ST_5_2_CONVERTED_PATCHED)
        self.assertEqual(status_by_ns["mod_en"], NamespaceStatus.ST_5_3_TRANSLATED_FROM_EN)
        self.assertEqual(status_by_ns["bad_json"], NamespaceStatus.ST_5_4_SKIPPED)
        self.assertEqual(status_by_ns["<jar_error>"], NamespaceStatus.ST_5_4_SKIPPED)
        self.assertEqual(status_by_ns["<no_lang>"], NamespaceStatus.ST_5_4_SKIPPED)

        log_text = (self.output_dir / "build.log").read_text(encoding="utf-8")
        self.assertIn("broken.jar", log_text)
        self.assertIn("no_lang.jar", log_text)
        self.assertIn("bad_json.jar", log_text)
        self.assertIn("BadZipFile", log_text)
        self.assertIn("JSONDecodeError", log_text)

        # 唯讀驗證：所有原始 .jar 的雜湊與修改時間必須完全未變
        for jar, (old_hash, old_mtime) in original_stats.items():
            self.assertEqual(_sha256(jar), old_hash)
            self.assertEqual(jar.stat().st_mtime_ns, old_mtime)

    @unittest.skipUnless(is_opencc_available(), "環境尚未安裝 opencc-python-reimplemented")
    def test_real_opencc_s2twp_conversion(self) -> None:
        """若環境已安裝 OpenCC，驗證真實 `s2twp` 完整／缺漏分支、台灣慣用語與格式碼保護。"""
        # 5-2 完整（所有鍵齊全且無未翻）
        jar_sc_complete = self.mods_dir / "real_sc_complete.jar"
        _create_jar(
            jar_sc_complete,
            {
                "assets/real_sc_complete/lang/en_us.json": json.dumps(
                    {
                        "msg.server": "§aServer %1$s (%d ms)",
                        "msg.info": "Cache info\n{0} %%",
                        "msg.ui": "Default memory & mouse file on screen",
                    }
                ),
                "assets/real_sc_complete/lang/zh_cn.json": json.dumps(
                    {
                        "msg.server": "§a服务器 %1$s (%d ms)",
                        "msg.info": "缓存信息\n{0} %%",
                        "msg.ui": "默认内存与鼠标屏幕文件",
                    }
                ),
            },
        )
        # 5-2 不完整（缺 1 鍵）
        jar_sc_patched = self.mods_dir / "real_sc.jar"
        _create_jar(
            jar_sc_patched,
            {
                "assets/real_sc/lang/en_us.json": json.dumps(
                    {"msg.video": "Watch %1$s video", "item.missing": "Copper"}
                ),
                "assets/real_sc/lang/zh_cn.json": json.dumps(
                    {"msg.video": "观看 %1$s 视频软件"}
                ),
            },
        )
        translator = MarkerStubTranslator(marker_prefix="[TODO_TW] ")
        pipeline = TranslationPipeline(
            translator=translator,
            converter=OpenCCConverter("s2twp"),
        )
        summary = pipeline.run(mods_dir=self.mods_dir, output_dir=self.output_dir, pack_format=34)

        status_by_ns = {item.namespace: item.status for item in summary.results}
        self.assertEqual(
            status_by_ns["real_sc_complete"], NamespaceStatus.ST_5_2_CONVERTED_COMPLETE
        )
        self.assertEqual(
            status_by_ns["real_sc"], NamespaceStatus.ST_5_2_CONVERTED_PATCHED
        )

        out_complete = json.loads(
            (self.output_dir / "assets/real_sc_complete/lang/zh_tw.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(out_complete["msg.server"], "§a伺服器 %1$s (%d ms)")
        self.assertEqual(out_complete["msg.info"], "快取資訊\n{0} %%")
        self.assertEqual(out_complete["msg.ui"], "預設記憶體與滑鼠螢幕檔案")

        out_patched = json.loads(
            (self.output_dir / "assets/real_sc/lang/zh_tw.json").read_text(encoding="utf-8")
        )
        self.assertIn("影片", out_patched["msg.video"])
        self.assertIn("軟體", out_patched["msg.video"])
        self.assertIn("%1$s", out_patched["msg.video"])
        self.assertEqual(out_patched["item.missing"], "[TODO_TW] Copper")

    def test_pack_format_resolution_and_cli(self) -> None:
        """驗證版本對照表、手動覆寫與 CLI 端到端執行。"""
        self.assertEqual(resolve_pack_format(mc_version="1.20.1", override_pack_format=None), 15)
        self.assertEqual(resolve_pack_format(mc_version="1.21.1", override_pack_format=None), 34)
        self.assertEqual(resolve_pack_format(mc_version="1.21.4", override_pack_format=None), 46)
        self.assertEqual(resolve_pack_format(mc_version="1.21.1", override_pack_format=99), 99)

        jar_en = self.mods_dir / "cli_demo.jar"
        _create_jar(
            jar_en,
            {"assets/cli_demo/lang/en_us.json": json.dumps({"title": "Demo"})},
        )
        exit_code = cli_main(
            [
                "--mods-dir",
                str(self.mods_dir),
                "--output-dir",
                str(self.output_dir),
                "--mc-version",
                "1.21.4",
            ]
        )
        self.assertEqual(exit_code, 0)
        mcmeta = json.loads((self.output_dir / "pack.mcmeta").read_text(encoding="utf-8"))
        self.assertEqual(mcmeta["pack"]["pack_format"], 46)

    def test_log_secret_redaction(self) -> None:
        """確認敏感金鑰樣式會在寫入紀錄前被遮蔽。"""
        masked = redact_secrets("error api_key=super_secret_value_123")
        self.assertNotIn("super_secret_value_123", masked)
        self.assertIn("[REDACTED]", masked)

    def test_missing_opencc_skips_only_5_2_without_aborting_batch(self) -> None:
        """若 5-2 遇到缺少 OpenCC 的情況，應寫入 build.log 並繼續處理其他模組。"""
        from unittest.mock import patch

        from src.pipeline import OpenCCNotAvailableError

        jar_sc = self.mods_dir / "sc_only.jar"
        _create_jar(
            jar_sc,
            {
                "assets/sc_only/lang/en_us.json": json.dumps({"a": "Hello"}),
                "assets/sc_only/lang/zh_cn.json": json.dumps({"a": "你好"}),
            },
        )
        jar_en = self.mods_dir / "en_after.jar"
        _create_jar(
            jar_en,
            {"assets/en_after/lang/en_us.json": json.dumps({"b": "World"})},
        )

        pipeline = TranslationPipeline(translator=MarkerStubTranslator(marker_prefix="[TODO_TW] "))
        with patch("src.pipeline.OpenCCConverter", side_effect=OpenCCNotAvailableError("missing opencc")):
            summary = pipeline.run(
                mods_dir=self.mods_dir,
                output_dir=self.output_dir,
                pack_format=34,
            )

        status_by_ns = {item.namespace: item.status for item in summary.results}
        self.assertEqual(status_by_ns["sc_only"], NamespaceStatus.ST_5_4_SKIPPED)
        self.assertEqual(status_by_ns["en_after"], NamespaceStatus.ST_5_3_TRANSLATED_FROM_EN)
        log_text = (self.output_dir / "build.log").read_text(encoding="utf-8")
        self.assertIn("OpenCCNotAvailableError", log_text)
        conv_log_text = (self.output_dir / "conversion.log").read_text(encoding="utf-8")
        self.assertIn("OpenCCNotAvailableError", conv_log_text)

    def test_two_phase_stats_deduplication_and_separate_logs(self) -> None:
        """驗證兩階段流程、按模組分開送出、模組內去重與三份獨立紀錄檔。"""
        jar_a = self.mods_dir / "mod_a.jar"
        _create_jar(
            jar_a,
            {
                "assets/mod_a/lang/en_us.json": json.dumps(
                    {
                        "ui.ok": "Confirm Action",
                        "ui.ok_dup": "Confirm Action",  # 同模組內重複
                        "item.ore": "Iron Ore",
                    }
                ),
                "assets/mod_a/lang/zh_cn.json": json.dumps({"item.ore": "铁矿"}),
            },
        )
        jar_b = self.mods_dir / "mod_b.jar"
        _create_jar(
            jar_b,
            {
                "assets/mod_b/lang/en_us.json": json.dumps(
                    {"ui.confirm": "Confirm Action", "ui.close": "Close %s"}
                ),
            },
        )

        class _RecordingTranslator:
            def __init__(self) -> None:
                self.calls: list[tuple[dict[str, str] | None, dict[str, str]]] = []

            def translate_entries(
                self,
                entries: dict[str, str],
                context: dict[str, str] | None = None,
            ) -> dict[str, str]:
                self.calls.append((dict(context) if context else None, dict(entries)))
                return {k: f"[TW] {v}" for k, v in entries.items()}

        recorder = _RecordingTranslator()
        pipeline = TranslationPipeline(converter=_StubS2twpConverter())
        prepared = pipeline.scan_and_prepare(
            mods_dir=self.mods_dir,
            output_dir=self.output_dir,
            pack_format=34,
        )

        stats = prepared.stats
        self.assertEqual(stats.namespace_count, 2)
        self.assertEqual(stats.total_entries, 4)  # mod_a: 2, mod_b: 2
        self.assertEqual(stats.unique_entries, 3)  # mod_a去重後: 1, mod_b: 2
        self.assertEqual(stats.duplicate_entries_saved, 1)
        self.assertEqual(stats.total_words, 7)  # Confirm Action (x3=6) + Close (1)
        self.assertEqual(stats.unique_words, 5)  # mod_a: Confirm Action (2) + mod_b: 3

        summary = pipeline.run_translation(
            prepared=prepared,
            translator=recorder,
            deduplicate=True,
        )
        # 驗證按模組分開呼叫（兩次呼叫，各有對應 namespace）且模組內去重生效
        self.assertEqual(len(recorder.calls), 2)
        self.assertEqual(recorder.calls[0][0]["namespace"], "mod_a")
        self.assertEqual(len(recorder.calls[0][1]), 1)
        self.assertEqual(recorder.calls[1][0]["namespace"], "mod_b")
        self.assertEqual(len(recorder.calls[1][1]), 2)

        out_a = json.loads(
            (self.output_dir / "assets/mod_a/lang/zh_tw.json").read_text(encoding="utf-8")
        )
        out_b = json.loads(
            (self.output_dir / "assets/mod_b/lang/zh_tw.json").read_text(encoding="utf-8")
        )
        self.assertEqual(out_a["item.ore"], "鐵礦")
        self.assertEqual(out_a["ui.ok"], "[TW] Confirm Action")
        self.assertEqual(out_a["ui.ok_dup"], "[TW] Confirm Action")
        self.assertEqual(out_b["ui.confirm"], "[TW] Confirm Action")
        self.assertEqual(out_b["ui.close"], "[TW] Close %s")

        # 驗證 build.log / conversion.log / translation.log 分離紀錄
        self.assertTrue((self.output_dir / "build.log").exists())
        conv_log = (self.output_dir / "conversion.log").read_text(encoding="utf-8")
        trans_log = (self.output_dir / "translation.log").read_text(encoding="utf-8")
        self.assertIn("簡繁轉換完成", conv_log)
        self.assertNotIn("去重後條目=", conv_log)
        self.assertIn("去重後條目=3", trans_log)
        self.assertIn("按模組分開送出", trans_log)
        self.assertEqual(summary.total_patched_entries, 4)

    def test_update_mode_reuses_existing_output_and_custom_conversion_rules(self) -> None:
        """驗證更新模式沿用既有輸出檔、先由模組補缺，並支援自訂簡繁轉換規則與免翻詞彙。"""
        jar_mod = self.mods_dir / "magic_mod.jar"
        _create_jar(
            jar_mod,
            {
                "assets/magic_mod/lang/en_us.json": json.dumps(
                    {
                        "k.existing": "Old Key",
                        "k.from_cn": "Mana Power %s",
                        "k.ignore": "Malum",
                        "k.need_api": "New Spell",
                    }
                ),
                "assets/magic_mod/lang/zh_cn.json": json.dumps(
                    {"k.from_cn": "魔力力量 %s"}
                ),
            },
        )
        # 預先建立輸出資料夾既有 zh_tw.json（模擬前次建置或手動校對成果）
        existing_file = self.output_dir / "assets/magic_mod/lang/zh_tw.json"
        existing_file.parent.mkdir(parents=True, exist_ok=True)
        existing_file.write_text(
            json.dumps({"k.existing": "手動校對舊譯文"}, ensure_ascii=False),
            encoding="utf-8",
        )

        pipeline = TranslationPipeline(
            converter=_StubS2twpConverter(),
            ignore_terms=["Malum"],
            custom_conversion_rules={"魔力": "瑪那", "力量": "威能"},
        )
        prepared = pipeline.scan_and_prepare(
            mods_dir=self.mods_dir,
            output_dir=self.output_dir,
            pack_format=34,
            update_mode=True,
        )

        # k.existing 沿用輸出、k.from_cn 由 jar zh_cn 補回並套用自訂規則、k.ignore 免翻
        # 最後應僅剩 k.need_api 需要送交翻譯
        self.assertEqual(prepared.reused_existing_entries, 1)
        self.assertEqual(prepared.supplemented_from_jar_entries, 1)
        self.assertEqual(prepared.custom_rule_replacements, 2)
        self.assertEqual(prepared.stats.total_entries, 1)
        self.assertEqual(prepared.pending_plans[0].pending_entries[0].key, "k.need_api")

        summary = pipeline.run_translation(
            prepared=prepared,
            translator=MarkerStubTranslator(marker_prefix="[API] "),
        )
        result_json = json.loads(existing_file.read_text(encoding="utf-8"))
        self.assertEqual(result_json["k.existing"], "手動校對舊譯文")
        self.assertEqual(result_json["k.from_cn"], "瑪那威能 %s")
        self.assertEqual(result_json["k.ignore"], "Malum")
        self.assertEqual(result_json["k.need_api"], "[API] New Spell")
        self.assertEqual(summary.reused_existing_entries, 1)
        self.assertEqual(
            summary.results[0].status, NamespaceStatus.ST_UPDATE_PATCHED
        )

    def test_skip_translation_exports_untranslated_list(self) -> None:
        """驗證跳過翻譯時保留 5-1/5-2 基礎檔、略過產生全英文 5-3 並匯出未翻譯清單 JSON。"""
        jar_sc = self.mods_dir / "mod_sc.jar"
        _create_jar(
            jar_sc,
            {
                "assets/mod_sc/lang/en_us.json": json.dumps(
                    {"item.ore": "Iron Ore", "item.new": "Arcane Gem"}
                ),
                "assets/mod_sc/lang/zh_cn.json": json.dumps({"item.ore": "铁矿"}),
            },
        )
        jar_en = self.mods_dir / "mod_en.jar"
        _create_jar(
            jar_en,
            {"assets/mod_en/lang/en_us.json": json.dumps({"gui.open": "Open"})},
        )

        pipeline = TranslationPipeline(converter=_StubS2twpConverter())
        prepared = pipeline.scan_and_prepare(
            mods_dir=self.mods_dir,
            output_dir=self.output_dir,
            pack_format=34,
        )
        summary = pipeline.export_untranslated(prepared)

        self.assertTrue(summary.translation_skipped)
        self.assertIsNotNone(summary.untranslated_list_path)
        self.assertTrue((self.output_dir / "assets/mod_sc/lang/zh_tw.json").exists())
        # 5-3 跳過翻譯時不應產生全英文 zh_tw.json
        self.assertFalse((self.output_dir / "assets/mod_en/lang/zh_tw.json").exists())

        exported = json.loads(summary.untranslated_list_path.read_text(encoding="utf-8"))
        self.assertEqual(exported["total_entries"], 2)
        self.assertEqual(
            [item["key"] for item in exported["entries_by_namespace"]["mod_sc"]],
            ["item.new"],
        )
        self.assertEqual(
            [item["key"] for item in exported["entries_by_namespace"]["mod_en"]],
            ["gui.open"],
        )
        self.assertIn("已匯出未翻譯清單", (self.output_dir / "translation.log").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
