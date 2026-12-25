#!/usr/bin/env sh
# 容器入口：等数据库 → 建表/建默认库 → 同时拉起 API 与界面。
# 想只跑其中一半时，用环境变量 START_API=0 / START_UI=0 关掉另一个。
set -eu

echo "[entrypoint] 等待数据库…"
python - <<'PY'
import sys
import time

from src import db

last = ""
for attempt in range(1, 61):
    try:
        handle = db.database()
        if handle.ping():
            print(f"[entrypoint] 数据库就绪：{handle.info()}")
            break
    except Exception as exc:  # 容器编排下 DB 晚于 app 启动是常态
        last = str(exc)
        print(f"  第 {attempt} 次连接失败：{last[:160]}")
    time.sleep(2)
else:
    print("[entrypoint] 数据库始终不可用，退出", file=sys.stderr)
    sys.exit(1)
PY

echo "[entrypoint] 初始化知识库布局…"
python - <<'PY'
from src import kb

kb.ensure_layout()
print("[entrypoint] 完成")
PY

API_PORT="${API_PORT:-8600}"
UI_PORT="${UI_PORT:-8501}"
START_API="${START_API:-1}"
START_UI="${START_UI:-1}"

if [ "$START_API" = "1" ]; then
    python api.py --host 0.0.0.0 --port "$API_PORT" &
    API_PID=$!
    echo "[entrypoint] API 已启动 :$API_PORT"
fi

if [ "$START_UI" = "1" ]; then
    # Vue 前台（web/dist）静态托管到 UI_PORT，并把 /api/* 反代给本机 API
    python serve_web.py --host 0.0.0.0 --port "$UI_PORT" --api-port "$API_PORT" &
    UI_PID=$!
    echo "[entrypoint] 界面已启动 :$UI_PORT"
fi

cleanup() {
    echo "[entrypoint] 收到停止信号，正在退出…"
    [ -n "${API_PID:-}" ] && kill "$API_PID" 2>/dev/null || true
    [ -n "${UI_PID:-}" ] && kill "$UI_PID" 2>/dev/null || true
}
trap cleanup INT TERM

wait
