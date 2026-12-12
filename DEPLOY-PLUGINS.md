# 小米 NAS 插件统一部署入口

在仓库根目录运行 `python deploy-plugins.py`。脚本会读取本地配置，或询问 NAS 地址、米家用户数字 UID 等信息；验证连接通道可用且 NAS 端拥有 root 权限后，列出可部署插件。输入编号或插件 ID 部署一个插件，输入逗号分隔的多个编号部署多个，输入 `a` 部署全部，输入 `0` 则不部署任何插件。

## 连接通道（固件 1.0.9.462 起支持双通道）

| 通道 | 用法 | 说明 |
|---|---|---|
| **socat**（推荐） | `--channel socat` | 经 root shell TCP 通道（默认 2323 端口）执行命令 + WebDAV（mTLS 证书，端口 5000）上传。**对固件 dropbear exec bug 免疫**——SSH 认证能过但命令无输出时，此通道依然可用 |
| ssh | `--channel ssh` | 传统 scp+ssh。要求 NAS 端 SSH exec 正常 |

`--channel auto`（默认）：Windows 上选 socat，其他平台选 ssh。socat 通道前置条件：NAS 上已开启 socat root shell（2323 端口，开启方式见工具包 `xiaomi-nas-root-tool-1.0.9.462/` 内文档）；本机存在桌面端生成的 mTLS 客户端证书（`minasCert` 目录，自动搜索，可用 `--cert-dir` 指定）。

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

`host` 填 NAS 的 IP 或主机名，`uid` 填米家用户数字 UID（不带 `u`）；这两项留空时，脚本运行时会交互询问。`ssh_key` 填 SSH 私钥文件的绝对路径（不是密钥内容），留空使用 SSH 默认配置。其余字段保持默认即可。字段值会原样传给脚本，不要把说明文字写进值里。

`deploy-config.json` 已被 Git 忽略。新增字段：`channel`（ssh/socat/auto）、`shell_port`（socat root shell 端口）、`cert_dir`（socat 通道的 mTLS 证书目录）。ssh 通道的 `transport`/`ssh_key` 语义不变：Windows 上 `auto` 优先使用 WSL 中的 `ssh` 和 `scp`；首次连接新 NAS 时应先手动确认主机密钥。

## 常用命令

```powershell
python .\deploy-plugins.py --list
python .\deploy-plugins.py --channel socat              # Windows 推荐：对 dropbear bug 免疫
python .\deploy-plugins.py --channel socat --select sysmon,motrix
python .\deploy-plugins.py --select none                # 只验证连接不部署
```

命令行参数可以覆盖配置文件，完整列表见 `python deploy-plugins.py --help`。脚本只打包和上传被选中的插件，然后调用该插件自带的 NAS 端安装脚本。sysmon 使用 `deploy/deploy2.sh`；Motrix 还会收到 NAS 地址参数。没有 `INFO` 和安装脚本的目录不会出现在菜单中。选择多个插件时，任何一个安装失败都会停止后续安装。

安装脚本会修改 NAS 上的插件目录、注册信息和相关服务。运行前请确认选择的插件及其专属部署要求；例如 Motrix 要求 NAS 上已有相应 Docker 镜像。

## 部署内置的真机经验（自动处理，无需手动干预）

1. **CRLF 分流**：打包时自动重写部署包——仅对 `.sh/.py/.cgi/.lua/.json/INFO/control` 等文本做 CRLF 修正，png/woff 等二进制原样保留（真机事故教训：`tr` 碰 PNG 会删掉 0x0D 字节导致图标损坏）
   nc 执行的脚本文本也会在本地编码前统一为 LF，避免 Windows 换行导致 Bash 失败；base64 传输后的正文不再经过 `tr` 改写。
2. **PATH 补全**：socat 通道执行时自动 `export PATH=$PATH:/usr/sbin:/sbin`（iptables 等工具在 /sbin，非交互 shell 找不到）
3. SSH 根据远端退出状态判定部署结果。socat 在本次安装命令成功后返回独立标记。缺少标记时停止后续部署并保留本次暂存目录供排查。
4. **HTTP 响应**：获取 WebDAV 凭据时使用 Python 标准库处理 Content-Length、连接关闭及单块/多块 chunked 响应，完整读取后再解析 JSON。HTTP 错误或传输截断不会缓存为成功结果，可以重新请求。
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
