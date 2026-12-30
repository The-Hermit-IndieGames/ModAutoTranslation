# Minecraft 模組繁體中文資源包建置工具

從 Minecraft 模組 `.jar` 唯讀擷取語言檔，檢查繁體中文翻譯完整性、將簡體中文轉為台灣繁體，並產生可使用的資源包。待翻譯項目會先暫存，讓使用者確認統計後再選擇呼叫 Gemini API，或匯出清單供手動處理。

## 功能

- 掃描指定資料夾第一層的 `.jar` 檔案，依封存檔內的 `assets/<namespace>/lang/` 路徑辨識語言檔；同一個 `.jar` 可處理多個 namespace。
- 不修改來源 `.jar`，並驗證 namespace 以避免不安全路徑。
- 依序使用 `zh_tw.json`、`zh_cn.json`、`en_us.json` 作為翻譯來源。`zh_cn` 使用 OpenCC `s2twp` 轉換；缺少的翻譯暫存至翻譯階段。
- 以鍵集合差異、空值、英文原文候選及格式碼／佔位符檢查完整性，不只比較條目數量。
- 翻譯前顯示待翻譯條目數、跨模組去重後筆數、英文單詞數、字元數及預估批次與等待時間。
- Gemini 翻譯支援分批、字元數限制、跨模組重複字串去重、批次間隔、重試與取消；使用數字 ID 和本地化字串的緊湊格式送出，完成後還原原始鍵名。
- 也提供不呼叫外部 API 的標記 Stub 模式，以及匯出待翻譯清單的跳過模式。
- 分別記錄主流程、簡繁轉換及翻譯／API 用量。

## 環境需求與安裝

- Python 3.10 或更新版本
- OpenCC 簡繁轉換套件（專案需求檔會安裝）

在 Windows PowerShell 執行：

```powershell
cd .\mc_zh_tw_packager
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
```

## 啟動桌面介面

在 `mc_zh_tw_packager` 資料夾中執行：

```powershell
python -m src.main
```

也可以使用 `python -m src.main --gui` 明確啟動 GUI。操作順序：

1. 選擇包含 `.jar` 的模組資料夾及輸出資料夾，設定 Minecraft 版本與 `pack_format`。版本預設對照表位於 `config/pack_formats.json`，也可手動覆寫格式值。
2. 按「開始掃描與繁簡轉換」。掃描期間不呼叫翻譯 API；完成後介面會顯示待翻譯統計。
3. 選擇「開始翻譯（Gemini API）」或「跳過翻譯（輸出待翻清單）」。Gemini 模式可設定模型、每批筆數、單批字元上限、批次間隔、跨模組去重及選填的任務風格描述。

GUI 的 Gemini API 金鑰欄位只在程式執行期間保留於記憶體，視窗關閉時清除，不寫入輸出檔案或紀錄檔。若不希望傳送翻譯資料至雲端，請選擇跳過翻譯。

## 命令列使用

以下範例均在 `mc_zh_tw_packager` 資料夾中執行。掃描、轉換及翻譯（預設為標記 Stub）：

```powershell
python -m src.main --mods-dir "C:\Minecraft\mods" --output-dir "C:\Minecraft\resourcepacks\zh_tw" --mc-version 1.21.1
```

可用 `--pack-format` 覆寫版本對照值。`--mode` 可選：

- `stub`：預設模式，不呼叫外部 API，將待翻譯文字加上 `[TODO_TW]` 標記。
- `skip`：不執行翻譯，輸出未翻譯清單。
- `gemini`：使用 Gemini API 翻譯。

Gemini API 金鑰請透過環境變數提供，不要寫入程式碼或放在命令列參數中：

```powershell
$env:GEMINI_API_KEY = "<your-gemini-api-key>"
python -m src.main --mods-dir "C:\Minecraft\mods" --output-dir "C:\Minecraft\resourcepacks\zh_tw" --mc-version 1.21.1 --mode gemini
```

常用參數：

| 參數 | 說明 | 預設值 |
| --- | --- | --- |
| `--mc-version` | Minecraft 版本，依 `config/pack_formats.json` 取得格式值 | `1.21.1` |
| `--pack-format` | 手動指定正整數格式值，優先於版本設定 | — |
| `--description` | `pack.mcmeta` 的資源包說明 | 專案預設說明 |
| `--batch-size` | 每批最大條目數 | `40` |
| `--max-batch-chars` | Gemini 每批最大來源文字字元數 | `3000` |
| `--request-interval` | Gemini 批次間等待秒數 | `4.0` |
| `--gemini-model` | Gemini 模型名稱 | `gemini-3.5-flash-lite` |
| `--gemini-api-key-env` | 存放 API 金鑰的環境變數名稱 | `GEMINI_API_KEY` |
| `--prompt-note` | 補充翻譯任務描述或風格指引 | 空白 |
| `--deduplicate` / `--no-deduplicate` | 是否跨模組重複字串去重 | Gemini 開啟、Stub 關閉 |

查看完整選項：

```powershell
python -m src.main --help
```

## 輸出內容

輸出資料夾會包含資源包描述、處理紀錄，以及已完成或已轉換的語言檔：

```text
<output-dir>/
├── pack.mcmeta
├── build.log
├── conversion.log
├── translation.log
├── untranslated_entries.json   # 僅跳過翻譯時輸出
└── assets/
    └── <namespace>/
        └── lang/
            └── zh_tw.json
```

跳過翻譯時，`untranslated_entries.json` 會列出待翻譯項目及統計資料，方便人工或其他工具後續處理。對於只有英文檔的 namespace，跳過時不會輸出全英文的 `zh_tw.json`；有現存繁體檔或簡體轉換結果的 namespace 則保留已處理的基礎內容。

- `build.log`：掃描、namespace 狀態、跳過原因及整體摘要。
- `conversion.log`：簡體轉繁體的轉換作業與結果。
- `translation.log`：翻譯、跳過清單、格式警告及 Gemini API 用量。

Gemini API 回應若包含用量資料，紀錄會列出每批及累計輸入／輸出 Token；剩餘配額僅在 API 回應提供相關標頭時可記錄，否則請至 Google AI Studio 查看。API 金鑰不應出現在任何輸出或紀錄中。

## 測試

在 `mc_zh_tw_packager` 資料夾安裝開發相依套件後執行：

```powershell
python -m pip install -e ".[dev]"
python -m pytest
```

Gemini API 測試使用模擬 HTTP 回應，不需要實際 API 金鑰或網路呼叫。
