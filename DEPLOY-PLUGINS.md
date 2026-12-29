# 小米 NAS 插件统一部署入口

在仓库根目录运行 `python -X utf8 deploy-plugins.py`。工具读取配置并检查连接，随后列出可部署的插件。可以输入编号或插件 ID，多个选项用逗号分隔。输入 `a` 部署全部，输入 `0` 退出。

四个插件的 `deploy/package-and-upload.ps1` 都会自动选中各自的插件。使用这些脚本时，请保留仓库根目录的 `deploy-plugin-common.ps1` 和 `deploy-plugins.py`。两种入口都需要 Python 3.10 或更新版本。PowerShell 优先使用 `python`，找不到时使用 `python3`，执行失败不会换解释器重试。Linux 和 macOS 若只提供 `python3`，请用它代替下方 Python 命令中的 `python`。

PowerShell 用 `-File` 独立运行时保留 Python 的退出码，父脚本用 `&` 调用时可用 `try/catch` 捕获失败。用 `2>&1` 收集日志时，已安装插件的暂存目录清理警告会进入日志，脚本仍按安装结果返回。

## 连接通道

**所有平台默认使用 `socat`。** 工具先读取命令行中的通道选项，再查找配置文件的 `channel`。缺省或取值为 `auto` 时使用 `socat`，即使没有配置文件也一样。只有显式指定 `ssh` 才会走 SSH。连接或证书检查失败后停止，不会自动切换通道。

| 通道 | Python 参数 | PowerShell 参数 | 部署前提 |
|---|---|---|---|
| `socat` | `--channel socat` | `-Channel socat` | 已有受信任的 NAS 管理通道、管理员权限、桌面端生成的 mTLS 客户端证书和可用的 WebDAV 上传服务。本机需要 Bash、`timeout` 和 `nc`，Windows 需在 WSL 中提供这三个工具 |
| `ssh` | `--channel ssh` | `-Channel ssh` | 显式选择，且 NAS 支持 SSH 远程执行和 SCP 上传。本机需有可用的 `ssh`、`scp` 和已配置的非交互式认证 |

原厂固件 1.0.9.462 和 1.0.10.499 上曾出现 SSH 认证成功、远程命令与 SCP 仍不可用的情况。请勿仅凭能登录就选择 SSH。

socat 初始化时通过本地 CA 校验 TLS 证书链，再从服务端证书读取当前名称；仅这次探测关闭主机名匹配，正式连接同时校验证书链和主机名（固件升级会轮换设备证书 CN 的序列号，客户端证书与服务端证书的末段可能不一致，因此不能静默猜测客户端证书中的名称）。证书不可信或连接失败会明确报错。该探测不上传或安装插件；新固件（1.0.10.499+）nginx 对 LuCI 响应的 chunked 编码由标准 HTTP 解析器处理，通道已在 1.0.10.499 真机验证。若桌面端 App 在升级后报证书错误，重新登录刷新本地证书即可。

## 配置

可将 `deploy-config.example.json` 复制为 `deploy-config.json`，内容与下面一致：

```json
{
  "host": "",
  "uid": "",
  "ssh_key": "",
  "user": "root",
  "port": 22,
  "transport": "auto",
  "channel": "auto",
  "shell_port": 2323,
  "cert_dir": ""
}
```

命令行参数优先于配置文件，未指定的字段沿用配置，再使用默认值。仓库已忽略 `deploy-config.json`。完整参数见 `python -X utf8 deploy-plugins.py --help`。

- `host` 填 NAS 的 IPv4 地址或主机名，`uid` 填米家数字 UID（不带 `u`）。交互终端会询问缺失的值。PowerShell 可用 `-NasIp` 和 `-Uid` 覆盖这两项。
- `socat` 使用 `shell_port` 和 `cert_dir`。后者留空时自动查找桌面端的 `minasCert` 目录，也可用 Python 参数 `--cert-dir` 指定。
- `ssh` 使用 `user`、`port`、`transport` 和 `ssh_key`。PowerShell 的 `-User` 对应 SSH 用户。私钥字段只填文件路径，留空使用 SSH 默认配置。`transport: auto` 仅控制 SSH 的运行环境，Windows 检测到 WSL 时优先使用其中的 `ssh` 和 `scp`。首次连接前请在相同环境中核对主机密钥。

## 常用命令

以下示例均从仓库根目录运行。`--list`、`--pack-only` 和 PowerShell 的 `-OnlyPack` 可离线使用，无需提供连接信息。

```powershell
python -X utf8 deploy-plugins.py --list
python -X utf8 deploy-plugins.py --select sysmon --pack-only deploy-packages/sysmon.zip
.\xiaomi-nas-plugin-sysmon\deploy\package-and-upload.ps1 -OnlyPack
```

PowerShell 的 `-OnlyPack` 将 dockerctl、pcbackup 和 sysmon 的 ZIP 写到仓库根目录，文件名为 `<插件ID>-plugin.zip`。Motrix 保留原输出路径 `xiaomi-nas-plugin-motrix/motrix-plugin.zip`。需要自定义路径时用 Python 的 `--pack-only`。

`--select none` 会连接 NAS 并执行当前通道的前置检查，不会上传或安装插件。检查通过不保证 WebDAV 或 SCP 上传成功，也不代表插件能安装或正常启动。

```powershell
python -X utf8 deploy-plugins.py --select none
```

部署多个插件可用 `python -X utf8 deploy-plugins.py --select sysmon,motrix`。只部署 sysmon 也可用 PowerShell 入口 `.\xiaomi-nas-plugin-sysmon\deploy\package-and-upload.ps1 -Channel socat`。

两条通道都使用同一个插件包和 NAS 安装入口。sysmon 使用 `deploy/deploy2.sh`，其余三个使用 `deploy/deploy.sh`。按单个插件 ID 打包或部署时，只检查该插件的 `INFO` 和安装脚本。按 ID 部署时直接显示所选插件的名称、ID 和版本。编号选择和多选沿用 `--list` 的完整列表及顺序。

选择 Motrix 时，工具会在整批上传前将 NAS 主机名解析为 IPv4 地址，供 Motrix 安装脚本使用。SSH 和 socat 仍使用原连接地址。解析失败会停止本批部署，可将 `host` 改为 NAS 的 IPv4 地址后重试。离线打包和单独部署其他插件无需这一步。

批量部署时，准备、上传或安装失败都会停止后续部署。socat 安装结果未确认时会保留暂存目录，请先检查插件状态再决定是否重试。若提示“已安装，暂存目录清理未确认”，只需检查提示中的暂存目录，无需重新安装。工具会继续处理后续插件，全部安装成功时退出码为 0。

安装脚本会修改 NAS 上的插件目录、注册信息和相关服务。运行前请确认选择的插件及其专属部署要求；例如 Motrix 要求 NAS 上已有相应 Docker 镜像。

## 部署内置的真机经验（自动处理，无需手动干预）

1. **CRLF 分流**：打包时自动重写部署包——仅对 `.sh/.py/.cgi/.lua/.json/INFO/control` 等文本做 CRLF 修正，png/woff 等二进制原样保留（真机事故教训：`tr` 碰 PNG 会删掉 0x0D 字节导致图标损坏）
   nc 执行的脚本文本也会在本地编码前统一为 LF，避免 Windows 换行导致 Bash 失败；base64 传输后的正文不再经过 `tr` 改写。
2. **PATH 补全**：socat 通道执行时自动 `export PATH=$PATH:/usr/sbin:/sbin`（iptables 等工具在 /sbin，非交互 shell 找不到）
3. SSH 根据远端退出状态判定部署结果。socat 分别确认前置检查、暂存目录准备和安装结果。暂存目录未确认时不会上传，安装未确认时停止后续部署并保留本次暂存目录供排查。
4. 获取 WebDAV 凭据时，分块响应必须收到结束空行，依赖连接关闭判断长度的响应必须正常结束 TLS 连接。响应不完整时不会缓存凭据。WebDAV 上传仅在收到 HTTP 200、201 或 204 后继续安装。
5. **暂存目录权限**：上传前将部署暂存目录归属设为插件系统用户名 `u<uid>`，权限为 `755`，避免 root 创建的目录阻止 WebDAV 用户写入；米家数字 UID 不直接作为系统 UID 使用。

## 本地回归

```powershell
python -X utf8 -m unittest discover -s tests -p 'test_deploy*.py' -v
```

`test_deploy_socat.py` 覆盖 Windows/POSIX 短、长脚本的 LF/CRLF 传输、正文保持、分块 HTTP 响应、失败重试和上传前权限设置。命令传输只在本机临时目录用 Bash 回放，HTTP 和目录准备使用本地替身，不连接 NAS；Windows 需 WSL，Linux 需 Bash。

2026-12-04 在 Windows 通过 `python deploy-plugins.py --channel socat --select dockerctl` 完成真机部署复测。Dockerctl 重新启动后健康检查通过，Docker 守护进程和原有 5 个容器的运行状态保持一致。运行目录与恢复快照中的拉取助手均与安装包一致。

2026-10-26：新增 12 项回归在 Windows/WSL 通过，Linux/WSL 全部部署相关回归共 40 项通过。本次未执行 NAS 部署或真机任务验证。

持久化恢复回归：`python -X utf8 -m unittest discover -s tests -p test_plugin_persistence.py -v`。Shell 用例需在 Linux/WSL 运行，使用临时文件系统和命令替身，不访问 NAS。覆盖恢复服务与业务服务的启动顺序、PC 任务与断点迁移及保留、四插件同时恢复与失败重试。运行状态的迁移在将来实际更新时执行，本地测试不会改动 NAS 现有任务或备份数据。

本次新增 10 项持久化回归已在 Linux/WSL 通过，其中 5 万文件计划在恢复后由新后端进程读取并通过续传核对。PC 备份后端与前端上传代码未改动，继续保持上传 6 并发、目录准备 2 批并发。以上为部署前的隔离验证。

2026-10-26：持久化修复通过 [PR #6](https://github.com/lvmaple/minas_plugin/pull/6) 合并后，已在任务空闲时通过 nc 部署。此次仅更新生命周期、开机恢复脚本及相应服务配置，保留旧程序与配置的回滚副本，未重启 Motrix 下载容器。PC 备份已使用独立持久状态目录，迁移前后全部状态文件的路径、数量和内容摘要一致；任务列表与续传接口确认原任务、运行标识和已完成进度保留。四项业务服务正常、四项恢复服务已启用，HTTPS 接口使用桌面端证书验证通过，前端安装文件与 CGI 输出一致。回滚副本校验通过；程序回滚仍使用当前持久状态目录，避免退回部署时的旧断点。该次部署未重启 NAS，后续实机重启结果见下文。

同日后续执行了真实重启，以启动标识变化确认设备完成重启。开机日志记录，现有 `keep-plugins` 定时守护发现插件目录缺失后，调用本次部署的四个恢复脚本，约在开机后 7 分钟完成恢复；核验期间未人工启动插件。四项业务服务及健康接口正常，插件注册条目和代理规则均保留，Nginx 配置检查通过。PC 备份继续使用独立持久状态目录，任务配置、历史、清单、续传记录、原生上传代次和收尾回执的内容摘要与重启前一致，续传接口确认原运行标识和已完成进度保留；上传仍为 6 并发，目录准备仍为 2 批并发。

本轮验证的是已配置 `keep-plugins` 的实际恢复链路。四个 systemd 恢复单元虽为 `enabled`，但本次没有启动时间和执行日志，尚未独立验证其开机触发；不能将“已启用”等同于“本次已执行”。临时观察器和取报告目录已清理，备份数据未改动。

重启后设备地址可能变化。连接失败时先通过桌面端、米家或 mDNS 核对最新地址，再更新被 Git 忽略的 `deploy-config.json`；具体地址和设备标识不写入版本库。

## 可选：四插件挂盘后启动协调

[统一恢复说明](nas-recovery/README.md)提供独立的显式安装入口。正常部署会准备 RP05 `1.0.10.499` 原厂冷启动校验所需的本地目录和摘要；启用协调器前会只读检查四个插件的注册与文件，旧布局或摘要不匹配时先重新部署。四个插件共用存储池事件和定时兜底，只有依赖 Docker 的协调启动才等待 Docker 读到真实数据盘。此选项不自动接管现有部署或定时任务，也不重写厂商插件列表。

## 部署后的插件自愈（重要前置）

插件会被"打开应用市场"触发的 `plugincenter update` 对账清除（不在云端 server.list 的判"已下架"删除）。若 NAS 上已部署自愈机制（server.list 条目缓存 + 定时 cron 脚本，原理见工具包内《技术复盘.md》"运行期防删除"一节），无需额外操作；全新机器首次部署后需按同原理初始化自愈，否则打开应用市场即丢插件。
