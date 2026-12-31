"""隔離式翻譯介面、標記回傳 Stub 與 Gemini REST API 實作。

本模組採用策略模式（Strategy Pattern）隔離翻譯引擎與管線邏輯：
- `MarkerStubTranslator`：預設 Mock/Stub 實作，不呼叫任何外部 API，僅加上標記前綴
  並保留佔位符／格式碼，供離線測試與驗證使用。
- `GeminiTranslator`：使用 Python 標準函式庫呼叫官方 Gemini REST API
  （`generateContent`），具備以下設計特性：
  1. **金鑰記憶體隔離**：API 金鑰僅保存於執行時期記憶體，以 `x-goog-api-key`
     HTTP 標頭傳送（不拼接於 URL 查詢字串），絕不寫入檔案或紀錄檔。
  2. **節省用量編碼**：送出前去除原始語言鍵名（如 `item.mod.arcane_gem`），
     轉為緊湊的「數字 ID + 字串」二維陣列 `[[0,"..."],[1,"..."]]`，
     收到回應後再安全驗證並重新組回原始鍵名。
  3. **智慧分批與節流重試**：同時依據最大筆數與最大字元數切批，
     支援批次間等待間隔、取消事件，以及 HTTP 429/5xx 指數退避加隨機抖動重試。
  4. **用量與配額紀錄**：每批紀錄 `usageMetadata` Token 用量與累計統計，
     若回應標頭含速率限制／剩餘配額欄位亦一併記錄。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable, Iterator
from dataclasses import dataclass
import json
import random
import re
import threading
import time
from typing import Any, Mapping, Protocol, runtime_checkable
import urllib.error
import urllib.request

from src.packer import redact_secrets

DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"
RECOMMENDED_GEMINI_MODELS = (
    "gemini-3.5-flash-lite",
    "gemini-3.8-flash",
    "gemini-3.5-flash",
    "gemini-2.5-flash",
)
GEMINI_API_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/models"
SAFE_MODEL_NAME_PATTERN = re.compile(r"^[A-Za-z0-9._-]+$")
CODE_FENCE_PATTERN = re.compile(r"^```(?:json)?\s*(.*?)\s*```$", re.DOTALL | re.IGNORECASE)
MAX_CUSTOM_PROMPT_LENGTH = 2000

BASE_TRANSLATION_INSTRUCTION = (
    "你是 Minecraft 模組繁體中文（台灣）本地化翻譯專家。\n"
    "規則：\n"
    "1. 一律使用自然流暢的台灣繁體中文（zh_TW）慣用語。\n"
    "2. 嚴格保留所有格式碼、佔位符與換行符號（例如 %s、%1$s、%d、{0}、§a、\\n、%%），不可增刪或改寫。\n"
    "3. 保留合理的技術縮寫、單位或品牌名稱。\n"
    "4. 使用者訊息開頭可能包含 [所屬模組: <namespace>] 標註，僅供參考該批文字所屬模組以維持術語一致；請勿翻譯或輸出該標註。\n"
    "5. 輸入內容為緊湊 JSON 陣列 [[id,\"原文\"],...]；請僅回傳相同結構的 JSON 陣列 [[id,\"譯文\"],...]，"
    "保持每個整數 id 一對一對應，不可遺漏、合併、新增 id，也不要輸出任何額外說明。"
)

SAFE_MODULE_LABEL_PATTERN = re.compile(r"[^A-Za-z0-9_.\-]")

RETRYABLE_HTTP_STATUS_CODES = frozenset({408, 429, 500, 502, 503, 504})
FATAL_HTTP_STATUS_CODES = frozenset({400, 401, 403, 404})


class GeminiTranslationError(RuntimeError):
    """Gemini API 呼叫或回應解析錯誤。"""


class GeminiFatalError(GeminiTranslationError):
    """不可重試的致命錯誤（如金鑰無效、權限不足、模型名稱錯誤），應立即中止後續批次。"""


class TranslationCancelledError(RuntimeError):
    """使用者主動取消翻譯流程時拋出。"""


@dataclass
class TokenUsage:
    """紀錄單次或累計之 Gemini API Token 用量。"""

    prompt_tokens: int = 0
    candidates_tokens: int = 0
    thoughts_tokens: int = 0
    cached_tokens: int = 0
    total_tokens: int = 0
    requests_count: int = 0

    def add(self, other: TokenUsage) -> None:
        """將另一次請求的用量累加至目前統計物件。"""
        self.prompt_tokens += other.prompt_tokens
        self.candidates_tokens += other.candidates_tokens
        self.thoughts_tokens += other.thoughts_tokens
        self.cached_tokens += other.cached_tokens
        self.total_tokens += other.total_tokens
        self.requests_count += other.requests_count

    def format_summary(self) -> str:
        """產生適合寫入 `translation.log` 的簡潔中文摘要字串。"""
        parts = [
            f"輸入={self.prompt_tokens}",
            f"輸出={self.candidates_tokens}",
        ]
        if self.thoughts_tokens > 0:
            parts.append(f"思考={self.thoughts_tokens}")
        if self.cached_tokens > 0:
            parts.append(f"快取命中={self.cached_tokens}")
        parts.append(f"總計={self.total_tokens}")
        if self.requests_count > 1:
            parts.append(f"請求次數={self.requests_count}")
        return ", ".join(parts)


@dataclass(frozen=True)
class HttpPostResponse:
    """封裝 HTTP POST 回應內容與標頭，便於單元測試離線注入替身。"""

    status_code: int
    body_text: str
    headers: dict[str, str]


HttpPostCallable = Callable[[str, dict[str, str], bytes, float], HttpPostResponse]
TranslatorLogCallback = Callable[[str, str], None]
BatchProgressCallback = Callable[[int, int, str], None]


@runtime_checkable
class TranslatorProtocol(Protocol):
    """統一翻譯介面協定（Protocol），提供結構化型別（Structural Typing）檢查。"""

    def translate_entries(
        self,
        entries: dict[str, str],
        context: dict[str, str] | None = None,
    ) -> dict[str, str]:
        """將待翻譯字典轉換為繁體中文譯文字典。"""
        ...


def iter_entry_batches(
    entries: dict[str, str],
    batch_size: int,
) -> Iterator[dict[str, str]]:
    """將鍵值字典依 `batch_size` 切分為保持插入順序的小批次。"""
    if batch_size < 1:
        raise ValueError(f"batch_size 必須為大於或等於 1 的整數，實際為 {batch_size}")

    items = list(entries.items())
    for start in range(0, len(items), batch_size):
        yield dict(items[start : start + batch_size])


def split_smart_batches(
    entries: dict[str, str],
    *,
    max_items: int = 40,
    max_chars: int = 3000,
) -> list[dict[str, str]]:
    """同時依據單批最大筆數與最大總字元數切分待翻譯條目。

    若單一條目本身長度超過 `max_chars`，仍會獨立成批送出以避免無窮迴圈。
    """
    if max_items < 1:
        raise ValueError(f"max_items 必須為大於或等於 1 的整數，實際為 {max_items}")
    if max_chars < 1:
        raise ValueError(f"max_chars 必須為大於或等於 1 的整數，實際為 {max_chars}")

    batches: list[dict[str, str]] = []
    current_batch: dict[str, str] = {}
    current_chars = 0

    for key, value in entries.items():
        item_chars = len(value)
        if current_batch and (
            len(current_batch) >= max_items or current_chars + item_chars > max_chars
        ):
            batches.append(current_batch)
            current_batch = {}
            current_chars = 0

        current_batch[key] = value
        current_chars += item_chars

    if current_batch:
        batches.append(current_batch)
    return batches


def encode_compact_batch(batch: dict[str, str]) -> tuple[list[str], str]:
    """去除原始鍵名，將批次轉換為緊湊 JSON 二維陣列 `[[0,"..."],[1,"..."]]`。

    Returns:
        `(ordered_keys, compact_json_payload)`，其中 `ordered_keys[id]` 對應原始鍵名。
    """
    ordered_keys = list(batch.keys())
    pairs = [[index, batch[key]] for index, key in enumerate(ordered_keys)]
    payload_json = json.dumps(pairs, ensure_ascii=False, separators=(",", ":"))
    return ordered_keys, payload_json


def _strip_optional_code_fence(text: str) -> str:
    stripped = text.strip()
    match = CODE_FENCE_PATTERN.fullmatch(stripped)
    if match is not None:
        return match.group(1).strip()
    return stripped


def decode_compact_batch(
    raw_text: str,
    ordered_keys: list[str],
) -> tuple[dict[str, str], list[str]]:
    """將模型回傳的 `[[id,"譯文"],...]` JSON 安全解析並重組回原始鍵名。

    Raises:
        GeminiTranslationError: 回應非合法 JSON 或頂層結構非陣列。

    Returns:
        `(decoded_mapping, missing_keys)`。
    """
    cleaned = _strip_optional_code_fence(raw_text)
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        raise GeminiTranslationError(f"模型回傳內容不是合法 JSON：{exc}") from exc

    if not isinstance(parsed, list):
        raise GeminiTranslationError(
            f"模型回傳 JSON 頂層必須為陣列，實際為 {type(parsed).__name__}"
        )

    id_to_translation: dict[int, str] = {}
    for item in parsed:
        if not isinstance(item, list) or len(item) != 2:
            continue
        item_id, translated_text = item
        # 排除 bool（在 Python 中 bool 是 int 的子類別）
        if isinstance(item_id, bool) or not isinstance(item_id, int):
            continue
        if not isinstance(translated_text, str):
            continue
        if 0 <= item_id < len(ordered_keys):
            id_to_translation[item_id] = translated_text

    decoded: dict[str, str] = {}
    missing_keys: list[str] = []
    for index, original_key in enumerate(ordered_keys):
        if index in id_to_translation:
            decoded[original_key] = id_to_translation[index]
        else:
            missing_keys.append(original_key)

    return decoded, missing_keys


def format_module_tagged_payload(
    compact_json: str,
    context: Mapping[str, str] | None = None,
) -> tuple[str, str]:
    """在緊湊 JSON 陣列前方加上經清洗的所屬模組標註。

    Returns:
        `(module_label, user_message_text)`。
    """
    raw_namespace = ""
    if context:
        raw_namespace = str(context.get("namespace", "")).strip()
    # 清洗模組名稱字元，避免惡意檔名或命名空間造成提示詞注入（Prompt Injection）
    module_label = SAFE_MODULE_LABEL_PATTERN.sub("", raw_namespace)[:64]
    if not module_label:
        return "", compact_json
    return module_label, f"[所屬模組: {module_label}]\n{compact_json}"


def build_system_instruction(custom_prompt: str = "") -> str:
    """組合基礎繁體中文本地化任務描述與使用者補充風格指引。"""
    cleaned_custom = custom_prompt.strip()
    if not cleaned_custom:
        return BASE_TRANSLATION_INSTRUCTION

    if len(cleaned_custom) > MAX_CUSTOM_PROMPT_LENGTH:
        cleaned_custom = cleaned_custom[:MAX_CUSTOM_PROMPT_LENGTH].rstrip()

    return (
        f"{BASE_TRANSLATION_INSTRUCTION}\n"
        f"補充任務描述與風格指引（僅影響用詞與語氣，仍須嚴格遵守上述 JSON 格式與格式碼保護規則）：\n"
        f"{cleaned_custom}"
    )


def _extract_token_usage(response_json: Mapping[str, Any]) -> TokenUsage:
    metadata = response_json.get("usageMetadata")
    if not isinstance(metadata, Mapping):
        return TokenUsage(requests_count=1)

    def _safe_int(field_name: str) -> int:
        value = metadata.get(field_name, 0)
        return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0

    return TokenUsage(
        prompt_tokens=_safe_int("promptTokenCount"),
        candidates_tokens=_safe_int("candidatesTokenCount"),
        thoughts_tokens=_safe_int("thoughtsTokenCount"),
        cached_tokens=_safe_int("cachedContentTokenCount"),
        total_tokens=_safe_int("totalTokenCount"),
        requests_count=1,
    )


def _extract_rate_limit_headers(headers: Mapping[str, str]) -> dict[str, str]:
    """擷取回應標頭中與速率限制、剩餘配額或重試時間相關的欄位。"""
    matched: dict[str, str] = {}
    for raw_name, raw_value in headers.items():
        lower_name = raw_name.lower()
        if (
            "ratelimit" in lower_name
            or "quota" in lower_name
            or lower_name == "retry-after"
            or lower_name == "x-goog-request-id"
        ):
            matched[lower_name] = raw_value.strip()
    return dict(sorted(matched.items()))


def _parse_retry_after_seconds(headers: Mapping[str, str]) -> float | None:
    for key, value in headers.items():
        if key.lower() == "retry-after":
            try:
                seconds = float(value.strip())
                if seconds >= 0:
                    return min(seconds, 120.0)
            except ValueError:
                return None
    return None


def _default_http_post(
    url: str,
    headers: dict[str, str],
    body_bytes: bytes,
    timeout_seconds: float,
) -> HttpPostResponse:
    """使用標準函式庫 `urllib.request` 執行 HTTPS POST 請求。"""
    request = urllib.request.Request(url, data=body_bytes, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout_seconds) as response:
            raw_body = response.read().decode("utf-8", errors="replace")
            resp_headers = {key: value for key, value in response.headers.items()}
            return HttpPostResponse(
                status_code=int(response.status),
                body_text=raw_body,
                headers=resp_headers,
            )
    except urllib.error.HTTPError as exc:
        raw_body = exc.read().decode("utf-8", errors="replace")
        resp_headers = {key: value for key, value in exc.headers.items()} if exc.headers else {}
        return HttpPostResponse(
            status_code=int(exc.code),
            body_text=raw_body,
            headers=resp_headers,
        )


def _extract_error_message(body_text: str) -> str:
    """嘗試從 Gemini 錯誤 JSON 回應中擷取精簡錯誤描述。"""
    try:
        parsed = json.loads(body_text)
        if isinstance(parsed, Mapping):
            err_obj = parsed.get("error")
            if isinstance(err_obj, Mapping):
                status = err_obj.get("status", "")
                message = err_obj.get("message", "")
                if status and message:
                    return f"{status}: {message}"
                if message:
                    return str(message)
    except json.JSONDecodeError:
        pass
    snippet = body_text.strip().replace("\r", " ").replace("\n", " ")
    return snippet[:300] if snippet else "無詳細錯誤訊息"


def _extract_candidate_text(response_json: Mapping[str, Any]) -> str:
    """從 Gemini `generateContent` 回應中安全取出模型產出的文字內容。"""
    candidates = response_json.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        block_reason = ""
        prompt_feedback = response_json.get("promptFeedback")
        if isinstance(prompt_feedback, Mapping):
            block_reason = str(prompt_feedback.get("blockReason", ""))
        raise GeminiTranslationError(
            f"模型未回傳任何候選結果（blockReason={block_reason or '未知'}）"
        )

    first = candidates[0]
    if not isinstance(first, Mapping):
        raise GeminiTranslationError("候選結果格式異常")

    finish_reason = first.get("finishReason")
    content = first.get("content")
    if not isinstance(content, Mapping):
        raise GeminiTranslationError(f"候選結果缺少 content（finishReason={finish_reason}）")

    parts = content.get("parts")
    if not isinstance(parts, list) or not parts:
        raise GeminiTranslationError(f"候選結果缺少 parts（finishReason={finish_reason}）")

    texts = [
        part.get("text", "")
        for part in parts
        if isinstance(part, Mapping) and isinstance(part.get("text"), str)
    ]
    combined = "".join(texts).strip()
    if not combined:
        raise GeminiTranslationError(f"模型回傳空白文字（finishReason={finish_reason}）")

    if finish_reason == "MAX_TOKENS":
        raise GeminiTranslationError(
            "回應因達到 MAX_TOKENS 上限而截斷，請調降每批筆數或單批最大字元數"
        )
    return combined


class BaseTranslator(ABC):
    """具備分批切塊（Batching）與錯誤降級鉤子（Error Fallback Hook）的抽象翻譯基底類別。"""

    def __init__(self, *, batch_size: int = 50) -> None:
        if batch_size < 1:
            raise ValueError(f"batch_size 必須為大於或等於 1 的整數，實際為 {batch_size}")
        self.batch_size = batch_size

    def translate_entries(
        self,
        entries: dict[str, str],
        context: dict[str, str] | None = None,
    ) -> dict[str, str]:
        """分批翻譯所有條目；若單一批次發生例外則交由 `on_batch_error` 降級處理。"""
        if not entries:
            return {}

        translated: dict[str, str] = {}
        for batch in iter_entry_batches(entries, self.batch_size):
            try:
                batch_result = self._translate_batch(batch, context)
            except Exception as exc:  # noqa: BLE001 — 刻意捕捉交由錯誤降級鉤子處理
                batch_result = self.on_batch_error(batch, exc, context)

            for key, original_value in batch.items():
                translated_value = batch_result.get(key)
                if isinstance(translated_value, str):
                    translated[key] = translated_value
                else:
                    translated[key] = original_value

        return translated

    @abstractmethod
    def _translate_batch(
        self,
        batch: dict[str, str],
        context: dict[str, str] | None = None,
    ) -> dict[str, str]:
        """由子類別實作的單批次翻譯邏輯。"""

    def on_batch_error(
        self,
        batch: dict[str, str],
        error: Exception,
        context: dict[str, str] | None = None,
    ) -> dict[str, str]:
        """單一批次翻譯失敗時的預設降級鉤子（Fallback Hook）。"""
        _ = (error, context)
        return dict(batch)


class MarkerStubTranslator(BaseTranslator):
    """預設的 Mock/Stub 翻譯實作：加上明確標記前綴後回傳，不呼叫任何外部 API。"""

    def __init__(
        self,
        *,
        marker_prefix: str = "[TODO_TW] ",
        batch_size: int = 50,
    ) -> None:
        super().__init__(batch_size=batch_size)
        self.marker_prefix = marker_prefix
        self.batch_count: int = 0
        self.last_batches: list[dict[str, str]] = []
        self.last_contexts: list[dict[str, str] | None] = []

    def translate_entries(
        self,
        entries: dict[str, str],
        context: dict[str, str] | None = None,
    ) -> dict[str, str]:
        """重置本次呼叫的分批紀錄後交由基底類別執行分批翻譯。"""
        self.batch_count = 0
        self.last_batches = []
        self.last_contexts = []
        return super().translate_entries(entries, context)

    def _translate_batch(
        self,
        batch: dict[str, str],
        context: dict[str, str] | None = None,
    ) -> dict[str, str]:
        self.batch_count += 1
        self.last_batches.append(dict(batch))
        self.last_contexts.append(dict(context) if context is not None else None)

        result: dict[str, str] = {}
        for key, value in batch.items():
            if self.marker_prefix and value.startswith(self.marker_prefix):
                result[key] = value
            else:
                result[key] = f"{self.marker_prefix}{value}"
        return result


class GeminiTranslator(BaseTranslator):
    """使用官方 Gemini REST API 進行省量分批翻譯的實作類別。

    安全注意事項：
    - `api_key` 僅存於執行時期記憶體（不寫入程式碼、設定檔或紀錄檔）。
    - 透過 `x-goog-api-key` 標頭傳送，避免金鑰出現在 URL 或例外訊息中。
    """

    def __init__(
        self,
        api_key: str,
        *,
        model: str = DEFAULT_GEMINI_MODEL,
        batch_size: int = 40,
        max_batch_chars: int = 3000,
        request_interval_seconds: float = 4.0,
        max_retries: int = 3,
        timeout_seconds: float = 60.0,
        custom_prompt: str = "",
        cancel_event: threading.Event | None = None,
        log_callback: TranslatorLogCallback | None = None,
        progress_callback: BatchProgressCallback | None = None,
        http_post: HttpPostCallable | None = None,
    ) -> None:
        super().__init__(batch_size=batch_size)

        cleaned_key = api_key.strip()
        if not cleaned_key:
            raise ValueError("Gemini API 金鑰不可為空。")
        if any(char in cleaned_key for char in ("\r", "\n", "\x00")):
            raise ValueError("Gemini API 金鑰包含無效控制字元。")

        cleaned_model = model.strip()
        if not SAFE_MODEL_NAME_PATTERN.fullmatch(cleaned_model):
            raise ValueError(f"無效的 Gemini 模型名稱：{cleaned_model!r}")

        if max_batch_chars < 1:
            raise ValueError(f"max_batch_chars 必須大於或等於 1，實際為 {max_batch_chars}")
        if request_interval_seconds < 0:
            raise ValueError("request_interval_seconds 不可為負數")
        if max_retries < 0:
            raise ValueError("max_retries 不可為負數")
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds 必須大於 0")

        # 僅於執行期保存於私有屬性，避免在 repr / log 中暴露
        self._api_key = cleaned_key
        self.model = cleaned_model
        self.max_batch_chars = max_batch_chars
        self.request_interval_seconds = request_interval_seconds
        self.max_retries = max_retries
        self.timeout_seconds = timeout_seconds
        self.custom_prompt = custom_prompt.strip()
        self.system_instruction = build_system_instruction(self.custom_prompt)
        self._cancel_event = cancel_event
        self._log_callback = log_callback
        self._progress_callback = progress_callback
        self._http_post: HttpPostCallable = http_post if http_post is not None else _default_http_post

        self.total_usage = TokenUsage()
        self.failed_batches = 0
        self.missing_item_count = 0
        self.was_cancelled = False
        self._quota_header_notice_logged = False
        self._last_request_monotonic: float | None = None

    def __repr__(self) -> str:
        return (
            f"GeminiTranslator(model={self.model!r}, batch_size={self.batch_size}, "
            f"max_batch_chars={self.max_batch_chars}, "
            f"request_interval_seconds={self.request_interval_seconds}, api_key='[REDACTED]')"
        )

    def _sanitize(self, message: str) -> str:
        cleaned = message.replace(self._api_key, "[REDACTED]") if self._api_key else message
        return redact_secrets(cleaned)

    def _emit_log(self, level: str, message: str) -> None:
        if self._log_callback is not None:
            self._log_callback(level, self._sanitize(message))

    def _wait_with_cancel(self, seconds: float) -> None:
        if seconds <= 0:
            return
        if self._cancel_event is not None:
            cancelled = self._cancel_event.wait(timeout=seconds)
            if cancelled:
                raise TranslationCancelledError("使用者已取消翻譯作業")
        else:
            time.sleep(seconds)

    def _check_cancelled(self) -> None:
        if self._cancel_event is not None and self._cancel_event.is_set():
            raise TranslationCancelledError("使用者已取消翻譯作業")

    def translate_entries(
        self,
        entries: dict[str, str],
        context: dict[str, str] | None = None,
    ) -> dict[str, str]:
        """以智慧分批、緊湊 ID 陣列與節流重試機制呼叫 Gemini API 翻譯條目。"""
        if not entries:
            return {}

        batches = split_smart_batches(
            entries,
            max_items=self.batch_size,
            max_chars=self.max_batch_chars,
        )
        total_batches = len(batches)
        translated: dict[str, str] = {}
        module_label, _ = format_module_tagged_payload("", context)
        mod_prefix = f"[模組 {module_label}] " if module_label else ""

        self._emit_log(
            "INFO",
            f"{mod_prefix}啟動 Gemini API 翻譯 | 模型={self.model} | 待翻條目={len(entries)} | "
            f"分批數={total_batches} | 單批上限={self.batch_size} 筆 / {self.max_batch_chars} 字元 | "
            f"批次間隔={self.request_interval_seconds:.1f}s | "
            f"補充任務描述={'已設定' if self.custom_prompt else '無'}",
        )

        for batch_index, batch in enumerate(batches, start=1):
            try:
                self._check_cancelled()

                # 批次間節流等待，降低 RPM（Requests Per Minute）觸發 429 的機率
                if self._last_request_monotonic is not None and self.request_interval_seconds > 0:
                    elapsed_since_last = time.monotonic() - self._last_request_monotonic
                    remaining_wait = self.request_interval_seconds - elapsed_since_last
                    if remaining_wait > 0:
                        self._emit_log(
                            "INFO",
                            f"{mod_prefix}[批次 {batch_index}/{total_batches}] 排隊等待 {remaining_wait:.1f}s 以節流控制 RPM…",
                        )
                        self._wait_with_cancel(remaining_wait)

                if self._progress_callback is not None:
                    self._progress_callback(
                        batch_index - 1,
                        total_batches,
                        f"{mod_prefix}翻譯批次 {batch_index}/{total_batches}（{len(batch)} 筆）…",
                    )

                batch_result = self._translate_batch_with_info(
                    batch,
                    batch_index=batch_index,
                    total_batches=total_batches,
                    context=context,
                )
            except TranslationCancelledError:
                self.was_cancelled = True
                self._emit_log(
                    "WARNING",
                    f"{mod_prefix}[批次 {batch_index}/{total_batches}] 翻譯已由使用者取消；"
                    "保留已完成批次的譯文，其餘條目暫維持原文。",
                )
                for remaining_batch in batches[batch_index - 1 :]:
                    translated.update(remaining_batch)
                break
            except GeminiFatalError as exc:
                self.failed_batches += 1
                self._emit_log(
                    "ERROR",
                    f"{mod_prefix}[批次 {batch_index}/{total_batches}] 遇到不可重試錯誤，中止後續 API 呼叫：{exc}",
                )
                for remaining_batch in batches[batch_index - 1 :]:
                    translated.update(remaining_batch)
                break
            except Exception as exc:  # noqa: BLE001 — 單批降級保留原文，避免整批遺失
                self.failed_batches += 1
                self._emit_log(
                    "ERROR",
                    f"{mod_prefix}[批次 {batch_index}/{total_batches}] 翻譯失敗，已降級保留原文：{exc}",
                )
                batch_result = self.on_batch_error(batch, exc, context)

            for key, original_value in batch.items():
                translated_value = batch_result.get(key)
                if isinstance(translated_value, str):
                    translated[key] = translated_value
                else:
                    translated[key] = original_value

            if self._progress_callback is not None:
                self._progress_callback(
                    batch_index,
                    total_batches,
                    f"{mod_prefix}已完成批次 {batch_index}/{total_batches}",
                )

        self._emit_log(
            "INFO",
            f"{mod_prefix}Gemini API 翻譯結束 | 累計用量（{self.total_usage.format_summary()}）| "
            f"失敗批次={self.failed_batches} | 缺失回傳筆數={self.missing_item_count} | "
            f"是否取消={'是' if self.was_cancelled else '否'}",
        )
        return translated

    def _translate_batch(
        self,
        batch: dict[str, str],
        context: dict[str, str] | None = None,
    ) -> dict[str, str]:
        return self._translate_batch_with_info(
            batch, batch_index=1, total_batches=1, context=context
        )

    def _translate_batch_with_info(
        self,
        batch: dict[str, str],
        *,
        batch_index: int,
        total_batches: int,
        context: dict[str, str] | None = None,
    ) -> dict[str, str]:
        ordered_keys, compact_payload = encode_compact_batch(batch)
        module_label, user_payload = format_module_tagged_payload(compact_payload, context)
        mod_prefix = f"[模組 {module_label}] " if module_label else ""
        url = f"{GEMINI_API_BASE_URL}/{self.model}:generateContent"
        headers = {
            "Content-Type": "application/json; charset=utf-8",
            "x-goog-api-key": self._api_key,
        }
        request_body = {
            "systemInstruction": {
                "parts": [{"text": self.system_instruction}],
            },
            "contents": [
                {
                    "role": "user",
                    "parts": [{"text": user_payload}],
                }
            ],
            "generationConfig": {
                "temperature": 0.2,
                "responseMimeType": "application/json",
            },
        }
        body_bytes = json.dumps(request_body, ensure_ascii=False, separators=(",", ":")).encode(
            "utf-8"
        )

        last_error: Exception | None = None
        for attempt in range(self.max_retries + 1):
            self._check_cancelled()
            attempt_start = time.perf_counter()
            self._last_request_monotonic = time.monotonic()

            try:
                response = self._http_post(url, headers, body_bytes, self.timeout_seconds)
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_error = GeminiTranslationError(f"網路連線錯誤：{self._sanitize(str(exc))}")
                if attempt < self.max_retries:
                    backoff = min(60.0, (2.0**attempt) + random.uniform(0.2, 1.0))
                    self._emit_log(
                        "WARNING",
                        f"{mod_prefix}[批次 {batch_index}/{total_batches}] 第 {attempt + 1} 次嘗試連線失敗，"
                        f"{backoff:.1f}s 後重試：{last_error}",
                    )
                    self._wait_with_cancel(backoff)
                    continue
                raise last_error from exc

            elapsed = time.perf_counter() - attempt_start
            rate_headers = _extract_rate_limit_headers(response.headers)

            if response.status_code == 200:
                try:
                    response_json = json.loads(response.body_text)
                except json.JSONDecodeError as exc:
                    raise GeminiTranslationError(f"API 回應非合法 JSON：{exc}") from exc

                if not isinstance(response_json, Mapping):
                    raise GeminiTranslationError("API 回應根節點不是 JSON 物件")

                usage = _extract_token_usage(response_json)
                self.total_usage.add(usage)

                candidate_text = _extract_candidate_text(response_json)
                decoded, missing_keys = decode_compact_batch(candidate_text, ordered_keys)
                if missing_keys:
                    self.missing_item_count += len(missing_keys)
                    self._emit_log(
                        "WARNING",
                        f"{mod_prefix}[批次 {batch_index}/{total_batches}] 回傳缺失 {len(missing_keys)} 筆 ID，"
                        f"缺失項目將保留原文：{missing_keys[:5]}"
                        f"{'…' if len(missing_keys) > 5 else ''}",
                    )

                quota_info = self._format_quota_info(rate_headers)
                self._emit_log(
                    "INFO",
                    f"{mod_prefix}[批次 {batch_index}/{total_batches}] 完成（{len(decoded)}/{len(ordered_keys)} 筆，"
                    f"耗時={elapsed:.2f}s）| 本次用量：{usage.format_summary()} | "
                    f"累計用量：{self.total_usage.format_summary()} | {quota_info}",
                )
                return decoded

            error_detail = self._sanitize(_extract_error_message(response.body_text))
            request_id = rate_headers.get("x-goog-request-id")
            request_id_suffix = f"（request_id={request_id}）" if request_id else ""

            if response.status_code in FATAL_HTTP_STATUS_CODES:
                raise GeminiFatalError(
                    f"HTTP {response.status_code}{request_id_suffix}：{error_detail}"
                )

            if response.status_code in RETRYABLE_HTTP_STATUS_CODES:
                last_error = GeminiTranslationError(
                    f"HTTP {response.status_code}{request_id_suffix}：{error_detail}"
                )
                if attempt < self.max_retries:
                    retry_after = _parse_retry_after_seconds(rate_headers)
                    backoff = (
                        retry_after
                        if retry_after is not None
                        else min(60.0, (2.0**attempt) * 2.0 + random.uniform(0.3, 1.5))
                    )
                    hint = "（依 Retry-After 標頭）" if retry_after is not None else "（指數退避）"
                    self._emit_log(
                        "WARNING",
                        f"{mod_prefix}[批次 {batch_index}/{total_batches}] 收到 HTTP {response.status_code}"
                        f"{request_id_suffix}，將於 {backoff:.1f}s 後進行第 {attempt + 2} 次重試{hint}：{error_detail}",
                    )
                    self._wait_with_cancel(backoff)
                    continue
                raise last_error

            raise GeminiTranslationError(
                f"非預期 HTTP {response.status_code}{request_id_suffix}：{error_detail}"
            )

        if last_error is not None:
            raise last_error
        raise GeminiTranslationError("未知的翻譯失敗狀態")

    def _format_quota_info(self, rate_headers: Mapping[str, str]) -> str:
        quota_fields = {
            key: value
            for key, value in rate_headers.items()
            if key != "x-goog-request-id"
        }
        if quota_fields:
            formatted = ", ".join(f"{key}={value}" for key, value in quota_fields.items())
            return f"速率限制／配額標頭：{formatted}"

        if not self._quota_header_notice_logged:
            self._quota_header_notice_logged = True
            return (
                "剩餘配額：API 回應未提供剩餘配額標頭（Gemini Developer REST API 預設不回傳剩餘 RPM/TPM/RPD，"
                "請至 Google AI Studio 儀表板查看即時額度）"
            )
        return "剩餘配額：未由標頭回傳"
