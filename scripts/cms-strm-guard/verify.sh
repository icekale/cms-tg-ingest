#!/usr/bin/env bash
# verify.sh — 检查 CMS 容器的 STRM 守卫（删除守卫 + 直链拦截守卫 + os 级删除兜底）是否安装并生效。
#
# 用法：
#   ./verify.sh                          # 本机 docker（Unraid 上直接跑）
#   ./verify.sh <ssh-host>               # 通过 SSH 检查（如 root@<unraid-ip>）
#
# 输出：
#   同时找到删除守卫、直链拦截守卫与 os 级删除兜底标记 → 通过
#   任一缺失 → 失败（CMS 可能更新过、模块/方法名变化，守卫静默失效）
#
# 守卫失效时请检查 sitecustomize.py 里的 _SELF_SHARE_URL_RE、
# _DIRECT_STRM_WRITER、_OS_STRM_GUARD_MARKER 和 _install_guard 的
# 模块/方法名是否与当前 CMS 版本一致。

set -euo pipefail

CONTAINER="${CMS_CONTAINER:-cloud-media-sync}"
# 注意：此 marker 与 sitecustomize.py / doctor.py / web_api.py 保持一致；
# 若自定义 marker，需同步修改这 4 处。
MARKER_DELETE="STRM-GUARD installed on MediaSync.delete_local_file"
MARKER_DIRECT="STRM-GUARD direct-strm-suppressor installed on"
MARKER_OS="STRM-GUARD os-level delete-protect installed on"
SSH_TARGET="${1:-}"

# Validate the name/ID before interpolating it into any remote shell command.
[[ "$CONTAINER" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]*$ ]] || { echo 'FAIL: 容器名格式错误'; exit 1; }
run_on_host() {
    if [[ -n "$SSH_TARGET" ]]; then
        ssh -o BatchMode=yes -o ConnectTimeout=5 -- "$SSH_TARGET" "$1"
    else
        bash -c "$1"
    fi
}

echo "==> 检查容器: $CONTAINER (${SSH_TARGET:-本机})"
if ! started=$(run_on_host "docker inspect --format '{{if .State.Running}}{{.State.StartedAt}}{{end}}' '$CONTAINER'") || [[ -z "$started" ]]; then
    echo "FAIL: 容器 $CONTAINER 未运行"
    exit 1
fi
[[ "$started" =~ ^[0-9TZtz.:+-]+$ ]] || { echo 'FAIL: 容器启动时间无效'; exit 1; }
# Only the current boot's markers count. A previous successful boot could mask a broken guard.
for ((i=0; i<=45; i++)); do
    if logs=$(run_on_host "docker logs --since '$started' '$CONTAINER' 2>&1") &&
        [[ "$logs" == *"$MARKER_DELETE"* && "$logs" == *"$MARKER_DIRECT"* && "$logs" == *"$MARKER_OS"* ]]; then
        echo "PASS: STRM 守卫全部安装"
        exit 0
    fi
    if (( i < 45 )); then sleep 2; fi
done
echo "FAIL: 容器 $CONTAINER 本次启动的日志缺少 STRM 守卫标记"
exit 1
