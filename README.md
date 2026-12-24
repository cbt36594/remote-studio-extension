# Remote Studio Extension

Remote Studio 的 ComfyUI 電腦端擴充，供搭配的 iPhone 與 Android App 讀取電腦作品、同步生成紀錄，並支援免重啟熱重載自動更新。也能偵測同機 Toybox 的輸出目錄。此儲存庫提供擴充原始碼，目前擴充版本為 **7**（薄外殼版本 **1**）。

## 功能

- 瀏覽、播放及下載 ComfyUI / Toybox 輸出，分頁列出影片、圖片及音訊，提供可用格式的縮圖。
- 將 App 生成紀錄保存在電腦端 JSON，供不同裝置同步，包含提示詞、進度、完成及明確失敗狀態。
- Windows 上沿用私人服務存取權限，將已核對且未變更的輸出媒體（影片、圖片、音訊）移至資源回收筒，不另彈出 Windows 授權視窗；失敗不會改用永久刪除。
- 從同機 Toybox 素材庫的影片提取 MP3 音訊，再匯入 Toybox 素材庫，需要可用的 FFmpeg。
- **v7 免彈窗媒體回收與 ComfyUI 輸出圖片清理**：`/remote-studio/trash` 回收圖片、影片與音訊均沿用私人 Tailscale 連線、loopback 來源與非瀏覽器請求檢查，不再彈出 Windows 首次裝置確認；同時補齊 Toybox 同步刪除時對 ComfyUI `output` 目錄殘留圖片的清理。
- **v6 刪除同步紀錄時連同清理輸出檔**：手機刪除同步的 Toybox 生成紀錄時，自動通知同機 Toybox 移除任務並刪除專屬影片、圖片與 Latent（仍被其他紀錄或素材庫引用的檔案會保留）；若紀錄已不在 Toybox 清單或為 ComfyUI 任務，則安全核對輸出目錄並清理未被引用的輸出檔（Windows 上優先移至資源回收筒）。
- **v5 免重啟熱重載自動更新**：採穩定薄外殼（`__init__.py`）搭配版本子目錄（`versions/vX/`）動態載入 `runtime.py` 與輔助模組。電腦端主動以背景快取檢查本儲存庫的 GitHub Releases（`releases/latest/download/manifest.json`），經 App 確認後下載並驗證檔案白名單、整體與逐檔 SHA-256 及 Python 語法，熱切換生效且保留既有 `library.SESSION`，無需重啟 ComfyUI／Toybox，亦不跳出 Windows 彈窗；載入異常時自動保留原版。

本擴充新增 HTTP API，沒有額外的工作流節點。Toybox 的一般播放與下載可使用其原生介面，並非所有操作都需要此擴充。

## 安裝方式

### 方式一：透過 App 內建流程（推薦）
- **已裝 v5 以上**：App 偵測到 GitHub Release 新版後，點擊「立即更新」即可在遠端電腦自動熱重載生效。
- **尚未安裝且電腦有 ComfyUI-Manager**：上架 Comfy Registry（節點名稱 `remote-studio-extension`）後，App 會自動偵測並透過 ComfyUI-Manager 安裝（首次安裝完成後重啟一次 ComfyUI，後續即走免重啟熱更新）。
- **未上架 Comfy Registry、無 ComfyUI-Manager 或仍在舊版 v1–v4**：App 自動降級透過 Taildrop 傳送 `RemoteStudio-Setup.exe`，於電腦執行一次並重啟 ComfyUI 即可升級至 v5。

### 方式二：手動安裝
1. 找到 **獨立 ComfyUI**（或 Toybox 實際使用的 ComfyUI）的 `custom_nodes` 資料夾。
2. 在該資料夾開啟終端機，執行：

   ```sh
   git clone https://github.com/cbt36594/remote-studio-extension.git remote_studio_locations
   ```

   也可從 GitHub 下載 ZIP，解壓縮並確認 `__init__.py`、`runtime.py`、`updater.py` 直接位於資料夾根目錄，不要多包一層。請勿在同一台 ComfyUI 同時保留 `remote_studio_locations` 與 `remote-studio-extension` 兩份複本。
3. 使用 **該 ComfyUI 執行時所用的 Python** 安裝 `requirements.txt`：

   ```sh
   python -m pip install -r custom_nodes/remote_studio_locations/requirements.txt
   ```

4. 等待生成任務結束，重新啟動目標 ComfyUI，再回 App 重新整理電腦作品。

## 發版與 Comfy Registry

- 打包 GitHub Release 資產（產生 `remote-studio-extension-v<N>.zip` 與 `manifest.json`）：

  ```sh
  python3 build_release.py --out dist
  ```

  將 `dist/remote-studio-extension-v<N>.zip` 與 `dist/manifest.json` 上傳至對應 tag（例如 `v5`、`v6`）的 GitHub Release 即可供 v5+ 電腦主動偵測與熱更新。
- 儲存庫已附帶 Comfy Registry 所需的 `pyproject.toml`（`name = "remote-studio-extension"`）與 `.comfyignore`。

## 連線與存取

沿用 ComfyUI 本機監聽及 Tailscale Serve TCP 私人轉發，僅開放本人受信任裝置。**不要將服務公開至網際網路。** 媒體、同步、更新及異動介面只接受 loopback 連線，並拒絕帶有瀏覽器來源標頭的請求。更新端點僅下載寫死來源 `cbt36594/remote-studio-extension` 的官方 HTTPS Release 資產，不接受請求中的任意網址或路徑。

生成紀錄、媒體回收與遠端熱更新均沿用私人服務存取權限，不另彈出 Windows 授權視窗；既有的 `%LOCALAPPDATA%/RemoteStudio/devices` 檔案不再使用，可保留。

## 生成紀錄與備份

Windows 資料位於 `%LOCALAPPDATA%/RemoteStudio/history`，其他系統使用家目錄下的 `RemoteStudio/history`。熱更新只操作擴充內的 `versions/` 目錄，不會動到使用者歷史紀錄或裝置授權。

## 依賴與限制

- 執行於既有 ComfyUI Python 環境。Toybox 目錄偵測需要 `psutil` 及可辨識的同機 Toybox 行程。
- 縮圖使用該環境既有的 Pillow / PyAV，不支援的格式仍保留作品列。
- Windows 回收使用 Send2Trash，優先使用已安裝版本，並附帶官方 `2.2.0` 純 Python wheel 作為 Windows 備援（授權見 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)）。
- 音訊提取使用 PATH 上的 FFmpeg，或環境既有的 `imageio_ffmpeg`。本儲存庫沒有附帶 FFmpeg。
- HTTP 能力回應中的 `extension_version` 為 `7`，`shell_version` 為 `1`，`self_update` 為 `true`，協定版本為 `2`。

## 驗證與開發

在儲存庫根目錄執行隔離測試：

```sh
python3 -B -m unittest discover -s . -p 'test_*.py' -v
```

測試使用暫存檔案與本機模擬伺服器，不連線至真實生成電腦或網際網路。

## 移除

關閉目標 ComfyUI，移走 `custom_nodes` 內的 `remote_studio_locations`（或 `remote-studio-extension`）後重新啟動。使用者的 `RemoteStudio` 資料不在此安裝目錄內，請另行保存。
