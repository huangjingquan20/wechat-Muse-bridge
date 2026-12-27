# Muse 安装和维护工具

在持久化的 Muse Linux 云电脑上保留完整仓库。环境需要 Bash、Python 3.12（含 venv 与 pip）、jq 和 flock。首次安装需要联网下载依赖和本地向量模型。命令从仓库根目录执行。

## 首次安装

```bash
bash examples/muse-tools/muse-setup.sh
```

安装程序创建项目专用的 `.venv`，准备本地模型，随后在同一个进程中把二维码编号交给登录函数。无需把编号复制进命令或日志。只安装依赖时加 `--install-only`。

1. 在 Muse 可持续查看输出的任务中启动。见到 `QR_IMAGE` 就在主聊天私下展示对应图片。如果返回 `QR_URL`，只在同一私有会话中展示。新码出现时替换旧码。不要把登录输出写进公共日志。
2. 主人扫码并确认后，看到 `BIND_WAITING:600` 立即提醒主人在 10 分钟内向机器人发一条微信。窗口内第一个发信人会被绑定，务必在主人在线时操作。超时后提醒主人并重新运行 `bash examples/muse-tools/muse-onboard.sh`。欢迎语中断时也用这条命令续传。
3. 已有登录和主人绑定会直接复用。确认登录失效时先暂停监听进程及 hook，再执行 `bash examples/muse-tools/muse-onboard.sh --rescan`，不修改主人名单。服务端仅拒绝主动推送时不要重新扫码。
4. 完成绑定后自动启动本地提醒和记忆服务。看到 `MEMORY_DEGRADED` 时使用本地备用检索与 Muse 主记忆。看到 `SCHEDULER_DEGRADED` 时提醒主人定时发送尚不可用。

## 接入 Muse 运行时

首次安装可提前设置绝对路径 `ILINK_DATA_DIR` 和 `ILINK_HOOK_STATE_DIR`。默认分别为 `$HOME/wechat-ilink-data` 和 `$HOME/hooks/state`。若项目原有 `data` 包含登录或主人文件，会优先沿用。多个目录冲突时显式指定原目录。路径存于 `.venv/.muse-paths`，不包含凭据。主聊天和 worker 执行 `source examples/muse-tools/env.sh` 后复用相同环境。

看到 `ONBOARD_OK` 后，由 Muse 在原生运行时注册下列任务，并应用根目录 AGENTS.md 的 worker 与主聊天约定。脚本本身没有权限替 Muse 创建原生任务。将脚本改为绝对路径，重复部署应复用原任务。

| 任务 | 调用方式 |
|---|---|
| 约每 5 秒一次的 hook，运行时注入 HATCH_HOOK_RUNTIME | `bash examples/muse-tools/run.sh watch` |
| 每 2 分钟一次的维护任务，输出交给主聊天处理 | `bash examples/muse-tools/run.sh dispatch` |

验证一次真实收发，再检查主聊天能否接收维护输出。仅安装完成无法证明这两项已可用。已有混合部署应继续沿用配置好的 daemon，由 keeper 维护。在只有 hook 的新环境中不要安装示例 systemd 模板。

## 诊断、修复与卸载

| 命令 | 行为 |
|---|---|
| `bash examples/muse-tools/muse-doctor.sh` | 检查依赖、安装与绑定、离线健康、窗口、本地提醒及记忆服务。退出码 0 表示本机检查通过，1 表示警告，2 表示需要处理的错误。不会向微信发消息或验证实时票据。 |
| `bash examples/muse-tools/muse-repair.sh` | 重建缺失的虚拟环境并补装依赖，重新准备本地模型，检查现有绑定，确保后台服务启动，最后运行诊断。不会修改主人、清空账本或发起扫码。 |
| `bash examples/muse-tools/muse-uninstall.sh` | 预览卸载，不执行变更。 |
| `bash examples/muse-tools/muse-uninstall.sh --confirm` | 停用这套启动器，停止本地提醒和能核验身份的 mem0 进程，仅移除本程序创建的专用虚拟环境。保留仓库、登录凭据、聊天记录、记忆、提醒与待发内容。 |

卸载前在 Muse 中暂停该项目的 hook 和维护任务，等现有 worker 退出。若另外部署过 systemd 监听服务，单独停用对应的服务。遇到 BUSY 时请待运行中的任务结束后重试。卸载确认完成后，从 Muse 中移除该项目实际注册的任务。卸载不会撤销微信授权，保留的数据目录仍须妥善保密。重新安装时继续用原路径，核对旧提醒是否仍需要执行。

## 离线测试

```bash
python3 -m unittest discover -s examples/muse-tools -v
```

使用隔离目录、临时虚拟环境和模拟微信 API。测试不连接真实账号或下载模型。

升级已有部署后，先暂停本项目的两个入口，再运行修复脚本。它会重启本地提醒服务、停止经身份校验的本项目记忆进程并重新启动，按有效事实重建关键词索引。检查完成后恢复入口。
