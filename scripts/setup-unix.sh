#!/usr/bin/env bash
# 客服機器人 macOS / Linux 一鍵環境建置。
#
# 建立 Python 虛擬環境、安裝套件、用 Docker 起 PostgreSQL(pgvector)
# 與 embedding / reranker 服務、套用資料庫 schema。
#
# 可重複執行——已存在的容器會沿用，不會重複建立。
#
# 用法：
#   bash scripts/setup-unix.sh              # 完整安裝（需要 Docker）
#   bash scripts/setup-unix.sh --stub       # 用替身服務，不需要 Docker 跑模型

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

PG_PASSWORD="csbot_local_dev"
USE_STUB=0
[[ "${1:-}" == "--stub" ]] && USE_STUB=1

step() { printf '\n\033[36m=== %s ===\033[0m\n' "$1"; }
ok()   { printf '  \033[32m[OK]\033[0m %s\n' "$1"; }
warn() { printf '  \033[33m[!] \033[0m %s\n' "$1"; }
die()  { printf '\n\033[31m[錯誤]\033[0m %s\n' "$1" >&2; exit 1; }

# ---------------------------------------------------------------
step "檢查必要工具"

PYTHON=""
for cmd in python3.12 python3.11 python3; do
    if command -v "$cmd" >/dev/null 2>&1; then PYTHON="$(command -v "$cmd")"; break; fi
done
[[ -n "$PYTHON" ]] || die "找不到 Python 3。macOS 可用 'brew install python@3.12' 安裝。"

PY_VER="$("$PYTHON" -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')"
ok "Python $PY_VER：$PYTHON"

if ! command -v docker >/dev/null 2>&1; then
    die "找不到 docker。macOS 請安裝 Docker Desktop：https://www.docker.com/products/docker-desktop/"
fi
docker info >/dev/null 2>&1 || die "Docker 已安裝但沒有在執行，請先啟動 Docker Desktop。"
ok "Docker 可用"

# ---------------------------------------------------------------
step "建立 Python 虛擬環境"

if [[ ! -d .venv ]]; then
    "$PYTHON" -m venv .venv
    ok "已建立 .venv"
else
    ok ".venv 已存在，沿用"
fi

# 系統版 setuptools 可能過新導致 jieba 建置失敗，先升級到乾淨版本
./.venv/bin/python -m pip install --quiet --upgrade pip setuptools
./.venv/bin/pip install --quiet -r requirements.txt
ok "套件安裝完成"

# ---------------------------------------------------------------
step "啟動 PostgreSQL (pgvector)"

if docker ps -a --format '{{.Names}}' | grep -qx csbot-pg; then
    docker start csbot-pg >/dev/null
    ok "容器 csbot-pg 已存在，已啟動"
else
    docker run -d --name csbot-pg --restart always \
        -e POSTGRES_PASSWORD="$PG_PASSWORD" \
        -e POSTGRES_DB=csbot \
        -p 127.0.0.1:5432:5432 \
        -v csbot-pgdata:/var/lib/postgresql/data \
        pgvector/pgvector:pg16 >/dev/null
    ok "已建立容器 csbot-pg"
fi

printf '  等待資料庫就緒'
for _ in $(seq 1 60); do
    if docker exec csbot-pg pg_isready -U postgres >/dev/null 2>&1; then
        printf '\n'; ok "資料庫就緒"; break
    fi
    printf '.'; sleep 2
done
docker exec csbot-pg pg_isready -U postgres >/dev/null 2>&1 \
    || die "資料庫在 120 秒內沒有就緒，請看 'docker logs csbot-pg'。"

# ---------------------------------------------------------------
step "套用資料庫 schema"

docker exec -i csbot-pg psql -U postgres -d csbot -q < sql/schema.sql
ok "schema 套用完成"

# ---------------------------------------------------------------
if [[ $USE_STUB -eq 1 ]]; then
    step "跳過模型服務（--stub 模式）"
    warn "你選擇了替身模式：請另開一個終端機執行"
    warn "    ./.venv/bin/python tests/stub_services.py"
    warn "替身只驗證管線接得通，不具備語意檢索能力，正式使用請改回真模型。"
    EMBED_URL="http://127.0.0.1:8080/embed"
    RERANK_URL="http://127.0.0.1:8080/rerank"
else
    step "啟動 Embedding 與 Reranker（CPU 版）"
    warn "第一次執行需下載模型，約需 10-20 分鐘"

    TEI_IMAGE="ghcr.io/huggingface/text-embeddings-inference:cpu-1.5"

    if docker ps -a --format '{{.Names}}' | grep -qx csbot-embed; then
        docker start csbot-embed >/dev/null
        ok "容器 csbot-embed 已存在，已啟動"
    else
        docker run -d --name csbot-embed --restart always \
            -p 127.0.0.1:8080:80 -v csbot-models:/data \
            "$TEI_IMAGE" --model-id BAAI/bge-m3 >/dev/null
        ok "已建立容器 csbot-embed"
    fi

    if docker ps -a --format '{{.Names}}' | grep -qx csbot-rerank; then
        docker start csbot-rerank >/dev/null
        ok "容器 csbot-rerank 已存在，已啟動"
    else
        docker run -d --name csbot-rerank --restart always \
            -p 127.0.0.1:8081:80 -v csbot-models:/data \
            "$TEI_IMAGE" --model-id BAAI/bge-reranker-base >/dev/null
        ok "已建立容器 csbot-rerank"
    fi

    EMBED_URL="http://127.0.0.1:8080/embed"
    RERANK_URL="http://127.0.0.1:8081/rerank"
fi

# ---------------------------------------------------------------
step "建立 .env"

if [[ ! -f .env ]]; then
    cp .env.example .env
    # 換成本腳本實際使用的連線資訊（macOS 與 GNU sed 的 -i 語法不同，用暫存檔規避）
    sed "s|postgresql://postgres:postgres@localhost:5432/csbot|postgresql://postgres:${PG_PASSWORD}@127.0.0.1:5432/csbot|; \
         s|^EMBEDDING_URL=.*|EMBEDDING_URL=${EMBED_URL}|; \
         s|^RERANKER_URL=.*|RERANKER_URL=${RERANK_URL}|" .env > .env.tmp && mv .env.tmp .env
    ok "已從範本建立 .env"
    warn "請開啟 .env 填入 LLM_API_KEY 與 LINE 的兩組憑證"
else
    ok ".env 已存在，未覆蓋"
fi

# ---------------------------------------------------------------
step "完成"

cat <<'EOF'

接下來的步驟：

  1. 編輯 .env，填入 DeepSeek 與 LINE 的憑證

  2. 把 FAQ 的 Markdown 檔放進 data/ 資料夾，然後匯入知識庫：
       set -a && source .env && set +a
       ./.venv/bin/python scripts/ingest.py data/

  3. 先跑測試確認環境正常：
       ./.venv/bin/python tests/test_offline.py
       ./.venv/bin/python tests/test_integration.py

  4. 啟動服務：
       ./.venv/bin/uvicorn app.main:app --reload --port 8000

  5. 上線前務必跑檢索評測並校準門檻：
       ./.venv/bin/python scripts/evaluate.py

EOF
