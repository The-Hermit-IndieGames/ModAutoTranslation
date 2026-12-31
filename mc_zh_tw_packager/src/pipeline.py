"""串接 5-1 ～ 5-4 狀態機流程的兩階段主控管線（Pipeline）。

兩階段架構：
- **階段一（`scan_and_prepare`）**：唯讀掃描所有 `.jar`、執行 5-2 簡繁轉換（`OpenCC("s2twp")`）
  與翻譯完整性檢查，將完整檔案直接寫出，並將所有待翻譯條目暫存於 `PreparedBuild` 中
  供使用者檢視統計數據（行數、去重後筆數、單詞數、字元數）後再決定處理方式。
  - 掃描／狀態紀錄寫入 `build.log`。
  - 簡繁轉換細節獨立寫入 `conversion.log`。
- **階段二（由使用者決定）**：
  - **`run_translation`**：以指定翻譯器（如 `GeminiTranslator` 或 `MarkerStubTranslator`）
    進行翻譯（支援全域重複字串去重以節省 API 用量），補齊並寫出所有 `zh_tw.json`。
  - **`export_untranslated`**：跳過翻譯，保留已完成與已簡繁轉換的 `zh_tw.json`，
    並輸出未翻譯部分清單（`untranslated_entries.json`）供後續手動翻譯。
  - 所有翻譯與 API 用量／跳過紀錄皆獨立寫入 `translation.log`。

為維持既有 CLI 與單元測試相容性，保留單次執行的 `run()` 包裝方法。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
import json
import re
import time
from typing import Any, Mapping, Protocol

from src.checker import (
    FORMAT_TOKEN_PATTERN,
    IntegrityReport,
    check_translation_integrity,
    detect_invalid_value,
    should_ignore_identical_to_english,
    validate_format_tokens,
)
from src.packer import (
    BuildLogger,
    DEFAULT_PACK_DESCRIPTION,
    resolve_safe_output_path,
    write_lang_file,
    write_pack_mcmeta,
    write_untranslated_list,
)
from src.scanner import NamespaceLangFiles, read_lang_json, scan_jar, scan_mods_directory
from src.translator import (
    GeminiTranslator,
    MarkerStubTranslator,
    TranslatorProtocol,
    split_smart_batches,
)

WORD_COUNT_PATTERN = re.compile(r"[A-Za-z0-9]+(?:['’-][A-Za-z0-9]+)*")

BUILD_LOG_FILENAME = "build.log"
CONVERSION_LOG_FILENAME = "conversion.log"
TRANSLATION_LOG_FILENAME = "translation.log"
DEFAULT_UNTRANSLATED_FILENAME = "untranslated_entries.json"


class OpenCCNotAvailableError(RuntimeError):
    """當流程需要簡繁轉換（5-2）但環境尚未安裝 OpenCC 套件時拋出。"""


class ChineseConverter(Protocol):
    """簡繁轉換介面，便於測試時注入替身或抽換轉換引擎。"""

    def convert(self, text: str) -> str:
        """將輸入文字轉換為繁體中文（台灣慣用語）。"""
        ...


def is_opencc_available() -> bool:
    """檢查執行環境是否已安裝可用的 `opencc` 模組。"""
    try:
        from opencc import OpenCC  # type: ignore[import-not-found]
    except ImportError:
        return False
    return callable(OpenCC)


def _convert_preserving_format_tokens(text: str, converter_fn: Callable[[str], str]) -> str:
    """對非格式碼文字段落執行簡繁轉換，確保所有佔位符與 `§` 樣式碼完全不變。"""
    parts: list[str] = []
    last_end = 0
    for match in FORMAT_TOKEN_PATTERN.finditer(text):
        start, end = match.span()
        if start > last_end:
            parts.append(converter_fn(text[last_end:start]))
        parts.append(match.group(0))
        last_end = end
    if last_end < len(text):
        parts.append(converter_fn(text[last_end:]))
    return "".join(parts)


def build_custom_rules_pattern(rules: Mapping[str, str]) -> re.Pattern[str] | None:
    """依來源詞長度由長至短建構單趟正規表示式，避免規則相互覆寫。"""
    valid_keys = sorted((key for key in rules if key), key=len, reverse=True)
    if not valid_keys:
        return None
    return re.compile("|".join(re.escape(key) for key in valid_keys))


def apply_custom_conversion_rules(
    text: str,
    rules: Mapping[str, str],
    compiled_pattern: re.Pattern[str] | None = None,
) -> tuple[str, int]:
    """在保護格式碼的前提下套用自訂簡繁轉換替換規則，回傳 `(轉換後文字, 替換次數)`。"""
    if not rules:
        return text, 0
    pattern = compiled_pattern if compiled_pattern is not None else build_custom_rules_pattern(rules)
    if pattern is None:
        return text, 0

    replace_count = 0

    def _replace_segment(segment: str) -> str:
        nonlocal replace_count
        converted_segment, count = pattern.subn(lambda match: rules[match.group(0)], segment)
        replace_count += count
        return converted_segment

    return _convert_preserving_format_tokens(text, _replace_segment), replace_count


class OpenCCConverter:
    """封裝 `OpenCC("s2twp")` 的簡繁轉換器（支援保留格式碼與自訂詞彙替換規則）。"""

    def __init__(
        self,
        profile: str = "s2twp",
        *,
        custom_rules: Mapping[str, str] | None = None,
    ) -> None:
        self.profile = profile
        self.custom_rules: dict[str, str] = (
            {str(k): str(v) for k, v in custom_rules.items() if k} if custom_rules else {}
        )
        self._custom_pattern = build_custom_rules_pattern(self.custom_rules)
        try:
            from opencc import OpenCC  # type: ignore[import-not-found]
        except ImportError as exc:
            raise OpenCCNotAvailableError(
                "尚未安裝簡繁轉換套件，無法執行 5-2（zh_cn -> zh_tw）轉換。"
                "請先執行：pip install opencc-python-reimplemented"
            ) from exc
        self._engine = OpenCC(profile)

    def convert(self, text: str) -> str:
        """以 OpenCC `s2twp` 轉換文字，並保護格式碼與套用自訂規則。"""
        converted = _convert_preserving_format_tokens(text, self._engine.convert)
        if self.custom_rules:
            converted, _ = apply_custom_conversion_rules(
                converted, self.custom_rules, self._custom_pattern
            )
        return converted


def count_words(text: str) -> int:
    """計算移除格式碼後的英文／數字單詞數量。"""
    without_tokens = FORMAT_TOKEN_PATTERN.sub(" ", text)
    return len(WORD_COUNT_PATTERN.findall(without_tokens))


class NamespaceStatus(str, Enum):
    """狀態機 5-1 ～ 5-4 與更新模式處理狀態。"""

    ST_5_1_COMPLETE = "5-1_complete"
    ST_5_1_PATCHED = "5-1_patched"
    ST_5_1_SKIPPED_TRANSLATION = "5-1_partial_skipped_translation"
    ST_5_2_CONVERTED_COMPLETE = "5-2_converted_complete"
    ST_5_2_CONVERTED_PATCHED = "5-2_converted_patched"
    ST_5_2_CONVERTED_SKIPPED_TRANSLATION = "5-2_converted_skipped_translation"
    ST_5_3_TRANSLATED_FROM_EN = "5-3_translated_from_en"
    ST_5_3_SKIPPED_TRANSLATION = "5-3_skipped_translation"
    ST_UPDATE_REUSED = "update_reused_complete"
    ST_UPDATE_PATCHED = "update_reused_patched"
    ST_UPDATE_SKIPPED_TRANSLATION = "update_reused_skipped_translation"
    ST_5_4_SKIPPED = "5-4_skipped"


@dataclass(frozen=True)
class PendingEntry:
    """單一待翻譯本地化條目。"""

    key: str
    source_text: str
    reason: str


@dataclass
class NamespaceResult:
    """單一 Namespace 的處理結果摘要。"""

    jar_path: Path
    namespace: str
    status: NamespaceStatus
    output_path: Path | None = None
    missing_count: int = 0
    invalid_count: int = 0
    untranslated_count: int = 0
    patched_count: int = 0
    format_warning_count: int = 0
    reason: str | None = None


@dataclass
class NamespacePlan:
    """階段一產出的單一 Namespace 處理計畫與暫存待翻譯資料。"""

    jar_path: Path
    namespace: str
    source_lang: str
    target_status: NamespaceStatus
    skipped_status: NamespaceStatus
    base_data: dict[str, Any]
    pending_entries: list[PendingEntry] = field(default_factory=list)
    missing_count: int = 0
    invalid_count: int = 0
    untranslated_count: int = 0
    format_warning_count: int = 0
    write_base_on_skip: bool = True
    output_path: Path | None = None


@dataclass(frozen=True)
class PendingTranslationStats:
    """待翻譯條目統計數據（供 UI 顯示與用量預估）。"""

    namespace_count: int
    total_entries: int
    unique_entries: int
    duplicate_entries_saved: int
    total_words: int
    unique_words: int
    total_chars: int
    unique_chars: int

    def estimate_batches(
        self,
        *,
        max_items: int = 40,
        max_chars: int = 3000,
        deduplicate: bool = True,
        plans: list[NamespacePlan] | None = None,
    ) -> int:
        """依據「按模組分開送出」原則預估送往 Gemini API 的批次數量。"""
        if plans is None:
            item_count = self.unique_entries if deduplicate else self.total_entries
            char_count = self.unique_chars if deduplicate else self.total_chars
            if item_count == 0:
                return 0
            by_items = (item_count + max_items - 1) // max_items
            by_chars = (char_count + max_chars - 1) // max_chars
            return max(by_items, by_chars)

        total_batches = 0
        for plan in plans:
            if not plan.pending_entries:
                continue
            if deduplicate:
                entries_map: dict[str, str] = {}
                seen: set[str] = set()
                for entry in plan.pending_entries:
                    if entry.source_text not in seen:
                        seen.add(entry.source_text)
                        entries_map[entry.key] = entry.source_text
            else:
                entries_map = {entry.key: entry.source_text for entry in plan.pending_entries}
            total_batches += len(
                split_smart_batches(entries_map, max_items=max_items, max_chars=max_chars)
            )
        return total_batches


def compute_pending_stats(plans: list[NamespacePlan]) -> PendingTranslationStats:
    """統計所有待翻譯條目（以模組內去重計入預計送出量）。"""
    namespace_count = 0
    total_entries = 0
    total_words = 0
    total_chars = 0
    unique_entries = 0
    unique_words = 0
    unique_chars = 0

    for plan in plans:
        if not plan.pending_entries:
            continue
        namespace_count += 1
        seen_in_mod: set[str] = set()
        for entry in plan.pending_entries:
            total_entries += 1
            words = count_words(entry.source_text)
            chars = len(entry.source_text)
            total_words += words
            total_chars += chars
            if entry.source_text not in seen_in_mod:
                seen_in_mod.add(entry.source_text)
                unique_entries += 1
                unique_words += words
                unique_chars += chars

    return PendingTranslationStats(
        namespace_count=namespace_count,
        total_entries=total_entries,
        unique_entries=unique_entries,
        duplicate_entries_saved=total_entries - unique_entries,
        total_words=total_words,
        unique_words=unique_words,
        total_chars=total_chars,
        unique_chars=unique_chars,
    )


@dataclass
class PreparedBuild:
    """階段一（掃描與簡繁轉換）完成後暫存於記憶體的建置狀態。"""

    mods_dir: Path
    output_dir: Path
    pack_format: int
    pack_mcmeta_path: Path
    build_log_path: Path
    conversion_log_path: Path
    translation_log_path: Path
    update_mode: bool = False
    total_jars: int = 0
    processed_jars: int = 0
    skipped_jars: int = 0
    completed_results: list[NamespaceResult] = field(default_factory=list)
    pending_plans: list[NamespacePlan] = field(default_factory=list)
    converted_namespaces: int = 0
    converted_entries: int = 0
    custom_rule_replacements: int = 0
    reused_existing_namespaces: int = 0
    reused_existing_entries: int = 0
    supplemented_from_jar_entries: int = 0
    elapsed_seconds: float = 0.0

    @property
    def stats(self) -> PendingTranslationStats:
        """即時計算目前暫存之待翻譯統計數據。"""
        return compute_pending_stats(self.pending_plans)

    @property
    def has_pending_translations(self) -> bool:
        """是否存在任何需要送出翻譯的條目。"""
        return any(plan.pending_entries for plan in self.pending_plans)


@dataclass
class PipelineSummary:
    """整批建置管線的執行摘要。"""

    mods_dir: Path
    output_dir: Path
    pack_format: int
    pack_mcmeta_path: Path
    build_log_path: Path
    conversion_log_path: Path | None = None
    translation_log_path: Path | None = None
    untranslated_list_path: Path | None = None
    total_jars: int = 0
    processed_jars: int = 0
    skipped_jars: int = 0
    results: list[NamespaceResult] = field(default_factory=list)
    elapsed_seconds: float = 0.0
    update_mode: bool = False
    reused_existing_entries: int = 0
    translation_skipped: bool = False
    translation_cancelled: bool = False
    api_prompt_tokens: int = 0
    api_candidates_tokens: int = 0
    api_total_tokens: int = 0

    def status_counts(self) -> dict[str, int]:
        """統計各狀態出現次數。"""
        counts: dict[str, int] = {}
        for item in self.results:
            key = item.status.value
            counts[key] = counts.get(key, 0) + 1
        return dict(sorted(counts.items()))

    @property
    def total_patched_entries(self) -> int:
        """本次建置透過翻譯介面補齊／翻譯的條目總數。"""
        return sum(item.patched_count for item in self.results)

    @property
    def total_format_warnings(self) -> int:
        """本次建置偵測到的格式碼不一致警告總數。"""
        return sum(item.format_warning_count for item in self.results)


ProgressCallback = Callable[[int, int, str], None]
LogCallback = Callable[[str], None]


def _classify_entry_reason(key: str, report: IntegrityReport) -> str:
    if key in report.missing_keys:
        return "missing"
    if key in report.invalid_value_keys:
        return f"invalid:{report.invalid_value_keys[key]}"
    if key in report.untranslated_keys:
        return "untranslated"
    return "missing"


class TranslationPipeline:
    """Minecraft 模組繁體中文資源包兩階段建置主控管線。"""

    def __init__(
        self,
        *,
        translator: TranslatorProtocol | None = None,
        converter: ChineseConverter | None = None,
        ignore_terms: frozenset[str] | set[str] | list[str] | None = None,
        custom_conversion_rules: Mapping[str, str] | None = None,
        check_untranslated: bool = True,
        check_format_tokens: bool = True,
    ) -> None:
        self.translator: TranslatorProtocol = (
            translator if translator is not None else MarkerStubTranslator()
        )
        # 延遲初始化 OpenCC：僅在真正遇到 5-2 分支時才載入，避免無需求時失敗
        self._converter: ChineseConverter | None = converter
        self.ignore_terms = set(ignore_terms) if ignore_terms is not None else None
        self.custom_conversion_rules: dict[str, str] = (
            {str(k): str(v) for k, v in custom_conversion_rules.items() if k}
            if custom_conversion_rules
            else {}
        )
        self._custom_rules_pattern = build_custom_rules_pattern(self.custom_conversion_rules)
        self.check_untranslated = check_untranslated
        self.check_format_tokens = check_format_tokens

    def _get_converter(self) -> ChineseConverter:
        if self._converter is None:
            self._converter = OpenCCConverter("s2twp")
        return self._converter

    def _apply_custom_rules_to_dict(self, data: dict[str, Any]) -> tuple[dict[str, Any], int]:
        """對字典字串值套用自訂簡繁替換規則（保留格式碼），回傳 `(新字典, 總替換次數)`。"""
        if not self.custom_conversion_rules:
            return data, 0
        updated: dict[str, Any] = {}
        total_replacements = 0
        for key, value in data.items():
            if isinstance(value, str):
                new_value, count = apply_custom_conversion_rules(
                    value, self.custom_conversion_rules, self._custom_rules_pattern
                )
                updated[key] = new_value
                total_replacements += count
            else:
                updated[key] = value
        return updated, total_replacements

    def _load_existing_output_lang(
        self,
        output_dir: Path,
        namespace: str,
        build_logger: BuildLogger,
    ) -> dict[str, Any] | None:
        """在更新模式下讀取輸出資料夾中既有的 `zh_tw.json`。"""
        try:
            existing_path = resolve_safe_output_path(
                output_dir, "assets", namespace, "lang", "zh_tw.json"
            )
        except ValueError:
            return None

        if not existing_path.is_file():
            return None

        try:
            raw_text = existing_path.read_text(encoding="utf-8-sig")
            parsed = json.loads(raw_text)
            if not isinstance(parsed, dict):
                build_logger.warning(
                    f"[更新模式] 既有語言檔根節點非 JSON 物件，將忽略並重新處理：{existing_path}"
                )
                return None
            return {str(k): v for k, v in parsed.items()}
        except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
            build_logger.warning(
                f"[更新模式] 無法讀取既有語言檔（{existing_path.name}），將改用模組來源：{exc}"
            )
            return None

    def _is_usable_existing_translation(self, en_value: Any, zh_value: Any) -> bool:
        """判斷既有譯文條目是否有效（非空值、非未翻譯之英文原句）。"""
        if detect_invalid_value(zh_value) is not None:
            return False
        if isinstance(en_value, str) and detect_invalid_value(en_value) is None:
            if self.check_untranslated and zh_value == en_value:
                return should_ignore_identical_to_english(en_value, ignore_terms=self.ignore_terms)
        return True

    def scan_and_prepare(
        self,
        mods_dir: Path,
        output_dir: Path,
        pack_format: int,
        *,
        description: str = DEFAULT_PACK_DESCRIPTION,
        update_mode: bool = False,
        progress_callback: ProgressCallback | None = None,
        build_log_callback: LogCallback | None = None,
        conversion_log_callback: LogCallback | None = None,
    ) -> PreparedBuild:
        """階段一：唯讀掃描 `.jar`、執行 5-2 簡繁轉換並暫存所有待翻譯項目。

        若啟用 `update_mode=True`，會優先比對並沿用 `output_dir` 中既有的 `zh_tw.json` 譯文，
        以大幅減少後續翻譯需求。
        """
        start_time = time.perf_counter()
        mods_path = Path(mods_dir)
        out_path = Path(output_dir)
        out_path.mkdir(parents=True, exist_ok=True)

        mcmeta_path = write_pack_mcmeta(out_path, pack_format, description=description)

        with (
            BuildLogger(
                out_path,
                filename=BUILD_LOG_FILENAME,
                on_log=build_log_callback,
                append=False,
            ) as build_logger,
            BuildLogger(
                out_path,
                filename=CONVERSION_LOG_FILENAME,
                on_log=conversion_log_callback,
                append=False,
            ) as conversion_logger,
        ):
            prepared = PreparedBuild(
                mods_dir=mods_path,
                output_dir=out_path,
                pack_format=pack_format,
                pack_mcmeta_path=mcmeta_path,
                build_log_path=build_logger.log_path,
                conversion_log_path=conversion_logger.log_path,
                translation_log_path=out_path / TRANSLATION_LOG_FILENAME,
                update_mode=update_mode,
            )

            mode_label = "更新模式（比對既有輸出檔）" if update_mode else "全新建置"
            build_logger.info(
                f"開始階段一（掃描與準備）| 模式={mode_label} | "
                f"mods_dir={mods_path} | output_dir={out_path}"
            )
            if self.ignore_terms:
                build_logger.info(f"已載入自訂免翻詞彙：{len(self.ignore_terms)} 筆")
            build_logger.info(f"已產生 pack.mcmeta（pack_format={pack_format}）")
            conversion_logger.info(
                "繁簡轉換紀錄啟動（記錄 5-2 zh_cn -> zh_tw 轉換與自訂規則套用）| "
                f"自訂規則數={len(self.custom_conversion_rules)}"
            )

            if self._converter is None and not is_opencc_available():
                warning_msg = (
                    "偵測到尚未安裝 opencc-python-reimplemented；"
                    "若遇到僅有 zh_cn.json 的模組（5-2）將無法轉換。"
                )
                build_logger.warning(warning_msg)
                conversion_logger.warning(warning_msg)

            jar_files = scan_mods_directory(mods_path)
            prepared.total_jars = len(jar_files)
            build_logger.info(f"共發現 {len(jar_files)} 個 .jar 檔案。")

            if progress_callback is not None:
                progress_callback(0, max(len(jar_files), 1), f"共發現 {len(jar_files)} 個 .jar 檔案")

            for index, jar_path in enumerate(jar_files, start=1):
                build_logger.info(f"[{index}/{len(jar_files)}] 掃描模組：{jar_path.name}")
                scan_result = scan_jar(jar_path)

                if scan_result.rejected_paths:
                    build_logger.warning(
                        f"已拒絕疑似不安全的封存檔路徑（{jar_path.name}）：{scan_result.rejected_paths}"
                    )

                if scan_result.error is not None:
                    prepared.skipped_jars += 1
                    build_logger.error(
                        f"[5-4] 跳過損壞或無法讀取的 .jar：{jar_path.name} | {scan_result.error}\n"
                        f"{(scan_result.traceback_text or '').rstrip()}"
                    )
                    prepared.completed_results.append(
                        NamespaceResult(
                            jar_path=jar_path,
                            namespace="<jar_error>",
                            status=NamespaceStatus.ST_5_4_SKIPPED,
                            reason=scan_result.error,
                        )
                    )
                    if progress_callback is not None:
                        progress_callback(index, len(jar_files), f"已跳過損壞模組：{jar_path.name}")
                    continue

                if not scan_result.namespaces:
                    prepared.skipped_jars += 1
                    reason = "找不到符合 assets/<namespace>/lang/(en_us|zh_cn|zh_tw).json 的語言檔"
                    build_logger.warning(f"[5-4] 跳過模組：{jar_path.name} | {reason}")
                    prepared.completed_results.append(
                        NamespaceResult(
                            jar_path=jar_path,
                            namespace="<no_lang>",
                            status=NamespaceStatus.ST_5_4_SKIPPED,
                            reason=reason,
                        )
                    )
                    if progress_callback is not None:
                        progress_callback(index, len(jar_files), f"無語言檔：{jar_path.name}")
                    continue

                prepared.processed_jars += 1
                for ns_entry in scan_result.namespaces:
                    self._prepare_namespace(
                        ns_entry=ns_entry,
                        prepared=prepared,
                        build_logger=build_logger,
                        conversion_logger=conversion_logger,
                    )

                if progress_callback is not None:
                    progress_callback(index, len(jar_files), f"已掃描：{jar_path.name}")

            prepared.elapsed_seconds = time.perf_counter() - start_time
            stats = prepared.stats
            conversion_logger.info(
                f"繁簡轉換階段結束 | 轉換命名空間數={prepared.converted_namespaces} | "
                f"實際文字變動條目數={prepared.converted_entries} | "
                f"自訂規則替換次數={prepared.custom_rule_replacements}"
            )
            update_note = (
                f"沿用既有輸出命名空間={prepared.reused_existing_namespaces}, "
                f"沿用既有條目={prepared.reused_existing_entries}, "
                f"由模組補回={prepared.supplemented_from_jar_entries}, "
                if update_mode
                else ""
            )
            build_logger.info(
                "階段一完成（等待使用者決定翻譯方式）| "
                f"總模組={prepared.total_jars}, 已處理={prepared.processed_jars}, 跳過={prepared.skipped_jars}, "
                f"{update_note}"
                f"已完成命名空間={len(prepared.completed_results)}, 待翻譯命名空間={stats.namespace_count}, "
                f"待翻譯條目={stats.total_entries}（模組內去重後={stats.unique_entries}）, "
                f"英文單詞數={stats.total_words}（去重後={stats.unique_words}）, "
                f"字元數={stats.total_chars}（去重後={stats.unique_chars}）, "
                f"耗時={prepared.elapsed_seconds:.2f}s"
            )
            if progress_callback is not None and not jar_files:
                progress_callback(1, 1, "找不到任何 .jar 檔案")

            return prepared

    def run_translation(
        self,
        prepared: PreparedBuild,
        translator: TranslatorProtocol | None = None,
        *,
        deduplicate: bool = True,
        progress_callback: ProgressCallback | None = None,
        build_log_callback: LogCallback | None = None,
        translation_log_callback: LogCallback | None = None,
    ) -> PipelineSummary:
        """階段二（翻譯模式）：將暫存的待翻譯條目交由翻譯器處理並寫出所有 `zh_tw.json`。"""
        start_time = time.perf_counter()
        active_translator = translator if translator is not None else self.translator
        stats = prepared.stats

        with (
            BuildLogger(
                prepared.output_dir,
                filename=BUILD_LOG_FILENAME,
                on_log=build_log_callback,
                append=True,
            ) as build_logger,
            BuildLogger(
                prepared.output_dir,
                filename=TRANSLATION_LOG_FILENAME,
                on_log=translation_log_callback,
                append=False,
            ) as translation_logger,
        ):
            translation_logger.info(
                f"翻譯作業啟動（按模組分開送出）| translator={type(active_translator).__name__} | "
                f"模組內去重={'開啟' if deduplicate else '關閉'} | "
                f"待翻譯命名空間={stats.namespace_count} | "
                f"總條目={stats.total_entries} | 去重後條目={stats.unique_entries}（節省 {stats.duplicate_entries_saved} 筆）| "
                f"單詞數={stats.unique_words if deduplicate else stats.total_words} | "
                f"字元數={stats.unique_chars if deduplicate else stats.total_chars}"
            )
            build_logger.info(
                f"開始階段二（按模組翻譯補齊）| translator={type(active_translator).__name__} | "
                f"模組內去重={'開啟' if deduplicate else '關閉'}"
            )

            # 若為 GeminiTranslator 且未自行綁定 log_callback，暫時將其紀錄導向 translation.log
            previous_gemini_log = None
            previous_gemini_progress = None
            if isinstance(active_translator, GeminiTranslator):
                if active_translator._log_callback is None:  # noqa: SLF001
                    previous_gemini_log = active_translator._log_callback  # noqa: SLF001
                    active_translator._log_callback = (  # noqa: SLF001
                        lambda level, msg: self._route_level_log(translation_logger, level, msg)
                    )
                if active_translator._progress_callback is None and progress_callback is not None:  # noqa: SLF001
                    previous_gemini_progress = active_translator._progress_callback  # noqa: SLF001
                    active_translator._progress_callback = progress_callback  # noqa: SLF001

            all_results: list[NamespaceResult] = list(prepared.completed_results)
            try:
                all_results.extend(
                    self._translate_plans_per_namespace(
                        prepared=prepared,
                        translator=active_translator,
                        translation_logger=translation_logger,
                        deduplicate_within_mod=deduplicate,
                        progress_callback=progress_callback,
                    )
                )
            finally:
                if isinstance(active_translator, GeminiTranslator):
                    if previous_gemini_log is None and active_translator._log_callback is not None:  # noqa: SLF001
                        active_translator._log_callback = None  # noqa: SLF001
                    if previous_gemini_progress is None and progress_callback is not None:
                        active_translator._progress_callback = None  # noqa: SLF001

            prompt_tokens = 0
            candidates_tokens = 0
            total_tokens = 0
            was_cancelled = False
            if isinstance(active_translator, GeminiTranslator):
                prompt_tokens = active_translator.total_usage.prompt_tokens
                candidates_tokens = active_translator.total_usage.candidates_tokens
                total_tokens = active_translator.total_usage.total_tokens
                was_cancelled = active_translator.was_cancelled

            elapsed = time.perf_counter() - start_time
            summary = PipelineSummary(
                mods_dir=prepared.mods_dir,
                output_dir=prepared.output_dir,
                pack_format=prepared.pack_format,
                pack_mcmeta_path=prepared.pack_mcmeta_path,
                build_log_path=prepared.build_log_path,
                conversion_log_path=prepared.conversion_log_path,
                translation_log_path=translation_logger.log_path,
                total_jars=prepared.total_jars,
                processed_jars=prepared.processed_jars,
                skipped_jars=prepared.skipped_jars,
                results=all_results,
                elapsed_seconds=prepared.elapsed_seconds + elapsed,
                update_mode=prepared.update_mode,
                reused_existing_entries=prepared.reused_existing_entries,
                translation_cancelled=was_cancelled,
                api_prompt_tokens=prompt_tokens,
                api_candidates_tokens=candidates_tokens,
                api_total_tokens=total_tokens,
            )

            translation_logger.info(
                f"翻譯階段結束 | 補齊/翻譯條目={summary.total_patched_entries} | "
                f"格式警告={summary.total_format_warnings} | 耗時={elapsed:.2f}s"
            )
            build_logger.info(
                "建置完成 | "
                f"總模組={summary.total_jars}, 已處理={summary.processed_jars}, 跳過={summary.skipped_jars}, "
                f"補齊/翻譯條目={summary.total_patched_entries}, 格式警告={summary.total_format_warnings}, "
                f"狀態統計={summary.status_counts()}, 耗時={summary.elapsed_seconds:.2f}s"
            )
            return summary

    def export_untranslated(
        self,
        prepared: PreparedBuild,
        *,
        filename: str = DEFAULT_UNTRANSLATED_FILENAME,
        build_log_callback: LogCallback | None = None,
        translation_log_callback: LogCallback | None = None,
    ) -> PipelineSummary:
        """階段二（跳過翻譯模式）：寫出已有／已轉換語言檔，並匯出未翻譯清單 JSON。"""
        start_time = time.perf_counter()
        stats = prepared.stats

        with (
            BuildLogger(
                prepared.output_dir,
                filename=BUILD_LOG_FILENAME,
                on_log=build_log_callback,
                append=True,
            ) as build_logger,
            BuildLogger(
                prepared.output_dir,
                filename=TRANSLATION_LOG_FILENAME,
                on_log=translation_log_callback,
                append=False,
            ) as translation_logger,
        ):
            translation_logger.info(
                "使用者選擇跳過雲端／自動翻譯；將輸出未翻譯條目清單供後續手動處理。"
            )
            build_logger.info("開始階段二（跳過翻譯，輸出部分資源包與未翻譯清單）")

            all_results: list[NamespaceResult] = list(prepared.completed_results)
            entries_by_namespace: dict[str, list[dict[str, Any]]] = {}
            global_id = 0

            for plan in prepared.pending_plans:
                out_file: Path | None = None
                if plan.write_base_on_skip:
                    out_file = write_lang_file(prepared.output_dir, plan.namespace, plan.base_data)
                    translation_logger.info(
                        f"[跳過翻譯] {plan.jar_path.name} ({plan.namespace}) "
                        f"已輸出既有／繁簡轉換之 zh_tw.json；保留 {len(plan.pending_entries)} 筆待翻譯條目。"
                    )
                else:
                    translation_logger.info(
                        f"[跳過翻譯] {plan.jar_path.name} ({plan.namespace}) "
                        f"僅有英文原檔，未產生全英文 zh_tw.json；"
                        f"已將 {len(plan.pending_entries)} 筆待翻譯條目加入清單。"
                    )

                ns_items = entries_by_namespace.setdefault(plan.namespace, [])
                for entry in plan.pending_entries:
                    ns_items.append(
                        {
                            "id": global_id,
                            "jar_name": plan.jar_path.name,
                            "key": entry.key,
                            "source_text": entry.source_text,
                            "reason": entry.reason,
                            "translation": "",
                        }
                    )
                    global_id += 1

                all_results.append(
                    NamespaceResult(
                        jar_path=plan.jar_path,
                        namespace=plan.namespace,
                        status=plan.skipped_status,
                        output_path=out_file,
                        missing_count=plan.missing_count,
                        invalid_count=plan.invalid_count,
                        untranslated_count=plan.untranslated_count,
                        patched_count=0,
                        format_warning_count=plan.format_warning_count,
                        reason="使用者跳過翻譯，已匯出至未翻譯清單",
                    )
                )

            payload: dict[str, Any] = {
                "generated_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
                "pack_format": prepared.pack_format,
                "total_namespaces": stats.namespace_count,
                "total_entries": stats.total_entries,
                "unique_texts": stats.unique_entries,
                "duplicate_entries_saved": stats.duplicate_entries_saved,
                "total_words": stats.total_words,
                "unique_words": stats.unique_words,
                "total_chars": stats.total_chars,
                "unique_chars": stats.unique_chars,
                "entries_by_namespace": entries_by_namespace,
            }
            untranslated_path = write_untranslated_list(
                prepared.output_dir, payload, filename=filename
            )

            elapsed = time.perf_counter() - start_time
            summary = PipelineSummary(
                mods_dir=prepared.mods_dir,
                output_dir=prepared.output_dir,
                pack_format=prepared.pack_format,
                pack_mcmeta_path=prepared.pack_mcmeta_path,
                build_log_path=prepared.build_log_path,
                conversion_log_path=prepared.conversion_log_path,
                translation_log_path=translation_logger.log_path,
                untranslated_list_path=untranslated_path,
                total_jars=prepared.total_jars,
                processed_jars=prepared.processed_jars,
                skipped_jars=prepared.skipped_jars,
                results=all_results,
                elapsed_seconds=prepared.elapsed_seconds + elapsed,
                update_mode=prepared.update_mode,
                reused_existing_entries=prepared.reused_existing_entries,
                translation_skipped=True,
            )

            translation_logger.info(
                f"已匯出未翻譯清單：{untranslated_path} | "
                f"待翻譯條目={stats.total_entries}（去重後={stats.unique_entries}）, "
                f"英文單詞數={stats.total_words}, 字元數={stats.total_chars}"
            )
            build_logger.info(
                "建置完成（已跳過翻譯）| "
                f"總模組={summary.total_jars}, 已處理={summary.processed_jars}, 跳過={summary.skipped_jars}, "
                f"未翻譯清單={untranslated_path.name}, "
                f"狀態統計={summary.status_counts()}, 耗時={summary.elapsed_seconds:.2f}s"
            )
            return summary

    def run(
        self,
        mods_dir: Path,
        output_dir: Path,
        pack_format: int,
        *,
        description: str = DEFAULT_PACK_DESCRIPTION,
        deduplicate: bool = False,
        progress_callback: ProgressCallback | None = None,
        log_callback: LogCallback | None = None,
    ) -> PipelineSummary:
        """向下相容的單次執行包裝函式：連續執行階段一掃描與階段二翻譯。"""
        prepared = self.scan_and_prepare(
            mods_dir=mods_dir,
            output_dir=output_dir,
            pack_format=pack_format,
            description=description,
            progress_callback=progress_callback,
            build_log_callback=log_callback,
            conversion_log_callback=log_callback,
        )
        return self.run_translation(
            prepared=prepared,
            translator=self.translator,
            deduplicate=deduplicate,
            progress_callback=progress_callback,
            build_log_callback=log_callback,
            translation_log_callback=log_callback,
        )

    def _prepare_namespace(
        self,
        *,
        ns_entry: NamespaceLangFiles,
        prepared: PreparedBuild,
        build_logger: BuildLogger,
        conversion_logger: BuildLogger,
    ) -> None:
        """依據 5-1 ～ 5-4 狀態機準備單一 `<namespace>`（不執行翻譯呼叫）。"""
        jar_name = ns_entry.jar_path.name
        namespace = ns_entry.namespace

        try:
            en_data: dict[str, Any] | None = None
            if ns_entry.has_lang("en_us"):
                en_data = read_lang_json(ns_entry.jar_path, ns_entry.lang_entries["en_us"])

            # 更新模式：優先讀取輸出資料夾既有 zh_tw.json，並嘗試先以模組內中文檔補缺
            if prepared.update_mode:
                existing_out = self._load_existing_output_lang(
                    prepared.output_dir, namespace, build_logger
                )
                if existing_out is not None:
                    self._prepare_update_mode_namespace(
                        ns_entry=ns_entry,
                        existing_out_data=existing_out,
                        en_data=en_data,
                        prepared=prepared,
                        build_logger=build_logger,
                        conversion_logger=conversion_logger,
                    )
                    return

            # 5-1：已有 zh_tw.json
            if ns_entry.has_lang("zh_tw"):
                zh_tw_data = read_lang_json(ns_entry.jar_path, ns_entry.lang_entries["zh_tw"])
                self._prepare_existing_zh_tw(
                    ns_entry=ns_entry,
                    zh_tw_data=zh_tw_data,
                    en_data=en_data,
                    prepared=prepared,
                    build_logger=build_logger,
                )
                return

            # 5-2：無 zh_tw.json，但有 zh_cn.json
            if ns_entry.has_lang("zh_cn"):
                zh_cn_data = read_lang_json(ns_entry.jar_path, ns_entry.lang_entries["zh_cn"])
                self._prepare_zh_cn_fallback(
                    ns_entry=ns_entry,
                    zh_cn_data=zh_cn_data,
                    en_data=en_data,
                    prepared=prepared,
                    build_logger=build_logger,
                    conversion_logger=conversion_logger,
                )
                return

            # 5-3：無中文檔，但有 en_us.json
            if en_data is not None:
                self._prepare_en_only(
                    ns_entry=ns_entry,
                    en_data=en_data,
                    prepared=prepared,
                    build_logger=build_logger,
                )
                return

            # 5-4：三者皆無
            reason = "未包含 zh_tw.json、zh_cn.json 或 en_us.json"
            build_logger.warning(f"[5-4] 跳過 {jar_name} ({namespace}) | {reason}")
            prepared.completed_results.append(
                NamespaceResult(
                    jar_path=ns_entry.jar_path,
                    namespace=namespace,
                    status=NamespaceStatus.ST_5_4_SKIPPED,
                    reason=reason,
                )
            )

        except Exception as exc:  # noqa: BLE001 — 5-4 要求單一模組例外不得中斷整批流程
            reason = f"{type(exc).__name__}: {exc}"
            build_logger.exception(
                f"[5-4] 處理 {jar_name} ({namespace}) 發生例外，已跳過：{reason}", exc
            )
            if isinstance(exc, OpenCCNotAvailableError):
                conversion_logger.error(f"[5-2] {jar_name} ({namespace}) 轉換失敗：{reason}")
            prepared.completed_results.append(
                NamespaceResult(
                    jar_path=ns_entry.jar_path,
                    namespace=namespace,
                    status=NamespaceStatus.ST_5_4_SKIPPED,
                    reason=reason,
                )
            )

    def _prepare_existing_zh_tw(
        self,
        *,
        ns_entry: NamespaceLangFiles,
        zh_tw_data: dict[str, Any],
        en_data: dict[str, Any] | None,
        prepared: PreparedBuild,
        build_logger: BuildLogger,
    ) -> None:
        namespace = ns_entry.namespace
        jar_name = ns_entry.jar_path.name

        if en_data is None:
            invalid_count = sum(
                1 for value in zh_tw_data.values() if detect_invalid_value(value) is not None
            )
            out_file = write_lang_file(prepared.output_dir, namespace, zh_tw_data)
            if invalid_count:
                build_logger.warning(
                    f"[5-1] {jar_name} ({namespace}) 無 en_us.json 可比對；已輸出副本，"
                    f"偵測到 {invalid_count} 筆無效值。"
                )
            else:
                build_logger.info(
                    f"[5-1] {jar_name} ({namespace}) 無 en_us.json 可比對，已直接輸出 zh_tw.json 副本。"
                )
            prepared.completed_results.append(
                NamespaceResult(
                    jar_path=ns_entry.jar_path,
                    namespace=namespace,
                    status=NamespaceStatus.ST_5_1_COMPLETE,
                    output_path=out_file,
                    invalid_count=invalid_count,
                    reason="無 en_us.json 基準檔，直接輸出副本",
                )
            )
            return

        report = check_translation_integrity(
            en_data,
            zh_tw_data,
            check_untranslated=self.check_untranslated,
            check_format_tokens=self.check_format_tokens,
            ignore_terms=self.ignore_terms,
        )
        self._log_report_warnings(jar_name, namespace, report, build_logger)

        if report.is_complete:
            out_file = write_lang_file(prepared.output_dir, namespace, zh_tw_data)
            build_logger.info(f"[5-1] {jar_name} ({namespace}) zh_tw.json 完整，已輸出副本。")
            prepared.completed_results.append(
                NamespaceResult(
                    jar_path=ns_entry.jar_path,
                    namespace=namespace,
                    status=NamespaceStatus.ST_5_1_COMPLETE,
                    output_path=out_file,
                    format_warning_count=len(report.format_mismatches),
                )
            )
            return

        merged_zh_tw = dict(zh_tw_data)
        pending = self._collect_pending_entries(
            en_data=en_data,
            report=report,
            namespace=namespace,
            build_logger=build_logger,
            base_data=merged_zh_tw,
        )
        if not pending:
            out_file = write_lang_file(prepared.output_dir, namespace, merged_zh_tw)
            prepared.completed_results.append(
                NamespaceResult(
                    jar_path=ns_entry.jar_path,
                    namespace=namespace,
                    status=NamespaceStatus.ST_5_1_COMPLETE,
                    output_path=out_file,
                    missing_count=len(report.missing_keys),
                    invalid_count=len(report.invalid_value_keys),
                    untranslated_count=len(report.untranslated_keys),
                    format_warning_count=len(report.format_mismatches),
                )
            )
            return

        build_logger.info(
            f"[5-1] {jar_name} ({namespace}) zh_tw.json 不完整："
            f"缺漏={len(report.missing_keys)}, 無效={len(report.invalid_value_keys)}, "
            f"未翻={len(report.untranslated_keys)} → 已暫存 {len(pending)} 筆待翻譯。"
        )
        prepared.pending_plans.append(
            NamespacePlan(
                jar_path=ns_entry.jar_path,
                namespace=namespace,
                source_lang="zh_tw",
                target_status=NamespaceStatus.ST_5_1_PATCHED,
                skipped_status=NamespaceStatus.ST_5_1_SKIPPED_TRANSLATION,
                base_data=merged_zh_tw,
                pending_entries=pending,
                missing_count=len(report.missing_keys),
                invalid_count=len(report.invalid_value_keys),
                untranslated_count=len(report.untranslated_keys),
                format_warning_count=len(report.format_mismatches),
                write_base_on_skip=True,
            )
        )

    def _prepare_update_mode_namespace(
        self,
        *,
        ns_entry: NamespaceLangFiles,
        existing_out_data: dict[str, Any],
        en_data: dict[str, Any] | None,
        prepared: PreparedBuild,
        build_logger: BuildLogger,
        conversion_logger: BuildLogger,
    ) -> None:
        """更新模式：沿用輸出目錄既有 `zh_tw.json`，先以模組內中文補缺，最後僅送出剩餘待翻項目。"""
        namespace = ns_entry.namespace
        jar_name = ns_entry.jar_path.name
        prepared.reused_existing_namespaces += 1

        if en_data is None:
            reused_valid = sum(
                1 for value in existing_out_data.values() if detect_invalid_value(value) is None
            )
            prepared.reused_existing_entries += reused_valid
            out_file = write_lang_file(prepared.output_dir, namespace, existing_out_data)
            build_logger.info(
                f"[更新模式] {jar_name} ({namespace}) 無 en_us.json 基準檔，直接沿用既有 zh_tw.json（有效 {reused_valid} 筆）。"
            )
            prepared.completed_results.append(
                NamespaceResult(
                    jar_path=ns_entry.jar_path,
                    namespace=namespace,
                    status=NamespaceStatus.ST_UPDATE_REUSED,
                    output_path=out_file,
                    reason="更新模式沿用既有 zh_tw.json（無 en_us.json）",
                )
            )
            return

        # 統計既有輸出中已有效且可用的條目數
        merged_data = dict(existing_out_data)
        reused_count = sum(
            1
            for key, en_val in en_data.items()
            if key in merged_data and self._is_usable_existing_translation(en_val, merged_data[key])
        )

        # 檢查既有輸出仍缺哪些鍵；若 .jar 內有 zh_tw.json 或 zh_cn.json，先用來補缺以減少 API 用量
        supplemented_count = 0
        jar_candidate_data: dict[str, Any] | None = None
        jar_candidate_source = ""

        initial_report = check_translation_integrity(
            en_data,
            merged_data,
            check_untranslated=self.check_untranslated,
            check_format_tokens=self.check_format_tokens,
            ignore_terms=self.ignore_terms,
        )
        if not initial_report.is_complete:
            if ns_entry.has_lang("zh_tw"):
                jar_candidate_data = read_lang_json(ns_entry.jar_path, ns_entry.lang_entries["zh_tw"])
                jar_candidate_source = "jar:zh_tw"
            elif ns_entry.has_lang("zh_cn"):
                raw_cn = read_lang_json(ns_entry.jar_path, ns_entry.lang_entries["zh_cn"])
                jar_candidate_data = self._convert_zh_cn_dict(
                    jar_name=jar_name,
                    namespace=namespace,
                    zh_cn_data=raw_cn,
                    prepared=prepared,
                    conversion_logger=conversion_logger,
                )
                jar_candidate_source = "jar:zh_cn(s2twp)"

            if jar_candidate_data is not None:
                for key in initial_report.keys_needing_translation:
                    if key in jar_candidate_data and self._is_usable_existing_translation(
                        en_data.get(key), jar_candidate_data[key]
                    ):
                        merged_data[key] = jar_candidate_data[key]
                        supplemented_count += 1

        prepared.reused_existing_entries += reused_count
        prepared.supplemented_from_jar_entries += supplemented_count

        report = check_translation_integrity(
            en_data,
            merged_data,
            check_untranslated=self.check_untranslated,
            check_format_tokens=self.check_format_tokens,
            ignore_terms=self.ignore_terms,
        )
        self._log_report_warnings(jar_name, namespace, report, build_logger)

        if report.is_complete:
            out_file = write_lang_file(prepared.output_dir, namespace, merged_data)
            build_logger.info(
                f"[更新模式] {jar_name} ({namespace}) 已完整，無須呼叫 API | "
                f"沿用既有={reused_count}, 模組補回={supplemented_count}"
                f"{f'（來源 {jar_candidate_source}）' if supplemented_count else ''}"
            )
            prepared.completed_results.append(
                NamespaceResult(
                    jar_path=ns_entry.jar_path,
                    namespace=namespace,
                    status=NamespaceStatus.ST_UPDATE_REUSED,
                    output_path=out_file,
                    format_warning_count=len(report.format_mismatches),
                )
            )
            return

        pending = self._collect_pending_entries(
            en_data=en_data,
            report=report,
            namespace=namespace,
            build_logger=build_logger,
            base_data=merged_data,
        )
        if not pending:
            out_file = write_lang_file(prepared.output_dir, namespace, merged_data)
            prepared.completed_results.append(
                NamespaceResult(
                    jar_path=ns_entry.jar_path,
                    namespace=namespace,
                    status=NamespaceStatus.ST_UPDATE_REUSED,
                    output_path=out_file,
                    missing_count=len(report.missing_keys),
                    invalid_count=len(report.invalid_value_keys),
                    untranslated_count=len(report.untranslated_keys),
                    format_warning_count=len(report.format_mismatches),
                )
            )
            return

        build_logger.info(
            f"[更新模式] {jar_name} ({namespace}) | 沿用既有={reused_count}, "
            f"模組補回={supplemented_count}, 剩餘待翻譯={len(pending)} "
            f"（缺漏={len(report.missing_keys)}, 無效={len(report.invalid_value_keys)}, "
            f"未翻={len(report.untranslated_keys)}）"
        )
        prepared.pending_plans.append(
            NamespacePlan(
                jar_path=ns_entry.jar_path,
                namespace=namespace,
                source_lang="update",
                target_status=NamespaceStatus.ST_UPDATE_PATCHED,
                skipped_status=NamespaceStatus.ST_UPDATE_SKIPPED_TRANSLATION,
                base_data=merged_data,
                pending_entries=pending,
                missing_count=len(report.missing_keys),
                invalid_count=len(report.invalid_value_keys),
                untranslated_count=len(report.untranslated_keys),
                format_warning_count=len(report.format_mismatches),
                write_base_on_skip=True,
            )
        )

    def _convert_zh_cn_dict(
        self,
        *,
        jar_name: str,
        namespace: str,
        zh_cn_data: dict[str, Any],
        prepared: PreparedBuild,
        conversion_logger: BuildLogger,
    ) -> dict[str, Any]:
        """執行 `OpenCC("s2twp")` 與自訂簡繁轉換規則並記錄至 `conversion.log`。"""
        conv_start = time.perf_counter()
        converter = self._get_converter()
        profile = getattr(converter, "profile", "custom")

        converted_data: dict[str, Any] = {}
        string_count = 0
        changed_count = 0
        for key, value in zh_cn_data.items():
            if isinstance(value, str):
                string_count += 1
                converted_value = converter.convert(value)
                converted_data[key] = converted_value
                if converted_value != value:
                    changed_count += 1
            else:
                converted_data[key] = value

        custom_rule_count = 0
        if self.custom_conversion_rules:
            converted_data, custom_rule_count = self._apply_custom_rules_to_dict(converted_data)
            prepared.custom_rule_replacements += custom_rule_count

        conv_elapsed = time.perf_counter() - conv_start
        prepared.converted_namespaces += 1
        prepared.converted_entries += changed_count
        custom_suffix = (
            f", 自訂規則替換={custom_rule_count}" if self.custom_conversion_rules else ""
        )
        conversion_logger.info(
            f"[5-2] {jar_name} ({namespace}) 簡繁轉換完成（profile={profile}）| "
            f"字串總數={string_count}, 實際轉換變動={changed_count}{custom_suffix}, "
            f"耗時={conv_elapsed:.3f}s"
        )
        return converted_data

    def _prepare_zh_cn_fallback(
        self,
        *,
        ns_entry: NamespaceLangFiles,
        zh_cn_data: dict[str, Any],
        en_data: dict[str, Any] | None,
        prepared: PreparedBuild,
        build_logger: BuildLogger,
        conversion_logger: BuildLogger,
    ) -> None:
        namespace = ns_entry.namespace
        jar_name = ns_entry.jar_path.name
        converted_data = self._convert_zh_cn_dict(
            jar_name=jar_name,
            namespace=namespace,
            zh_cn_data=zh_cn_data,
            prepared=prepared,
            conversion_logger=conversion_logger,
        )

        if en_data is None:
            invalid_count = sum(
                1 for value in converted_data.values() if detect_invalid_value(value) is not None
            )
            out_file = write_lang_file(prepared.output_dir, namespace, converted_data)
            build_logger.info(
                f"[5-2] {jar_name} ({namespace}) 已由 zh_cn.json 轉為 zh_tw.json"
                "（無 en_us.json 基準檔，跳過缺漏比對；轉換細節詳見 conversion.log）。"
            )
            prepared.completed_results.append(
                NamespaceResult(
                    jar_path=ns_entry.jar_path,
                    namespace=namespace,
                    status=NamespaceStatus.ST_5_2_CONVERTED_COMPLETE,
                    output_path=out_file,
                    invalid_count=invalid_count,
                    reason="無 en_us.json 基準檔，僅執行簡繁轉換",
                )
            )
            return

        report = check_translation_integrity(
            en_data,
            converted_data,
            check_untranslated=self.check_untranslated,
            check_format_tokens=self.check_format_tokens,
            ignore_terms=self.ignore_terms,
        )
        self._log_report_warnings(jar_name, namespace, report, build_logger)

        if report.is_complete:
            out_file = write_lang_file(prepared.output_dir, namespace, converted_data)
            build_logger.info(
                f"[5-2] {jar_name} ({namespace}) 已由 zh_cn.json 轉為 zh_tw.json 且檢查完整。"
            )
            prepared.completed_results.append(
                NamespaceResult(
                    jar_path=ns_entry.jar_path,
                    namespace=namespace,
                    status=NamespaceStatus.ST_5_2_CONVERTED_COMPLETE,
                    output_path=out_file,
                    format_warning_count=len(report.format_mismatches),
                )
            )
            return

        merged_converted = dict(converted_data)
        pending = self._collect_pending_entries(
            en_data=en_data,
            report=report,
            namespace=namespace,
            build_logger=build_logger,
            base_data=merged_converted,
        )
        if not pending:
            out_file = write_lang_file(prepared.output_dir, namespace, merged_converted)
            prepared.completed_results.append(
                NamespaceResult(
                    jar_path=ns_entry.jar_path,
                    namespace=namespace,
                    status=NamespaceStatus.ST_5_2_CONVERTED_COMPLETE,
                    output_path=out_file,
                    missing_count=len(report.missing_keys),
                    invalid_count=len(report.invalid_value_keys),
                    untranslated_count=len(report.untranslated_keys),
                    format_warning_count=len(report.format_mismatches),
                )
            )
            return

        build_logger.info(
            f"[5-2] {jar_name} ({namespace}) 已轉繁體（詳見 conversion.log），"
            f"缺漏={len(report.missing_keys)}, 無效={len(report.invalid_value_keys)}, "
            f"未翻={len(report.untranslated_keys)} → 已暫存 {len(pending)} 筆待翻譯。"
        )
        prepared.pending_plans.append(
            NamespacePlan(
                jar_path=ns_entry.jar_path,
                namespace=namespace,
                source_lang="zh_cn",
                target_status=NamespaceStatus.ST_5_2_CONVERTED_PATCHED,
                skipped_status=NamespaceStatus.ST_5_2_CONVERTED_SKIPPED_TRANSLATION,
                base_data=merged_converted,
                pending_entries=pending,
                missing_count=len(report.missing_keys),
                invalid_count=len(report.invalid_value_keys),
                untranslated_count=len(report.untranslated_keys),
                format_warning_count=len(report.format_mismatches),
                write_base_on_skip=True,
            )
        )

    def _prepare_en_only(
        self,
        *,
        ns_entry: NamespaceLangFiles,
        en_data: dict[str, Any],
        prepared: PreparedBuild,
        build_logger: BuildLogger,
    ) -> None:
        namespace = ns_entry.namespace
        jar_name = ns_entry.jar_path.name

        pending: list[PendingEntry] = []
        invalid_en_count = 0
        ignored_count = 0
        for key, value in en_data.items():
            if isinstance(value, str) and detect_invalid_value(value) is None:
                if should_ignore_identical_to_english(value, ignore_terms=self.ignore_terms):
                    ignored_count += 1
                    continue
                pending.append(PendingEntry(key=key, source_text=value, reason="en_only"))
            else:
                invalid_en_count += 1

        if invalid_en_count:
            build_logger.warning(
                f"[5-3] {jar_name} ({namespace}) en_us.json 含 {invalid_en_count} 筆無效值，已保留原值。"
            )
        if ignored_count:
            build_logger.info(
                f"[5-3] {jar_name} ({namespace}) 已依免翻規則排除 {ignored_count} 筆條目（直接保留原文）。"
            )

        if not pending:
            out_file = write_lang_file(prepared.output_dir, namespace, en_data)
            prepared.completed_results.append(
                NamespaceResult(
                    jar_path=ns_entry.jar_path,
                    namespace=namespace,
                    status=NamespaceStatus.ST_5_3_TRANSLATED_FROM_EN,
                    output_path=out_file,
                    invalid_count=invalid_en_count,
                )
            )
            return

        build_logger.info(
            f"[5-3] {jar_name} ({namespace}) 無中文檔，已暫存 {len(pending)} 筆英文條目待翻譯。"
        )
        prepared.pending_plans.append(
            NamespacePlan(
                jar_path=ns_entry.jar_path,
                namespace=namespace,
                source_lang="en_us",
                target_status=NamespaceStatus.ST_5_3_TRANSLATED_FROM_EN,
                skipped_status=NamespaceStatus.ST_5_3_SKIPPED_TRANSLATION,
                base_data=dict(en_data),
                pending_entries=pending,
                missing_count=len(pending),
                invalid_count=invalid_en_count,
                write_base_on_skip=False,
            )
        )

    def _collect_pending_entries(
        self,
        *,
        en_data: dict[str, Any],
        report: IntegrityReport,
        namespace: str,
        build_logger: BuildLogger,
        base_data: dict[str, Any] | None = None,
    ) -> list[PendingEntry]:
        pending: list[PendingEntry] = []
        ignored_count = 0
        for key in report.keys_needing_translation:
            en_value = en_data.get(key)
            if isinstance(en_value, str) and detect_invalid_value(en_value) is None:
                if should_ignore_identical_to_english(en_value, ignore_terms=self.ignore_terms):
                    ignored_count += 1
                    if base_data is not None and (
                        key not in base_data or detect_invalid_value(base_data.get(key)) is not None
                    ):
                        base_data[key] = en_value
                    continue
                pending.append(
                    PendingEntry(
                        key=key,
                        source_text=en_value,
                        reason=_classify_entry_reason(key, report),
                    )
                )
            else:
                build_logger.warning(
                    f"略過無效英文基準條目 key={key}（namespace={namespace}）"
                )
        if ignored_count:
            build_logger.info(
                f"已依免翻規則排除 {ignored_count} 筆條目（namespace={namespace}，直接保留原文）。"
            )
        return pending

    def _translate_plans_per_namespace(
        self,
        *,
        prepared: PreparedBuild,
        translator: TranslatorProtocol,
        translation_logger: BuildLogger,
        deduplicate_within_mod: bool = True,
        progress_callback: ProgressCallback | None = None,
    ) -> list[NamespaceResult]:
        """按模組（Namespace）分開送交翻譯，並於需要時執行模組內重複字串去重。"""
        results: list[NamespaceResult] = []
        total_plans = len(prepared.pending_plans)
        aborted_by_cancel = False

        for index, plan in enumerate(prepared.pending_plans, start=1):
            merged = dict(plan.base_data)
            extra_format_warnings = 0

            # 若先前模組已觸發取消，後續模組不再呼叫 API，保留基礎資料
            if aborted_by_cancel or (
                isinstance(translator, GeminiTranslator) and translator.was_cancelled
            ):
                aborted_by_cancel = True
                out_file = (
                    write_lang_file(prepared.output_dir, plan.namespace, merged)
                    if plan.write_base_on_skip
                    else None
                )
                translation_logger.warning(
                    f"[模組 {index}/{total_plans}] {plan.namespace} 因先前已取消，略過 API 呼叫。"
                )
                results.append(
                    NamespaceResult(
                        jar_path=plan.jar_path,
                        namespace=plan.namespace,
                        status=plan.skipped_status,
                        output_path=out_file,
                        missing_count=plan.missing_count,
                        invalid_count=plan.invalid_count,
                        untranslated_count=plan.untranslated_count,
                        patched_count=0,
                        format_warning_count=plan.format_warning_count,
                        reason="使用者已取消翻譯",
                    )
                )
                continue

            context = {
                "jar_name": plan.jar_path.name,
                "namespace": plan.namespace,
                "source_lang": plan.source_lang,
            }

            if deduplicate_within_mod:
                unique_text_to_key: dict[str, str] = {}
                to_translate: dict[str, str] = {}
                for entry in plan.pending_entries:
                    if entry.source_text not in unique_text_to_key:
                        unique_text_to_key[entry.source_text] = entry.key
                        to_translate[entry.key] = entry.source_text
                saved_in_mod = len(plan.pending_entries) - len(to_translate)
                if saved_in_mod > 0:
                    translation_logger.info(
                        f"[模組 {index}/{total_plans}] {plan.namespace} 模組內去重："
                        f"{len(plan.pending_entries)} → {len(to_translate)} 筆（節省 {saved_in_mod} 筆）"
                    )
                translated = translator.translate_entries(to_translate, context=context)
                for entry in plan.pending_entries:
                    rep_key = unique_text_to_key[entry.source_text]
                    translated_text = translated.get(rep_key, entry.source_text)
                    if self.check_format_tokens:
                        validation = validate_format_tokens(entry.source_text, translated_text)
                        if not validation.is_valid:
                            extra_format_warnings += 1
                            translation_logger.warning(
                                f"格式碼警告 {plan.jar_path.name} ({plan.namespace}) key={entry.key} | "
                                f"缺漏={validation.missing_tokens}, 多餘={validation.extra_tokens}"
                            )
                    merged[entry.key] = translated_text
            else:
                to_translate = {entry.key: entry.source_text for entry in plan.pending_entries}
                translated = translator.translate_entries(to_translate, context=context)
                for entry in plan.pending_entries:
                    translated_text = translated.get(entry.key, entry.source_text)
                    if self.check_format_tokens:
                        validation = validate_format_tokens(entry.source_text, translated_text)
                        if not validation.is_valid:
                            extra_format_warnings += 1
                            translation_logger.warning(
                                f"格式碼警告 {plan.jar_path.name} ({plan.namespace}) key={entry.key} | "
                                f"缺漏={validation.missing_tokens}, 多餘={validation.extra_tokens}"
                            )
                    merged[entry.key] = translated_text

            out_file = write_lang_file(prepared.output_dir, plan.namespace, merged)
            translation_logger.info(
                f"[{plan.target_status.value}] {plan.jar_path.name} ({plan.namespace}) "
                f"已翻譯／補齊 {len(plan.pending_entries)} 筆譯文。"
            )
            results.append(
                NamespaceResult(
                    jar_path=plan.jar_path,
                    namespace=plan.namespace,
                    status=plan.target_status,
                    output_path=out_file,
                    missing_count=plan.missing_count,
                    invalid_count=plan.invalid_count,
                    untranslated_count=plan.untranslated_count,
                    patched_count=len(plan.pending_entries),
                    format_warning_count=plan.format_warning_count + extra_format_warnings,
                )
            )
            if progress_callback is not None and not isinstance(translator, GeminiTranslator):
                progress_callback(index, max(total_plans, 1), f"已完成翻譯：{plan.namespace}")

        return results

    @staticmethod
    def _route_level_log(logger: BuildLogger, level: str, message: str) -> None:
        normalized = level.upper()
        if normalized == "ERROR":
            logger.error(message)
        elif normalized == "WARNING":
            logger.warning(message)
        else:
            logger.info(message)

    @staticmethod
    def _log_report_warnings(
        jar_name: str,
        namespace: str,
        report: IntegrityReport,
        logger: BuildLogger,
    ) -> None:
        if report.extra_keys:
            logger.info(
                f"{jar_name} ({namespace}) 含 {len(report.extra_keys)} 個舊版／額外鍵（已保留於輸出副本）。"
            )
        for key, mismatch in report.format_mismatches.items():
            logger.warning(
                f"格式碼不一致 {jar_name} ({namespace}) key={key} | "
                f"缺漏={mismatch.missing_tokens}, 多餘={mismatch.extra_tokens}"
            )
