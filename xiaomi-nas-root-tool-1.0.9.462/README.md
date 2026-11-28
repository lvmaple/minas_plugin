# xiaomi-nas-root-tool-1.0.9.462 — 小米智能存储（RP05）固件 1.0.9.x SSH 开启工具

旧工具（kid0114/xiaomi-nas-ssh-root-tool）依赖的 WebDAV 视频分段 shell 注入在固件 1.0.9.462 中已被修补。本工具基于新研究出的攻击链（uci heredoc 注入）实现——攻击链各环节均经真机逐一验证（注入构造、共享写入、preload 触发）；一键脚本做过函数级真机回归（证书解析/凭据获取/SMB 通道/触发 .so 汇编），端到端完整链未在裸机上整体重放（验证机已处于 root 态）。实测固件 1.0.9.462.F24C26D24-REL。

## 目录内容

| 文件 | 说明 |
|---|---|
| `xiaomi-nas-root.py` | 一键开启 SSH 脚本（mTLS 证书自动查找 / WebDAV 凭据现场获取不落盘 / 触发 .so 现场汇编） |
| `USAGE.md` | 脚本使用说明（前置条件、参数、注意事项） |
| `技术复盘.md` | 技术复盘文档（链路原理、各步骤坑位、修复建议） |
| `requirements.txt` | Python 依赖（keystone-engine，标准库之外唯一依赖） |

## 快速开始

```powershell
pip install -r requirements.txt
python xiaomi-nas-root.py <NAS_IP>
```

前置：本机已安装「小米智能存储」桌面端并登录过目标 NAS（自有设备）。

**说明**：本工具只获取本机会话，不做重启持久化。SMB 步骤先查询账号，只在空闲槽位新建临时配置，读回核实实际 ID；同名账号或槽位已满时停止并保留原配置。覆盖 `/etc/ld.so.preload` 前先读回原文件，非空则备份，触发与清理均优先恢复原内容；步骤②③任何失败路径输出带口令指纹归属的清理命令并在控制台交代临时账号口令；自动清理用原生 socket，不依赖 WSL/nc；`--cleanup` 可随时删除本 UID 遗留的临时 SMB 账号（无需 root）。ssh 密钥、keystone 与触发 .so 的本地预检先于 NAS 端任何变更执行；`net use` 挂载失败带出 rc 与原始输出（1219 多凭据冲突附处置提示），挂载与收尾超时不再以未处理异常退出。详见 `USAGE.md`。目录名中的 `1.0.9.462` 为实测验证的完整固件版本。

**有效性声明**：固件 1.0.10.499（2026-11 发布）已修复本链路（uci heredoc 全部改为 argv 传值、smb.conf 回显字段消毒、`force user` 特权账号黑名单、webdav 用户名格式校验），本工具在 1.0.10.499 及更新固件上不再可用；仅适用于 ≤1.0.9.463 或作为研究参考。1.0.10.499 请使用 [xiaomi-nas-root-tool-1.0.10.499](../xiaomi-nas-root-tool-1.0.10.499/README.md)。修补细节见[技术复盘](技术复盘.md)文末补记。

SMB 账号保护、preload 备份恢复、步骤②失败清理、net use 失败上报/超时处理与本地预检已做离线协议与清理沙箱回归，尚未在 NAS 上验证。
