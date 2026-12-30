# Changelog

## v1.1.0
- 资源缓存优化：非默认 `asset_language`/`asset_base_url` 自动加命名空间隔离（默认 `zh-Hans` 源保持 100% 命中现有缓存）；新增 `audio_cache_max_mb`（默认 256MB）单独限制整曲音频占用并清理残留空目录；周期清理间隔缩至 15 分钟，LRU `mtime` 刷新节流缩至 1 小时；图片缓存命中改直读文件，消除 `read_bytes + BytesIO + copy` 双份内存。
- HTTP 与音频管线优化：`HttpClient` 接入真实 `asyncio.Semaphore` 限流、Cloudflare 403 单次退避重试与事件循环变化自动重建；`ffmpeg` 改 `Popen + communicate` 超时强杀进程并清理半成品；线程池 `2 -> 3`；时长缓存键带 `mtime_ns`；随机模式分数改为读取 `song_2x_score`/`song_reverse_score`。
- 图片与性能：猜卡面/猜曲绘先缩放至 `max_side=900` 再施加模糊/分块效果；`_square_cover` 先缩放再转 RGBA；JPEG 移除 `optimize=True`；排行榜对 32-hex 官机 openid 脱敏；`_rebuild_indexes` 启动期移入线程；`_match_song_text` 增加长度/quick_ratio 剪枝；猜曲绘过滤阈值与判定阈值对齐，避免闲聊误烧次数。
- 权限/绑定/官机加固：`BindingAdapter.bind` 默认 `force=False`（严格遵守每 QQ 2 个官机上限），`PRAGMA quick_check` 仅在 `health()` 执行；`super_users` 为空时回退 `event.is_admin()`；`on刷新题库` 补白名单检查；官机 Markdown 发送失败自动降级纯文本；`_get_official_connect_id` 缺失时返回空串；修正 `_conf_schema.json` 矛盾占位符并新增 `wrong_answer_feedback`；补充 `initialize()` 钩子并修复重启后 `_stopping` 标志复位。

## v1.0.7
- 排行榜 Pilmoji 远端表情渲染容错：仅含 emoji 的文本走 Pilmoji，遇 SSL/网络异常自动回退纯 PIL 渲染并触发 120s 熔断冷却，避免 `emojicdn.elk.sh` 故障导致排行榜报错。
- 重构 `GameSessionFilter`：增加插件独立会话命名空间 `on_games:` 防止跨插件 `USER_SESSIONS` 冲突；识别 AstrBot 4.30 `activated_handlers` 放行其它插件 `/` 指令，并结合各游戏候选判定与官机 `@bot` 校验避免吞掉无关消息。
- 修复对局状态机并发与统计缺陷：增加 `round_closed` 守卫与延迟停止任务取消；猜歌先落库再 `controller.stop()`；猜卡面/猜曲绘先猜错后猜对不再双计失败；黑名单不可触发 `退出本局` 且奖励窗口内退出不覆盖赢家结算；批量事务提交结算统计。
- 增加开局准备总超时（猜歌 90s / 猜卡面与猜曲绘 60s）与答案图 20s 超时容错；准备/发送失败不再触发冷却惩罚；修复猜歌选项图失败仍开局的问题并确保异常路径释放 PIL 图像。
- 修复 `perf(memory)` 回归与缓存问题：`_duration_cache` 与 `_font_cache` 加线程锁；`shared_masterdata_dir` 校验版本后再加载且支持本地重建回退；异步化资源读写、WebP 解码与 masterdata 加载落盘；缓存命中不再整曲读入内存，损坏音频自动清理，拒绝缓存 HTML 错误页；修复 `asset_cache_max_mb=0` 与 `clip_start_ratio_min=0` 被当作假值覆盖的问题。
- 数据库与身份优化：`PRAGMA journal_mode=WAL` 仅在 `init_db()` 执行；补齐 `idx_bindings_qq` 与 `idx_stats_rank` 索引；`get_user_rank` 对齐排行榜排除与同分次序；`reset_daily_limit` 仅重置当日且支持 openid；修复 `on分数` 共享次数剩余显示与 `per_user_replace` 下 `🔗 统计账号` 展示；黑名单/管理员 ID 统一 `strip().casefold()` 且管理员补查绑定 QQ；`on刷新题库` 失败不再误报“已是最新版本”。
- 清理 `master_data_service` 启动/更新日志中的版本号输出，优化冷启动失败短退避重试与答案匹配细节。

## v1.0.6
- 识别 QQ 官方 Webhook 适配器（qq_official_webhook），统一归一到 qq_official；Webhook 模式下绑定解析与分数合并不再失效。
- 黑名单/超级用户判定补上 event.extra 里的 mzkbot_openid，per_user_replace 后按 openid 配置的拉黑/管理员权限仍生效。

## v1.0.5
- 三个游戏的答题等待器除 TimeoutError 外也捕获其它异常并记日志，答题回调写库/身份解析抛错不再整局跳过结算。
- 全部效果关闭的猜曲绘按 1 分结算（原来答对得 0 分），与猜卡面分支一致。
- 对局等待器忽略超长消息（>60 字），长文本不再被整局吞掉。
- 测试跟进现状：绑定流程改测 BindingAdapter（插件内 bind_account/unbind_account 已移除）、官机 footer 不再断言绑定按钮、每日次数断言适配资源重试（12 passed）。

## v1.0.3

- 指令与回答统一支持 `/` 前缀：`/猜歌`、`/on猜歌`、`/1`、`/高松灯`、`/确认`、`/退出本局` 均可正常使用。
- 自动忽略 `/`、`／`、`!`、`！` 四种前缀，兼容不同 AstrBot 唤醒前缀配置。
- 所有指令同时注册带 `/` 前缀的别名。

## v1.0.2

- 新增 `res/character_aliases.json` 角色别名库：中文圈常用写法（如「长崎素世」）、官方英文名罗马音全拼与更短的缩写（如 `soyo`、`tmr`、`drls`、`knt`）、社区昵称（如 `soyorin`）。
- 别名库主要面向中文用户，不收录日文写法（日文名由 master 提供）；英文别名至少 3 个字符，过短缩写会被忽略。
- 别名文件缺失或解析失败时插件仍可正常运行。
- README 完全重写，补充角色别名库说明与配置项表格。
- 增加对 [nichinichisou0609/astrbot_plugin_pjsk_guess_song](https://github.com/nichinichisou0609/astrbot_plugin_pjsk_guess_song)（架构参考）的感谢与支持。

## v1.0.1

- 猜卡面卡池调整为仅保留 SR 及以上稀有度（成员卡与支援卡，排除 R 卡）。
- 去掉结算消息与题库状态中的 master 题库版本号显示。
- 排行榜改为按游戏拆分：猜歌、猜卡面、猜曲绘各自独立，不再提供合并的总分榜。
- 官机按钮统一去掉 `on` 前缀；结算消息只带当前游戏的查分与排行榜按钮。
- 绑定与解绑按钮移至结算消息最底部。
- 猜歌选项图副标题统一改为乐队名，并与黑色标题左对齐（不再与编号对齐）。

## v1.0.0

- 猜卡面卡池调整为仅保留 SR 及以上稀有度（成员卡与支援卡，排除 R 卡）。
- 去掉结算消息与题库状态中的 master 题库版本号显示。
- 排行榜改为按游戏拆分：猜歌、猜卡面、猜曲绘各自独立，不再提供合并的总分榜。
- 官机按钮统一去掉 `on` 前缀；结算消息只带当前游戏的查分与排行榜按钮。
- 绑定与解绑按钮移至结算消息最底部。
- 猜歌选项图副标题统一改为乐队名，并与黑色标题左对齐（不再与编号对齐）。

## v1.0.0

- OurNotes 三合一娱乐插件首次发布：猜歌、猜卡面、猜曲绘。
- 数据源使用 `moenotes-masterdata` 的 `hk-tw-mo` 快照，默认 24 小时更新。
- 资源源使用 `https://assets.bdon.moe/zh-Hans`，支持磁盘缓存与后台预热。
- 成员卡与支援卡统一进入猜卡面池。
- 保留官机 markdown 按钮、绑定系统、排行榜、自定义名称、每日次数与黑白名单。
- 歌曲标题只使用 master 官方本地化标题；没有官方中文名时保留原歌名。
- 不内置自编别名或中文译名；使用官方多语言标题、假名读音、拼音与模糊搜索。
- 猜歌选项图改为两列卡片样式（编号/标题/副标题 + 曲绘封面）。
- 不提供自动模式。
