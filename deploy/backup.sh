#!/usr/bin/env bash
# 备份：PostgreSQL 业务数据 + data 卷（向量库 / 上传文件 / 日志 / 评估批次）
#
# 用法（在项目根目录）：
#   ./deploy/backup.sh                 # 备份到 ./backups，保留最近 7 份
#   ./deploy/backup.sh /mnt/nas 30     # 备份到别处，保留 30 份
#
# 恢复：
#   gunzip -c backups/pg-xxx.sql.gz | docker compose exec -T db psql -U myrag myrag
#   docker run --rm -v myrag_myrag_data:/data -v "$(pwd)/backups:/backups" \
#     alpine sh -c "cd / && tar xzf /backups/data-xxx.tar.gz"
#   （卷名以 `docker volume ls` 为准：compose 项目名默认是 myrag）

set -euo pipefail

BACKUP_DIR=${1:-./backups}
KEEP=${2:-7}
STAMP=$(date +%Y%m%d-%H%M%S)

mkdir -p "$BACKUP_DIR"
cd "$(dirname "$0")/.."

POSTGRES_USER=$(grep -E '^POSTGRES_USER=' .env 2>/dev/null | cut -d= -f2 || true)
POSTGRES_USER=${POSTGRES_USER:-myrag}
POSTGRES_DB=$(grep -E '^POSTGRES_DB=' .env 2>/dev/null | cut -d= -f2 || true)
POSTGRES_DB=${POSTGRES_DB:-myrag}

echo "[1/3] 导出 PostgreSQL（$POSTGRES_DB）…"
docker compose exec -T db pg_dump -U "$POSTGRES_USER" "$POSTGRES_DB" \
  | gzip > "$BACKUP_DIR/pg-$STAMP.sql.gz"
echo "    → $BACKUP_DIR/pg-$STAMP.sql.gz"

echo "[2/3] 打包 data 卷（向量库 + 上传文件）…"
docker compose run --rm --no-deps \
  -v "$(cd "$BACKUP_DIR" && pwd):/backups" --entrypoint "" app \
  tar czf "/backups/data-$STAMP.tar.gz" /app/data
echo "    → $BACKUP_DIR/data-$STAMP.tar.gz"

echo "[3/3] 清理旧备份（保留最近 $KEEP 份）…"
for kind in pg data; do
  ls -1t "$BACKUP_DIR/$kind"-*.tar.gz "$BACKUP_DIR/$kind"-*.sql.gz 2>/dev/null \
    | tail -n +$((KEEP + 1)) | xargs -r rm -f
done

echo "完成："
ls -lh "$BACKUP_DIR" | tail -5

# 提醒：定时备份加一行 crontab（Linux）/ 任务计划（Windows）：
#   0 3 * * * cd /opt/myrag && ./deploy/backup.sh >> backups/backup.log 2>&1
