"""`scanner.py` 單元測試：唯讀驗證、Namespace 解析、多命名空間與安全性防護。"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import tempfile
import unittest
import zipfile

from src.scanner import is_safe_namespace, read_lang_json, scan_jar, scan_mods_directory


def _sha256(file_path: Path) -> str:
    return hashlib.sha256(file_path.read_bytes()).hexdigest()


def _create_jar(jar_path: Path, files: dict[str, str | bytes]) -> None:
    with zipfile.ZipFile(jar_path, "w") as archive:
        for member_name, content in files.items():
            data = content.encode("utf-8") if isinstance(content, str) else content
            archive.writestr(member_name, data)


class TestScanner(unittest.TestCase):
    """驗證 `.jar` 唯讀掃描與真實 Namespace 擷取邏輯。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_namespace_differs_from_filename_and_readonly(self) -> None:
        """檔名刻意與內部 namespace 不同時仍正確擷取，且原始 .jar 雜湊與修改時間不變。"""
        jar_path = self.tmp_dir / "totally-wrong-modname-1.2.3.jar"
        _create_jar(
            jar_path,
            {
                "assets/real_mod_ns/lang/en_us.json": json.dumps({"item.demo": "Copper"}),
                "assets/real_mod_ns/lang/zh_tw.json": json.dumps({"item.demo": "銅"}),
                "assets/real_mod_ns/lang/fr_fr.json": json.dumps({"item.demo": "Cuivre"}),
            },
        )
        hash_before = _sha256(jar_path)
        mtime_before = jar_path.stat().st_mtime_ns

        result = scan_jar(jar_path)
        self.assertIsNone(result.error)
        self.assertEqual(len(result.namespaces), 1)
        ns = result.namespaces[0]
        self.assertEqual(ns.namespace, "real_mod_ns")
        self.assertEqual(sorted(ns.lang_entries.keys()), ["en_us", "zh_tw"])

        en_data = read_lang_json(jar_path, ns.lang_entries["en_us"])
        self.assertEqual(en_data, {"item.demo": "Copper"})

        # 唯讀驗證
        self.assertEqual(_sha256(jar_path), hash_before)
        self.assertEqual(jar_path.stat().st_mtime_ns, mtime_before)

    def test_multiple_namespaces_in_single_jar(self) -> None:
        """單一 `.jar` 包含多個 namespace 時應分別列出。"""
        jar_path = self.tmp_dir / "bundle.jar"
        _create_jar(
            jar_path,
            {
                "assets/alpha/lang/en_us.json": json.dumps({"a": "A"}),
                "assets/beta/lang/zh_cn.json": json.dumps({"b": "乙"}),
                "assets/beta/lang/en_us.json": json.dumps({"b": "B"}),
            },
        )

        result = scan_jar(jar_path)
        self.assertIsNone(result.error)
        self.assertEqual([ns.namespace for ns in result.namespaces], ["alpha", "beta"])
        self.assertEqual(list(result.namespaces[0].lang_entries.keys()), ["en_us"])
        self.assertEqual(list(result.namespaces[1].lang_entries.keys()), ["en_us", "zh_cn"])

    def test_rejects_unsafe_namespace_and_path_traversal(self) -> None:
        """阻擋含路徑遍歷或非法字元的 namespace。"""
        self.assertFalse(is_safe_namespace(".."))
        self.assertFalse(is_safe_namespace("a..b"))
        self.assertFalse(is_safe_namespace("a/b"))
        self.assertFalse(is_safe_namespace("a\\b"))
        self.assertFalse(is_safe_namespace("CON"))
        self.assertTrue(is_safe_namespace("my_mod-1.0"))

        jar_path = self.tmp_dir / "evil.jar"
        _create_jar(
            jar_path,
            {
                "assets/../lang/en_us.json": json.dumps({"x": "evil"}),
                "assets/safe_ns/lang/en_us.json": json.dumps({"x": "ok"}),
            },
        )
        result = scan_jar(jar_path)
        self.assertEqual([ns.namespace for ns in result.namespaces], ["safe_ns"])
        self.assertIn("assets/../lang/en_us.json", result.rejected_paths)

    def test_corrupted_jar_returns_structured_error(self) -> None:
        """損壞的 `.jar` 應回傳錯誤資訊而非中斷呼叫端。"""
        bad_jar = self.tmp_dir / "broken.jar"
        bad_jar.write_bytes(b"not a valid zip archive")

        result = scan_jar(bad_jar)
        self.assertIsNotNone(result.error)
        self.assertIn("BadZipFile", result.error or "")
        self.assertEqual(result.namespaces, [])

    def test_read_lang_json_supports_utf8_bom_and_preserves_none(self) -> None:
        """讀取含 UTF-8 BOM 的語言檔，並保留 None 值供 checker 偵測。"""
        jar_path = self.tmp_dir / "bom.jar"
        payload = json.dumps({"valid": "ok", "empty": None}).encode("utf-8-sig")
        _create_jar(jar_path, {"assets/bom_mod/lang/en_us.json": payload})

        data = read_lang_json(jar_path, "assets/bom_mod/lang/en_us.json")
        self.assertEqual(data["valid"], "ok")
        self.assertIsNone(data["empty"])

    def test_scan_mods_directory_filters_and_sorts_jars(self) -> None:
        """僅列出 .jar 檔（不分大小寫）並排除非模組檔。"""
        (self.tmp_dir / "z_mod.jar").write_bytes(b"")
        (self.tmp_dir / "a_mod.JAR").write_bytes(b"")
        (self.tmp_dir / "readme.txt").write_text("ignore", encoding="utf-8")
        (self.tmp_dir / "subdir.jar").mkdir()

        found = scan_mods_directory(self.tmp_dir)
        self.assertEqual([p.name for p in found], ["a_mod.JAR", "z_mod.jar"])


if __name__ == "__main__":
    unittest.main()
