# Minecraft 模組繁體中文資源包自動建置工具

## 1. 專案目標
使用 **Python** 建立一套自動化工具，從指定的 Minecraft 模組資料夾（`.jar` 檔）中以**唯讀方式**擷取本地化語言檔（`assets/<namespace>/lang/*.json`），依序執行繁體中文檢查、簡繁轉換（`OpenCC` `s2twp`）、缺漏比對與**隔離式翻譯介面**，最終輸出符合 Minecraft 資源包規範的目錄結構與 `build.log`。

本階段優先完成：
1. 核心檔案掃描、副本輸出、完整性檢查、簡繁轉換。
2. 翻譯模組獨立隔離（`translator.py`），先以「打標記回傳」作為 Mock/Stub 完成單元測試，暫不綁定特定雲端或本機 LLM。
3. 簡易桌面操作介面（GUI，建議 `tkinter`），支援選擇模組資料夾、輸出資料夾與 Minecraft 版本對應之 `pack_format`。

---

## 2. 建議專案結構

```text
mc_zh_tw_packager/
├── pyproject.toml / requirements.txt
├── config/
│   └── pack_formats.json              # Minecraft 版本 -> pack_format 對照表
├── src/
│   ├── __init__.py
│   ├── main.py                        # CLI 入口與 GUI 啟動入口
│   ├── gui.py                         # 簡易操作介面 (tkinter)
│   ├── scanner.py                     # .jar 唯讀掃描、解析真實 namespace 與 lang 路徑
│   ├── checker.py                     # 鍵集合比對、空值/未翻偵測、格式碼保護檢查
│   ├── translator.py                  # 隔離的翻譯介面（含 Mock/標記回傳實作、未來可替換 LLM）
│   ├── packer.py                      # pack.mcmeta 產生、副本寫入、build.log 紀錄
│   └── pipeline.py                    # 串接 5-1 ~ 5-4 流程的主控管線
└── tests/
    ├── test_scanner.py
    ├── test_checker.py
    ├── test_translator_stub.py
    └── test_pipeline.py

```

---

## 3. 核心設計與防呆要求

### 3.1 唯讀安全與副本原則

* 全程使用 `zipfile.ZipFile(jar_path, "r")` 開啟 `.jar`，**絕不修改或回寫原始模組檔**。
* 所有輸出皆寫入 `[輸出結果資料夾]/assets/<namespace>/lang/zh_tw.json`。
* 每次執行建立/更新 `[輸出結果資料夾]/build.log`（UTF-8），記錄處理狀態、跳過原因、缺漏鍵數與例外堆疊。

### 3.2 模組 ID（Namespace）解析

* **不可只靠 `.jar` 檔名猜測**。
* 掃描封存檔內符合 `^assets/([^/]+)/lang/(en_us|zh_cn|zh_tw)\.json$` 的路徑，以擷取到的 `<namespace>` 為準。
* 若同一 `.jar` 包含多個 `<namespace>`，各自獨立處理並輸出到對應路徑。

### 3.3 翻譯完整性檢查（不可只看數量）

實作 `checker.py` 時，需同時檢查：

1. **鍵集合差異**：`missing_keys = set(en_data.keys()) - set(zh_data.keys())`（避免「缺 1 個新 key、多 1 個舊 key」導致總數相同而誤判完整）。
2. **無效值偵測**：值為 `None`、空字串 `""`、純空白，或（在 `zh_cn` 轉 `zh_tw` / `zh_tw` 檢查時）仍與 `en_us` 完全相同且非合理專有名詞/代碼的條目，列為待補翻候選。
3. **格式碼與佔位符保護**：提供 helper 函式擷取/驗證 `%s`、`%1$s`、`%d`、`{0}`、`§[0-9a-fk-or]`、`\n` 等標記，確保翻譯或替換後不破壞格式。

### 3.4 狀態機流程（5-1 ～ 5-4）

針對每個 `<namespace>`：

* **5-1 有 `zh_tw.json`**：讀取副本 → 與 `en_us.json` 做完整性檢查 → 完整則完成；不完整則抓出缺漏/待補項目，呼叫 `translator.py` 補齊後寫出。
* **5-2 無 `zh_tw.json`，有 `zh_cn.json`**：讀取副本 → 先以 `OpenCC("s2twp")` 轉為繁體寫入目標 `zh_tw.json` 結構 → 再與 `en_us.json` 比對缺漏項目 → 若不完整則呼叫 `translator.py` 補齊。
* **5-3 無中文檔，有 `en_us.json`**：以 `en_us.json` 為底建立待翻字典 → 呼叫 `translator.py` 產生 `zh_tw.json`。
* **5-4 無上述檔案或發生例外**：記錄詳細原因至 `build.log`，跳過該 `<namespace>` 或 `.jar`，不中斷整批流程。

### 3.5 隔離式翻譯腳本（`translator.py`）

* 定義統一介面（例如 `Protocol` 或抽象基底類別 `BaseTranslator`）：
```python
def translate_entries(
    entries: dict[str, str],
    context: dict[str, str] | None = None,
) -> dict[str, str]:
    ...

```


* **本階段預設實作 `MarkerStubTranslator`**：將每個值加上明確標記後回傳（例如 `[MOCK_ZH_TW] <value>` 或保留佔位符並加上 `[TODO_TW]` 前綴），**不呼叫任何外部 API**，方便驗證分批呼叫、鍵值對應與單元測試。
* 預留分批切塊（batch size）與錯誤降級鉤子，未來接入 Gemini API 或 Ollama 時只需替換實作類別。

### 3.6 簡易操作介面（`gui.py`）

使用 `tkinter` 提供最小可行介面（MVP）：

* **指定模組資料夾**：文字框 + 「瀏覽」按鈕。
* **輸出結果資料夾**：文字框 + 「瀏覽」按鈕。
* **Minecraft 版本選擇**：下拉選單（從 `config/pack_formats.json` 載入，例如 `1.20.1`、`1.20.2`、`1.20.4`、`1.21`、`1.21.1`、`1.21.4` 等，並顯示對應 `pack_format`；同時允許手動覆寫數值）。
* **操作按鈕**：「開始處理」、「開啟輸出資料夾」、「查看 Log」。
* **執行回饋**：唯讀進度文字區 / 進度條（使用背景執行緒避免 GUI 凍結）。
