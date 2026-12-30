"""翻譯完整性檢查與格式碼保護模組。

檢查項目：
1. 鍵集合差異（Set Difference）：以集合差集 `en_keys - zh_keys` 偵測缺漏鍵，
   避免鍵數相同但鍵名不同造成的誤判。
2. 無效值偵測：偵測 `None`、空字串 `""`、純空白與非字串值。
3. 未翻候選偵測：偵測與英文原文完全相同且非合理專有名詞／代碼／數值的條目。
4. 格式碼與佔位符保護：擷取並比對 `%s`、`%1$s`、`%d`、`{0}`、`§[0-9a-fk-or]` 與 `\\n`。
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
import re
from typing import Any, Mapping

# 擷取 Minecraft 常見格式碼與佔位符：
# - printf 佔位符：%s、%1$s、%d、%.1f、%%（刻意不含空白旗標以避免誤判 "50% chance"）
# - 大括號佔位符：{0}、{1,number}
# - Minecraft 分節符號樣式碼：§0-9、§a-f、§k-o、§r（不分大小寫）
# - 實際換行字元（\n）與字面跳脫換行（\\n）
FORMAT_TOKEN_PATTERN = re.compile(
    r"%%"
    r"|%(?:\d+\$)?[-+#0,(]*(?:\d+)?(?:\.\d+)?[bcdeEfFgGnosxX]"
    r"|\{\d+(?:,[^}\n]+)?\}"
    r"|§[0-9a-fk-orA-FK-OR]"
    r"|\\n"
    r"|\n"
)

ASCII_LETTER_PATTERN = re.compile(r"[A-Za-z]")
ASCII_WORD_PATTERN = re.compile(r"[A-Za-z]+(?:/[A-Za-z]+)?")
URL_PATTERN = re.compile(r"^https?://\S+$", re.IGNORECASE)
FUNCTION_KEY_PATTERN = re.compile(r"^F(?:[1-9]|1[0-9]|2[0-4])$", re.IGNORECASE)

# 常見無須翻譯的技術縮寫、單位與按鍵名稱（比對時採小寫）
DEFAULT_IGNORE_TERMS = frozenset(
    {
        "fps",
        "tps",
        "ms",
        "hz",
        "khz",
        "mhz",
        "ghz",
        "rf",
        "fe",
        "eu",
        "mb",
        "kb",
        "gb",
        "tb",
        "b",
        "x",
        "y",
        "z",
        "id",
        "uuid",
        "url",
        "uri",
        "api",
        "gui",
        "hud",
        "nbt",
        "json",
        "rgb",
        "rgba",
        "hex",
        "ok",
        "vs",
        "na",
        "n/a",
        "ctrl",
        "alt",
        "shift",
        "tab",
        "esc",
        "enter",
        "space",
        "wasd",
        "minecraft",
        "forge",
        "fabric",
        "neoforge",
        "quilt",
        "discord",
        "github",
        "modrinth",
        "curseforge",
    }
)


@dataclass(frozen=True)
class FormatValidationResult:
    """單一條目格式碼／佔位符比對結果。"""

    is_valid: bool
    missing_tokens: dict[str, int] = field(default_factory=dict)
    extra_tokens: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class IntegrityReport:
    """單一 Namespace 語言檔之完整性檢查報告。"""

    is_complete: bool
    missing_keys: list[str]
    extra_keys: list[str]
    invalid_value_keys: dict[str, str]
    untranslated_keys: list[str]
    format_mismatches: dict[str, FormatValidationResult]
    keys_needing_translation: list[str]


def extract_format_tokens(text: str) -> list[str]:
    """擷取文字中所有格式碼與佔位符標記（保留出現順序與重複次數）。"""
    return FORMAT_TOKEN_PATTERN.findall(text)


def extract_format_token_counts(text: str) -> Counter[str]:
    """擷取格式碼與佔位符標記的出現次數多重集合（Multiset）。"""
    return Counter(extract_format_tokens(text))


def validate_format_tokens(source_text: str, target_text: str) -> FormatValidationResult:
    """驗證目標譯文是否完整保留原文的所有格式碼與佔位符。

    採用多重集合（Counter）比對，因此允許中文語序調整 `%1$s` 與 `%2$s` 的相對位置，
    但任何遺漏、多餘或被改壞的標記都會被偵測。
    """
    source_counts = extract_format_token_counts(source_text)
    target_counts = extract_format_token_counts(target_text)

    missing_counter = source_counts - target_counts
    extra_counter = target_counts - source_counts

    return FormatValidationResult(
        is_valid=(not missing_counter and not extra_counter),
        missing_tokens=dict(sorted(missing_counter.items())),
        extra_tokens=dict(sorted(extra_counter.items())),
    )


def detect_invalid_value(value: Any) -> str | None:
    """偵測單一語言條目值是否無效。

    Returns:
        若無效回傳原因代碼（`"none"`、`"non_string"`、`"empty"`、`"whitespace"`），
        有效則回傳 `None`。
    """
    if value is None:
        return "none"
    if not isinstance(value, str):
        return "non_string"
    if value == "":
        return "empty"
    if value.strip() == "":
        return "whitespace"
    return None


def should_ignore_identical_to_english(
    value: str,
    *,
    ignore_terms: frozenset[str] | set[str] | None = None,
) -> bool:
    """判斷某個與英文完全相同的值是否可視為合理免翻項目。

    判定規則包含：
    1. 移除所有格式碼／佔位符後不含任何英文字母（例如純數字、符號、`%1$s / %2$s`）。
    2. 屬於網址（URL）或功能鍵（`F1`～`F24`）。
    3. 位於忽略詞彙表（單位縮寫、專有名詞或自訂清單）中。
    """
    stripped = value.strip()
    if not stripped:
        return False

    if URL_PATTERN.fullmatch(stripped) or FUNCTION_KEY_PATTERN.fullmatch(stripped):
        return True

    without_tokens = FORMAT_TOKEN_PATTERN.sub("", stripped).strip()
    if not ASCII_LETTER_PATTERN.search(without_tokens):
        return True

    effective_ignore = (
        DEFAULT_IGNORE_TERMS | {term.lower() for term in ignore_terms}
        if ignore_terms
        else DEFAULT_IGNORE_TERMS
    )
    if without_tokens.lower() in effective_ignore:
        return True

    # 若移除數字、符號與格式碼後僅剩已知免翻詞彙（如 "120 RF"、"500 mB"、"Ctrl+Shift"），亦視為合理免翻
    words = ASCII_WORD_PATTERN.findall(without_tokens)
    if words and all(word.lower() in effective_ignore for word in words):
        return True

    return False


def check_translation_integrity(
    en_data: Mapping[str, Any],
    zh_data: Mapping[str, Any],
    *,
    check_untranslated: bool = True,
    check_format_tokens: bool = True,
    ignore_terms: frozenset[str] | set[str] | None = None,
) -> IntegrityReport:
    """比對英文基準檔（`en_us`）與中文語言檔之翻譯完整性。

    Args:
        en_data: 英文原文鍵值字典。
        zh_data: 繁體中文（或經 `s2twp` 轉換後）鍵值字典。
        check_untranslated: 是否將與英文完全相同且非免翻詞彙的條目列為待補翻。
        check_format_tokens: 是否執行格式碼／佔位符一致性檢查。
        ignore_terms: 額外免翻專有名詞／代碼集合（不分大小寫）。

    Returns:
        包含缺漏鍵、多餘鍵、無效值、未翻候選與格式警告之 `IntegrityReport`。
    """
    en_keys = set(en_data.keys())
    zh_keys = set(zh_data.keys())

    # 嚴格使用集合差集比對鍵名，避免總數相同卻鍵名不符的誤判
    missing_keys = sorted(en_keys - zh_keys)
    extra_keys = sorted(zh_keys - en_keys)

    invalid_value_keys: dict[str, str] = {}
    untranslated_keys: list[str] = []
    format_mismatches: dict[str, FormatValidationResult] = {}

    for key in sorted(en_keys & zh_keys):
        zh_value = zh_data[key]
        en_value = en_data[key]

        invalid_reason = detect_invalid_value(zh_value)
        if invalid_reason is not None:
            invalid_value_keys[key] = invalid_reason
            continue

        # 僅在英文基準值本身也是有效字串時執行未翻與格式檢查
        if not isinstance(en_value, str) or detect_invalid_value(en_value) is not None:
            continue

        if check_untranslated and zh_value == en_value:
            if not should_ignore_identical_to_english(en_value, ignore_terms=ignore_terms):
                untranslated_keys.append(key)

        if check_format_tokens:
            validation = validate_format_tokens(en_value, zh_value)
            if not validation.is_valid:
                format_mismatches[key] = validation

    # 亦檢查僅存在於中文檔的多餘鍵是否包含無效值
    for key in extra_keys:
        invalid_reason = detect_invalid_value(zh_data[key])
        if invalid_reason is not None:
            invalid_value_keys[key] = invalid_reason

    # 依穩定順序合併待補翻鍵名（排除僅存在於中文檔的多餘鍵，因無英文原文可供翻譯）
    needs_translation_set = (
        set(missing_keys)
        | (set(invalid_value_keys.keys()) & en_keys)
        | set(untranslated_keys)
    )
    keys_needing_translation = sorted(needs_translation_set)

    is_complete = not keys_needing_translation and not (
        set(invalid_value_keys.keys()) & en_keys
    )

    return IntegrityReport(
        is_complete=is_complete,
        missing_keys=missing_keys,
        extra_keys=extra_keys,
        invalid_value_keys=dict(sorted(invalid_value_keys.items())),
        untranslated_keys=untranslated_keys,
        format_mismatches=format_mismatches,
        keys_needing_translation=keys_needing_translation,
    )
