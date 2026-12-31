"""資源包輸出封裝模組：`pack.mcmeta` 產生、副本寫入與 `build.log` 紀錄。

安全性設計：
1. 所有輸出路徑皆經過 `_resolve_safe_output_path()` 檢查，確保位於 `output_dir`
   根目錄之下，防範路徑遍歷（Path Traversal）。
2. `build.log` 採執行緒鎖（`threading.Lock`）保護，以支援 GUI 背景執行緒即時寫入，
   並於寫入前進行簡易敏感資訊遮蔽過濾。
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import threading
import traceback
from typing import Any

from src.runtime_paths import get_application_dir
from src.scanner import is_safe_namespace

DEFAULT_PACK_FORMATS_PATH = get_application_dir() / "config" / "pack_formats.json"
DEFAULT_PACK_DESCRIPTION = "Minecraft 模組繁體中文資源包（自動建置）"

# 簡易敏感金鑰遮蔽規則，避免例外訊息或上下文意外將金鑰寫入紀錄檔
SECRET_REDACTION_PATTERNS = (
    re.compile(r"(AIza[0-9A-Za-z_\-]{20,})"),
    re.compile(r"(sk-[0-9A-Za-z]{20,})"),
    re.compile(r"(ghp_[0-9A-Za-z]{20,})"),
    re.compile(r"(?i)(x-goog-api-key)\s*[:=]\s*['\"]?([^\s'\"]{8,})"),
    re.compile(r"(?i)(api[_-]?key|token|password|secret)\s*[:=]\s*['\"]?([^\s'\"]{8,})"),
)


def redact_secrets(message: str) -> str:
    """遮蔽紀錄訊息中疑似敏感金鑰或密碼的字串。"""
    sanitized = message
    for index, pattern in enumerate(SECRET_REDACTION_PATTERNS):
        if index < 3:
            sanitized = pattern.sub("[REDACTED]", sanitized)
        else:
            sanitized = pattern.sub(r"\1=[REDACTED]", sanitized)
    return sanitized


def resolve_safe_output_path(base_dir: Path, *parts: str) -> Path:
    """安全拼接輸出路徑並驗證結果嚴格位於 `base_dir` 之內。

    Raises:
        ValueError: 若偵測到路徑遍歷（Path Traversal）或非法路徑片段。
    """
    base_resolved = base_dir.resolve()
    candidate = base_resolved.joinpath(*parts).resolve()
    if not candidate.is_relative_to(base_resolved):
        raise ValueError(f"偵測到不安全的輸出路徑（超出目標目錄）：{parts}")
    return candidate


def load_pack_formats(config_path: Path | None = None) -> dict[str, int]:
    """從 `config/pack_formats.json` 載入 Minecraft 版本與 `pack_format` 對照表。

    Raises:
        FileNotFoundError: 設定檔不存在。
        ValueError: JSON 結構或數值型別不合法。
    """
    target_path = config_path if config_path is not None else DEFAULT_PACK_FORMATS_PATH
    if not target_path.exists():
        raise FileNotFoundError(f"找不到版本對照表設定檔：{target_path}")

    raw_text = target_path.read_text(encoding="utf-8-sig")
    parsed = json.loads(raw_text)
    if not isinstance(parsed, dict) or not parsed:
        raise ValueError("pack_formats.json 必須為非空的 JSON 物件")

    result: dict[str, int] = {}
    for version, pack_format in parsed.items():
        if not isinstance(version, str) or not version.strip():
            raise ValueError(f"無效的 Minecraft 版本鍵名：{version!r}")
        if isinstance(pack_format, bool) or not isinstance(pack_format, int) or pack_format < 1:
            raise ValueError(f"版本 {version} 的 pack_format 必須為正整數，實際為 {pack_format!r}")
        result[version] = pack_format
    return result


def write_pack_mcmeta(
    output_dir: Path,
    pack_format: int,
    description: str = DEFAULT_PACK_DESCRIPTION,
) -> Path:
    """在輸出目錄建立或覆寫符合 Minecraft 資源包規範的 `pack.mcmeta`。"""
    if isinstance(pack_format, bool) or not isinstance(pack_format, int) or pack_format < 1:
        raise ValueError(f"pack_format 必須為正整數，實際為 {pack_format!r}")

    output_dir.mkdir(parents=True, exist_ok=True)
    mcmeta_path = resolve_safe_output_path(output_dir, "pack.mcmeta")

    payload = {
        "pack": {
            "pack_format": pack_format,
            "description": description,
        }
    }
    mcmeta_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return mcmeta_path


def write_lang_file(
    output_dir: Path,
    namespace: str,
    lang_data: dict[str, Any],
    filename: str = "zh_tw.json",
) -> Path:
    """將處理完成的語言字典以 UTF-8 寫入 `assets/<namespace>/lang/<filename>`。"""
    if not is_safe_namespace(namespace):
        raise ValueError(f"不安全的 namespace，拒絕寫入：{namespace!r}")
    if "/" in filename or "\\" in filename or ".." in filename or not filename.endswith(".json"):
        raise ValueError(f"不安全的輸出檔名：{filename!r}")

    target_path = resolve_safe_output_path(output_dir, "assets", namespace, "lang", filename)
    target_path.parent.mkdir(parents=True, exist_ok=True)

    target_path.write_text(
        json.dumps(lang_data, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return target_path


def write_untranslated_list(
    output_dir: Path,
    payload: dict[str, Any],
    filename: str = "untranslated_entries.json",
) -> Path:
    """將未翻譯項目清單安全寫入輸出目錄，便於手動翻譯或後續腳本處理。"""
    if "/" in filename or "\\" in filename or ".." in filename or not filename.endswith(".json"):
        raise ValueError(f"不安全的輸出檔名：{filename!r}")

    output_dir.mkdir(parents=True, exist_ok=True)
    target_path = resolve_safe_output_path(output_dir, filename)
    target_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return target_path


class BuildLogger:
    """執行緒安全的紀錄檔寫入器（UTF-8 編碼）。

    預設寫入 `build.log`，亦可透過 `filename` 分離 `conversion.log`、`translation.log` 等紀錄。
    支援同步寫入檔案與透過 `on_log` 回呼將即時紀錄轉發給 GUI。
    """

    def __init__(
        self,
        output_dir: Path,
        *,
        filename: str = "build.log",
        on_log: Callable[[str], None] | None = None,
        append: bool = False,
    ) -> None:
        if "/" in filename or "\\" in filename or ".." in filename or not filename.endswith(".log"):
            raise ValueError(f"不安全的紀錄檔名：{filename!r}")

        output_dir.mkdir(parents=True, exist_ok=True)
        self.log_path = resolve_safe_output_path(output_dir, filename)
        self._lock = threading.Lock()
        self._on_log = on_log
        mode = "a" if append else "w"
        self._file = self.log_path.open(mode, encoding="utf-8", newline="\n")

    def _emit(self, level: str, message: str) -> None:
        timestamp = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
        safe_message = redact_secrets(message)
        line = f"[{timestamp}] [{level}] {safe_message}"
        with self._lock:
            self._file.write(line + "\n")
            self._file.flush()
        if self._on_log is not None:
            self._on_log(line)

    def info(self, message: str) -> None:
        """寫入一般資訊紀錄。"""
        self._emit("INFO", message)

    def warning(self, message: str) -> None:
        """寫入警告紀錄。"""
        self._emit("WARNING", message)

    def error(self, message: str) -> None:
        """寫入錯誤紀錄。"""
        self._emit("ERROR", message)

    def exception(self, message: str, exc: BaseException | None = None) -> None:
        """寫入錯誤訊息與完整例外堆疊（Traceback）。"""
        stack_text = (
            "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
            if exc is not None
            else traceback.format_exc()
        )
        self._emit("ERROR", f"{message}\n{stack_text.rstrip()}")

    def close(self) -> None:
        """關閉紀錄檔串流。"""
        with self._lock:
            if not self._file.closed:
                self._file.close()

    def __enter__(self) -> BuildLogger:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()
