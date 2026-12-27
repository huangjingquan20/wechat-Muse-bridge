# 本地提醒

在 Muse 云端 Linux 仓库根目录执行 `source examples/muse-tools/env.sh`，确保主人已绑定。提醒服务仅发送事先写好的文字，不调用大模型。需实时生成的天气、新闻和报告仍由 Muse 原生定时任务处理。

## 添加与管理

```bash
printf '%s' '记得关火' | python3 muse_schedule.py add --in-minutes 17 --key request-a
printf '%s' '开会前准备材料' | python3 muse_schedule.py add --at '2030-01-01 09:30' --key request-b
printf '%s' '吃早餐啦' | python3 muse_schedule.py add --daily 08:00 --key request-c
python3 muse_schedule.py list
python3 muse_schedule.py cancel "$id"
python3 muse_schedule.py status
```

- 时间按北京时间解析。添加成功返回编号和带 +08:00 的时刻。相同请求复用同一 key，例如消息编号加提醒序号。新建独立提醒必须用新 key，重复提交不会延后倒计时。取消只影响尚未开始发送的提醒。
- 文案上限 1400 字符。不要保存凭据或验证码。list 包含待发内容，仅在主人会话使用。发送结果以微信接口回执为准，不能证明用户已阅读。
- 数据在 `$ILINK_DATA_DIR/reminders/`。独立进程每 5 秒检查一次，无需等待一次微信长轮询结束。网络繁忙、队列积压、后台休眠或云电脑停机可能延迟提醒，请勿把它作为重要安全事项的唯一闹钟。
- 中断恢复时，过期的一次性提醒会补处理。每天重复的提醒只合并补处理最近一次，不连发多天。已发起却未完成的发送先查台账，结果不明转入待发中心，不盲目重复发送。微信不可用时由维护分发器交给 Muse 主聊天通知，需已注册 dispatch。
- `ensure` 用 flock 保证单实例，新建提醒和运行 watch 时均会检查。`stop` 等待服务停止，已注册的 watch 会再次拉起服务。如需永久卸载，请先撤销 hook 和维护任务并按[维护说明](../examples/muse-tools/README.md)操作。手动运行 `tick` 会真实处理到期任务。
