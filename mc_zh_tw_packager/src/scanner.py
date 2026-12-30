"""唯讀掃描 Minecraft 模組（.jar）中的本地化語言檔。

設計原則：
1. 全程以 ``zipfile.ZipFile(jar_path, "r")`` 唯讀開啟封存檔，絕不修改原始模組。
2. 嚴格依據封存檔內部路徑 ``assets/<namespace>/lang/(en_us|zh_cn|zh_tw).json``
   擷取真實的 Namespace（命名空間），避免僅憑檔名猜測造成錯誤。
3. 驗證 Namespace 字元並阻擋路徑遍歷（Path Traversal）特徵，確保後續輸出安全。
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
import re
import traceback
from typing import Any
import zipfile

# 符合規範的模組語言檔路徑樣式
LANG_PATH_PATTERN = re.compile(r"^assets/([^/]+)/lang/(en_us|zh_cn|zh_tw)\.json$")

# 允許的 Namespace 字元樣式（相容部分舊版模組大寫字母，同時排除路徑分隔符與特殊控制字元）
SAFE_NAMESPACE_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+$")

# Windows 保留裝置名稱，避免輸出目錄建立失敗或異常行為
WINDOWS_RESERVED_NAMES = frozenset(
    {
        "con",
        "prn",
        "aux",
        "nul",
        *(f"com{index}" for index in range(1, 10)),
        *(f"lpt{index}" for index in range(1, 10)),
    }
)

SUPPORTED_LANG_CODES = ("en_us", "zh_cn", "zh_tw")


@dataclass(frozen=True)
class NamespaceLangFiles:
    """單一模組封存檔內某個 Namespace 所包含的語言檔索引。"""

    jar_path: Path
    namespace: str
    lang_entries: dict[str, str] = field(default_factory=dict)

    def has_lang(self, lang_code: str) -> bool:
        """判斷此 Namespace 是否具備指定語言碼的檔案。"""
        return lang_code in self.lang_entries


@dataclass(frozen=True)
class JarScanResult:
    """單一 `.jar` 檔案的掃描結果。"""

    jar_path: Path
    namespaces: list[NamespaceLangFiles] = field(default_factory=list)
    rejected_paths: list[str] = field(default_factory=list)
    error: str | None = None
    traceback_text: str | None = None


def is_safe_namespace(namespace: str) -> bool:
    """驗證擷取到的 Namespace 是否合法且無路徑遍歷（Path Traversal）風險。"""
    if not namespace or namespace in {".", ".."}:
        return False
    if ".." in namespace or "/" in namespace or "\\" in namespace or "\x00" in namespace:
        return False
    if namespace.lower() in WINDOWS_RESERVED_NAMES:
        return False
    return bool(SAFE_NAMESPACE_PATTERN.fullmatch(namespace))


def scan_mods_directory(mods_directory: Path, *, recursive: bool = False) -> list[Path]:
    """掃描指定模組資料夾中的 `.jar` 檔案清單（依路徑字典序排序）。

    Args:
        mods_directory: 模組資料夾路徑。
        recursive: 是否遞迴搜尋子資料夾，預設為 False（符合 Minecraft `mods/` 結構）。

    Returns:
        已排序的 `.jar` 檔案 `Path` 清單。

    Raises:
        FileNotFoundError: 指定的資料夾不存在。
        NotADirectoryError: 指定路徑不是資料夾。
    """
    if not mods_directory.exists():
        raise FileNotFoundError(f"模組資料夾不存在：{mods_directory}")
    if not mods_directory.is_dir():
        raise NotADirectoryError(f"指定路徑不是資料夾：{mods_directory}")

    iterator = mods_directory.rglob("*") if recursive else mods_directory.iterdir()
    jar_files = [
        path for path in iterator if path.is_file() and path.suffix.lower() == ".jar"
    ]
    return sorted(jar_files, key=lambda path: str(path).lower())


def scan_jar(jar_path: Path) -> JarScanResult:
    """唯讀掃描單一 `.jar` 封存檔，解析所有真實 Namespace 與語言檔路徑。

    若檔案損壞或無法讀取，不會拋出例外中斷整批流程，而是將錯誤資訊
    與例外堆疊封裝於回傳的 `JarScanResult` 中。
    """
    namespace_map: dict[str, dict[str, str]] = {}
    rejected_paths: list[str] = []

    try:
        with zipfile.ZipFile(jar_path, "r") as archive:
            for member_info in archive.infolist():
                if member_info.is_dir():
                    continue
                normalized_name = member_info.filename.replace("\\", "/")
                match = LANG_PATH_PATTERN.fullmatch(normalized_name)
                if match is None:
                    continue

                namespace, lang_code = match.group(1), match.group(2)
                if not is_safe_namespace(namespace):
                    rejected_paths.append(member_info.filename)
                    continue

                entries = namespace_map.setdefault(namespace, {})
                entries[lang_code] = member_info.filename
    except (zipfile.BadZipFile, zipfile.LargeZipFile, OSError, ValueError) as exc:
        return JarScanResult(
            jar_path=jar_path,
            namespaces=[],
            rejected_paths=rejected_paths,
            error=f"{type(exc).__name__}: {exc}",
            traceback_text=traceback.format_exc(),
        )

    namespaces = [
        NamespaceLangFiles(
            jar_path=jar_path,
            namespace=namespace,
            lang_entries=dict(sorted(lang_entries.items())),
        )
        for namespace, lang_entries in sorted(namespace_map.items())
    ]

    return JarScanResult(
        jar_path=jar_path,
        namespaces=namespaces,
        rejected_paths=rejected_paths,
    )


def read_lang_json(jar_path: Path, member_path: str) -> dict[str, Any]:
    """唯讀擷取並安全解析封存檔內的語言 JSON 檔。

    使用 `utf-8-sig` 以相容含 BOM（Byte Order Mark，位元組順序標記）的檔案，
    並透過標準函式庫 `json.loads` 進行安全反序列化。
    保留 `None` 或非字串值，交由 `checker.py` 執行無效值偵測。

    Raises:
        ValueError: JSON 根節點非物件（dict）或包含非字串鍵名。
        json.JSONDecodeError: JSON 語法錯誤。
        KeyError: 封存檔中找不到指定成員路徑。
        zipfile.BadZipFile: 封存檔損壞。
        UnicodeDecodeError: 檔案無法以 UTF-8 解碼。
    """
    with zipfile.ZipFile(jar_path, "r") as archive:
        raw_bytes = archive.read(member_path)

    decoded_text = raw_bytes.decode("utf-8-sig")
    parsed_data = json.loads(decoded_text)

    if not isinstance(parsed_data, dict):
        raise ValueError(
            f"語言檔根節點必須為 JSON 物件（dict），實際為 {type(parsed_data).__name__}"
        )

    result: dict[str, Any] = {}
    for key, value in parsed_data.items():
        if not isinstance(key, str):
            raise ValueError(f"語言檔鍵名必須為字串，實際收到：{type(key).__name__}")
        result[key] = value
    return result
