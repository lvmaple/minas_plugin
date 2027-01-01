# Docker 控制台插件 — 部署指南

> 插件名：`dockerctl` ｜ 端口：`9302` ｜ 完整 Docker 管理控制台

---

## 功能模块

| 模块 | 功能 |
|------|------|
| **概览** | 运行统计、状态分布、快捷入口 |
| **容器** | 列表/搜索/启动/停止/重启/删除/日志/详情（端口+挂载） |
| **镜像** | 列表/搜索/拉取/删除/一键部署 |
| **部署** | 表单部署（端口/挂载/环境变量/重启策略）+ Compose YAML 部署 |
| **存储** | 存储卷列表/创建/删除 |
| **网络** | 网络列表/创建/删除（bridge/macvlan/overlay） |

---

## API 一览

| 方法 | 路径 | 说明 |
|------|------|------|
| GET | `/api/health` | 健康检查 |
| GET | `/api/info` | Docker 版本 + 系统信息 |
| GET | `/api/overview` | 统计概览 |
| GET | `/api/containers?all=1` | 容器列表 |
| GET | `/api/containers/:id` | 容器详情 |
| GET | `/api/containers/:id/logs?tail=200` | 容器日志 |
| GET | `/api/containers/:id/stats` | 资源占用 |
| POST | `/api/containers/:id/{start,stop,restart,pause,unpause,kill,remove}` | 容器操作 |
| GET | `/api/images` | 镜像列表 |
| GET | `/api/images/:id` | 按镜像 ID 查询详情 |
| POST | `/api/images/pull` | 拉取镜像 |
| POST | `/api/images/remove` | 请求体传 `{"image":"org/app:v1"}`，悬空镜像传镜像 ID |
| POST | `/api/images/:id/remove` | 兼容原有客户端，带斜杠的镜像名请使用上面的接口 |
| **POST** | **`/api/deploy/run`** | **部署容器（表单模式）** |
| **POST** | **`/api/deploy/compose`** | **部署 Compose 项目** |
| GET | `/api/compose` | 查询 Compose 项目及容器，查询失败的项目带有 `error`，部署清理未完成的项目带有 `deployment_failed` |
| POST | `/api/compose/:name/start` | 按已保存的 YAML 执行 `up -d`，无需提交配置 |
| POST | `/api/compose/:name/down` | 停止项目，保留 YAML |
| POST | `/api/compose/:name/remove` | 停止并删除项目，停止失败时保留配置 |
| GET | `/api/volumes` | 存储卷列表 |
| POST | `/api/volumes` | 创建存储卷 |
| POST | `/api/volumes/:name/remove` | 删除存储卷 |
| GET | `/api/networks` | 网络列表 |
| POST | `/api/networks` | 创建网络 |
| POST | `/api/networks/:id/remove` | 删除网络 |

---

## 部署到 NAS

在仓库根目录运行 `python -X utf8 deploy-plugins.py --select dockerctl`。PowerShell 入口 `xiaomi-nas-plugin-dockerctl/deploy/package-and-upload.ps1` 调用同一工具，支持 `-OnlyPack` 离线打包。默认通道为 `socat`，通道要求和配置见[统一部署说明](../DEPLOY-PLUGINS.md)。部署完成后可直接跳到[验证清单](#验证清单)。

**使用拉取代理时**，默认助手需要本地已有指定版本的 Skopeo 镜像。首次使用或清理镜像后，请先在「镜像 → 拉取」中清空代理，选择直连并拉取以下完整镜像名。成功后再填写代理拉取目标镜像。助手只检查本地镜像，不会自动下载。普通直连拉取和已通过 `SKOPEO_BIN` 指定原生 Skopeo 的部署无需此步骤。

```text
quay.io/skopeo/stable@sha256:064d2cefb512c97d5a22979599ca05b7198fd6176494a634e1f31bd6b5fbd77a
```

拉取镜像时，即使一直没有进度输出，控制台也会在 30 分钟后终止超时的拉取进程。查询容器详情、日志或镜像详情失败时，侧栏会显示错误。切换查看对象后，旧请求的结果不会覆盖新内容。

升级时若旧控制台停止失败，部署会中止。写入服务文件、重载 systemd 或启用服务失败时，安装和开机恢复脚本会返回错误。修复原因后再重试。

表单部署和一键部署均可按镜像 ID 使用无标签镜像。启动命令和额外参数中的引号、转义符必须完整，格式有误时不会创建容器。

使用 Compose 时，请确认 `dockerctl.service` 的运行环境可执行 `docker compose version`，或能从 `PATH` 找到独立版 `docker-compose`。所有项目操作都优先使用前者。独立版通过 `ps -q` 查询容器，项目列表中的 `services` 每项仅包含 `ID`。项目卡片显示本次查询返回的容器数量。

停止项目会保留 YAML 并移除项目容器，包括此前从 YAML 中删除的服务所遗留的容器。项目卡片上的「启动」按已保存的 YAML 重建并启动服务，不使用编辑框内容。若同名项目的容器配置路径与控制台项目路径不一致，部署、更新、启动、停止和删除操作都会中止。请先核对容器所属项目。

部署失败后，控制台会恢复已有项目的 YAML。部署或启动失败时，控制台按项目名、配置文件路径和操作前的服务清单，停止并移除本轮新增服务的容器。不会删除数据卷，也不会自动移除原服务的替换容器。Compose 已对原服务做出的更改可能仍然生效。若清理失败，项目会保留在列表中并显示提示。检查容器后，可再次启动、停止、删除或部署该项目，控制台会先重试清理。

删除项目时，如果容器已停止但项目目录未能删除，控制台会报告失败并尝试保留 YAML，方便处理目录权限等问题后重试。已删除的其他项目文件不会自动恢复。

## 旧版手工部署参考

以下步骤仅供维护已有手工安装时参考，要求可用的 SSH 远程执行和 SCP 上传。原厂固件若只能通过 SSH 认证，请使用上面的统一入口。手工复制文件不会执行统一安装脚本中的开机恢复配置。

### 1. 上传插件

```bash
# 打包本地目录
# tar czf dockerctl.tar.gz -C xiaomi-nas-plugin-dockerctl .

scp dockerctl.tar.gz u<NAS_UID>@<NAS_IP>:/tmp/
ssh u<NAS_UID>@<NAS_IP>

mkdir -p /home/u<NAS_UID>/plugin/dockerctl
tar xzf /tmp/dockerctl.tar.gz -C /home/u<NAS_UID>/plugin/dockerctl

chown -R u<NAS_UID>:u<NAS_UID> /home/u<NAS_UID>/plugin/dockerctl
chmod +x /home/u<NAS_UID>/plugin/dockerctl/scripts/control
chmod +x /home/u<NAS_UID>/plugin/dockerctl/src/ui/dockerctl.cgi
chmod +x /home/u<NAS_UID>/plugin/dockerctl/src/files/server.sh
```

### 2. www 软链 + 图标

```bash
ln -sfn /home/u<NAS_UID>/plugin/dockerctl/src/ui \
        /data/plugin/www/u<NAS_UID>/dockerctl

cp /home/u<NAS_UID>/plugin/dockerctl/src/ui/icon.png \
   /data/plugin/www/icon/dockerctl.icon   # 需自行准备 300×300 PNG

chown -R u<NAS_UID>:u<NAS_UID> \
    /data/plugin/www/u<NAS_UID>/dockerctl \
    /data/plugin/www/icon/dockerctl.icon
```

### 3. 注册 .list

参考 `deploy/list-entry.json`，合并到 `/data/plugin/u<NAS_UID>.list`。
**修改前务必备份！**

### 4. 启动服务

```bash
/home/u<NAS_UID>/plugin/dockerctl/scripts/control postinstall
/home/u<NAS_UID>/plugin/dockerctl/scripts/control start

# 验证
curl -s http://127.0.0.1:9302/api/health
curl -s http://127.0.0.1:9302/api/overview
```

### 5. Nginx 反代（可选，API 直连用）

在 `/etc/nginx/conf.d/luci/plugincenter.conf` **顶部**添加：

```nginx
location ~ ^/plugin/u?<NAS_UID>/dockerctl/api/ {
    rewrite ^/plugin/u?<NAS_UID>/dockerctl/(api/.*)$ /$1 break;
    proxy_pass http://127.0.0.1:9302;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_http_version 1.1;
    add_header Access-Control-Allow-Origin "*" always;
    add_header Cache-Control "no-store";
}
```

`nginx -t && nginx -s reload`

---

## 验证清单

- [ ] `curl -s http://127.0.0.1:9302/api/health` → `{"ok":true,...}`
- [ ] `curl -s http://127.0.0.1:9302/api/overview` → 统计 JSON
- [ ] `curl -s http://127.0.0.1:9302/api/containers` → 容器列表
- [ ] `plugincenter -u u<NAS_UID> list | grep dockerctl` → code=0
- [ ] App 显示「Docker 控制台」图标
- [ ] 手机端 + 桌面端均可正常打开
- [ ] 表单部署容器成功
- [ ] Compose 部署成功
- [ ] 存储卷/网络创建删除成功

---

## 真机环境适配

| 项目 | 说明 |
|------|------|
| Docker CLI | `/data/docker/docker`（`DOCKER_BIN` 可覆盖） |
| Compose 目录 | `/data/backup/plugins/dockerctl/compose/` |
| 端口 | 9302 |
| 桌面端 | `apiUrl()` 自动剥盘符前缀 |
| 滚动 | `#scroll-wrap` 内层滚动（Electron 兼容） |

---

## 卸载

手动卸载时，用管理员身份执行以下步骤，先将 `<NAS_UID>` 替换为插件所属用户的数字 UID。两个卸载钩子会写入持久标记，停止并移除 `dockerctl.service` 和 `dockerctl-restore.service`。如果钩子报错，请先解决停服或权限问题，再删除插件目录。

```bash
(
  set -e
  uid='<NAS_UID>'
  case "$uid" in ''|*[!0-9]*) echo '请填写数字 UID' >&2; exit 1 ;; esac
  plugin="/home/u$uid/plugin/dockerctl"
  "$plugin/scripts/control" preuninstall
  "$plugin/scripts/control" postuninstall
  test -d /data/backup/plugins/dockerctl/owner/inactive
  rm -rf "$plugin"
  rm -f "/data/plugin/www/u$uid/dockerctl"
  rm -f /data/plugin/www/icon/dockerctl.icon
)
```

执行成功后，从 `/data/plugin/u<NAS_UID>.list` 移除 `dockerctl` 条目。保留 `/data/backup/plugins/dockerctl/` 中的停用标记和 Compose 项目。重新部署会清除标记并恢复开机启动。
