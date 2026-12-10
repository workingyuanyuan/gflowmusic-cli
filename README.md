# gflowmusic-cli

用終端機（或讓 coding agent）透過 Google Flow Music（`flowmusic.app`）生成歌曲的非官方 CLI。
設計慣例參考 [gflow-cli](https://github.com/ffroliva/gflow-cli)：stdout 只輸出一份 JSON、錯誤採 RFC 9457
格式並帶 `charged` / `next_action` / `retryable`、exit code 沿用 gflow-cli 的 v2 穩定核心。

> **非官方、未公開的 API。** 隨時可能失效，自動化使用屬 ToS 灰色地帶、有封號風險。
> 只用備用帳號 g1，一次一首，**不要寫批次迴圈、不要輪替帳號**。API 細節見
> [docs/FLOWMUSIC_API.md](docs/FLOWMUSIC_API.md)。

## 安裝

```bash
uv tool install git+https://github.com/workingyuanyuan/gflowmusic-cli
```

或從本機原始碼安裝（改了程式碼立即生效）：

```bash
git clone https://github.com/workingyuanyuan/gflowmusic-cli && uv tool install --editable ./gflowmusic-cli
```

`auth bootstrap` 是為作者的環境寫的：它假設本機有 `agent-chrome` 啟動指令與
`~/.local/share/agent-browser/g<n>` 的 Chrome 設定檔配置。環境不同時需要自行調整 `bootstrap.py`。

開發時在專案內執行即可：

```bash
uv run gflowmusic --help
```

## 第一次使用：bootstrap session

CLI 不會登入、也不碰密碼。它從**已登入 Flow Music 的 Chrome 設定檔**讀出 session cookie，存成
`~/.config/gflowmusic/session.json`（權限 0600），之後自己刷新 token。

```bash
gflowmusic auth bootstrap
```

- 預設讀 g1（`~/.local/share/agent-browser/g1`，CDP 埠 9331）。設定檔沒在跑時，CLI 會用
  `agent-chrome 1 serve --no-startup-window` 啟動它（沒有視窗、沒有分頁，所以不會載入任何網頁），
  讀完 cookie 後只關閉自己啟動的那個 Chrome。
- g1 正被別的工作階段以無除錯埠方式開著時，CLI 直接報錯（exit 15），不會去關它；9331 埠上若不是
  g1 的 Chrome，也會拒絕讀取。
- 瀏覽器的 cookie 與已存的 session 兩者取較新的那個；過期或被 API 拒絕的會由 CLI 自己刷新，
  刷新失敗才換另一個。兩者都失效時（exit 3）只能請你手動登入。
- 設定檔沒有登入 Flow Music 時（exit 3），請你**手動**登入、**關掉那個視窗**後再 bootstrap 一次：

```bash
agent-chrome 1 login https://www.flowmusic.app/
```

### ⚠️ bootstrap 之後，不要在該 Chrome 設定檔開 flowmusic.app

CLI 與瀏覽器共用同一條 Supabase refresh token 鏈，而 refresh token 每次刷新都會輪替。CLI 刷新過之後，
瀏覽器手上的就是舊 token；此時在瀏覽器載入 flowmusic.app，網頁會拿舊 token 去刷新、被拒絕，然後把自己
登出（2026-11-30 實際觀察到 cookie 被清掉），而且可能連 CLI 的 session 一起作廢。

- 需要用網頁版時，用完後重新 `gflowmusic auth bootstrap`。
- 永遠不要在網頁按「登出」：那會撤銷所有 session。
- `auth bootstrap` 本身不開任何分頁，不會載入網站。

## 指令

| 指令 | 用途 | 花點數 |
|---|---|---|
| `gflowmusic auth bootstrap` | 從 Chrome 設定檔複製 session | 否 |
| `gflowmusic auth status [--offline]` | 檢查 session（預設會實際呼叫一次 API） | 否 |
| `gflowmusic auth refresh` | 立刻輪替 token | 否 |
| `gflowmusic gen "<prompt>"` | 生成歌曲並下載 | **是** |
| `gflowmusic follow <conversation_id> "<訊息>"` | 在同一對話追問／回答 Producer | **是** |
| `gflowmusic resume [run_id]` | 接續中斷的 run（輸出目錄沿用原指令）；不帶 id 則列出未完成的 run | 否 |
| `gflowmusic status <operation_id> [--wait]` | 查詢單一音訊工作 | 否 |
| `gflowmusic clip <clip_id>...` | 標題、長度、歌詞、URL；查不到的列在 `missing`，全部查不到為 exit 11 | 否 |
| `gflowmusic download <clip_id> --audio-format wav` | 下載 mp3 / m4a / wav | 否 |
| `gflowmusic credits [--subscription]` | 點數餘額 | 否 |
| `gflowmusic models` / `conversations` | 模型清單／最近的對話 | 否 |

每個指令都有 `-o json|text`（`gen` / `follow` / `resume` 另有 `id`，逐行印 clip id）；預設 `json`。
進度訊息走 stderr，`gflowmusic -q <指令>` 可關閉。`--timeout` 最小 30 秒；逾時（exit 44）後用 `resume` 接續。

### 生成

```bash
gflowmusic gen "Upbeat indie pop song with female vocals about a paper boat" --out songs
```

```bash
gflowmusic gen "lofi hip hop beat, rainy night" --instrumental --audio-format wav --download-limit 1
```

```bash
gflowmusic gen "folk ballad, male vocal" --lyrics-file lyrics.txt --run-id ballad-01
```

要誠實說明的幾件事：

- **API 沒有結構化旗標。** `--instrumental` 與 `--lyrics-file` 只是把要求寫進 prompt，由 Producer 代理人
  自行解讀，不保證照做。實際送出的文字會回傳在 `effective_prompt`。兩者不能同時使用。
- **新歌通常一次生成兩個 take，每個約 5 點**（純音樂 prompt 或 `follow` 指定只要一個版本時常只有一個）。 `--download-limit 1` 只少下載，**不會少扣點**；JSON 的
  `takes` 一律列出所有已計費的 clip。點數不足 10 時 CLI 會在送出前就拒絕（exit 37）。
- **歌曲長度無法指定**，大約 1–3 分鐘。
- 檔名是 `<標題>-<clip id 前 8 碼>.<格式>`，兩個同名 take 不會互相覆蓋。

成功時的輸出（節錄）：

```json
{
  "schema": 1,
  "status": "ok",
  "run_id": "20261130-141500-a1b2c3",
  "job_id": "…",
  "conversation_id": "…",
  "effective_prompt": "…",
  "producer_text": "I cooked up two contrasting takes…",
  "takes": [
    {
      "index": 1, "variant": "a", "operation_id": "…", "clip_id": "…", "status": "complete",
      "title": "Paper Boat", "duration_s": 176.94, "lyrics": "…", "sound_prompt": "…",
      "audio_url": "…", "wav_url": "…", "download": "ok", "path": "/…/Paper-Boat-baba55e9.mp3"
    }
  ],
  "files": ["/…/Paper-Boat-baba55e9.mp3", "/…/Paper-Boat-fd2d7222.mp3"],
  "charged": "yes",
  "next_action": "none",
  "warnings": [],
  "credits": {"before": {"credits_remaining": 9000}, "after": {"credits_remaining": 9000}, "note": "…"}
}
```

`credits.after` 是快照：扣點約延遲一分鐘才反映。

### 中斷了怎麼辦：永遠用 `resume`，不要重送

送出工作的那個 POST 只會送一次。每個 run 在送出**之前**就寫入 journal
（`~/.local/state/gflowmusic/runs/<run_id>.json`，0600），之後每拿到一個 id 就落盤。所以 Ctrl-C、
斷線、逾時、當機都不會弄丟已付費的 clip：

```bash
gflowmusic resume
```

```bash
gflowmusic resume 20261130-141500-a1b2c3
```

- `resume` 絕不送出新工作，只會接著串流、等待、下載。
- 自己指定 `--run-id` 時，用同一個 id 再跑一次 `gen` 等同 `resume`，不會重複扣點——agent 重試時很有用。
  只有在上一次確定沒送出去（送出前就被拒絕或失敗）時，同一個 id 才會重新送出。
- `resume` 時若進度串流已經不在（伺服器回 404），CLI 會下載已知的 take，但回報 `partial`（exit 21）：
  中斷之後才宣布的 take 可能不在清單裡，請到網頁確認。若串流消失時連一個 take 都還沒宣布，run 會
  轉為 `unconfirmed`，同樣回報 `partial`（exit 21，`charged: maybe`），之後不再出現在 `gflowmusic resume`
  清單裡：這個 job 做了什麼 CLI 已無從得知，請到網頁或用 `gflowmusic conversations` 確認，再
  `gflowmusic download <clip_id>`。
  剛送出就遇到 404 時不會定案，run 留在可 `resume` 的狀態。
- 用 `--job-id` 指定的 job 若一個事件都沒傳來串流就已不在，CLI 分不出是 id 打錯還是串流過期，同樣轉為
  `unconfirmed`；這種情況（且只有這種情況）可以再用另一個 `--job-id` 接續。
- 若送出當下就斷線、連 job id 都沒拿到，會得到 exit 47（`charged: maybe`）。這時**不要盲目重送**：
  先用 `gflowmusic conversations` 或網頁確認歌有沒有生成。CLI 不會自己猜是哪個 job；確認之後用
  `gflowmusic resume <run_id> --job-id <job_id>` 接續，或直接 `gflowmusic download <clip_id>`。
- 同一個 run 同時只允許一個行程處理；另一個行程會得到 exit 11（`next_action: wait`）。

## Exit codes

| code | 意義 | 該怎麼做（`next_action`） |
|---|---|---|
| 0 | 完成 | — |
| 1 | 未分類的錯誤，或 journal 寫不進磁碟 | 看 `detail`；journal 錯誤會附上已知的 job／clip id |
| 2 | 參數用法錯誤（含讀不了的 prompt／歌詞檔）。**只有 stderr 的文字訊息，stdout 沒有 JSON** | 修正指令 |
| 3 | 沒有 session 或已失效 | `reauth`：`gflowmusic auth bootstrap` |
| 10 | 403 被拒 | `none`：**停止，不要重試**，先到瀏覽器確認帳號 |
| 11 | 設定或輸入錯誤（含找不到 id）；run 正被另一個行程處理 | `fix_input`／`wait` |
| 15 | 無法從 Chrome 讀取 session | 依提示處理 |
| 21 | 部分成功（某個 take 或下載失敗，或 take 清單無法確認） | `reconcile`：`gflowmusic resume <run_id>` |
| 31 | 沒有產生任何音訊 | 看 `detail` |
| 37 | 點數不足 | `wait` |
| 40 | 429 速率限制 | 送出前為 `retry_after`；送出後為 `reconcile` |
| 42 | 網路錯誤 | 送出前為 `retry`；送出後為 `reconcile`（用 `resume`） |
| 43 | 回應格式不如預期（API 可能改了）；讀不到點數餘額時也不會送出 | 看 docs |
| 44 | 等待逾時 | `wait`：稍後 `resume` |
| 46 | Producer 沒生成、反問了問題 | `fix_input`：用 `follow` 回答 |
| 47 | 送出結果不明 | `reconcile`：先確認，勿重送 |
| 130 | 被中斷（Ctrl-C） | `resume` |

錯誤時 stdout 是：

```json
{
  "schema": 1,
  "status": "fail",
  "error": {
    "type": "urn:gflowmusic:error:forbidden",
    "title": "Flow Music refused the request (403)",
    "class": "ForbiddenError",
    "exit_code": 10,
    "charged": "no",
    "next_action": "none",
    "retryable": false,
    "status": 403,
    "remediation_hint": "Stop. Do not retry in a loop: …"
  }
}
```

工作一旦被接受，之後的任何錯誤都不會回報 `retryable: true`，因為重跑指令等於再付一次錢。

## 安全與隱私

- token 不會出現在 stdout、stderr、journal 或錯誤訊息裡（錯誤內容會先遮蔽 JWT 與 bearer 值，再截斷）。
- 刷新 token 的請求不跟隨 redirect；403 一律在讀取回應內容之前就判定，任何路徑都不會重試。
- session 檔只保留 access/refresh token、到期時間、使用者 id 與 email；Google 的 `provider_token` 會被丟棄。
- 刷新 token 時以 `flock` 上鎖並重讀檔案，兩個 CLI 行程同時執行也只會輪替一次。
- 沒有遙測、沒有更新檢查。
- 環境變數：`GFLOWMUSIC_HOME`（把設定與狀態都放到同一個目錄）、`GFLOWMUSIC_DEBUG=1`（未預期錯誤時印出遮蔽後的 traceback）。

## 開發

```bash
uv run pytest
```

```bash
uv run ruff check . && uv run ruff format --check .
```

測試完全離線：所有 HTTP 都走 `httpx.MockTransport`，真實傳輸層被改成一呼叫就失敗，所以 CI 不可能花到點數。
真實串流樣本來自 [docs/reference/sse-sample.txt](docs/reference/sse-sample.txt)。

模組配置：

| 檔案 | 職責 |
|---|---|
| `cli.py` | Click 指令、選項、文字輸出 |
| `runs.py` | run journal 與「送出一次 → 串流 → 輪詢 → 下載 → resume」流程 |
| `client.py` | `/__api` HTTP 呼叫、重試規則、SSE 串流、下載 |
| `auth.py` | session 檔、token 刷新與輪替、anon key |
| `bootstrap.py` | 透過 CDP 從 Chrome 讀 cookie、Chrome 生命週期 |
| `sse.py` | Server-Sent Events 解碼 |
| `errors.py` / `output.py` | 錯誤分類與 exit code、JSON 輸出 |

## 尚未支援

- Stems、影片下載、歌詞編輯器（端點尚未擷取，見 API 文件 §3.5、§5）。
- MCP server（agent 直接呼叫 CLI 讀 JSON 即可）。
