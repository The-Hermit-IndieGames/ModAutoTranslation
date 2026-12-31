"""本機配置持久化模組（儲存 API 非機密參數、免翻詞彙與自訂簡繁轉換規則）。

安全性設計：
1. 配置檔儲存於專案／可執行檔目錄內的 `config/user_settings.json`，不存取系統或使用者家目錄。
2. 嚴格禁止寫入或保留任何敏感金鑰欄位（如 `api_key`、`token`、`password`、`secret`），
   儲存與載入時皆會主動過濾並剔除。
3. 讀取損壞或格式錯誤的配置欄位時安全回退為預設值，避免應用程式無法啟動。
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
import re
from typing import Any, Mapping

from src.runtime_paths import get_application_dir
from src.translator import DEFAULT_GEMINI_MODEL

CONFIG_DIR = get_application_dir() / "config"
USER_SETTINGS_FILENAME = "user_settings.json"
DEFAULT_USER_SETTINGS_PATH = CONFIG_DIR / USER_SETTINGS_FILENAME

# 絕對禁止持久化到本機檔案的敏感鍵名（小寫比對）
FORBIDDEN_SECRET_KEYS = frozenset(
    {
        "api_key",
        "apikey",
        "gemini_api_key",
        "x-goog-api-key",
        "token",
        "access_token",
        "password",
        "secret",
        "client_secret",
    }
)

# 簡易忽略詞彙分隔規則（支援換行、逗號、全形逗號與分號）
IGNORE_TERM_SPLIT_PATTERN = re.compile(r"[\r\n,;，；]+")


@dataclass
class ApiSettings:
    """不含 API 金鑰的 Gemini API 呼叫與節流配置。"""

    model: str = DEFAULT_GEMINI_MODEL
    batch_size: int = 40
    max_batch_chars: int = 3000
    request_interval_seconds: float = 4.0
    max_retries: int = 3
    custom_prompt: str = ""
    deduplicate_within_mod: bool = True


@dataclass
class AppSettings:
    """應用程式本機持久化配置（嚴禁包含任何 API 金鑰）。"""

    api: ApiSettings = field(default_factory=ApiSettings)
    update_mode: bool = False
    mc_version: str = "1.21.1"
    ignore_terms: list[str] = field(default_factory=list)
    custom_conversion_rules: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """轉換為可安全序列化為 JSON 的字典（保證不含金鑰欄位）。"""
        payload: dict[str, Any] = {
            "update_mode": bool(self.update_mode),
            "mc_version": str(self.mc_version),
            "api_config": {
                "model": str(self.api.model).strip() or DEFAULT_GEMINI_MODEL,
                "batch_size": max(1, int(self.api.batch_size)),
                "max_batch_chars": max(1, int(self.api.max_batch_chars)),
                "request_interval_seconds": max(0.0, float(self.api.request_interval_seconds)),
                "max_retries": max(0, int(self.api.max_retries)),
                "custom_prompt": str(self.api.custom_prompt),
                "deduplicate_within_mod": bool(self.api.deduplicate_within_mod),
            },
            "ignore_terms": _normalize_ignore_terms(self.ignore_terms),
            "custom_conversion_rules": _normalize_conversion_rules(self.custom_conversion_rules),
        }
        return _strip_forbidden_keys(payload)


def _strip_forbidden_keys(obj: Any) -> Any:
    """遞迴移除任何疑似敏感金鑰的鍵名。"""
    if isinstance(obj, dict):
        return {
            key: _strip_forbidden_keys(value)
            for key, value in obj.items()
            if str(key).lower() not in FORBIDDEN_SECRET_KEYS
        }
    if isinstance(obj, list):
        return [_strip_forbidden_keys(item) for item in obj]
    return obj


def _normalize_ignore_terms(terms: list[str] | tuple[str, ...] | set[str]) -> list[str]:
    result: list[str] = []
    seen_lower: set[str] = set()
    for item in terms:
        if not isinstance(item, str):
            continue
        cleaned = item.strip()
        if not cleaned:
            continue
        lower = cleaned.lower()
        if lower not in seen_lower:
            seen_lower.add(lower)
            result.append(cleaned)
    return result


def _normalize_conversion_rules(rules: Mapping[Any, Any]) -> dict[str, str]:
    normalized: dict[str, str] = {}
    for raw_src, raw_dst in rules.items():
        if not isinstance(raw_src, str) or not isinstance(raw_dst, str):
            continue
        src = raw_src.strip()
        if not src:
            continue
        normalized[src] = raw_dst
    return normalized


def parse_ignore_terms_text(raw_text: str) -> list[str]:
    """將多行或逗號分隔的文字解析為免翻詞彙清單。"""
    pieces = IGNORE_TERM_SPLIT_PATTERN.split(raw_text)
    return _normalize_ignore_terms(pieces)


def format_ignore_terms_text(terms: list[str]) -> str:
    """將免翻詞彙清單格式化為每行一筆的文字，供 GUI 編輯。"""
    return "\n".join(_normalize_ignore_terms(terms))


def parse_conversion_rules_text(raw_text: str) -> dict[str, str]:
    """解析自訂簡繁轉換替換規則文字。

    支援格式（每行一條，以 `#` 開頭為註解）：
    - `來源詞=目標詞`
    - `來源詞=>目標詞`
    """
    rules: dict[str, str] = {}
    for line_no, raw_line in enumerate(raw_text.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "=>" in line:
            src, dst = line.split("=>", 1)
        elif "=" in line:
            src, dst = line.split("=", 1)
        else:
            raise ValueError(f"第 {line_no} 行格式錯誤（請使用 '來源詞=目標詞'）：{line!r}")

        cleaned_src = src.strip()
        cleaned_dst = dst.strip()
        if not cleaned_src:
            raise ValueError(f"第 {line_no} 行來源詞不可為空：{line!r}")
        rules[cleaned_src] = cleaned_dst
    return rules


def format_conversion_rules_text(rules: Mapping[str, str]) -> str:
    """將自訂簡繁轉換規則格式化為 `來源詞=目標詞` 多行文字。"""
    return "\n".join(f"{src}={dst}" for src, dst in rules.items())


def _safe_int(value: Any, default: int, *, minimum: int) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int) and value >= minimum:
        return value
    return default


def _safe_float(value: Any, default: float, *, minimum: float) -> float:
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float)) and float(value) >= minimum:
        return float(value)
    return default


def load_settings(config_path: Path | None = None) -> AppSettings:
    """從本機 JSON 檔案安全載入配置；若檔案不存在或格式異常則回傳預設值。"""
    target_path = config_path if config_path is not None else DEFAULT_USER_SETTINGS_PATH
    if not target_path.exists():
        return AppSettings()

    try:
        raw_text = target_path.read_text(encoding="utf-8-sig")
        parsed = json.loads(raw_text)
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return AppSettings()

    if not isinstance(parsed, Mapping):
        return AppSettings()

    sanitized = _strip_forbidden_keys(dict(parsed))
    raw_api = sanitized.get("api_config")
    api_map = raw_api if isinstance(raw_api, Mapping) else {}

    model = api_map.get("model", DEFAULT_GEMINI_MODEL)
    model_str = model.strip() if isinstance(model, str) and model.strip() else DEFAULT_GEMINI_MODEL
    custom_prompt = api_map.get("custom_prompt", "")
    prompt_str = custom_prompt if isinstance(custom_prompt, str) else ""

    api_settings = ApiSettings(
        model=model_str,
        batch_size=_safe_int(api_map.get("batch_size"), 40, minimum=1),
        max_batch_chars=_safe_int(api_map.get("max_batch_chars"), 3000, minimum=1),
        request_interval_seconds=_safe_float(
            api_map.get("request_interval_seconds"), 4.0, minimum=0.0
        ),
        max_retries=_safe_int(api_map.get("max_retries"), 3, minimum=0),
        custom_prompt=prompt_str,
        deduplicate_within_mod=(
            api_map["deduplicate_within_mod"]
            if isinstance(api_map.get("deduplicate_within_mod"), bool)
            else True
        ),
    )

    raw_ignore = sanitized.get("ignore_terms")
    ignore_terms = _normalize_ignore_terms(raw_ignore) if isinstance(raw_ignore, list) else []

    raw_rules = sanitized.get("custom_conversion_rules")
    custom_rules = (
        _normalize_conversion_rules(raw_rules) if isinstance(raw_rules, Mapping) else {}
    )

    mc_version = sanitized.get("mc_version", "1.21.1")
    mc_version_str = mc_version.strip() if isinstance(mc_version, str) and mc_version.strip() else "1.21.1"

    return AppSettings(
        api=api_settings,
        update_mode=(
            sanitized["update_mode"]
            if isinstance(sanitized.get("update_mode"), bool)
            else False
        ),
        mc_version=mc_version_str,
        ignore_terms=ignore_terms,
        custom_conversion_rules=custom_rules,
    )


def save_settings(settings: AppSettings, config_path: Path | None = None) -> Path:
    """將非機密配置以 UTF-8 JSON 安全寫入應用程式 `config/` 目錄。"""
    target_path = config_path if config_path is not None else DEFAULT_USER_SETTINGS_PATH
    resolved_target = target_path.resolve()
    resolved_target.parent.mkdir(parents=True, exist_ok=True)

    payload = settings.to_dict()
    resolved_target.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return resolved_target
