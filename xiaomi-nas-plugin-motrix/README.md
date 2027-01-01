# 小米 NAS Motrix 插件

小米智能存储上的 Motrix Server 容器与米家插件入口。当前固定使用官方 `ghcr.io/agalwood/motrix-server:2.0.0-beta.40` 镜像，适合本工程实测的 aarch64 NAS。

## 部署

部署前确认 NAS 上已有 `/data/docker/docker` 和上面指定的官方镜像。Docker Hub 在本机不可达，GHCR 可用。

从仓库根目录执行以下任一命令。PowerShell 脚本复用统一部署工具，默认使用已有的 `socat` 管理通道。若使用主机名连接，工具会在上传前从本机解析 NAS 的 IPv4 地址并传给安装脚本。若解析失败，可直接填写 NAS 的 IPv4 地址。只需离线打包时，给 PowerShell 脚本加 `-OnlyPack`。

- Python `python -X utf8 deploy-plugins.py --select motrix`
- PowerShell `.\xiaomi-nas-plugin-motrix\deploy\package-and-upload.ps1`

连接信息、证书和本地依赖见[统一部署说明](../DEPLOY-PLUGINS.md)。只有固件支持 SSH 远程执行和 SCP 上传时，才可显式选择 SSH。

从 NAS 插件图标打开 Motrix。插件首页直接加载官方 Motrix Web 界面，静态资源由插件提供，RPC 请求经 NAS 的插件地址转发。备用的简易任务页保存在 `manager.html`。插件代理在 NAS 端读取 `/data/motrix-server/data/operator-token` 向 Motrix 认证；用户无需查找或输入它，Operator token 也不会传给浏览器。插件接口使用专用随机凭据限制访问。容器的 8080 端口仅绑定 NAS 本机回环地址，不能从局域网直接访问。代理还把 `/rpc/query/`、`/rpc/command/` 下成功应答的纯文本结果包成 JSON：Motrix Web 对所有 RPC 应答都按 JSON 解析，而固定的 `2.0.0-beta.40` 对同步状态这类字符串结果返回不带引号的纯文本（上游自 v2.3.0 起改为返回 JSON），否则 Tracker 页面会一直显示“无法获取同步状态”，尽管同步本身成功。

持久数据：`/data/motrix-server/data`。默认下载目录为 `/nas/pool0/u<UID>/data/motrix-downloads`；添加任务或在通用设置中使用 Motrix 自带的服务器文件夹选择器，可改为 `/nas/pool0/u<UID>/data` 内的其他目录。容器仅挂载并允许这个用户的 `data` 目录，Motrix 会拒绝越界路径和符号链接逃逸。插件界面使用小米橙白配色。

插件仅在下载容器和 Web 代理均在运行时报告运行中。启用时若代理启动失败，插件会停止本次新启动的容器，保留此前已在运行的容器。解决代理故障后可重新启用。页面连接检查失败时只显示 HTTP 状态码或网络错误提示，再次检查成功后自动清除。

本插件使用平台的手动注册方法。`motrix-restore.service` 会在 NAS 重启后恢复插件目录、图标、列表条目和 Web 代理配置，再异步排入代理重启，让已运行的代理也刷新出站规则。`motrix-web-proxy.service` 通过仅 NAS 本地 root 可访问的 Unix socket 转发接口。容器本身由 Docker 的 `unless-stopped` 策略重启。

四个插件的开机恢复脚本共用恢复锁，串行更新插件列表和代理配置。Motrix 部署用这把锁先发布完整快照，再切换程序文件，原有运行目录留在原处。开机恢复按实际使用的插件文件更新注册版本和前端配置。

这台 NAS 的 Docker 默认网桥没有出站伪装规则，下载需要为 `motrix-server` 当前地址单独设置 `MOTRIX_EGRESS` 链。该步骤属于代理服务本身：`motrix-web-proxy.service` 启动前，由 root 预启动命令运行 `/data/backup/plugins/motrix/ensure-egress.sh`（代理进程仍以插件用户运行）。因此无论代理由旧恢复服务还是[挂盘后启动协调](../nas-recovery/README.md)拉起，规则都会随之刷新。预启动最多等待容器约 30 秒，只读取容器当前的网络模式和默认网桥 IPv4，仅对该地址、离开 `docker0` 的流量生效，重复执行不叠加规则。容器未运行、使用其他网络、地址无效或 `iptables` 失败时代理不会启动（systemd 按 `Restart=always` 重试），也不会去启动容器。已安装的 Motrix 必须完整重新部署才会获得这一步，只更新协调器不够。辅助脚本及其目录必须由 root 拥有且不允许插件用户写入，否则安装器拒绝生成服务单元；单元的 `ExecStartPre=+` 需要 systemd 231 及以上。Docker 重启后若容器地址变化，需要重启 `motrix-web-proxy.service` 更新规则。

资源补丁先在内存中转换并核对完整结果，通过后才写入。已经打过补丁或缺失上游资源的目录会明确报错，保留输入文件；请先覆盖原始资源再运行补丁。正常部署脚本会完成这次覆盖，可以重跑，也允许更新插件路径和接口凭据。

开机恢复优先使用明确传入的 NAS 地址，其次从默认路由和本机 IPv4 地址获取。地址获取失败或容器启动失败时，恢复服务每 5 秒重试。

## 本地回归

在工程根目录运行：

```powershell
python -X utf8 -m unittest discover -s tests -p test_motrix_deploy.py -v
python -X utf8 -m unittest discover -s tests -p test_deploy_plugins.py -v
```

资源补丁测试只操作上游资源的临时副本。恢复脚本测试使用隔离目录与命令替身，需在 Linux 或 WSL 运行；Windows 会跳过这些 Shell 用例。真实 TLS 用例使用 OpenSSL 生成临时测试证书，仅连接本机临时服务，不读取 NAS 凭据或访问 NAS；缺少 OpenSSL 时仍保留不依赖外部程序的 TLS 回归测试。

2026-10-26：第 1、8、11 项修复的相关回归共 28 项，已在 Linux/WSL 隔离环境通过，涵盖资源校验失败与部署重跑、真实双向 TLS、地址兜底及恢复失败重试。此次验证未部署到 NAS，也未进行真机开机恢复测试。

出站规则回归执行真实的辅助脚本，Docker 和 `iptables` 使用本地替身，不修改本机或 NAS 的防火墙。2026-12-03 真机重启后（见[挂盘后启动协调](../nas-recovery/README.md)），代理由协调器拉起，其预启动步骤随之执行，规则中的容器地址已随重启更新。2026-12-05 在同一次开机约 47 小时后复核：规则仍只匹配容器当前地址；经正式代理接口新建任务，从外网镜像站实际下载 140,420 字节的文件，内容摘要与 NAS 主机上取得的副本一致，出站规则计数随之增加，样本任务和文件已清除。未覆盖开机之后 Docker 重启、容器地址变化的情形，那时仍需重启 `motrix-web-proxy.service`。

2026-12-13：代理把字符串形式的 RPC 结果包成 JSON，新增回归 `MotrixProxyTests.test_string_rpc_results_are_sent_as_json`，`test_motrix_deploy.py` 共 42 项在 Windows 通过（35 项 Shell 用例按惯例跳过），仓库全量回归 422 项通过（67 项跳过）。真机核对分两步。部署前，把修改后的 `web_proxy.py` 放在 NAS 临时目录，用独立的 Unix socket 运行数秒后删除，已安装的代理未改动。2026-12-14 用 `deploy-plugins.py --select motrix` 重新部署后，已安装的代理和 `/data/backup/plugins/motrix` 里的快照都是新文件，下载容器没有重启；经已安装的代理查询 `query:getTrackerSyncStatus` 得到 `application/json` 的 `"idle"`，`healthz`、`auth/status`、`getTrackerList`、`getDisclaimerState`、`listTasks` 的应答正常，tracker 列表和任务不变，暂存目录已清理。没有从浏览器端打开 Tracker 页面核对。
