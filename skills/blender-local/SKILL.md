---
name: blender-local
description: 用 blender MCP 在本機進行 Blender 背景建模、渲染、幾何檢查、外殼穿出檢查、對照圖、場景差異或 Claude Code 與 Codex 的建模交接。一般繪圖或概念問答不需要載入。
---

# Blender 本機工作

使用已登錄的 `blender` MCP。工具未出現時搜尋 `local_job`、`local_project`、`local_live`，仍未出現就檢查該伺服器的連線與版本。`local_project(action="help")` 與 `local_job(action="resources")` 會顯示 `running_version` 與 `disk_version`；若出現 `reconnect_required`，請提示重新連線 MCP。不要默默改用長串 shell 指令重建相同流程。

- `project` 用現有、可信的專案絕對路徑。所有輸入、輸出和腳本路徑相對於它。依需要查 `local_project(action="help",value="inspect")`、`expose`、`compare` 等單一主題。
- 先確認操作對象。已開啟的場景用 `local_live` 的 `{"op":"summary"}`。未存檔修改要交給背景工作時，以 `snapshot` 複製到新檔。背景結果需回到 GUI 時，經使用者授權後以 `import_scene` 載入獨立場景。避免覆蓋原稿。
- 除了需要即時畫面的操作，優先用 `local_job(action="submit_and_wait", client="claude"|"codex", request=...)`，預設最多等 120 秒。若仍在排隊或執行，改用同一 `job_id` 查 `status` 加 `wait_seconds=120`，不要重送。要先排入多筆獨立工作才用 `submit`。空白工作不會繼承上一次工作，需保留結果時指定全新的 `save_as`。同一場景的相依步驟放在同一個 `batch`；跨工作相依（例如先存 `.blend` 再檢查）可在後續工作加 `after=[前筆job_id]`，前筆失敗時後筆會自動取消並註明原因。
- `inspect` 支援萬用字元與集合（如 `objects:["車身_dark*"]`、`against:["collection:輪子"]`），兩組互比不必全部兩兩配對。
- 檢查外殼可見區域用 `{"op":"expose","blend":"new.blend","baseline":"old.blend","outer":["collection:車身"],"inner":["車身_dark*"],"output_dir":"build/preview/expose"}`。兩版需使用一致的世界座標、單位與物件名稱。先看 `incomplete`、`unmatched`（inner、outer、exclude）和 `baseline_unmatched`，檢查不完整不能判定通過。紅色 `new` 與藍色 `removed` 各列物件、3D 位置、像素框、估算面積。相同區域僅列 `unchanged.area_mm2`，跨視角可能重複。比對時 `clean=true` 表示沒有新增露出。省略 `baseline` 時，`exposed` 包含正常開口。
- 預設 `front_axis="-Y"` 從 −Y 看正面、+Y 看背面。模型正面朝 +Y 時改成 `"+Y"`，也可用 `"+X"` 或 `"-X"`。只旋轉預設視角。先用 `views:["low_back_left"]` 等少數視角定位，再省略 `views` 檢查預設 14 個視角。完整檢查搭配 `overwrite=true` 會清除這次檢查且沒有標記的視角舊圖，核對 `removed_images`。
- 同一場景要多張算圖時，直接用 `{"op":"render","blend":"room.blend","output_dir":"preview","views":["front_left","top","camera:Kitchen"],"size":[960,540],"engine":"CYCLES","samples":8}`，勿逐張送工作。室內鏡頭請把 Kitchen 換成場景相機名稱，或在 views 放 `{"name":"entry","eye":[2,-4,1.6],"target":[0,0,1.2],"lens":35}`。預設方位依外框取景，封閉空間可能只看到外牆。指定 `output_dir` 卻省略 `views` 會渲染全部 14 個方位。用 `result.views` 核對檔案。單張維持 `output` 和選填 `camera`。
- 算圖前可用 `{"op":"quality","blend":"room.blend","objects":["Door*","collection:Walls"]}`，省略 objects 檢查全場。看 clean、complete 和 issues。只有需要擋下後續步驟時才在 batch 的 quality 步驟加 fail_on_issues=true。對稱車身可選 symmetry_axis="X"，以世界 X=0 平面檢查。刻意開口或接觸也可能被列出。
- 同視角、同尺寸算圖用 `{"op":"image_diff","before":"a.png","after":"b.png","output":"heat.png","crop_output":"detail.png","threshold":0.03}`。先看 changed_percent、ssim、bbox_xyxy，有變化再讀裁切圖。相依工作請用 local_job 外層 after 陣列。
- 並排比對參考照片與算圖用 `{"op":"compare","left":"ref.jpg","right":"render.png","output":"cmp.png","align":{"left":[[x1,y1],[x2,y2]],"right":[[u1,v1],[u2,v2]]},"crop":[x0,y0,x1,y1],"grid":8}`。
- 只有確認可信且不寫入專案檔案的檢查腳本，才在該步驟使用 `{"op":"script","script":"check.py","read_only":true,"inputs":["build/model.blend"]}`。`inputs` 列出所有讀取的專案相對路徑，省略或空陣列會保留整個專案的讀取權。多筆檢查可並行，讀寫衝突會依序執行。若必須等前筆成功，再加 `after=[前筆job_id]`。同一步驟不可指定輸出、覆寫或另存。這項宣告只影響排程，無法攔截 Python 寫檔。
- 執行 `script` 時，將路徑參數在 `args` 裡的索引列於 `path_args`（0 起算），並在 `outputs` 列出所有預期檔案以便並行與核對。長腳本可印出 `PLUS_PROGRESS 3/5 文字` 回報進度。腳本若會開 Cycles GPU（如 `OPTIX`），必須在 request 預約 `"gpu": true` 與 `vram_mb`，未預約時會暫用 CPU，降級時會增加 `warning_count`，`save_as` 保留原裝置或腳本明確設定的裝置。失敗時 `error`、`error_detail` 與 `log_path`（`.blender-mcp/logs/<job_id>.log`，預設摺疊重複 `DeprecationWarning`）會有最後拋出的例外、檔名、行號、traceback 與最後輸出。可見的直接原因在 `error_detail.cause`。
- 使用者要重算同名圖片時，保留 `outputs` 或 `output`，並在該步驟加 `"overwrite": true`（支援 `script`、`render`、`compare`、`expose` 的 PNG、JPEG、WebP）。核對結果的 `replaced` 與檔案，勿先刪舊圖。`.blend` 一律禁止覆寫，永遠用新檔名。
- 資源參數優先用 request 最外層的 `gpu`（布林）、`vram_mb`、`memory_mb`、`threads`（batch 統一在最外層指定）。工作排隊時不要重送。
- 記下 `job_id`。預設 `compact=true`，執行中看 `progress`，成功時省略警告和日誌。若有 `warning_count`、`unreserved_gpu` 或需要腳本印出的文字，用同一 ID 查 `local_job(action="status",job_id=...,compact=false)`。失敗保留完整診斷。多筆用 `job_ids=[...]` 搭配 `mode="any"|"all"`。預設 `list` 只列進行中的工作，查歷史才加 `active_only=false`，可用 `limit`（預設 10）或 `client` 篩選。只取消自己負責的工作；需批次停止時傳 `stop` 搭配自己的 `client`，勿無故發無 `client` 的 `stop` 影響另一方工作。
- 初次預覽使用 `look` 的 solid 雙視角和 `max_size=480`。修改後先用 `diff`、`crop`、`compare` 或精簡查詢，只讀必要圖片。`metrics` 是工具輸出的估算，不代表帳戶用量。需要素材時切 `profile` 到 `assets`，結束切回 `local`。外部服務與付費操作需另外確認授權。
- 跨客戶端接手先 `read` 交接，再用 `list(active_only=true)`／`status` 檢查有無進行中的工作。僅在需要協作時以 `write` 和剛讀到的 `revision` 更新進度，記錄場景、已完成項目、輸出、待辦與工作編號。內容只存於此專案，勿寫憑證。
