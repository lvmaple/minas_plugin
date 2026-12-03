#!/bin/sh
# dockerctl 一键部署脚本 — 在小米 NAS 上以 root 执行
# 用法: sh deploy.sh <uid>
# 示例: sh deploy.sh <NAS_UID>
#
# 重启持久化（三层保险，经验来自 sysmon 真机实测）：
#   ① 端口注册进 /etc/config/plugin 的 ports 表（系统开机只认表内插件）
#   ② 源码备份到 /data/backup/plugins/（/data 分区重启不丢）
#   ③ dockerctl-restore.service 开机自愈（恢复目录/软链/.list/unit 并启动服务）
set -e

UID_NUM="${1:-}"
case "$UID_NUM" in
    ''|*[!0-9]*) echo "UID 必须是数字" >&2; exit 2 ;;
esac
PLUGIN="dockerctl"
USER_NAME="u${UID_NUM}"
SRC_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
HOME_DIR="/home/${USER_NAME}/plugin/${PLUGIN}"
WWW_DIR="/data/plugin/www/${USER_NAME}"
ICON_DST="/data/plugin/www/icon/${PLUGIN}.icon"
LIST_FILE="/data/plugin/${USER_NAME}.list"
NGINX_CONF="/etc/nginx/conf.d/luci/plugincenter.conf"
BACKUP_DIR="/data/backup/plugins/${PLUGIN}"
RESTORE_UNIT="/etc/systemd/system/${PLUGIN}-restore.service"
STAMP="$(date +%F-%H%M%S)"
PORT="9302"
BOOT_REGISTRATION="${SRC_ROOT}/deploy/boot_registration.py"
[ -f "$BOOT_REGISTRATION" ] || BOOT_REGISTRATION="${SRC_ROOT}/../nas-recovery/boot_registration.py"
[ -f "$BOOT_REGISTRATION" ] || { echo 'Package missing boot_registration.py' >&2; exit 1; }
BOOT_HELPER="$(dirname "$BOOT_REGISTRATION")/plugincenter-boot.sh"
[ -f "$BOOT_HELPER" ] || { echo 'Package missing plugincenter-boot.sh' >&2; exit 1; }
DESC="Docker 控制台：容器管理、镜像仓库、一键部署、存储卷与网络管理"
PKGSIZE="$(python3 -c "import json;print(json.load(open('${SRC_ROOT}/INFO'))['size'])" 2>/dev/null || echo 40000)"

echo "==> [1/7] 备份 .list / nginx 配置"
[ -f "$LIST_FILE" ] && cp "$LIST_FILE" "${LIST_FILE}.bak-${STAMP}" && echo "    → ${LIST_FILE}.bak-${STAMP}"
[ -f "$NGINX_CONF" ] && cp "$NGINX_CONF" "${NGINX_CONF}.bak-${STAMP}" && echo "    → ${NGINX_CONF}.bak-${STAMP}"

echo "==> [2/7] 校验恢复快照并发布插件目录和 .list 注册"
PLUGIN_GID="$(id -g "$USER_NAME")"
mkdir -p "$BACKUP_DIR"
PENDING_SNAPSHOT="$(mktemp -d "${BACKUP_DIR}/.snapshot-XXXXXXXX")"
trap 'rm -rf -- "$PENDING_SNAPSHOT"' 0
python3 -I -B - "$BOOT_REGISTRATION" "$SRC_ROOT" "$HOME_DIR" "$PENDING_SNAPSHOT" "$LIST_FILE" \
    "/run/lock/minas-plugin-restore.lock" "$PLUGIN" "$USER_NAME" "$PLUGIN_GID" <<'PYINSTALL'
from pathlib import Path
import runpy
import sys

module, source, home, pending, registry, lock, plugin, user, gid = sys.argv[1:]
runpy.run_path(module)['install_standard'](
    Path(source), Path(home), Path(pending), Path(registry), Path(lock), plugin, user, int(gid))
PYINSTALL

echo "==> [3/7] www 软链 + 图标"
mkdir -p "$WWW_DIR" "/data/plugin/www/icon"
ln -sfn "${HOME_DIR}/src/ui" "${WWW_DIR}/${PLUGIN}"
cp "${HOME_DIR}/src/ui/icon.png" "$ICON_DST"
chown "${USER_NAME}:${USER_NAME}" "$ICON_DST" 2>/dev/null || true

echo "==> [4/7] 启动服务（systemd；先停旧进程，确保加载新代码）"
sh "${HOME_DIR}/scripts/control" stop 2>/dev/null || true
if [ -d "/tmp/${PLUGIN}/compose" ]; then
    mkdir -p "${BACKUP_DIR}/compose"
    for old_project in "/tmp/${PLUGIN}/compose/"*; do
        [ -d "$old_project" ] || continue
        new_project="${BACKUP_DIR}/compose/${old_project##*/}"
        if [ ! -e "$new_project" ]; then
            cp -a "$old_project" "$new_project"
            echo "    已迁移 Compose 项目 ${old_project##*/}"
        fi
    done
fi
PLUG_SRC_DIR="${HOME_DIR}/src" PLUG_HOME_DIR="${HOME_DIR}" PLUG_USER="${USER_NAME}" \
  PLUG_PORT_ALLOC="${PORT}" sh "${HOME_DIR}/scripts/control" postinstall
sleep 2
curl -fsS --max-time 3 "http://127.0.0.1:${PORT}/api/health" || { echo "    ⚠️ 后端未响应，查看 journalctl -u ${PLUGIN}.service"; exit 1; }
echo ""

echo "==> [5/7] 注入 Nginx 反代规则"
# 不带 CORS 头（后端仅监听 127.0.0.1 + 同源访问，见 README 安全说明）
if [ -f "$NGINX_CONF" ]; then
  if ! grep -q "${PLUGIN}/api/" "$NGINX_CONF"; then
    python3 - "$NGINX_CONF" "$UID_NUM" "$PORT" "$PLUGIN" <<'PY'
import sys
path, uid, port, plugin = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]
block = f"""
# === {plugin} (auto-added) ===
location ~ ^/plugin/u?{uid}/{plugin}/api/ {{
  rewrite ^/plugin/u?{uid}/{plugin}/(api/.*)$ /$1 break;
  proxy_pass http://127.0.0.1:{port};
  proxy_set_header Host $host;
  proxy_set_header X-Real-IP $remote_addr;
  proxy_set_header X-Forwarded-Proto https;
  proxy_http_version 1.1;
  client_max_body_size 16m;
  proxy_read_timeout 330s;
  proxy_send_timeout 330s;
  add_header Cache-Control "no-store";
}}
# === /{plugin} ===
"""
with open(path) as f:
    lines = f.readlines()
out, inserted = [], False
for line in lines:
    if not inserted and "location /plugin" in line:
        out.append(block)   # 必须在 location /plugin 前缀之前
        inserted = True
    out.append(line)
if not inserted:
    out.append(block)
with open(path, "w") as f:
    f.writelines(out)
print("    已注入 nginx location")
PY
    nginx -t && nginx -s reload
  else
    echo "    ${PLUGIN} 规则已存在，跳过（如修改过请 nginx -t && nginx -s reload）"
  fi
else
  echo "    ⚠️ 未找到 $NGINX_CONF，请手动添加 ${PLUGIN}/api/ 反代（proxy_pass http://127.0.0.1:${PORT}）"
fi

echo "==> [6/7] 重启持久化三层保险"
echo "  ① 注册端口到 /etc/config/plugin ports 表"
python3 - "$UID_NUM" "$PORT" "$PLUGIN" <<'PY'
import json, sys
uid, port, plugin = sys.argv[1], int(sys.argv[2]), sys.argv[3]
for p in ["/etc/config/plugin", "/data/etc/upper/config/plugin"]:
    try:
        cfg = json.load(open(p))
    except FileNotFoundError:
        print(f"    跳过（不存在）: {p}")
        continue
    cfg.setdefault("ports", {})[plugin] = {f"u{uid}": port}
    json.dump(cfg, open(p, "w"), ensure_ascii=False, indent=1)
    print(f"    已注册 {plugin} → {p}")
PY

echo "  ② 发布已通过健康检查的恢复快照"
python3 -I -B - "$BOOT_REGISTRATION" "$HOME_DIR" "$PENDING_SNAPSHOT" "$LIST_FILE" \
    "/run/lock/minas-plugin-restore.lock" "$PLUGIN" <<'PYPUBLISH'
from pathlib import Path
import runpy
import sys

module, home, pending, registry, lock, plugin = sys.argv[1:]
runpy.run_path(module)['publish_standard'](Path(home), Path(pending), Path(registry), Path(lock), plugin)
PYPUBLISH
echo "  ③ 安装开机自愈服务 ${PLUGIN}-restore.service"
cat > "$PENDING_SNAPSHOT/restore.sh" <<'RST'
#!/bin/sh
set -e
# Use the same lock as deployment and the other boot restores.
if [ "${MINAS_PLUGIN_RESTORE_LOCKED:-0}" != 1 ]; then
    exec python3 - "$0" "$@" <<'PYLOCK'
import fcntl, os, subprocess, sys
os.makedirs("/run/lock", exist_ok=True)
with open("/run/lock/minas-plugin-restore.lock", "a") as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    result = subprocess.run(["/bin/sh", *sys.argv[1:]],
                            env=dict(os.environ, MINAS_PLUGIN_RESTORE_LOCKED="1"))
    sys.exit(result.returncode)
PYLOCK
fi
# dockerctl 开机自愈：系统重启会清掉手动插件目录与 .list，从 /data 备份恢复
UID_N=__DEPLOY_UID__
PLUGIN=dockerctl
PORT=9302
USER_NAME=u${UID_N}
HOME_DIR=/home/${USER_NAME}/plugin/${PLUGIN}
WWW_DIR=/data/plugin/www/${USER_NAME}
LIST_FILE=/data/plugin/${USER_NAME}.list
NGINX_CONF=/etc/nginx/conf.d/luci/plugincenter.conf
BACKUP_DIR=/data/backup/plugins/${PLUGIN}
# Restore the files and their registration together; skip explicitly disabled plugins.
active="$(python3 -I -B - "${BACKUP_DIR}/boot_registration.py" "$HOME_DIR" "$BACKUP_DIR" "$LIST_FILE" "$PLUGIN" <<'PYRESTORE'
from pathlib import Path
import runpy
import sys

module, home, backup, registry, plugin = sys.argv[1:]
restored = runpy.run_path(module)['restore_standard'](Path(home), Path(backup), Path(registry), plugin)
print('yes' if restored else 'no')
PYRESTORE
)"
[ "$active" = yes ] || exit 0

mkdir -p "${WWW_DIR}" /data/plugin/www/icon
ln -sfn "${HOME_DIR}/src/ui" "${WWW_DIR}/${PLUGIN}"
cp "${HOME_DIR}/src/ui/icon.png" "/data/plugin/www/icon/${PLUGIN}.icon" 2>/dev/null || true
chown "${USER_NAME}:${USER_NAME}" "/data/plugin/www/icon/${PLUGIN}.icon" 2>/dev/null || true

if [ -f "${HOME_DIR}/scripts/control" ]; then
    PLUG_SKIP_SERVICE_START=1 PLUG_SRC_DIR="${HOME_DIR}/src" PLUG_HOME_DIR="${HOME_DIR}" PLUG_USER="${USER_NAME}" \
      PLUG_PORT_ALLOC="${PORT}" sh "${HOME_DIR}/scripts/control" postinstall
fi

# 5) nginx 反代自愈（幂等；nginx 未就绪则稍候重试）
if [ -f "$NGINX_CONF" ] && ! grep -q "${PLUGIN}/api/" "$NGINX_CONF"; then
    sleep 3
    python3 - "$NGINX_CONF" "$UID_N" "$PORT" "$PLUGIN" <<'PY3'
import sys
path, uid, port, plugin = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]
block = f"""
# === {plugin} (auto-added) ===
location ~ ^/plugin/u?{uid}/{plugin}/api/ {{
  rewrite ^/plugin/u?{uid}/{plugin}/(api/.*)$ /$1 break;
  proxy_pass http://127.0.0.1:{port};
  proxy_set_header Host $host;
  proxy_set_header X-Real-IP $remote_addr;
  proxy_set_header X-Forwarded-Proto https;
  proxy_http_version 1.1;
  client_max_body_size 16m;
  proxy_read_timeout 330s;
  proxy_send_timeout 330s;
  add_header Cache-Control "no-store";
}}
# === /{plugin} ===
"""
with open(path) as f:
    lines = f.readlines()
out, inserted = [], False
for line in lines:
    if not inserted and "location /plugin" in line:
        out.append(block)
        inserted = True
    out.append(line)
if not inserted:
    out.append(block)
with open(path, "w") as f:
    f.writelines(out)
print("restore: nginx location 已注入")
PY3
    nginx -t && nginx -s reload || echo "restore: nginx reload 失败（稍后可手动 reload）"
fi
systemctl --no-block start "${PLUGIN}.service"
exit 0
RST
sed -i "s/^UID_N=__DEPLOY_UID__$/UID_N=${UID_NUM}/" "$PENDING_SNAPSHOT/restore.sh"
chmod +x "$PENDING_SNAPSHOT/restore.sh"
mv -f "$PENDING_SNAPSHOT/restore.sh" "${BACKUP_DIR}/restore.sh"
cat > "$RESTORE_UNIT" <<UNIT
[Unit]
Description=${PLUGIN} plugin restore on boot
After=network.target
Before=${PLUGIN}.service
ConditionPathExists=${BACKUP_DIR}/restore.sh

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/bin/sh ${BACKUP_DIR}/restore.sh

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable "${PLUGIN}-restore.service"
echo "    已启用（开机若插件目录被清会自动恢复）"

echo "==> [7/7] 验收"
systemctl is-active "${PLUGIN}.service" || true
systemctl is-enabled "${PLUGIN}-restore.service" || true
test -x "${HOME_DIR}/src/ui/${PLUGIN}.cgi" && echo "    cgi OK"
readlink "${WWW_DIR}/${PLUGIN}" || true
test -f "${BACKUP_DIR}/${PLUGIN}/INFO" && echo "    备份就位：${BACKUP_DIR}"
python3 -c "import json;print('    ports 表已含 ${PLUGIN}:', '${PLUGIN}' in json.load(open('/etc/config/plugin')).get('ports', {}))"
plugincenter -u "${USER_NAME}" list 2>/dev/null | grep -i "${PLUGIN}" || echo "    （plugincenter 不可用时跳过）"

echo ""
echo "✅ 部署完成。请完全退出米家 App / 桌面端后重进 → 应用市场 →「Docker 控制台」"
echo "   重启自愈：${RESTORE_UNIT}（备份在 ${BACKUP_DIR}）"
echo "   本次备份：${LIST_FILE}.bak-${STAMP} / ${NGINX_CONF}.bak-${STAMP}"
