# xiaomi-nas-root-tool-1.0.10.499 — 小米智能存储（RP05）固件 1.0.10.499 SSH 开启工具

固件 1.0.10.499 修掉了 1.0.9.462 时期的 uci heredoc 注入，旧工具随之失效。本工具基于对新固件的研究重新实现：WebDAV 可以把官方插件源码目录改名挪走，官方插件的网页入口（root 的 `plugin.cgi`）会执行该目录下的程序；程序以 NAS 用户身份运行后，`su -s /bin/sh root` 因 root 密码为空而直接成为 root。

**利用路径全程只用机主自己的凭据（桌面端证书 + WebDAV），不需要任何已有的 root 状态**。纯净版 PoC 连续三次成功（测试期间 root 账户行为官方镜像原值），一键脚本在同样的条件下全流程真机通过。实测固件 1.0.10.499。

## 目录内容

| 文件 | 说明 |
|---|---|
| `xiaomi-nas-root.py` | 一键脚本：取令牌与凭据 → 上传/解压 → 换入 cgi → 触发 → 还原校验 → 清理 |
| `minas_tool_common.py` | 脚本用到的传输层（mTLS / WebDAV）与 root payload，需与脚本放在同一目录 |
| `USAGE.md` | 使用说明（前置条件、参数、常见故障、清理行为） |
| `技术复盘.md` | 技术复盘文档（原理、各步骤坑位、修复建议） |
| `requirements.txt` | Python 依赖（无，纯标准库） |

## 快速开始

```powershell
python xiaomi-nas-root.py <NAS_IP>                   # 约半分钟, 立即生效（自动借用已装的第三方插件）
python xiaomi-nas-root.py <NAS_IP> --plugin xunlei   # 指定借用哪个插件的入口
python xiaomi-nas-root.py <NAS_IP> --restore         # 运行中断后把官方源码目录改回去（无需 root）
```

前置：本机已安装「小米智能存储」桌面端并登录过目标 NAS（自有设备）；NAS 上装有至少一个带网页入口的第三方插件（如迅雷、百度网盘）。

**说明**：本工具只获取本机会话，不做重启持久化。官方插件源码目录一个字节都不会被改——它只是被改了个名字、用完改回去，还原后脚本逐项比对（条目清单 + 各插件 cgi 的 sha256）与运行前一致，不一致即报警；`--restore` 在任何中断后都能把设备还原，不需要 root。SSH 密钥与 payload 的本地预检先于 NAS 端任何写入。目录名中的 `1.0.10.499` 为实测验证的完整固件版本。

**有效性声明**：相关组件（`plugin.cgi`、nginx 配置、PAM、账户文件）在 1.0.9.462 上相同，WebDAV 配置只多了一个 `nvme` 前缀，机制应当同样存在，但未在 462 真机上验证。

仅用于**自有设备**。详见 [USAGE.md](USAGE.md)。
