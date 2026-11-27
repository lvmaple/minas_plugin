# 小米 NAS 插件合集

本仓库包含四个小米智能存储插件、用于打包和部署它们的统一命令行工具，以及一个针对固件 1.0.9.462 的 SSH 开启工具。每个插件都可以独立阅读、修改和部署；首次使用建议先查看对应插件的说明。

## 插件一览

| 插件 | 功能 | 详细说明 |
| --- | --- | --- |
| Docker 控制台（`dockerctl`） | 管理容器、镜像、存储卷和网络，支持部署容器 | [README](xiaomi-nas-plugin-dockerctl/README.md) |
| Motrix 下载（`motrix`） | 通过 Motrix Server 管理下载任务 | [README](xiaomi-nas-plugin-motrix/README.md) |
| PC 备份（`pcbackup`） | v1.6.4：目录增量备份、原生直传及断点恢复；上传 6 并发、目录准备 2 批并发 | [README](xiaomi-nas-plugin-pcbackup/README.md) |
| 系统状态（`sysmon`） | 查看 CPU、内存、磁盘、温度、风扇和 Docker 状态 | [README](xiaomi-nas-plugin-sysmon/README.md) |

## SSH 开启工具

`xiaomi-nas-root-tool-1.0.9.462/` 是针对固件 1.0.9.462 的一键开启 SSH 工具（旧工具的 WebDAV 注入链已在该固件被修补，此为新链路）：mTLS 证书自动定位、凭据现场获取不落盘、触发载荷现场汇编；只获取本机会话、不做重启持久化，成功与失败路径均自动清理。详见其 [README](xiaomi-nas-root-tool-1.0.9.462/README.md) 与[技术复盘](xiaomi-nas-root-tool-1.0.9.462/技术复盘.md)。

**注意**：2026-11 发布的固件 **1.0.10.499** 已修复本工具的注入链路（uci heredoc 全部改为 argv 传值、smb.conf 字段消毒、force user 特权账号黑名单等），该工具在 1.0.10.499 及更新固件上**不再可用**，仅适用于 ≤1.0.9.463 或作为研究参考。厂商仍未改变"客户端证书认证即 root 上下文"的信任模型，相关研究见其[技术复盘](xiaomi-nas-root-tool-1.0.9.462/技术复盘.md)文末补记。

## 快速开始

本地需要 Python 3.10 或更新版本。部署需要可连接 NAS 的通道（SSH 或 socat root shell，见[统一部署说明](DEPLOY-PLUGINS.md)）、NAS 的 root 权限，以及米家用户的**数字 UID**（不带 `u` 前缀）。部分插件还有专属前提，例如 Motrix 需要 NAS 上已有对应 Docker 镜像，请先阅读插件说明。

在仓库根目录执行：

```powershell
# 仅查看可部署插件；不会连接 NAS
python -X utf8 .\deploy-plugins.py --list

# 复制配置模板，填写 host、uid、ssh_key 等本机信息
Copy-Item .\deploy-config.example.json .\deploy-config.json

# 交互式选择插件并部署
python -X utf8 .\deploy-plugins.py

# 或直接选择一个或多个插件
python -X utf8 .\deploy-plugins.py --select sysmon,motrix
```

`deploy-config.json` 已被 Git 忽略。也可以用 `--host`、`--uid`、`--ssh-key` 等参数临时覆盖配置；运行 `python -X utf8 deploy-plugins.py --help` 查看完整选项。

部署支持两种通道：**ssh**（传统 scp+ssh）与 **socat**（root shell + WebDAV mTLS 上传，对固件 dropbear exec bug 免疫，Windows 上 `--channel auto` 默认走此通道；前置条件是 NAS 已开启 socat root shell，可用上面的 SSH 工具完成）。通道细节与配置项见[统一部署说明](DEPLOY-PLUGINS.md)。首次经 SSH 连接 NAS 时，先在相同的 SSH 环境中确认主机密钥。

部署脚本会修改 NAS 的插件目录、注册信息和相关服务。只想检查连接、不上传或安装插件时，可运行 `python -X utf8 deploy-plugins.py --select none`。完整步骤见[统一部署说明](DEPLOY-PLUGINS.md)。

## 仓库结构与开发

- `xiaomi-nas-plugin-*/`：插件源码、`INFO` 元数据、前端资源和各自的 `deploy/` 脚本。
- `xiaomi-nas-root-tool-1.0.9.462/`：固件 1.0.9.462 的 SSH 开启工具（脚本、使用说明、技术复盘）。
- `deploy-plugins.py`：发现、打包并部署所选插件（ssh / socat 双通道）。
- `tests/`：统一部署工具的 `unittest` 测试。

修改统一部署工具后，在仓库根目录运行：

```powershell
python -X utf8 -m unittest discover -s tests -v
```

插件的开发与部署细节见各目录的 README，以及[插件开发规范](小米NAS插件开发规范.md)。该规范整理自小红书 @Jray 的[原笔记](https://xhslink.cn/o/2dZ8tvxM1SQ)（2026-09-02），并结合真机实测补充。贡献前请阅读 [Repository Guidelines](AGENTS.md)。不要提交 SSH 私钥、访问令牌、真实设备地址或本机部署配置。
