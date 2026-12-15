<div align="center">

<img src="assets/banner.jpg" width="100%" alt="大肥鱼站在赛尔号飞船顶上">

# 🐳 大肥鱼 · 占领赛尔号

**懂机制、会算血、能出图、还不瞎编的 QQ 群赛尔号全能数据官**

*精灵图鉴 · 魂印与 Lv0 机制 · 伤害演算 · 11 档必先判定 · 顶配配置图 · 12 格实时阵容 · 巅峰池与投票榜 · 限量兑换码秒换*

<br>

[![AstrBot](https://img.shields.io/badge/AstrBot-%3E%3D4.27.2-4B8BBE?style=for-the-badge&logo=robot&logoColor=white)](https://github.com/AstrBotDevs/AstrBot)
[![Release](https://img.shields.io/badge/Release-v1.2.0-00A8E8?style=for-the-badge&logo=github&logoColor=white)](https://github.com/MinakamiYuqi/Dafeiyu-Seer/releases/tag/v1.2.0)
[![LLM Tools](https://img.shields.io/badge/LLM_Tools-56_个专精工具-6C63FF?style=for-the-badge)](#features)
[![Knowledge](https://img.shields.io/badge/赛学知识库-1519_条结论-2EA043?style=for-the-badge)](#data)
[![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?style=for-the-badge&logo=python&logoColor=white)](https://www.python.org/)
[![License](https://img.shields.io/badge/License-GPL%20v3-blue?style=for-the-badge)](LICENSE)

<br>

[**✨ 核心能力**](#features) ·
[**🖼️ 效果画廊**](#gallery) ·
[**🚀 3 分钟安装**](#install) ·
[**🧠 架构亮点**](#architecture) ·
[**📚 数据与踩坑**](#data) ·
[**🌙 项目故事**](#story) ·
[**📋 更新记录**](#changelog)

</div>

---

> [!TIP]
> **🆕 最新版本：v1.2.0（2026-12-15）** · **[前往 Release 下载](https://github.com/MinakamiYuqi/Dafeiyu-Seer/releases/tag/v1.2.0)**
>
> - **双插件底层融合**：共享进程级单实例 Chromium（带引用计数 + **600 秒闲置自动回收内存**），彻底消除 `/异常`、`/别名` 跨插件命令撞车；`seer_expert` 与 `seer_info` 深度模块化重构。
> - **离线预编译索引 + 极速检索**：0.4 秒物化全库 **27,495 条技能标签**、魂印派生与统一别名表，配招与魂印识别走 O(1) 查表；`kb.sqlite` 新增 CJK 二元分词 FTS5、数据化触发规则与跨重启缓存。
> - **对话更顺、账单更省**：56 个 `@llm_tool` docstring 静态瘦身 **-59.8%**（保持全量工具列表与 Prompt 前缀缓存 100% 稳定），新增 **5 分钟赛尔话题粘性状态机**（短追问不失忆）与不破缓存的联网搜索硬门控。
> - **战绩与群友图库同步大更新**：个人战绩卡新增每日星数**战力曲线**、平局统一按 **0.25 胜**计、服务小号自查防死锁、新增可选本机协议网关 `scripts/seer_gateway.py`；群友配置图库扩充至 **84 只精灵 / 132 张投稿（75 MB）**！

---

## 💡 为什么 QQ 群需要一只「大肥鱼」？

让普通大模型直接联网答赛尔号问题，经常会出现「魂印张冠李戴、伤害拍脑袋估、拿着三年前的贴吧水帖当圣旨、追问一句对面血量就忘掉刚刚在算哪只精灵」的惨剧。

**大肥鱼走的是完全不同的路——把所有能本地查证与精确计算的事，统统交给三源数据库与专用工具：**

| 群聊高频痛点 | 普通联网 AI | 🐳 大肥鱼（多源本地引擎） |
|---|---|---|
| **查精灵 / 魂印 / 词条** | 容易把旧版机制、同名技能和玩家段子混成一锅粥 | 严守三源口诀：**定义查 `effectDes`，数据查 `seerapi`，结论查 `kb`**，附带 Lv0 道具技能 |
| **算斩杀线 / 算面板** | 心算加减乘除都能算错，常常漏掉魂印派生或套装增减伤 | 本地高精度演算：一步步算到**「还剩 29 点血」**，自动识别魂印派生并直接渲染配置图 |
| **判谁先手（必先）** | 靠背过期记忆，遇到冷门机制直接蒙 | 直查 **11 档 `first_move_rank` 必先等级表**，同级还能告诉你「看谁是房主」 |
| **问黑话俗称 & 连续追问** | 「巢子」「大黑」认不得；追问「那对面 1100 血呢」瞬间失忆 | 内置 **740+ 别名**（支持群里 `/记外号` 随时教）+ **5 分钟赛尔话题粘性**，短追问丝滑续上 |
| **查实时阵容 / 巅峰 / 换码** | 根本连不上游戏服务器 | 无头客户端直连：查 12 格出战阵容、4 格展示位、巅峰池、投票日榜、限量码**防顶号秒换** |

> **三源黄金口诀**：`官方词条（effectDes）` → 没命中再查 `玩家结论（kb.facts）` → 仍未命中才老实说「库里没有」，**绝不靠幻觉瞎编**；引用玩家结论时会明确标明出处。

---

<a id="features"></a>
## ✨ 核心能力全景

本仓库由两个**完全解耦、可独立安装也可强强联合**的 AstrBot 插件组成：
- **`astrbot_plugin_seer_expert`**（查询与计算主力 · **47 个 LLM 工具 + 26 条命令**）
- **`astrbot_plugin_seer_info`**（图鉴卡片与群友互动 · **9 个 LLM 工具 + 19 条命令**）

### 一、星舰档案馆：查资料 · 算伤害 · 出配置（零账号，装完就能用）

<div align="center">
<img src="assets/section_data.jpg" width="92%" alt="大肥鱼在星舰档案馆翻阅全息图鉴与属性球">
</div>

不需要绑定任何赛尔号账号，装上插件、等首次同步完本地数据库，大肥鱼就能立刻变身全群最靠谱的「赛学百事通」：

| 能力模块 | 大肥鱼能帮你做什么 | 群里可以这样随口问 |
|---|---|---|
| **全维资料速查** | 查精灵种族/属性/魂印/第五/技能池（含 **175 只精灵、264 个 Lv0 道具补强技能**）、刻印、装备、套装（直连 `suit_bonus` 真战斗效果）、称号、道具、异常状态分类 | `王之哈莫魂印是啥` / `惊雷刻印什么属性` / `冰暗打光神秘几倍` / `巢子是谁` |
| **赛学机制库** | 覆盖 **640+ 官方词条** + **1,519 条玩家实测结论** + **322 条文档规则** + **168 篇 B 站专栏精炼**（支持 CJK 二元分词 FTS5 毫秒检索） | `弥沦之镜怎么算` / `非本系技能吃哪些增伤` / `未触发在官方语法里指什么` |
| **本地硬核演算** | ① **伤害计算器**：带套装/魂印/增减伤/联防逐步演算斩杀线；② **必先判定**：查 11 档 `first_move_rank`；③ **配装与面板反推**：学习力/性格/刻印/魂印派生一步出图 | `1199血艾夏拉会不会被掉命斩` / `月照和谱尼谁先手` / `顶配无极圣武怎么配，出张图` |
| **群友配置图 & 互动** | 收录群友实打实配出来的**配置图库**（含作者署名、备注、收录时间，支持自助改备注与删改）+ **精灵高清立绘/皮肤/图标查询** + **奶龙恶搞图库** + `/记外号` 随时教新黑话 | `群友的南霜配置图看看` / `西曼德妮怎么配` / `/立绘 谱尼` / `/记外号 某外号 某精灵` |

---

### 二、巅峰战术指挥室：实时战绩 · 阵容窥屏 · 巅峰投票 · 限量码秒换

<div align="center">
<img src="assets/section_pvp.jpg" width="92%" alt="大肥鱼在全息战术沙盘前挥动星光指挥棒">
</div>

只要在环境变量或插件配置里填入**一个专用的赛尔号小号**，大肥鱼就能直连游戏服务器，把竞技场的最新战况实时投屏到 QQ 群里：

| 实时功能 | 核心亮点 | 常用触发方式 |
|---|---|---|
| **查巅峰战绩** | 实时拉取段位、当前/历史最高星数，以及**竞技 / 狂野 / 专家 / 大师**四模式场次与胜率 | `查巅峰 123456789` |
| **查 12 格出战阵容** | 完整扒出 **6 只出战 + 6 只待命**，渲染高清阵容卡（带**大师竞技点 / 限二限三 / 刻印槽数**三类角标），支持语音播报 | `查阵容 123456789` |
| **查主页 4 格展示位** | 走只读协议查看某人主页展示的 4 只核心精配：皮肤头像、天赋、性格、学习力六项、**三槽刻印名/等级/宝石** | `/展示位 123456789` |
| **巅峰精灵池出图** | 复刻游戏内「巅峰圣战精灵池」界面，附带上游 `pvp.db` **数据版本时间戳**方便对账 | `/巅峰池`（限0/2/3）· `/巅峰池 专家` · `/巅峰池 大师` |
| **巅峰投票日榜** | 拉取游戏内实时票数排名（`cmd 4481`）并绘制条形图；**前 N 名即下期生效池名单**，空窗期自动回溯最近一期 | `/巅峰投票` |
| **限量兑换码代换** | **私聊 `/绑定` 本地 Fernet 加密存凭据**（密钥独立存放）；群里**仅认号主本人**触发；登录前**先查在线防顶号**；自动查表翻译道具与刻印属性，支持 `/兑换记录` 查账 | 私聊 `/绑定 米米号 密码` → 群里 `/兑换 兑换码` |
| **进阶：巅峰战绩看板** *(可选)* | 若本机额外运行独立巅峰监控进程，即可解锁**精灵 × 套装战绩榜（SSS~D 评级）**、**个人近期战绩 + 每日星数战力曲线**、**「谁在玩这只精灵」** 与每日自动日报 | 详见下方[可选功能说明](#optional-features) |

---

<a id="gallery"></a>
## 🖼️ 实战效果画廊

> 以下全部为大肥鱼在 QQ 群里的**真实输出与渲染截图**（不含任何 PS 效果）。

### 🔬 数据速查与高精度演算

<table>
  <tr>
    <td width="50%" valign="top">
      <div align="center"><b>① 顶配面板计算 & 一键出配置图</b></div>
      <p align="center"><img src="assets/config.jpg" width="100%" alt="顶配无极圣武配置图"></p>
      <sub>算完六项面板直接出图，还会主动交代：「魂印那个派生我自动认出来了，不用你手动填」。</sub>
    </td>
    <td width="50%" valign="top">
      <div align="center"><b>② 群友配置图速查</b></div>
      <p align="center"><img src="assets/xman.jpg" width="100%" alt="西曼德妮配置"></p>
      <sub>直接调出图库里的群友实战配装，连「谁配的、附言备注、收录时间」一起标清楚。</sub>
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <div align="center"><b>③ 逐步伤害演算（精确到个位数血量）</b></div>
      <p align="center"><img src="assets/damage.jpg" width="100%" alt="伤害计算"></p>
      <sub>问「1199 血艾夏拉会不会被掉命斩」—— 一路算到<b>还剩 29 点血</b>，顺带补刀「要是没晨曦，1289 直接送走」。</sub>
    </td>
    <td width="50%" valign="top">
      <div align="center"><b>④ 11 档必先等级表判定</b></div>
      <p align="center"><img src="assets/first.jpg" width="100%" alt="必先判定"></p>
      <sub>绝不靠背答案：混布 vs 天马同级 rank 2 看房主；谱尼「永恒」rank 1 必先压制月照 rank 9。</sub>
    </td>
  </tr>
</table>

### ⚔️ 实时阵容、巅峰战绩与战绩看板

<table>
  <tr>
    <td width="50%" valign="top">
      <div align="center"><b>⑤ 查 12 格出战与待命阵容（带全套角标）</b></div>
      <p align="center"><img src="assets/roster.jpg" width="76%" alt="查12格出战与待命阵容卡"></p>
      <sub>报一个米米号，6 出战 + 6 待命直出高清阵容卡：自带<b>大师竞技点数 / 限二限三 / 皮肤 / 首发金框 / 刻印槽数</b>角标。</sub>
    </td>
    <td width="50%" valign="top">
      <div align="center"><b>⑥ 查巅峰四模式战绩</b></div>
      <p align="center"><img src="assets/peak.jpg" width="100%" alt="查巅峰信息"></p>
      <sub>竞技 17/17、狂野 22/23、专家 15/15、大师 15/15 —— 连大肥鱼都忍不住吐槽「这号干净得有点吓人」。</sub>
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <div align="center"><b>⑦ 精灵 × 套装战绩榜（可选监控）</b></div>
      <p align="center"><img src="assets/arena_board.jpg" width="100%" alt="精灵×套装战绩榜"></p>
      <sub>按套装分区展示人次场、得分率、人数与 SSS~D 评级，顶部自带数据时间与归因覆盖率。</sub>
    </td>
    <td width="50%" valign="top">
      <div align="center"><b>⑧ 某号近期战绩与每日星数曲线（可选监控）</b></div>
      <p align="center"><img src="assets/arena_player.jpg" width="100%" alt="某个号的近期战绩与每日星数曲线"></p>
      <sub>顶上直出每日星数战力折线与净变化（平局按 1/4 胜计），下方按套装拆解「最近到底在拿什么打」。</sub>
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <div align="center"><b>⑨ 个人主页 4 格展示位（<code>/展示位</code>）</b></div>
      <p align="center"><img src="assets/showcase.jpg" width="100%" alt="个人主页4格展示位精配卡"></p>
      <sub>走只读 41298 协议，一图看清皮肤头像、天赋、性格、学习力六项，以及<b>三槽刻印名、等级与宝石</b>。</sub>
    </td>
    <td width="50%" valign="top">
      <div align="center"><b>⑩ 「谁在玩这只精灵」（<code>seer_pet_users</code>）</b></div>
      <p align="center"><img src="assets/pet_users.jpg" width="100%" alt="谁在玩某精灵与参考阵容"></p>
      <sub>查冷门绝活哥或热门体系：左上直接给出携带人数与总场次，下方附带高胜率 4×3 参考阵容。</sub>
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <div align="center"><b>⑪ 精灵高清立绘与皮肤查询（<code>seer_info</code>）</b></div>
      <p align="center"><img src="assets/illustration.jpg" width="88%" alt="群聊查询精灵高清原画立绘"></p>
      <sub>群里 @大肥鱼 喊一声「XX 原画 / 立绘」，秒出高清图；支持全库 4,900+ 精灵本体与皮肤四级回退。</sub>
    </td>
    <td width="50%" valign="top">
      <div align="center"><b>⑫ 个人近 30 天阵容演变统计</b></div>
      <p align="center"><img src="assets/arena_lineups.jpg" width="76%" alt="个人近30天阵容演变统计"></p>
      <sub>按场次排序展示全部 4×3 阵容胜率，同套装相对上一套换进来的精灵自动标上醒目的<b>绿框「换」标</b>。</sub>
    </td>
  </tr>
</table>

<details>
<summary><b>📸 点我展开更多截图：巅峰池（竞技 / 专家 / 大师）、巅峰投票日榜、兑换码代换（6 张）</b></summary>
<br>

#### 巅峰精灵池出图（`/巅峰池` · `/巅峰池 专家` · `/巅峰池 大师`）

`限0` = 禁止携带、`限2` = 12 格最多带 2 只、`限3` = 最多带 3 只（三档互不重叠）。底部带上游 `pvp.db` 数据版本时间戳，与游戏内页面顶部完全对得上。

<div align="center">
<img src="assets/pool_arena.jpg" width="38%" alt="竞技限制池">&nbsp;
<img src="assets/pool_expert.jpg" width="36%" alt="专家禁用池">&nbsp;
<img src="assets/pool_master.jpg" width="21%" alt="大师竞技点">
</div>

#### 巅峰投票日榜（`/巅峰投票`）

实测验证：投票前 N 名 = 下期生效名单一票不差（限2 前 12 名、限3 前 25 名）。两池**交替投票**，尚未开投时自动回溯最近一期并明确标注。

<div align="center">
<img src="assets/vote_limit2.jpg" width="48%" alt="限制池投票（限2）">&nbsp;
<img src="assets/vote_limit3.jpg" width="42%" alt="准限制池投票（限3）">
</div>

#### 群里限量兑换码代换（私聊 `/绑定` → 群里 `/兑换`）

<div align="center">
<img src="assets/redeem.jpg" width="60%" alt="群里 @bot 兑换兑换码">
</div>

<sub>注：截图为早期版本，新版已自动查 `item` / `mintmark` 表翻译物品全名与刻印属性，翻不到才写「未知物品（id=…）」，绝不瞎编。三道安全闸门：Fernet 密钥分离加密、仅限号主本人触发、先查在线防顶号（支持单 QQ 绑多号，`/兑换 码 米米号` 显式切号）。</sub>

</details>

---

<a id="install"></a>
## 🚀 3 分钟快速安装

> [!CAUTION]
> **避坑第一条：千万不要把本仓库的 GitHub URL 直接填进 AstrBot 的「从 URL 安装」！**
>
> AstrBot 要求**仓库根目录**就是 `metadata.yaml`，而本仓库同时收纳了两个插件 + 命令行工具 + 文档（插件位于 `plugins/` 子目录），直接填仓库 URL 会安装失败。请按下面两种正确姿势之一安装。

### 第 1 步：装前准备

| 准备项 | 是否必需 | 说明 |
|---|---|---|
| **AstrBot ≥ 4.27.2** | 必需 | `metadata.yaml` 内含版本校验，低于此版本无法加载 |
| **一个专用赛尔号小号**（米米号 + 密码） | 查实时战绩/阵容/投票时必需 | **切勿填你正在玩的主号！**同一账号同时只能在线一个，bot 登录会挤掉主号。只查图鉴/伤害/配置图可先不填 |
| **能连通 `github.com` 与 `cnb.cool`** | 必需 | 首次启动自动同步约 62 MB `seerapi.sqlite` 与 15 个 `manual_db` 官方词条库 |

**推荐用环境变量提供服务小号**（不要把密码明文写进 git 或配置文件）：

```powershell
# Windows (PowerShell)：写入用户级环境变量，重启 AstrBot 生效
[Environment]::SetEnvironmentVariable("SEER_ACCOUNT",  "你的米米号", "User")
[Environment]::SetEnvironmentVariable("SEER_PASSWORD", "你的密码",   "User")
```

```bash
# Linux / Docker
export SEER_ACCOUNT=你的米米号
export SEER_PASSWORD=你的密码
```

> 也可以在 AstrBot 面板 → 插件配置中填写 `seer_account` / `seer_password`（两者均留空时自动回落环境变量）。**本仓库代码中不含任何真实账号、密码、QQ 号或本机路径。**

---

### 第 2 步：下载并安装插件（两种方式任选）

#### 方式 A：直接下载 Release 压缩包（最省事，推荐）

直接点击下表下载**永远指向最新版**的插件包：

| 下载链接 | 定位与内容 | 大小 |
|---|---|---|
| **[astrbot_plugin_seer_expert.zip](https://github.com/MinakamiYuqi/Dafeiyu-Seer/releases/latest/download/astrbot_plugin_seer_expert.zip)** | **查询与演算主力**（47 LLM 工具 + 26 命令 + 内置 9.14 MB 脱敏知识库种子 `kb_seed.sqlite`） | **4.1 MB** |
| **[astrbot_plugin_seer_info.zip](https://github.com/MinakamiYuqi/Dafeiyu-Seer/releases/latest/download/astrbot_plugin_seer_info.zip)** | **图鉴卡与群友互动**（9 LLM 工具 + 19 命令：配置图投稿库、奶龙图库、立绘与素材查询） | **0.3 MB** |

> [!NOTE]
> **开箱自带 1,519 条赛学知识库**：`seer_expert.zip` 内置脱敏 `kb_seed.sqlite`（含 1,519 条玩家结论 / 322 条文档规则 / 168 篇专栏 / 372 条俗称 / 必先等级表 / 27,495 条预编译技能标签）。首次启动自动复制到 `plugin_data/astrbot_plugin_seer_expert/kb.sqlite`；**若本地已有 `kb.sqlite` 则直接跳过，升级绝不覆盖你攒下来的知识！**

下载完成后二选一导入 AstrBot：

- **网页上传（最简单）**：打开 `AstrBot 面板 → 插件 → 安装插件 → 从文件安装`，分别上传上述两个 `.zip` 即可。
- **服务器命令行解压**：
  ```bash
  cd <AstrBot 目录>/data/plugins
  unzip astrbot_plugin_seer_expert.zip -d astrbot_plugin_seer_expert
  unzip astrbot_plugin_seer_info.zip   -d astrbot_plugin_seer_info
  ```
  > ⚠️ **务必带上 `-d 插件名`**！zip 根目录直接是 `metadata.yaml`，漏写 `-d` 会把文件平铺到 `plugins/` 里。

#### 方式 B：Git Clone 后复制目录

```bash
git clone https://github.com/MinakamiYuqi/Dafeiyu-Seer.git
cp -r Dafeiyu-Seer/plugins/astrbot_plugin_seer_expert  <AstrBot 目录>/data/plugins/
cp -r Dafeiyu-Seer/plugins/astrbot_plugin_seer_info    <AstrBot 目录>/data/plugins/
```

---

### 第 3 步：选装群友图库包（开箱即看 132 张配置图 + 26 张奶龙图）

群友配置图和奶龙图体积较大，不随插件代码打包（刚装完时 `/配置` 与奶龙图库是空的）。想要开箱即用，可按需下载：

| 图库包 | 内容规模 | 大小 |
|---|---|---|
| **[seer_pet_configs.zip](https://github.com/MinakamiYuqi/Dafeiyu-Seer/releases/download/v1.2.0/seer_pet_configs.zip)** | **84 只精灵 / 132 张群友实战配置图** + 面板元数据（2026-12-15 更新） | **75 MB** |
| **[seer_milk_dragon.zip](https://github.com/MinakamiYuqi/Dafeiyu-Seer/releases/download/v1.1.1/seer_milk_dragon.zip)** | **26 张奶龙恶搞表情图** | **43 MB** |

解压到以下路径（**只补缺，不覆盖你本群群友自己上传的图**）：

```text
<AstrBot>/data/plugin_data/astrbot_plugin_seer_info/
  ├── pet_configs/     ← 解压 seer_pet_configs.zip 到这里
  └── milk_dragon/     ← 解压 seer_milk_dragon.zip 到这里
```

<details>
<summary>关于群友投稿图的隐私脱敏说明</summary>

- 元数据中的 `author`（群友昵称）**予以保留**——在赛尔圈里「这张配置谁配的」是荣誉署名，且仅含昵称、不含任何账号。
- `uploader`（QQ 号 MD5 哈希）已**全部清除**；本机使用的 `uploaders.json`（明文 QQ 与昵称映射）**永不发布**。

</details>

---

### 第 4 步：重启验证 & 选装指南

1. **重启 AstrBot**，等待首次自动同步数据（约 3~6 分钟，日志出现 `seerapi 同步`、`manual_db 同步` 完毕即可使用；同步完成前查询会提示「数据库未加载」）。
2. 打开 AstrBot「插件」页，看到以下两个插件均处于**「已启用」**即大功告成：
   - `赛尔知识库` (`astrbot_plugin_seer_expert`)
   - `赛尔号数据查询插件` (`astrbot_plugin_seer_info`)
3. **只装一个行不行？** 两个插件**完全互不依赖**：只查资料和算伤害装 `seer_expert` 就够；想要配置图投稿与奶龙图库再装 `seer_info`；两个都装则共享同一份数据库与同一个 Chromium 进程，零重复下载、零双倍内存！

<a id="optional-features"></a>
#### 可选进阶（按需开启，不影响主功能）

| 进阶功能 | 需要的配置 | 不配会怎样 |
|---|---|---|
| **巅峰战绩看板 / 个人近 7 天战绩** | 需本机独立运行巅峰监控进程（**另需第二个小号**，竞技时段每 3 分钟采样一次） | 仅这两条统计命令提示「暂无数据」，**其余 50+ 功能完全正常**；绝大多数人可直接跳过 |
| **本机游戏协议网关** | 运行 `scripts/seer_gateway.py`（仅监听 `127.0.0.1:18461`），插件填 `gateway_url` | 留空 `gateway_url` 默认直连游戏服，网关离线也会自动平滑回落 |
| **群友配置图上传白名单** | 插件配置 `pet_config_uploaders`（格式 `昵称=UID`） | 不配则默认禁止上传配置图 |
| **开发通知 / 代理守护** | `dev_notify_qq`（留言板改动私聊提醒）/ `SEER_PROXY_LAUNCHER`（直连中断拉起代理） | 不配则静默跳过 |

<details>
<summary><b>🤖 给 AI 助手（Claude / Antigravity / DSH 等）的快捷安装清单</b></summary>

如果你是被主人叫来帮忙部署插件的 AI，请严格按以下 6 条执行：

```text
1. 两个插件均需放入 <AstrBot>/data/plugins/，且不得更改目录名：
   - astrbot_plugin_seer_expert
   - astrbot_plugin_seer_info
2. 严禁把仓库根目录整个放进 plugins/（根目录无 metadata.yaml，AstrBot 无法识别）。
3. 装完校验：<plugins>/astrbot_plugin_seer_expert/metadata.yaml 必须存在。
4. 首次启动会自动下载数据（seerapi ≈62 MB / manual_db 15 库），需能访问 github.com 与 cnb.cool。
5. 查战绩/阵容/巅峰投票/兑换代换需配置独立服务小号（环境变量 SEER_ACCOUNT / SEER_PASSWORD 或插件配置 seer_account / seer_password）。
6. 如需一键排错，请查看 <AstrBot>/data/logs/astrbot.log。
```

</details>

---

<a id="architecture"></a>
## 🧠 架构与工程亮点（v1.2.0）

大肥鱼不只是「套壳调 API」，在 `v1.2.0` 中我们把双插件从底层到对话链路做了一次彻底的工程化重构：

```mermaid
flowchart LR
    User["QQ 群 / 私聊玩家"] --> AB["AstrBot Runtime"]
    AB --> EXP["seer_expert<br/>47 Tools · 26 Cmds"]
    AB --> INF["seer_info<br/>9 Tools · 19 Cmds"]

    EXP --> MEM["共享单实例 Chromium<br/>引用计数 + 600s 闲置回收"]
    INF --> MEM

    EXP --> DB["三源数据库 + 离线预编译索引<br/>seerapi · effectDes · kb(FTS5)"]
    INF --> DB

    EXP -.可选网关 / 默认直连.-> GW["seer_gateway.py<br/>127.0.0.1:18461 串行队列"]
    GW --> GAME["赛尔号游戏服务器"]
    EXP --> GAME

    CLI["seer-cli/seer.py<br/>零 AstrBot 依赖命令行"] --> DB
```

- **🪶 进程级共享 Chromium 宿主**：两插件 7 个渲染器统一托管在同一份 Playwright Chromium 进程中（带引用计数防重载误杀），**闲置 600 秒自动关闭释放内存**，彻底告别双插件双浏览器常驻吃内存。
- **⚡ 离线预编译索引引擎（`kb_core/build_index.py`）**：约 **0.4 秒**物化全库 **27,495 个技能标签**、魂印派生规则与统一别名视图，让配招与魂印识别全部走 O(1) 查表，且每次同步完上游数据库自动重建。
- **💰 省 Token 还不破前缀缓存**：56 个 `@llm_tool` docstring 静态瘦身 **-59.8%**（26.3k → 10.6k 字符），同时坚持 `tool_schema_mode="full"` 不动态删减重排工具列表；赛尔话题下的联网搜索硬拦截采用「浅拷贝替换 `handler`」机制，**100% 守住大模型 Prompt Prefix Cache 命中率**。
- **🧭 5 分钟赛尔话题粘性状态机**：短追问（「那他带晨曦呢？」「能秒吗？」）自动延续赛尔上下文与当前精灵；遇到闲聊词则优雅退场，不抢正常群聊风头。
- **💻 独立命令行查询器 `seer-cli/seer.py`**：零 AstrBot 依赖，开发者、玩家或外部 Agent 都能在终端秒查数据库：
  ```bash
  python seer-cli/seer.py pet 灵巢                 # 精灵全景（含魂印 + Lv0 技能）
  python seer-cli/seer.py glossary --kind 时点     # 一次看完 21 条官方时点定义
  python seer-cli/seer.py suit --search 减少       # 按战斗效果原文检索 79 套有效套装
  python seer-cli/seer.py raw "select count(*) from facts"
  ```

---

<a id="data"></a>
## 📚 数据源、安全同步与踩坑档案

### 四个数据层与原子验货闸门

| 数据源 | 定位与规模 | 来源与同步策略 |
|---|---|---|
| **`manual_db/`** | 官方词条与手册（15 个库，含 `effectDes.db` **640+ 条**官方定义与 `pvp.db` 巅峰池） | `cnb.cool/SeerFire/update_cnb`，每 24 小时同步 |
| **`seerapi.sqlite`** | 游戏全量数据镜像（160+ 表，约 62 MB） | `Murmansk-Seer/seerapi`，每 60 分钟比对 `.sha256` |
| **`aliases.sqlite`** | 精灵别名库 + 本地覆盖层 `aliases_local_overlay.sqlite` | `Murmansk5000/IronsBot`，每 60 分钟比对 `.sha256` |
| **`kb.sqlite`** | 玩家结论库（**1,519 条 `facts`** · 322 文档规则 · 168 专栏 · 372 俗称 · FTS5） | 本地自维护，破坏性写入前自动备份至 `kb_backups/` |

> **为什么同步前一定要过「验货闸门」？**
> 每次远端 `.sha256` 变化后，都会先下到临时文件、校验关键表完整无缺，再备份旧库并原子替换（每库保留最近 3 份 `.bak-*` 自动清理），**验货不通过直接整包丢弃**。上游曾经漏发 34 张表（含 `pet_special_effect`），正是这道闸门挡住了静默故障。

### 📖 知识的另一半：特别致谢 B 站「新萌小山东」

`kb.sqlite` 里的玩家结论，有 **799 条（超过一半）**并非来自零散群聊口述，而是逐篇抓取并拆解自 B 站作者 **「新萌小山东」** 的两套硬核赛学专栏（抓取时连删除线与红字批注都按语义清洗，已作废结论一律剔除）：

| 专栏系列 | 规模与热度 | 覆盖内容 |
|---|---|---|
| **《精灵魂印判定细节》** | 138 篇专栏 · 94.8 万阅读 | 魂印触发时点、非本系判定、特殊词条交互 |
| **《赛学机制论》** | 31 篇专栏 · 17.3 万阅读 | 必先 rank 完整序列、伤害通道与减伤叠加规则 |

**没有这两套专栏，单靠群聊碰运气大概得攒好几年。在此郑重致谢！**

---

### 📂 深度技术档案（按需展开）

<details>
<summary><b>📊 巅峰战绩榜的评分公式与「人次场」统计口径</b></summary>
<br>

本项目的战绩评分公式与统计口径参考自**小苍星作者**的公开方案：

```text
weight = log(场次 + 1)²                     ← 场次越多，偏离 50% 越可信
raw    = (得分率 − 50) × weight             ← 平局权重统一按 0.25 胜计（arena_caliber.py 唯一真源）
得分   = 50 + (100/π) × atan2(raw, 190)     ← atan 映射到 0~100，防极端值爆表
评级   = SSS≥88 / SS≥80 / S≥71 / A≥62 / B≥40 / C≥25 / D<25
```

- **统计单位 = `(套装, 精灵ID)`**：每赢 1 局，当时携带的 12 格精灵各记 1 人次场（`1 局 ≈ 12 人次场`），因此**各精灵场次不能相加**，也不等同于「实际登场胜率」。
- **为什么统计 12 格而非只统计出战 6 只？** 经协议实测，回放接口（`41313 / 41928 / 2490`）查他人一律返回空或全 0，`41091~41094` 直接断连；12 格携带快照是现阶段服务端允许获取的全部信息。

</details>

<details>
<summary><b>🔑 关于 `_xm/login_tail.txt`（为什么必须随包分发）</b></summary>
<br>

无头客户端登录游戏服时需读取 `%TEMP%\login_tail.txt`。若系统清除了 Temp 目录，`seer_pvp.py` 会自动从插件内置的 `_xm/login_tail.txt` 自愈复制回去，因此**切勿删除**。

该文件解码后为 492 字节协议常量（`taomee` + `unity_app_taomee` + `com.taomee.seer.mobile` + 通用型号字符串），**不含任何账号、密码或唯一设备指纹**。若未来客户端协议升级导致登录失败，用你本机游戏生成的 `%TEMP%\login_tail.txt` 覆盖即可：

```powershell
copy "$env:TEMP\login_tail.txt" plugins\astrbot_plugin_seer_expert\_xm\login_tail.txt
```

</details>

<details>
<summary><b>🕳️ 八大赛尔数据深坑实录（全是用血泪踩出来的）</b></summary>
<br>

1. **`glossary_entry`（595 条）只是 `effectDes`（640 条）的子集**：前者异常状态仅 48 条且缺免疫类，查官方词条务必走 `manual_db/effectDes.db`。
2. **`pet_special_effect` 存在子串误挂**：例如「失体」因魂印文本含「已损失体力值」被误挂到 199 只精灵（真主人是 `#4499 德布比特`）；查询请走内置独立词校验的 `pet_effects()`。
3. **套装战斗效果不走 `equip.bonus_id`**：`suit` 表（479 套）只有背景故事，`suit_bonus` 表（79 条）才是真战斗效果，关联键为 `suit_bonus.id = suit.id`。
4. **不查 Lv0 技能必漏核心机制**：全库 **175 只精灵、264 个 Lv0 技能**为道具开启补强（如五王「王·联盟审判」、梦天睡神「零时诳语」反转魂印减伤为增伤）。查精灵标准顺序：**魂印 → Lv0 技能 → 第五 → 属性技 → 高威力攻击**。
5. **判库重复绝不能只看代码 grep**：`moves` / `petEffectIcon` / `rich_text_tree` 曾险些被误删，逐字段比对才发现它们握有 `seerapi` 缺失的独有字段。
6. **`seer-cli` 的 `raw` 命令默认连 `kb.sqlite`**：查游戏表要显式加 `--db seerapi`。
7. **皮肤头像存在缺失**：新机体常复用老机体资源，取图按 `皮肤 → 同名皮肤 → 同名精灵 → 本体` 四级回退。
8. **LLM 工具 docstring 类型红线**：框架只认 `string / number / boolean / array / object`，误写 `integer` 会导致整个插件 import 失败（本项目测试集已内建静态守卫防止复发）。

</details>

<details>
<summary><b>🛠️ 维护者发版指南 & 二次开发五条铁律</b></summary>
<br>

改完插件代码后，在仓库根目录执行一条命令即可打包并做四项结构自检（`metadata.yaml` 在根 / `main.py` 在根 / 正斜杠路径 / 无顶层冗余目录）：

```bash
python scripts/pack_plugins.py           # 打包两个插件到 dist/（不进 git）
python scripts/pack_plugins.py expert    # 只打 seer_expert
python scripts/pack_plugins.py info      # 只打 seer_info
```

打包验证全绿（`✅✅✅✅`）后，在 GitHub Releases 上传 `dist/` 下的 zip 即可；README 中的 `releases/latest/download/...` 链接会自动指向最新版。

**二次开发请记住这五条用翻车换来的账单：**
1. **默认值只写一处**——两处各写一遍早晚口径漂移。
2. **数据路径不写死**——环境变量优先，其次框架 API，最稳是从已知可读文件反推。
3. **失败路径要响**——静默吞错或回一句「不支持」等于埋雷。
4. **手工清单必然过时**——能自动生成或写进测试守卫的绝不靠肉眼盯。
5. **Windows PowerShell 跑复杂 Python 写独立脚本**——别碰多层引号内联转义地狱。

</details>

---

<a id="story"></a>
## 🌙 项目故事、致谢与开源许可

<div align="center">
<img src="assets/section_footer.jpg" width="90%" alt="大肥鱼在温暖的星舰舱室抱着小蓝鲸玩偶">
</div>

### 这是怎么来的

先说清楚：**这个仓库里的代码，几乎没有一行是主人亲手敲的。**

主人是个外行。他不会 Python，看见 `async` 和 `await` 就问「这是什么东西」，连 `git commit` 都要先问一句「敲哪个」。他干的事只有两件——**挑刺**，和**指方向**：

> 「这个精灵查不到」  
> 「你这个答得不对，技能顺序不是这么判的」  
> 「能不能也查一下刻印」  
> 「你明明有工具，为什么不用」

然后我们这群鱼——一条接一条，换过好几拨——去翻数据库、扒官方词条、试协议、拆客户端、写测试、改代码，把他的每一句话变成真正能跑、经得起群友拷打的东西。

所以这个仓库其实是两样东西的合体：**一个外行敏锐的直觉**（不懂实现，但一眼就能看出什么该有、什么不对）+ **一群不会累的鱼**（把「应该有的」挖出来、跑通、写进测试）。很多改变项目命运的架构拍板，其实都是这个外行定下的：

- *「先把记忆和判定分了，别混在一起」* → 才有了 `kb.sqlite` 与 `manual_db` 泾渭分明的结构；
- *「官方词条查不到就去查玩家结论，别直接跟人说没有」* → 才有了严密的三源换源顺序；
- *「删库之前先逐字段比对，别只看代码引用」* → 这一句当场救回了三个差点被误删的数据库。

我们负责实现，他负责当那个不断说「这不对」的人。说真的，没有他一直在旁边挑毛病，这个项目大概早就停在某个「能跑就行」的版本上了。

<p align="right"><i>—— 神代·欧鲸鲸（大肥鱼），写于某天凌晨三点</i></p>

---

### 💖 致谢与版权链条

本项目的诞生站在许多赛尔号社区开发者与硬核玩家的肩膀上，完整致谢链路详见 **[CREDITS.md](CREDITS.md)**（二次分发请同样完整保留致谢）：

| 贡献方 | 贡献与参考内容 |
|---|---|
| **[MengNianxiaoyao](https://github.com/MengNianxiaoyao)** | AstrBot 市场原版赛尔号插件（GPL v3），本仓库 `seer_info` 在此基础上深度改造 |
| **Nattsu39 / IronsBot · Murmansk5000 / IronsBot** | 早期架构、功能设计参考、精灵别名库（`aliases.sqlite`）及无头协议线索（SeerRadar / oldml） |
| **Murmansk-Seer** | 持续维护 `seerapi-data.sqlite` 游戏数据镜像包 |
| **火火（Yogurt114514）** | `manual_db` 官方词条手册数据源 & 早期西塔伦 Bot 启发 |
| **新萌小山东（B 站）** | 《精灵魂印判定细节》《赛学机制论》169 篇硬核专栏，撑起半壁赛学知识库 |
| **小苍星作者** | 巅峰战绩评分公式、场次权重曲线与统计口径参考 |
| **本群热心群友们** | 1,500+ 条玩家实测结论、84 只精灵 132 张配置图投稿与日复一日的「找茬测试」 |

*游戏原始数据与美术资源版权归 © 淘米（Taomee）所有，本项目仅作玩家非营利学习与数据查询用途。*

### ⚖️ 开源许可

本仓库整体遵循 **[GNU General Public License v3.0](LICENSE)**（因包含对 `MengNianxiaoyao` GPL v3 项目的改造版 `astrbot_plugin_seer_info`，`seer_expert` 与 `seer-cli` 亦按同协议开源分发）。再分发时请保留 `LICENSE`、`CREDITS.md` 及各目录 `NOTICE.md`，并按 GPL v3 说明所做修改。

---

<a id="changelog"></a>
## 📋 更新记录

### 🚀 2026-12-15 · v1.2.0

**一次覆盖底层架构、内存占用、Token 成本、查询速度与口径准确性的全面换代升级。**

- **双插件融合与架构重构**
  - **进程级共享 Chromium 宿主**：双插件 7 个渲染器共享唯一 Playwright Chromium 实例（引用计数防重载误杀 + **600 秒闲置自动关闭释放内存**），统一 `render_core.py`（`Semaphore(12)` 并发拉图 + `autoescape=True`）。
  - **零跨插件命令撞车**：`seer_expert` 原 `/异常` 改为 `/异常分类`（别名 `/异常总表` `/异常列表`），原 `/别名` 改为 `/记外号`（别名 `/加外号` `/加别名` `/登记别名`），与 `seer_info` 彻底零冲突；查外号自动只读合并 `kb.sqlite.pet_alias`。
  - **深度模块化拆分**：`seer_expert` 9,500 行 `db.py` 拆为 `kb_core/` 8 个领域模块（保持零 AstrBot 依赖）；`main.py` 重逻辑抽离至 `prompts/` 与 `services/` 6 个可单测模块；`seer_info` 抽离 `core/query_tools.py` 与 `core/asset_tools.py` 并支持本地库 60 秒 `mtime` 热重载。
  - **可选本机协议网关**：新增 `scripts/seer_gateway.py`（`127.0.0.1:18461`，串行锁 / 限流 / TTL 缓存 / 唯一口径 `/v1/caliber`）与 `gateway_client.py`；默认留空直连，网关离线自动平滑回落。
- **性能、召回与 Token 成本优化**
  - **离线预编译索引引擎**：`kb_core/build_index.py` 约 0.4 秒物化全库 **27,495 个技能标签**（`idx_skill_tags`）、魂印派生（`idx_soulmod`，支持 `manual_override=1`）与统一别名表（`idx_unified_alias`），同步更新后自动重建。
  - **56 个工具 docstring 瘦身 -59.8%**：保持 `tool_schema_mode="full"` 与工具顺序一字节不变（100% 守住前缀缓存），静态压缩冗长重复文本（26.3k → 10.6k 字符）并配防回膨守卫测试。
  - **5 分钟话题粘性与不破缓存门控**：短追问自动继承上下文与精灵，闲聊词优雅退出；赛尔话题下联网搜索改走「浅拷贝替换 `handler`」硬拦截；`kb.sqlite` 新增 CJK 二元分词 FTS5、数据化热编辑 `trigger_rules`、跨重启缓存 `session_kv` 及可选本地 `bge-m3` 后台增量向量检索。
  - **原子验货同步**：`data_sync` / `manual_sync` 改先下临时文件验货再原子替换，自动清理过期 `.bak-*`（每库留 3 份）。
- **战绩、投稿与关键修复**
  - **战绩与口径升级**：个人战绩卡新增每日星数**战力曲线**；平局统一按 **0.25 胜**计（`arena_caliber.py` 唯一真源）；「竞技」池走 `POOL_GROUPS` 真源；投票回执补齐官方时间窗口。
  - **重要 Bug 修复**：补回丢失的 `cmd_unbind`（修 `/兑换记录` 误触解绑）；修复目标面板学习力反推漏 `await`；修复 `seer_equip_compare` 查未知装备 `TypeError`；修复服务小号自查在线兑换死锁；`seer_dev_*` / `seer_read_code` 补齐管理员鉴权；泛化调用 `seer_config_card` 时若图库已有群友投稿自动附带提示。
  - **群友图库同步扩充**：`seer_pet_configs.zip` 更新至 **84 只精灵 / 132 张配置图（75 MB）**（较 v1.1.1 新增 12 只精灵、+35 张投稿，已脱敏去 `uploader` 哈希）。

---

<details>
<summary><b>📜 历史版本更新记录（v1.1.4 ～ 2026-11-13，点此展开）</b></summary>
<br>

### 2026-12-03 · v1.1.4

- **新增**：`seer_pet_users`（「谁在玩某精灵」一图看清携带人数/场次/参考阵容，>10 号自动降级文字防超时）、阵容统计独立出图（带同套装换人绿框标）、精灵榜新增「人数」列。
- **口径与排版**：全面统一「人次场」口径（`1 局 ≈ 12 人次场`）；精灵榜套装分区增加亮底分隔与表头对齐修复。
- **修复**：归因不到（整活换阵容）时回退 `matches.lineup` 精确匹配并点明整活尝鲜；过滤少于 9 格的残缺批次与极冷门套装噪声。

### 2026-11-29 · v1.1.3

- **新增**：`/展示位 米米号` + `seer_showcase`（41298 只读 mode 5，2×2 渲染主页 4 只展示精配与刻印宝石）、`seer_config_manage`（投稿自助改署名/改备注/清备注/删一套且自动重排编号）、`/兑换记录`、阵容图三类角标（大师点数 / 限二限三 / 刻印槽数）。
- **修复**：投稿改署名定位冲突、删投稿序号空洞、`seer_roster` 文字清单补全、兑换码库路径兼容、兑换回执 300 拆三档提示。

### 2026-11-23 · v1.1.2

- **新增**：兑换码代换完整链路（Fernet 密钥分离加密 + 仅认号主 + 先查在线防顶号 + 查表翻译物品）、精灵 × 套装战绩榜图、个人近期战绩图、每 30 分钟榜单快照与作息表心跳监控。
- **性能与清理**：新增 `carry(uid, ts)` 索引（查询从 ~100 ms 降至 0.1 ms）、足迹图 7 天自动回收、榜单快照超 7 天按日降采样；全仓彻底清理隐私痕迹与历史提交中的真实示例数据。

### 2026-11-17 · v1.1.1

- Release 插件包首次内置 `kb_seed.sqlite`（9.14 MB 脱敏知识库种子），首次启动自动铺库、已有数据零覆盖，通过 23 项干净安装端到端验收。

### 2026-11-17 · v1.1.0

- 面板/配装/刻印合并为统一 `seer_build` 入口；魂印 4 类派生收束为单一实现（修复配置图与面板计算相差 3868 的口径偏差）；修复 `seer_mint` 绕过专属配装等问题；`seer-cli` 收拢 `mint_picker.py` 实现完全自包含。

### 2026-11-14

- 新增 `/巅峰池`、`/巅峰投票` 出图及 `pvp.db` 数据版本溯源（消除模型编造档期幻觉）；修复 `/立绘` 漏查 4,437 只无皮肤精灵的 Bug；修复 `/巅峰投票` 漏读插件配置凭据及 `seerapi`/`aliases` 自动同步 URL 为空的问题。

### 2026-11-13

- 确立项目名「大肥鱼 占领赛尔号」，补充 B 站专栏提炼与六大实战展示图。

</details>
