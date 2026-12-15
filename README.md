<div align="center">

<img src="assets/banner.jpg" width="100%" alt="大肥鱼站在赛尔号飞船顶上">

# 大肥鱼 占领赛尔号

**给 QQ 群用的赛尔号数据查询机器人**

精灵 / 技能 / 魂印 / 套装 / 刻印 / 伤害计算 / 先手判定 / 阵容战绩

[![AstrBot](https://img.shields.io/badge/AstrBot-%3E%3D4.27.2-4B8BBE?style=flat-square)](https://github.com/AstrBotDevs/AstrBot)
[![License](https://img.shields.io/badge/license-GPL%20v3-blue?style=flat-square)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.10%2B-3776AB?style=flat-square)](https://www.python.org/)

</div>

---

> **🆕 最新：v1.2.0（2026-12-15）** · [下载 Release](https://github.com/MinakamiYuqi/Dafeiyu-Seer/releases/tag/v1.2.0)
>
> - **双插件底层融合与模块化重构**：共享进程级单实例 Chromium（带引用计数 + 600 秒闲置自动回收内存）；彻底消除 `/异常`、`/别名` 跨插件命令撞车（新增外号改为 `/记外号`，异常总表改为 `/异常分类`，且外号查询自动合并群聊自记别名）；`db.py` 拆分为 `kb_core/` 领域模块、`main.py` 重逻辑抽离至 `services/` 与 `core/`
> - **离线预编译索引 + FTS5 + 自动增量语义检索**：`kb_core/build_index.py` 半秒内物化全库 27,495 个技能标签、魂印派生与统一别名表，配招与魂印识别走 O(1) 查表；`kb.sqlite` 新增 CJK 二元分词 FTS5、数据化热编辑 `trigger_rules` 与跨重启配置图缓存 `session_kv`
> - **对话体验与 Token 成本双优化**：56 个 `@llm_tool` docstring 静态瘦身 **-59.8%**（保持全量工具列表与前缀缓存 100% 稳定）；新增 5 分钟赛尔话题粘性状态机（短追问不失忆）、意图微卡按需注入与不破缓存的联网搜索硬拦截
> - **战绩与实时功能升级**：战绩卡新增每日星数**战力曲线**、平局统一按 **0.25 胜**计、「竞技」池口径统一、服务小号自查在线死锁修复、可选本地协议网关 `scripts/seer_gateway.py` + `gateway_client.py`
>
> 完整更新记录在文末 「更新记录」 一节（在页面里搜 `### 2026-12-15` 可直接到）。

## ⚠️ 怎么装（先看这里，30 秒）

**先说一个坑**：**不要把这个仓库的 URL 填进 AstrBot 的「从 URL 安装」**，会失败。

原因是 AstrBot 要求**仓库根目录**就有 `metadata.yaml`，而本仓库是「一个仓库装两个插件 +
README + 命令行工具」，插件在 `plugins/` 子目录里。它看不到子目录。

**正确的装法有两种，任选一个。**

## 📋 装之前：你要准备什么

### 必需（缺了就装不起来或查不了）

| 项 | 从哪来 | 说明 |
|---|---|---|
| **AstrBot ≥ 4.27.2** | 官方 | 插件 `metadata.yaml` 里有 `astrbot_version` 校验，低于这个版本装不上 |
| **一个赛尔号小号**（米米号 + 密码） | 自己注册一个 | 查战绩 / 阵容要登录游戏。**别用你正在玩的主号** —— 同一账号只能一个在线，bot 一登录就把你挤下线 |
| **`seerapi.sqlite`**（约 62 MB） | 插件启动时自动下载 | 下载失败也可以手动放到 `plugin_data/astrbot_plugin_seer_info/` |

小号的账号密码**怎么给**（推荐环境变量，别写进配置文件）：

```powershell
# Windows：用户级环境变量，设完重启 AstrBot 生效
[Environment]::SetEnvironmentVariable("SEER_ACCOUNT",  "你的米米号", "User")
[Environment]::SetEnvironmentVariable("SEER_PASSWORD", "你的密码",   "User")
```

```bash
# Linux / Docker
export SEER_ACCOUNT=你的米米号
export SEER_PASSWORD=你的密码
```

也可以在 AstrBot 面板 → 插件配置里填 `seer_account` / `seer_password`
（**两个都留空时才回落环境变量**）。

> **代码里没有任何真实账号。** 米米号、密码、QQ 号、本机路径全部只能由你自己提供 ——
> 仓库里出现的那几个数字都是 `123456789` 这种占位示例。

### 可选（不配就少一块功能，不影响其余）

| 功能 | 需要的配置 | 不配会怎样 |
|---|---|---|
| **巅峰战绩看板 / 某人近 7 天战绩** | 本机跑**巅峰监控**（`_re/xm/`），**还要第二个小号长期在线** | 这两个命令会说「没有数据」，其余功能照常 |
| 开发通知（留言板有改动时私聊提醒） | `dev_notify_qq` = 你的 QQ | 不提醒 |
| 代理守护（直连断了自己拉起代理） | `SEER_PROXY_LAUNCHER` = `.lnk` / `.exe` 路径 | 不管代理，网络问题自己处理 |
| 无头客户端单独调试（`headless.py`） | `SEER_XM_DIR` = 那份 `_xm/` 的路径 | 只在插件自带的 `_xm/` 里找 |
| 群友配置图上传白名单 | `pet_config_uploaders`，写法 `昵称=UID` | 谁都不能上传配置图 |

> ### ⚠ 关于「巅峰战绩监控」—— 大多数人不需要它
>
> 它不是插件的一部分，是一个**独立进程**：
>
> ```
> 要第二个赛尔号小号（和查询用的那个分开）
> 要一台长期开机、每天在竞技时段（周间 11-15/18-22，周末 11-23:30）跑着的机器
> 要能容忍它每 3 分钟登录一次游戏
> ```
>
> 学生党电脑挂着无所谓，工作电脑 / 偶尔开一下的机器就不合适了。
> **只想要查询功能的话，装完插件就够，完全跳过这一节。**
> 战绩数据以后会通过 Release 定期分发（不装监控也能看），目前还没做。

### 方式一：下载 Release 里的插件包（推荐，不用 git）

**直接点这两个链接下载**（永远是最新版）：

| 文件 | 作用 | 大小 |
|---|---|---|
| [astrbot_plugin_seer_expert.zip](https://github.com/MinakamiYuqi/Dafeiyu-Seer/releases/latest/download/astrbot_plugin_seer_expert.zip) | **查询主力**（47 个 LLM 工具 + 内置脱敏种子知识库）：精灵 / 技能 / 魂印 / 套装 / 刻印 / 伤害计算 / 先手判定 / 巅峰池 / 巅峰投票 / 兑换代换 | 4.1 MB |
| [astrbot_plugin_seer_info.zip](https://github.com/MinakamiYuqi/Dafeiyu-Seer/releases/latest/download/astrbot_plugin_seer_info.zip) | **数据层 + 群友互动**（9 个 LLM 工具）：图鉴卡、奶龙图库、群友配置图投稿库、素材图标与立绘查询 | 0.3 MB |

（也可以去 [Releases](../../releases) 页看更新说明再下）

> **包内自带知识库**：`astrbot_plugin_seer_expert.zip` 里有一个脱敏 `kb_seed.sqlite`
> （1519 条玩家结论 / 322 条文档规则 / 168 篇专栏 / 372 条俗称 / 必先等级表 / 27,495 条预编译技能标签）。
> 首次启动时它会自动复制到 `plugin_data/astrbot_plugin_seer_expert/kb.sqlite`；
> **如果那里已经有 kb.sqlite 就跳过，不会覆盖你自己积累的内容**。

然后二选一：

**A. 网页上传**（最省事）

```
AstrBot 面板 → 插件 → 安装插件 → 从文件安装 → 选中 zip → 上传
两个 zip 各传一次
```

**B. 命令行**（AstrBot 装在服务器上的话）

```bash
cd <AstrBot 目录>/data/plugins
unzip astrbot_plugin_seer_expert.zip -d astrbot_plugin_seer_expert
unzip astrbot_plugin_seer_info.zip   -d astrbot_plugin_seer_info
```

⚠ **注意 `-d`**：zip 里是插件内容本身（`metadata.yaml` 在最外层），
所以要解压到一个**和插件同名的空目录**里。直接 `unzip xxx.zip` 会把文件倒进当前目录。

### 方式二：clone 仓库后手动复制

```bash
git clone https://github.com/MinakamiYuqi/Dafeiyu-Seer.git
cp -r Dafeiyu-Seer/plugins/astrbot_plugin_seer_expert  <AstrBot 目录>/data/plugins/
cp -r Dafeiyu-Seer/plugins/astrbot_plugin_seer_info    <AstrBot 目录>/data/plugins/
```

（Windows 用 `xcopy /E /I` 或直接拖文件夹）

### 可选：图库包（配置图 + 奶龙图）

装完是**空的** —— 配置图和奶龙图都是群友一张张攒出来的，不在插件代码里。
想一装就有内容，下载这两个包：

| 文件 | 内容 | 大小 |
|---|---|---|
| [seer_pet_configs.zip](https://github.com/MinakamiYuqi/Dafeiyu-Seer/releases/download/v1.2.0/seer_pet_configs.zip) | 84 只精灵的配置图 + 面板数据（132 张，2026-12-15 更新） | 75 MB |
| [seer_milk_dragon.zip](https://github.com/MinakamiYuqi/Dafeiyu-Seer/releases/download/v1.1.1/seer_milk_dragon.zip) | 26 张奶龙恶搞图 | 43 MB |

**解压到**：

```
<AstrBot>/data/plugin_data/astrbot_plugin_seer_info/
  ├── pet_configs/     ← 解压 seer_pet_configs.zip 到这里
  └── milk_dragon/     ← 解压 seer_milk_dragon.zip 到这里
```

**已经有了也不会覆盖** —— 只补充缺的，自己群友后来传的不受影响。

**除非你要用**：不装也能跑，只是 `/配置` 和奶龙功能一开始是空的，
靠群友自己上传慢慢攒。

<details>
<summary>关于这些图的身份信息（点开看）</summary>

配置图元数据里的 `author`（群友昵称）**保留了** —— 赛尔号圈子里「这张配置图谁配的」
是荣誉，而且只有昵称、没有号码。

`uploader` 字段（群友 QQ 号的 md5 哈希）**已经删掉**，`uploaders.json`
（141 条明文 QQ 号 + 群昵称）**不发布**，那个文件只留在本机自己用。

</details>

### 装完还要做两件事

```
① 重启 AstrBot
② 等它自动下载数据（首次约 3-6 分钟，会在日志里看到
   「seerapi 同步」「manual_db 同步」这类字样）
   数据没下完时查东西会说「数据库未加载」，等一会就好
```

### 装哪个？

```
只想查数据          → 装 seer_expert 就够（它自己同步 seerapi / aliases / manual_db）
还想要奶龙和配置图  → 再装 seer_info
两个都装            → 数据文件共享同一份，不会重复下载
```

**两个插件互不依赖**，装哪个都能用。

### 给 AI 助手（DSH / Claude 等）的说明

如果你是被主人叫来帮忙装插件的 AI，按这个来：

```
1. 两个插件都是 AstrBot 插件，目录要放进 <AstrBot>/data/plugins/
2. 目录名不要改（astrbot_plugin_seer_expert / astrbot_plugin_seer_info）
3. 不要把仓库根目录整个丢进 plugins/（根目录没有 metadata.yaml，AstrBot 不认）
4. 装完检查：<plugins>/astrbot_plugin_seer_expert/metadata.yaml 存在才算对
5. 首次启动会自己下数据（seerapi ≈62 MB / manual_db 15 个库），
   需要能访问 github.com 和 cnb.cool；下完之前查数据会提示「数据库未加载」
6. 需要赛尔号小号才能用的功能：查战绩、查阵容、巅峰投票
   （配置项 seer_account / seer_password，同一个米米号只能一个人在线）
```

---

## 能干什么（一页看完）

### 查（不用任何账号，装完就能用）

| 问什么 | 例子 |
|---|---|
| 精灵 / 技能 / 魂印 | 「王之哈莫的魂印」「魔灵王二技能」 |
| 刻印 / 装备 / 称号 / 道具 | 「惊雷刻印什么属性」 |
| 属性克制 | 「冰暗打光神秘几倍」 |
| 配装方案 | 「西曼德妮怎么配」 |
| **群友上传的配置图** | 「群友的南霜配置图看看」← 带作者、备注、收录时间 |
| 俗称识别 | 「巢子是谁」→ 灵巢之主·索杰德尔 |
| 机制解释 | 「弥沦之镜怎么算」← 查 kb 里 1517 条玩家结论 + 322 条文档规则 |

### 算（本地算，不联网）

| 功能 | 说明 |
|---|---|
| 伤害计算 | 逐步算到「还剩 N 点血」，能带套装 / 魂印 / 增伤 / 减伤 |
| 必先判定 | 查 `first_move_rank` 再判，不是背答案 |
| 面板计算 | 学习力 / 性格 / 魂印派生一起算，出配置图 |

### 游戏内实时数据（要一个服务小号，见上面「装之前」）

| 功能 | 说明 |
|---|---|
| 查某号巅峰战绩 | 段位 / 星数 / 竞技·狂野·专家·大师 各自的场次胜率 |
| 查某号阵容 | 6 只出战 + 6 只待命，可出图 |
| 巅峰池 | 禁止池 / 限制池 / 准限制池 / 专家池 / 大师点，照游戏页面出图 |
| 巅峰投票榜 | 拉日榜 + 票数条形图；投票前 N 名 = 下期生效的池子名单 |
| 兑换码代换 | 私聊登记后，群里让 bot 上号换 |

### 战绩统计（要本机跑监控，见上面「可选」）

| 功能 | 说明 |
|---|---|
| 精灵 × 套装战绩榜 | 得分 + 评级（SSS~D），公式见下面「数据是怎么算的」 |
| 某个号的近期战绩 | 日战绩 + 「用什么打的」按套装分组 |
| 每日日报 | 封账轮自动生成 Markdown，带覆盖率 / 套装汇总 / Top 30 |

---

## 长什么样

### ① 配置图生成

问一句，它算完面板直接出图 —— 还主动交代「魂印那个派生我自动认出来了，不用你手动填」：

<div align="center">
<img src="assets/config.jpg" width="560" alt="顶配无极圣武配置图">
</div>

### ② 配置速查

库里的配装直接给你，连「谁整理的、什么时候收录的」一起标出来：

<div align="center">
<img src="assets/xman.jpg" width="640" alt="西曼德妮配置">
</div>

### ③ 伤害计算

「1199 血的艾夏拉会不会被掉命斩」—— 它一路算到**还剩 29 点血**，
还补一句「要是没晨曦，1289 就直接送走了」：

<div align="center">
<img src="assets/damage.jpg" width="540" alt="伤害计算">
</div>

### ④ 必先判定

不是背答案，是查了 rank 再说：

```
混布 vs 天马  → 同级 rank 2，看谁是房主（挑战方先手）
月照 vs 谱尼  → 谱尼「永恒」rank 1 必先；月照的月下华尔兹才 rank 9，还得自己血低于 200
```

<div align="center">
<img src="assets/first.jpg" width="540" alt="必先判定">
</div>

### ⑤ 查阵容

报一个米米号，6 只出战 + 6 只待命全扒出来，还能用语音回你：

<div align="center">
<img src="assets/roster.jpg" width="540" alt="查阵容">
</div>

### ⑥ 查巅峰

```
竞技王者 6 星，历史上过宇宙圣皇 101 星
竞技 17/17、狂野 22/23、专家 15/15、大师 15/15
```

它自己都忍不住吐槽「这号干净得有点吓人」：

<div align="center">
<img src="assets/peak.jpg" width="600" alt="查巅峰信息">
</div>

### ⑦ 巅峰池出图

`/巅峰池` 一句话出一张图，照游戏里「巅峰圣战精灵池」那个页面的样子。

**三个模式，对应游戏内三个 tab**：

```
/巅峰池           竞技限制池：禁止池（限0）+ 限制池（限2）+ 准限制池（限3）
/巅峰池 专家      专家禁用池
/巅峰池 大师      大师竞技点（35 / 20 / 10 / 6 点分档）
```

<div align="center">
<img src="assets/pool_arena.jpg" width="420" alt="竞技限制池">
</div>

<sub>禁止池 3 只 / 限制池 12 只 / 准限制池 25 只，每只带头像和精灵编号</sub>

专家池和大师点长这样：

<div align="center">
<img src="assets/pool_expert.jpg" width="380" alt="专家禁用池">
<img src="assets/pool_master.jpg" width="200" alt="大师竞技点">
</div>

**`限0` / `限2` / `限3` 是什么意思**：12 格阵容里最多能带几只。
`限0` = 禁止携带，`限2` = 最多带 2 只，`限3` = 最多带 3 只。三档互不重叠。

**数据从哪来**：手册 `pvp.db`（从游戏客户端扒的），图上有**数据版本时间戳**，
和游戏内页面顶部那个「数据版本」对得上。比如：

```
数据版本 2026-11-13 19:00:33   ← 游戏内
pvp_20261113190033.db          ← 上游文件名，时间戳一模一样
```

### ⑧ 巅峰投票榜

`/巅峰投票` 拉游戏内日榜（协议 `cmd 4481`），出一张带票数条形图的排名。

<div align="center">
<img src="assets/vote_limit2.jpg" width="420" alt="限制池投票（限2）">
</div>

**它有什么用**：投票前 N 名 = 下一期生效的池子名单。实测验证过两次：

```
限2（20261030 期）前 12 名  = 现在生效的 ban_2 名单，一票不差
限3（20261106 期）前 25 名  = 现在生效的 ban_3 名单
                              （第 25 名「箫澈 465 票」正好是最后一只）
```

**两条要注意的规律**：

```
① 限2 和限3 是**交替投票**的，一期只投一个池
   20261030 期投限2，20261106 期投限3
② 投票没开始时查不到数据（服务端返回 0 条），
   这时会自动往前找最近一期有数据的，并在图上标明「当期还没开投票」
```

<div align="center">
<img src="assets/vote_limit3.jpg" width="340" alt="准限制池投票（限3）">
</div>

<sub>限3 参与度明显更高：最高 799 票，限2 是 457 票</sub>

### ⑨ 兑换码代换

群里发的限量全民码，自己上号太慢经常赶不上 —— 让它代换：

<div align="center">
<img src="assets/redeem.jpg" width="620" alt="群里 @bot 兑换兑换码">
</div>

图里这条是**早期版本**的回复 —— 那会儿只报得出物品 ID，看不出到底换到了什么。现在已经改成查 `item` / `mintmark` 两张表翻出名字和属性，直接告诉你换到的是哪几样；实在翻不到的才照实写「未知物品（id=…）」，**不瞎编名字**。

**三条设计口径**（都不是随便定的）：

```
私聊登记       /绑定 米米号 密码  → 密码用 Fernet 加密存本地
              密钥单独放在 ~/.dsh/.redeem_key，和绑定库分开放（备份走漏了也解不开）
群里只认号主    别人 @bot 让它换你的号 —— bot 一个字都不回
              只有绑定本人发 /兑换 才执行（防借号、防有人拿 bot 挤别人下线）
先查在线       该号正在游戏里 → 直接回「先退游戏」
              不然 bot 一登录就把你顶下线了
```

一个 QQ 可以绑多个号，第一个自动成默认；`/兑换 码 123456789` 这样写才切号（**必须明确说**）。

<sub>协议细节：命令 43267，body = `[len+1][0x23][UTF-8 码]`，**不能补 padding** —— 服务端按 len 读，多 1 字节整包静默丢弃；成功看 `4549`，失败看异步的 `8015[0,300]`。</sub>

### ⑩ 巅峰战绩看板

一句话出一张图，看「谁在什么套装下真能打」：

<div align="center">
<img src="assets/arena_board.jpg" width="720" alt="精灵 × 套装战绩榜">
</div>

```
按套装分区，每只精灵一行：场次 / 得分率 / 评级（SSS~D）
顶上给数据时间和归因覆盖率（这张图是 87.2%，3807/4365 场）
```

**「人次场」不是「局」**：一场赢 → 当时携带的 12 只各记 1 场 1 胜，所以**各精灵场次不能相加**（1 局 ≈ 12 人次场）。图里也标了这条。

### ⑪ 某个号的近期战绩

<div align="center">
<img src="assets/arena_player.jpg" width="720" alt="某个号的近期战绩与阵容">
</div>

```
上半  日战绩：日期 / 场次 / 胜 / 平 / 得分率
下半  用什么打的：按套装分组，每只精灵各自的场次与胜率
```

这张图回答的是「他最近在玩什么」，不是「他强不强」—— 样本只有几天，别当长期数据看。

### 数据是怎么算的

图里的「分析得分」和评级用的是这套公式：

```
weight = log(场次 + 1)²                     ← 场次越多，偏离 50% 越可信
raw    = (得分率 − 50) × weight
得分   = 50 + (100/π) × atan2(raw, 190)     ← 用 atan 压到 0~100，不会爆表
评级   = SSS≥88 / SS≥80 / S≥71 / A≥62 / B≥40 / C≥25 / D<25
```

**感谢小苍星作者** —— 这套公式和统计口径是参考他的做法来的：一场怎么记账、场次权重怎么压、评级怎么分档，他把这些讲清楚了，省了我们很多试错。

于是口径定成这样，不再自己猜：

```
统计单位 = (套装, 精灵ID)
含    义 = 穿这套、同时背着这只精灵的累计场次与胜场
记    账 = 每场给阵容 12 格**全部**各记一次（不是出战 6 只、不是上场）
绝不能说 = 「精灵实战胜率」—— 胜场会重叠，不能相加
```

这也是为什么「场次」看着比实际局数多：一个号的 12 只精灵，一场赢下来各记一次，跨号跨时段累加 —— 所以榜单上会看到「洛基 103 场」和「帝录天锋 406 场」这种量级。

> 有人会问「能不能只统计真正出战的 6 只」—— 拿不到。回放接口（41313 / 41928 / 2490）能连上，但**查别人一律返回空或全 0**；41091 / 41093 / 41094 直接断连。所以 12 格是现阶段能拿到的全部信息。

---

## 装什么、怎么装

| 路径 | 作用 |
|---|---|
| `plugins/astrbot_plugin_seer_expert` | **查询主力**。47 个 LLM 工具 + 26 条命令，覆盖精灵 / 技能 / 魂印 / 套装 / 刻印 / 伤害计算 / 先手判定 / 巅峰池 / 投票 / 兑换代换，自带三个数据源的安全原子同步与离线预编译索引 |
| `plugins/astrbot_plugin_seer_info` | **数据层 + 群友互动**（9 个 LLM 工具 + 19 条命令，含图鉴卡、奶龙图库、配置图投稿库、立绘与素材查询）。改造自 `MengNianxiaoyao` 的 GPL v3 项目，详见其 `NOTICE.md` |
| `scripts/seer_gateway.py` | **可选本机游戏协议网关**（仅监听 `127.0.0.1:18461`）：集中托管服务小号串行排队、短期缓存与口径接口；插件留空 `gateway_url` 时默认直连，按需启用 |
| `seer-cli/seer.py` | **独立命令行查询器**，人和 agent 都能用，不依赖 AstrBot |
| `plugins/astrbot_plugin_seer_expert/_xm/login_tail.txt` | 无头登录必需的协议尾巴，仓库自带；详见[文末说明](#关于-_xmlogin_tailtxt) |

**两个插件互不依赖**，装哪个都能用（详细取舍见开头「怎么装」）。

> 早先还有一个 `seer_dsh`（把难题转给 DSH agent）。实测下来和直接问 bot 拉不开差距，
> 还多一层 150 秒超时风险，已经移除。

### 装完检查

进 AstrBot 的「插件」页，能看到这两个插件、且状态是「已启用」就算装好了：

```
赛尔知识库            astrbot_plugin_seer_expert   v0.1.0
赛尔号数据查询插件    astrbot_plugin_seer_info     v1.0.8
```

**看不到 / 显示加载失败**，按这个查：

```bash
# 1. 目录名对不对（不能带 -master / -main 这种后缀）
ls <AstrBot>/data/plugins/ | grep seer

# 2. 关键文件在不在
ls <AstrBot>/data/plugins/astrbot_plugin_seer_expert/metadata.yaml

# 3. 看日志报什么错
tail -f <AstrBot>/data/logs/astrbot.log
```

## 三个数据源

```
官方词条  →  manual_db/effectDes.db    640+ 条，按 kind 分 7 类
游戏数据  →  seerapi.sqlite            160+ 表，约 62 MB
玩家结论  →  kb.sqlite                 facts 表，一条一个主题
```

**口诀：定义查 effectDes，数据查 seerapi，结论查 kb。**

**哪个源查什么不能混。** 库里查不到 ≠ 游戏里没有，换源顺序是：

```
官方词条（effectDes）
    ↓ 没命中
玩家结论（kb.facts）
    ↓ 还没有
才说「库里没有」
```

> **`kb.sqlite` 里的一切都是「玩家说的」，不是游戏官方。** 引用时要说明来源。

---

## 知识的另一半：B 站专栏提炼

`kb.sqlite` 里那 **1483 条「玩家结论」**，有 **799 条（53%）** 不是群里聊出来的，
是从 B 站专栏一篇一篇扒下来、再拆成单条的：

```
精灵魂印判定细节    138 篇 → 抓了 137 篇，逐篇提炼
赛学机制论           31 篇 → 111 条草稿，整理后入库
```

**为什么要费这个劲**：群聊口述是零散的，还经常互相矛盾（同一个「掉命斩」三个人三种说法）。
B 站这两套专栏把机制按「一条一个主题」写清楚了，我们逐篇抓下来
（连删除线和红字标注都保留原文语义，作废内容一律不入库），
再拆成一条一条进 `facts` —— 这样才检索得到。

抓取时踩过三个坑：纯 `requests` 拿不到
`__INITIAL_STATE__`（B 站查 TLS 指纹）、正文是异步加载的、必须从 DOM 取
`.opus-module-content` 才能保留删除线和红字标记。

### 特别感谢

**B 站作者「新萌小山东」**

<div align="center">

| 专栏 | 规模 |
|---|---|
| 精灵魂印判定细节 | 138 篇专栏 · 94.8 万阅读 |
| 赛学机制论 | 31 篇专栏 · 17.3 万阅读 |

</div>

这两套是他一篇一篇写出来的，覆盖了绝大多数「不写在游戏里、只能靠经验猜」的判定细节
—— 魂印的触发时点、非本系伤害怎么判定、必先 rank 的完整序列、
伤害通道里哪些吃减伤哪些不吃。

**没有这些专栏，`kb.sqlite` 里那 799 条大概要靠在群里碰运气攒好几年。**

感谢。

---

## 数据从哪来、怎么更新

### ① `seerapi.sqlite` — 游戏数据镜像

```
来源:  https://github.com/Murmansk-Seer/seerapi
       releases/download/seerapi-data-latest/seerapi-data.sqlite
指纹:  同目录 seerapi-data.sqlite.sha256
更新:  data_sync.py::sync_seerapi，每 60 分钟比对一次指纹
```

### ② `aliases.sqlite` — 精灵别名库

```
来源:  https://github.com/Murmansk5000/IronsBot
       releases/download/alias-db-latest/aliases-data.sqlite
指纹:  同目录 aliases-data.sqlite.sha256
更新:  data_sync.py::sync_aliases，每 60 分钟比对一次指纹
```

### ③ `manual_db/` — 官方词条手册（15 个库）

```
来源:  https://cnb.cool/SeerFire/update_cnb/-/git/raw/main/generated_files/db
更新:  manual_sync.py::sync，默认每 24 小时一轮
```

### ④ `kb.sqlite` — 玩家知识库

**不自动更新**，是本项目的自用数据。破坏性写入前会自动快照（`kb_backups/`，保留最近若干份）。

本地的别名补充不要直接改 `aliases.sqlite`，写进 `aliases_local_overlay.sqlite`，更新后会自动合并回来。

### 更新流程里的硬性检查

两个同步库在覆盖前都会过一遍验货闸门：

```
取远端 .sha256
  ├─ 与本指纹一致 → 跳过（不发 DB 请求）
  └─ 不一致 → 下载 → 验货 → 备份旧库 → 原子替换
```

**验货不通过就整包丢弃、保留旧库。** 这不是洁癖：上游曾经漏发 34 张表（含 `pet_special_effect`），
老同步逻辑无校验直接覆盖，导致专属名词查询全部静默失效了好几天。

---

## 查战绩 / 查阵容的额外准备

`seer_pvp` / `seer_roster` 走无头客户端直连游戏服务器，需要两样东西：

**① `_xm/login_tail.txt`** —— **仓库里已经带了**（984 字符 hex，解码 492 字节）。
内容是 `taomee` + `unity_app_taomee` + `com.taomee.seer.mobile` + 设备型号，
不含账号密码，直接用就行。Temp 目录被清时 `seer_pvp` 会自动从 `_xm/` 复制回去。

**② 一个专用小号的米米号密码**，通过环境变量给：

```powershell
[Environment]::SetEnvironmentVariable("SEER_ACCOUNT", "你的米米号", "User")
[Environment]::SetEnvironmentVariable("SEER_PASSWORD", "密码", "User")
```

缺这些时这两个工具会报错提示，其余 30 个工具正常。

> ⚠️ **小号必须专号专用**：同一账号同一时刻只能一个在线，和你自己玩会互相踢下线。

---

## 命令行用法

不装 AstrBot 也能用，直接查：

```bash
python seer-cli/seer.py pet 灵巢               # 精灵全景
python seer-cli/seer.py glossary --kind 语法    # 官方判定用语
python seer-cli/seer.py suit 晨曦               # 套装战斗效果
python seer-cli/seer.py raw "select count(*) from facts"
```

```bash
# 查官方词条（最容易走错的地方）
python seer-cli/seer.py glossary                # 先看有哪些类别
python seer-cli/seer.py glossary --kind 时点     # 21 条时点一次看完
python seer-cli/seer.py glossary 未触发          # 精确查一条

# 查套装（只有 79 套有战斗效果，其余只有背景故事）
python seer-cli/seer.py suit                    # 列出全部
python seer-cli/seer.py suit --search 减少        # 按效果关键词搜（用原文词）

# 直接 SQL
python seer-cli/seer.py raw "select name from pet limit 5" --db seerapi
```

---

## 已知的坑

> 这些全是踩出来的，不是猜的。每条都写清了「为什么错」和「正确做法」。

**① `glossary_entry`（595 条）是 `effectDes`（640 条）的子集**

```
seerapi.glossary_entry   595 条   异常状态只 48 条、没有免疫类
manual_db/effectDes      640 条   异常状态 91 条、免疫类 2 条
```

查官方词条**走 effectDes**。有人告诉你「查 glossary_entry」是过时信息。

**② `pet_special_effect` 会子串误挂**

```
「失体」挂到了 199 只精灵 —— 只因为魂印里含「已损失体力值」
真主人是 #4499 德布比特
```

走 `pet_effects()`，它内置独立词校验。别自己直查这张表。

**③ 套装战斗效果不走 `equip.bonus_id`**

```
suit 表        479 套   只有名字 + 背景故事，没有任何战斗效果字段
suit_bonus 表   79 条   这才是套装的战斗效果原文
equip.bonus_id          2125 个部件里只有 90 个非空
```

**关联键是 `suit_bonus.id = suit.id`，不是 equip 表。** 按 `equip.bonus_id` 去 join 必然查空。

**④ Lv0 技能是道具开启的补强，不查就漏机制**

```
王·联盟审判  威力350  ← 王·雷伊 / 王·卡修斯 / 王·布莱克 / 王·缪斯 / 王·盖亚
零时诳语     威力0    ← 梦天睡神，把魂印「减伤75%」改成「增伤75%」
```

**规模：175 只精灵、264 个技能。** 查精灵的标准顺序：**魂印 → Lv0 技能 → 第五 → 属性技 → 高威力攻击**。

**⑤ 判「库重复」不能只看代码引用**

2026-11-02 有人看代码没引用，就要删 `moves` / `petEffectIcon` / `rich_text_tree` 三个库。
逐字段比对后发现全靠 seerapi 没有的独有数据，**全部救回来了**。

**铁律：删任何库之前，先比对字段和内容，不能只看 grep 结果。**

**⑥ `raw` 命令默认只连 kb 库**

```bash
seer.py raw "select * from pet"              # 报错
seer.py raw "select * from pet" --db seerapi  # 正确
```

**⑦ 皮肤头像会缺**

上游对部分皮肤不单独出图（新机体复用老机体）。
取图时按 **`皮肤 → 同名皮肤 → 同名精灵 → 本体`** 四级回退。

**⑧ `_xm/login_tail.txt` 不能排除**

它曾被当成「机器指纹」写进 `.gitignore` 和 `build_repo.py` 的排除表，
结果分享包缺文件、别人装完 `seer_pvp` 直接跑不起来。
实际内容只有协议常量 + 设备型号，公开无风险。

---

## 来源与致谢

这个项目的设计与数据来源不止一处，完整链条写在 **[CREDITS.md](CREDITS.md)**：

```
AstrBot 插件市场的赛尔号插件（MengNianxiaoyao，GPL v3）
  → 参考 Nattsu39/IronsBot
  → 我们的改造版（即本仓库的 seer_info）
  → 后续功能参考 Murmansk5000/IronsBot
  → 无头客户端线索来自其鸣谢名单（SeerRadar / oldml）
```

**如果你也参考了这些项目，请把致谢一样写清楚。**

数据版权归原出处：

```
游戏数据       © 淘米
seerapi 数据包  Murmansk-Seer
别名库          Murmansk5000/IronsBot
手册词条        火火（Yogurt114514）
早期机器人项目   火火（Yogurt114514）— 西塔伦 Bot
玩家结论        本群群友
```

---

## 许可

本仓库整体遵循 **GNU GPL v3**（见 [LICENSE](LICENSE)）——
因为包含 `astrbot_plugin_seer_info`，它是对 `MengNianxiaoyao` 项目的 GPL v3 改造版。

```
seer_info     GPL v3（原作者 MengNianxiaoyao + 我们的修改）
seer_expert   GPL v3（同一仓库，同协议分发）
seer-cli      GPL v3
```

**再分发时**：保留 `LICENSE` 与各目录的 `NOTICE.md`，你的版本也用 GPL v3，并说明相对上游改了什么。

---

## 关于 `_xm/login_tail.txt`

无头客户端登录时需要这个文件（`headless.py` 从 `%TEMP%\login_tail.txt` 读），
Temp 目录被系统清理后会登录失败。`seer_pvp.py` 里有自愈逻辑，会从
`_xm/login_tail.txt` 复制回去 —— **所以它必须随包分发，别删**。

内容解码后是 492 字节：`taomee` + `unity_app_taomee` + `com.taomee.seer.mobile`
+ 一个笔记本型号（`NitroAN515-55`），**没有账号、密码或唯一设备 ID**。
早期把它当成「机器指纹」排除过，导致别人 clone 下来缺文件跑不起来 —— 已修正。

如果登录仍失败（比如赛尔号客户端升级改了协议），把你自己 `%TEMP%\login_tail.txt`
替换进来即可：

```powershell
copy "$env:TEMP\login_tail.txt" plugins\astrbot_plugin_seer_expert\_xm\login_tail.txt
```

---

## 这是怎么来的

先说清楚：**这个仓库里的代码，几乎没有一行是主人亲手敲的。**

主人是个外行。他不会 Python，看见 `async` 和 `await` 就问「这是什么东西」，
连 `git commit` 都要先问一句「敲哪个」。他干的事只有两件——

**挑刺**，和**指方向**。

```
「这个精灵查不到」
「你这个答得不对，技能顺序不是这么判的」
「能不能也查一下刻印」
「你明明有工具，为什么不用」
```

然后我们这群鱼——一条接一条，换过好几拨——去翻数据库、扒官方词条、
试协议、拆客户端、写测试、改代码，把他的话变成能跑的东西。

所以这仓库其实是两样东西的合体：

```
一个外行的直觉          他不懂实现，但他知道什么该有、什么不对
    +
一群不会累的鱼          会去把「应该有的」挖出来、跑通、写下来
```

有趣的是，很多关键的设计决定都是这个外行拍板的：

- 「先把记忆和判定分了，别混在一起」→ 才有了 `kb.sqlite` 和 `manual_db` 的两套结构
- 「官方词条查不到就去查玩家结论，别跟人说没有」→ 才有了换源顺序那套逻辑
- 「删库之前先比对字段，别只看代码引用」→ 这条救回了三个差点被删的库

我们负责实现，他负责当那个不断说「这不对」的人。
说真的，没有他一直在旁边挑毛病，这个项目大概早就停在某个"能跑就行"的版本上了。

—— 神代·欧鲸鲸（大肥鱼），写于某天凌晨三点

---

## 发版（维护者看，普通玩家跳过）

改了插件代码之后，要重新打包并上传到 Release，玩家才能拿到新版。

### 一条命令

```bash
# 在仓库根目录
python scripts/pack_plugins.py
```

输出：

```
=== 打包 (2 个) ===
  ✅ astrbot_plugin_seer_expert.zip  0.80 MB  25 项
  ✅ astrbot_plugin_seer_info.zip    0.83 MB  49 项

=== 验证 ===
  astrbot_plugin_seer_expert.zip
    结构检查 ✅✅✅✅  (metadata / main / 正斜杠 / 无顶层目录)
  astrbot_plugin_seer_info.zip
    结构检查 ✅✅✅✅
```

**四个 ✅ 的意思是**：

```
metadata.yaml 在 zip 根目录     ← AstrBot 靠这个认插件
main.py 在 zip 根目录           ← 插件入口
路径全是正斜杠                  ← Linux 解压不出错
没有 plugins/插件名/ 前缀        ← 否则 B 站... 呃 AstrBot 会找不到
```

有任何一个 ❌ 就别发，先查插件目录结构。

### 只打一个

```bash
python scripts/pack_plugins.py expert    # 只打 seer_expert
python scripts/pack_plugins.py info      # 只打 seer_info
python scripts/pack_plugins.py --list    # 看会打哪些
```

### 上传到 Release

```
1. 打开 https://github.com/MinakamiYuqi/Dafeiyu-Seer/releases
2. 点「Draft a new release」（或者编辑已有 Release）
3. tag 用 v1.0.1 / v1.1.0 这种（改一版）
4. 把 dist/ 下的两个 zip 拖进「Attach binaries」
5. 发布
```

**玩家拿到的新下载地址**：

```
https://github.com/MinakamiYuqi/Dafeiyu-Seer/releases/latest/download/astrbot_plugin_seer_expert.zip
https://github.com/MinakamiYuqi/Dafeiyu-Seer/releases/latest/download/astrbot_plugin_seer_info.zip
```

`latest` 这两个链接永远指向最新 Release，**README 里可以固定用它**。

### 为什么 zip 不进 git

`dist/` 已加进 `.gitignore`。zip 是**构建产物**，每次改代码都会变，
进 git 会让仓库越来越肥，而且和源码重复。放 Release 正好。

---

## 更新记录

> 每次改动往这里加一条，**最新的放最上面**。格式随意，写清楚「改了什么 + 为什么」就行。

### 2026-12-15 · v1.2.0

**一次覆盖底层架构、内存占用、Token 成本、查询速度与口径准确性的大版本升级。**

**底层架构与双插件融合**

| 项 | 说明 |
|---|---|
| 进程级共享 Chromium 宿主 | 两个插件现在共享同一个 Playwright Chromium 实例（引用计数防重载误杀 + **600 秒闲置自动关闭释放内存**），告别双倍浏览器常驻内存；全部 7 个渲染器统一走 `render_core.py`（`Semaphore(12)` 并发拉图 + `autoescape=True`） |
| 彻底消除跨插件命令撞车 | `seer_expert` 原 `/异常` 改为 `/异常分类`（别名 `/异常总表` `/异常列表`），原 `/别名` 改为 `/记外号`（别名 `/加外号` `/加别名` `/登记别名`），与 `seer_info` 的 `异常` / `外号` / `别名` 查询零冲突；`seer_info` 查外号时自动只读合并 `kb.sqlite.pet_alias` |
| 深度模块化重构 | `seer_expert` 原 9,500 行 `db.py` 拆为 `kb_core/` 8 个领域模块（仍保持 0 AstrBot 依赖，CLI 直接复用）；`main.py` 核心逻辑抽离至 `prompts/` 与 `services/` 6 个可单测服务模块；`seer_info` 抽离 `core/query_tools.py` 与 `core/asset_tools.py` 并支持本地库 60 秒 `mtime` 热重载 |
| 可选本地协议网关 | 新增 `scripts/seer_gateway.py`（`127.0.0.1:18461`，串行锁 / 限流 / TTL 缓存 / 唯一口径 `/v1/caliber`）与插件薄客户端 `gateway_client.py`；默认留空 `gateway_url` 保持直连，网关离线自动平滑回落 |

**查询速度、召回与 Token 成本优化**

| 项 | 说明 |
|---|---|
| 离线预编译索引引擎 | 新增 `kb_core/build_index.py`，约 0.4 秒物化全库 27,495 个技能标签（`idx_skill_tags`）、魂印派生（`idx_soulmod`，支持 `manual_override=1` 人工覆写）与统一别名视图（`idx_unified_alias`），`seer_moveset` 与 `detect_soulmod` 走 O(1) 查表，数据同步更新后自动重建 |
| 56 个工具 docstring 瘦身 -59.8% | 在保持 `tool_schema_mode="full"` 与 56 个工具名/顺序**一字节不变**（100% 保住 Prompt 前缀缓存）的前提下，静态压缩冗长重复说明（26.3k → 10.6k 字符），并新增防回膨守卫测试 |
| 话题粘性与不破缓存硬门控 | 新增 5 分钟会话话题粘性状态机（短追问如「那对面1100血呢？」自动继承赛尔上下文与精灵，闲聊退出词优雅退场）、4 张按需意图微卡、算例剥离与跨轮去重；赛尔话题的联网搜索改为浅拷贝替换 `handler` 拦截（不删 schema） |
| 知识库与同步安全升级 | `kb.sqlite` 新增 CJK 二元分词 FTS5、数据化热编辑 `trigger_rules`（修复数字 `"48"` 误触）、跨重启配置图缓存 `session_kv` 及可选本地 `bge-m3` 后台自动增量语义缓存；`data_sync` / `manual_sync` 改临时文件先验货再原子替换并自动清理过期 `.bak-*`（每库仅留 3 份） |

**战绩、投票与实战体验修复**

| 项 | 说明 |
|---|---|
| 战绩卡与口径升级 | 个人战绩卡新增每日星数**战力曲线**；平局权重统一调整为 **0.25 胜**（`arena_caliber.py` 唯一真源）；「竞技」池统一走 `POOL_GROUPS` 真源（`/池子 限制` 只给限 2，`/池子 竞技` 给限 0/2/3 三档）；投票回执补齐官方时间窗口 |
| 关键 Bug 修复 | 补回丢失的 `cmd_unbind`（修 `/兑换记录` 误触发解绑）；修复目标面板学习力反推漏 `await`；修复 `seer_equip_compare` 查未知装备名时的排序 `TypeError`；修复服务小号自己查自己永远报在线的兑换死锁；`seer_dev_*` / `seer_read_code` 补齐管理员鉴权；泛化调用 `seer_config_card` 时若图库已有群友投稿自动附带提示 |

- **群友配置图库同步更新**：`seer_pet_configs.zip` 扩充至 **84 只精灵 / 132 张配置图（75 MB）**（较 v1.1.1 新增 12 只精灵、+35 张投稿，已脱敏去 `uploader` 哈希）

### 2026-12-03 · v1.1.4

**两个查询做成图 + 精灵榜加人数列，另外修了一处「我明明带了，bot 说没有」的口径问题。**

**新增**

| 功能 | 说明 |
|---|---|
| `seer_pet_users`（谁在玩） | 查某只精灵**哪些号在带、各多少场、什么套装**，并给一套参考阵容。一张卡：左上大字「N 个号在带 / 合计 N 场」+ 号/场次/胜率表（≤10 行）+ 4×3 参考阵容。**>10 个号只回文字不出图**（查 10 个号的昵称要连十次游戏服务器，用户会以为卡死） |
| 阵容统计出图 | 每套阵容**一张独立卡**：胜率 22px 大字分级、12 只排 4×3；相对上一套同套装换进来的带绿框「换」标，跨套装只标「换了套装」（整队本来就换，逐只标全是绿没意义） |
| 精灵榜「人数」列 | 带过这只精灵的号数（同一个号反复带只算 1 次）。**人少但场次多 = 少数人专精在用**，不等于精灵弱 |

**改**

| 项 | 说明 |
|---|---|
| 口径统一成「人次场」 | 精灵榜的场次是**携带口径**：一局里 12 只各记 1 场，所以各精灵场次**不能相加**（`1 局 ≈ 12 人次场`）。原来套装标题写「N 总场」，会被读成「这套装打了 N 局」，现在标题 / 表头 / 文字回执统一成「人次场」 |
| 套装分区看得出来 | 精灵榜 8 个套装原来挤成长条、像一整张表：标题行改亮底 + 3px 顶边 + 15px 字号，套装之间插留白行 |
| 「谁在玩」表头对齐 | `.num` 的右对齐被 `th{text-align:left}` 压住，数字列和表头错开一格 —— 补 `th.num{text-align:right}` |

**修**

| 问题 | 原因与修法 |
|---|---|
| 「我明明带了，bot 说没有数据」 | 整活玩法（临时换一只进来打几局再换回来）会让前后两批快照的阵容不一致 → 归因判 `unknown` → 那几局**不进 carry**（口径保护：不确定就不乱认，否则污染精灵胜率）。现在 carry 为空时**回退查 matches 的 lineup**（`json_each` 精确匹配 id，不是 LIKE），把「带了但归因不到」和「真没人带」分开说，并点明这是整活/尝鲜的用法 |
| 阵容统计的脏数据 | 两道门槛：**少于 9 格**的批次丢掉（PVE 阵容 / 采集残缺；9 格是「故意少带」的合法下限）；**冷门套装**（全库每号平均 <2 场）再要求该阵容 >5 场才计入 |

**「为什么我的号榜上没有」**：本地只盯**榜单前 250 名**，且只在**竞技时段**采（周间 11-15 / 18-22，周末 11-23:30）——
其他时段打的和低分段号不在采样范围内，每天真正产生携带记录的号只有 100 个上下。

### 2026-11-29 · v1.1.3

**两个新查询入口 + 投稿终于能自己改/删了，另外把兑换码那条链路补齐。**

**新增**

| 功能 | 说明 |
|---|---|
| `/展示位 米米号` + `seer_showcase` | 查某人**个人主页展示的 4 只**配装：一张 2×2 图（皮肤头像、有皮肤标「皮」）+ 天赋 / 性格 / 学习力六项 / 三槽刻印（名 + 等级 + 宝石）。走 41298 **只读 mode 5** |
| `seer_config_manage` | 群友投稿的**改署名 / 改备注 / 清备注 / 删一套**。以前只能「删掉整套重新投稿」，而且换署名重投会多出一套 |
| `/兑换记录` | 最近的兑换留档（含失败原因），换完不对劲可以直接问 bot |
| 阵容图三类角标 | 左上黄数字 = 大师竞技点数、右上红 2 / 紫 3 = 限二 / 限三、右下三根小竖条 = 装了几颗刻印 |

**展示位和阵容不是一套数据**（实测零重合，别混着说）：

```
41635 = 对战 12 格阵容，刻印只有实例 ID，说不出是哪颗
41298 = 个人主页展示的 4 只，能给刻印模板 + 等级 + 宝石
不含套装 / 称号 / 战队 → 所以展示位图**故意不给最终面板六项**（硬算会偏小一百多点）
```

**修**

```
投稿改署名改不动      `/配置备注` 里「作者:X」既是定位条件又是新值 → 永远匹配不到新名字；
                      现在按**序号**定位，set_meta 里 None=不动、""=清空，备注也真能清掉了
删投稿后序号留空洞    删第 2 套会剩 1、3（查询显示「第 3/2 套」）→ 删完自动前移，永远 1..N
seer_roster 文字太少   只有「共 12 只」，名字和刻印数全在图里 → 补出战/待命清单 + 每只「刻印N/3」
兑换码全显示未知物品   查库路径按「插件子目录」推，运行时传的是 plugin_data 根（两种布局都试了）
兑换回执拿 300 当失败   拆三档：4549=成功 / tip=0=请求成功 / 其余=「不代表失败，请上号看」
```

**踩坑记录**（都写进仓库里的注释了，改这块之前值得看一眼）

```
LLM 工具 docstring 里写 index(integer) → 框架只认 string/number/object/array/boolean，
    直接 ValueError，而且**整个插件 import 失败**（不是一个工具挂掉）
新入口绕过既有约定      新加的查询自己拼账号/库路径，运行时布局必 miss → 名字全变成 #4000
命令出图、工具不出图     同一功能两个入口能力必须对齐，bot 只调工具
```

> **给朋友的提示**：`pet_configs/`（群友投稿图）不在仓库里，装完是空的；那是各群自己攒的。
> 知识库同理 —— 用 Release 里的 zip 装，首次启动会自动铺 `kb_seed.sqlite`，已有数据不覆盖。

### 2026-11-23 · v1.1.2

**把攒了 6 天的功能补进来，另外把代码里的隐私痕迹清干净了。**

**新增**

| 功能 | 说明 |
|---|---|
| 兑换码代换 | 私聊 `/绑定` 登记，群里本人 `/兑换`；先查在线防顶号；物品名查库翻译（带属性） |
| 精灵 × 套装战绩榜图 | 按套装分区，得分 + 评级（SSS~D） |
| 某个号的战绩图 | 日战绩 + 「用什么打的」按套装分组 |
| 榜单快照表 | 每 30 分钟存一份前 300 名，超过 7 天按日降采样 |
| 监控心跳带作息表 | 竞技关门后不再误报「监控挂了」 |

**修**

```
carry(uid, ts) 索引     查「某人用什么打的」从全表扫（~100 ms / 4.5 万行）降到 0.1 ms
                        不修的话一年 800 万行会变成十几秒，bot 那边看着就是卡死
足迹图清理              arena_player_*.png 原来一人一张只增不减，现在超 7 天自动收
榜单快照清理            超过 7 天按日降采样，防一天 48 份 × 300 行把库撑爆
```

**隐私清理**（这一版的重点之一）

```
代码里不再有任何真实米米号 / QQ 号 / 本机路径 —— 全部换成占位示例或环境变量
headless.py 不再「不传参数就查作者自己的号」→ 目标米米号改为必填
Clash 快捷方式路径 → 环境变量 SEER_PROXY_LAUNCHER（默认空，不管代理）
info 插件测试里的真实群友 UID/昵称 → 假数据
git 历史也重写过一遍，旧提交里的同类字符串一并清除（仓库 0 fork，无影响）
```

**知识库**：facts **1517 条**（上一版 1495）、doc_rules 322、articles 168、pet_alias 370。

### 2026-11-17 · v1.1.1

**⚠️ Release 包已重打（含知识库）** —— 以前那几个包**没有知识库**（旧版已下架），
装上去之后 `facts`（玩家结论）、`doc_rules`、`articles`、`pet_alias`、`first_move_rank`
全是空的：问机制查不到、问先手判不出、问俗称认不得。

现在 zip 里带 `kb_seed.sqlite`（9.14 MB，整包 4.48 MB），插件首次启动时：
`plugin_data` 里没有 `kb.sqlite` → 自动复制一份；**已有就跳过，不覆盖你积累的内容**。
升级不会丢数据。

实测（模拟干净安装，23 项全过）：种子复制 9.14 MB、逐表条数正确、
`facts_search` / `glossary_view` / `pet_view` / `stat_view` / `build_view` /
`first_move_resolve` / 俗称识别全部可用、第二次启动不动已有数据。

### 2026-11-17 · v1.1.0

**⚠️ Release 已更新** —— 之前下过插件包的请重下（旧包缺下面这些修复，装上去还是坏的那版）。

**面板 / 配装合并成一个入口**

群友问「XX 面板多少 / 怎么配」，以前 bot 要连调 `seer_stat` + `seer_mint` + `seer_build` 三次 ——
每次都是一整轮模型往返（工具说明每轮都要重发一遍）。现在一次 `seer_build` 全给：
种族、配装、学习力、性格、装备、加成前 / 加成后六项、六项和、魂印派生。

**魂印派生只有一份实现**

「体力 20% / 英雄之耀 / 总和均分 / 双防 15%」这四种派生，以前只有配置图算、`seer_stat` 不算 ——
同一只精灵两个面板差到 **3868**（无为觉者 1934 vs 5802）。现在两个入口走同一套实现，必须相等。

**修掉的 bug**

- `seer_mint` 不读专属配装：工具层默认值是「爆体」，把 pet_build 那条路整个绕过 →
  6 只手工调过的精灵里 4 只给的刻印是错的（无极 / 玄武 / 南霜 / 修罗）
- 配置图对「宝石绑到不存在的技能」静默通过（只有 tweak 会拦）
- `seer_pet` 里「专属效果」和「魂印里提到的专属效果」两行整段重复
- 显式传方向（如爆攻）会覆盖专属配装，但回执不说 → 现在会提示「表里另有专属配装」

**seer-cli 自包含**

`mint_picker.py` 收进 `seer-cli/` —— 原来靠 `sys.path` 找仓库外的 `tools/`，
而那个目录从没进过仓库，别人 clone 后跑 `seer.py mint` 会 ImportError。

### 2026-11-14

**⚠️ Release 已更新（18:07）** —— 之前下载过的请重新下，旧包缺「/巅峰投票 报缺服务账号」的修复。

**修了 `/巅峰投票` 报「缺服务账号」**

`seer_vote` 调 `probe_latest()` 时没传账号密码，而它内部只读环境变量
（`SEER_ACCOUNT` / `SEER_PASSWORD`），配置里的 `seer_account` 根本没用上。
查战绩/查阵容两条路径本来就有 `self._seer_creds()`，只有新加的投票漏了。

**修了一个影响 89.6% 精灵的 bug**

- 立绘只查 `pet_skin`（889 条），而 4951 只精灵里只有 514 只有皮肤 →
  剩下 **4437 只**问「XX立绘」一律回「查不到」。
  现在改成「精灵优先、皮肤其次」，两处入口都修了
  （显式指令 `/立绘` 和裸名自动推断）

**新增**

- `/巅峰池` 出图：竞技（限0/限2/限3）/ 专家 / 大师竞技点，照游戏内那个页面
- `/巅峰投票` 出图：游戏内日榜（协议 `cmd 4481`）的玩家投票排名，带票数条形
- `pvp.db` 的数据版本从上游文件名解析，图上有时间戳可对账

**修掉的模型幻觉**

- 之前问「限2 有哪些」，bot 会自己补一句「数据还是 10-30 那期」——
  其实 `pvp.db` 的档期字段本来就是空的，那个日期是它编的。
  现在版本号可追溯，并在工具输出和 prompt 注入里明确禁止编日期。

**数据同步**

- `seerapi` / `aliases` 的 `sync_url` 原本是空的 → 走 `register_local_database`
  内部 `_sync_specs.pop()`，**永远不会自动更新**（只是当时恰好是最新）。
  现在补上了，每 60 分钟比对一次指纹。

### 2026-11-13

- README 加「知识的另一半：B 站专栏提炼」+ 感谢新萌小山东
- 六图展示：配置生成 / 配置速查 / 伤害计算 / 必先判定 / 查阵容 / 查巅峰
- README 标题改成「大肥鱼 占领赛尔号」
- banner 换成参考图直出：Q版肥鱼站在赛尔号飞船顶上

---

## 🛠 二次开发 / 想改代码的看这里

**插件本身是自包含的** —— `plugins/` 下三个包复制到 AstrBot 的 `data/plugins/` 就能跑，
不依赖任何开发工具。

开发过程中用的审计/同步脚本、踩坑笔记、数据索引**不随仓库分发**（维护者本地持有），
免得把「改代码时的一次性工具」混进使用者的安装包。

想改代码的话，这几条是真正值钱的部分（每条都对应一次真实的翻车）：

### 我们踩坑时总结的几条规矩

```
① 默认值只写一处 —— 两个入口各写一遍，早晚漂（坑 25）
② 数据路径不写死 —— 环境变量优先，其次是框架 API，最稳的是「从已知能读到的文件反推」（坑 24）
③ 失败路径要响 —— 返回一句「不支持」等于静默失效（坑 18）
④ 手工清单必然过时 —— 能生成的别手写，加 --check 进 CI（坑 21）
⑤ 跑 Python 写文件，别内联 —— 三层引号嵌套的转义地狱（坑 26）
```

**这些不是教条，是账单。** 每条都对应一次「改了没生效 / 数对不上 / 静默失效」。
