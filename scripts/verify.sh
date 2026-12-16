#!/usr/bin/env bash
# 單一驗證入口。人跟機器都跑這一個指令，不會出現「我跑的跟你跑的不一樣」。
#
# 用法：
#   bash scripts/verify.sh          完整驗證（提交前用）
#   bash scripts/verify.sh --fast   只跑不需資料庫的部分（開發中反覆用）
set -o pipefail

cd "$(dirname "$0")/.." || exit 1

PY="./.venv/Scripts/python.exe"
[ -x "$PY" ] || PY="./.venv/bin/python"
if [ ! -x "$PY" ]; then
  echo "VERIFY-DEP-MISSING: 找不到專案 venv 的 python。缺依賴是依賴失敗，不是可以略過驗證。" >&2
  exit 2
fi

ARGS=(-m pytest tests/ -q --ignore=tests/live_qa_optimization.py -p no:cacheprovider)
# 2026-09-02：全套並行化。串行 203 秒、-n auto 實測 40～85 秒，三連跑
# 1046/4/2/474 四組計數逐項一致——隔離 schema（隨機命名、用完即丟）的設計
# 本來就是為併發安全建的，這裡只是兌現它。
# xdist 裝不出來就退回串行：慢 3 分鐘但驗證範圍一個字不少；
# 這裡的 fail-safe 是「退回慢路」，不是「跳過驗證」——後者才是不可接受的。
if "$PY" -c "import xdist" 2>/dev/null; then
  # --dist loadgroup：帶 xdist_group 標記的測試整組進同一個 worker、依序跑。
  # 沒有它，「靠前一條留下髒狀態」的測試（如 test_chat_rate_limit_isolation）
  # 會被拆進不同 process 而空虛地通過——綠的，但什麼都沒證明。
  #
  # 2026-09-03（團隊 准 C-7）：這台機器 `-n auto` 解析成 36 個 worker，
  # 4GB 記憶體直接 MemoryError、xdist 崩潰——同一天撞了兩次，都是假紅。
  # 用 xdist 官方環境變數把 auto 的答案鎖在 4（實測 60~120 秒、三連綠）；
  # 已自行設定者尊重原值，gate 指令本身一字不動。
  export PYTEST_XDIST_AUTO_NUM_WORKERS="${PYTEST_XDIST_AUTO_NUM_WORKERS:-4}"
  ARGS+=(-n auto --dist loadgroup)
else
  echo "== 注意：pytest-xdist 不可用，退回串行全套（約多 3 分鐘）。" >&2
fi
if [ "$1" = "--fast" ]; then
  # 這裡原本有五行 --ignore。2026-09-02 實測拿掉：
  #   前四個是空砲——那四個檔只有 async def main()、沒有 test_ 函式，
  #   `pytest --collect-only` 對它們收集到 0 個測試，本來就不會跑
  #   （這是個更大的洞：它們從來沒被驗過）。
  #   第五個 test_admin_invites_db.py 現在走 db_guard，沒有資料庫時會自己
  #   降成有紀錄的 skip，不需要在這裡消音。
  # 留著失效的 --ignore 比拿掉更糟：它看起來像有在保護，實際上什麼都沒擋。
  #
  # 那個「更大的洞」同日已補：六個只有 async def main() 的資料庫測試檔
  # （usage_ledger / admin_preview / provider_online_usage / admin_conversations_usage /
  #   background_provider_jobs / knowledge_publish_jobs）已改寫成 pytest 收得到的測試，
  # 共 41 個，全部走 db_guard。所以這裡不需要再為它們加任何 --ignore：
  # 快速模式靠下面那行宣告讓它們降成有紀錄的 skip，完整模式則會真的跑到。
  #
  # 快速模式＝明白宣告「這一輪不驗資料庫那一段」。
  # 用宣告而不是再多加幾個 --ignore，是因為宣告會在報告結尾印出
  # 「哪一項保護沒跑到」；--ignore 則是連痕跡都不留。
  export CSBOT_TESTS_WITHOUT_DB=1
  echo "== 快速模式：已宣告 CSBOT_TESTS_WITHOUT_DB=1，資料庫那一段不會驗到。"
  echo "   提交前請跑不帶參數的 bash scripts/verify.sh。"
elif [ -n "$CSBOT_TESTS_WITHOUT_DB" ]; then
  # 完整模式自己不宣告，但也不偷偷把別人的宣告拿掉——
  # 宣告只有一個定義（環境變數），這裡再蓋一次只會讓人搞不清楚到底聽誰的。
  # 改成講出代價：提交前的關卡少驗了資料庫那一段。
  echo "== 注意：環境已宣告 CSBOT_TESTS_WITHOUT_DB=$CSBOT_TESTS_WITHOUT_DB。" >&2
  echo "   完整模式仍會跑，但需要真資料庫的那幾項會變成 skip，結尾會列出是哪幾項。" >&2
  echo "   若這台其實連得到資料庫，請把這個變數拿掉再跑一次，才算真的驗過。" >&2
fi
# 完整模式沒有宣告時就維持預設：沒有資料庫該紅就紅。
# 2026-09-02 審查證實：安靜 skip 會讓工作台排序改壞了退出碼仍是 0。

echo "== 執行驗證：$PY ${ARGS[*]}"
"$PY" "${ARGS[@]}"
STATUS=$?

if [ $STATUS -eq 0 ]; then
  echo "== 驗證通過（exit 0）"
else
  echo "== 驗證失敗（exit $STATUS）。請修好再提交。" >&2
  echo "   緊急略過是 git commit --no-verify，但沒有任何機制能記錄你略過了，" >&2
  echo "   所以請自己在提交訊息裡寫清楚原因——那是唯一的紀錄。" >&2
fi
exit $STATUS
