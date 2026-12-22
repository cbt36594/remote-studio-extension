# Remote Studio Extension

Remote Studio 的 ComfyUI 電腦端擴充，供搭配的 iPhone 與 Android App 讀取電腦作品及同步生成紀錄。也能偵測同機 Toybox 的輸出目錄。此儲存庫提供擴充原始碼，目前擴充版本為 **4**。

## 功能

- 瀏覽、播放及下載 ComfyUI / Toybox 輸出，分頁列出影片、圖片及音訊，提供可用格式的縮圖。
- 將 App 生成紀錄保存在電腦端 JSON，供不同裝置同步，包含提示詞、進度、完成及明確失敗狀態。
- Windows 上經裝置授權後，將已核對且未變更的輸出媒體移至資源回收筒。失敗不會改用永久刪除。
- 從同機 Toybox 素材庫的影片提取 MP3 音訊，再匯入 Toybox 素材庫，需要可用的 FFmpeg。

本擴充新增 HTTP API，沒有額外的工作流節點。Toybox 的一般播放與下載可使用其原生介面，並非所有操作都需要此擴充。

## 手動安裝

1. 找到 **Toybox 實際使用的 ComfyUI** 或獨立 ComfyUI 的 `custom_nodes` 資料夾。
2. 在該資料夾開啟終端機，執行：

   ```sh
   git clone https://github.com/cbt36594/remote-studio-extension.git remote_studio_locations
   ```

   也可從 GitHub 下載 ZIP，解壓縮並將目錄改名為 `remote_studio_locations`。確認 `__init__.py` 直接位於 `custom_nodes/remote_studio_locations/`，不要多包一層。
3. 使用 **該 ComfyUI 執行時所用的 Python** 安裝 `requirements.txt`：

   ```sh
   python -m pip install -r custom_nodes/remote_studio_locations/requirements.txt
   ```

   上例從 ComfyUI 根目錄執行，`python` 需換成實際使用的 Python 執行檔。Portable 或 Toybox 可能使用自己的 Python，請勿誤裝至其他環境。
4. 等待生成任務結束，重新啟動目標 ComfyUI，再回 App 重新整理電腦作品。

若同名目錄已有檔案，先備份並確認來源，勿直接覆蓋自訂內容。ComfyUI 若使用自訂節點允許清單，需由使用者確認此擴充可載入。GitHub 儲存庫的建立不代表已登錄 Comfy Registry，也尚未提供 App 背景自動安裝或更新功能。

## 連線與存取

沿用 ComfyUI 本機監聽及 Tailscale Serve TCP 私人轉發，僅開放本人受信任裝置。**不要將服務公開至網際網路。** 媒體、同步及異動介面只接受 loopback 連線，並拒絕帶有瀏覽器來源標頭的請求。舊版 `/remote-studio/locations` 唯讀介面保留相容行為。

生成紀錄沿用私人服務存取權限，自動同步，不另彈出 Windows 授權。可存取服務的裝置可以讀寫提示詞與同步紀錄。`X-Studio-Device` 用於識別來源，不是獨立授權憑證。請用 Tailscale 存取規則限制可連線裝置。

Windows 媒體回收有獨立的首次裝置確認，請核對手機顯示的八位識別碼。影片與圖片／音訊的授權範圍分開。可在 `%LOCALAPPDATA%/RemoteStudio/devices` 移除對應識別碼開頭的授權檔案。只處理經識別碼、類型及檔案狀態核對的輸出，不接受任意刪除路徑。

## 生成紀錄與備份

Windows 資料位於 `%LOCALAPPDATA%/RemoteStudio/history`，其他系統使用家目錄下的 `RemoteStudio/history`。依服務、連接埠及任務 ID 分別儲存 JSON。`index.json` 可在必要時重建，請保留刪除標記，避免舊裝置重新上傳已刪紀錄。

擴充運行時按日備份為 ZIP，保留最近 30 份日期備份，以及最近一次刪除前的 `backups/before-delete.zip`。紀錄與備份包含明文提示詞及檔案位置，應限制存取，並另行備份至其他磁碟。請勿將實際紀錄、作品或裝置授權上傳至此儲存庫。

擴充只追蹤已同步的任務，不會自動匯入所有 Toybox 網頁歷史。沒有明確失敗事件時，無法由此擴充判斷程序退出或終端機 Y/N 等待確認的原因。

## 依賴與限制

- 執行於既有 ComfyUI Python 環境。Toybox 目錄偵測需要 `psutil` 及可辨識的同機 Toybox 行程。
- 縮圖使用該環境既有的 Pillow / PyAV，不支援的格式仍保留作品列。
- Windows 回收使用 Send2Trash，優先使用已安裝版本。附帶官方 `2.2.0` 純 Python wheel，在缺少已安裝套件時作為 Windows 備援。授權見 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
- 非 Windows 平台目前沒有媒體回收功能。
- 音訊提取使用 PATH 上的 FFmpeg，或環境既有的 `imageio_ffmpeg`。本儲存庫沒有附帶 FFmpeg。
- HTTP 能力回應中的 `extension_version` 為 `4`，協定版本為 `2`。

## 驗證與開發

在儲存庫根目錄執行隔離測試：

```sh
python3 -B -m unittest discover -s . -p 'test_*.py' -v
```

測試使用暫存檔案與模擬服務，不連線至真實生成電腦。音訊案例僅在測試環境有 FFmpeg 時執行相關檢查。通過隔離測試不代表已完成 Windows 實機回收或 Toybox 整合驗證。

## 移除

關閉目標 ComfyUI，移走 `custom_nodes/remote_studio_locations` 後重新啟動。使用者的 `RemoteStudio` 資料不在此安裝目錄內，請另行保存。
