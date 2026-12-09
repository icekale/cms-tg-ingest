#!/usr/bin/env bash
# update-cms.sh — 安全升级 CMS 容器（含 STRM 守卫验证与自动回滚）。
#
# 用法：
#   ./update-cms.sh <CMS_COMPOSE_DIR> [新版本]
#
#   <CMS_COMPOSE_DIR>  CMS 的 docker-compose 项目目录
#                     （Unraid 上通常是 /boot/config/plugins/compose.manager/projects/CMS）
#   [新版本]          可选。指定则把 image 标签改为 imaliang/cloud-media-sync:<新版本>
#                     后重建；不指定则保持当前标签（用于"当前版本重装验证守卫"）。
#
# 流程：预检守卫文件 → 记录当前标签 → 备份 compose → 切换标签 → pull → up -d
#       → 等容器 running → verify.sh 验证守卫 → 失败自动回滚旧标签并重建。
#
# 设计目标：CMS 固定基线版本（如 0.4.9.1），升级永远显式指定新版本；守卫没装上
# 就自动回滚，绝不把"守卫失效的 CMS"留在线上。与 verify.sh、doctor.py 的
# cms_strm_guard 检查形成"升级闭环 + 日常监控"。

set -euo pipefail

CMS_DIR="${1:-}"
NEW_VERSION="${2:-}"
COMPOSE_FILE="docker-compose.yml"
# STRM 守卫文件路径。默认在 CMS compose 目录下找；Unraid 上守卫文件实际位于
# /mnt/user/appdata/cloud-media-sync/config/patches/sitecustomize.py（挂载进容器
# /config/patches），与 compose 项目目录不同，请用 CMS_GUARD_FILE 环境变量指定。
GUARD_FILE="${CMS_GUARD_FILE:-$CMS_DIR/config/patches/sitecustomize.py}"
VERIFY_SCRIPT="$(cd "$(dirname "$0")" && pwd)/verify.sh"

fail() {
    echo "FAIL: $*" >&2
    exit 1
}

if [ -z "$CMS_DIR" ]; then
    echo "用法: $0 <CMS_COMPOSE_DIR> [新版本]" >&2
    echo "例如: $0 /boot/config/plugins/compose.manager/projects/CMS 0.4.9.2" >&2
    exit 1
fi
if [ ! -f "$CMS_DIR/$COMPOSE_FILE" ]; then
    fail "找不到 $CMS_DIR/$COMPOSE_FILE（确认传入的是 CMS 的 compose 项目目录）"
fi
if [ ! -f "$GUARD_FILE" ]; then
    fail "找不到 STRM 守卫文件 $GUARD_FILE —— 先部署 sitecustomize.py，或用 CMS_GUARD_FILE 指定路径（Unraid 上通常是 /mnt/user/appdata/cloud-media-sync/config/patches/sitecustomize.py）"
fi
if [ ! -f "$VERIFY_SCRIPT" ]; then
    fail "找不到 verify.sh: $VERIFY_SCRIPT"
fi

cd "$CMS_DIR"

# Never infer the CMS service from the order of a Compose file.
SERVICE="${CMS_SERVICE:-cloud-media-sync}"
[[ "$SERVICE" =~ ^[a-zA-Z0-9][a-zA-Z0-9_.-]*$ ]] || fail "CMS_SERVICE 格式错误"
command -v jq >/dev/null || fail "读取 Compose 配置需要 jq"
PATCHER="$(dirname "$VERIFY_SCRIPT")/compose-image.awk"
[ -r "$PATCHER" ] || fail "缺少 compose-image.awk，请复制完整脚本目录"
service_image() {
    docker compose config --format json | jq -er --arg service "$SERVICE" '.services[$service].image | strings | select(length > 0)'
}
CURRENT_IMAGE=$(service_image) || fail "Compose 配置中没有带镜像的服务 $SERVICE"
echo "==> 目标服务: $SERVICE ($CURRENT_IMAGE)"
TARGET_IMAGE="$CURRENT_IMAGE"
BACKUP=""
TEMP_FILE=""
trap 'if [[ -n "$TEMP_FILE" ]]; then rm -f -- "$TEMP_FILE"; fi' EXIT
if [ -n "$NEW_VERSION" ]; then
    if [[ "$NEW_VERSION" =~ ^[A-Za-z0-9_.-]+$ ]]; then
        TARGET_IMAGE="imaliang/cloud-media-sync:$NEW_VERSION"
    else
        TARGET_IMAGE="$NEW_VERSION"
    fi
    [[ "$TARGET_IMAGE" =~ ^[A-Za-z0-9][A-Za-z0-9_./:@-]*$ ]] || fail "镜像引用格式错误"
    TEMP_FILE=$(mktemp "./.cms-compose.XXXXXX")
    cp -p -- "$COMPOSE_FILE" "$TEMP_FILE"
    awk -v service="$SERVICE" -v image="$TARGET_IMAGE" -f "$PATCHER" "$COMPOSE_FILE" > "$TEMP_FILE" || fail "服务 $SERVICE 缺少可明确替换的 image 行，原配置已保留"
    BACKUP=$(mktemp "./$COMPOSE_FILE.bak-XXXXXX")
    cp -p -- "$COMPOSE_FILE" "$BACKUP"
    mv -- "$TEMP_FILE" "$COMPOSE_FILE"
    TEMP_FILE=""
    if ! resolved=$(service_image) || [[ "$resolved" != "$TARGET_IMAGE" ]]; then
        cp -p -- "$BACKUP" "$COMPOSE_FILE"
        fail "生效的 Compose 配置与目标镜像不同，已恢复 $BACKUP"
    fi
    echo "==> 已备份 ${BACKUP}，目标镜像 ${TARGET_IMAGE}"
fi

rollback() {
    local reason="$1"
    if [[ -n "$BACKUP" ]]; then
        cp -p -- "$BACKUP" "$COMPOSE_FILE" || fail "${reason}；恢复 Compose 失败，备份位于 $BACKUP"
    fi
    if docker compose up -d --no-deps "$SERVICE"; then
        fail "${reason}；已重新应用原配置 ($CURRENT_IMAGE)"
    fi
    fail "${reason}；回滚也失败，请检查 ${SERVICE}，备份：${BACKUP:-未改动配置}"
}
if ! docker compose pull "$SERVICE"; then
    if [[ -n "$BACKUP" ]]; then cp -p -- "$BACKUP" "$COMPOSE_FILE"; fi
    fail "拉取镜像失败；原容器未切换"
fi
docker compose up -d --no-deps "$SERVICE" || rollback "容器重建失败"
CONTAINER_ID=$(docker compose ps -q "$SERVICE") || rollback "查询目标容器失败"
[[ "$CONTAINER_ID" =~ ^[a-fA-F0-9]{12,64}$ ]] || rollback "目标服务没有唯一的运行容器"
CMS_CONTAINER="$CONTAINER_ID" "$VERIFY_SCRIPT" || rollback "新容器的 STRM 守卫验证失败"
echo "==> 完成: 服务 ${SERVICE} 已更新到 ${TARGET_IMAGE}，STRM 守卫正常"
