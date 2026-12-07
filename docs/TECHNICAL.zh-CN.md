# WineFox Memory — 技术文档

[返回项目首页](../README.zh-CN.md) · [English](TECHNICAL.md)

本文对应 **Public v0.1（基于 Local Next v0.5）**，详细说明运行配置、记忆形成、检索算法、工具接口和工程限制。参数依据实际公开版源码及初始配置，不沿用旧 Cand/Episode 架构的数值。

## 1. API 与模型配置

复制根目录的 `.env.example` 为 `.env`：

```ini
API_KEY=你的DeepSeek_API密钥
BASE_URL=https://api.deepseek.com
TIMEOUT=120
```

本版固定使用官方 DeepSeek Chat Completions 接口 `https://api.deepseek.com/chat/completions`，尚未实现可直接切换任意服务商的适配器。初始化、检查、浏览、离线预览、演示和模拟测试均不需要 API Key。

| 阶段 | 实际模型标识 | 思考模式 | 单次最大输出 Token |
| --- | --- | --- | ---: |
| 主对话 Agent | `deepseek-flash` | enabled / high | 90000 |
| PLAN 查询规划 | `deepseek-v4-pro` | disabled | 1536 |
| S2 候选初筛 | `deepseek-v4-pro` | disabled | 1536 |
| F2 原文效用选择 | `deepseek-v4-pro` | disabled | 1536 |
| Scene 形成 | `deepseek-flash` | enabled / high | 30000 |
| Anchor 形成 | `deepseek-flash` | enabled / high | 30000 |

上述数值是**单次请求的最大输出上限**，不是实际输出量，也不是模型上下文窗口长度。模型可用性和服务端实际接受的限制以 API 服务为准。当前不自动替换模型。

`.env` 的超时设置用于主对话（当前入口至少 120 秒）；辅助回忆和归档各有独立超时。各阶段模型及输出上限在源码中设定，并非工作台参数，也不能通过旧版 `.env` 的 `MODEL`、`MAX_TOKENS` 覆盖。

配置位置：

- `winefox_local_next.py`：端点检查、主模型和辅助回忆客户端。
- `winefox_next/session.py`：主模型输出上限、提示词和工具循环。
- `winefox_next/vendor/active/advanced_recall.py`：PLAN、S2、F2 的请求参数与校验。
- `winefox_next/storage.py`：归档模型及执行配置。
- `winefox_next/vendor/archive/winefox_experience_lab/`：归档提示词、结构化校验和恢复。

公开版保留原 P2 归档提示词结构及模型配置，但将私人 Few-shot 替换为全新的虚构示例。因此，旧私人版的归档实验结论不能直接视为公开版的性能结论。

## 2. 记忆表示与存储

原始消息保存于 `data/chat_history.jsonl`，保留说话者、时间和顺序。归档将原文划分为连续 Scene，再从每个 Scene 中提取更细粒度的 Anchor。每个 Anchor 可以关联多个 Cue 和原文证据跨度。Source Span 指向原始消息；逐字引文能够匹配时记录字符范围，否则可以保守保留整条消息引用。Anchor 证据可以重叠，不需要覆盖 Scene 的每句话。生成的标签与线索不替代原文，也不保证对历史的解释一定正确。

默认归档库位于 `data/memory_next_archive/memory_archive.sqlite3`，包含原始消息、Scene、Anchor、Cue、Source Span、覆盖关系及归档元数据。后台任务在缓存库中整理新经历，完成校验后发布更新。自公开版 0.1.1 起，发布采用 SQLite 事务增量 INSERT/UPDATE，不再整体替换正式数据库文件。前台加载内存快照并叠加最新原始消息，因此尚未完成结构化归档的近期历史同样可查。备份应同时保留完整 JSONL 和 SQLite 归档，不能只备份派生索引。

自动归档在远程调用获准后默认启用。普通归档会等待足够多的待整理消息，并保留最新消息尾部；手动归档可跳过通常的触发阈值，但仍遵守尾部保留和未闭合场景策略。失败重试与恢复有预算限制。不要同时启动多个写入同一历史文件的聊天进程。

### 增量归档与并发读取（公开版 0.1.1）

- 后台维持单一归档写者，使用固定的原文快照及独立缓存库完成模型整理；模型推理期间不持有正式归档数据库的事务。
- 前台通过真实 SQLite 共享读事务读取基础结构和原文，释放连接后叠加最新原文，构建本轮固定的内存检索视图。自动回忆及后续主动工具共用同一视图。
- SQLITE_BUSY/LOCKED 重试间隔为 **0.5 秒**，前台默认锁等待预算 **3 秒**，归档发布默认锁等待预算 **30 秒**。这些是锁等待预算，而非模型推理或整个操作的超时上限。正式归档使用 DELETE journal 模式。
- 读锁超时时，已经加载过记忆的前台可使用最近一次内存结构缓存及最新原文；没有缓存的冷启动仍可能明确报告锁异常。不存在持久读取副本。
- 整理完成却无法提交时，`archive_staging/ready.json` 保存结果，下次归档优先尝试发布，无需重复调用模型完成这批已缓存的工作。提交标记与单一事务防止提交后异常退出造成重复写入。对于旧版没有 ready 标记的缓存，保留并校验后恢复；真正未整理的消息仍可能触发模型请求。
- 升级前关闭聊天、工作台及归档进程，备份整个本地 data 目录（包括缓存）。不要手动删除 SQLite journal 或 staging 来绕过错误。异常退出留下热回滚日志时可能需要 SQLite 正常可写恢复。`CHECK_v04.bat` 现在调用详细离线诊断（`py winefox_local_next.py diagnose`），报告锁策略、数据库检查及请求预览。空历史首次预览只加载四项工具是正常的，有历史后加载九项。

## 3. 实际检索算法

在线主历史检索使用 **BM25 + RRF（倒数排名融合）**，索引包含三个字段：原始消息正文、Anchor 标签、Anchor Cue。各字段命中会映射至对应 Scene。Scene 标题及导航信息供后续模型初筛使用；当前主历史检索不是向量数据库检索。

1. PLAN 根据当前回忆目标及近期上下文生成最多三条互补查询（`event`、`topic`、`keyword`），保留原始目标作为一条检索路径，去除重复表达。
2. 每条查询在各字段检索，每条路径取排名前 20 的命中，以常数 60 的倒数排名项融合到 Scene 层级。聚焦回忆最多取 40 个候选 Scene，宽范围最多取 80 个。
3. S2 的候选卡包含 Scene 标题、Anchor 标签、Cue 及少量原文窗口。候选分为最多四路并行初筛；聚焦模式每路最多打开 3 个候选，宽范围模式每路最多打开 4 个，也允许不选。
4. F2 阅读打开的候选 Scene 原始消息，结合当前目标与已有语境判断信息效用。程序校验模型选择的原文引用，并在最终预算内分配内容，最多提供 3 组原文、4500 字符。自动注入的原文不一定是完整 Scene，可用 `read_scene` 继续阅读。

自动辅助回忆是独立模块，默认不读取主 Agent 的人格或完整 Core。主 Agent 获得参考原文后，可以根据自己的理解继续主动搜索、阅读和委托高级回忆。当前自动辅助模块是多阶段检索与筛选流程，尚不是无限制的递进图检索。

## 4. 默认运行参数

初始设置位于 `config/memory_defaults.json`，初始化后写入本地 `data/memory_next_settings.json`。工作台修改的是本地运行配置；修改初始模板不会自动覆盖已存在的配置。

| 参数 | 默认值 | 含义 |
| --- | ---: | --- |
| `auto_archive` | true | 聊天后启用自动归档。 |
| `archive_threshold` | 30 | 通常触发所需的有效待整理消息数，按单条消息而非问答轮次计。 |
| `retain_recent` | 20 | 归档暂时保留的近期消息尾部。 |
| `max_jobs` | 100 | 每次归档周期最多任务数。 |
| `max_api_requests` | 120 | 每次归档周期 API 请求预算。 |
| `recent_chat_messages` | 30 | 近期原始消息数量上限。 |
| `recent_chat_budget_tokens` | 8000 | 近期消息估算 Token 预算。 |
| `max_input_tokens` | 50000 | 首轮上下文组装估算预算。 |
| `core_pin_max_items` | 24 | 固定 Core 目录条目上限。 |
| `core_pin_budget_tokens` | 3000 | 固定 Core 目录估算 Token 预算。 |
| `ai_core_max_items` | -1 | AI Core 目录条目不限。 |
| `ai_core_budget_tokens` | -1 | AI Core 目录预算不限。 |
| `auto_diary` | true | 启用可能相关的日记推荐。 |

Token 使用本地估算器，并非服务端精确分词。首轮组装预算也不是整个工具续轮请求的服务端硬上限。Core 的完整正文按需展开，不默认全部注入。公开版 Core 从空白开始，可以通过本地 Core 文件维护；尚不包含自动 Core 整合和认识编辑 Agent。

### 回忆与工具预算

| 参数 | 默认值 |
| --- | ---: |
| 聚焦 / 宽范围候选池 | 40 / 80 个 Scene |
| S2 并行分支 | 最多 4 路 |
| F2 最终注入 | 最多 3 组 / 4500 字符 |
| 高级回忆 | 每轮 2 次，含自动回忆 |
| 普通记忆数据工具 / 分类工具 | 每轮 8 / 4 次 |
| 全部工具调用 | 每轮最多 20 次 |
| 回忆导航 / 原文结果预算 | 8000 / 20000 字符 |

这些预算由主动回忆与主会话代码实际执行，暂未全部开放为工作台参数。导航卡是本轮临时回忆状态，对它们分类不会修改长期档案。

## 5. Core 与日记系统

Core 默认注入标题和导语组成的目录，支持一次展开多条完整正文。新安装的手工 Core 可写入 `data/memory.md`；固定与 AI Core 条目保存在 `data/core_entries.json`。目录预算限制预览，而不是永久截断底层内容。

日记由角色自行维护，与自动归档独立。默认配置见 `config/diary_config.json`：

| 设置 | 默认值 |
| --- | --- |
| 检索模式 | 混合（关键词 + 可用的本地语义检索） |
| 可选语义模型 | `BAAI/bge-small-zh-v1.5` |
| 自动下载模型 | 禁用 |
| 推荐候选 / 最多展示 | 5 / 3 页 |
| 推荐估算 Token 预算 | 5000 |
| 永久删除 | 禁用 |

可选语义检索需要本机已有 `sentence-transformers` 依赖及缓存模型，否则降级为关键词检索。这项 BGE 功能只用于日记，不是当前主历史索引。自动推荐不计为主动打开日记；通过支持的入口进行阅读、编辑等操作会留下记录。本公开版基于 Local Next v0.5，之后私人版增加的回收站删除理由等功能尚未迁入。

## 6. 工具与模型输入

| 工具 | 用途 |
| --- | --- |
| `search_memory` | 搜索历史字段，获取导航线索。 |
| `read_scene` | 阅读完整 Scene（受分页和预算约束）。 |
| `read_neighbors` | 探索相邻历史场景。 |
| `classify_memory` | 管理本轮临时回忆导航。 |
| `recall_memory` | 委托高级回忆。 |
| `read_core_memory` | 根据目录 ID 批量展开 Core。 |
| `winefox_diary_read` | 查看目录、搜索、阅读日记及支持的历史记录。 |
| `winefox_diary_manage` | 写作、编辑、整理、恢复日记。 |
| `winefox_get_current_time` | 读钟（Asia/Shanghai 及 UTC）。 |

正式请求保留原生 user/assistant 消息角色及时间顺序。工具声明使用 API 顶层 `tools` 字段。离线预览使用实际组装代码，但跳过远程自动回忆。空记忆库首次交流只有 Core、日记和读钟四项工具；首轮交流保存后，历史回忆五项工具就可以加入。`check` 输出的是程序实现的全部工具，不一定是当前这一轮实际注入的子集。

```powershell
py winefox_local_next.py review
py winefox_local_next.py preview --question "你好，今天聊聊园艺吧。"
```

`review` 打印实际提示词、工具声明与审核指纹；正式远程请求需要用户明确批准该指纹。审核清单变更后重新批准。预览可能包含私人上下文，请勿公开提交。

## 7. 常用命令与源码导航

在项目根目录运行；没有 `py` 时用 `python` 代替。

| 命令 | 用途 |
| --- | --- |
| `py winefox_local_next.py init` | 初始化，不使用网络。 |
| `py winefox_local_next.py check` | 离线检查归档和工具。 |
| `py winefox_local_next.py diagnose` | 详细离线诊断（也可双击 `CHECK_v04.bat`）。 |
| `py winefox_local_next.py ui` | 启动本地工作台。 |
| `py winefox_local_next.py ui --port 8771` | 使用其他本地端口。 |
| `py winefox_local_next.py chat` | 完成审核及 API 设置后聊天。 |
| `py winefox_local_next.py chat --no-archive` | 本次聊天不启动自动归档。 |
| `py examples/offline_demo.py` | 虚构数据离线演示。 |
| `py -m unittest discover -s tests_next -v` | 运行本地工程测试。 |

启动器及审核操作见[首页快速安装](../README.zh-CN.md#-快速安装)。如果浏览器仍连接旧工作台，请关闭旧 Python 进程再启动正确项目，或者指定新端口。如果已有非空历史但归档库丢失，初始化会拒绝直接创建替代库，请恢复匹配的备份，不要为了通过检查而删除历史。

```text
winefox_local_next.py                命令行入口、模型客户端
winefox_next/
  session.py                        主模型请求与工具循环
  core_catalog.py                   Core 目录与批量读取
  diary_seed.py                     日记自动推荐
  settings.py                       运行参数
  storage.py                        归档、快照及发布
  workbench.py / workbench.html     浏览器工作台
  vendor/active/                    辅助回忆与主动工具
  vendor/archive/                   结构化归档实现
maidcore/                           对话、API 及日记服务
config/                             默认运行配置
examples/offline_demo.py            虚构数据离线演示
tests_next/                         本地工程测试
```

## 8. 版本限制、隐私和许可

- 当前是单用户本地研究原型及参考 Agent，不是成熟通用 SDK、多用户服务或 MCP 服务器。DSH、QQ、Minecraft 接入不属于本次公开版。
- 公开版未打包原私人历史、人格、Core、日记、数据库快照、凭据及私人 Few-shot。运行时提示词和工作台以中文为主。详见 [PRIVACY.md](../PRIVACY.md)。
- 数据保存在本地并不意味着已经加密，也不意味着完全不发送数据。批准真实聊天、回忆及归档后，模型服务会收到必要的对话和记忆上下文，可能产生费用。工作台只供本机回环地址使用，不应暴露公网。
- 公开版离线工程测试及演示采用合成数据、模拟模型输出；已在 Linux 环境检查，尚未完成真实 DeepSeek API、Windows 浏览器实机、真实 BGE 和外部公开基准性能验证。不要把工程测试成功当作学术性能领先的证据。
- 参见 [RELEASE_NOTES.md](../RELEASE_NOTES.md)。本项目采用 [MIT License](../LICENSE)。
