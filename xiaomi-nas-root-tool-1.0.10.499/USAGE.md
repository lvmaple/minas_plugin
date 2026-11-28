# xiaomi-nas-root.py — 使用说明（固件 1.0.10.499）

## 前置条件

1. 本机已安装「小米智能存储」桌面端并**登录过目标 NAS**（客户端证书由 App 生成，脚本自动查找）
2. NAS 上装有至少一个**带网页入口的第三方插件**（迅雷、百度网盘这类，官方应用商店装的即可）——本工具借用它的入口
3. Python 3.9+，纯标准库，无需安装任何第三方包（`xiaomi-nas-root.py` 与 `minas_tool_common.py` 放在同一目录）

## 用法

```powershell
python xiaomi-nas-root.py <NAS_IP>
# 可选参数:
#   --cert-dir <路径>       指定证书目录（默认自动搜索 minasCert）
#   --shell-port 2323       root shell 端口
#   --plugin <插件名>       借用哪个插件的入口（默认自动选择）
#   --pool pool0            存储池在 WebDAV 里的一级目录名（默认 pool0）
#   --restore               只把被改名的官方插件源码目录改回去（无需 root, 运行中断后用）
#   --cleanup               只删除本工具的临时文件（无需 root）
```

默认流程：取插件入口令牌与 WebDAV 凭据 → 上传 root payload 与 cgi（zip 成员 0755 + 原厂解压接口）→ 官方源码目录改名、原位换入 cgi → 带令牌请求触发 → root payload 执行 → **还原官方目录并逐项校验** → 删除临时文件 → 验证 root shell。无论哪一步失败（包括 Ctrl+C），还原步骤都会执行。

## 常见故障

**"存储池里没有带网页入口的第三方插件"**：先确认 `--pool` 是装了插件的那个存储池；还没有第三方插件就去应用商店装迅雷/百度网盘。

**"当前 pluginsrc 不是本工具建的目录"**（还原时报）：说明插件目录里还有上次中断留下的备份目录，但 `pluginsrc` 这个位置上的东西不是本工具建的。脚本不会删除任何东西；官方目录完好地保存在备份目录里，打开 App 检查第三方插件是否正常后自行处理。

**"与运行前不一致"**：还原后的条目清单或 cgi 哈希与运行前不同——只可能是运行期间有插件被安装或更新。打开 App 检查插件状态即可；官方目录本身从未被改写。

**运行中被 Ctrl+C / 断网**：官方源码目录可能停在改名状态。重跑本脚本（开头自动还原）或 `--restore` 即可，不需要 root。

**找不到证书目录**：用 `--cert-dir` 指向桌面端安装目录下的 `minasCert`。

## 敏感信息处理

- **证书目录**：默认搜索常见路径，找不到时 `--cert-dir` 手动指定
- **插件入口令牌与 WebDAV 密码**：都经 mTLS 现场获取，只在内存里保存，**不落盘不显示**（令牌 30 分钟有效，每次运行现取）
- **SSH 密钥**：`~/.ssh/id_ed25519_minas` 不存在则现场生成，私钥只写本机

## 原理（5 步，约半分钟）

| 步骤 | 动作 | 原理 |
|---|---|---|
| ① | 证书 → get_access_token + get_pool_info | 插件入口令牌 + WebDAV 凭据 |
| ② | zip（成员 0755）+ 原厂解压接口 | `filemgr/decompress` 保留归档权限位 → 可执行 cgi |
| ③ | WebDAV 改名 `pluginsrc`、换入 cgi | 上一级 `plugin/` 对用户可写（原厂 `prepare_user` 的 771） |
| ④ | 带令牌 GET `/plugin/<uid>/<插件>/…` | root 的 `plugin.cgi` 沿链接执行它, 降为 NAS 用户 |
| ⑤ | cgi 内 `su -s /bin/sh root` | root 密码为空 + `nullok`（伪终端里执行） |

## 产物

- **root shell**：`nc <IP> 2323`（或 `wsl bash -c 'nc <IP> 2323'`）
- **SSH 22**：`ssh -i ~/.ssh/id_ed25519_minas root@<IP>`（公钥注入；本固件 dropbear 有 exec bug——认证可用但命令无输出）

**不做持久化**：本脚本只获取本机会话——无挂载钩子、无开机自启。设备重启后 **socat root shell 与 dropbear 服务消失**，需要时重新运行即可；**有意保留**：两处 SSH 公钥（`/etc/dropbear/authorized_keys`、root home 的 `~/.ssh/authorized_keys`）与出厂设备上 root home 改到 `/home/rootx` 的修改（原值 `/root` 只读，放不了公钥）——密钥认证重启后仍可用，如需彻底清除请删除这两处公钥行并把 home 改回 `/root`。是否及如何做持久化由使用者自行决定，不属于本脚本范围。

## 清理行为

- **官方插件源码目录永远被改回原名**：脚本只对它改名，从不写入；还原前先确认当前 `pluginsrc` 是本工具建的那棵树，否则停手报告。还原后与运行前逐项比对（条目清单 + 各插件 cgi 的 sha256），不一致即报警。
- 临时文件只在自己的目录 `pool0/data/minas-root-tool/`，失败路径也会尽力删除；目录里出现非本工具条目时停止并列出。
- 备份目录名形如 `pluginsrc.bak-minas-<8位十六进制>`，脚本只认识自己这个形态的名字。

## 注意事项

- 仅用于**自有设备**
- 换目录的窗口里（十几秒），被借用插件的网页入口指向本工具放的 cgi；运行中的插件进程不受影响。用完请确认脚本正常退出（输出"与运行前逐项一致"）。
- 运行期间请不要在 App 里安装/更新/卸载插件——还原校验会把这类变化当作不一致报警。
- `--pool` 只接受 `pool<数字>`。

## 离线回归

在仓库根目录执行：

```powershell
python -B -X utf8 -m unittest discover -s tests -p test_root_tool_499.py -v
```

测试替换 NAS 传输，禁止真实 socket 和远程进程调用。以上验证不代表 NAS 安装或完整 Root 链验证（完整链的真机验证见技术复盘第五节）。
