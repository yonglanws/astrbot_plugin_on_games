# OurNotes 娱乐插件

OurNotes / MoeNotes 三合一娱乐插件：**猜歌、猜卡面、猜曲绘**（[`astrbot_plugin_on_games`](https://github.com/yonglanws/astrbot_plugin_on_games)）。

## 致谢

本插件的整体架构参考了 [nichinichisou0609/astrbot_plugin_pjsk_guess_song](https://github.com/nichinichisou0609/astrbot_plugin_pjsk_guess_song)。

## 核心功能

- **猜歌**：随机截取歌曲片段，展示 12 个曲绘选项（HTML + t2i 票据风排版，失败回退 Pillow）。支持普通、2 倍速、倒放、随机组合四种模式。
- **猜卡面**：成员卡与支援卡统一卡池（仅 SR 及以上稀有度，R 卡排除），施加模糊、分块、切割等效果，猜出卡面角色。支持中文名、短名、英文名、罗马音缩写与人工别名。
- **猜曲绘**：对曲绘施加模糊/裁切/分块效果，猜出歌名。
- **HTML + t2i 票据风 UI**：选项图与排行榜采用 HTML + Jinja2 + AstrBot t2i 渲染（紫靛 `#5140A8` 主题），t2i 不可用或超时自动平滑回退 Pillow。
- **QQ 官方机器人原生指令按钮**：支持 `inline keyboard`（`msg_type=2` 优先，自动降级 `<qqbot-cmd-input>` Markdown / 纯文本）；猜歌 `1–12`、猜卡面/猜曲绘提供预填 `输入角色` / `输入歌名` 与 `退出本局` 按钮；结算、帮助、分数、排行榜均附操作按钮，**官机按钮一律不带 `on` 前缀**。
- **防剧透与精简交互**：静默 5 秒补答窗口（局中不剧透首答）并自动延长会话等待；精简开局与答错提示；答错提示发送异常不中断整局。
- **独立排行榜**：猜歌、猜卡面、猜曲绘三个排行榜相互独立，各自查看。
- **账号绑定**：若安装了 `astrbot_plugin_mzkbot_qqofficial_bind`，自动静默关联绑定关系并合并历史分数（本插件不再单独提供绑解绑指令或重复提示）。
- **无自动模式**：刻意保持轻量单局游玩。

## 指令速查

> 全部指令与作答支持 `/`、`／`、`!`、`！` 前缀（如 `/猜歌`、`/on猜歌`、`/1`、`/高松灯`、`/答 高松灯`）。
> 游戏进行中可发送 `退出本局` 提前结束。

### 开始游戏

| 指令 | 说明 |
| --- | --- |
| `on猜歌` / `猜歌` | 普通猜歌 |
| `on猜歌 1` / `2倍速猜歌` | 2 倍速猜歌 |
| `on猜歌 2` / `倒放猜歌` | 倒放猜歌 |
| `随机猜歌` | 随机效果组合 |
| `on猜卡面` / `猜卡面` / `猜卡` | 猜卡面（成员卡 + 支援卡，SR 以上） |
| `on猜曲绘` / `猜曲绘` / `猜封面` | 猜曲绘 |

### 分数、排行与管理

| 指令 | 说明 |
| --- | --- |
| `on分数` | 查看总分与三个游戏的详细数据 |
| `猜歌分数` / `猜卡面分数` / `猜曲绘分数` | 查看单个游戏的分数 |
| `猜歌排行榜` / `猜卡面排行榜` / `猜曲绘排行榜` | 各自独立的排行榜 |
| `on排行榜` | 在 QQ 官方机器人上返回三个游戏的排行快捷按钮 |
| `on自定义名称 [名称]` | 设置排行榜显示名（不带参数则清除） |
| `on帮助` | 查看玩法与当前启用效果 |
| `on刷新题库` / `on题库状态` | 管理员刷新题库 / 查看题库数量与资源源 |
| `on重置次数 [QQ号]` | 管理员重置指定用户今日游戏次数 |

## 数据与资源

- **Master 数据**：`StarMoe-org/moenotes-masterdata`（`hk-tw-mo` 快照），默认每 24 小时检查更新；先读轻量版本号文件，优先 jsDelivr CDN，失败回退 GitHub raw / gitmirror。
- **静态资源**：默认 `https://storage-next.bdon.moe/moenotes-assets/current/zh-Hans`（可通过 `asset_base_url` / `asset_language` 配置），支持磁盘缓存（`asset_cache_max_mb` + `audio_cache_max_mb` 独立上限）与按需低并发预热（`prefetch_assets`）。
- **音频处理**：优先系统 `ffmpeg`，其次 `imageio-ffmpeg` 自带二进制，不可用时回退 `pydub`。

### 答案判定

- **歌曲标题**：仅使用 master 官方本地化标题（简中/繁中/日文/英文、假名读音、拼音与模糊匹配），**不编造歌名别名**。
- **角色名**：使用 master 官方多语言名 + `res/character_aliases.json` 中文玩家别名表（含常用写法、罗马音全拼/缩写与社区昵称）。

## 数据备份与迁移

插件数据目录为 `data/plugin_data/astrbot_plugin_on_games/`，核心数据库为 **`on_games.db`**（含 `user_stats`、`user_profiles`、`daily_plays`、`account_bindings`）。

```bash
# 只读热备份（Docker 容器内执行）
docker exec astrbot python3 -c "
import sqlite3
src = sqlite3.connect('file:/AstrBot/data/plugin_data/astrbot_plugin_on_games/on_games.db?mode=ro', uri=True)
dst = sqlite3.connect('/AstrBot/data/plugin_data/astrbot_plugin_on_games/on_games_backup.db')
src.backup(dst)
dst.close(); src.close()
print('backup ok')
"
```

迁移到新服务器时，将 `on_games.db` 放到新环境的 `data/plugin_data/astrbot_plugin_on_games/` 即可保留全部战绩、昵称与绑定关系。

## 常用配置项

由 `_conf_schema.json` 生成，可在 AstrBot WebUI 中调整：

| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| `update_interval_hours` | `24` | 题库更新检查间隔（小时） |
| `asset_base_url` / `asset_language` | `storage-next.bdon.moe` / `zh-Hans` | 资源源与语言 |
| `prefetch_assets` | `false` | 启动后后台低并发预热曲绘与完整卡面 |
| `asset_cache_max_mb` / `audio_cache_max_mb` | `1024` / `256` | 总缓存上限 / 音频独立上限（MB） |
| `t2i_render_enabled` | `true` | 启用 HTML + t2i 票据风渲染（失败回退 Pillow） |
| `t2i_timeout_seconds` | `25.0` | 单次 t2i 渲染超时（秒） |
| `native_buttons_enabled` | `true` | QQ 官方机器人启用原生 `inline keyboard` 按钮 |
| `wrong_answer_feedback` | `true` | 非官机答错即时简短提示 |
| `answer_timeout` / `reward_valid_time` | `30` / `5` | 答题时长 / 首位答对后静默补答窗口（秒） |
| `daily_play_limit` / `daily_limit_per_game` | `10` / `false` | 每日次数上限（`-1` 不限）/ 是否按游戏独立计数 |
| `song_guesses_per_user` / `max_guess_attempts` | `2` / `10` | 猜歌每人次数 / 每轮总猜测上限 |
| `quick_entries` | 猜歌/猜卡面/猜曲绘 | 官机结算快捷入口（自动去掉 `on` 前缀） |

## 依赖与测试

```bash
pip install -r requirements.txt
pip install -r requirements-dev.txt
python -m pytest tests -q
```

> 若同一 Bot 实例同时安装了 PJSK 娱乐插件，请注意两者的裸指令别名（如 `猜歌` / `猜卡面` / `猜曲绘`）会重叠；建议分 Bot 实例启用，或在 OurNotes 侧使用 `on` 前缀指令。
