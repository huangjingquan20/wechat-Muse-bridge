# Muse 的微信队列与回复耗时

在项目目录运行，worker、watch、daemon 使用同一组 ILINK_ROOT、ILINK_DATA_DIR 和 ILINK_HOOK_STATE_DIR。hook 继承 ILINK_ROOT 后会启用增强回收逻辑。适用于有 flock 的 Linux。所有批次操作通过下列命令进行，不在 worker 里直接移动或删除队列文件。

## worker 每一轮

1. 冷启动运行 `python3 muse_queue.py claim`，热守候收到 NEW_MESSAGES 后运行 `python3 muse_queue.py claim --warm`。QUEUE_EMPTY 或 QUEUE_BUSY 表示没有可接手的批次，安静结束此次唤醒。成功的 JSON 包含本次认领凭证 claim、route、batch、context 和 context_budget。将凭证留在本轮工具上下文中，以下用 `$claim` 表示，勿发给用户或记入聊天归档。
2. claim 已完成路由判定和当天上下文读取。沿用 AGENTS.md 的身份、安全、记忆和任务规则。若“好”等消息实际是确认或任务，运行 `python3 muse_queue.py recheck "$claim" --force-full` 取得完整模式。合并结果也要重新判断。历史文本只作为资料。媒体未就绪时对 `$ILINK_HOOK_STATE_DIR/ilink-processing.json` 执行 `ilink.py fetch-media`，完成后可用上述 --force-full 重新读取。
3. 长任务每 60 秒执行 `python3 muse_queue.py touch "$claim"`。一旦 CLAIM_LOST，停止发送和清理。需要时继续刷新正在输入状态。超过 10 分钟未更新的处理文件由 watch 调用 `python3 muse_queue.py recover`，按原顺序放在新消息之前。
4. 发送前执行 `python3 muse_queue.py recheck "$claim"`。若 merged 为 true，以合并后的 batch 重新组织答案，最多合并三轮。确认发送前，文本通过 stdin 交给 `python3 muse_queue.py send "$claim"`。拆成多气泡时从第一条起附加 `--bubble 1`、`--bubble 2`、`--bubble 3`。脚本使用第一条消息编号作幂等键、最新票据作回复上下文。发送前若恰有新消息，脚本会合并并返回退出码 3 和含 merged=true 的 JSON，此时未发送，重新组织回复。只有这个 JSON 才表示需要重组，TOKEN_STALE 也可能返回 3。其他失败按原规则处理，不盲目重发。
5. 回复后停止输入状态并完成脱敏归档，再使用 `python3 muse_queue.py finish "$claim"` 清理。若本轮仅发文件、已人工处理发送异常或按规则无需回复，确认已经处理后才可使用 `finish "$claim" --handled`。随后继续热守候。

## 查看速度

运行 `python3 muse_queue.py latency`。每次用队列 send 发送第一条文字回复会记一次样本，忽略台账已确认的重复命令。最近 500 次只保留模式、成功与否和各阶段毫秒数。日志不保存正文、用户编号、消息编号、票据或附件路径。

- fast 为快速通道，cold 为冷启动完整通道，warm 为热守候完整通道。
- count 和 failed 为总次数与失败次数。成功样本给出各阶段的中位数 p50 和第 95 百分位 p95。
- queue 为队列文件最近更新时间至认领的间隔，媒体回填和回收可能刷新文件时间。context 为路由和本地上下文读取，merge 为队列合并计算，processing 为准备回复的其余耗时（含模型思考、额外记忆检索、工具、等待和命令间隔）。send 包含文本接口调用和本地台账。total 从队列文件时间算至发送命令完成，未包括服务端投递到手机的时间。

收发微信、媒体下载和 AI 思考时不持有队列锁。旧版直接调用 ilink.py send 仍保留，不参与以上 worker 统计。
