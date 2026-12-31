"""程式入口：支援無參數啟動 GUI，或透過 CLI 參數執行兩階段／批次建置。"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import sys

from src.config_store import load_settings
from src.packer import DEFAULT_PACK_DESCRIPTION, load_pack_formats
from src.pipeline import TranslationPipeline
from src.translator import GeminiTranslator, MarkerStubTranslator


def build_argument_parser() -> argparse.ArgumentParser:
    """建立命令列參數解析器。"""
    parser = argparse.ArgumentParser(
        prog="mc-zh-tw-packager",
        description="Minecraft 模組繁體中文資源包自動建置工具（唯讀掃描、完整性檢查、簡繁轉換與 Gemini API 分批翻譯）",
    )
    parser.add_argument(
        "--gui",
        action="store_true",
        help="啟動桌面圖形操作介面（未提供任何 CLI 路徑參數時為預設行為）",
    )
    parser.add_argument(
        "--mods-dir",
        type=Path,
        help="Minecraft 模組資料夾路徑（包含 .jar 檔）",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        help="資源包輸出結果資料夾路徑",
    )
    parser.add_argument(
        "--mc-version",
        type=str,
        default=None,
        help="Minecraft 版本（依據 config/pack_formats.json 決定 pack_format，未指定時採用本機配置預設值）",
    )
    parser.add_argument(
        "--update",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="啟用更新模式：優先比對並沿用輸出資料夾既有 zh_tw.json 以減少翻譯需求",
    )
    parser.add_argument(
        "--pack-format",
        type=int,
        default=None,
        help="手動覆寫 pack.mcmeta 的 pack_format 正整數（優先於 --mc-version）",
    )
    parser.add_argument(
        "--pack-formats-config",
        type=Path,
        default=None,
        help="自訂 pack_formats.json 設定檔路徑",
    )
    parser.add_argument(
        "--settings-config",
        type=Path,
        default=None,
        help="自訂 user_settings.json 設定檔路徑（預設：config/user_settings.json）",
    )
    parser.add_argument(
        "--description",
        type=str,
        default=DEFAULT_PACK_DESCRIPTION,
        help="寫入 pack.mcmeta 的資源包說明文字",
    )
    parser.add_argument(
        "--mode",
        choices=("stub", "skip", "gemini"),
        default="stub",
        help="翻譯模式：stub（標記測試，預設）、skip（跳過並輸出未翻譯清單）、gemini（呼叫 Gemini API）",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=None,
        help="翻譯介面每批最大筆數（預設沿用 user_settings.json）",
    )
    parser.add_argument(
        "--max-batch-chars",
        type=int,
        default=None,
        help="Gemini API 單批最大字元數（預設沿用 user_settings.json）",
    )
    parser.add_argument(
        "--request-interval",
        type=float,
        default=None,
        help="Gemini API 批次間等待秒數（預設沿用 user_settings.json）",
    )
    parser.add_argument(
        "--gemini-model",
        type=str,
        default=None,
        help="Gemini 模型名稱（預設沿用 user_settings.json）",
    )
    parser.add_argument(
        "--gemini-api-key-env",
        type=str,
        default="GEMINI_API_KEY",
        help="讀取 Gemini API 金鑰的環境變數名稱（預設：GEMINI_API_KEY；請勿將金鑰寫死於腳本或命令列參數）",
    )
    parser.add_argument(
        "--prompt-note",
        type=str,
        default=None,
        help="補充翻譯任務描述與風格指引（預設沿用 user_settings.json）",
    )
    parser.add_argument(
        "--deduplicate",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="是否啟用模組內重複字串去重（gemini 模式預設依配置，stub 模式預設關閉）",
    )
    parser.add_argument(
        "--marker-prefix",
        type=str,
        default="[TODO_TW] ",
        help="MarkerStubTranslator 的待翻譯標記前綴（預設：'[TODO_TW] '）",
    )
    return parser


def resolve_pack_format(
    *,
    mc_version: str,
    override_pack_format: int | None,
    config_path: Path | None = None,
) -> int:
    """依據手動覆寫或版本對照表決定最終的 `pack_format`。"""
    if override_pack_format is not None:
        if override_pack_format < 1:
            raise ValueError(f"--pack-format 必須為正整數，實際為 {override_pack_format}")
        return override_pack_format

    pack_formats = load_pack_formats(config_path)
    if mc_version not in pack_formats:
        supported = ", ".join(pack_formats.keys())
        raise ValueError(
            f"版本對照表中找不到 Minecraft 版本 {mc_version!r}。"
            f"支援版本：{supported}（或改用 --pack-format 手動指定）"
        )
    return pack_formats[mc_version]


def _configure_standard_streams() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            reconfigure(encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    """主入口函式，回傳程序結束碼（0 代表成功）。"""
    _configure_standard_streams()
    parser = build_argument_parser()
    args = parser.parse_args(argv)

    # 未指定任何 CLI 路徑參數或明確指定 --gui 時，啟動 GUI
    if args.gui or (args.mods_dir is None and args.output_dir is None):
        from src.gui import launch_gui

        launch_gui()
        return 0

    if args.mods_dir is None or args.output_dir is None:
        parser.error("使用 CLI 模式時必須同時指定 --mods-dir 與 --output-dir。")

    try:
        settings = load_settings(args.settings_config)
        mc_version = args.mc_version if args.mc_version is not None else settings.mc_version
        update_mode = settings.update_mode if args.update is None else args.update
        batch_size = args.batch_size if args.batch_size is not None else settings.api.batch_size
        max_batch_chars = (
            args.max_batch_chars if args.max_batch_chars is not None else settings.api.max_batch_chars
        )
        request_interval = (
            args.request_interval
            if args.request_interval is not None
            else settings.api.request_interval_seconds
        )
        gemini_model = args.gemini_model if args.gemini_model is not None else settings.api.model
        prompt_note = args.prompt_note if args.prompt_note is not None else settings.api.custom_prompt

        pack_format = resolve_pack_format(
            mc_version=mc_version,
            override_pack_format=args.pack_format,
            config_path=args.pack_formats_config,
        )
        pipeline = TranslationPipeline(
            ignore_terms=settings.ignore_terms,
            custom_conversion_rules=settings.custom_conversion_rules,
        )
        prepared = pipeline.scan_and_prepare(
            mods_dir=args.mods_dir,
            output_dir=args.output_dir,
            pack_format=pack_format,
            description=args.description,
            update_mode=update_mode,
            build_log_callback=print,
            conversion_log_callback=print,
        )

        if args.mode == "skip":
            summary = pipeline.export_untranslated(
                prepared=prepared,
                build_log_callback=print,
                translation_log_callback=print,
            )
        elif args.mode == "gemini":
            api_key = os.environ.get(args.gemini_api_key_env, "").strip()
            if not api_key:
                raise ValueError(
                    f"找不到環境變數 {args.gemini_api_key_env!r} 中的 Gemini API 金鑰。"
                    "請先設定環境變數，或改用 --mode skip / --mode stub。"
                )
            translator = GeminiTranslator(
                api_key=api_key,
                model=gemini_model,
                batch_size=batch_size,
                max_batch_chars=max_batch_chars,
                request_interval_seconds=request_interval,
                max_retries=settings.api.max_retries,
                custom_prompt=prompt_note,
            )
            deduplicate = (
                settings.api.deduplicate_within_mod if args.deduplicate is None else args.deduplicate
            )
            summary = pipeline.run_translation(
                prepared=prepared,
                translator=translator,
                deduplicate=deduplicate,
                build_log_callback=print,
                translation_log_callback=print,
            )
        else:
            translator = MarkerStubTranslator(
                marker_prefix=args.marker_prefix,
                batch_size=batch_size,
            )
            deduplicate = False if args.deduplicate is None else args.deduplicate
            summary = pipeline.run_translation(
                prepared=prepared,
                translator=translator,
                deduplicate=deduplicate,
                build_log_callback=print,
                translation_log_callback=print,
            )
    except Exception as exc:  # noqa: BLE001 — CLI 入口友善輸出錯誤訊息
        print(f"[ERROR] {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    print(
        f"建置摘要：總模組={summary.total_jars}, 已處理={summary.processed_jars}, "
        f"跳過={summary.skipped_jars}, 補齊/翻譯條目={summary.total_patched_entries}, "
        f"pack_format={summary.pack_format}, 狀態={summary.status_counts()}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
