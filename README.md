# 小米 NAS 插件合集

本仓库包含四个小米智能存储插件、用于打包和部署它们的统一命令行工具，以及分别针对固件 1.0.9.462 和 1.0.10.499 的 SSH 开启工具。每个插件都可以独立阅读、修改和部署；首次使用建议先查看对应插件的说明。

## 插件一览

| 插件 | 功能 | 详细说明 |
| --- | --- | --- |
| Docker 控制台（`dockerctl`） | 管理容器、镜像、存储卷和网络，支持部署容器 | [README](xiaomi-nas-plugin-dockerctl/README.md) |
| Motrix 下载（`motrix`） | 通过 Motrix Server 管理下载任务 | [README](xiaomi-nas-plugin-motrix/README.md) |
| PC 备份（`pcbackup`） | v1.6.4：目录增量备份、原生直传及断点恢复；上传 6 并发、目录准备 2 批并发 | [README](xiaomi-nas-plugin-pcbackup/README.md) |
| 系统状态（`sysmon`） | 查看 CPU、内存、磁盘、温度、风扇和 Docker 状态 | [README](xiaomi-nas-plugin-sysmon/README.md) |

## SSH 开启工具

`xiaomi-nas-root-tool-1.0.9.462/` 是针对固件 1.0.9.462 的一键开启 SSH 工具（旧工具的 WebDAV 注入链已在该固件被修补，此为新链路）：mTLS 证书自动定位、凭据现场获取不落盘、触发载荷现场汇编；只获取本机会话、不做重启持久化，成功与失败路径均自动清理。详见其 [README](xiaomi-nas-root-tool-1.0.9.462/README.md) 与[技术复盘](xiaomi-nas-root-tool-1.0.9.462/技术复盘.md)。

**注意**：2026-11 发布的固件 **1.0.10.499** 已修复该工具的注入链路（uci heredoc 全部改为 argv 传值、smb.conf 字段消毒、force user 特权账号黑名单等），它仅适用于 ≤1.0.9.463 或作为研究参考。

`xiaomi-nas-root-tool-1.0.10.499/` 是针对固件 1.0.10.499 的新工具，纯 Python 标准库实现、无需安装依赖：WebDAV 可以把官方插件源码目录改名挪走，官方插件的网页入口（root 的 `plugin.cgi`）会执行该目录下的程序；程序以 NAS 用户身份运行后，`su -s /bin/sh root` 因 root 密码为空而直接成为 root。利用路径全程只用机主自己的凭据（桌面端证书 + WebDAV），约半分钟立即生效，需要一个已安装的第三方插件（如迅雷、百度网盘）；攻击路径与一键脚本均经自有设备真机验证。只获取本机会话、不做重启持久化；官方插件源码目录只改名不写入、用完逐项校验还原，中断后 `--restore` 自愈。详见其 [README](xiaomi-nas-root-tool-1.0.10.499/README.md) 与[技术复盘](xiaomi-nas-root-tool-1.0.10.499/技术复盘.md)。仅用于自有设备。

## 快速开始

本地需要 Python 3.10 或更新版本。四个插件的 `deploy/package-and-upload.ps1` 都调用仓库根目录的 `deploy-plugins.py`，共用配置和通道选择。以下命令在仓库根目录执行。

只想查看插件或离线打包时，无需配置 NAS 地址、UID 或证书。

```powershell
python -X utf8 deploy-plugins.py --list
.\xiaomi-nas-plugin-sysmon\deploy\package-and-upload.ps1 -OnlyPack
```

部署前请确认你已有受信任的 NAS 管理通道和管理员权限，并准备好米家用户的数字 UID（不带 `u`）。默认通道 `socat` 需要桌面端客户端证书，以及本机的 Bash、`timeout` 和 `nc`（Windows 需要在 WSL 中提供这些工具）。Motrix 还要求 NAS 上已有对应的 Docker 镜像。

```powershell
# 首次使用可复制配置模板，填写 host 和 uid
if (-not (Test-Path .\deploy-config.json)) {
    Copy-Item .\deploy-config.example.json .\deploy-config.json
}

# 仅检查连接，不上传或安装插件，也无法确认实际上传能否成功
python -X utf8 deploy-plugins.py --select none
```

根据需要选择一条命令部署。安装会修改 NAS 上的插件目录、注册信息和相关服务。

| 目标 | 命令 |
|---|---|
| 交互选择 | `python -X utf8 deploy-plugins.py` |
| 指定多个插件 | `python -X utf8 deploy-plugins.py --select sysmon,motrix` |
| 仅部署 sysmon | `.\xiaomi-nas-plugin-sysmon\deploy\package-and-upload.ps1` |

命令行参数优先于 `deploy-config.json`。所有平台在未设置 `channel` 或设为 `auto` 时都使用 `socat`，失败后停止。只有当固件支持 SSH 远程执行和 SCP 上传时，才可显式选择 `ssh`。详见[统一部署说明](DEPLOY-PLUGINS.md)。

## 仓库结构与开发

- `xiaomi-nas-plugin-*/`：插件源码、`INFO` 元数据、前端资源和各自的 `deploy/` 脚本。
- `xiaomi-nas-root-tool-1.0.9.462/`：固件 1.0.9.462 的 SSH 开启工具（脚本、使用说明、技术复盘）。
- `xiaomi-nas-root-tool-1.0.10.499/`：固件 1.0.10.499 的 SSH 开启工具（脚本、使用说明、技术复盘）。
- `deploy-plugins.py`：发现、打包并部署所选插件（ssh / socat 双通道）。
- `tests/`：统一部署工具的 `unittest` 测试。

修改统一部署工具后，在仓库根目录运行：

```powershell
python -X utf8 -m unittest discover -s tests -v
```

插件的开发与部署细节见各目录的 README，以及[插件开发规范](小米NAS插件开发规范.md)。该规范整理自小红书 @Jray 的[原笔记](https://xhslink.cn/o/2dZ8tvxM1SQ)（2026-09-02），并结合真机实测补充。贡献前请阅读 [Repository Guidelines](AGENTS.md)。不要提交 SSH 私钥、访问令牌、真实设备地址或本机部署配置。
