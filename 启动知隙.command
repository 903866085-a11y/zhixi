#!/bin/bash
# 知隙 · 一键启动（macOS 双击运行；也可在终端执行）
# 关闭本窗口或按 Ctrl+C 即停止服务。
cd "$(dirname "$0")" || exit 1

APP_DIR="$(pwd)/mvp/app"
PORT="${ZHIXI_PORT:-8765}"
URL="http://127.0.0.1:${PORT}"

open_url() {
  if [ "$(uname -s)" = "Darwin" ] && command -v open >/dev/null 2>&1; then
    open "$1"
  else
    echo "请在浏览器打开：$1"
  fi
}

deps_ok() {
  "$1" - <<'PY' >/dev/null 2>&1
import pypdfium2, pdfminer, pypdf, requests, docx, reportlab
PY
}

echo "知隙 · 文献缺口与选题评审"
echo "----------------------------------------"

if ! command -v python3 >/dev/null 2>&1; then
  echo "未找到 python3。请先安装 Python 3.10 或更高版本：https://www.python.org/downloads/"
  read -r -p "按回车键关闭…" _
  exit 1
fi

# 依次尝试本机可用的 Python，选第一个六项依赖均可导入的解释器（避免 pip 装在一个 Python、双击用了另一个）
PYBIN=""
for cand in python3 python3.13 python3.12 python3.11 python3.10 python3.9; do
  if command -v "$cand" >/dev/null 2>&1 && deps_ok "$cand"; then
    PYBIN="$cand"
    break
  fi
done

# 方案 B：旧版 Python（如 3.9）+ 新版 reportlab（要求 3.10+）时，自动安装兼容版本
if [ -z "$PYBIN" ] && command -v python3 >/dev/null 2>&1; then
  PYVER="$(python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null)"
  RL_ERR="$(python3 - <<'PY' 2>&1
try:
    import reportlab
except Exception as e:
    print('%s: %s' % (type(e).__name__, e))
PY
)"
  NEED_RL_FIX=0
  case "$RL_ERR" in
    *"requires 3.10"*) NEED_RL_FIX=1 ;;
  esac
  if [ "$NEED_RL_FIX" = "0" ] && [ -n "$RL_ERR" ]; then
    case "$PYVER" in
      3.7|3.8|3.9) NEED_RL_FIX=1 ;;
    esac
  fi
  if [ "$NEED_RL_FIX" = "1" ]; then
    echo "检测到 reportlab 与当前 Python 版本不兼容（当前 Python ${PYVER:-未知}）。"
    echo "原因：$(echo "$RL_ERR" | head -n 1)"
    echo "正在安装兼容版本 reportlab==4.2.5（仅安装到当前用户，不改系统 Python）…"
    echo ""
    if python3 -m pip install --user --disable-pip-version-check "reportlab==4.2.5"; then
      echo ""
      if deps_ok python3; then
        PYBIN="python3"
        echo "reportlab 已修复，继续启动。"
      fi
    else
      echo ""
      echo "自动安装未成功，请手动执行："
      echo "  $(command -v python3) -m pip install --user \"reportlab==4.2.5\""
    fi
  fi
fi

if [ -z "$PYBIN" ]; then
  echo "缺少运行依赖（或依赖装在了另一个 Python 下）。"
  echo "当前 python3：$(command -v python3)（$(python3 -V 2>&1)）"
  echo ""
  echo "各项检查结果："
  python3 - <<'PY'
mods = [('pypdfium2', 'pypdfium2'), ('pdfminer', 'pdfminer.six'), ('pypdf', 'pypdf'),
        ('requests', 'requests'), ('docx', 'python-docx'), ('reportlab', 'reportlab')]
for mod, pkg in mods:
    try:
        __import__(mod)
        print('  已安装      %s' % pkg)
    except Exception as e:
        print('  缺失/异常   %s（%s: %s）' % (pkg, type(e).__name__, str(e)[:70]))
PY
  echo ""
  echo "请用同一个 python3 安装（复制下面整行到终端执行）："
  echo ""
  echo "  $(command -v python3) -m pip install --user pypdfium2 pdfminer.six pypdf requests python-docx reportlab"
  echo ""
  echo "若报错含 “reportlab requires 3.10+”，请改用兼容版本："
  echo "  $(command -v python3) -m pip install --user \"reportlab==4.2.5\""
  echo ""
  echo "如提示“externally managed”或安装后仍报错，请把上面的检查结果发给我。"
  read -r -p "按回车键关闭…" _
  exit 1
fi

if [ "$PYBIN" != "python3" ]; then
  echo "使用 $PYBIN 启动（该解释器已包含全部依赖）。"
fi

if curl -fsS "${URL}/api/health" >/dev/null 2>&1; then
  echo "知隙已在运行：${URL}"
  open_url "${URL}"
  sleep 1
  exit 0
fi

cd "$APP_DIR" || exit 1
echo "正在启动：${URL}"
echo "首次使用请在页面右上「设置」填写 Base URL、API Key 与模型名。"
echo "如只想离线体验，可在终端执行：LLM_MODE=mock ./启动知隙.command"
echo "----------------------------------------"

"$PYBIN" server.py &
SERVER_PID=$!
cleanup() { kill "$SERVER_PID" 2>/dev/null; }
trap cleanup EXIT INT TERM

for _ in $(seq 1 60); do
  if curl -fsS "${URL}/api/health" >/dev/null 2>&1; then
    open_url "${URL}"
    break
  fi
  if ! kill -0 "$SERVER_PID" 2>/dev/null; then
    echo ""
    echo "启动失败：服务进程已退出。若端口被占用，可换端口启动："
    echo "  ZHIXI_PORT=8766 ./启动知隙.command"
    read -r -p "按回车键关闭…" _
    exit 1
  fi
  sleep 0.5
done

wait "$SERVER_PID"
