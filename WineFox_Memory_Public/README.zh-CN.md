# WineFox Memory · 公开版 v0.1

面向长期自然交流的情景记忆与主动回忆引擎。保留历史原文，利用 Scene / Anchor / Cue / Source Span 建立多入口索引；通过 PLAN → BM25/RRF → S2 → F2 选择可能有实质帮助的经历，允许主模型继续自主查阅。

本版从用户提供的 Local Next v0.5 实际源码提取，不包含原酒狐的私人历史、日记、Core、人格、归档数据库或密钥。默认角色为通用友善对话助手，用户可自行修改。保留原有单主人/单 Agent 身份约定及中文提示词。正式酒狐项目不受影响。

## 1. 无 API Key 体验

需要 Python 3.10+（SQLite 需支持 FTS5），核心功能只使用标准库。无需先安装独立实验台或准备数据库。

在项目根目录打开 PowerShell：

```powershell
py winefox_local_next.py init
py winefox_local_next.py check
py winefox_local_next.py ui
```

也可双击 `INIT_WINDOWS.bat`、`CHECK_v04.bat`、`start_ui_memory_next.bat`。默认工作台地址 http://127.0.0.1:8770/。如无 `py`，使用 `python`。

首次初始化会自动创建空的聊天历史、Core、通用人格、SQLite 记忆库与日记库。重复初始化不清空现有数据；如果存在非空历史而缺少归档库，程序会拒绝创建替代库。**请在独立新目录使用公开版，不要覆盖原私人项目。**

工作台提供记忆归档、浏览、注入参数、日记阅读及离线输入预览。离线预览不调用辅助模型 API，但可正常运行本地日记检索。空历史首轮只有 Core、日记、读钟四项工具；保存首轮交流后，五项历史回忆工具即可加入，尚未结构化的原文同样可查。

离线演示与工程测试：

```powershell
py examples/offline_demo.py
py -m unittest discover -s tests_next -v
```

演示使用虚构的望远镜、工具箱与唱片交流，归档模型输出由确定的 mock 提供，实际执行结构校验、SQLite 保存、BM25/RRF 搜索、原文回读与请求预览。临时数据自动清理，不会访问你的正式数据库，也无需 API Key。不是算法准确率实验。

## 2. 启用真实聊天

1. 复制 `.env.example` 为 `.env`，填写自己的 DeepSeek API Key。不要上传 `.env`。
2. 按需要编辑 `data/persona.md` 和 `data/memory.md`（UTF-8）。
3. `py winefox_local_next.py review` 输出实际提示词、工具及审核 SHA-256。
4. 确认允许相关交流数据发送给 DeepSeek 后，把实际 SHA-256 填入下方命令（不要照抄占位符）：

```powershell
py winefox_local_next.py approve --sha256 YOUR_REVIEW_SHA256 --allow-remote
py winefox_local_next.py chat
```

或通过 `start_chat_memory_next.bat` 启动。默认自动归档开启，可用工作台关闭，也可使用 `chat --no-archive` 启动。真实请求可能计费。首次使用及真实 API 验收由使用者完成。本机工作台只绑定回环地址，不要暴露公网。不要让多个聊天终端同时写同一历史文件。

## 3. 保留的初始设置

| 模块 | 默认模型 | 思考模式 | 最大输出 token（单次请求） |
|---|---|---|---:|
| 主模型 | deepseek-flash | high | 90000 |
| 自动及委托回忆 PLAN/S2/F2 | deepseek-v4-pro | off | 1536 |
| 两阶段归档 Scene/Anchor | deepseek-flash | high / P2 | 30000 |

归档 P2 使用全新虚构示范，保留结构合同和模型参数，不能直接继承旧私人示范的实验性能。默认使用官方 DeepSeek API，模型可用性和 token 上限由服务端决定。上述实际模型参数在源代码中固定，并非由 `.env` 的旧 MODEL / MAX_TOKENS 字段控制。更改正式提示词或受审核配置后重新审核。

| 参数 | 默认值 |
|---|---:|
| 自动归档阈值 | 30 条有效待整理消息 |
| 暂不归档的最新消息 | 20 条 |
| 单次最大归档任务 / API 请求预算 | 100 / 120 |
| 近期消息数 | 30 条 |
| 近期估算 token 预算 | 8000 |
| 首轮组装估算 token 预算 | 50000 |
| 固定 Core 目录 | 24 条 / 3000 估算 token |
| AI Core 目录 | 不限 |
| 自动回忆候选 / 宽范围候选 | K40 / K80 |
| S2 并行分片 | 最多 4 路 |
| F2 最终注入 | 最多 3 组、4500 字符 |
| 高级回忆 | 每轮 2 次（含自动回忆） |
| 普通回忆数据 / 分类 | 每轮 8 / 4 次 |
| 全部工具调用 | 每轮最多 20 次 |
| 回忆导航 / 原文预算 | 8000 / 20000 字符 |
| 日记推荐 | 默认开启；5 候选、最多 3 页、5000 估算 token |

具体配置见 `config/memory_defaults.json` 和 `config/diary_config.json`；前者会初始化到本地 `data/memory_next_settings.json`，工作台修改后以本地配置为准。token 为估算值，不是服务端精确分词结果。日记支持可选本地 BGE（须已有依赖和缓存，未安装则关键词降级），主历史检索仍为 BM25/RRF。

## 4. 代码阅读入口

- `winefox_next/storage.py`：后台缓存归档、快照及新原文覆盖层。
- `winefox_next/vendor/archive/winefox_experience_lab/`：原文注册、两阶段记忆形成、校验与恢复。
- `winefox_next/vendor/active/advanced_recall.py`：多尺度 PLAN、S2、F2。
- `winefox_next/vendor/active/active_memory.py`：主动回忆工具和工作状态。
- `winefox_next/session.py`：正式请求、Core、日记与原生工具续轮。
- `winefox_next/workbench.py` / `.html`：本地管理界面。
- `examples/offline_demo.py`：可运行的接口使用示例。

当前是可独立运行的研究原型，还不是通用 SDK 或 MCP 服务。此前 DSH/QQ 插件及私有工作区没有打包；也没有自动合并本次源包不含的 v0.6 / v0.6.1 功能。此次全部工程测试使用合成数据与 mock，没有真实 API 调用，也没有重新验证检索效果、真实 BGE、Windows 实机浏览器。原项目与私人数据完全保留在原上传包中。

## 5. GitHub 发布

建议在旧仓库的一个新分支上审阅本包的变化。将压缩包解压后只复制公开版文件，不要复制你的现有 `data/`、旧补丁包、`.env` 或日志。不要删除已有许可文件，先核对原许可证是否适合新版本。发布前阅读 `PRIVACY.md`。如果旧仓库或其历史提交曾含隐私或密钥，仅在新提交中删除并不能清除旧历史；需要检查历史并按情况轮换密钥、清理历史。

本包未向 GitHub 推送；旧仓库内容与许可证未能在线核实，故没有擅自授予新许可证。见 `LICENSE_STATUS.md`。
