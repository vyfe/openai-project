#!/bin/bash
# openai-project 后端（uWSGI）守护脚本
#
# 背景：生产机只有 1.7G 内存，uWSGI master 曾被 OOM Killer 杀掉，
#       而服务器上没有 systemd unit / crontab 看门狗，master 一死服务就长期离线
#       （实测 2026-11-26 21:18 崩过一次，到 11-28 仍未恢复）。
#
# 用途：挂到宝塔「计划任务」里每分钟跑一次：
#       - 探活 127.0.0.1:39997/health，异常则拉起 uWSGI
#       - 冷却只用于「拉起后仍未就绪」的失败重试，避免代码本身有问题时
#         每分钟重启一次；「服务正常跑着之后又被杀掉」属于必须立刻恢复的场景，
#         不受冷却限制。
#
# 用法（宝塔计划任务 → Shell 脚本，间隔 1 分钟）：
#   sudo -u lighthouse bash -c '/home/lighthouse/openai-project/keepalive-server.sh'
#
set -u

SERVER_DIR="/home/lighthouse/openai-project/cyf/project/server"
UWSGI_BIN="/home/lighthouse/.local/bin/uwsgi"
SERVER_PORT=39997
HEALTH_URL="http://127.0.0.1:${SERVER_PORT}/health"
COOLDOWN_SECONDS=180
STATE_DIR="/home/lighthouse/openai-project/.keepalive"
LAST_ATTEMPT_FILE="${STATE_DIR}/last_attempt_ts"
LAST_FAIL_FILE="${STATE_DIR}/last_fail_ts"

log() {
    echo "$(date '+%Y-%m-%d %H:%M:%S') [keepalive] $*"
}

mkdir -p "$STATE_DIR" 2>/dev/null || true

read_ts() {
    local f="$1" v
    [ -f "$f" ] || { echo 0; return; }
    v=$(cat "$f" 2>/dev/null || echo 0)
    case "$v" in
        ''|*[!0-9]*) echo 0 ;;
        *) echo "$v" ;;
    esac
}

now_ts=$(date +%s)

# ---------------------------------------------------------------- 探活
# 只有 /health 真的返回 200 才算健康；端口在但接口不响应同样按异常处理。
if curl -fsS --max-time 5 "$HEALTH_URL" >/dev/null 2>&1; then
    exit 0
fi

log "健康检查失败（${HEALTH_URL}），准备拉起服务"

# ---------------------------------------------------------------- 失败冷却
# 上一次拉起尝试没能让服务就绪 → 说明可能是代码/配置坏了，退避后再试，
# 免得每分钟重启一次刷日志。
last_fail=$(read_ts "$LAST_FAIL_FILE")
if [ "$last_fail" -gt 0 ]; then
    elapsed=$((now_ts - last_fail))
    if [ "$elapsed" -lt "$COOLDOWN_SECONDS" ]; then
        log "上次拉起未成功（${elapsed}s 前），冷却中（${COOLDOWN_SECONDS}s），本次跳过"
        exit 0
    fi
fi

echo "$now_ts" > "$LAST_ATTEMPT_FILE" 2>/dev/null || true

# ---------------------------------------------------------------- 清理僵留进程
# 端口有监听但 /health 不通，多半是 master 死了 worker 还在；先清干净再拉起。
if pgrep -f "[u]wsgi --ini" >/dev/null 2>&1; then
    log "检测到残留 uWSGI 进程，先停止"
    for pid in $(pgrep -f "[u]wsgi --ini"); do
        kill "$pid" >/dev/null 2>&1 || true
    done
    sleep 3
    for pid in $(pgrep -f "[u]wsgi --ini"); do
        kill -9 "$pid" >/dev/null 2>&1 || true
    done
    sleep 1
fi

# ---------------------------------------------------------------- 拉起
if [ ! -x "$UWSGI_BIN" ]; then
    log "uWSGI 可执行文件不存在：${UWSGI_BIN}"
    date +%s > "$LAST_FAIL_FILE" 2>/dev/null || true
    exit 1
fi
if [ ! -d "$SERVER_DIR" ]; then
    log "服务目录不存在：${SERVER_DIR}"
    date +%s > "$LAST_FAIL_FILE" 2>/dev/null || true
    exit 1
fi

log "启动 uWSGI ..."
cd "$SERVER_DIR" || { log "无法进入 ${SERVER_DIR}"; exit 1; }
nohup "$UWSGI_BIN" --ini ./conf/uwsgi.ini >> logs/platform/uwsgi.boot.log 2>&1 &

# uWSGI 加载 WSGI app 需要十几秒，等它起来再验一次
for _ in $(seq 1 24); do
    sleep 5
    if curl -fsS --max-time 5 "$HEALTH_URL" >/dev/null 2>&1; then
        log "服务已恢复：${HEALTH_URL}"
        rm -f "$LAST_FAIL_FILE" 2>/dev/null || true
        exit 0
    fi
done

log "拉起后仍未通过健康检查，请查看 ${SERVER_DIR}/logs/platform/uwsgi.log 与 uwsgi.boot.log"
date +%s > "$LAST_FAIL_FILE" 2>/dev/null || true
exit 1
