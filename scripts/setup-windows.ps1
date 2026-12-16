<#
.SYNOPSIS
    客服機器人 Windows 一鍵環境建置。

.DESCRIPTION
    建立 Python 虛擬環境、安裝套件、用 Docker 起 PostgreSQL(pgvector)
    與 embedding / reranker 服務、套用資料庫 schema。

    可重複執行——已存在的容器會沿用，不會重複建立。

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\scripts\setup-windows.ps1
#>

[CmdletBinding()]
param()

# Windows PowerShell 5.1：原生指令（docker）寫到 stderr 的正常訊息
# （例如「Unable to find image locally」）會被包成 ErrorRecord。
# 若設為 Stop，第一次拉映像檔就會被誤判成失敗而中止，
# 所以這裡用 Continue，改為明確檢查 $LASTEXITCODE。
$ErrorActionPreference = "Continue"

# 專案根目錄（本腳本的上一層）
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root

function Write-Step($msg)  { Write-Host "`n=== $msg ===" -ForegroundColor Cyan }
function Write-Ok($msg)    { Write-Host "  [OK] $msg" -ForegroundColor Green }
function Write-Warn2($msg) { Write-Host "  [!]  $msg" -ForegroundColor Yellow }

# ---------------------------------------------------------------
Write-Step "檢查必要工具"

if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
    throw "找不到 docker。請先安裝 Docker Desktop 並確認它正在執行：https://www.docker.com/products/docker-desktop/"
}
try {
    docker info *> $null
    if ($LASTEXITCODE -ne 0) { throw }
} catch {
    throw "Docker 已安裝但沒有在執行。請先啟動 Docker Desktop，等鯨魚圖示變成穩定狀態後再跑一次。"
}
Write-Ok "Docker 可用"

$PythonExe = $null
foreach ($cmd in @("python", "py")) {
    $found = Get-Command $cmd -ErrorAction SilentlyContinue
    if ($found) {
        # 排除 Windows 的 Microsoft Store 假別名
        if ($found.Source -notlike "*WindowsApps*") { $PythonExe = $found.Source; break }
    }
}
if (-not $PythonExe) {
    throw "找不到可用的 Python。請安裝 Python 3.11 或 3.12，安裝時務必勾選 'Add python.exe to PATH'：https://www.python.org/downloads/windows/"
}
Write-Ok "Python：$PythonExe"

# ---------------------------------------------------------------
Write-Step "建立 Python 虛擬環境"

if (-not (Test-Path ".\.venv")) {
    & $PythonExe -m venv .venv
    Write-Ok "已建立 .venv"
} else {
    Write-Ok ".venv 已存在，沿用"
}

$VenvPy  = Join-Path $Root ".venv\Scripts\python.exe"
$VenvPip = Join-Path $Root ".venv\Scripts\pip.exe"

& $VenvPy -m pip install --quiet --upgrade pip setuptools
& $VenvPip install --quiet -r requirements.txt
Write-Ok "套件安裝完成"

# ---------------------------------------------------------------
Write-Step "啟動 PostgreSQL (pgvector)"

$PgPassword = "csbot_local_dev"

$existing = docker ps -a --filter "name=^csbot-pg$" --format "{{.Names}}"
if ($existing -eq "csbot-pg") {
    docker start csbot-pg *> $null
    Write-Ok "容器 csbot-pg 已存在，已啟動"
} else {
    docker run -d --name csbot-pg --restart always `
        -e POSTGRES_PASSWORD=$PgPassword `
        -e POSTGRES_DB=csbot `
        -p 127.0.0.1:15432:5432 `
        -v csbot-pgdata:/var/lib/postgresql/data `
        pgvector/pgvector:pg16
    if ($LASTEXITCODE -ne 0) { throw "建立 csbot-pg 失敗（可能是 15432 埠被占用或映像檔下載失敗）。" }
    Write-Ok "已建立容器 csbot-pg"
}

Write-Host "  等待資料庫就緒..." -NoNewline
$ready = $false
foreach ($i in 1..60) {
    docker exec csbot-pg pg_isready -U postgres *> $null
    if ($LASTEXITCODE -eq 0) { $ready = $true; break }
    Start-Sleep -Seconds 2
    Write-Host "." -NoNewline
}
Write-Host ""
if (-not $ready) { throw "資料庫在 120 秒內沒有就緒。請看 'docker logs csbot-pg' 的輸出。" }
Write-Ok "資料庫就緒"

# ---------------------------------------------------------------
Write-Step "套用資料庫 schema"

Get-Content ".\sql\schema.sql" -Raw -Encoding UTF8 | docker exec -i csbot-pg psql -U postgres -d csbot -q
if ($LASTEXITCODE -ne 0) { throw "套用 schema 失敗。" }
Write-Ok "schema 套用完成"

# ---------------------------------------------------------------
Write-Step "啟動 Embedding 與 Reranker（CPU 版）"
Write-Warn2 "第一次執行需下載模型，約需 10-20 分鐘，請耐心等候"

# 1.5 版內建的 hf-hub 0.3.2 無法處理 HuggingFace 現行的相對路徑轉址，
# 會以 "relative URL without a base" 下載失敗。1.8 版已修正。
$TeiImage = "ghcr.io/huggingface/text-embeddings-inference:cpu-1.8"

$e = docker ps -a --filter "name=^csbot-embed$" --format "{{.Names}}"
if ($e -eq "csbot-embed") {
    docker start csbot-embed *> $null
    Write-Ok "容器 csbot-embed 已存在，已啟動"
} else {
    # 資源上限是必要的，不是保險：未設限時 TEI 預設開滿 tokenization workers
    # 與無上限批次，實測吃到 25GB，會排擠同機的其他系統。設限後記憶體
    # 25GB -> 4.1GB，回應反而更快（2026-08-04 實測）。
    docker run -d --name csbot-embed --restart always `
        --memory=6g --memory-swap=6g --cpus=8 `
        -p 127.0.0.1:18080:80 `
        -v csbot-models:/data `
        $TeiImage --model-id BAAI/bge-m3 `
        --tokenization-workers 4 --max-batch-tokens 8192 --auto-truncate --max-concurrent-requests 32
    if ($LASTEXITCODE -ne 0) { throw "建立 csbot-embed 失敗（可能是 18080 埠被占用或映像檔下載失敗）。" }
    Write-Ok "已建立容器 csbot-embed"
}

$r = docker ps -a --filter "name=^csbot-rerank$" --format "{{.Names}}"
if ($r -eq "csbot-rerank") {
    docker start csbot-rerank *> $null
    Write-Ok "容器 csbot-rerank 已存在，已啟動"
} else {
    # 維持 bge-reranker-base（與 setup-unix.sh 一致）。
    # 曾試 bge-reranker-v2-m3：官方無 ONNX，CPU 只能跑 safetensors，
    # 無上限時吃 19.9GB 壓垮同機系統，限 6GB 則 OOMKilled=true（實測）。
    # 換 reranker 前必須重新校準 MIN_RELEVANCE_SCORE——分數尺度不跨模型通用
    # （見 app/retrieval.py 的 rerank() 註解）。
    docker run -d --name csbot-rerank --restart always `
        --memory=4g --memory-swap=4g --cpus=8 `
        -p 127.0.0.1:18081:80 `
        -v csbot-models:/data `
        $TeiImage --model-id BAAI/bge-reranker-base `
        --tokenization-workers 4 --max-batch-tokens 8192 --auto-truncate
    if ($LASTEXITCODE -ne 0) { throw "建立 csbot-rerank 失敗（可能是 18081 埠被占用或映像檔下載失敗）。" }
    Write-Ok "已建立容器 csbot-rerank"
}

# ---------------------------------------------------------------
Write-Step "建立 .env"

if (-not (Test-Path ".\.env")) {
    Copy-Item ".\.env.example" ".\.env"
    # 把資料庫密碼換成本腳本實際使用的值
    (Get-Content ".\.env" -Raw -Encoding UTF8) `
        -replace "postgresql://postgres:postgres@127.0.0.1:15432/csbot", `
                 "postgresql://postgres:$PgPassword@127.0.0.1:15432/csbot" `
        | Set-Content ".\.env" -Encoding UTF8 -NoNewline
    Write-Ok "已從範本建立 .env"
    Write-Warn2 "請開啟 .env 填入 LLM_API_KEY 與 LINE 的兩組憑證"
} else {
    Write-Ok ".env 已存在，未覆蓋"
}

# ---------------------------------------------------------------
Write-Step "等待模型服務就緒"

function Test-Service($url, $body, $name) {
    foreach ($i in 1..90) {
        try {
            $null = Invoke-RestMethod -Uri $url -Method Post -Body $body `
                    -ContentType "application/json" -TimeoutSec 5
            return $true
        } catch {
            Start-Sleep -Seconds 10
            Write-Host "." -NoNewline
        }
    }
    return $false
}

Write-Host "  embedding" -NoNewline
$embedOk = Test-Service "http://127.0.0.1:18080/embed" '{"inputs":"測試"}' "embedding"
Write-Host ""
if ($embedOk) { Write-Ok "embedding 服務就緒" } else { Write-Warn2 "embedding 尚未就緒，可能仍在下載模型。稍後用 'docker logs csbot-embed' 查看" }

Write-Host "  reranker" -NoNewline
$rerankOk = Test-Service "http://127.0.0.1:18081/rerank" '{"query":"測試","texts":["測試內容"]}' "reranker"
Write-Host ""
if ($rerankOk) { Write-Ok "reranker 服務就緒" } else { Write-Warn2 "reranker 尚未就緒，可能仍在下載模型。稍後用 'docker logs csbot-rerank' 查看" }

# ---------------------------------------------------------------
Write-Step "完成"

Write-Host @"

接下來的步驟：

  1. 編輯 .env，填入 DeepSeek 與 LINE 的憑證

  2. 把 FAQ 的 Markdown 檔放進 data\ 資料夾，然後匯入知識庫：
       .\.venv\Scripts\python.exe scripts\ingest.py data\

  3. 啟動服務：
       .\.venv\Scripts\uvicorn.exe app.main:app --host 127.0.0.1 --port 8000

  4. 用 Tailscale Funnel 對外開放（詳見 WINDOWS-DEPLOY.md）：
       tailscale funnel --bg --https=443 localhost:8000

  5. 上線前務必跑檢索評測並校準門檻：
       .\.venv\Scripts\python.exe scripts\evaluate.py

"@ -ForegroundColor White
