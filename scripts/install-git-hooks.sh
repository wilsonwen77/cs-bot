#!/usr/bin/env bash
# 安裝 git 掛鉤。.git/hooks 不進版控，所以掛鉤要靠這支腳本裝，
# 換一台機器或重 clone 之後記得跑一次。
set -o pipefail
cd "$(dirname "$0")/.." || exit 1

HOOK=".git/hooks/pre-commit"
cat > "$HOOK" <<'HOOKEOF'
#!/usr/bin/env bash
# 一般 commit 只驗 staged 範圍；完整 tests/ 留在模組驗收、整合與部署前。
set -o pipefail
cd "$(git rev-parse --show-toplevel 2>/dev/null)" || {
  echo "PRECOMMIT_GIT_FAILED: 找不到專案 Git 根。" >&2
  exit 2
}
PY="./.venv/Scripts/python.exe"
[ -x "$PY" ] || PY="./.venv/bin/python"
if [ ! -x "$PY" ]; then
  echo "PRECOMMIT_PYTHON_REQUIRED: 找不到專案 venv Python，不能執行精準檢查。" >&2
  exit 2
fi
exec "$PY" scripts/verify_commit.py
HOOKEOF
chmod +x "$HOOK"
echo "已安裝：$HOOK"
echo "一般 commit：精準 staged 快檢；模組驗收／整合／部署前：bash scripts/verify.sh"
