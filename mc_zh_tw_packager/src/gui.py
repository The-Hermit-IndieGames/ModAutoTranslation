"""Minecraft 模組繁體中文資源包建置工具 — 兩階段桌面操作介面（tkinter / ttk）。

介面與執行緒安全設計：
- 採兩階段操作流程：
  1. 「掃描與繁簡轉換」：於背景執行緒完成 `.jar` 掃描、5-2 OpenCC 轉換與完整性檢查
     （若選擇「更新模式」，會優先比對輸出資料夾既有 `zh_tw.json` 以減少翻譯需求），
     並在畫面上呈現預計送出翻譯的條目數（行數）、模組內去重後筆數、單詞數與字元數。
  2. 由使用者選擇「開始翻譯（Gemini API）」（按模組分開送出並標註所屬模組，支援停止取消）
     或「跳過翻譯（輸出待翻清單）」。
- 配置持久化：API 非機密參數、免翻詞彙、自訂簡繁轉換規則皆保存於應用程式目錄的 `config/user_settings.json`；
  API 金鑰**僅**存放於執行時期記憶體（`tk.StringVar`），絕不寫入任何檔案或紀錄檔。
- 所有進度與三條獨立紀錄串流（`build.log`、`conversion.log`、`translation.log`）
  皆透過 `queue.Queue` 安全傳回主執行緒更新。
"""

from __future__ import annotations

import os
from pathlib import Path
import queue
import subprocess
import sys
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, scrolledtext, ttk
from typing import Any
import webbrowser

from src.config_store import (
    ApiSettings,
    AppSettings,
    CONFIG_DIR,
    DEFAULT_USER_SETTINGS_PATH,
    format_conversion_rules_text,
    format_ignore_terms_text,
    load_settings,
    parse_conversion_rules_text,
    parse_ignore_terms_text,
    save_settings,
)
from src.packer import load_pack_formats
from src.pipeline import (
    BUILD_LOG_FILENAME,
    CONVERSION_LOG_FILENAME,
    PipelineSummary,
    PreparedBuild,
    TRANSLATION_LOG_FILENAME,
    TranslationPipeline,
    is_opencc_available,
)
from src.translator import (
    DEFAULT_GEMINI_MODEL,
    GeminiTranslator,
    RECOMMENDED_GEMINI_MODELS,
)

GEMINI_API_KEYS_URL = "https://aistudio.google.com/apikey"
GEMINI_RATE_LIMIT_URL = "https://aistudio.google.com/rate-limit"


def _open_directory_in_os(directory: Path) -> None:
    """使用作業系統預設檔案管理員開啟指定資料夾。"""
    resolved = directory.resolve()
    resolved.mkdir(parents=True, exist_ok=True)
    if sys.platform.startswith("win"):
        os.startfile(str(resolved))  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(resolved)])
    else:
        subprocess.Popen(["xdg-open", str(resolved)])


class PackagerGuiApp:
    """繁體中文資源包自動建置工具的主視窗應用程式。"""

    def __init__(
        self,
        root: tk.Tk,
        *,
        pack_formats: dict[str, int] | None = None,
        settings_path: Path | None = None,
    ) -> None:
        self.root = root
        self.root.title("Minecraft 模組繁體中文資源包自動建置工具")
        self.root.geometry("940x820")
        self.root.minsize(800, 660)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

        self.pack_formats = pack_formats if pack_formats is not None else load_pack_formats()
        self._settings_path = (
            settings_path if settings_path is not None else DEFAULT_USER_SETTINGS_PATH
        )
        self._settings = load_settings(self._settings_path)

        self._event_queue: queue.Queue[tuple[str, Any]] = queue.Queue()
        self._worker_thread: threading.Thread | None = None
        self._cancel_event: threading.Event | None = None
        self._prepared_build: PreparedBuild | None = None
        self._active_log_paths: dict[str, Path] = {}

        # 基本路徑、模式與版本變數
        self.mods_dir_var = tk.StringVar()
        self.output_dir_var = tk.StringVar()
        self.build_mode_var = tk.StringVar(
            value="update" if self._settings.update_mode else "fresh"
        )

        versions = list(self.pack_formats.keys())
        saved_version = self._settings.mc_version
        default_version = (
            saved_version
            if saved_version in self.pack_formats
            else ("1.21.1" if "1.21.1" in self.pack_formats else versions[-1])
        )
        self.mc_version_var = tk.StringVar(value=default_version)
        self.pack_format_var = tk.StringVar(value=str(self.pack_formats[default_version]))
        self.format_hint_var = tk.StringVar(
            value=f"（對應 {default_version} 預設值：{self.pack_formats[default_version]}，可手動覆寫）"
        )
        self.status_var = tk.StringVar(value="就緒 — 請先執行「掃描與繁簡轉換」")

        # Gemini API 與節流設定變數（API 金鑰僅存於記憶體，絕不寫入配置檔）
        self.api_key_var = tk.StringVar()
        self.show_api_key_var = tk.BooleanVar(value=False)
        self.model_var = tk.StringVar(value=self._settings.api.model or DEFAULT_GEMINI_MODEL)
        self.batch_size_var = tk.StringVar(value=str(self._settings.api.batch_size))
        self.max_chars_var = tk.StringVar(value=str(self._settings.api.max_batch_chars))
        self.interval_var = tk.StringVar(value=str(self._settings.api.request_interval_seconds))
        self.deduplicate_var = tk.BooleanVar(value=self._settings.api.deduplicate_within_mod)

        # 自訂規則摘要文字
        self.rules_badge_var = tk.StringVar()
        self._refresh_rules_badge()

        # 待翻譯統計顯示文字
        self.stats_summary_var = tk.StringVar(
            value="尚未掃描。完成掃描後將顯示預計送出之行數（條目數）、模組內去重後筆數、單詞數與字元數。"
        )
        self.batch_estimate_var = tk.StringVar(value="")

        self._build_layout()
        if self._settings.api.custom_prompt:
            self.prompt_text.insert("1.0", self._settings.api.custom_prompt)
        self._bind_estimate_traces()
        self._check_dependencies_notice()
        self._poll_events()

    def _build_layout(self) -> None:
        container = ttk.Frame(self.root, padding=12)
        container.pack(fill=tk.BOTH, expand=True)
        container.columnconfigure(0, weight=1)
        container.rowconfigure(5, weight=1)

        # ── 1. 基本路徑、模式與版本設定 ──
        basic_frame = ttk.LabelFrame(container, text="步驟 1：來源、模式與資源包設定", padding=8)
        basic_frame.grid(row=0, column=0, sticky=tk.EW, pady=(0, 8))
        basic_frame.columnconfigure(1, weight=1)

        ttk.Label(basic_frame, text="模組資料夾 (.jar)：").grid(row=0, column=0, sticky=tk.W, pady=3)
        ttk.Entry(basic_frame, textvariable=self.mods_dir_var).grid(
            row=0, column=1, sticky=tk.EW, padx=6, pady=3
        )
        ttk.Button(basic_frame, text="瀏覽…", command=self._browse_mods_dir).grid(
            row=0, column=2, sticky=tk.E, pady=3
        )

        ttk.Label(basic_frame, text="輸出結果資料夾：").grid(row=1, column=0, sticky=tk.W, pady=3)
        ttk.Entry(basic_frame, textvariable=self.output_dir_var).grid(
            row=1, column=1, sticky=tk.EW, padx=6, pady=3
        )
        ttk.Button(basic_frame, text="瀏覽…", command=self._browse_output_dir).grid(
            row=1, column=2, sticky=tk.E, pady=3
        )

        ttk.Label(basic_frame, text="建置模式：").grid(row=2, column=0, sticky=tk.W, pady=3)
        mode_frame = ttk.Frame(basic_frame)
        mode_frame.grid(row=2, column=1, columnspan=2, sticky=tk.EW, padx=(6, 0), pady=3)

        ttk.Radiobutton(
            mode_frame,
            text="全新建置（僅掃描模組來源）",
            variable=self.build_mode_var,
            value="fresh",
        ).pack(side=tk.LEFT)
        ttk.Radiobutton(
            mode_frame,
            text="更新模式（優先比對並沿用輸出資料夾既有 zh_tw.json）",
            variable=self.build_mode_var,
            value="update",
        ).pack(side=tk.LEFT, padx=(16, 0))

        ttk.Label(basic_frame, text="Minecraft 版本：").grid(row=3, column=0, sticky=tk.W, pady=3)
        version_frame = ttk.Frame(basic_frame)
        version_frame.grid(row=3, column=1, columnspan=2, sticky=tk.EW, padx=(6, 0), pady=3)

        self.version_combo = ttk.Combobox(
            version_frame,
            textvariable=self.mc_version_var,
            values=list(self.pack_formats.keys()),
            state="readonly",
            width=11,
        )
        self.version_combo.pack(side=tk.LEFT)
        self.version_combo.bind("<<ComboboxSelected>>", self._on_version_changed)

        ttk.Label(version_frame, text="  pack_format：").pack(side=tk.LEFT, padx=(8, 2))
        self.pack_format_spinbox = ttk.Spinbox(
            version_frame,
            from_=1,
            to=999,
            textvariable=self.pack_format_var,
            width=6,
            command=self._on_pack_format_edited,
        )
        self.pack_format_spinbox.pack(side=tk.LEFT)
        self.pack_format_spinbox.bind("<KeyRelease>", self._on_pack_format_edited)

        ttk.Label(
            version_frame,
            textvariable=self.format_hint_var,
            foreground="#555555",
        ).pack(side=tk.LEFT, padx=(8, 0))

        scan_btn_frame = ttk.Frame(basic_frame)
        scan_btn_frame.grid(row=4, column=0, columnspan=3, sticky=tk.EW, pady=(8, 0))

        self.scan_button = ttk.Button(
            scan_btn_frame, text="開始掃描與繁簡轉換", command=self._start_scan
        )
        self.scan_button.pack(side=tk.LEFT)

        ttk.Button(
            scan_btn_frame, text="免翻與簡繁規則設定…", command=self._open_rules_dialog
        ).pack(side=tk.LEFT, padx=(8, 0))

        ttk.Button(
            scan_btn_frame, text="開啟配置資料夾", command=self._open_config_dir
        ).pack(side=tk.LEFT, padx=(8, 0))

        self.open_output_button = ttk.Button(
            scan_btn_frame, text="開啟輸出資料夾", command=self._open_output_dir
        )
        self.open_output_button.pack(side=tk.LEFT, padx=(8, 0))

        self.view_log_button = ttk.Button(
            scan_btn_frame, text="查看目前分頁 Log 檔", command=self._view_current_log
        )
        self.view_log_button.pack(side=tk.LEFT, padx=(8, 0))

        ttk.Label(
            basic_frame,
            textvariable=self.rules_badge_var,
            foreground="#555555",
        ).grid(row=5, column=0, columnspan=2, sticky=tk.W, pady=(4, 0))
        ttk.Label(basic_frame, textvariable=self.status_var).grid(
            row=5, column=2, sticky=tk.E, pady=(4, 0)
        )

        # ── 2. 待翻譯統計摘要 ──
        stats_frame = ttk.LabelFrame(container, text="待翻譯用量預估", padding=8)
        stats_frame.grid(row=1, column=0, sticky=tk.EW, pady=(0, 8))
        stats_frame.columnconfigure(0, weight=1)

        ttk.Label(
            stats_frame,
            textvariable=self.stats_summary_var,
            foreground="#1f3a5f",
            wraplength=880,
            justify=tk.LEFT,
        ).grid(row=0, column=0, sticky=tk.W)
        ttk.Label(
            stats_frame,
            textvariable=self.batch_estimate_var,
            foreground="#555555",
        ).grid(row=1, column=0, sticky=tk.W, pady=(2, 0))

        # ── 3. 翻譯設定與操作（步驟 2）──
        api_frame = ttk.LabelFrame(
            container,
            text="步驟 2：翻譯處理方式（按模組分開送出，並於內容前標註所屬模組）",
            padding=8,
        )
        api_frame.grid(row=2, column=0, sticky=tk.EW, pady=(0, 8))
        api_frame.columnconfigure(1, weight=1)

        ttk.Label(api_frame, text="Gemini API 金鑰：").grid(row=0, column=0, sticky=tk.W, pady=3)
        key_row = ttk.Frame(api_frame)
        key_row.grid(row=0, column=1, sticky=tk.EW, padx=(6, 0), pady=3)
        key_row.columnconfigure(0, weight=1)

        self.api_key_entry = ttk.Entry(key_row, textvariable=self.api_key_var, show="*")
        self.api_key_entry.grid(row=0, column=0, sticky=tk.EW)
        ttk.Checkbutton(
            key_row,
            text="顯示",
            variable=self.show_api_key_var,
            command=self._toggle_api_key_visibility,
        ).grid(row=0, column=1, padx=(6, 0))
        ttk.Button(
            key_row,
            text="Gemini API 金鑰頁",
            command=lambda: webbrowser.open(GEMINI_API_KEYS_URL),
        ).grid(row=0, column=2, padx=(6, 0))
        ttk.Button(
            key_row,
            text="查詢用量／配額",
            command=lambda: webbrowser.open(GEMINI_RATE_LIMIT_URL),
        ).grid(row=0, column=3, padx=(6, 0))

        ttk.Label(
            api_frame,
            text="（API 金鑰僅於程式執行期間保留於記憶體，絕不寫入配置檔或紀錄檔）",
            foreground="#666666",
        ).grid(row=1, column=1, sticky=tk.W, padx=(6, 0))

        ttk.Label(api_frame, text="Gemini 模型：").grid(row=2, column=0, sticky=tk.W, pady=3)
        options_row = ttk.Frame(api_frame)
        options_row.grid(row=2, column=1, sticky=tk.EW, padx=(6, 0), pady=3)

        self.model_combo = ttk.Combobox(
            options_row,
            textvariable=self.model_var,
            values=list(RECOMMENDED_GEMINI_MODELS),
            width=22,
        )
        self.model_combo.pack(side=tk.LEFT)

        ttk.Label(options_row, text="  每批筆數：").pack(side=tk.LEFT, padx=(6, 2))
        ttk.Spinbox(
            options_row, from_=1, to=200, textvariable=self.batch_size_var, width=5
        ).pack(side=tk.LEFT)

        ttk.Label(options_row, text="  單批字元上限：").pack(side=tk.LEFT, padx=(6, 2))
        ttk.Spinbox(
            options_row, from_=200, to=20000, increment=200, textvariable=self.max_chars_var, width=7
        ).pack(side=tk.LEFT)

        ttk.Label(options_row, text="  批次間隔(秒)：").pack(side=tk.LEFT, padx=(6, 2))
        ttk.Spinbox(
            options_row, from_=0, to=120, increment=0.5, textvariable=self.interval_var, width=5
        ).pack(side=tk.LEFT)

        ttk.Checkbutton(
            options_row,
            text="模組內重複字串去重",
            variable=self.deduplicate_var,
        ).pack(side=tk.LEFT, padx=(10, 0))

        ttk.Label(api_frame, text="任務描述補充\n（選填）：").grid(
            row=3, column=0, sticky=tk.NW, pady=(6, 3)
        )
        prompt_wrap = ttk.Frame(api_frame)
        prompt_wrap.grid(row=3, column=1, sticky=tk.EW, padx=(6, 0), pady=(6, 3))
        prompt_wrap.columnconfigure(0, weight=1)

        self.prompt_text = tk.Text(
            prompt_wrap, height=3, wrap=tk.WORD, font=("Microsoft JhengHei UI", 9)
        )
        self.prompt_text.grid(row=0, column=0, sticky=tk.EW)
        ttk.Label(
            prompt_wrap,
            text="範例：此模組包偏向魔法向，專有名詞請留意奇幻風格並維持術語一致。",
            foreground="#666666",
        ).grid(row=1, column=0, sticky=tk.W, pady=(2, 0))

        action_row = ttk.Frame(api_frame)
        action_row.grid(row=4, column=0, columnspan=2, sticky=tk.EW, pady=(8, 0))

        self.translate_button = ttk.Button(
            action_row,
            text="開始翻譯（Gemini API）",
            command=self._start_gemini_translation,
            state=tk.DISABLED,
        )
        self.translate_button.pack(side=tk.LEFT)

        self.cancel_button = ttk.Button(
            action_row,
            text="停止翻譯",
            command=self._request_cancel,
            state=tk.DISABLED,
        )
        self.cancel_button.pack(side=tk.LEFT, padx=(8, 0))

        self.skip_button = ttk.Button(
            action_row,
            text="跳過翻譯（輸出待翻清單）",
            command=self._start_skip_export,
            state=tk.DISABLED,
        )
        self.skip_button.pack(side=tk.LEFT, padx=(12, 0))

        ttk.Button(
            action_row,
            text="儲存配置（不含金鑰）",
            command=self._save_settings_with_notice,
        ).pack(side=tk.RIGHT)

        # ── 4. 進度條 ──
        self.progress_bar = ttk.Progressbar(container, mode="determinate", maximum=100, value=0)
        self.progress_bar.grid(row=3, column=0, sticky=tk.EW, pady=(0, 8))

        # ── 5. 分離式紀錄分頁（build.log / conversion.log / translation.log）──
        self.log_notebook = ttk.Notebook(container)
        self.log_notebook.grid(row=5, column=0, sticky=tk.NSEW)

        self.build_log_text = self._create_log_tab("主流程 (build.log)")
        self.conversion_log_text = self._create_log_tab("繁簡轉換 (conversion.log)")
        self.translation_log_text = self._create_log_tab("翻譯與 API 用量 (translation.log)")

    def _create_log_tab(self, title: str) -> scrolledtext.ScrolledText:
        tab = ttk.Frame(self.log_notebook)
        tab.columnconfigure(0, weight=1)
        tab.rowconfigure(0, weight=1)
        widget = scrolledtext.ScrolledText(
            tab,
            wrap=tk.WORD,
            state=tk.DISABLED,
            font=("Consolas", 9),
        )
        widget.grid(row=0, column=0, sticky=tk.NSEW)
        self.log_notebook.add(tab, text=title)
        return widget

    def _bind_estimate_traces(self) -> None:
        self.batch_size_var.trace_add("write", lambda *_: self._refresh_batch_estimate())
        self.max_chars_var.trace_add("write", lambda *_: self._refresh_batch_estimate())
        self.deduplicate_var.trace_add("write", lambda *_: self._refresh_batch_estimate())

    def _refresh_rules_badge(self) -> None:
        self.rules_badge_var.set(
            f"本機配置：自訂免翻詞彙 {len(self._settings.ignore_terms)} 筆｜"
            f"自訂簡繁轉換規則 {len(self._settings.custom_conversion_rules)} 筆"
        )

    def _collect_current_settings(self) -> AppSettings:
        """從介面讀取非機密設定（嚴格不包含 API 金鑰）。"""
        batch_size = self._settings.api.batch_size
        max_chars = self._settings.api.max_batch_chars
        interval = self._settings.api.request_interval_seconds
        try:
            batch_size = max(1, int(self.batch_size_var.get().strip()))
        except ValueError:
            pass
        try:
            max_chars = max(1, int(self.max_chars_var.get().strip()))
        except ValueError:
            pass
        try:
            interval = max(0.0, float(self.interval_var.get().strip()))
        except ValueError:
            pass

        model = self.model_var.get().strip() or DEFAULT_GEMINI_MODEL
        custom_prompt = self.prompt_text.get("1.0", tk.END).strip()
        return AppSettings(
            api=ApiSettings(
                model=model,
                batch_size=batch_size,
                max_batch_chars=max_chars,
                request_interval_seconds=interval,
                max_retries=self._settings.api.max_retries,
                custom_prompt=custom_prompt,
                deduplicate_within_mod=self.deduplicate_var.get(),
            ),
            update_mode=(self.build_mode_var.get() == "update"),
            mc_version=self.mc_version_var.get().strip() or "1.21.1",
            ignore_terms=list(self._settings.ignore_terms),
            custom_conversion_rules=dict(self._settings.custom_conversion_rules),
        )

    def _save_settings_silent(self) -> bool:
        try:
            self._settings = self._collect_current_settings()
            save_settings(self._settings, self._settings_path)
            self._refresh_rules_badge()
            return True
        except OSError:
            return False

    def _save_settings_with_notice(self) -> None:
        try:
            self._settings = self._collect_current_settings()
            saved_path = save_settings(self._settings, self._settings_path)
            self._refresh_rules_badge()
            messagebox.showinfo(
                "已儲存配置",
                f"已將非機密配置（模型、批次設定、任務描述補充、免翻詞彙、自訂簡繁規則與建置模式）"
                f"儲存至：\n{saved_path}\n\n（API 金鑰未寫入任何檔案）",
            )
        except OSError as exc:
            messagebox.showerror("儲存失敗", f"無法寫入配置檔：\n{exc}")

    def _open_rules_dialog(self) -> None:
        """開啟對話框以編輯並儲存免翻詞彙與自訂簡繁轉換規則。"""
        dialog = tk.Toplevel(self.root)
        dialog.title("免翻詞彙與自訂簡繁轉換規則設定")
        dialog.geometry("620x520")
        dialog.transient(self.root)
        dialog.grab_set()

        wrapper = ttk.Frame(dialog, padding=12)
        wrapper.pack(fill=tk.BOTH, expand=True)
        wrapper.columnconfigure(0, weight=1)
        wrapper.rowconfigure(1, weight=1)
        wrapper.rowconfigure(3, weight=1)

        ttk.Label(
            wrapper,
            text="無須翻譯的內容／詞彙（每行一筆，或以逗號分隔；不分大小寫，已內建 FPS、RF、mB 等常見單位）：",
        ).grid(row=0, column=0, sticky=tk.W, pady=(0, 4))

        ignore_box = scrolledtext.ScrolledText(wrapper, height=8, wrap=tk.WORD, font=("Consolas", 9))
        ignore_box.grid(row=1, column=0, sticky=tk.NSEW, pady=(0, 10))
        ignore_box.insert("1.0", format_ignore_terms_text(self._settings.ignore_terms))

        ttk.Label(
            wrapper,
            text="自訂簡繁轉換規則（每行一條，格式為「來源詞=目標詞」或「來源詞=>目標詞」，# 開頭為註解）：\n"
            "將在 OpenCC (s2twp) 轉換後依最長詞優先套用，且不更動格式碼／佔位符。",
        ).grid(row=2, column=0, sticky=tk.W, pady=(0, 4))

        rules_box = scrolledtext.ScrolledText(wrapper, height=9, wrap=tk.WORD, font=("Consolas", 9))
        rules_box.grid(row=3, column=0, sticky=tk.NSEW, pady=(0, 10))
        rules_box.insert(
            "1.0", format_conversion_rules_text(self._settings.custom_conversion_rules)
        )

        btn_row = ttk.Frame(wrapper)
        btn_row.grid(row=4, column=0, sticky=tk.EW)

        def _apply_and_save() -> None:
            try:
                new_ignore = parse_ignore_terms_text(ignore_box.get("1.0", tk.END))
                new_rules = parse_conversion_rules_text(rules_box.get("1.0", tk.END))
            except ValueError as exc:
                messagebox.showerror("規則格式錯誤", str(exc), parent=dialog)
                return

            self._settings = self._collect_current_settings()
            self._settings.ignore_terms = new_ignore
            self._settings.custom_conversion_rules = new_rules
            try:
                saved_path = save_settings(self._settings, self._settings_path)
            except OSError as exc:
                messagebox.showerror("儲存失敗", f"無法儲存規則：\n{exc}", parent=dialog)
                return

            self._refresh_rules_badge()
            messagebox.showinfo(
                "已更新規則",
                f"已儲存至：\n{saved_path}\n"
                f"免翻詞彙：{len(new_ignore)} 筆｜自訂簡繁規則：{len(new_rules)} 筆",
                parent=dialog,
            )
            dialog.destroy()

        ttk.Button(btn_row, text="套用並儲存", command=_apply_and_save).pack(side=tk.RIGHT)
        ttk.Button(btn_row, text="取消", command=dialog.destroy).pack(side=tk.RIGHT, padx=(0, 8))

    def _open_config_dir(self) -> None:
        config_dir = self._settings_path.parent if self._settings_path else CONFIG_DIR
        _open_directory_in_os(config_dir)

    def _check_dependencies_notice(self) -> None:
        if not is_opencc_available():
            self._append_log(
                self.conversion_log_text,
                "[提示] 尚未偵測到 opencc-python-reimplemented。"
                "5-1、5-3 與 5-4 流程仍可運作；若需執行 5-2（zh_cn -> zh_tw 簡繁轉換），"
                "請先執行：pip install opencc-python-reimplemented",
            )

    def _toggle_api_key_visibility(self) -> None:
        self.api_key_entry.configure(show="" if self.show_api_key_var.get() else "*")

    def _browse_mods_dir(self) -> None:
        selected = filedialog.askdirectory(title="選擇 Minecraft 模組資料夾")
        if selected:
            self.mods_dir_var.set(selected)

    def _browse_output_dir(self) -> None:
        selected = filedialog.askdirectory(title="選擇資源包輸出資料夾")
        if selected:
            self.output_dir_var.set(selected)

    def _on_version_changed(self, _event: tk.Event[Any] | None = None) -> None:
        version = self.mc_version_var.get()
        if version in self.pack_formats:
            value = self.pack_formats[version]
            self.pack_format_var.set(str(value))
            self.format_hint_var.set(f"（對應 {version} 預設值：{value}，可手動覆寫）")

    def _on_pack_format_edited(self, _event: tk.Event[Any] | None = None) -> None:
        version = self.mc_version_var.get()
        expected = self.pack_formats.get(version)
        current_text = self.pack_format_var.get().strip()
        if expected is not None and current_text == str(expected):
            self.format_hint_var.set(f"（對應 {version} 預設值：{expected}，可手動覆寫）")
        else:
            self.format_hint_var.set("（已手動覆寫 pack_format）")

    def _parse_pack_format(self) -> int:
        raw_value = self.pack_format_var.get().strip()
        try:
            parsed = int(raw_value)
        except ValueError as exc:
            raise ValueError(f"pack_format 必須為正整數，目前輸入為：{raw_value!r}") from exc
        if parsed < 1:
            raise ValueError(f"pack_format 必須大於或等於 1，目前輸入為：{parsed}")
        return parsed

    def _parse_translation_settings(self) -> tuple[int, int, float]:
        try:
            batch_size = int(self.batch_size_var.get().strip())
        except ValueError as exc:
            raise ValueError("每批筆數必須為正整數。") from exc
        if batch_size < 1:
            raise ValueError("每批筆數必須大於或等於 1。")

        try:
            max_chars = int(self.max_chars_var.get().strip())
        except ValueError as exc:
            raise ValueError("單批字元上限必須為正整數。") from exc
        if max_chars < 1:
            raise ValueError("單批字元上限必須大於或等於 1。")

        try:
            interval = float(self.interval_var.get().strip())
        except ValueError as exc:
            raise ValueError("批次間隔秒數必須為數字。") from exc
        if interval < 0:
            raise ValueError("批次間隔秒數不可為負數。")

        return batch_size, max_chars, interval

    def _is_busy(self) -> bool:
        return self._worker_thread is not None and self._worker_thread.is_alive()

    def _set_controls_state(self, *, busy: bool) -> None:
        if busy:
            self.scan_button.configure(state=tk.DISABLED)
            self.translate_button.configure(state=tk.DISABLED)
            self.skip_button.configure(state=tk.DISABLED)
            return

        self.scan_button.configure(state=tk.NORMAL)
        self.cancel_button.configure(state=tk.DISABLED)
        has_prepared = self._prepared_build is not None
        has_pending = has_prepared and self._prepared_build.has_pending_translations  # type: ignore[union-attr]
        self.translate_button.configure(state=tk.NORMAL if has_pending else tk.DISABLED)
        self.skip_button.configure(state=tk.NORMAL if has_pending else tk.DISABLED)

    def _refresh_batch_estimate(self) -> None:
        prepared = self._prepared_build
        if prepared is None or not prepared.has_pending_translations:
            self.batch_estimate_var.set("")
            return
        try:
            batch_size, max_chars, interval = self._parse_translation_settings()
        except ValueError:
            self.batch_estimate_var.set("請輸入有效的每批筆數、單批字元上限與批次間隔秒數。")
            return

        deduplicate = self.deduplicate_var.get()
        stats = prepared.stats
        est_batches = stats.estimate_batches(
            max_items=batch_size,
            max_chars=max_chars,
            deduplicate=deduplicate,
            plans=prepared.pending_plans,
        )
        est_wait = max(est_batches - 1, 0) * interval
        self.batch_estimate_var.set(
            f"預估 API 請求批次數：約 {est_batches} 批（按模組分開送出，{'啟用' if deduplicate else '停用'}模組內去重）"
            f"｜預估排隊等待時間：約 {est_wait:.0f} 秒（不含 API 回應耗時）"
        )

    def _start_scan(self) -> None:
        if self._is_busy():
            return

        mods_text = self.mods_dir_var.get().strip()
        output_text = self.output_dir_var.get().strip()
        if not mods_text:
            messagebox.showwarning("缺少路徑", "請先選擇模組資料夾（.jar）。")
            return
        if not output_text:
            messagebox.showwarning("缺少路徑", "請先選擇輸出結果資料夾。")
            return

        mods_dir = Path(mods_text)
        output_dir = Path(output_text)
        if not mods_dir.is_dir():
            messagebox.showerror("路徑無效", f"找不到指定的模組資料夾：\n{mods_dir}")
            return

        try:
            pack_format = self._parse_pack_format()
        except ValueError as exc:
            messagebox.showerror("版本格式無效", str(exc))
            return

        update_mode = self.build_mode_var.get() == "update"
        self._save_settings_silent()

        self._prepared_build = None
        self._clear_all_logs()
        self.stats_summary_var.set("掃描與繁簡轉換進行中，請稍候…")
        self.batch_estimate_var.set("")
        self.progress_bar.configure(value=0, maximum=100)
        self.status_var.set(
            "階段一（更新模式）：掃描與比對中…" if update_mode else "階段一：掃描與繁簡轉換中…"
        )
        self._active_log_paths = {
            "build": output_dir / BUILD_LOG_FILENAME,
            "conversion": output_dir / CONVERSION_LOG_FILENAME,
            "translation": output_dir / TRANSLATION_LOG_FILENAME,
        }
        self._set_controls_state(busy=True)
        self.log_notebook.select(0)

        ignore_terms = list(self._settings.ignore_terms)
        custom_rules = dict(self._settings.custom_conversion_rules)

        self._worker_thread = threading.Thread(
            target=self._run_scan_worker,
            args=(mods_dir, output_dir, pack_format, update_mode, ignore_terms, custom_rules),
            daemon=True,
        )
        self._worker_thread.start()

    def _run_scan_worker(
        self,
        mods_dir: Path,
        output_dir: Path,
        pack_format: int,
        update_mode: bool,
        ignore_terms: list[str],
        custom_rules: dict[str, str],
    ) -> None:
        try:
            pipeline = TranslationPipeline(
                ignore_terms=ignore_terms,
                custom_conversion_rules=custom_rules,
            )
            prepared = pipeline.scan_and_prepare(
                mods_dir=mods_dir,
                output_dir=output_dir,
                pack_format=pack_format,
                update_mode=update_mode,
                progress_callback=lambda current, total, msg: self._event_queue.put(
                    ("progress", (current, total, msg))
                ),
                build_log_callback=lambda line: self._event_queue.put(("log_build", line)),
                conversion_log_callback=lambda line: self._event_queue.put(
                    ("log_conversion", line)
                ),
            )
            self._event_queue.put(("scan_done", prepared))
        except Exception as exc:  # noqa: BLE001 — 安全傳回主執行緒顯示
            self._event_queue.put(("error", f"{type(exc).__name__}: {exc}"))

    def _start_gemini_translation(self) -> None:
        if self._is_busy() or self._prepared_build is None:
            return
        if not self._prepared_build.has_pending_translations:
            messagebox.showinfo("無待翻譯項目", "所有語言檔皆已完整，無須呼叫 API 翻譯。")
            return

        api_key = self.api_key_var.get().strip()
        if not api_key:
            messagebox.showwarning("缺少 API 金鑰", "請先輸入 Gemini API 金鑰，或改選「跳過翻譯」。")
            return

        model = self.model_var.get().strip()
        if not model:
            messagebox.showwarning("缺少模型名稱", "請選擇或輸入 Gemini 模型名稱。")
            return

        try:
            batch_size, max_chars, interval = self._parse_translation_settings()
        except ValueError as exc:
            messagebox.showerror("翻譯參數無效", str(exc))
            return

        custom_prompt = self.prompt_text.get("1.0", tk.END).strip()
        deduplicate = self.deduplicate_var.get()
        self._save_settings_silent()

        try:
            self._cancel_event = threading.Event()
            translator = GeminiTranslator(
                api_key=api_key,
                model=model,
                batch_size=batch_size,
                max_batch_chars=max_chars,
                request_interval_seconds=interval,
                max_retries=self._settings.api.max_retries,
                custom_prompt=custom_prompt,
                cancel_event=self._cancel_event,
            )
        except ValueError as exc:
            messagebox.showerror("設定錯誤", str(exc))
            return

        self._clear_log(self.translation_log_text)
        self.progress_bar.configure(value=0, maximum=100)
        self.status_var.set("階段二：Gemini API 按模組分批翻譯中…")
        self._set_controls_state(busy=True)
        self.cancel_button.configure(state=tk.NORMAL)
        self.log_notebook.select(2)

        prepared = self._prepared_build
        self._worker_thread = threading.Thread(
            target=self._run_translation_worker,
            args=(prepared, translator, deduplicate),
            daemon=True,
        )
        self._worker_thread.start()

    def _run_translation_worker(
        self,
        prepared: PreparedBuild,
        translator: GeminiTranslator,
        deduplicate: bool,
    ) -> None:
        try:
            pipeline = TranslationPipeline(
                ignore_terms=self._settings.ignore_terms,
                custom_conversion_rules=self._settings.custom_conversion_rules,
            )
            summary = pipeline.run_translation(
                prepared=prepared,
                translator=translator,
                deduplicate=deduplicate,
                progress_callback=lambda current, total, msg: self._event_queue.put(
                    ("progress", (current, total, msg))
                ),
                build_log_callback=lambda line: self._event_queue.put(("log_build", line)),
                translation_log_callback=lambda line: self._event_queue.put(
                    ("log_translation", line)
                ),
            )
            self._event_queue.put(("translate_done", summary))
        except Exception as exc:  # noqa: BLE001 — 安全傳回主執行緒顯示
            self._event_queue.put(("error", f"{type(exc).__name__}: {exc}"))

    def _request_cancel(self) -> None:
        if self._cancel_event is not None:
            self._cancel_event.set()
            self.cancel_button.configure(state=tk.DISABLED)
            self.status_var.set("正在停止翻譯（等待目前請求結束）…")

    def _start_skip_export(self) -> None:
        if self._is_busy() or self._prepared_build is None:
            return

        self._clear_log(self.translation_log_text)
        self.status_var.set("階段二：跳過翻譯，輸出未翻譯清單中…")
        self._set_controls_state(busy=True)
        self.log_notebook.select(2)

        prepared = self._prepared_build
        self._worker_thread = threading.Thread(
            target=self._run_skip_worker,
            args=(prepared,),
            daemon=True,
        )
        self._worker_thread.start()

    def _run_skip_worker(self, prepared: PreparedBuild) -> None:
        try:
            pipeline = TranslationPipeline()
            summary = pipeline.export_untranslated(
                prepared=prepared,
                build_log_callback=lambda line: self._event_queue.put(("log_build", line)),
                translation_log_callback=lambda line: self._event_queue.put(
                    ("log_translation", line)
                ),
            )
            self._event_queue.put(("skip_done", summary))
        except Exception as exc:  # noqa: BLE001 — 安全傳回主執行緒顯示
            self._event_queue.put(("error", f"{type(exc).__name__}: {exc}"))

    def _poll_events(self) -> None:
        try:
            while True:
                event_type, payload = self._event_queue.get_nowait()
                if event_type == "log_build":
                    self._append_log(self.build_log_text, str(payload))
                elif event_type == "log_conversion":
                    self._append_log(self.conversion_log_text, str(payload))
                elif event_type == "log_translation":
                    self._append_log(self.translation_log_text, str(payload))
                elif event_type == "progress":
                    current, total, message = payload
                    percent = (current / total * 100.0) if total > 0 else 0.0
                    self.progress_bar.configure(value=percent)
                    self.status_var.set(message)
                elif event_type == "scan_done":
                    self._handle_scan_done(payload)
                elif event_type == "translate_done":
                    self._handle_translate_done(payload)
                elif event_type == "skip_done":
                    self._handle_skip_done(payload)
                elif event_type == "error":
                    self._set_controls_state(busy=False)
                    self.status_var.set("發生錯誤")
                    self._append_log(self.build_log_text, f"[錯誤] {payload}")
                    messagebox.showerror("處理失敗", str(payload))
        except queue.Empty:
            pass
        finally:
            self.root.after(100, self._poll_events)

    def _handle_scan_done(self, prepared: PreparedBuild) -> None:
        self._prepared_build = prepared
        self._active_log_paths = {
            "build": prepared.build_log_path,
            "conversion": prepared.conversion_log_path,
            "translation": prepared.translation_log_path,
        }
        self.progress_bar.configure(value=100)
        self._set_controls_state(busy=False)

        update_prefix = ""
        if prepared.update_mode:
            update_prefix = (
                f"【更新模式】沿用既有輸出 {prepared.reused_existing_entries} 筆"
                f"（模組補回 {prepared.supplemented_from_jar_entries} 筆）｜"
            )

        stats = prepared.stats
        if not prepared.has_pending_translations:
            self.stats_summary_var.set(
                f"{update_prefix}掃描完成！共處理 {prepared.processed_jars}/{prepared.total_jars} 個模組，"
                f"繁簡轉換 {prepared.converted_namespaces} 個命名空間（變動 {prepared.converted_entries} 筆，"
                f"自訂規則替換 {prepared.custom_rule_replacements} 次）。"
                "所有有效語言檔皆已完成輸出，無待翻譯項目！"
            )
            self.batch_estimate_var.set("")
            self.status_var.set("完成：無待翻譯項目")
            messagebox.showinfo(
                "掃描完成",
                f"所有模組皆已完成處理，無須額外翻譯！\n\n"
                f"輸出資料夾：{prepared.output_dir}\n"
                f"繁簡轉換命名空間：{prepared.converted_namespaces}\n"
                f"沿用既有譯文：{prepared.reused_existing_entries} 筆\n"
                f"紀錄檔：{prepared.build_log_path.name} / {prepared.conversion_log_path.name}",
            )
            return

        self.stats_summary_var.set(
            f"{update_prefix}待翻譯模組（Namespace）：{stats.namespace_count} 個 ｜ "
            f"預計送出條目（行數）：{stats.total_entries} 筆（模組內去重後 {stats.unique_entries} 筆，"
            f"節省 {stats.duplicate_entries_saved} 筆）\n"
            f"英文單詞數：{stats.total_words} 詞（去重後 {stats.unique_words} 詞） ｜ "
            f"字元數：{stats.total_chars} 字元（去重後 {stats.unique_chars} 字元） ｜ "
            f"已完成繁簡轉換：{prepared.converted_namespaces} 個（自訂規則替換 {prepared.custom_rule_replacements} 次）"
        )
        self._refresh_batch_estimate()
        self.status_var.set("掃描完成 — 請選擇「開始翻譯」或「跳過翻譯」")

    def _handle_translate_done(self, summary: PipelineSummary) -> None:
        self.progress_bar.configure(value=100)
        self._set_controls_state(busy=False)
        status_label = "已取消（保留部分結果）" if summary.translation_cancelled else "翻譯完成"
        self.status_var.set(
            f"{status_label}：補齊/翻譯 {summary.total_patched_entries} 筆，"
            f"Token 總計={summary.api_total_tokens}"
        )
        messagebox.showinfo(
            status_label,
            f"資源包已輸出至：\n{summary.output_dir}\n\n"
            f"pack_format：{summary.pack_format}\n"
            f"補齊/翻譯條目：{summary.total_patched_entries}\n"
            f"沿用既有輸出譯文：{summary.reused_existing_entries}\n"
            f"API Token 用量：輸入 {summary.api_prompt_tokens} / 輸出 {summary.api_candidates_tokens} / 總計 {summary.api_total_tokens}\n"
            f"紀錄檔：build.log、conversion.log、translation.log",
        )

    def _handle_skip_done(self, summary: PipelineSummary) -> None:
        self.progress_bar.configure(value=100)
        self._set_controls_state(busy=False)
        self.status_var.set("完成：已跳過翻譯並輸出未翻譯清單")
        list_path_text = str(summary.untranslated_list_path) if summary.untranslated_list_path else "無"
        messagebox.showinfo(
            "已跳過翻譯",
            f"已保留所有完整與繁簡轉換之語言檔，並匯出未翻譯清單：\n{list_path_text}\n\n"
            f"輸出資料夾：{summary.output_dir}\n"
            f"沿用既有輸出譯文：{summary.reused_existing_entries}\n"
            f"紀錄檔：build.log、conversion.log、translation.log",
        )

    def _open_output_dir(self) -> None:
        output_text = self.output_dir_var.get().strip()
        if not output_text:
            messagebox.showinfo("提示", "尚未指定輸出結果資料夾。")
            return
        output_dir = Path(output_text)
        if not output_dir.exists():
            messagebox.showwarning("找不到資料夾", f"輸出資料夾尚未建立：\n{output_dir}")
            return
        _open_directory_in_os(output_dir)

    def _view_current_log(self) -> None:
        current_tab = self.log_notebook.index(self.log_notebook.select())
        key_map = {0: "build", 1: "conversion", 2: "translation"}
        filename_map = {
            0: BUILD_LOG_FILENAME,
            1: CONVERSION_LOG_FILENAME,
            2: TRANSLATION_LOG_FILENAME,
        }
        log_key = key_map.get(current_tab, "build")
        log_path = self._active_log_paths.get(log_key)
        if log_path is None:
            output_text = self.output_dir_var.get().strip()
            if output_text:
                log_path = Path(output_text) / filename_map.get(current_tab, BUILD_LOG_FILENAME)

        if log_path is None or not log_path.exists():
            messagebox.showinfo("找不到紀錄檔", "尚未產生對應的紀錄檔，請先執行相關步驟。")
            return

        content = log_path.read_text(encoding="utf-8", errors="replace")
        viewer = tk.Toplevel(self.root)
        viewer.title(f"查看 Log — {log_path}")
        viewer.geometry("820x500")

        text_widget = scrolledtext.ScrolledText(viewer, wrap=tk.WORD, font=("Consolas", 9))
        text_widget.pack(fill=tk.BOTH, expand=True, padx=10, pady=10)
        text_widget.insert(tk.END, content)
        text_widget.configure(state=tk.DISABLED)

    def _append_log(self, widget: scrolledtext.ScrolledText, line: str) -> None:
        widget.configure(state=tk.NORMAL)
        widget.insert(tk.END, line + "\n")
        widget.see(tk.END)
        widget.configure(state=tk.DISABLED)

    def _clear_log(self, widget: scrolledtext.ScrolledText) -> None:
        widget.configure(state=tk.NORMAL)
        widget.delete("1.0", tk.END)
        widget.configure(state=tk.DISABLED)

    def _clear_all_logs(self) -> None:
        self._clear_log(self.build_log_text)
        self._clear_log(self.conversion_log_text)
        self._clear_log(self.translation_log_text)

    def _on_close(self) -> None:
        if self._cancel_event is not None:
            self._cancel_event.set()
        self._save_settings_silent()
        # 關閉視窗時清除記憶體中的 API 金鑰
        self.api_key_var.set("")
        self.root.destroy()


def launch_gui() -> None:
    """啟動 tkinter 桌面操作介面。"""
    root = tk.Tk()
    PackagerGuiApp(root)
    root.mainloop()
