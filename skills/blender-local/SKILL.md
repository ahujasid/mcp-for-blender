---
name: blender-local
description: 用 blender MCP 在本機進行 Blender 背景建模、渲染、幾何檢查、場景差異或 Claude Code 與 Codex 的建模交接。一般繪圖或概念問答不需要載入。
---

# Blender 本機工作

使用已登錄的 `blender` MCP。工具未出現時搜尋 `local_job`、`local_project`、`local_live`，仍未出現就檢查該伺服器的連線與版本。不要默默改用長串 shell 指令重建相同流程。

- `project` 用現有、可信的專案絕對路徑。所有輸入、輸出和腳本路徑相對於它。依需要查 `local_project(action="help",value="inspect")` 等單一主題。
- 先確認操作對象。已開啟的場景用 `local_live` 的 `{"op":"summary"}`。未存檔修改要交給背景工作時，以 `snapshot` 複製到新檔。背景結果需回到 GUI 時，經使用者授權後以 `import_scene` 載入獨立場景。避免覆蓋原稿。
- 除了需要即時畫面的操作，優先用 `local_job(action="submit")`。有檔案就指定 `blend`。空白工作不會繼承上一次工作，需保留結果時指定全新的 `save_as`。把相依的步驟放在同一個 batch。只執行可信腳本，先核對它是否自行寫入檔案。舊專案有重設場景的腳本只能交給獨立背景工作。
- `request` 範例：`{"op":"batch","blend":"room.blend","steps":[{"op":"inspect","objects":["Door","Cabinet"],"checks":["clearance"],"clearance_mm":10},{"op":"render","engine":"CYCLES","size":[640,400],"samples":4,"output":"draft01.png"}]}`。大型工作先查 resources，需要 GPU 時明確預約 gpu 和 vram_mb。
- 記下 job_id。用 `status` 加 `wait_seconds=30` 等候，避免密集輪詢或重複提交。只取消自己負責的工作。stop 會取消整個專案，不能用來日常清理。完成要核對狀態和產出。碰撞未知或檢查被截斷時應說明限制。
- 初次預覽使用 `look` 的 solid 雙視角和 max_size=480。修改後先用 diff、crop 或精簡查詢，只讀必要圖片。metrics 是工具輸出的估算，不代表帳戶用量。需要素材時切 profile 到 assets，結束切回 local。外部服務與付費操作需另外確認授權。
- 跨客戶端接手先 read 交接，再用 list/status 檢查有無進行中的工作。僅在需要協作時以 write 和剛讀到的 revision 更新進度，記錄場景、已完成項目、輸出、待辦與工作編號。內容只存於此專案，勿寫憑證。發生鎖定或版本衝突時，重讀現況再決定。
