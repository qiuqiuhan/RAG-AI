# MyRAG AI — RAG 知识库系统

基于 **LangChain** 的 RAG 知识库问答系统（Streamlit 界面 + LangChain / LangGraph 运行时 + Chroma 向量库 + DeepSeek），
带 **技能中心**、**插件（Tool）系统** 与 **企业级多租户能力**：
既可以是个人单机问答工具（`AUTH_ENABLED=false`），也可以是多部门共用、
按账号隔离的团队知识库平台。
界面是「导航 / 知识库 / 对话」三栏工作台；同时提供桌面窗口（`app_window.py`）、
命令行（`cli.py`）、网页（`app.py`）、HTTP 接口（`api.py`）四个入口，
共用同一套检索逻辑和同一个知识库。

![界面预览](assets/preview.png)

## 1. 功能

**产品功能（八件套）**

- 文档在线预览与引用定位：点回答下方的 `[1]` 直接打开原文，PDF 渲染对应页、
  文本展示上下文窗口，AI 引用的原文与命中段落双重高亮，顺手可改文档标签
- 文档处理任务中心：上传 / 批量导入 / 重建索引的进度、失败原因与处理日志，
  失败任务保留载荷可一键重试（左栏「任务中心」）
- 对话历史管理：按用户 × 知识库独立保存，搜索、续聊、重命名、收藏、删除
  （聊天头部「历史对话」浮层），一问一答自动落盘
- 答案质量反馈：每条回答可点赞点踩，点踩可选问题类型并提交正确答案；
  「点踩 + 正确答案」一键导出为评估数据集，进入质量回归（管理后台 → 评估）
- 知识库数据统计：文档 / 切片 / 存储占用、每日提问次数、检索成功率、
  Token 与费用（左栏「数据统计」）
- 模型管理中心：多 LLM 档案切换 + 连接测试（延迟与模型回复）+ 最近 24 小时
  按模型统计的调用状态（管理后台 → 模型）
- Agent 工作流：把「提示词 / 技能」编排成步骤链，支持模板变量
  （`{input}` / `{prev}` / `{step:名}`）与 contains / nonempty 等条件分支，
  执行过程逐步骤可视化（右栏「工作流」模式）
- 文档标签与高级筛选：给文档打标签，左栏点标签即同时收窄文档列表与
  问答检索范围，叠加原有的类型 / 日期筛选

**知识管理（五项增强）**

统一入口：左栏「知识管理」，或中间文档列表每行的「知识管理」按钮。

- **多知识库权限管理**：owner + 成员表 + 可见性（私有 / 全员可见），
  只读 / 可写两级授权；粒度到单个知识库，与「管理后台 → 知识库权限」共用同一套 ACL。
  A 库成员默认看不到 B 库，版本、摘要、图谱、统计全部跟着这条线隔离
- **文档版本管理**：每次导入 / 内容更新自动留快照（原文副本 + 完整元数据），
  按「逻辑文档」聚合，不因内容哈希变化而断链；可查看版本列表、逐字段对比差异、
  下载历史原文、一键回滚，回滚后仍可再回滚
- **知识图谱**：默认只在你点击「本地构建图谱」时从文档标题/章节在本机建图，
  也可直接导入自己准备的实体关系 JSON；上传文档不会自动建图或外发内容。
  环形关系图 + 实体 / 关系清单 + 名称搜索 + 一度邻居查询；
  已有图谱可一键增量重建或清空
- **自动生成知识摘要**：导入后由后台任务自动生成单文档摘要并缓存；
  一键生成「知识库总览摘要」，跨文档归纳主题、核心结论与知识空白。
  摘要结果落库，重复生成才重新调模型
- **知识库统计分析**：在原「文档 / 切片 / 提问 / 费用」之上增加版本快照数、
  摘要覆盖率、图谱实体 / 关系数、标签与模态分布、体积最大的文档等维度

**企业集成（八项）**

统一入口：左栏「企业集成」，八个标签页。原则是**入站走各平台签名校验、出站走标准导入**——
集成只做搬运，去重、版本快照、缓存失效、摘要排队与手动上传完全一致。

- **企业微信 / 钉钉 / 飞书**：员工在 IM 里直接问知识库。回调先验签（企微 `msg_signature`、
  飞书 `X-Lark-Signature`、钉钉 `timestamp+sign`）再解密，解析成统一事件后回答，
  用群机器人把答案推回去；事件按 id 去重（平台重试不会重复回答），支持 `/help`、`/search`、`/ask`
- **邮件知识接入**：IMAP 拉未读邮件，正文单独成一篇 Markdown（保留主题/发件人/时间），
  附件按白名单扩展名入库，入库成功才打 `\Seen`，失败留着重试
- **数据库实时接入**：只读 SQL 增量拉取，一行一篇文档。SQL 只允许 `SELECT`/`WITH`，
  SQLite 强制 `mode=ro` 打开；用 `{watermark}` + `{limit}` 占位符做水位增量，不重复灌库
- **第三方业务系统**：GET 一个返回 JSON 列表的接口，按 `json_path` 取值、按 `key_field`
  命名（同一对象更新会覆盖而非新增），`body_fields` 决定哪些字段进正文
- **企业内部系统集成**：文档入库 / 问答完成时 POST 事件到内部系统，带
  `X-MyRAG-Signature`（HMAC-SHA256），对方可验签防伪造；不配 URL 就什么都不发
- **MCP 服务接入**：本平台可当 MCP server（`python -m src.integrations.mcp_server`），
  向 Claude Desktop / Cursor 暴露 `search_knowledge`、`ask_knowledge`、`list_documents`、
  `knowledge_health` 四个工具；同时沿用原有 stdio 客户端接入外部 MCP 工具

**智能知识运营（七项）**

统一入口：左栏「智能运营」，七个标签页对应七项能力。全部基于已有事实判断，
默认零 token，每条结论都带证据（文档名、数值、原文句子、关联反馈）。

- **自动发现知识缺口**：把「用户问过什么」和「库里写了什么」对账 —— 问句术语
  覆盖率低、检索 0 命中、点按「答非所问/答案错误」都会成为缺口；同类问法自动聚类，
  并给出「库里从未出现过的表述」，直接说明该补哪份文档
- **知识冲突检测**：抽「属性 = 数值 + 单位」断言（整机保修 3 年 / 报销 30 天），
  按属性归并后比对，同一属性出现两个以上数值即报冲突，跨文档与单文档内部矛盾都算；
  只摆双方原文，不替你判断哪个数值对
- **过期知识识别**：正文「有效期至 X」已过、导入超过阈值天数、标题年份早于当前年度、
  含「暂行/试行/征求意见稿」、用户反馈「内容过时」五个信号加权打分，输出复核清单
- **知识自动更新**：把新版本文件丢进 `data/kb/<id>/inbox/`，一次同步即走标准导入
  （去重、版本快照、缓存失效、摘要排队与手动上传完全一致），成功后移入 `.done/`；
  目录可对接共享盘或定时任务，实现无人值守更新
- **重复知识清理**：文档级用正文 3-gram 相似度，并额外看「包含度」——
  改个模板、加一节附则的同一份文件 Jaccard 偏低但包含度接近 100%，只看前者会漏；
  片段级抓完全重复与近似重复；删除前必须勾选确认，走标准删除（版本、摘要一并清理）
- **知识质量评分**：完整性 / 结构 / 可检索性 / 新鲜度 / 丰富度 / 可信度六维加权，
  给 0~100 分与 A~D 等级，并指出短板与改法（补标签、换切片策略、核对时效…）
- **用户反馈驱动优化**：差评按原因分流 —— 「内容过时」进过期清单、「答非所问」进缺口、
  「附了正确答案」直接整理成《问答补充》放进投放目录；同时按文档聚合口碑

**AI 能力（五项增强）**

统一入口：左栏「AI 能力中心」，五个标签页对应五项能力。

- **Agent 智能体**：模型自主决定调用工具，多轮「调用 → 观察 → 再判断」，
  工具调用轨迹实时可见（一行一工具，标出参数、耗时、成败）；
  端点不支持函数调用时自动退回普通问答；CLI `--agent` / HTTP `/agent` 同样可用
- **可视化工作流**：把「提示词 / 技能」步骤编排成链路，支持模板变量与
  contains / nonempty 等条件分支；执行时渲染成**节点流程图**，按状态实时着色
  （执行中 / 完成 / 跳过 / 失败），编排与管理在「AI 能力中心 → 工作流」看图
- **多工具调用**：同一轮里的多个工具**并行执行**（只读与联网工具），结果与输入
  同序；只读 / 联网工具失败自动重试，写文件、发邮件这类有副作用的工具不重试；
  失败与重试次数直接标在轨迹里。线程池里显式传递用户上下文，多租户隔离不被绕过
- **多模型管理**：在全局档案之上支持**按任务选模型**（问答 / Agent / 技能 /
  工作流 / 记忆抽取 / 追问改写各自指定）；一键并发体检所有档案；
  同问题双模型 A/B 对比（并排看答案与延迟）。切换下一次提问即生效
- **对话历史与长期记忆**：会话支持搜索、收藏与 Markdown / JSON 导出；
  新增**跨会话长期记忆**，自动从对话里抽取身份、偏好与约定（后台任务，不阻塞回答），
  也可手动增删固定；相关记忆按用户注入到问答 / Agent 提示词，
  命中记忆时不走问答缓存（避免跨用户串答案），`user_id` 是硬隔离边界

**产品化（五项增强）**

统一入口：左栏「系统管理」，五个标签页对应五项能力（管理类操作需管理员）。

- **多用户与角色权限**：在用户/会话/知识库 ACL 之上补**功能级 RBAC**——
  14 个能力点（问答、上传、Agent、知识管理、管理用户、查看日志…）按角色授权，
  每个角色的能力可在界面改并恢复默认；数据权限（看哪些库）仍在「管理后台 → 知识库权限」。
  管理员恒有全部能力，未知角色/能力一律拒绝（fail closed）
- **API Key 管理**：在原有的创建/吊销/scope/限流之上补**过期日期、原地轮转**（旧 Key 立即失效）、
  续期与**按 Key 调用明细**（端点/状态码分布）。明文只在创建与轮转时返回一次，落盘只存哈希
- **API 调用统计**：每个 HTTP 请求在统一响应出口落一条流水（含 401/403/429/404/500），
  与 `llm_calls.jsonl`（只记模型调用）是两个维度。按端点 / 用户 / Key / 状态码聚合，
  P50 / P95 延迟与错误率、按小时趋势；端点做模板归一化（`/documents/{id}`）避免撑爆表
- **用户使用量统计**：按用户聚合 API 请求 / Token / 费用 / LLM 调用数，支持今天/周/月/季度/全部；
  可设请求数 / Token / 费用三类配额，`QUOTA_ENFORCE=true` 时对消耗型接口硬拦截，
  关闭时超额只告警（软限制）；管理员不受配额约束，读状态类接口永不拦截
- **系统日志与监控**：在线查看 `app/error/query/llm` 四类运行日志（含轮转历史），
  按级别与关键字筛选、跨文件搜索；日志写入与查看解耦（`logging_setup` 写 / `log_viewer` 读）

**企业级（多租户）**

- 用户系统：注册 / 登录 / 退出，pbkdf2 加盐哈希存储密码，会话 token 可保持登录
- 三种角色：管理员（全部库 + 用户/Key/日志管理）、普通用户、访客（只读公开库）
- **知识库权限隔离**：每个库有 owner、成员表与可见性；检索层、存储层、Agent 工具、
  HTTP 接口四条路径全部强制校验，A 公司用户拿不到 B 公司文档（见 `tests/test_isolation.py`）
- API Key：给外部应用发凭据，哈希落盘、可限定知识库范围与限流值、可吊销
- 限流：令牌桶，按 Key / 用户 / IP 三层计数，超限返回 429 + Retry-After
- 操作日志：登录、上传、删除、提问、插件调用、授权变更全记一笔（JSONL 轮转）
- 问答缓存：同库同问同参数直接复用答案，知识库变更自动失效
- 异步任务：大文件批量导入、重建索引进后台队列，带进度与失败原因
- 多模型配置：DeepSeek / 任意 OpenAI 兼容端点 / 本地 Ollama，界面切换即时生效
- 管理后台：账号菜单 → 管理后台，八个标签页管理上述全部能力
- 个人模式：`AUTH_ENABLED=false` 关闭登录，回到单机工具形态

**测试、监控与部署**

- RAG 自动评估：检索侧 Recall@K / MRR / NDCG，答案侧关键词覆盖、引用准确率、相似度，可选 LLM 判分
- 评估集冷启动：让模型读文档自动出草稿题（真值取片段所在文件），人工补参考答案即可跑
- LLM 监控：每次调用记录延迟、首字延迟、Token 与费用，流式也拿真实 usage，拿不到才估算并标注
- 结构化日志：app / error / query / llm 四个文件分别轮转，未捕获异常（含线程）全部落盘
- PostgreSQL：用户、会话、Key、知识库、任务、评估批次统一入库，JSON 时代数据自动迁移
- Redis：问答缓存与任务队列可切到 Redis，连不上自动回落本地实现
- 向量后端抽象：Chroma 当前实现，`VectorBackend` 接口为 pgvector 迁移预留，可整库导出片段
- Docker 一键启动：`docker compose up -d` 拉起界面 + 接口 + worker + PostgreSQL + Redis
- 独立 worker 容器：解析大文件不跟界面抢 CPU，可横向扩容；任务领取用原子更新防重复执行

**基础能力**
- 桌面窗口模式：一条命令弹出独立应用窗口，不经过浏览器
- 命令行交互问答，不需要任何图形界面
- 上传 PDF、TXT、Markdown、DOCX、Excel（.xlsx / .xlsm / .xls）、CSV，以及 PNG / JPG / WEBP / BMP / TIFF 图片
- 表格文件解析：每个工作表当一节，首行当表头，统一转成 Markdown 表格；
  CSV 自动识别编码（UTF-8 / GBK）与分隔符（逗号 / 分号 / Tab / 竖线），
  日期去掉 `00:00:00`、`4599.0` 规整成 `4599`，空行不进索引
- 大表不被切碎：超过切片长度时按行切并**每块重复表头**（五种策略一致），
  单表最多索引前 2000 行并在末尾说明截断
- PDF 表格提取：`pymupdf` 识别表格线后还原成 Markdown，表格区域文字不再重复进正文
- 文档结构识别：PDF 按字号推断标题层级、DOCX 读 `Heading N`、Markdown 读 `#`，块上带 `section_path`（如「2 产品规格 > 2.1 参数」）
- 本地 OCR（rapidocr）带版面还原：按坐标把被切碎的同一行拼回整句，列对齐的多行还原成表格
- 图片内容理解：配了视觉模型后，图表 / 截图 / 产品照额外生成一段中文描述进索引（失败自动降级，不影响 OCR）
- 多知识库：每个库独立的上传目录、登记表与向量集合，可新建 / 重命名 / 删除 / 切换
- 元数据筛选：按文件类型、导入日期限定检索范围，列表与检索同步生效
- 文档去重：内容哈希一致直接跳过，不重复向量化
- 增量更新：同名文件改动只替换该文档；重建索引默认只处理过期文档
- 五种切片策略：段落优先 / 按标题层级 / 按句子聚合 / 固定窗口 / 表格独立成块，
  界面「检索与索引」可切，策略进索引指纹，切换后提示重建
- 本地中文 Embedding（bge-small-zh-v1.5），无需上传文档到第三方
- ChromaDB 持久化向量存储，索引带指纹版本
- 混合检索：向量召回 + BM25 关键词召回，RRF 融合
- CrossEncoder 重排，专治型号 / 编号 / 命令这类字面匹配
- 多知识库联合检索：左栏开「联合检索」勾选多个库，各库分别走向量 + BM25，RRF 统一排名，引用标注来自哪个库（接口传 `kb_ids` 同样生效）
- 追问改写：用模型把「那入职不到一年呢」改成完整问句再检索，失败自动回退规则拼接
- 相似度阈值过滤，资料不足时直接拒答，不让模型硬编
- 多轮对话：追问会自动带上上一轮问题
- 流式输出，边生成边显示
- 回答用 [1][2] 标注出处，参考资料可展开查看原文片段、页码、相似度
- 支持按单份文档提问（知识库里有多份文档时出现范围选择）
- 支持删除文档、一键重建索引、清理孤立片段
- 界面内实时调整召回片段数与相关度阈值，改完下一问立即生效
- 三栏工作台：左侧知识库/类型筛选 + 索引状态 + 设置，中间上传与文件表格，右侧对话
- 左上角头像与名称可自定义（点开下拉面板上传图片、改名），只存在本机 `data/` 下
- AI 头像跟随当前模型：用 DeepSeek 时显示 DeepSeek 的鲸鱼 logo（见 `src/model_brand.py`）
- 提供 HTTP 接口（`api.py`，仅用标准库）：问答、检索、上传、删除、多库管理、重建

**三种对话模式**（右栏顶部切换）：

| 模式 | 行为 |
|---|---|
| 问答 | 原本的 RAG：检索 + 生成 + 引用，一问一答 |
| 技能 | 选一个技能跑固定流程，可控、可复现 |
| Agent | 模型自己决定检索几轮、调用哪些工具，直到任务完成 |

**技能中心（Skill）**

技能是「怎么干这类活」的可复用流程，纯配置，不改系统状态。

- 内置五个：文档总结、文档对比、知识库问答、报告生成、信息抽取
- 每个技能是一个 `skills/<id>/skill.json`：提示词模板 + 检索策略 + 输出格式 + 输入字段
- 三种检索策略：`none`（不检索，纯生成）、`document`（读指定文档，对比类取两份）、`kb`（走完整混合检索 + 重排）
- 模板变量 `{question}` `{context}` `{doc_names}` `{today}` `{kb_name}`，生成时替换
- 用户在界面上改写技能后存到 `data/agent/skills/<id>.json`，**不覆盖内置文件**，升级不丢定制；可一键还原
- 新增技能只要丢一个 JSON 进目录，不用改 `app.py`

**插件 / 工具（Tool）**

工具是「能执行的动作」，模型按任务自行决定调不调、调哪个。统一走一个注册中心：

- 内置 16 个工具，按类分七组：

| 组 | 工具 |
|---|---|
| 知识库 | `kb_search`、`kb_list_documents`、`kb_read_document` |
| 文档产出 | `excel_write`、`docx_write`、`pdf_write` |
| 网页 | `web_search`、`web_fetch`（可顺手入库） |
| 数据 | `python_exec`、`sql_query`、`sql_schema` |
| 通知 | `email_send`、`webhook_send`（企业微信 / 钉钉） |
| MCP | `mcp_list_tools`、`mcp_call`（stdio + JSON-RPC） |
| 技能 | `run_skill`（把技能暴露给模型调用） |

- 工具用装饰器自注册，带 JSON Schema 参数定义，调用前统一校验类型与必填项
- 参数错误、超时、权限不足都返回结构化错误给模型，不会把对话炸掉
- 生成的 Excel / Word / PDF 落到 `data/exports/`，界面上直接给下载按钮
- 支持外部 MCP Server：在 `data/agent/mcp.json` 里配 `command` / `args`，工具会自动出现在列表里

**权限与审计（这块是硬要求）**

- 风险五级：`read < write < external < execute < danger`
- 默认只放开 `read` / `write`；`external`（发邮件、调 webhook、搜索）、`execute`（Python、SQL）、`danger` 默认关闭
- `execute` / `danger` 除了启用，还要额外勾选「我了解风险」才会真正执行
- `python_exec` 还有第二道闸：`.env` 里 `PYTHON_EXEC_ENABLED=false` 时无论界面怎么勾都不跑
- SQL 强制只读：连接串走 `mode=ro`，语句只允许 `SELECT` / `WITH`，写关键字直接拦
- Webhook 限制域名白名单（`qyapi.weixin.qq.com` / `oapi.dingtalk.com`），并校验返回 `errcode: 0`
- 每次工具调用写一行审计日志（JSONL，2MB 自动轮转），含工具名、参数摘要、耗时、成败

## 2. 环境要求

建议 Python 3.10 ~ 3.12。首次运行会下载嵌入模型（约 100MB），需要网络。

桌面窗口模式依赖系统自带的 **WebView2 运行时**（Windows 10/11 默认已装，
精简版系统或 Windows Server 可能需要单独安装）。没有它时会自动降级为
Edge 应用模式窗口，仍不会有地址栏和标签页。

## 3. 安装

```bash
python -m venv .venv
```

Windows PowerShell：
```powershell
.venv\Scripts\Activate.ps1
```

macOS / Linux：
```bash
source .venv/bin/activate
```

安装依赖：
```bash
pip install -r requirements.txt
```

## 4. 配置

复制 `.env.example` 为 `.env`，填入自己的 `LLM_API_KEY`：

```powershell
Copy-Item .env.example .env
```

```bash
cp .env.example .env
```

关键参数：

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `LLM_MODEL` | `deepseek-flash` | 生成模型 |
| `EMBEDDING_MODEL` | `BAAI/bge-small-zh-v1.5` | 中文嵌入模型，窗口 512 token |
| `CHUNK_SIZE` | `360` | 切片长度（字），需小于模型窗口 |
| `CHUNK_OVERLAP` | `60` | 相邻片段重叠字数 |
| `TOP_K` | `4` | 最终送入模型的片段数 |
| `MIN_SIMILARITY` | `0.30` | 向量相似度下限（未启用重排时生效） |
| `HYBRID_CANDIDATES` | `12` | 向量 / BM25 各自召回的候选数 |
| `USE_RERANKER` | `true` | 是否启用 CrossEncoder 重排 |
| `RERANK_MODEL` | `models/bge-reranker-base` | 重排模型，可填 HuggingFace 名称 |
| `MIN_RERANK_SCORE` | `0.15` | 重排分数下限，需按文档重新校准 |
| `HISTORY_TURNS` | `3` | 送入模型的历史对话轮数 |
| `ENABLE_QUERY_REWRITE` | `true` | 追问时是否用模型改写成完整问句 |
| `OCR_ENABLED` | `true` | 是否对图片 / 扫描版 PDF 做本地 OCR |
| `OCR_DPI` | `200` | 扫描件渲染分辨率，越高越清晰也越慢 |
| `OCR_MIN_SCORE` | `0.50` | OCR 文字置信度下限，低于该值丢弃 |
| `OCR_LAYOUT` | `true` | OCR 后按坐标还原版面（行合并、表格还原） |
| `PDF_TABLE_ENABLED` | `true` | 是否把 PDF 表格提取成 Markdown |
| `PDF_FIGURE_OCR` | `true` | 文字层稀疏的页面整页走 OCR（扫描件 / 图表页） |
| `CHUNK_STRATEGY` | `paragraph` | 切片策略，界面切换会写入数据库并优先生效 |
| `VISION_ENABLED` | `false` | 是否启用图片内容理解（需要多模态模型） |
| `VISION_MODEL` | 空 | 视觉模型名，如 `qwen-vl-max`、`gpt-4o-mini` |
| `VISION_BASE_URL` | 同 `LLM_BASE_URL` | 视觉接口地址，OpenAI 兼容即可 |
| `VISION_API_KEY` | 同 `LLM_API_KEY` | 视觉接口 Key |
| `VISION_MAX_IMAGES` | `8` | 单份文档最多描述几张图（控 token 成本） |
| `MAX_UPLOAD_MB` | `20` | 单文件大小上限 |
| `HF_ENDPOINT` | 空 | 国内可设 `https://hf-mirror.com` 加速下载 |

Agent / 插件相关（都可以留空，留空则该工具调用时直接报「未配置」）：

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `AGENT_ENABLED` | `true` | 是否显示 Agent 模式 |
| `AGENT_MAX_STEPS` | `6` | 最多几轮「模型思考 → 调工具」，用满后强制收口 |
| `AGENT_TOOL_TIMEOUT` | `60` | 单个工具执行超时（秒） |
| `TAVILY_API_KEY` | 空 | 网页搜索首选，免费额度够用 |
| `SERPER_API_KEY` | 空 | 网页搜索备选（Google 结果） |
| `WEB_SEARCH_TIMEOUT` | `15` | 搜索超时（秒） |
| `WEB_FETCH_MAX_CHARS` | `6000` | 抓取网页后截断的正文长度 |
| `PYTHON_EXEC_ENABLED` | `false` | Python 执行总开关，**关着时界面怎么勾都不跑** |
| `PYTHON_EXEC_TIMEOUT` | `10` | Python 执行超时（秒） |
| `SQL_DATABASE_URL` | 空 | 只读库连接串，如 `sqlite:///D:/db/app.db`、`mysql://user:pw@host/db` |
| `SMTP_HOST` / `SMTP_PORT` | 空 / `465` | 邮件服务器，465 走 SSL，587 走 STARTTLS |
| `SMTP_USER` / `SMTP_PASSWORD` | 空 | 发件账号与授权码（不是登录密码） |
| `SMTP_FROM` | 空 | 发件人显示地址，留空取 `SMTP_USER` |
| `WECOM_WEBHOOK` | 空 | 企业微信群机器人地址 |
| `DINGTALK_WEBHOOK` | 空 | 钉钉群机器人地址 |

> 网页搜索没有配 Key 时会退回 DuckDuckGo 的 HTML 页面解析，能用但结果质量一般、也更容易被限流。
> 需要 MySQL / PostgreSQL 的话额外装 `pymysql` / `psycopg2-binary`，只装标准库时只有 SQLite 可用。

企业级（账号 / 缓存 / 任务 / 限流）：

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `AUTH_ENABLED` | `true` | 关掉后不登录，本机即管理员（单机模式） |
| `ADMIN_USERNAME` / `ADMIN_PASSWORD` | `admin` / 随机 | 首次启动的管理员；不填密码则写入 `data/auth/initial_admin.txt` |
| `SESSION_DAYS` | `7` | 登录态有效期 |
| `PASSWORD_ROUNDS` | `200000` | pbkdf2 迭代次数 |
| `API_TOKEN` | 空 | 兼容旧共享密钥：设置后等同管理员凭据 |
| `RATE_LIMIT_ENABLED` | `true` | 接口限流（Key / 用户 / IP 三层） |
| `RATE_LIMIT_RPM` / `RATE_LIMIT_BURST` | `60` / `15` | 每分钟请求数 / 突发容量 |
| `LOGIN_MAX_FAILS` / `LOGIN_LOCK_MINUTES` | `5` / `10` | 登录防爆破：连续失败 N 次锁定 M 分钟 |
| `PRELOAD_EMBEDDING` / `PRELOAD_RERANKER` | `true` / `false` | 登录后预热线程是否加载嵌入 / 重排模型 |
| `CACHE_ENABLED` / `CACHE_TTL` | `true` / `3600` | 问答缓存开关与有效期（秒） |
| `CACHE_MAX_ENTRIES` | `2000` | 缓存条目上限 |
| `JOBS_ENABLED` / `JOBS_WORKERS` | `true` / `1` | 后台任务开关与 worker 数 |
| `AUTO_SUMMARY_ENABLED` | `true` | 导入后自动生成文档摘要（走后台任务，失败不影响导入） |
| `AUTO_GRAPH_ENABLED` | `false` | 兼容旧配置，现已不再随上传自动建图；图谱必须主动构建/导入 |
| `GRAPH_REMOTE_EXTRACTION_ALLOWED` | `false` | 总开关：允许显式 `allow_remote=true` 把文档内容发给模型抽取；默认关闭 |
| `SUMMARY_MAX_CHUNKS` / `GRAPH_MAX_DOCS` | `30` / `50` | 单次摘要送模型的最多片段数 / 图谱单次最多处理文档数 |
| `VERSION_KEEP` | `20` | 每份逻辑文档保留的历史版本数，`0` 表示不限制 |
| `MEMORY_ENABLED` / `MEMORY_AUTO_EXTRACT` | `true` / `true` | 长期记忆：是否注入提示词 / 是否后台自动抽取 |
| `MEMORY_TOP_K` / `MEMORY_MODEL_PROFILE` | `5` / 空 | 每次注入最多几条记忆 / 抽取用的模型档案（空=跟随任务路由） |
| `AGENT_PARALLEL_TOOLS` / `AGENT_TOOL_RETRIES` | `true` / `1` | 同一轮多工具并行 / 只读联网工具失败重试次数 |
| `API_USAGE_ENABLED` / `API_USAGE_KEEP_DAYS` | `true` / `30` | 每个 HTTP 请求落一条流水 / 流水保留天数（`0` 不清） |
| `API_USAGE_SKIP_PATHS` | `/health` | 不计入调用统计的路径（逗号分隔） |
| `QUOTA_ENFORCE` | `false` | 用户配额是否硬拦截；关闭时超额只告警不拦截 |
| `RBAC_ENABLED` | `true` | 功能级角色权限；关闭后退化为「仅管理员可进管理模块」 |
| `LOG_VIEW_MAX_LINES` | `500` | 系统日志查看单次最多读多少行 |
| `MYRAG_DATA_DIR` | 空 | 把整个数据目录指到别处（测试 / 多实例部署） |

部署与观测（详见第 7 章）：

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `DATABASE_URL` | 空 | 留空用 SQLite（`data/platform.db`）；生产填 `postgresql://...` |
| `REDIS_URL` | 空 | 留空用 SQLite 缓存 + 进程内队列；多副本必须配 |
| `REDIS_PREFIX` | `myrag` | Redis 键前缀，多套环境共用一个 Redis 时用来隔离 |
| `VECTOR_BACKEND` | `chroma` | 目前只实现 `chroma`；`pgvector` 是预留接口 |
| `TELEMETRY_ENABLED` | `true` | 是否记录模型调用流水 |
| `MODEL_PRICING` | 空 | 覆盖价格表：`model=输入,输出;...`（元/百万 token） |
| `LOG_LEVEL` / `LOG_MAX_BYTES` / `LOG_BACKUPS` | `INFO` / 5MB / 3 | 日志级别与轮转 |
| `EVAL_LLM_JUDGE` | `false` | 评估时是否默认启用 LLM 判分（花 token） |

> `.env` 必须在 `.gitignore` 里，API Key 不要提交、不要外发。

## 5. 启动

三种入口，共用同一套 `src/` 逻辑和同一个知识库，用哪个都行。

### 桌面窗口（推荐）

```bash
python app_window.py
```

Windows 下也可以直接双击 `run-window.bat`。

它会在后台拉起 Streamlit 服务（**不打开浏览器**），等端口就绪、并且**页面已经渲染出来**
之后才把窗口显示出来——所以不会先看到一个白屏窗口（首次约 4 秒，之后更快）。
窗口没有地址栏、没有标签页，也没有 Streamlit 自带的 Deploy 按钮和「⋮」菜单。
关闭窗口时后台服务一起退出。

再次启动会自动复用已在运行的实例，不会重复占端口。

界面相关的默认配置在 `.streamlit/config.toml`：主题色、隐藏调试入口、
单文件上传上限（20MB）、关闭文件监听。

> 如果 `python` 指向的不是项目虚拟环境（比如系统自带的 Python），脚本会自动
> 切换到 `.venv` 重新启动，不需要先激活环境。切换不了时会打印具体的修复命令。

### 命令行（不开窗口）

```bash
python cli.py                       # 进入交互模式
python cli.py -q "屏幕尺寸是多少"     # 问一句就退出
python cli.py --upload a.pdf b.docx  # 导入文档
python cli.py --list                 # 查看当前知识库
python cli.py --rebuild              # 只更新索引过期的文档
python cli.py --rebuild-all          # 重建全部索引
python cli.py --delete 2             # 删除第 2 份文档
python cli.py --kbs                  # 列出全部知识库
python cli.py --new-kb 产品手册       # 新建并切换
python cli.py --use-kb 产品手册       # 切换知识库
python cli.py --skills               # 列出技能
python cli.py --skill doc_summary -q "3 号文档"   # 直接跑技能
python cli.py --tools                # 看工具与权限状态
python cli.py --workflows            # 列出工作流
python cli.py --models               # 看模型档案与任务路由
python cli.py --memories             # 看当前用户的长期记忆
python cli.py --usage                # 看按用户的使用量与配额告警
python cli.py --api-stats            # 看 HTTP API 调用统计（端点/延迟/错误率）
python cli.py --logs                 # 看系统运行日志（app.log）
python cli.py --roles                # 看角色与功能权限映射
python cli.py --agent                # 以 Agent 模式启动交互（可调工具）
```

Windows 下也可以直接双击 `run-cli.bat`。

交互模式内支持 `/kb`、`/upload`、`/list`、`/del`、`/rebuild`、`/clear`、`/skills`、`/skill`、`/tools`、`/agent`、`/help`、`/quit`，
直接输入问题即可提问，追问会先改写成完整问句再检索。

### 网页

```bash
streamlit run app.py
```

### HTTP 接口

```bash
python api.py                 # 默认 127.0.0.1:8600
```

Windows 下也可以双击 `run-api.bat`。默认只监听本机；要从别的机器访问用
`--host 0.0.0.0`，并建议在 `.env` 里设置 `API_TOKEN`，之后请求需带
`Authorization: Bearer <token>`。

### 评估与部署

```bash
python eval.py init                       # 生成评估集模板
python eval.py bootstrap --kb default      # 让模型从文档出草稿题
python eval.py run --mode both --top-k 4   # 跑一批
python eval.py runs                        # 历史批次

docker compose up -d --build               # 界面 + 接口 + worker + PG + Redis
```

> 完整接口清单（151 条路由 + 3 个免鉴权公开入口 = 160 个操作）见 `GET /openapi.json`，由 `src/http_api/routing.py` 路由表实时生成（OpenAPI 3.0.3），不会和实现漂移；离线导出：`python scripts/export_openapi.py`（默认写 `docs/openapi.json`）。下表是常用接口摘录。

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/health` | 服务状态、当前知识库、文档数、片段数、模型名 |
| GET | `/documents` | 当前知识库的文档列表 |
| POST | `/query` | 检索 + 生成答案，返回 `answer` 与 `sources` |
| POST | `/search` | 只做检索，不调用大模型 |
| POST | `/upload` | 上传并建索引（multipart，或裸字节 + `X-Filename`） |
| DELETE | `/documents/<id>` | 删除文档与向量 |
| GET | `/knowledge_bases` | 知识库列表与当前库 |
| POST | `/knowledge_bases` | 新建库，`{"name": "产品手册"}` |
| POST | `/knowledge_bases/<id>/activate` | 切换当前库 |
| DELETE | `/knowledge_bases/<id>?confirm=1` | 删除库及其全部数据 |
| POST | `/rebuild` | 重建索引，`{"full": false}` 只更新过期文档 |
| GET | `/skills` | 技能列表（含提示词、输入字段、是否启用） |
| POST | `/skills/run` | 跑一个技能，`{"skill":"doc_summary","question":"3 号文档"}` |
| GET | `/tools` | 工具列表与权限状态（风险级别、是否启用、是否需确认） |
| POST | `/agent` | Agent 模式，返回 `answer` + `trace`（每一步调了什么工具）+ `artifacts` |
| GET | `/stats` 、 `/stats/<kb_id>?days=7` | 知识库统计（含版本 / 摘要 / 图谱 / 标签维度） |
| GET | `/documents/<id>/versions` 、 `/versions?doc_key=` | 文档版本列表 |
| POST | `/versions/<id>/restore` 、 `/versions/<id>/delete` | 回滚 / 删除一个历史版本 |
| GET | `/summaries` 、 `/summaries/document/<id>` 、 `/summaries/kb` | 已保存的摘要 |
| POST | `/summaries/document/<id>/generate` 、 `/summaries/kb/generate` | 生成摘要，`{"force": false}` 命中缓存不重复调模型 |
| DELETE | `/summaries/document/<id>` 、 `/summaries/kb/<kb_id>` | 删除摘要 |
| GET | `/graph` | 知识图谱的实体 / 关系 / 统计 |
| POST | `/graph/build` | 本地构建图谱，`{"document_ids": [...]}` 可只处理指定文档；`allow_remote=true` 需显式授权且管理员开启总开关 |
| POST | `/graph/import` | 导入自己的实体关系 JSON，`{"entities": [...], "relations": [...], "replace": true}` |
| DELETE | `/graph` | 清空当前库的图谱 |
| GET | `/permissions` | 当前库的权限概览与自己的权限级别 |
| POST | `/permissions/visibility` 、 `/permissions/members` | 改可见性 / 授权成员（需库管理权限） |
| DELETE | `/permissions/members/<user_id>` | 移除成员授权 |
| GET | `/memories` | 当前用户的长期记忆列表与统计 |
| POST | `/memories` | 新增记忆 `{"content","kind","kb_id"}` |
| POST | `/memories/extract` | 从对话抽记忆 `{"messages":[...]}` |
| DELETE | `/memories/<id>` | 删除一条记忆 |
| GET | `/models/routes` 、 POST `/models/route` | 查看 / 设置任务级模型路由 |
| POST | `/models/check` | 并发体检所有模型档案 |
| GET | `/workflows` 、 POST `/workflows/run` | 工作流列表 / 运行 `{"id","input"}` |
| GET | `/chats` 、 GET `/chats/<id>/export?format=markdown\|json` | 对话历史与导出 |
| DELETE | `/chats/<id>` | 删除一个对话 |
| GET | `/api_usage[?hours=24]` | HTTP 调用统计（管理员；endpoint/status/延迟/趋势） |
| GET | `/system_logs?log=app&level=&q=` | 系统运行日志查看（管理员） |
| GET | `/usage[?period=month]` | 按用户使用量（普通用户仅自己） |
| GET/POST | `/usage/quota` | 查看 / 设置用户配额（POST 需管理员） |
| GET | `/rbac` | 角色-能力映射总览 |
| POST | `/rbac/role` 、 `/rbac/reset` | 设置角色能力 / 恢复默认（管理员） |
| GET | `/api_keys/<id>/usage` | 某 Key 的调用明细 |
| POST | `/api_keys/<id>/rotate` | 轮转 Key（旧值立即失效） |
| POST | `/api_usage/prune` | 清理 N 天前的调用流水（管理员） |

```bash
curl -s http://127.0.0.1:8600/health

curl -s -X POST http://127.0.0.1:8600/query \
     -H "Content-Type: application/json" \
     -d '{"question":"播放器支持什么格式","top_k":4}'

curl -s -F "file=@D:/doc/手册.pdf" http://127.0.0.1:8600/upload

curl -s -X POST http://127.0.0.1:8600/query \
     -H "Content-Type: application/json" \
     -d '{"question":"年假几天","doc_types":["pdf"],"date_from":"2026-01-01"}'
```

`/query` 的请求体还支持 `document_ids`（只问某几份文档）、`min_score`（阈值）、
`history`（`[{"role":"user","content":"..."}]`，用于多轮）、`doc_types`
（`pdf/word/text/image`）与 `date_from` / `date_to`（按导入日期过滤）。
返回里带 `retrieval_query` 与 `rewrite_method`（`none/llm/rule`），方便排查检索是否被改写。

联合检索：请求体加 `kb_ids: ["库1","库2"]`（2 个以上生效），`/query` 与 `/search` 都支持。
响应里的 `knowledge_bases` 回显实际检索范围，`sources` / `hits` 每条带 `kb_id` 标识来源库。
API Key 的 `scopes` 会逐个校验，未授权的库参与联合检索直接返回 403。

```bash
curl -s -X POST http://127.0.0.1:8600/search \
  -H "Authorization: Bearer $MYRAG_KEY" -H "Content-Type: application/json" \
  -d '{"question":"SC-55 保修多久","kb_ids":["<库A>","<库B>"]}'
```

技能与 Agent 的调用示例：

```bash
curl -s http://127.0.0.1:8600/skills
curl -s http://127.0.0.1:8600/tools

curl -s -X POST http://127.0.0.1:8600/skills/run \
     -H "Content-Type: application/json" \
     -d '{"skill":"info_extract","question":"3 号文档，把所有金额和期限抽成表格"}'

curl -s -X POST http://127.0.0.1:8600/agent \
     -H "Content-Type: application/json" \
     -d '{"question":"把人事制度要点整理成 Excel"}'
```

`POST /agent` 的返回里 `trace` 是逐步记录：`{"step":1,"tool":"kb_list_documents","ok":true,"ms":12}`，
`artifacts` 是生成的文件路径（相对于 `data/exports/`）。
Agent 只能调用权限已启用的工具；HTTP 侧默认沿用同一份权限配置，不会因为走接口就放开高危工具。

| POST | `/agent` | Agent 模式，返回 `answer` + `trace`（每一步调了什么工具）+ `artifacts` |
| POST | `/auth/login` | 登录换 token，`{"username","password"}`；token 用 `Authorization: Bearer <token>` |
| POST | `/auth/logout` | 注销当前会话 token |
| GET | `/me` | 当前身份、Key 的 scope、可见知识库列表 |
| GET | `/models` · POST `/models/activate` | 模型档案列表 / 切换当前模型 |
| GET | `/jobs` · POST `/jobs/<id>/cancel` | 后台任务列表与进度 / 取消排队任务 |
| GET | `/metrics?hours=24` | 调用量、延迟、Token、费用 + 缓存/队列/存储状态（管理员） |
| GET | `/eval/datasets` · POST `/eval/run` | 评估集列表 / 跑一批评估 |
| GET | `/eval/runs` · GET `/eval/runs/<id>` | 历史批次 / 单批逐条明细 |
| GET | `/users` · POST `/users` · DELETE `/users/<id>` | 管理员：用户管理 |
| GET | `/api_keys` · POST `/api_keys` · DELETE `/api_keys/<id>` | API Key 管理（普通用户只能管自己的） |
| GET | `/logs` | 管理员：操作日志（可按 `?action=` 过滤） |
| GET | `/cache` | 缓存命中统计 |

带凭据的请求统一走 `Authorization` 头，支持三种身份：

```bash
# 1) 登录换会话 token（适合脚本临时调用）
curl -s -X POST http://127.0.0.1:8600/auth/login \
     -H "Content-Type: application/json" \
     -d '{"username":"admin","password":"***"}'

# 2) API Key（外部应用长期使用，可在界面里创建）
curl -s http://127.0.0.1:8600/documents \
     -H "Authorization: Bearer mrag_k-xxxxxxxx_yyy..."

# 3) 指定知识库（仍受 ACL 约束，越权直接 403）
curl -s http://127.0.0.1:8600/documents -H "X-KB-Id: kb-xxxxxxxx" -H "Authorization: Bearer ..."
```

## 6. 企业级：多租户隔离

这是平台化的核心，单独说明。

**权限模型**：每个知识库有 `owner`（创建者）、`members`（成员表，`read` / `write` 两级）
和 `visibility`（`private` 私有 / `public` 全员可读）。新建的库默认**私有**；
迁移前建的老库没有 owner，按「管理员私有」处理，需要共享时由管理员显式授权。

**为什么界面不显示 ≠ 隔离**：只靠左栏列表过滤，绕过方式太多了——
直接调接口、Agent 工具传别的 kb_id、脚本拿 collection 句柄。
所以判定下沉到一个入口：`vector_store.get_collection(kb_id)` 在拿到集合句柄**之前**
调用 `access.assert_read()`，读操作要 read、写操作还要 write。
所有读写向量的代码都必须过这一道，谁也绕不开。

**四条路径的验证**（`tests/test_isolation.py`，27 项断言）：

1. 界面入口：B 的库列表里没有 A 的库，切不过去
2. 存储层：B 直接要 A 的 collection 句柄 → `PermissionError`
3. 检索层：B 用 Agent 工具 `kb_search` 指定 A 的库 → 工具返回「没有权限」
4. 删除保护：B 删不掉 A 的库

HTTP 侧再加一层（`tests/test_api_platform.py`，34 项断言）：Key 的 scope
取「用户 ACL ∩ Key 范围」，给外包的 Key 只能碰指定的库，哪怕账号本身权限更大。

**一个隐蔽的坑（已修）**：工具在线程池里执行，contextvar 不会跟着过去。
不显式 `copy_context()`，线程里的 `current_user()` 会回落成本机管理员，
隔离在 Agent 路径上就被绕过了。这条在 `registry.call` 里有注释，别删。

**首次启动**：自动创建管理员 `admin`，密码优先取 `.env` 的 `ADMIN_PASSWORD`，
否则随机生成并写入 `data/auth/initial_admin.txt`（登录后请改密码并删除该文件）。
单机自用想跳过登录，把 `.env` 的 `AUTH_ENABLED` 改成 `false` 即可。

## 7. 测试、监控与部署

这一章解决的是「上线之后」的问题：效果有没有退化、钱花在哪、出问题怎么查、怎么一键跑起来。

### 7.1 RAG 自动评估

RAG 的退化是静默的：改一次切片、换一个 embedding、调一下重排阈值，回答依然是通顺的中文，但引用可能已经指向别的文档。没有带标准答案的评估集，只能等用户投诉。

数据集是 JSONL，一行一个问题：

| 字段 | 必填 | 说明 |
|---|---|---|
| `question` | 是 | 用户会怎么问 |
| `relevant_sources` | 检索评估必填 | 应该命中的文件名（用文件名而不是 chunk id，切片参数变了也不会失效） |
| `relevant_chunks` | 否 | 精确到片段 id，用于更严格的评估 |
| `reference_answer` | 否 | 参考答案，算相似度用 |
| `must_contain` | 否 | 答案里必须出现的关键词（数字、型号最有效） |
| `should_refuse` | 否 | `true` 表示这题本来就答不了，应拒答 |
| `relevance_grades` | 否 | 分级相关性 `{文件名或chunk id: 0~3}`；标了就用分级 NDCG，越重要的文档给越高分 |

三条命令跑完整个闭环：

```bash
python eval.py init                                    # 生成模板 + 字段说明
python eval.py bootstrap --kb default --limit 10       # 让模型读文档出草稿题（真值=该片段所在文件）
python eval.py run --dataset data/eval/datasets/demo.jsonl --mode both --top-k 4
python eval.py runs                                    # 历史批次对比
python eval.py show eval-20261117-101500-abcd          # 逐条看命中与引用
python eval.py run --assert recall>=0.8,mrr>=0.7       # 质量门槛：不达标退出码 2（CI/定时用）
python eval.py run --kb <库A>,<库B> --mode retrieval   # 逗号分隔多个库 = 评估联合检索
python eval.py run --judge faithful                    # 加一次 LLM 蕴含判分（忠实度）
python eval.py gate --baseline eval-xxx --max-drop 0.05  # 回归门禁：对比基线，降幅超 5% 退出码 2
```

`--assert` 支持 `recall / mrr / ndcg / hit / contains / citation / cite_support / similarity / grounded / num_consist / faithful / overall` 与 `>= > < <=` 四种比较符，逗号分隔多个条件（嵌套字段用点号，如 `grounded>=0.7`）。上线前先跑一次建基线，之后每次改切片参数、换模型、调阈值都可以用它做回归门槛；`eval.py gate` 更进一步，直接和历史基线批次逐项对比，回退超阈值就退出码 2。`check_config.py` 会显示最近一次评估的综合分。

指标口径（都在 `src/evalkit.py`，纯函数、可单测）：

| 指标 | 定义 | 看什么 |
|---|---|---|
| Recall@K | 前 K 条命中的相关文档数 ÷ 标注的相关文档总数 | 该找到的有没有进来 |
| MRR | 第一个相关结果名次的倒数 | 第一条对不对 |
| NDCG@K | 二元相关性下的折损累计增益 ÷ 理想值；标了 `relevance_grades` 时改用分级收益 `2^grade-1` | 相关结果排得够不够前 |
| Hit@1 | 第一条是否相关 | 最直观的体感指标 |
| 引用准确率 | `[n]` 指向的来源中，真正相关的比例（文件级） | 有没有「引对了话、挂错了源」 |
| 引用句支撑 | 带 `[n]` 的句子与被引片段的字面覆盖率 | 引用是不是贴错标签 |
| 证据支撑度 | 答案每句的字符二元组有多少出现在检索证据里 | 有没有无证据的段落 |
| 数字一致性 | 答案里的数字/型号有多少能在证据里找到 | 参数有没有被悄悄改写（幻觉高发区） |
| 幻觉风险 | groundedness + 数字一致性 + 该拒答未拒答 合成 low/medium/high | 答案整体可不可信 |
| 关键词覆盖 | `must_contain` 命中比例 | 数字/型号有没有丢 |
| 相似度 | 与参考答案的字符二元组 Jaccard | 语义是否跑偏（不花 token） |
| LLM 判分 | 1~5 分归一化（`--judge llm`）/ 忠实度 0~1（`--judge faithful`），可选 | 开放式答案的兜底判断 |

幻觉检测是纯启发式、零 token 成本：按句对齐证据、抽出数字/型号核对、该拒答却作答也计入风险。想更严可以叠加 `--judge faithful`，让模型只评「是否忠于证据」（不评是否有用）。单条也能用 `POST /hallucination/check` 或「生产化中心 → 幻觉检测」现场验。

检索模式走 `min_score=-1`（评估召回上限，不被线上阈值截断）；答案模式走真实阈值，反映用户实际看到的回答。综合分 = 检索 45% + 答案 55%，缺哪一半就按另一半归一。

界面上：管理后台 →「评估」标签，选数据集、模式、Top K，点一下就能跑，结果和历史批次都在同一页。接口：`POST /eval/run`。

### 7.2 LLM 监控

每次调模型都落一条流水到 `data/logs/llm_calls.jsonl`：

```json
{"ts":"2026-11-17 10:05:12","kind":"qa","model":"deepseek-flash",
 "prompt_tokens":326,"completion_tokens":22,"latency_ms":802.0,"ttft_ms":410.2,
 "ok":true,"cost":0.0008,"estimated":false,"kb_id":"default","username":"admin"}
```

要点：

* **TTFT 与总耗时分开记**。流式回答下用户感知的是首字延迟，只看总耗时会把「慢」误判成模型慢。
* **流式也能拿到真实 token**：请求带 `stream_options={"include_usage": true}`；服务端不认这个字段时自动去掉重试，再不认就按字符估算并标 `estimated=true`，不把估算值混进真实计量。
* **费用按模型单价算**，内置常见型号价格表，`MODEL_PRICING="gpt-4o=18,72;qwen-plus=0.8,2"` 可覆盖（单位：元/百万 token）。未收录的模型只统计 token，不猜价格。

统计维度：调用数、失败率、平均/P95 延迟、首字延迟、prompt/completion token、费用，按类型（qa / agent / rewrite / skill / judge / eval_bootstrap）与按模型分组，外加小时级调用量。

入口：管理后台 →「监控」；`GET /metrics?hours=24`（需管理员）。

**链路追踪（trace_id）**。`src/tracing.py` 用 contextvar 给每个请求发一个 8~14 位的链路号：
HTTP 请求在 `do_GET/do_POST/do_DELETE` 入口生成并放进响应头 `X-Request-Id`；
界面上每提一个问题开一条新链路。链路号会出现在 LLM 流水（`trace` 字段）、
操作日志、`query.log` 的检索行里，管理后台「最近调用」表有「链路」列。
用户报障只要给响应头里的那串号，就能把这次请求的检索、模型调用、工具执行全串起来看。
Agent 工具在线程池里执行，但 `registry.call` 用的是 `copy_context()`，链路号不会断。

### 7.3 日志系统

`src/logging_setup.py` 装四个轮转文件（默认 5MB × 3 份）：

| 文件 | 内容 |
|---|---|
| `data/logs/app.log` | 全量运行日志 |
| `data/logs/error.log` | WARNING 及以上，排障先看它 |
| `data/logs/query.log` | 检索链路：改写后的 query、命中数、耗时 |
| `data/logs/llm.log` | 模型调用相关 |

未捕获异常会同时写到 `error.log`，线程里的异常也接住了（worker 线程静默死掉是最难查的一类）。`LOG_LEVEL` / `LOG_MAX_BYTES` / `LOG_BACKUPS` 可调。

和 `src/oplog.py` 的分工：oplog 是「业务操作」（谁上传了什么、谁登录失败），给合规追溯用，能在管理后台按人按库筛；这里是「运行日志」，给排障用。

### 7.4 存储与中间件

**PostgreSQL（业务数据）**。配了 `DATABASE_URL` 就走 PostgreSQL，否则用 `data/platform.db`（SQLite）。同一套 SQL 由 `src/db.py` 屏蔽方言差异（占位符、upsert、布尔），业务代码只调 `query / execute / upsert`：

| 表 | 内容 |
|---|---|
| `users` / `sessions` | 账号、登录态 |
| `api_keys` | Key 哈希、scope、调用次数 |
| `knowledge_bases` | 库、owner、成员、可见性 |
| `settings` | 当前库、当前模型等 KV |
| `jobs` | 后台任务状态与进度 |
| `eval_runs` | 评估批次摘要与逐条明细 |

首次启动会自动把 JSON 时代的数据（`data/auth/*.json`、`knowledge_bases.json`、`kb_state.json`）导入空表，JSON 文件保留不动作为回滚依据，导入标记写在 `settings.legacy_imported`。

**Redis（缓存 + 队列）**。配了 `REDIS_URL` 后：问答缓存换成 Redis 键（原生 TTL、多副本共享），任务队列换成 Redis list（A 容器提交、B 容器消费）。Redis 连不上时静默回落 SQLite + 进程内队列——缓存和队列是加速器，不能因为它们挂了让问答不可用。

任务载荷（上传的文件字节）不进数据库也不进 Redis，写到 `data/jobs/payloads/<job_id>.json`（base64），执行完立刻删；队列里只传 job_id。领取任务用 `UPDATE ... WHERE status='queued'` 原子抢占，避免 Redis 重复投递导致同一任务跑两遍。

**ChromaDB（向量）**。继续用嵌入式 Chroma。`src/vector_store.py` 里 `VectorBackend` 接口只保留 `info()` 供健康检查——读写一律走模块级函数（`add_chunks` / `search_vectors` / `delete_document_vectors` 等），它们天然带显式 `kb_id`；曾经那组无调用的 `ChromaBackend` 转发壳已删除。`VECTOR_BACKEND=pgvector` 会明确报「尚未实现」而不是静默降级，`export_chunks(kb_id)` 可以把片段和向量一起导出，给未来迁移用。

### 7.5 Docker 一键启动

```bash
cp .env.example .env          # 填 LLM_API_KEY
docker compose up -d --build
# 界面 http://localhost:8501   接口 http://localhost:8600/health
```

| 服务 | 作用 |
|---|---|
| `app` | Streamlit 界面 + HTTP 接口（自带一个 worker 兜底） |
| `worker` | 只跑后台任务，吃 CPU 的解析不跟界面抢资源，可 `--scale worker=3` |
| `db` | PostgreSQL 16，存业务数据 |
| `redis` | 缓存 + 任务队列 |

卷：`myrag_data` 存上传文件、向量库、日志（命名卷，删容器不丢；镜像里属主是 10001，命名卷会继承，非 root 才写得进去）、`pgdata` 存业务数据、`redisdata` 存缓存队列、`hf_models` 缓存 embedding 模型（重建镜像不重下）、`./models` 只读挂载重排模型。

> 想直接在宿主机看到 `data/`，把 compose 里的 `myrag_data:/app/data` 换成 `./data:/app/data`，
> 并先执行 `sudo chown -R 10001:10001 ./data`，否则容器里的非 root 用户没权限写。

生产注意：

1. 改 `POSTGRES_PASSWORD`、设 `ADMIN_PASSWORD`，别用默认值（可从 `.env.production.example` 起步）；
2. 界面和接口别直接暴露公网：启用下面的 HTTPS 网关，或自行挂 Nginx 做 TLS；
3. 备份用现成脚本：`./deploy/backup.sh [目录] [保留份数]`，一次导出 PG + data 卷两份；
4. 镜像约 3~4GB（torch + chromadb），Dockerfile 里有注释说明怎么换成 CPU 版 torch。

**HTTPS 网关（Caddy）**

compose 里的 `caddy` 服务默认不启动，交付时打开：

```bash
cp .env.production.example .env      # 填 DOMAIN、数据库与管理员密码
DOMAIN=myrag.example.com docker compose --profile https up -d
```

Caddy 自动申请并续期 Let's Encrypt 证书（DNS 指到本机、放行 80/443 即可）；
`DOMAIN=localhost` 时自动签自签证书，适合内网试用。界面走 `DOMAIN`，
HTTP 接口走 `api.DOMAIN`（`API_DOMAIN` 可覆盖），见 `deploy/Caddyfile`。

**备份与恢复**

```bash
./deploy/backup.sh                    # 默认 ./backups，保留 7 份
./deploy/backup.sh /mnt/nas 30        # 备到 NAS，保留 30 份
```

脚本头部注释里写了恢复步骤（PG 用 psql 导回，data 卷用 tar 解回）。
定时备份：crontab 加一行 `0 3 * * * cd /opt/myrag && ./deploy/backup.sh`。

### 7.6 多副本部署的硬要求

单机跑没问题，但要横向扩容必须同时满足：

* `DATABASE_URL` 指向同一个 PostgreSQL（否则各副本看到的用户/任务不同）；
* `REDIS_URL` 指向同一个 Redis（否则缓存不共享、任务只有提交它的那个副本能跑）；
* `data/kb`、`data/chroma`、`data/jobs/payloads` 必须是共享存储（NFS / 云盘），或者在每台机器上都有同一份文档。

只要这三条里缺一条，就会出现「A 机器上传的文档，B 机器检索不到」这类问题——这也是把业务数据从 JSON 挪进数据库的原因。

### 7.7 自动化测试与 CI

测试是自执行的独立脚本（自建 `check()` 计数、不依赖 pytest），统一入口 `run_tests.py` 用子进程逐个跑并汇总：

```bash
python run_tests.py                 # 全部 28 套（含 HTTP / Golden Dataset / Playwright）
python run_tests.py --quick         # 跳过慢套件（HTTP、Golden Dataset、UI）
python run_tests.py test_documents  # 只跑某套（按文件名匹配）
python run_tests.py --list          # 列出所有套件
python run_tests.py -v              # 显示完整输出
```

每套用临时 `MYRAG_DATA_DIR` + 动态端口隔离，互不干扰；单个失败不影响后续。当前共 **1200+ 项**断言全过。

`.github/workflows/ci.yml` 分三层：`selfcheck` 矩阵（3.10/3.11/3.12）跑配置体检 + 快速套件验多版本兼容；`regression` job 装 Chromium 后跑**全套**，含 Golden Dataset 检索基线、Playwright UI 冒烟、权限/并发/恢复红线；手动触发的 `eval-gate` job 在真实数据集上跑 `eval.py gate` 对比基线批次，指标回退超 `--max-drop` 就退出码 2 阻断。需要在仓库里配 `LLM_API_KEY` secret、`EVAL_DATASET` 与 `EVAL_BASELINE_ID` variables。

### 7.8 高可用：熔断与故障转移

`src/resilience.py` 在模型调用之上加了状态机（默认关闭，`CIRCUIT_BREAKER_ENABLED=true` 开启）：

* **熔断**：某档案连续失败 `CIRCUIT_FAILURE_THRESHOLD`（3）次 → 打开，冷却 `CIRCUIT_RECOVERY_SECONDS`（60s）内快速失败，不放请求到坏端点；冷却结束放一个半开探测，成功则闭合。
* **故障转移**：`rag.answer_question()` 在开关打开时走 `resilience.chat()`，按档案链（显式 `FAILOVER_CHAIN` → `models.profiles()` 顺序，当前选中优先）逐个尝试，跳过熔断中的档案，返回第一个成功结果。
* **状态可视化**：`GET /circuit/status`、CLI `python cli.py --circuit`、界面「生产化中心 → 高可用熔断」都能看每个档案的状态/失败数/冷却剩余，并可手动复位（`POST /circuit/reset`）。

状态落 `data/circuit_state.json`，重启后仍记得坏档案；多副本要挂共享卷，否则各副本状态独立。**这是限制不是 bug**：真正的服务级熔断应在 API 网关做。开关默认关，是因为多模型没配好时贸然熔断只会把「报错」变成「静默换模型」，更难排查。

### 7.9 数据备份与恢复

`src/backup.py` 提供平台无关的统一入口（单机 SQLite 也能用，不像 `deploy/backup.sh` 只管 Docker/PG）：

```bash
python cli.py --backup               # 列出备份
python cli.py --backup create        # 立即备份（整个 DATA_DIR + manifest + sha256）
python cli.py --backup verify:<id>   # 完整性校验
python cli.py --backup restore:<id>  # 恢复演练（dry-run，不写盘）
```

关键设计：

* 备份默认放 `DATA_DIR` **同级**的 `myrag_backups/`（不是里面），否则恢复时清空数据目录会连备份一起删；可由 `BACKUP_DIR` 指到 NAS。
* 每份带 `manifest.json`（文件数/字节/sha256/后端类型），`verify()` 先核 sha256 再查 tar 结构，篡改或截断都能发现（`--backup verify:<id>`）。
* `restore()` 默认先自动存一份 `pre-restore` 快照（`BACKUP_BEFORE_RESTORE=true`），再校验 → 关本地 SQLite 句柄（Windows 必需）→ 解包到临时目录 → 覆盖；支持 `dry_run` 演练。
* 恢复是破坏性操作：界面「生产化中心 → 备份与恢复」要勾选确认，API `POST /backups/<id>/restore` 要传 `confirm=true`（演练只需 `dry_run=true`）。

生产 Docker/PG 部署请继续用 `deploy/backup.sh` 做 PG 一致性快照：本模块的 `create()` 只打数据卷，PG 后端需在 manifest 里标了 `needs_pg_dump` 后另外 `pg_dump`。

### 7.10 高级 RAG 架构

`src/advanced_rag.py` 是检索之上的编排层：底层仍是「向量 + BM25 → RRF → 重排」这一份实现，
八种架构各自只负责一段决策，不复制检索逻辑。

| 架构 | 做什么 | 典型问题 |
|---|---|---|
| Adaptive RAG | 先判问题类型，再选链（事实 / 总览 / 关系 / 对比 / 图文 / 寒暄） | 所有问题 |
| GraphRAG | 从问句认出图谱实体，取一度关系当证据，并按实体来源文档收窄检索 | 「谁向谁汇报」「A 依赖哪些系统」 |
| CRAG | 召回质量分级，不合格就换个问法重检，仍不合格则拒答 | 口语化、术语不一致 |
| Self-RAG | 检索前判断要不要查、检索后评相关性、生成后核支撑度 | 寒暄、低质量召回 |
| Agentic RAG | 检索 → 评估 → 补问句再检索，最多 3 轮 | 「对比 A 和 B」「分别有哪些」 |
| 多模态 RAG | 命中正文时把同页表格 / 图片理解结果一起带进上下文 | 「接口有哪些」而正文只写「见下表」 |
| 父子文档检索 | 用命中的小块定位，送模型的是前后扩过的父窗口 | 条款、长段落被切断 |
| 分层检索 | 先按文档画像粗排选文档，再只在选中文档里召回 | 「总结一下全部制度」 |

用法：

```bash
# 界面：左侧「检索与索引设置 → 检索架构」
# 接口：POST /query 里加 "mode": "graph"（不传用配置默认值）
# 配置：ADVANCED_RAG_MODE=auto
```

关键设计：

* **`basic` 是回归基线**：`mode=basic` 与改造前的 `retrieve()` 逐字节等价，出问题一键退回；`auto` 默认至少查一次库，不会「偷偷不检索」。
* **相关度判据换成余弦**：`bge-reranker` 的输出尺度不稳（实测正确片段只得 0.09、无关片段 0.001），拿重排绝对值卡阈值会误杀好证据。高级模式自己用「余弦 + 问句实词覆盖率」决定保留谁，重排只负责排序。
* **零 token**：分类、改写、质量评估全是规则（字符二元组 + IDF + 覆盖率），`ADVANCED_RAG_LLM=true` 才调模型，且任何失败都静默回落。
* **可解释**：每次检索留 `trace`（每步做了什么、耗时、判定），界面气泡脚注显示检索链，接口原样返回。
* **权限不绕过**：取数仍走 `vector_store.get_collection` 的 ACL 闸门，本模块只认 `kb_id`，不认识用户。
* 阈值可调：`PARENT_WINDOW` / `PARENT_MAX_CHARS` / `HIERARCHICAL_DOCS` / `AGENTIC_MAX_STEPS` / `CRAG_MAX_RETRY`。
* 已知边界：多模态融合靠「同文档同页」定位，纯文本文件（无页码）不生效；Self-RAG 的核验是启发式（数字 + 单位、逐句 bigram 覆盖），不是 NLI 模型。

### 7.11 智能知识运营

`src/knowledge_ops.py` 是知识资产之上的运营层：不新增埋点，只把「登记表 + 片段 +
版本 + 图谱 + 反馈 + 操作日志」这几份已有事实放在一起看。

| 能力 | 判据 | 典型输出 |
|---|---|---|
| 知识缺口 | 术语覆盖率 < 34% / 检索 0 命中 / 答非所问类差评 | 「差旅住宿标准」被问 3 次、覆盖率 0%，建议补文档 |
| 冲突检测 | 同属性出现 ≥2 个不同数值（跨文档或同文档内部） | 整机保修 2 年 vs 3 年，各自附原文 |
| 过期识别 | 有效期已过 / 超期未更新 / 标题年份 / 暂行表述 / 过时反馈 | 加权得分 + 复核清单 |
| 自动更新 | inbox 与登记表的内容哈希比对 | 新增 N、变更 M、一致 K，同步后自动留版本 |
| 重复清理 | 3-gram Jaccard + 包含度（文档）、归一化文本（片段） | 相似度 98%、包含度 100%，确认后删除 |
| 质量评分 | 六维加权（完整性/结构/可检索/新鲜/丰富/可信） | 52.7 分 D 级，短板「丰富度」 |
| 反馈优化 | 差评原因分流 + 问句聚类 + 文档口碑 | 「内容过时」转过期清单，「附答案」转补充文档 |

用法：

```bash
# 界面：左栏「智能运营」（七个标签页）
python cli.py --ops                 # 运营看板（健康度 + 待办清单）
python cli.py --ops gaps            # 知识缺口
python cli.py --ops conflicts       # 数值冲突
python cli.py --ops stale           # 过期 / 待复核
python cli.py --ops dups            # 重复文档
python cli.py --ops quality         # 质量评分
python cli.py --ops feedback        # 反馈洞察
python cli.py --ops draft           # 把「点踩+正确答案」整理成补充文档
python cli.py --ops sync            # 同步投放目录（知识自动更新）

# 接口
GET  /ops                           # 看板
GET  /ops/{gaps|conflicts|stale|duplicates|quality|feedback|inbox}
POST /ops/sync                      # {"dry_run": false}
POST /ops/duplicates/remove         # {"document_id": "...", "dry_run": false}
POST /ops/draft                     # {"dry_run": false}
```

关键设计：

* **先看索引，再看内容**：登记表说有 4 份文档、向量库却 0 个片段时，缺口/冲突/质量全是假象。
  `index_state()` 把这种不一致显式暴露，看板把「重建索引」排到 P1，缺口分析直接短路返回说明。
* **默认零 token**：术语覆盖用字符二元组、冲突用「属性 + 数值 + 单位」、过期用日期正则，
  结果可复现；需要语义裁决的地方交给人。
* **分析只读**：七个能力里只有 `sync_inbox` 与 `remove_duplicate` 写库，且都走标准
  ingest / delete 路径，版本快照、缓存失效、操作日志一个不落；界面删除必须勾选确认。
* **健康度是排序工具**：100 减扣分（索引缺失、冲突、过期、缺口、重复、质量、差评率加权），
  不是精确 KPI —— 它的作用是回答「这周先干什么」。
* **近似重复靠包含度**：只用 Jaccard 会漏掉「同一份文件加了附则」，因为多出来的一节把并集撑大。
* 阈值可调：`KNOWLEDGE_STALE_DAYS`（默认 180）/ `KNOWLEDGE_DUP_THRESHOLD`（0.85）/
  `KNOWLEDGE_DUP_CHUNK_THRESHOLD`（0.92）/ `KNOWLEDGE_OPS_MAX_DOCS`（60）。
* 已知边界：冲突只认「数值 + 单位」，纯文字表述矛盾（「必须审批」vs「无需审批」）识别不到；
  过期判断依赖文档里写明的有效期，没写的只能靠「导入时长」这类软信号。

### 7.12 企业集成

`src/integrations/` 是「把外部世界接到知识库」的一层，按数据流向分三类：

| 类型 | 能力 | 触发方式 |
|---|---|---|
| 消息入口 | 企业微信 / 钉钉 / 飞书 | 平台回调 `POST /webhook/{platform}` |
| 内容入口 | 邮件 / 数据库 / 业务系统 | 界面按钮、`cli.py --integrations sync:<名称>`、定时任务 |
| 双向 | 内部系统（事件推送）、MCP（暴露知识库） | 入库/问答自动推送、MCP 客户端调用 |

用法：

```bash
# 界面：左栏「企业集成」（八个标签页，可保存配置、测试连通、预览与同步）
python cli.py --integrations                  # 八项状态一览
python cli.py --integrations test:feishu      # 发一条测试消息
python cli.py --integrations sync:database    # 立刻跑一次增量同步
python cli.py --integrations mcp              # 生成 MCP 客户端配置片段

# 接口
GET  /integrations                            # 八项状态 + 配置（密钥打码）
POST /integrations/{name}/config              # 保存某一项
POST /integrations/{name}/test                # 连通性测试
POST /integrations/{name}/sync                # {"dry_run": false}
POST /webhook/{wecom|dingtalk|feishu}         # 平台回调（走平台签名，不用 Bearer）
```

关键设计：

* **密钥不落明文展示**：配置可写在 `data/integrations.json`，但更推荐环境变量
  `INTEGRATIONS_<项>_<字段>`（如 `INTEGRATIONS_WECOM_AES_KEY`）。接口与界面只返回打码值，
  且界面把打码值提交回来时**不会**覆盖真实密钥。
* **不手写密码学**：AES 解密按 `cryptography` → `pycryptodome` 探测，都没有时返回 501 +
  `pip install cryptography`，而不是自己实现分组密码（错了不会报错，只会静默解出垃圾）。
* **回发失败不影响回调**：答案已生成就返回 200，否则平台会重推、用户收到重复回答。
* **临时切库 + 加锁**：`ingest._store()` 只对「当前库」生效，而回调跑在服务端，
  当前库可能是别人正在看的库。写入时加锁切换、写完切回，与 `ops.sync_inbox()` 同一套做法。
* **只读是硬约束**：数据库接入的写关键字检查写在代码里，SQLite 再用 `mode=ro` 兜一层。
* **可降级**：`INTEGRATIONS_ENABLED=false` 让所有回调返回 503；`INTEGRATIONS_CHAT_QA=false`
  让机器人只回检索原文、不调模型（零 token）。
* 已知边界：IM 只做「webhook 主动回发」，不做被动 XML 回复（企业微信 5 秒超时会引发重推）；
  钉钉签名算法按 `hmac(token, timestamp)` 实现，应用侧如果只做 token 校验，把
  `verify_mode` 设成 `token`；冲突/过期这类语义判断不在集成层做。

### 7.13 AI 智能决策

`src/decisions/` 把「知识」推进到「判断」，七项能力一一对应模块：

| 能力 | 模块与入口 | 关键机制 |
|---|---|---|
| 多 Agent 协作 | `collab.run_team` | 黑板传产出，同层并行，失败自动补救 |
| 复杂任务自动规划 | `planner.plan` | 目标 → 带依赖 DAG；模型 JSON 规划失败即退回规则 |
| 自动执行工作流 | `collab` 的 workflow 节点 | 目标命中已编排工作流就作为一步真跑 |
| 跨知识库推理 | `crosskb.reason` | 分库取证 → 共识 / 独有 / 口径冲突 |
| 数据分析与报告 | `analytics` | CSV/XLSX 或证据数字，统计全部由代码计算 |
| 自动生成业务建议 | `advisor.advise` | 三路信号 → 带出处、可排序的建议卡 |
| 人机协同审批 | `approval` | 风险分级、自批拦截、一次性凭据、超时收口 |

用法：

```bash
python cli.py --decide                        # 七项能力 + 工单状态
python cli.py --decide plan:分析售后投诉趋势      # 只规划，不执行
python cli.py --decide team:对比两个库的保修期口径  # 多 Agent 协作跑完
python cli.py --decide crosskb:SC-55 保修多久     # 跨库对比
python cli.py --decide analyze:data/exports/sales.csv:销售额
python cli.py --decide advice:降低差评率
python cli.py --decide tickets                # 工单列表
python cli.py --decide approve:ap-xxxxxxxx     # 审批（需管理员）
```

接口：

```text
GET    /decisions                        # 能力目录 + 运行/工单统计
GET    /decisions/runs[?limit=&kind=]     # 运行记录
GET    /decisions/runs/<id>               # 单次运行全量（计划 + 各 Agent 产出）
DELETE /decisions/runs/<id>
POST   /decisions/team                   # {"goal","kb_ids","use_llm","auto_replan"}
POST   /decisions/plan                   # 只规划
GET    /decisions/plan?goal=&mode=&llm=
GET    /decisions/crosskb?q=&kb_ids=a,b&llm=
POST   /decisions/crosskb                # {"question","kb_ids","use_llm"}
POST   /decisions/analyze                # {"rows"|"path"|"evidence","value_column","group_by"}
GET    /decisions/tickets[?status=]
POST   /decisions/tickets                # {"title","detail","risk","kind"}
POST   /decisions/tickets/<id>/decide     # {"decision":"approve|reject|changes","comment"}
GET    /decisions/advice?kb_id=&limit=&llm=
```

界面：左栏「AI 决策」六个标签页 —— 智能协作（目标 → 计划图 → 流式执行）、跨库推理、
分析报告（上传表 → 图表 + 报告 + 存档）、业务建议、审批中心、运行记录。

关键设计：

* **没有模型也要能用**。规划、取证、统计、建议、审批全都有确定性实现；
  模型只负责措辞。`DECISIONS_ENABLED=false` 只影响发起新运行，历史仍可查。
* **限制模型的影响面**。规划只接受白名单角色与任务类型，非法字段一律回落；
  建议润色只按编号回填，编号对不上就丢弃 —— 模型没法往结论里塞没依据的内容。
* **数字不由模型算**。`analytics` 的均值、占比、环比、异常值全部代码计算，
  报告里那句「数字由代码计算」不是装饰，是承诺。
* **重排/相似度不当绝对阈值**（沿用 7.10 的教训）：取证统一走 `evidence.search()`，
  用余弦 ≥0.30 或问句实词覆盖 ≥0.34 判相关，重排只负责排序。
  否则开启重排器时，小知识库上正确片段（重排分 ~0.09）会被 0.15 的默认阈值全部过滤，
  决策链会满屏「0 命中」，看起来像知识库空了。
* **审批不能自证清白**：发起人不能在审批中心批自己的单（`DECISIONS_SELF_APPROVE=false`）；
  低风险（≤write）自动通过，`execute`/`external` 一律进人工队列；批准后发一次性 token，
  核销即失效，重放会被 `consume()` 拦下。管理员可强制放行，但必然留审计。
* **上下文要跟着线程走**：同层任务并行时每个任务 `copy_context()`，
  否则线程里 `current_user` 回落成 system，多租户隔离被绕过（老坑了）。
* 已知边界：规划质量的上下限取决于模型，规则计划只覆盖常见意图；
  分析只做描述性统计（无回归/因果）；跨库共识基于短语重合，不做语义对齐；
  审批是单级流（无会签/代理）。

### 7.14 平台生态

`src/ecosystem/` 把「能力」变成「别人能申请、能计量、能结算的产品」。七项能力对应：

| 能力 | 入口 | 关键机制 |
|---|---|---|
| 插件市场 | `market.install_plugin` | 插件 = 技能 + 工作流 + Agent 模板 + 库模板；幂等安装，卸载只回收市场文件 |
| 技能市场 | `market.install_skill` | 装进既有 `data/agent/skills/`，AI 能力中心与 Agent 立即可用 |
| Agent 模板市场 | `market.install_agent_template` | 工具白名单按实际注册表过滤，产出可直接喂 `run_agent()` 的配置 |
| 知识库模板市场 | `market.create_kb_from_template` | 建真库；Top-K / 过滤条件按库保存，不改全局切片策略 |
| 开放开发者平台 | `developer` | 开发者审核 → 应用 → API Key（复用 `api_keys`）→ Webhook → OpenAPI |
| 多租户 SaaS 服务 | `tenant` | 组织归属叠加在 ACL 上；拉人进组不等于给资料权限 |
| 商业化订阅与计费 | `billing` | 套餐 / 计量 / 逐项可复算的估算账单 / 可选强配额 |

用法：

```bash
python cli.py --ecosystem                        # 七项能力 + 生态概况
python cli.py --ecosystem catalog                # 四类市场目录
python cli.py --ecosystem install:plug_support   # 一键装售后套件
python cli.py --ecosystem kb:kbt_support:售后知识库
python cli.py --ecosystem dev:register:我的团队
python cli.py --ecosystem dev:approve:<dev_id>   # 管理员审核
python cli.py --ecosystem app:create:<dev_id>:我的应用
python cli.py --ecosystem app:key:<client_id>    # 明文 Key 只显示一次
python cli.py --ecosystem tenant:create:演示组织:demo
python cli.py --ecosystem tenant:add:<租户id>:<用户名>
python cli.py --ecosystem tenant:kb:<租户id>:资料库
python cli.py --ecosystem plans
python cli.py --ecosystem plan:<租户id>:pro
python cli.py --ecosystem invoice:<租户id>
python cli.py --ecosystem quota:<租户id>
python cli.py --ecosystem docs                   # 开发者接入文档
```

接口：

```text
GET    /ecosystem                        # 能力目录 + 概况
GET    /ecosystem/market                 # 市场目录 + 已安装项
GET    /ecosystem/plugins|developers|apps|tenants|plans|invoices|docs|events
GET    /ecosystem/tenants/<id>            # 租户详情 + 计量 + 订阅
POST   /ecosystem/plugins/<id>/install|uninstall
POST   /ecosystem/skills/<id>/install     # 同样支持 uninstall
POST   /ecosystem/agents/<id>/install
POST   /ecosystem/kbtemplates/<id>/install|create
POST   /ecosystem/developers              # {"name","email","org"}
POST   /ecosystem/developers/<id>/review  # {"approve":true}
POST   /ecosystem/apps                    # {"developer_id","name","kb_ids","rpm"}
POST   /ecosystem/apps/<id>/key|revoke|suspend|resume|webhook
POST   /ecosystem/tenants                 # {"name","slug"}
POST   /ecosystem/tenants/<id>/members|kb
POST   /ecosystem/subscriptions           # {"tenant_id","plan","months"}
POST   /ecosystem/subscriptions/<id>/quota
POST   /ecosystem/invoices                # {"tenant_id","period","save"}
POST   /ecosystem/invoices/<id>/paid
```

界面：左栏「平台生态」七个标签 —— 插件市场 / 技能市场 / Agent 模板 / 知识库模板 /
开发者平台 / 多租户 / 订阅计费。窗内刷新用 `dialog_rerun()`（fragment 级），
整页 rerun 会把对话框关掉。

关键设计：

* **不另造鉴权体系**。Key 复用 `api_keys.verify`（只存 sha256，明文只回一次），
  归属仍然过用户 ACL ∩ Key scope；应用停用是真吊销 Key，不只改自己的 status。
* **租户是归属，不是旁路**。租户只回答「谁属于哪个组织」；能不能读某个库仍由
  `access` 唯一判定。拉人进组不自动授权，移出成员会收回该租户库上的 grant。
* **SYSTEM 是虚拟管理员，不在 users 表里**。单机模式下租户库与 Key 都要落到
  本地服务账号（`eco_local`）上，否则 owner 会变成建库人本人，移出成员后仍可读。
* **数字由代码算**。账单的席位、知识库、请求、Token 超额逐项按代码计算并渲染成表格，
  模型不参与定价；`ECOSYSTEM_ENFORCE_QUOTA` 默认关，先计量再 enforced。
* **卸载不碰用户数据**。插件只回收带市场标记的技能与工作流；知识库、用户文档、
  模板配置一律保留，界面会显示「保留了哪些」。
* **id 直接拼文件名，所以必须校验**。拒绝 `../` 与斜杠，否则一个 HTTP 参数就能写到
  数据目录外面；所有落盘走临时文件 + `os.replace` 原子替换。
* **审计失败不能拖垮主流程**。安装、审核、签发 Key 都写事件流水，但流水写入异常
  被吞掉；关键动作同时进 `oplog`。

已知边界：不接支付网关，只出估算账单 + 线下标记已付；开发者审核是单级（无会签）；
应用 scope 目前只收窄知识库，不细分到接口级能力；`ECOSYSTEM_ENFORCE_QUOTA=true`
时配额按「租户额度 ÷ 成员数」分摊到每个用户，不是实时共享池。

### 7.15 前沿 RAG 能力中心

`src/frontier/` 不是把已有模块重写一遍，而是在 `advanced_rag` / `kg` / `evalkit` /
`decisions` 的底座上补齐缺口，并统一成五个可解释入口。每项都有确定性实现：
模型只润色措辞，不决定查不查、走哪条边、打多少分。

| 能力 | 入口 | 机制 |
|---|---|---|
| GraphRAG 知识图谱检索 | `graphrag.graph_query` | 并查集社区发现 → 受控多跳 BFS → 带关系与来源文档的路径 → 跨文档结论 |
| Agentic RAG | `agentic.decide` / `execute` | 显式记录「是否检索 / 查哪些库 / 是否重检 / 是否调工具 / 何时停」，再按决策执行 |
| RAG 自动评估 | `evaluation.optimize` | 复用 `evalkit` 的三层指标，补趋势、回归对比、数值诊断与补丁台账 |
| 多模态 RAG | `multimodal.parse` | 文本 / 表格 / 图片 / 图表特征 / 音频元数据 / 视频关键帧，统一成 `blocks` |
| Multi-Agent 协作 | `swarm.debate` / `vote` / `run` | 资料员→分析员→审核员→裁判逐条传消息，观点挂证据编号，加权投票 |

命令行：

```bash
python cli.py --frontier                      # 五项能力状态
python cli.py --frontier caps                 # 多模态依赖是否就绪
python cli.py --frontier graph:保修和时效有什么关系
python cli.py --frontier agentic:SC-55 整机保修几年
python cli.py --frontier eval                 # 跑一轮评估
python cli.py --frontier boot                 # 自动出题（待人工校对）
python cli.py --frontier trend                # 历次评估趋势
python cli.py --frontier diagnose             # 诊断最近一批
python cli.py --frontier media:data/xxx.png   # 解析成检索块
python cli.py --frontier swarm:整机保修是否适用全部机型
python cli.py --frontier vote:保修几年|3年|2年
python cli.py --frontier runs                 # 运行记录
```

HTTP 接口：

```text
GET    /frontier                       # 状态
GET    /frontier/capabilities|roles|trend|patches|media/capabilities
GET    /frontier/runs[?limit&kind]     # 运行记录（逐库过 ACL）
GET    /frontier/runs/<id>
POST   /frontier/graphrag              # {"question","kb_id","hops","limit"}
POST   /frontier/agentic               # {"question","kb_ids","top_k","run_tools"}
POST   /frontier/evaluation|bootstrap|optimize   # {"kb_id","dataset","limit"}
POST   /frontier/diagnose              # {"report":{...}}
POST   /frontier/media                 # {"filename","content_base64"}
POST   /frontier/swarm                 # {"question","kb_ids","mode","candidates"}
POST   /frontier/patch                 # {"suggestion_id","note"}
DELETE /frontier/runs/<id>
```

界面：左栏「前沿 RAG」打开五标签弹窗，可直接在窗内看图推理路径、决策轨迹、
评估趋势与建议、上传文件解析、Agent 消息时间线；窗内刷新走 `dialog_rerun()`，
不会把弹窗关掉。

关键设计：

* **图路径不许回头**：多跳 BFS 限制为简单路径，`A→B→A` 只是同一条边的两次朗读，
  既不是推理，还会把真正跨文档的路径挤出展示位。社区用并查集算，不引入图数据库。
* **决策必须留痕**：`trace` 里五个必答步骤一个都不能少，终止原因枚举为
  `skip / enough / rounds / no_progress / no_kb`，出问题能直接回放当时选了哪个库。
* **取证不看重排绝对分**：`retriever.retrieve` 传 `min_score=-1` 取未过滤候选，
  充分度用余弦与覆盖率判定 —— 老阈值 `0.15` 会把正确片段全部误杀。
* **评估闭环不自动改配置**：诊断只出建议，`apply_suggestion` 写补丁台账且
  `applied=false`。评估受样本影响很大，让系统悄悄改生产参数比不改更危险。
* **多模态降级要明说**：没配视觉模型时图片只返回尺寸与图表特征，没配 ASR 时
  音频只有元数据，视频只有关键帧时间轴 —— 绝不把「没识别」说成「没有内容」。
* **观点必须挂证据编号**：Agent 的每条消息都带 `evidence_ids`，裁判按双方引用的
  证据分数加权裁决，空口观点不计入投票。
* **运行记录按库过 ACL**：历史里含证据原文，API 列出和读取时逐库 `assert_read`。

已知边界：社区发现是连通分量，不做标签传播或层次社区；图表特征只是网格线与颜色
启发式，不等于图表理解；ASR 需显式设置 `FRONTIER_ASR_MODEL` 且自行准备权重；
多智能体是单轮消息传递 + 受控辩论，没有长期记忆或代理投票；评估诊断基于阈值规则，
不替代人工校对题集。

### 7.16 安全与数据隔离治理（第一阶段）

这一节记录一次「先堵漏、再谈功能」的治理：架构评审发现主检索链有 `get_collection`
这道 ACL 闸门，但缓存、MCP、IM 回调、`/stats` 四条旁路能绕过去。六项修复：

| 修复 | 做法 |
|---|---|
| 缓存权限绕过 | `cache.key_for` 加 `user_id` 维度；API 命中缓存前仍 `assert_read`，撤权后立即失效 |
| `/stats` 漏校验 | 当前库路径补 `assert_read`，与 `/stats/<id>` 同一道闸门 |
| MCP 管理员回落 | `--user` 必填且必须是真实账号；客户端传的 `kb_id` 每次取数前过 ACL |
| IM 回调身份 | 发送者按 `user_map` 映射系统账号，未映射 = 访客（只读 public 库），请求头带身份跑完即还原 |
| 全局 `active_kb` | 写入口（ingest/sink/sync_inbox/jobs/后端）改为显式 `kb_id`；API 用请求级 contextvar 绑定库，`finish()` 兜底释放 |
| 备份恢复缓存 | `drop_kb_cache()` 少传参的 TypeError 被吞 → 改 `drop_all_cache()`，连 Chroma 客户端一起释放 |

**为什么缓存既要加键又要校验**：键里的 `user_id` 防「看到别人的答案」，
命中前的 `assert_read` 防「自己被撤权后继续看」。只做前者，撤权后缓存还在 TTL 里
就能一直读；只做后者，同库不同权限的人会共享一份答案。

**为什么 MCP 必须绑定账号**：外部客户端能拉起 MCP 进程，如果没指定账号就回落
SYSTEM（全库管理员），相当于把 ACL 关掉了。验签过的 IM 消息同理 ——
验签只证明消息没被篡改，不证明发送者是谁，所以未映射一律访客。

**为什么用请求级 contextvar 而不是全局切库**：HTTP 是多线程的，同一用户的两个
请求若都 `set_active_kb(A/B)` 写进持久状态，后写覆盖先写，前一个请求中途就串库。
现在「本次请求用哪个库」跟线程/任务走（`kb.bind_request_kb`），持久 `kb_state`
只留给界面切换器。双轨兼容：底层函数不传 `kb_id` 时仍回落到当前库，旧脚本照常跑。

验收：`tests/test_security_isolation.py` 17 项，含撤权后缓存拦截、MCP 越权、IM 访客、
两线程并发写不同库不串、备份恢复清缓存。加入 `run_tests.py` 后全量 18 套。

已知边界：访客只能读 public 库，IM 机器人要问答私有库必须在集成配置里维护
`user_map`；MCP 服务的权限等同其绑定账号，需要单独建最小权限账号，不要用 admin。

### 7.17 文档与向量存储治理（第二阶段）

第一阶段把「当前库」收敛到请求级 contextvar，但底层写入函数仍留着「不传 kb_id
就回落当前库」的口子，表格与文本清洗逻辑也散在五处。这一节把写入契约收紧，
并合并重复实现：

| 治理项 | 做法 |
|---|---|
| Embedding 实例 | 全项目唯一 `get_embedding_model()` 单例，加双重检查锁；并发首次检索只加载一次模型；`reset_embedding_model()` 供恢复/测试 |
| `get_collection` | `kb_id` 改必填，`kb_prefix`/`collection_name` 同步必填 —— 集合归属不允许隐式猜测 |
| 统一写入入口 | `add_chunks`/`delete_document_vectors`/`delete_chunks`/`reset_collection`/`purge_stale_collections` 缺 `kb_id` 直接抛错，不再回落当前库；`ingest` 重建/清理显式透传 |
| 表格处理 | 大表按行切 + 每块重复表头的实现统一到 `text_utils.split_markdown_table`，`chunker` 委托调用 |
| Markdown 表格 | `grid_markdown` 统一转义/列宽补齐/分隔线；`document_loader`、`ocr` 都委托给它 |
| 文本清洗 | `squash_ws`/`md_cell` 统一空白压缩与竖线转义；`structure`、`document_loader`、`decisions/analytics` 共用 |
| 冗余清理 | 删除无调用的 `ChromaBackend.upsert/query/all/delete_document/count` 转发壳，只留 `info()` 健康检查 |

**为什么写入必须显式而读取可以回落**：写入一旦靠「当前库」这种可变状态，后台任务
与用户请求并发时就会串库——这是第一阶段治理踩过的坑。读取的回落是安全的：
它取的是请求级 contextvar（跟线程走），且只是「用户正在看的库」这个默认值。
所以写入函数缺 `kb_id` 一律抛 `ValueError`，读取函数（`search_*`/`all_chunks`/
`count_chunks`）保留回落。

**为什么表格切分要合到一处**：扫描件 OCR 出的表格和文本解析出的表格，最终都是
Markdown，超长时都得按行切并重复表头。两份实现只要有一份漏了竖线转义或表头，
检索结果就会出现「只剩数据行、没有列名」的碎片。合到 `text_utils` 后，
解析期和切片期共用同一套规则。

验收：`tests/test_storage_governance.py` 32 项，覆盖写入缺 kb_id 全拒绝、显式
写入/重建不串库、Embedding 八线程并发只加载一次、表格表头重复与转义、后端转发壳
已清理。加入 `run_tests.py` 后全量 19 套。注意：**改用向量库的代码必须显式传
`kb_id`**——旧的「不传就用当前库」写入方式已被拒绝，这是本阶段的硬性契约变更。

### 7.18 统一检索接口（第三阶段）

RAG、Advanced RAG、Agent、Swarm 各自演化出一套返回形态：单条命中至少 6 种字段
组合（向量 hit / BM25 hit / 图谱 hit / 多模态补充 / Swarm 扁平证据 / sources），
「跳过检索」有 5 种表示（`skipped` 布尔、`stop` 字符串、`plan=["skip"]`、
`hits=[]` 但 `messages` 非空、`message` 文案推断）。下游每接一条链路就写一遍
`if mode == ...`，分数还得猜 `score or similarity` 的顺序——而两处顺序恰好相反，
`score=0` 时会取错字段。

`src/retrieval_result.py` 给出唯一协议：

| 契约 | 定义 |
|---|---|
| `RetrievalResult` | dict 子类，单条命中的统一结构。规范字段 `chunk_id`/`id`、`text`、`metadata`、`kb_id`、`relevance`、`score`、`distance`、`similarity`、`evidence_type`、`scores`；旧字段全保留，迁移非破坏 |
| `score` 语义 | `score` ≡ `relevance`，**越大越相关**，0~1，唯一判分字段；各通道原始分放 `scores.{cosine,rerank,bm25,fusion,graph}`，只用于解释不用于卡阈值 |
| `distance` vs `relevance` | `distance` 是向量库原始余弦距离，**越小越近**，非向量命中为 `None`；它**不是** relevance，不能拿 relevance 的阈值去卡它。`1-distance` 只是相似度的一个近似来源 |
| `status` | 五值枚举 `ok`/`skipped`/`low_confidence`/`no_hit`/`error`，取代 5 种跳过表示；生产者显式给出，消费者用 `infer_status()` 兜底推断 |
| `RetrievalResponse` | dict 子类，整体返回统一外壳；`results` 是规范命中列表，`hits` 是同一列表的兼容别名；链路专有字段（trace/plan/answer）原样保留 |
| `parse_result()` | **唯一结果解析器**：一条入口吃下 RAG / Advanced RAG / Agent / Swarm / 裸命中列表，输出同样的 `RetrievalResponse`；幂等，解析过的对象原样返回 |

关键取舍：

* **不改排序行为**：`retriever.retrieve()` 仍按原阈值与顺序返回，只在出口把命中
  包成 `RetrievalResult`。`basic` 模式与旧 `retrieve()` 逐条一致（回归测试仍断言 id 序列相同）。
* **图分数不冒充余弦**：GraphRAG / 图谱扩展的分数是人为相对值，放进
  `scores.graph`，`distance` 留 `None`，`assess()` 依旧把图谱证据排除在余弦判定外。
* **BM25 独占命中**：没有向量距离，`similarity` 落 0.0（兼容旧代码 `float(hit.get("similarity", 0.0))`），
  `distance` 留 `None`，字面命中分数进 `scores.bm25`。
* **固定回退顺序**：`score_of()` 按 `relevance → score → rerank → similarity → bm25`
  取「第一个存在」的值，用 `is not None` 而非 `or`，`score=0` 不再被误判为缺失。
  所有下游（api / mcp / evalkit / decisions / swarm）统一调用它。

验收：`tests/test_retrieval_protocol.py` 57 项，验证四种链路 + 裸列表经同一解析器
得到一致的核心字段、一致的分数值、统一的 status，并覆盖真实生产者输出。加入
`run_tests.py` 后全量 20 套。

### 7.19 统一模型适配层（第四阶段）

五类模型（LLM / Embedding / Reranker / Vision / ASR）过去散在四处：LLM 在
`models.py` 档案里、Embedding/Reranker/Vision 在 `config.py` 常量里、ASR 直接
`os.getenv("FRONTIER_ASR_MODEL")` 写在业务代码中。Vision 还自己 `from openai import
OpenAI` 裸调，既不跟随档案切换，也没有遥测流水；`query_rewrite` 与
`memory_extract` 虽在 `ROUTABLE_TASKS` 里，却没有调用方 `use_task()`，路由形同虚设。

统一在 `models.py` 收口：

| 契约 | 定义 |
|---|---|
| `models.capabilities()` | 五类模型的唯一配置视图，字段固定 `kind`/`label`/`model`/`source`/`enabled`/`switchable`/`provider`/`telemetry_kind`；`capability(kind)` 单类读取 |
| `models.capability_client("vision")` | Vision 不再自建 OpenAI 客户端，走统一 `_openai_client()` 工厂：档案路由优先，回落 `VISION_*` 环境变量 |
| `ROUTABLE_TASKS` | 新增 `vision`，`query_rewrite`/`memory_extract` 被真正激活——调用方在发起请求前 `use_task()`，结束后 `reset_task()` |
| `models.capability_telemetry()` | 把分散的 telemetry kind 归并到五类能力，统一监控口径（本地模型无流水时返回零值） |
| `telemetry.track_chat()` / `telemetry.record()` | 所有远端模型调用带 `kind` + `model` + `trace_id`；Vision / Memory 抽取 / 追问改写 / ASR 全部补上埋点 |

关键取舍：

* **不强行把本地模型塞进档案**：Embedding / Reranker / ASR 是本地权重，切换要改
  环境变量并重启（Embedding 还影响索引指纹），在视图里明确标 `switchable=false`，
  而不是假装能热切换。
* **Vision 保留老部署习惯**：没配 `vision` 路由时继续读 `VISION_MODEL/BASE_URL/API_KEY`；
  配了路由就用该档案的端点与模型名，缓存 key 也跟着模型名变，切换后不会命中旧描述。
* **遥测 kind 保持向后兼容**：`qa`/`agent`/`rewrite` 等既有 kind 不动，
  `query_rewrite`/`memory_extract`/`vision`/`asr` 是新增；聚合层做多对一映射，
  历史流水不会断。
* **ASR 配置归位**：`config.py` 新增 `ASR_MODEL`/`ASR_BACKEND`/`ASR_LANGUAGE`，
  `FRONTIER_ASR_MODEL` 保留为回退变量名，界面与 API 不再直接读环境变量。

验收：`tests/test_model_adapter.py` 51 项，覆盖五类配置一致性、Vision 档案切换、
四条链路的任务上下文与遥测埋点、监控聚合、trace 贯穿；`GET /models/capabilities`
一处返回配置、路由与监控。加入 `run_tests.py` 后全量 21 套。

### 7.20 数据库与迁移体系（第五阶段）

引入轻量等价 Alembic 的版本化迁移，补齐 schema 版本、失败可见、索引导入导出、
解析配置指纹与完整备份恢复，目标是可升级、可备份、可异机恢复、可回滚。

* **版本迁移 `src/migrations.py`**：`MIGRATIONS` 是有序、带 `up/down` 的迁移注册
  表，当前版本记在 `settings.schema_version`（比 `PRAGMA user_version` 在 PG 上通用）。
  `migrate()` 顺序升级、`downgrade()` 逆序回滚、`plan()/status()` 可预览与审计；
  每次执行写 `schema_migrations` 审计表。v1 把旧的补列 + JSON legacy 导入合并为一个
  可审计事务。新增迁移只能**追加**到末尾并递增版本号，不要改历史项。
* **静默失败修复**：旧 `_ensure_columns()` 的 `except: pass` 是最大隐患 —— 补列失败
  不阻断启动，之后所有按新列名的写入都报错却查不到根因。现在补列/探测失败统一抛
  `MigrationError`，写入审计表（含原始错误），`status().healthy=false` 且界面红点提示。
  `db.py` 里旧函数保留为薄封装，逻辑只有 `migrations.py` 一处。
* **解析配置纳入指纹**：`vector_store.index_fingerprint_fields()` 是唯一输入源，
  除模型/切片外纳入 OCR 开关与 DPI、PDF 表格、插图 OCR、Vision 模型；任一项变化
  都换集合名让旧索引自然失效。只影响检索期的参数（TOP_K / MIN_SIMILARITY / RERANK_*）
  不入库、不纳入；`QUERY_INSTRUCTION` 只拼查询侧，也不纳入。切片版本号升到 6。
* **索引导入导出**：`export_index_bundle(kb_id)` 导出含原始向量的 JSON bundle，
  `import_index_bundle()` 按原向量 upsert（不重新 embedding，异机结果一致），默认
  严格校验指纹 —— 换过解析配置的向量混进新索引会得到不可复现的检索，需显式
  `strict_fingerprint=False` 才放行。CLI `--index export/import` 与 API
  `POST /index/export|import` 已接入，写入仍强制显式 kb_id + ACL。
* **完整备份 / 异机恢复 / 回滚**：备份清单新增 `schema_version`、索引指纹与字段、
  集合名；`.env`（在 DATA_DIR 之外）单列进 `config/.env`，恢复时由 `config_env=True`
  显式决定落盘（先留 `.env.bak`）。恢复前按版本判断 older/newer（newer 默认拒绝），
  落盘后清 Chroma 与 SQLite 句柄（显式 `client.close()` + GC，解决 Windows mmap
  占用），再自动跑迁移把旧库升级到当前版本。回滚即恢复 `pre-restore` 快照；
  结构性 `downgrade` 同时提供，但数据导入类不可逆，完整回滚仍以备份为准。

验收：`tests/test_migration_backup.py` 55 项，覆盖旧库升级、审计、静默失败修复、
回滚、指纹字段、索引往返、schema 兼容判断、完整恢复、自动迁移与回滚。CLI
`--migrate status|plan|up|down:<v>`、`--index export/import`，API
`GET /migrations/status`、`GET /index/fingerprint`、`POST /migrations/up|down`，
界面「生产化中心 → 数据库迁移」标签。加入后全量 22 套。

### 7.21 测试体系治理（第六阶段）

把「测试存在」变成「CI 能自动发现关键回归」：

- **恒真断言清零**：`test_ecosystem` 的无条件 `check(..., True)` 改成对成员准入的真实断言；
  `test_features` 里 try/except 两分支都写 `True` 的写法改成「可重复重试」的实质校验；
  `test_documents` 误用旧 `summary` 的合取项改为重新统计；`test_features` 的
  `isinstance(list, list)` 改为注入旧版登记表条目验读侧补字段；`test_productization`
  去掉 `else True` 的静默跳过。
- **消除固定端口**：`tests/_support.py` 提供 `free_port()`（bind 0 让内核分配），
  四个起 HTTP 服务的脚本全部改用动态端口；压测脚本同时改用 `sys.executable` 以兼容 Linux CI。
- **消除过期日期依赖**：`test_knowledge_ops::test_stale` 用 `_pin_indexed_at()` 把入库日
  与 `today` 都钉在固定日期，不再随 CI 运行时间漂移。
- **关键模块单测**：`test_core_units.py` 34 项，直接覆盖限流令牌桶、文本清洗、忠实度/幻觉
  判定、熔断与故障转移这些此前只被端到端间接覆盖的模块。
- **Golden Dataset**：`tests/golden/dataset.jsonl`（7 条标注样本，含拒答）+ 3 份固定语料，
  `test_golden_dataset.py` 每次真入库后跑检索评估，断言 recall@5 / MRR / hit@1 ≥ 0.85，
  并用可控答案验证答案评估管线。该测试当场发现并修复了 `faithfulness.summarize()`
  不兼容 evalkit 展平结构导致 `eval.py run --mode rag` 汇总崩溃的 latent bug。
- **权限/并发/恢复红线**：`test_governance_guards.py` 15 项，交叉验证写入口 fail-closed、
  12 线程用户+库 contextvar 隔离、12 线程模型路由隔离、备份→篡改 ACL→恢复后权限回滚。
- **Playwright**：`test_ui_playwright.py` 真起 Streamlit（动态端口），验证标题、侧栏、
  问答模式、知识管理对话框可打开、无前端异常；无浏览器时打印跳过而不是误报失败。
  `requirements-test.txt` 单独声明 CI 依赖，避免污染生产环境。

CI 三层：`selfcheck` 多版本快检 → `regression` 全量（含 Chromium）→ 手动 `eval-gate`。
加入后全量 28 套。

### 7.22 常驻侧栏导航

工作台左侧不再是「一屏平铺十几个功能按钮 + 点开全是宽弹窗」。现在：

- **常用 5 项常驻**（任务中心 / 数据统计 / 知识管理 / AI 能力中心 / 系统管理），
  对应设计稿的主菜单；其余能力（前沿 RAG / 智能运营 / AI 决策 / 平台生态 /
  企业集成 / 生产化中心）收进「更多能力」折叠菜单，按工作台/能力/连接分组。
- **点击切换主区，不再弹大窗**：`WORKSPACE_VIEWS` 是菜单到功能面板的唯一映射，
  视图状态存 `session_state.workspace_view`；主区用 dialog 原函数体
  （`@wraps` 保留的 `__wrapped__`）直接渲染，业务逻辑零复制。
- **弹窗入口保留**：文档行的「版本 / 摘要 / 图谱」等下钻仍走原 dialog，
  主区视图与弹窗共存；`dialog_rerun()` 按 `_panel_in_main` 上下文自动选
  整页 rerun（主区）或 fragment rerun（弹窗），避免 `StreamlitAPIException`。
- **右栏 AI 助手始终在**：切换能力面板时问答不中断，主区标题下有「返回知识库」。

Playwright 已补视图切换断言：点「任务中心」后主区出现排队中指标、点「返回知识库」
回到上传区、折叠菜单里能看到前沿 RAG。

### 7.23 按设计稿重做三栏布局

依照设计稿把工作台三栏逐块对齐（仍是同一套业务逻辑，只改呈现）：

- **左栏**：品牌 ✦ MyRAG AI + 折叠按钮（折叠后只留图标窄条，中/右栏自动扩展）、
  用户头像、知识库选择、搜索菜单；导航按设计稿分组：全部文档 / 索引状态 /
  任务中心 / 数据统计 / 知识管理（知识库管理、知识库设置）/ AI 能力中心
  （AI 助手、Agent 管理、工作流）/ 系统管理（系统设置、用户与权限、操作日志）/
  集成与扩展（API 管理、MCP 服务），高级能力收进「更多能力」。
- **中栏**：面包屑 + 「新建文件夹 / 导入」；四个指标卡（文档总数 / 已索引 /
  待重建 / 总大小）；拖拽上传区；文件类型 Tab（全部 / 文档 / 表格 / 图片）；
  搜索框 + 类型 / 状态筛选 + 刷新；表格按「复选框 / 文件名 / 类型 / 状态 /
  大小 / 更新于 / 操作」排列，支持勾选后批量删除（二次确认）；底部分页条。
- **右栏**：AI 助手顶部显示「已连接到：当前知识库」；问候语改为点出文档数、
  待重建数与索引建议；首轮给出 4 个可点击的引导问题；输入区上方加「引用」
  开关（关闭时隐藏引用原文行）。

### 7.24 右栏文档详情面板 + 覆盖状态卡

参照「Source Details」设计稿，右栏从单一问答扩成两个可切换面板（顶部「助手 / 详情」）：

- **文档详情**：中栏点文件名即在右栏显示该文档的详情——文件名与来源、已索引/待重建
  徽章、三个指标（索引片段 / 文件大小 / 索引状态）、详情字段（类型 / 连接器 /
  解析摘要 / 最后索引 / 指纹）、索引覆盖率与结构化解析两条进度条、标签、
  与该文档相关的最近操作日志、底部「同步索引」与「版本与摘要」按钮。
  数值全部来自真实登记项与 `oplog`，不是占位数字。
- **同步单个文档**：`src.ingest.reindex_document(doc_id, kb_id)` 强制重算指定文档
  的向量（即使指纹一致也重来），路径丢失/解析失败抛错由 UI 提示，成功同步后
  失效问答缓存并记审计日志；与 `rebuild_index(full=False)` 的批量按指纹重建互补。
- **覆盖状态卡**：左栏底部新增知识覆盖环形进度 + 待办（待重建 / 孤立片段 / 空库引导），
  中栏四个指标卡补彩色迷你进度条（已索引蓝、待重建橙）。

`test_ui_playwright` 增加详情面板切换与切回助手断言（10 项）；
`test_storage_governance` 增加单文档重建的指纹刷新、片段守恒、不串库与不存在 id 拒绝（38 项）。

### 7.25 切换动效：Apple 风格缓动

界面切换从「硬切」改为带手感的补间，全部集中在 `CUSTOM_CSS` 的一段动效区：

- **统一缓动令牌**：`--ease-out` / `--ease-inout` / `--ease-spring` 与三档时长
  （160/280/380ms）。弹簧曲线只用于按压回弹，面板用快出慢收。
- **分段控件**：Streamlit 1.67 的 `st.segmented_control` 渲染为
  `[role=radiogroup] button[data-selected]`；实测这些按钮节点在 助手↔详情
  切换后仍被保留，因此背景/文字/阴影用 `transition` 平滑过渡，选中瞬间叠一条
  `mx-seg-pop` 轻微回弹动画。模式栏（问答/技能/Agent/工作流）同理。
- **面板入场**：右栏详情（`.detail-wrap`）与主区工作区视图（`.panel-title`）在
  切换时是新建节点，用 `mx-fade-up`（淡入 + 8px 上浮）入场，副标题错开 40ms。
- **按钮反馈**：导航按钮 hover 右移 2px、按下缩放 0.97；指标卡 hover 抬升 2px
  并加投影；文件类型 Tab 与卡片统一补间。
- **可访问性**：`@media (prefers-reduced-motion: reduce)` 下全部动画与过渡降为
  0.01ms，尊重系统「减弱动态效果」。

`test_ui_playwright` 增加三条动效回归断言（分段控件缓动补间、选中态回弹动画名、
导航按钮 transform 缓动），共 13 项，防止样式被后续改造误删退回硬切。

### 7.26 苹果生态视觉语言 + 点击涟漪

在 7.25 的缓动基础上，把三栏工作台进一步对齐 macOS / iOS 的视觉与手感：
视觉 token 全部收进 `:root`（系统蓝 `#0071E3`、三级标签灰、发丝分隔线、系统灰渐变底）。
左栏改为半透明毛玻璃材质，主选中项用系统蓝胶囊（子项保持浅灰）；
中栏指标卡改 16px 圆角 + 渐变 + 双层细阴影，数值用 `clamp()` 防止窄屏截断
（如 `167.4 MB` 不再变成 `167...`），Vega 柱图补圆角与系统蓝；
右栏分段控件改「灰轨 + 白色浮起胶囊」，助手气泡为白卡、用户气泡为 iMessage 蓝渐变，
四条引导问题合并成 iOS 分组列表（首尾圆角 + 发丝分隔线 + 蓝色图标），
输入框聚焦时显示蓝色柔环。

点击流畅度方面，导航/分段/建议按钮在 `:active` 时缩放并叠一条 `mx-tap-ripple`
径向涟漪，松手后由 rerun 接住新状态，不留残影；主区视图容器 key 带视图名，
切换导航时整块 `mx-view-in` 上浮入场，同一视图内的 rerun 不重复播放；
聊天区开启 `scroll-behavior: smooth`。系统开启「减弱动态效果」时依旧全部关闭。

`test_ui_playwright` 增加「建议按钮有点击涟漪层」「主区视图有淡入动画」两条断言，
共 15 项；1440×900 截图确认无截断、重叠与前端异常。

### 7.27 侧边栏按使用场景重组

左栏不再按「知识库 / 工作空间 / 系统管理」这类系统模块罗列，而是按使用路径重排为
四个场景块，参考 macOS / iOS 设置侧栏的信息密度：

- **工作台**（搜索 · 文档 · 任务）：搜索入口、全部文档、索引状态、任务中心、数据统计。
- **知识资产**（当前库 · 检索范围 · 内容组织）：知识库切换、联合检索、管理知识库、
  知识管理；文档类型、文档标签、状态标签与覆盖卡收进「筛选与状态」折叠面板，
  避免首屏被次级信息占满。
- **AI 能力**（检索增强 · 智能体 · 决策）：AI 能力中心、智能运营、前沿 RAG、AI 决策。
- **连接与治理**（集成 · 生态 · 生产化 · 系统）：企业集成、平台生态、生产化中心、
  系统管理；「更多能力」保留为全量能力总入口。

每个场景块有一行大标题和一行小标题；**组件间距 20px 明显大于 2px 行距**，
分割线只出现在场景块之间且降到 `rgba(60,60,67,.075)`，底部设置也只用同一条淡线。
选中项从整块实心蓝改为浅蓝渐变底 + 3px 左侧蓝条 + 深蓝文字，未选中项文字降一档灰
（`#5B6069`）但仍清晰；折叠态同步隐藏大小标题，点击涟漪与 transform 缓动保留。

`test_ui_playwright` 增加四个场景标题、组距/行距对比、淡分割线、选中底块/左蓝条/
文字高亮共 10 条断言，UI 冒烟达到 24 项；1440×900 顶部与滚动截图确认分组清晰、
无遮挡截断。

### 7.28 星云知识图谱（Apple HIG 数据可视化）

参考 [Apple Human Interface Guidelines](https://developer.apple.com/design/human-interface-guidelines)
的 Motion / Color / Sidebars / Charting data 四章（GitHub 上有 HIG 文档的镜像仓库），
把知识图谱从「静态环形图」重做成可交互的**星云图谱**：

- **独立视图**：侧栏「知识资产 → 星云图谱」，展示当前库的实体、关系、覆盖文档、
  类型数；可构建/更新/清空图谱，按名称或描述查找实体，展开查看实体与关系清单。
- **可视化**：`src/nebula.py` 生成自包含的 Canvas 单文件（无 CDN、离线可用），
  深空渐变 + 星点 + 三层星云光晕；实体节点按提及与度数放大，颜色按类型固定
  （Apple 系统色板，图例与节点一一对应），连线在悬停时点亮相关边、其余淡出。
  图谱在展示前先迭代到收敛，不做无意义的持续位移。
- **交互**：悬停看详情浮层（名称/类型/提及/关系/文档/描述）、点击选中、
  拖拽节点或画布、滚轮缩放、键盘 `+ - 0`；图例可只看某一类型；「适应视图」
  与「暂停动态」是真实按钮，带键盘焦点环。
- **无障碍与 HIG 对齐**：画布有 `role="img"` 与 `aria-label`，浮层 `aria-live`，
  按钮 `aria-pressed`，另有屏幕阅读器可读的实体文本摘要；
  系统开启「减弱动态效果」时自动停用脉动与呼吸光；图表配描述性标题、副标题与
  图例，不靠颜色单独传达信息。
- **接入点**：知识管理「知识图谱」页与前沿 RAG 的 GraphRAG 子图也改用星云渲染。

数据仍由 `src.kg` 读取并在 `kgstore.get_graph()` 里做 ACL 校验，图谱组件只负责展示；
实体名里的 HTML 标签会转义成 `\u003c`，避免脚本注入。

新增 `test_nebula` 套件（29 项：数据规整/语义配色/注入防护/HIG 标记/交互要素），
`test_ui_playwright` 增加「侧栏星云图谱可见」「视图可打开且空态有构建引导」两项，
UI 冒烟达到 27 项；示例图谱截图确认节点光晕、标签、连线与图例清晰且无溢出。

### 7.29 按 HIG 细化星云图谱与操作区

参考 [UX 百科的 Apple HIG 中文整理](https://www.uxbaike.com/post/3948) 与
[apple-higDesign-skill](https://github.com/yhongm/apple-higDesign-skill)，
按「4.5:1 对比度、44pt 点击区域、按钮层级 Filled → Tinted → Gray → Borderless、
颜色不是唯一信息载体、动效可选」几条规范继续优化：

- **不再截断**：标签中心换算到屏幕像素后按可视区夹紧，顶部说明与底部工具条按实际
  高度测量避让；被推开的标签补一条淡引导线。节点在收敛后把世界坐标归一到固定尺寸，
  布局不再因随机初值把图撑到画布外（实测同一数据两次渲染，节点均完整落在可视区）。
- **口径一致**：画布副标题先写全量实体/关系，再单独一行写「图中展示前 N 个实体 / M 条关系」；
  视图说明补充「上方为全量统计」，不再让指标卡 286 与图内 240 互相矛盾。
- **双重编码**：类型除了固定颜色，还增加四种语义形状（圆 / 圆角方块 / 菱形 / 三角），
  图例保留文字标签，色觉障碍用户也能区分类型；说明区与画布 `aria-label` 同步说明。
- **控件可读性**：图例 chip 与工具按钮字号提到 11.5px、最小高度 34px；
  「构建 / 更新图谱」改为 Filled 蓝按钮，「清空图谱」为 Gray 按钮（hover 才露危险色），
  点击高度 44px；主区视图去掉与原说明重复的通用占位文案。

`test_nebula` 增至 37 项（新增形状编码/标签避让/统计口径标记），
`test_ui_playwright` 增至 30 项（新增无占位文案、Filled 蓝按钮、44px 点击高度）。

### 7.30 在此设备保持登录

登录页新增默认勾选的「在此设备保持登录」。它**不保存密码**，只在
`data/auth/remember.json` 里保存一条会话令牌（按 0600 权限落盘），下次打开窗口
或浏览器直接恢复登录态并顺延 `SESSION_DAYS` 天有效期，不必每次重新输入账号密码。

- 取消勾选时只记住用户名，同时作废旧的本地令牌；
- 令牌过期、账号被禁用/删除会随会话失效自动清除本地文件；
- 侧栏「退出登录」会删掉该文件和服务端会话，新窗口必须重新登录；
- 修改密码、禁用用户会撤销该用户的全部会话，旧的记住登录自然失效。

实现位于 `src/auth.py`（`save/load/clear_remembered_session`、
`resolve_session(renew=True)`）与 `app.py` 的登录门。`test_security_isolation`
新增第 8 组 11 项断言（无明文密码、最小权限、失效清除、退出清除、滑动续期），
并用真实浏览器验证「登录 → 新窗口免输入 → 退出 → 新窗口必须重新登录」10/10 通过。

> 安全边界：这个文件是 bearer credential，拿到它等价于拿到当前浏览器里的登录态；
> 请勿把它复制到不安全的位置或提交到版本库（仓库的 `.gitignore` 已忽略 `data/`）。

### 7.31 星云图谱隐私边界与视觉重做

针对「图谱怎么自动把我的隐私数据上传了」的疑问，先把边界写死，再重做样式：

- **不再自动建图**：`ingest._after_store()` 去掉上传后自动 `build_graph` 的钩子。
  上传文档只入库和留版本，图谱只在你主动点「本地构建图谱」或导入 JSON 时更新。
- **默认本地抽取**：`kg.build()` / `kg.extract_document()` 默认只读本机文档标题、
  章节标题与少量显式标记词，不调用 `entity_extract` 技能，不把原文发给模型。
  外部模型抽取必须同时满足：界面勾选 + 调用方显式 `allow_remote=True` +
  管理员设置 `GRAPH_REMOTE_EXTRACTION_ALLOWED=true`。
- **用户自带数据**：「数据来源与隐私」面板支持上传自己的实体关系 JSON，
  「导入并替换」/「追加导入」都只写入当前库，不读取文档正文、不调用模型。
  API 对应 `POST /graph/import`。
- **画布完全离线**：`src/nebula.py` 生成的单文件 Canvas 不含 `fetch`、
  `XMLHttpRequest`、外链脚本、字体或图片请求；实体名仍统一转义为 `\u003c`。
- **视觉重做**：从高饱和深紫霓虹改为浅色克制风格——淡蓝灰底 + 极淡光晕、
  细线连接、白底标签胶囊、固定语义配色与形状双重编码；常显标签缩到前 8 个，
  其余悬停才出现，并按候选位置做碰撞避让，不再一屏叠字。

`test_knowledge_mgmt` 新增默认本地构建不调用模型、用户 JSON 导入两项断言；
`test_nebula` 新增「无外部请求」标记检查并更新浅色色板断言。

### 7.32 星云图谱：只认上传文档、深色发光、宽屏画布

- **图谱只来自上传的文档**：`kg.build()` 在当前库没有文档时返回零结果并清掉历史残留
  （`reason=no_documents`）；星云视图与知识管理图谱页会先检查文档列表，
  空库时禁用「本地构建图谱」并给出「请先上传文档」的空态提示。
- **视觉改成深空星云**：纯黑底 + 暖橙/品红/紫径向光雾与闪烁星尘；
  节点是小的发光核心 + 白色高光点 + 多层光晕，连线用 `lighter` 加色混合、
  轻微弯曲，交叠处自然变亮；默认不铺标签，只在悬停/选中时显示一行暖白小字，
  图例给出类型、数量与筛选，悬停提示保留类型/提及/关系/文档数。
- **多团簇布局**：按实体类型分配到四个星团中心，簇内用斥力散开、簇间由真实
  关系线连接，链式数据也不会被拉成一条曲线；布局归一化后 `fit()` 铺满画布。
- **宽屏展示**：打开「星云图谱」独立视图时收起右侧助手栏，中栏扩为原来的
  中栏 + 右栏宽度，画布高度提高到 720px；返回知识库后自动恢复三栏。
- **验证**：`test_nebula` 更新深色色板与发光标记断言，`test_knowledge_mgmt`
  增加空库构建清残留断言，`test_ui_playwright` 检查右栏收起与画布宽度。

### 7.33 启动提速：窗口秒开 + 首屏少等

原来的启动顺序是「先等 Streamlit 就绪（约 3s）→ 再建一个隐藏窗口 → 等上传区、
聊天框和两段文案都画完才显示」，实测窗口要 **8 秒左右**才出现，最差会一直
隐藏到 `RENDER_TIMEOUT` 超时。

- **窗口立即出现**：`app_window.py` 改成「先起服务（不阻塞）→ 立刻用内联 HTML
  建窗口并显示启动画面 → 后台等服务就绪后 `load_url`」。启动画面不引用任何
  外部资源，WebView2 一起来就能画，用户敲完命令约 1 秒内看到窗口。
- **启动画面与真实界面之间不留灰屏**：导航到真实地址后先注入一层同样的品牌
  遮罩（`_VEIL_JS`）盖住 Streamlit 的骨架，首屏画完再淡出（`_REMOVE_VEIL_JS`）；
  遮罩最多盖 `VEIL_TIMEOUT=12` 秒，宁可露出骨架也不会挡住可用界面。
- **就绪判据放宽**：`_RENDERED_JS` 不再要求「上传区 + 聊天框 + 两段文案同时
  命中」，改成「应用容器有内容 + 出现产品名」或登录页/工作台标志任一成立，
  避免某个 `data-testid` 改名就白等满超时。
- **首屏不再同步导入用不到的重型模块**：`src.rag`（连带 openai，约 0.9s）与
  `src.agent.loop`（连带 `src.rag`，合计约 1.3s）改成 `_LazyModule` 代理，
  `src.preview`（pymupdf，约 0.2s）改成预览弹窗内按需导入；真正提问、跑 Agent、
  打开预览时再加载，行为不变。首屏保留的只有 `src.ingest` → chromadb
  （索引状态与切片数必须实时读向量库，不能延后）。
- **实测**：窗口可见时间 **约 0.8s**（原先约 8s，`window.events.shown` 计时）；
  脚本首屏从约 3.9s 降到 **2.4s**；浏览器从导航到骨架 **3.1s**；
  `--self-test` 仍只检查服务能否启动，不弹窗口。

### 7.34 星云图谱：数据可用性 + 稀疏构图 + 版式对齐 HIG

**数据层：索引不可用也要能建图。** 之前 `_local_extract()` 只从向量库读切片，
索引缺失（或从未重建）时 `all_chunks()` 为空，结果只剩「每份文档一个点、0 条关系」，
画面看着像坏了。现在 `_section_pairs()` 优先用切片，取不到就解析 `uploads/` 下的
原文件（`document_loader.load_blocks`），仍然是纯本机、不调用模型、不发网络请求；
构建报告新增 `from_files` 字段，界面会说明「其中 N 份文档索引不可用，已直接读取
原文件」。默认库实测：5 份文档 → 160 实体 / 289 关系（此前 5 实体 / 0 关系）。

**稀疏图：几个点时不许像噪点。** 节点数 ≤ 12 时切到「星盘」模式：黄金角散布 +
半径错落、节点半径放大到 2.1 倍、名称常显并做上/下/左/右碰撞避让、`fit()` 上限
收到 2.0 防止几个点被拉满整块画布，同时跳过力导向与 `normalizeLayout()`
（它们会把构图重新摊开）。节点一多自动回到多团簇网络。

**版式按 HIG 重排（参考 uxbaike「布局和组织 / 数据图表 / 状态示意」与
apple-higDesign-skill 的 8pt 网格、44pt 点击区、Filled→Gray 层级）：**

- 四个指标收进一张分组卡（`st-key-nebula_overview`）：圆角 14、发丝线分列、
  数值 26px/600、标签 12px，不再四个数字浮在白底上。
- 操作区只留一个主操作（Filled 蓝）+「更多操作」弹层；「清空图谱」这类不可逆
  动作收进弹层，不和主按钮并排同权重。
- 先给结论再给图：一行说明「N 个实体通过 M 条关系相连、覆盖 K 份文档，提及最多的是…」。
- 状态示意：索引待重建时提示「构建图谱会直接读原文件，结果不受影响」；
  0 关系时解释原因（没有可识别小标题），而不是留一张空图。
- 知识管理里的「知识图谱」只有一栏宽，塞 160 个节点会挤成一个亮团；
  改为「概览 + 结论 + 在星云图谱中查看」入口，完整星图放到两栏宽的工作区。

**验证**：`test_nebula` 61 项（新增 6 项稀疏图断言）、`test_knowledge_mgmt` 49 项
（新增「索引缺失时仍能建图 / 走原文件解析 / 章节入图 / 关系非空」4 项）、
`test_ui_playwright` 32 项、全量 **27/27 通过**。

### 7.35 侧栏图标轨 + 星云沉浸视图（不再只露半张图）

**问题**：侧栏 13 个入口 + 知识库 selectbox + 联合检索开关 + 三个弹层挤在
一列里，`st.container` 默认 1rem 的 flex gap 把每行撑到 45px，内容高 1355px、
可视区只有 695px，一半菜单被静默藏在滚动区；收起态只是用 CSS 把文字藏掉，
于是留下两个箭头、被截断的「默认知识…」selectbox、换行的「联合检索」开关。
星云页把指标卡/说明/搜索/清单全堆在画布上方，720px 画布在 842px 窗口里
只能露出半张，打开就令人不适。

**侧栏**：

- 收起态不再隐藏文字，而是按 `_nav_collapsed` 分支渲染真正的图标轨（73px）：
  品牌标记 + 26×22 展开胶囊 + 头像 + 图标列，弹层行末尾的箭头用
  `button[data-testid="stPopoverButton"] > div[aria-hidden="true"]` 精确移除。
- 展开态合并层级：知识库切换 / 联合检索 / 建库改名删除收进一个「当前库」弹层；
  「管理知识库」「索引状态」不再各占一行；搜索移到品牌行图标；13 行 + 4 个分组
  在 842px 窗口内一次排完（`nav_mid` 设 `gap:0`、行高 30px，scrollHeight = clientHeight）。
- 弹层行此前被内部 flex 容器居中、宽度只有 fit-content，和导航行错位；
  改用 `justify-content:flex-start` + 整列宽度拉满，图标落在同一竖线。
  Streamlit 1.67 里 `div[data-testid="stPopover"]` 匹配不到按钮，
  选择器统一改成 `button[data-testid="stPopoverButton"]`。
- 图标轨仍保留真实 label（视觉上 `button p {display:none}`），读屏与 tooltip 不缺名字。

**星云沉浸视图**：

- `nebula.build_html(height=0)` 输出 `height:100%` 的舞台；`render_nebula(fill=True)`
  用 `st.components.v1.html` + 容器 `nebula_canvas`，CSS 把 iframe 高度定为
  `calc(100vh - 120px)`（900 视口实测：top 87 / bottom 867，完整落在 838px 栏内）。
- 页首只留一行工具栏：返回 / 标题 + 真实统计 / 更多 / 构建图谱（44px 点击区）。
  指标卡、隐私说明、待重建提示、实体搜索、实体与关系清单全部收进「更多」弹层；
  `_graph_source_panel(inline=True)` 避免在弹层里再套 expander。
- 视图标记 `bare`：不再叠通用标题与第二个「返回知识库」；空库仍给「图谱还是空的」引导。

**验证**：`test_nebula` 61、`test_knowledge_mgmt` 49、`test_ui_playwright` 32、
全量 **27/27 通过**；另做 8 项交互校验（收起→展开、画布高度不出视口、
更多弹层含隐私与搜索、返回知识库）。

### 7.36 星云三维旋转 + 进入不再卡 + 图标轨居中

**问题**：星云只能平移缩放、细节平淡；点进视图要等十几秒才出画面、出来后拖动也掉帧；
侧栏收起时图标贴在行左、选中胶囊右侧空一大截，头像还偏左 6px。

**三维与细节**：布局改为三维力导向（簇心带 z），相机 `yaw/pitch/zoom/pan` 加透视投影
`k = dist/(dist-z)`，近大远小、远处变暗。拖拽 360° 旋转（yaw 不限、pitch ±66°），
Shift/中键平移，滚轮以指针为锚缩放，双击或 `0` 复位；另有「自动旋转」开关，默认关闭。
绘制按深度排序（画家算法），边线两层描边（宽而暗的辉光 + 细而亮的线心）代替逐条阴影，
星云雾、星尘、暗角各加一层，节点光晕按颜色预渲染成精灵。

**性能**：把背景烘焙到独立 `#bg` 画布（只在 resize 重绘），前景画布每帧只 `clearRect`；
光晕用 `drawImage` 代替每帧 `createRadialGradient`；邻接表代替逐边扫描；没有交互就不跑
rAF（空闲帧数增量为 0），页面隐藏时也停。实测 160 节点：布局 130ms、首帧 1.2ms、
拖拽 0.8ms/帧、点击到 iframe 出现约 1s。

**侧栏**：轨道里按钮统一 34px 方块并居中；图标与标签在同一个 span 里，只藏
`stMarkdownContainer` 与其 `display:contents` 外层（多往上走一层会把图标一起藏掉）；
popover 按钮默认 `inline-flex`，`margin:auto` 对行内级元素无效，显式改 `display:flex`
后头像才回到中线。

**验证**：`test_nebula` 80 项（新增三维/性能标记）、全量 **27/27 通过**；另做交互校验：
空闲 1.5s 帧数不增长、拖拽后视角变化且不出画布、收起态 19 行按钮中心偏差全为 0。

### 7.37 工作区视图占满两栏 + 单一选中态

**问题**：点「任务中心」后左边同时亮两个（首页 + 任务中心），因为首页选中看
`doc_filter`、其它入口看 `workspace_view`，两套状态互不知道；而且工作区视图只占
中间一栏，右边始终挂着一个用不上的 AI 助手，任务列表被压到 447px 宽。

**单一选中态**：首页高亮条件改为 `not workspace_view and doc_filter == "all"`，
点它时同时清掉 `workspace_view`；切换任一工作区入口都重置 `assist_open`。

**视图默认占满两栏**：`_split = (not view) or (assist_open and view != "nebula")`。
不 split 时只建 `nav_col + lib_col`（`[_nav_ratio, 2.74]`），右栏显式隐藏，
1440 视口实测视图 1047px、右边缘 1407（shell 1412），不再留半栏空白。

**助手按需调出**：视图工具栏右侧加「问助手」（tinted），点开后恢复
`[_nav_ratio, 1.24, 1.5]` 三栏；助手头部出现「收起」箭头，回到整页。
助手打开时中栏只有 447px，工具栏自动切成两列（返回 + 标题），避免按钮被压成「返…」。

**工具栏**（参考 HIG toolbar）：返回（leading，无边框导航按钮）→ 标题（center，
21px）→ 主/次操作（trailing），同一 44px 基线；返回从内容最下方移到顶部，
不再需要滚到底才能退出视图。

**验证**：`test_ui_playwright` 36 项（新增单一选中、占满两栏、助手按需调出与收起）、
全量 **27/27 通过**。

### 7.38 十二个菜单页统一版式 + 星云标签可读性

**一套工作区版式原语**：`_ws_lead`（引导句）、`_ws_stats`（指标格，含 tone/进度条）、
`_ws_chips`（键值标签行）、`_ws_table`（轻表格，首列省略、数字列右对齐）、
`_ws_empty`（空态）、`.ws-sub`（小节标题）。12 个菜单页与对应弹窗不再各自
`st.metric` + `st.dataframe` 拼版面。`.ws-form` 卡改为 `div[class*="st-key-ws_form"]`，
同一页可以放多张表单卡（`ws_form_eco_tenant` 等）。

**工具栏**：「问助手」从 `use_container_width=True` 改成按内容定宽并贴右，
之前它在 1/3 栏里被拉成 250px 的浅蓝长条，比标题更抢眼。

**平台生态**：四个市场从「七行空 expander」改成双列卡片——图标 + 名称 + 版本分类 +
简介（3 行截断）+ 权限/风险 + 安装按钮贴底，卡片 `height:100%` 且按钮行
`margin-top:auto`，同一行等高下沿齐。简介走静态 HTML 而不是 `st.caption`：
后者在固定高度卡片里会被压成两行叠字（截图可见「需要的权限」压在简介上）。
租户与计费页的 `st.metric`/`st.dataframe` 换成指标卡与轻表格，表单收进卡内。

**其余菜单页**：AI 决策顶部 4 指标 + 目标表单进卡、开关与下拉 `vertical_alignment="bottom"`
底对齐、两个按钮按内容定宽；AI 能力中心记忆页 4 指标 + 搜索行 + 空态、模型路由两列、
体检结果改表格、工具清单从 markdown 列表改表格、对话历史列表化；系统管理 RBAC 头部
改标签行（原来是一个 disabled 开关）、Key 面板 4 指标、API 统计与用量表改轻表格；
生产化中心评估页从两段说明文字改成 8 项指标 + 批次表。

**顺手修的 bug**：`_prod_quality_panel` 里用了 `evalkit` 却只在别的函数里 import，
整页只显示「评估批次暂不可用：name 'evalkit' is not defined」。

**星云标签**（用户要求「星云再接着优化」）：
- **选中态提示卡停靠左下角**：跟着指针时卡片正好压住节点本身与刚点亮的邻居标签。
- **选中即聚焦**：`dimmed()` 的判定从「只看 hover」扩成「hover 优先，其次 selected」，
  选中枢纽后不相邻的星点压到 `.12` 透明度，子图结构才浮出来。
- **主标签避辉光**：枢纽被选中时辉光半径到 `7.4r`，标签贴在 `r+9` 会陷进白雾里，
  改成 `glow>.95+4`；主标签与枢纽常显标签再垫一层深色圆角胶囊（`roundRect`，
  主标签 0.86 + 暖色描边），白字在任何底色上都能读。
- **验证**：`tests/test_nebula.py` 全通过；Playwright 逐页截图核对 12 个视图，
  并用脚本在 iframe 里扫格点找到 53 度的枢纽节点，确认选中/邻居/常显三类标签不重叠。

### 7.39 侧栏重排 + 图标线性化 + 整页去灰

用户反馈「菜单列表好乱」+「图标参照三张参考图」+「页面不要太灰」。这轮只改视觉，
不动任何入口与业务逻辑。

**为什么觉得乱**：四个分组各画一条横线，13 行菜单被切成碎片；分组标题 12.5px/650
与菜单文字几乎同权重，读起来像 17 个平级标题；「更多能力」还重复了一层二级入口；
选中项用「蓝底 + 左蓝条 + 蓝字」三重强调，四处在闪；图标混着实心 house 与细线图标。
逐条改掉：

- **分组只靠小标签 + 留白**：`.nav-sec-title` 降到 11px/600/#7A8089，
  去掉 `border-top`，组间距靠 `padding-top:16px`。
- **删掉「更多能力」**：12 个目的地本来就全部可见，弹层是纯重复。
- **行高 32px、行距 1px、圆角 9px**：行距 0 时十几行会粘成一条灰带。
- **选中态改中性浅灰**（`#ECEEF1` + 深色文字 + 图标同色），与参考图 3 一致；
  蓝色只留给「导入」「安装」这类主操作。
- **图标统一** `Material Symbols Rounded`：18px、`wght 380`、`FILL 0`、颜色 `#5C626B`；
  换了 5 个语义更直白的图标（文档 `description`、知识管理 `inventory_2`、
  决策 `balance`、企业集成 `extension`、平台生态 `apps`、系统管理 `settings`）。
- **知识库行不再把「· 5 篇」塞在名字后面**，改成和其它行一致的右侧计数（`p::after` 注入）。
  弹层标签比普通行多套一层 div，不显式 `flex:1` 会被算成内容宽度，「5 篇」直接被裁掉。
- **账号行做成白卡**：46px 高、圆角 12、细边框，头像改圆形 30px，对齐参考图 2。

**去灰**（不是加白，而是把灰的来源逐个换掉）：

- 侧栏从 `#F4F4F7` 渐变灰底改纯白；外壳 `rgba(255,255,255,.94)` 改 `#FFFFFF`；
  页面底色 `#F5F5F7→#EFEFF3` 改 `#FCFCFD→#F4F4F7`。
- 分段 Tab 的灰色轨道直接去掉，改成参考图 4 的「透明底 + 浅蓝选中胶囊」（`#EAF2FF`/`#0A66D6`）；
  首页文件类型 Tab 的白底浮块同理改为浅蓝。
- 次要文字整体提一档对比：`--mx-label-2` `#6E6E73→#5C6169`、caption `#8A8F98→#757B85`、
  `.panel-sub` `--mx-label-3→#7B818B`、`.stat-sub`/`.ws-stat-note` 同步加深。
- 平台生态 6 个指标从 6 列（每张 ~120px，说明挤成一行）改 3 列两行。

**窄栏自适应**：助手打开后中栏只剩 447px，4 列指标卡把「167.8 KB」截成「167.8…」。
补一条容器查询 `@container (max-width:620px){ .ws-stats{2 列} }`——按中栏自身宽度判断，
与窗口宽度无关。

**验证**：`test_ui_playwright` 40 项（新增「入口全部直接可见」「无重复更多能力」
「分组不再画横线」「选中项中性灰块」「行高 32px」）；全量 27/27。截图核对首页、
知识管理（含助手打开/收起的 447px 窄栏）、平台生态、AI 能力中心、侧栏图标轨。

### 7.40 指标卡 / 列表重排 + 过渡补间

接着 7.39 的截图继续收口：这次不动结构与入口，只把「看起来乱」的几处版式和第二眼
才发现的溢出修掉，同时把全站交互的缓动统一。

- **指标卡重做**：底部那四条 4px 进度条删掉——「总大小」的进度条没有任何含义，
  四条粗细不一的横线放在数字下面只会被读成下划线。改成「20px 图标胶囊 + 标签 /
  数值 / 注释」三段式，数字 19~23px（`clamp(17px,4.4cqw,23px)`），大小数值与单位分开排
  （`164.1` + 小号 `KB`）。图标不再用 `▤ ✓ ▲ ◫` 四个字符（不同字体下字重基线全不同），
  也不用内联 SVG——**`st.html` 会过滤 svg**，改走 Streamlit 已加载的
  `Material Symbols Rounded` 连字（`description / check_circle / warning / database`）。
- **文件类型 Tab 收成内容宽度**：原来四个按钮平分四列，选中块被拉成 110px 长条，
  四个数字之间空得能跑马；现在 `flex:0 0 auto` + 靠左排成一条胶囊。
- **顶栏按钮不再拉满整列**：「新建文件夹」曾占 151px 的白条，比面包屑重得多；
  改成内容宽度并靠右聚拢（122 / 80px）。
- **列表改定宽网格**：窄栏下虽然隐藏了「大小 / 更新于」，剩下 5 列仍按原比例分，
  文件名只有 160px、状态与操作之间空一大截。改成
  `22px / minmax(0,1fr) / 40 / 66 / 80` 的 grid，文件名回到 191px；
  宽屏（>560px）仍保留完整 7 列，文件名占比由 32% 提到 39%。
- **行高统一 54px**：带标签的 2 行与不带标签的 1 行原本是 58 / 41px 交替，列表会「跳」；
  改 `min-height:54px + flex 居中`。同时行悬停加底色 + 内描边，三个图标的悬停色按语义
  分开（预览蓝 / 版本中性 / 删除红），不再一律变红。
- **首屏溢出**：上传区原生 `min-height:146px`，把 5 份文档的分页条挤出可视区
  （`scrollHeight 863 > clientHeight 838`）。改成横向条带（图标 + 两行文案，80px），
  配合 `@media (max-height:820px)` 的纵向紧凑档，1440×900 与 1366×768 都能整屏放下。
- **弹层不再被裁**：侧栏「知识库 / 筛选与状态」弹层比一屏还高，底部删除按钮直接被窗口切掉；
  统一 `max-height:min(58vh,560px)` + 内部滚动。弹层里的类型/标签子项去掉逐个描边，
  改成透明行、计数靠右（需要从 button 到段落逐层撑满，否则伪元素推不到右边）。
- **过渡动画**：可交互元素统一 `.18s cubic-bezier(.22,1,.36,1)`；视图切换去掉 0.996 缩放
  （12px 中文在缩放期间会发虚），只保留 8px 上浮；助手栏新增右滑入；弹窗淡入上浮；
  导航去掉 hover 的 2px 位移（整栏一起晃会显毛躁），只留按压缩放。所有动效仍受
  `prefers-reduced-motion` 控制。

**踩坑**：CSS 注释里写了 `svg` / `p` 这类标签名，`st.html` 会把它当标签解析，
整段 `<style>` 被丢掉——页面直接退化成 Streamlit 默认样式。已在
`test_ui_playwright` 里加静态守卫：`CUSTOM_CSS` 除 style 开闭标签外出现任何 `<` 就 FAIL。

**验证**：`test_ui_playwright` 41 项（新增 CSS 尖括号守卫；选中态断言改为浅蓝块 +
近黑文字）、`run_tests.py --quick` 21/21。截图核对 1440×900、1366×768、1920×1080、
侧栏图标轨、筛选弹层、工作区 + 问助手三栏。

### 7.41 星云改成「无光晕的颗粒星尘」，首页窄中栏不再截断

用户给了两张深空星云参考图（每个类型是一团有颜色的星尘、中心亮星、团与团之间
是发丝细网），并指出首页「内容没居中、显示不全」。这轮只动这两块。
后续又按实机截图收了两处：**节点不要光晕**、**配色换成更舒服的一组**。

**星云视觉**（`src/nebula.py`）：

- **星尘团**：每类型一团，由四个偏移亚团 + 幂律半径分布生成 5600 颗粒子，分三层——
  尘埃（小、暗、铺底）、主颗粒（类型色本身）、亮点（只出现在团心附近），亮度再按到团心
  的距离衰减（边缘压到三成），放大看是一团云而不是铺满屏的彩纸屑。整团预渲染成
  1024px 离屏精灵，每帧只按投影位置 `drawImage`，转动时星云跟着实体一起转。
- **不做光晕**：节点原本套一张 `5.6~7.4r` 的径向渐变精灵、团心再叠一层 384px 辉光，
  在 155 实体的大图上直接糊成五团白斑。现在节点只有实心点 + 白色高光 + 选中时的
  1.2px 细环；团心改成 40~86px 的小星星（四道 1px 细芒 + 白点 + 同色细环），
  星尘精灵里那层同色雾也去掉了——亮是白点给的，不是一圈雾。
- **节点不随缩放变大**：节点屏幕半径封顶 5.4px（稀疏图 9px），滚轮拉近只放大节点之间的
  距离；节点层也从 `lighter` 换成普通混合、近乎不透明，否则拉近后每颗都是一个半透明
  的彩色大圆盘，边缘柔、中心白点，看着又是一颗「光球」。半径 > 3.4px 时补一圈 1px 暗边，
  同类节点挨在一起也分得清边界。
- **配色**：试过「暖橙 + 品红」「低饱和冷色」「中间调」几版后，最终用接近纯色的高彩度值——
  红 `#FF0000`（标准红）、橙红 `#FF5A17`、蓝 `#2E7BFF`、亮紫 `#A21CFF`，其余类型取色相错开 20°
  以上的颜色（青 `#00B8F0` / 青绿 `#00D8A0` / 玫粉 `#FF6FB5` / 靛紫 `#5B4BFF` /
  金 `#FFC400`）。中间调的颜色在黑底、半透明叠色下会被洗淡，用户反馈是「红不红、
  紫不紫、蓝不蓝」；节点因此也改成不透明实心画，白心收到 .22r。
- **背景板**：不再只是「黑底 + 一把同亮度星点」。先用 5200 颗高斯散开的微粒堆一条斜穿
  画面的银河带（粒子堆的，不是渐变，放大是颗粒），再分三档星场——密集暗星铺深度、
  中等星做纹理、少数亮星只带一圈极短柔光（早先画过十字芒，6px 的十字在黑底上像定位
  标记，去掉了）。画布强制至少 2 倍超采样（`DPR = min(2.5, max(2, devicePixelRatio))`），
  1x / 1.25x 缩放的屏上文字和点也不再发虚。
- **连线按源类型上色**：早先统一用冷白，同一片区域几十条线糊成一张灰网；现在取源实体
  的颜色、透明度 .34~.46，网会跟着星云分色，结构更清楚。
- **团簇细丝**：类型重心两两之间画一条低透明度的二次曲线，「网」的感觉来自它，
  而不是把实体关系线加粗。
- **留白按团算**：`fit()` 的左右内边距改成 `max(56, W*5%)`，雾贴到画布边会被切成直边。
- **性能**：整屏加色混合很贵，投影中心已经转出画面的团直接跳过合成；
  星尘 / 团心两套精灵都进 `spriteCache`，静态画面仍然只画一帧。

**首页版式**（`app.py`）：

- **筛选行不再被截**：中栏窄于 520px 时（110% 缩放的 13 寸屏、助手栏展开），
  搜索 + 两个下拉 + 刷新挤一行会把「全部类型 / 全部状态」读成「全部类 / 全部状」。
  这一档改成定宽网格 `1.1fr / 78px / 78px / 30px`，下拉各保 78px。
- **首屏不再切掉分页条**：可用高度 720 左右时（110% 缩放的 768 屏）再压一档纵向尺寸
  （指标卡内边距、上传条 58px、行高 46px、右栏头 28px 按钮），文件列表的分页条与
  右栏输入框都回到首屏，不再被窗口下沿裁掉。
- **中栏留白左右同宽**：`@media (max-height:820px)` 里把中栏内边距从 18px 收到 16px，
  与卡片内边距同一节奏，整列不再看起来偏右。

**验证**：`tests/test_nebula.py` 82 项全通过；无头浏览器截图核对 1291×796、1170×720
两档首屏（分页条 / 输入框 / 筛选行均完整），星云另用 `scripts/preview_nebula.py`
导出静态页逐版对比参考图，并按 160 实体规模单独出图确认无光斑。

### 7.42 结构层按 GB/T 1.1 拆成「章 / 条」，不再一律叫「章节」

原先本地抽取只有三类：文档（文件名）、章节（标题）、概念（《》【】与全大写代号）。
GB/T 1.1—2020 对标准化文件的层次是有明确规定的：**部分 → 章 → 条 → 段 → 列项**，
章是内容划分的基本单元，条是章内有编号的细分（最多五层），段和列项不单独编号。<RichMediaReference>["http://www.gsis.org.cn/image/20230605/04.pdf"]</RichMediaReference>
所以「80 个章节」其实是把两个层级压成了一类，图上自然看不出文档的树。

- **判定规则**（`src/kg.py` 的 `_section_kind`）：`第X章 / 第X部分 / 一、 / 「3. 服务要求」 /
  「2 范围」` 判为 `章`；`第X条 / 2.1 / 2.1.3 / （一）/(1)` 判为 `条`；识别不出编号的标题
  落到 `章节` 兜底——宁可粗一点，也不把标题猜成别的层级。
- **父子关系**：`文档 → 章`、`章 → 条` 用「最近一次出现的章」推父子，标题平铺时也能还原
  文档树；相邻只连同一个父节点下的同级（2.1 不会连到上一章的 1.2）。
- **配色**：`章` 红 `#FF0000`、`条` 橙红 `#FF5A17`、`文档` 蓝 `#2E7BFF`、
  `概念` 亮紫 `#A21CFF`，其余类型（人物 / 组织 / 地点 / 产品 / 指标 / 事件 / 条款）
  继续用色相错开的色板；`app.py` 的 `_KM_COLORS` 同步补了 `章` / `条`。

**注意**：已有的知识库要重新点一次「本地构建图谱」，旧图里的「章节」才会变成 `章` / `条`。

### 7.43 星云拖动改到「跟手」：轻量帧 + 帧内零分配

用户反馈「星云拖动要丝滑顺手」。原先每收到一次 `pointermove` 就直接 `draw()` 一整帧，
Windows 上触摸板/鼠标一轮事件常在同一帧里来 2~4 次，等于把同一帧画了三四遍，
表现为拖动时一顿一顿、松手还要追一下。

- **事件层只改状态**：`pointermove` 不再直接绘制，只更新相机/位置并 `schedule()` 交给
  `requestAnimationFrame`，一帧最多画一次；`setPointerCapture` 包了 try/catch（某些
  WebView 版本对已释放的指针会抛异常，一抛就整条拖动链路断掉）。
- **画布矩形缓存**：`rectCache` 只在 resize/进入视图时取一次，不再每次 move 都
  `getBoundingClientRect()`——那个调用会强制同步布局，是拖动顿挫的主要来源。
- **轻量帧**：拖动/惯性期间省掉关系线的外扩描边层与标签阴影，松手 180~200ms 后
  自动补一帧完整画质（`liteUntil` + `liteTimer` 双保险），肉眼只有一点点差别。
- **帧内零分配**：关系线的颜色在建图期算好（`edge.col` / `edge.colSoft`），
  透明度折进 `globalAlpha`，不再每帧拼 `rgba(...)` 字符串；两端同在画面外的边、
  画面外的节点直接跳过。
- **惯性收尾**：`spin` 上限 ±0.02/帧、每帧衰减 .94，松手会自然滑一段再停，不是「一松就死」。

**验证**：`tests/test_nebula.py` 82 项、`tests/test_knowledge_mgmt.py` 51 项、
`tests/test_advanced_rag.py` 79 项全通过；对比改动前后同参数截图（1220×780、30 实体）
逐像素平均差 < 0.0001，说明只改了性能没改观感；另用合成 `pointermove` 持续拖动截取
中途帧，确认轻量帧下标签与外扩线缺失但画面完整、无报错。

### 7.44 「全部文档」页收口：图标不裁、状态对齐、分页贴底，实体类型补齐

用户截了列表页说「图标没对齐、显示不全、下面留一片空白」，又说星云图例里的
「产品 / 指标 / 人物 / 组织」自己一个都没有。两件事分别处理。

**列表页**（`app.py` 的 CSS）：

- **操作列不再裁**：窄档网格的操作列从 80px 放到 96px，三个 24px 图标间距 4→5px。
  80px 时三颗图标正好顶死列沿，窗口再窄一点第三颗（删除）就被切掉半颗。
- **「操作」表头对齐**：表头文字右缩 2px，和图标右沿落在同一条竖线上。
- **状态胶囊回中线**：`.pill` 原来是 inline-block，按基线排会整颗下坠约 10px，
  同一行里「类型」「操作」都在行中线上，只有状态偏低。改成 `inline-flex` 并把
  外层 stHtml 收成 flex 行，才和图标同高。
- **上传提示不再被切**：`单文件 ≤ 20MB` 那行原来被右沿切掉半截，文案压成
  「PDF / Word / TXT / MD / Excel / 图片 / CSV · 单文件 ≤ 20MB」，并允许换行居中。
- **分页条贴底**：中栏改成纵向 flex，最后一项是分页条时 `margin-top:auto`，
  分页条落到面板下沿并加 1px 分隔线——空白落回列表区，而不是吊在分页条下方。

**实体类型**（`src/kg.py` 的本地抽取）：原来只有 文档 / 章 / 条 / 章节 / 概念，
图例自然只有三四种颜色。新增几条**高置信**规则，全部本机跑、不调模型：

- **型号**：带连字符的字母数字代号（`JBN-CK-GTGP`），以前一律混进「概念」。
- **指标**：比较符 + 数值 + 单位（`≥ 90%`、`不低于 500cd`）。
- **产品 / 组织**：只认「品牌 / 型号 / 软件名称 / 产品名称 / 设备名称 / 系统名称」
  这类字段冒号后面的值，不做自由文本猜测——中文没有词边界，正则一放宽就会把
  「成功后写入平台」当成产品名。
- **条款**：标准号（`GB/T 1.1-2020`）。

默认库重建后是 **7 类 165 实体 / 293 关系**（概念 43、章 35、型号 33、条 26、
章节 19、文档 5、产品 4）。人物 / 事件 / 地点 / 机构全名仍要靠模型抽取
（图谱页「数据来源与隐私」勾选，并需 `GRAPH_REMOTE_EXTRACTION_ALLOWED=true`）。

**验证**：`tests/test_knowledge_mgmt.py` 57 项（新增 `[3f]` 型号/指标/产品/条款/品牌
六条断言）、`tests/test_nebula.py` 82 项、`tests/test_advanced_rag.py` 79 项全通过；
1291×796 与 1100×800 两档用 Playwright 实拍中栏，核对图标右沿、状态基线、
上传提示整行可见、分页条贴底。

### 7.45 星空背景改到「设备像素」上画，星点不再糊成灰雾

用户放大截图说「背景的星空要高清一些」。原因是背景烘焙一直在 CSS 坐标里画：
暗星半径 0.18~0.6px、银河带粒子 0.22~0.94px，在 2 倍屏上每颗星不到 1 个设备像素，
抗锯齿把它们抹成一小团半透明灰雾——放大看就是一片噪点，没有「星」的形状。

- **银河带**：切到设备像素坐标，粒子按设备面积给（上限 26000），单颗只用 1px
  `fillRect` 落点，亮度压到 .03~.12；远看是雾、近看是颗粒，不再是软边圆斑。
- **星场四档**：1px 暗星约 8000 颗铺深度（.07~.29 透明度）、2px 中星做纹理并带
  一圈 2.3 倍半径的极淡辉光、亮星用径向梯度铺短柔光再压一颗纯白实心核、
  亮星周围补 1px 微尘。颜色混入少量暖白（#FBEFD8），不全是冷白。
- **不做十字芒**：6px 十字在深色底上像定位标记，这一版仍然只留柔光。

背景是一次性烘焙，粒子数翻几倍也不影响拖动帧率（前景画布仍只 blit 一张位图）。
**验证**：`tests/test_nebula.py` 82 项通过；1 倍 / 2 倍屏各出一张图逐块核对，
2 倍屏下每颗星都是 1~2 个实心设备像素。

### 7.46 12 个菜单页的版式收口：工具栏三段、指标卡等高、动作按钮成组

用户说「所有的菜单页面都要优化一下布局，还有那个问助手应该是放在右上角的」。
量了一遍几何，问题都能量出来：

- **问助手不在右沿**：`view_bar` 是 324..1260（宽 936），三列各 301px，按钮画在
  自己那列的最左边（x=959..1055），离内容区右沿整整 205px，中间靠左还空着一大片。
  改成 `[0.88, 5.5, 0.95]`，末列用 `:has(.st-key-view_assist_toggle)` 收成
  flex 右对齐，按钮 right 现在等于 1260，和内容右沿严丝合缝。
- **标题居中、其它全左对齐**：副标题、标签页、卡片都从左沿起排，只有标题在中间，
  每页顶部看着都「歪一格」。标题统一左对齐，紧贴「返回知识库」右边（x=442）。
- **助手打开时（中栏 447px）**：返回键被压成「返…」、`开始图推理` 被压成
  `开始图…`。返回键那格给到 130px；页面主按钮从 `use_container_width=True`
  改成内容宽度（Streamlit 1.67 的默认就是 `width="content"`）。
- **指标卡不等高**：一组 8 个指标里，带进度条那张会把整行撑高 12px，另一排就矮
  一截。`.ws-stats` 行高统一 `1fr`，进度条 `margin-top:auto` 压到卡片底。
- **段落抬头挤成一行**：`.ws-lead` 原来是 flex 单行 + ellipsis，说明一长就截成
  「…」；改成标题一行、11.5px 灰说明一行，允许换行。
- **动作按钮松散**：企业集成「保存配置 / 测试连通」之间 90px、AI 决策两个按钮
  54px。统一放进 `st.container(horizontal=True, gap="small")`，按内容定宽、间距 12px。
- **加粗小标题压住说明**：`p:has(> strong:only-child)` 的 `-2px` 负边距已改正常
  下边距，再给紧随的说明留 2px 呼吸。
- **孤儿卡片**：插件市场正好 3 个条目，两列排会让右下空一格；`_eco_grid` 在
  `len(items)==3` 时改三列。
- **短页面的留白**：前沿 RAG / Agentic 面板补了「跑完会得到什么」的空态；
  生产化中心从一句灰字换成三步引导卡（init → run → --assert），都是真实入口。
  这只能让空白处有内容可读，内容本来就少的页面不会因此被填满。

**验证**：12 页逐页截图复核，`page_geo.py` 量到 问助手 right=1260、标题 x=442；
助手打开态再量一次，返回键 91px 完整显示；`tests/test_knowledge_mgmt.py` 57 项、
`tests/test_nebula.py` 82 项通过。

### 7.47 右栏助手面板按 Apple HIG 重做：两块同款分段控件拆开、建议行不再像「跳出」

用户贴了右栏截图：「这个界面看起来太乱了，图标一眼看起来很拒绝的感觉」，并让参考
`tzzs/apple-design-skill`。读完那份 README 与 principles / materials-color /
typography-symbols 三篇参考，落地的是几条可执行的原则：只留一个强调色
（`#0071E3`）、图标一律单色线性、分隔用发丝线（`rgba(60,60,67,.07~.10)`）、
控件不套边框、层级靠字号和灰度而不是靠底色、少用 emoji。

对照截图逐条找「乱」的来源：

- **两块同款灰药丸上下叠着**：上面「助手 / 详情」、下面「问答 / 技能 / Agent /
  工作流」长得一模一样，还都在顶部，视线不知道先看哪。面板切换收成右上角 24px
  的小分段（白底浮起一块），模式切换改成「文字 + 选中项蓝色下划线」的 tab，
  两块的形状彻底区分开。
- **建议行的 `↖` 读起来像「跳出」**：`north_east` 在外链语义里是「离开当前页」，
  放在「你可以试试」下面像在劝你别点。换成 `chevron_right`，并去掉边框，四行
  建议用发丝线分隔，读起来像原生列表。
- **`⚠️` 和大段彩色的 👍👎**：问候语里的警告符号换成纯文字；引用的赞踩换成
  `thumb_up / thumb_down` 两个单色图标，并且从两列各 8% 宽（中间空一大段）
  改成 `st.container(horizontal=True, horizontal_alignment="right")`，两个图标
  真正相邻、贴着右沿。
- **抬头三个 30px 描边方框**：换成 28px 无边框幽灵按钮，只留图标。
- **引用开关是近黑实心块**：打开态改强调蓝，轨道高度压到 18px，跟右侧那行
  「基于知识库内容作答，逐句标注出处」同一条基线。
- **技能胶囊一排 8 个 emoji**：标签去掉 emoji 与长名，`radiogroup` 单行横向滚动
  （原来会换行成两排），右端加 20px 渐隐蒙版，暗示还能往右滑。
- **助手消息套白卡气泡**：页面是浅灰的，再套一层白卡就是盒套盒。助手消息改成
  无边框纯文本，只有用户消息保留浅灰气泡（蓝底白字太抢眼，也一起换掉了）。

**踩到的坑**（都是 CSS 权重，不是逻辑）：

- `div.st-key-chat_area [data-testid="stButton"] button`（0,2,1）压过
  `div[class*="st-key-cite_row_"] button`（0,1,1）。补一层 `.st-key-chat_area`
  变同权重，再靠位置更靠后生效。
- 旧的 `div.st-key-mode_bar div[data-testid="stButtonGroup"] button`（0,2,2）
  压过新的 `button[data-variant=...]`（0,2,1），tab 一直是 26px 灰胶囊；删旧块才好。
- `st.pills` 的外壳是 `div[data-testid="stButtonGroup"]`，真正排按钮的是里面的
  `div[role="radiogroup"]`。只给外壳设 `flex-wrap:nowrap` 没用，必须写在 radiogroup
  上；胶囊的灰底也来自 radiogroup 容器，不是按钮。
- 面板切换靠父级 `justify-content:flex-end` 推不到右边：那层默认是**纵向** flex，
  `flex-end` 只会把它压到底部。补 `flex-direction: row` 才真的靠右。
- 标签页在窄列（助手打开，主区 399px）会被硬切：`div[role="tablist"]` 自己虽然
  `overflow:auto`，但宽度被内容撑到 433px，滚动条永远出不来。补
  `width:100% !important` 后，Streamlit 自带的翻页箭头才露出来。

**验证**：1291×796 下截四态（默认 / 对话 / 技能 / 详情），并用 `getComputedStyle`
量胶囊底色（白底 + 1px 发丝边）、面板切换 rect(1180..1245, y=28..52)、tablist
`scrollWidth > clientWidth` 时箭头出现。`tests/test_nebula.py` 82 项、
`test_knowledge_mgmt.py` 57 项、`test_advanced_rag.py` 79 项全部通过；
`py_compile app.py src\kg.py src\nebula.py` 无报错。

### 7.48 上一版回修：消息框补回来、tab 去掉椭圆、技能全显示、工具行重排

用户拿四张截图逐条指出没改好。四处问题都出在同一类原因上——**样式被更靠后的
旧规则接管**，以及**用裁剪去掩盖宽度不够**：

- **对话的方框不见了**：7.47 把助手消息改成无边框纯文本，在白底页面上和状态行、
  输入框糊成一片。恢复成白卡片 + 1px 发丝边（`rgba(60,60,67,.09)`）+ 圆角 12，
  用户消息仍是浅灰底；「刚刚 / 检索已改写为…」这些元信息留在卡片外面。
- **「问答」选中态是个椭圆块**：上一版以为已经改成下划线了，实际文件更靠后的
  「iOS 分段控件」块还在用 `div.st-key-chat_col [role="radiogroup"]` 给**右栏所有**
  radiogroup 铺灰轨道、给选中按钮套白胶囊 + 阴影，模式 tab 和技能胶囊全被它接管。
  选择器收窄到 `.st-key-panel_switch` 后，模式 tab 只剩 `inset 0 -2px` 的蓝色下划线，
  技能胶囊也真正变成白底细边。
- **技能那一排显示不全**：上一版用「单行 + 横向滚动 + 右端渐隐」，在 415px 宽的栏里
  第 7 个胶囊被从中间切开，看着像坏了。改成 **4 列网格**：7 个技能排成 4 + 3 两行，
  全部可见且两行宽度对齐。多出的这一行由 Python 侧让位（`mode == "技能"` 时
  `st.container(height=490)`，其它模式仍是 520），底部输入框不会被顶出可视区。
- **工具与权限那一列不像排过版**：原来是 `st.columns([1, 0.3])` + `use_container_width`，
  按钮被拉到 80px 宽、名字和按钮中间空一大段，一屏全是「停用」。改成一行一个工具：
  左边等宽字体的工具名 + 一个 10.5px 的权限小标签（只读 / 写文件 / 访问外网），
  右边贴边一个 24px 次要按钮，行与行之间一条发丝线，分组抬头带条目数。
- **工作流空态「漆黑一坨」**：`theme.primaryColor` 是 `#26292E`，那条
  `type="primary"` + `use_container_width=True` 的「新建工作流」就是一整条近黑横条，
  还压在欢迎语上面。换成两行说明（标题 + 一句灰字）+ 内容宽度的次要按钮。

**验证**：四态重新截图；`tab_sel.py` 读到选中 tab 的 `box-shadow` 只剩
`rgb(0,113,227) 0px -2px 0px 0px inset`、`border-radius: 0`；工具面板逐段截图
确认 7 个分组、16 个工具都在一屏内可读。82 / 57 / 79 项测试全过。

### 7.49 按《Apple 平台设计规范总结》再收两处：空态的层级、技能胶囊的命中区

用户拿来一份 iOS 26 / Liquid Glass 的规范整理稿（八条原则 + 规格表 + 落地检查清单），
指定两处按它改。落到具体条款上：

- **工作流空态**（对应 §7.1 视觉层级、§9.1 按钮、§8.1 对比度）
  - 原来标题 12.5、说明 11.5 `#8E949D`、按钮和说明只差 10px：三级信息一样重，
    读不出「这是什么 → 为什么 → 该点哪」。
  - 现在标题 13px/600 `#1D1D1F`，说明 12px `#5F656E`（对白底 4.9:1，过 §8.1 的 4.5:1
    小字线），组间距 6px / 14px 用留白分组，不再靠底色。
  - 按钮从 `type="primary"` 改成强调蓝 `#0071E3`、36px 高、内容宽度：§9.1 说「每个视图
    最多一个突出样式按钮，且 Primary 只给非破坏性动作」，建工作流正是这种动作；
    用主题里的近黑 `#26292E` 会变成一条黑横条（上一版的问题），所以这个按钮单独
    覆写成强调色，全局 primary 不动。
- **技能胶囊**（对应 §8.3 控件尺寸与间距、§9.2「避免溢出标签」、§8.1 对比度）
  - 23px 高、5px 间距在桌面端偏小（macOS 控件基准 28×28，带边框元素约 12pt 间距）。
    提到 30px 高、8px 间距，行高与间距都更好点。
  - 之前是「4 列网格」，第二个行的第 4 格空着，看着没排满。改成
    `flex: 1 1 calc(25% - 6px)`：一行正好 4 个，剩 3 个时由 grow 拉齐，两行都顶到
    左右边沿，不再有空格子，也不会有被切一半的胶囊（那正是 7.47 的毛病）。
  - 文字从 `#454B54` 提到 `#3A4048`（9.4:1），选中态 `#0B5FD0` 对 `#EAF2FE` 是 5.6:1。
- **顺带**：输入区那句「基于知识库内容作答 · 逐句标注出处」原来是 10.5px `#A6ACB4`
  （对白底约 2.2:1，明确不达标），改成 11px `#5F656E`；详情面板空态的说明同样提亮。
- 两处增高后由 Python 侧让位：`技能` 472px、`工作流` 506px，其它模式仍 520px，
  底部输入框不会被顶出可视区。

**验证**：`getComputedStyle` 核过胶囊 30px / gap 8 / `#3A4048`，按钮 36px `rgb(0,113,227)`；
两态与默认态重新截图确认输入框、页脚都在视口内；82 / 57 / 79 项测试全过。

> 补记：工作流那一块原来是直接挂在 `chat_col` 上的，而 `chat_col` 自己不带左右内边距
> （`chat_area` / `mode_bar` / `chat_tools_bar` 各自带 16px），所以「还没有工作流」和它
> 下面那个按钮比别的内容整体左移了 16px，贴在栏的左沿上。外面补一层
> `st.container(key="wf_bar")` + `padding: 4px 16px 0`，实测标题/说明/按钮现在都在
> x=769，和消息头像、引用开关、输入框同一条内容线（`chat_col` 是 753）。

## 8. 项目结构

```text
myrag_ai_starter/
├── app_window.py              # 桌面窗口入口：后台起服务 + WebView2 窗口
├── run-window.bat             # Windows 双击启动（桌面窗口）
├── cli.py                     # 命令行入口：终端问答、索引管理、技能与 Agent
├── run-cli.bat                # Windows 双击启动（命令行）
├── app.py                     # Streamlit 入口：页面配置 → 样式注入 → 登录门 → 三栏工作台渲染
├── api.py                     # HTTP 入口薄壳：python api.py 启动；实现在 src/http_api/（兼容 from api import Handler）
├── run-api.bat                # Windows 双击启动（HTTP 接口）
├── check_config.py            # 配置自检（含存储/缓存/监控/评估状态）
├── eval.py                    # 评估命令行：init / bootstrap / run / runs / gate / show
├── run_tests.py               # 统一测试入口：28 套自检汇总 + 退出码
├── requirements-test.txt      # CI 额外依赖（Playwright）
├── tests/_support.py          # 动态端口 / 浏览器探测等公共工具
├── tests/test_routes.py       # 路由表自检：处理函数存在 / 无重复 / 顺序不遮蔽
├── tests/golden/              # Golden Dataset：固定语料 + 标注样本
├── worker.py                  # 独立任务 worker（docker compose 里的 worker 服务）
├── Dockerfile                 # 单镜像：界面 + 接口 + worker 共用
├── docker-compose.yml         # app + worker + PostgreSQL + Redis（+ 可选 caddy）
├── requirements-server.txt    # 服务端额外依赖（psycopg / redis / cryptography）
├── .env.production.example    # 生产部署配置模板
├── deploy/
│   ├── entrypoint.sh          # 等数据库 → 建表建库 → 同起 API 与界面
│   ├── Caddyfile              # HTTPS 网关：自动证书，界面/接口分域名
│   └── backup.sh              # 备份：PG + data 卷打包，按份数轮转
├── test_deepseek.py           # 单独验证模型连通性
├── .streamlit/
│   └── config.toml            # 主题、隐藏调试入口、上传上限
├── scripts/
│   ├── eval_retrieval.py      # 检索评估：纯向量 vs 混合，阈值扫描
│   ├── download_reranker.py   # 准备重排模型（ModelScope / HF，支持续传）
│   ├── preview_nebula.py      # 星云外观预览：导出静态 HTML，配合无头截图核对
│   └── export_openapi.py      # 导出 OpenAPI 3 文档（默认 docs/openapi.json）
├── skills/                    # 技能库：一个技能一个目录
│   ├── doc_summary/skill.json       # 文档总结
│   ├── doc_compare/skill.json       # 文档对比
│   ├── kb_qa/skill.json             # 知识库问答
│   ├── report_generation/skill.json # 报告生成
│   ├── info_extract/skill.json      # 信息抽取
│   ├── entity_extract/skill.json    # 实体关系抽取（知识图谱，输出 JSON）
│   └── kb_summary/skill.json        # 知识库总览摘要（跨文档归纳）
├── src/
│   ├── config.py              # 配置与环境变量
│   ├── bootstrap.py           # 解释器自举：自动切到 .venv
│   ├── term.py                # 终端 UTF-8 与彩色输出
│   ├── db.py                  # 业务数据：PostgreSQL / SQLite 双后端（薄封装）
│   ├── migrations.py          # 版本迁移：schema_version / 有序 up-down / 审计 / 失败可见
│   ├── telemetry.py           # 模型调用流水：延迟 / TTFT / Token / 费用 / 链路号
│   ├── tracing.py             # 链路追踪：contextvar，一次请求一个 trace_id
│   ├── logging_setup.py       # 分文件轮转日志 + 未捕获异常兜底
│   ├── kb.py                  # 多知识库：注册表、切换、目录与删除
│   ├── document_loader.py     # 解析 → 带页码/章节/层级/模态的块（PDF/DOCX/表格/OCR/图片理解）
│   ├── structure.py           # 结构识别：PDF 字号 → 标题层级，DOCX/MD 样式
│   ├── ocr.py                 # 本地 OCR + 版面还原（rapidocr-onnxruntime）
│   ├── vision.py              # 图片内容理解（OpenAI 兼容多模态接口，带缓存与降级）
│   ├── chunker.py             # 五种切片策略（段落 / 标题 / 句子 / 窗口 / 表格）
│   ├── text_utils.py          # 文本清洗与 Markdown 表格构造的唯一实现（转义/空白/大表切分）
│   ├── vector_store.py        # Embedding 单例、Chroma、指纹（含解析配置）、索引导入导出、显式 kb_id
│   ├── retrieval_result.py    # 统一检索协议：RetrievalResult / RetrievalResponse / parse_result
│   ├── retriever.py           # 混合检索（向量 + BM25 + RRF）+ 重排
│   ├── advanced_rag.py        # 高级 RAG 编排：自适应 / 图谱 / CRAG / Self / Agentic / 父子 / 分层 / 多模态
│   ├── knowledge_ops.py       # 智能运营：缺口 / 冲突 / 过期 / 自动更新 / 重复 / 质量 / 反馈
│   ├── integrations/          # 企业集成：企业微信 / 钉钉 / 飞书 / 邮件 / 数据库 / 业务系统 / MCP
│   ├── decisions/             # AI 智能决策：规划 / 协作 / 跨库 / 分析 / 建议 / 审批
│   │   ├── planner.py         #   目标 → 带依赖任务图（模型 JSON + 规则兜底 + 补救）
│   │   ├── collab.py          #   黑板、同层并行、工作流与工具节点执行
│   │   ├── roles.py           #   七个角色：规划 / 检索 / 分析 / 审计 / 撰写 / 顾问 / 审批
│   │   ├── evidence.py        #   取证准入：余弦 + 实词覆盖，不被重排绝对阈值误杀
│   │   ├── crosskb.py         #   分库取证 + 共识 / 独有 / 口径冲突对账
│   │   ├── analytics.py       #   CSV/XLSX 与证据数字的统计、报告、图表数据
│   │   ├── advisor.py         #   建议卡：影响×置信度÷成本排序，带出处
│   │   ├── approval.py        #   审批工单：风险分级、自批拦截、一次性凭据
│   │   ├── store.py           #   运行快照 / 工单 / 事件流水
│   │   └── llm.py             #   可降级的模型调用（无 Key 返回空串）
│   ├── ecosystem/             # 平台生态：四类市场 + 开发者平台 + 多租户 + 订阅计费
│   │   ├── market.py          #   插件/技能/Agent/知识库模板，安装与卸载
│   │   ├── developer.py       #   开发者审核、应用、Key、Webhook、OpenAPI
│   │   ├── tenant.py          #   租户归属（叠加在 access 之上）+ 计量
│   │   ├── billing.py         #   套餐、订阅、估算账单、可选配额
│   │   └── store.py           #   记录原子落盘 + id 校验 + 审计流水
│   ├── frontier/              # 前沿 RAG：图谱 / 自主检索 / 评估 / 多模态 / 多智能体
│   │   ├── graphrag.py        #   社区发现 + 多跳简单路径 + 跨文档结论
│   │   ├── agentic.py         #   检索决策轨迹（查不查/查哪/重检/工具/停止）
│   │   ├── evaluation.py      #   评估 → 诊断 → 建议 → 补丁台账
│   │   ├── multimodal.py      #   文/表/图/图表/音/视统一解析成 blocks
│   │   ├── swarm.py           #   Agent 消息传递、辩论、加权投票
│   │   └── store.py           #   运行快照 + 事件流水（原子落盘）
│   ├── query_rewrite.py       # 追问改写（LLM + 规则兜底）
│   ├── ingest.py              # 导入、去重、增量更新、重建；挂版本/摘要钩子
│   ├── versions.py            # 文档版本：快照、编号、对比、回滚、清理
│   ├── summaries.py           # 自动摘要：单文档 + 知识库总览，带缓存
│   ├── kg.py                  # 知识图谱：抽取、构建、搜索、邻居、统计
│   ├── memory.py              # 长期记忆：按用户隔离的抽取 / 召回 / 注入 / 管理
│   ├── workflows.py           # 工作流引擎 + 节点流程图 / 对比视图渲染
│   ├── chats.py               # 对话历史：续聊 / 搜索 / Markdown / JSON 导出
│   ├── rag.py                 # 检索 + 多轮上下文 + 流式生成
│   ├── skills.py              # 技能加载、模板替换、按策略组织上下文
│   ├── auth.py                # 用户、角色、登录会话（pbkdf2 + token）
│   ├── access.py              # 知识库 ACL：owner / 成员 / 可见性，唯一的权限判定处
│   ├── api_keys.py            # API Key：哈希落盘、scope、过期、轮转、用量
│   ├── api_usage.py           # HTTP 调用统计：归一化 / 流水 / 聚合 / 裁剪
│   ├── usage.py               # 用户使用量聚合 + 配额（软告警 / 硬拦截）
│   ├── rbac.py                # 功能级 RBAC：角色 → 能力点映射
│   ├── log_viewer.py          # 系统日志查看：轮转历史 / 筛选 / 搜索
│   ├── evalkit.py             # 评估：分级 NDCG、引用句支撑、幻觉风险、批次落库
│   ├── faithfulness.py        # 可信度：逐句证据对齐 / 数字一致性 / 幻觉检测
│   ├── resilience.py          # 高可用：模型熔断 / 故障转移 / 手动复位
│   ├── backup.py              # 完整备份：manifest sha256 / 版本兼容 / 异机恢复 / 回滚
│   ├── ratelimit.py           # 令牌桶限流（Key / 用户 / IP）
│   ├── oplog.py               # 操作日志（JSONL 轮转）
│   ├── cache.py               # 问答缓存（SQLite，按库失效）
│   ├── jobs.py                # 后台任务：批量导入 / 重建 / 删除，带进度
│   ├── models.py              # 统一模型适配层：五类能力配置 / 档案 / 任务路由 / 监控聚合
│   └── agent/                 # 插件系统
│       ├── types.py           # 风险级别、ToolSpec、ToolContext、ToolResult
│       ├── registry.py        # 注册中心：校验、超时、审计、权限、并行批处理 + 重试
│       ├── permissions.py     # 权限开关与审计日志（JSONL + 轮转）
│       ├── loop.py            # Agent 主循环：流式工具调用 + 并行执行 + 多步收口
│       └── builtin/           # 内置工具
│           ├── knowledge.py   # kb_search / kb_list_documents / kb_read_document
│           ├── office.py      # excel_write / docx_write / pdf_write
│           ├── web.py         # web_search / web_fetch
│           ├── data.py        # python_exec / sql_query / sql_schema
│           ├── notify.py      # email_send / webhook_send
│           ├── mcp.py         # mcp_list_tools / mcp_call
│           └── skills_tool.py # run_skill
│   ├── http_api/              # HTTP 接口包（原 api.py 按路由拆分）
│   │   ├── base.py            #   HandlerBase：鉴权 / 限流 / 统一响应 / GET·POST·DELETE 分发骨架
│   │   ├── routing.py         #   路由表：方法 + 路径模式 → 处理函数（151 条，可迭代导出）
│   │   ├── openapi.py         #   由路由表自动生成 OpenAPI 3 文档（GET /openapi.json 与导出脚本共用）
│   │   ├── handler.py         #   Handler：各领域路由 Mixin 的组合
│   │   ├── routes/            #   按业务域拆分：meta / knowledge / chat / admin / integrations / decisions / ecosystem / frontier
│   │   ├── payloads.py        #   响应载荷组装（settings / models / profile）
│   │   ├── multipart.py       #   上传表单解析
│   │   └── server.py          #   LoggedHTTPServer + main()
│   └── ui/                    # 界面组件包（原 app.py 按页拆出）
│       ├── components.py      #   版式原语、小工具、flash、dialog_rerun
│       ├── chat.py            #   气泡、引用标注、流式输出、Agent/工作流轨迹、工具面板
│       ├── deps.py            #   登录后才加载的重型依赖（chromadb / openai 等）
│       └── dialogs/           #   各弹窗：preview / task_center / stats / workflow / admin / knowledge / ops / ai_hub / system / integrations / decisions / ecosystem / frontier / production
├── assets/styles/             # 界面样式：app.css（全站主题）、admin.css（管理后台）
├── models/                    # 重排模型（不入库）
├── data/
│   ├── platform.db            # 业务数据（未配 DATABASE_URL 时的 SQLite）
│   ├── knowledge_bases.json   # 旧版知识库列表（已导入数据库，保留作回滚）
│   ├── kb_state.json          # 旧版当前库（同上）
│   ├── kb/<id>/uploads/       # 每个库的原始文件与 documents.json
│   ├── kb/<id>/versions/files/# 历史版本原文副本（回滚用，相对路径登记）
│   ├── chroma/                # 向量库，集合名按库前缀区分
│   ├── auth/                  # 旧版用户/会话/Key + 初始管理员密码
│   ├── logs/                  # 操作日志 + app/error/query/llm 日志 + llm_calls.jsonl
│   ├── cache/                 # 问答缓存（未配 Redis 时的 SQLite）
│   ├── jobs/                  # 任务状态（在 platform.db）+ payloads/ 临时载荷
│   ├── eval/                  # datasets/ 评估集、runs/ 批次结果
│   ├── models.json            # 模型档案
│   ├── agent/                 # 运行时：权限、审计、技能覆盖、MCP 配置、沙箱
│   └── exports/               # Excel / Word / PDF 产物
├── tests/
│   ├── test_isolation.py      # 多租户隔离：四条路径都不能跨租户
│   ├── test_security_isolation.py # 安全治理：缓存/撤权/MCP/IM/并发串库/备份缓存
│   ├── test_storage_governance.py # 存储治理：写入显式 kb_id / 单例并发 / 表格清洗统一
│   ├── test_api_platform.py   # HTTP 平台能力：登录 / Key / scope / 限流 / 日志
│   ├── test_platform_ops.py   # 指标数学 / 数据层 / 缓存 / 任务 / 遥测 / 安全 / 追踪
│   ├── test_knowledge_mgmt.py # 知识管理：版本 / 摘要 / 图谱 / 统计 / 权限 / API
│   ├── test_productization.py # 产品化：RBAC / Key 生命周期 / 调用统计 / 用量 / 日志
│   ├── test_ai_capabilities.py # AI 能力：并行工具 / 模型路由 / 长期记忆 / 工作流图 / 导出
│   └── stress_api.py          # 并发压测：起临时实例，多线程打接口看成功率与延迟
└── requirements.txt
```

## 9. 几个设计决定

**为什么不用 all-MiniLM-L6-v2**
它的最大输入只有 256 token，而 800 字中文切出来是 962 token，约 73% 的内容在编码前就被静默丢弃，且不会报错。换成 bge-small-zh-v1.5（512 token、512 维）后，切片长度同时收敛到 360 字，保证整段都在模型窗口内。

**为什么要相似度阈值**
向量检索永远会返回 top_k 条，哪怕问的是「今天天气」。结果就是模型在无关资料上凑答案。现在低于 `MIN_SIMILARITY` 的片段会被丢弃，一条都不剩时直接提示「没有找到相关内容」，不再调用模型。

**为什么索引要带指纹**
`索引指纹 = hash(嵌入模型 + 切片参数 + 切片逻辑版本)`。换了模型或改了切片长度，旧向量和新向量不在同一语义空间，混用会让答案变得莫名其妙。指纹变了，界面会标「需重建」，点一下就能用磁盘上的原文件重建，不用重新上传。

**为什么还要 BM25**
向量模型擅长语义相近，但对「HT-2024-005」「npm start」「SC-55」这类编号和命令不敏感。实测一组只有编号不同的合同：问「HT-2024-005 金额多少」，纯向量检索的前三名里根本没有目标合同（因为六份合同的向量几乎一样），BM25 直接排第一。
中文没有用 jieba 分词，而是按字二元组建索引——省掉词典依赖，对型号、人名这类未登录词反而更稳。

**融合与重排各管一段**
两路召回用 RRF 融合（只看名次，免去分数归一化）。融合负责「把对的片段捞进候选」，重排负责「把对的片段排到最前」——上面那个合同例子，融合后目标只排到第 3，重排后回到第 1（分数 0.999）。CPU 上单次检索+重排约 0.24 秒。

**重排模型为什么不自动下载**
bge-reranker-base 有 1.1GB，首次提问时静默下载会让界面卡好几分钟，看起来像死机。所以做成：本地有就用，没有就跳过并在界面提示，配合 `scripts/download_reranker.py` 手动准备（支持断点续传，默认走 ModelScope，实测比 HF 镜像快一个数量级）。

**阈值怎么定**
跑 `scripts/eval_retrieval.py`，它会对比「纯向量」和「混合 + 重排」，并扫描不同阈值下的通过率。注意两个阈值都跟文档强相关：同一份测试文档上，`MIN_SIMILARITY` 落在 0.20~0.39 之间都能全对，`MIN_RERANK_SCORE` 则对 0.1 敏感、0.3 以上就开始误杀。**换文档务必重跑一次。**

**去重与增量更新**
文档 id 取内容哈希，所以同一份文件改名重传不会产生重复向量；内容完全一致时直接跳过，连嵌入都不算。同名文件内容变了则删掉旧 id 的向量再重建，只影响这一份文档。重建索引默认只处理指纹不一致的文档，换模型后才需要全量重建。

**追问为什么要改写**
规则拼接（上一问 + 这一问）对「那价格呢」够用，但「它和上一代比呢」这种跨轮指代，规则拼出来的句子仍然不像人话。改成让模型输出一句自包含的问句，检索命中率明显更稳。改写只影响检索 query，送给模型回答的仍是原话；模型超时或报错会退回规则拼接，不会让提问失败。

**为什么删库不会残留**
Chroma 的 sqlite 文件在 Windows 上容易被客户端占用，所以向量库统一放在 `data/chroma`，用集合名前缀区分知识库。删库时先 `delete_collection`，再删上传目录，不碰正在使用的数据库文件。

**技能为什么是配置而不是代码**
一开始的想法是每个技能写一个函数放进 `app.py`，但这样加一个技能就要动界面、动分发逻辑，越用越乱。改成 `skills/<id>/skill.json` 之后，技能只描述三件与代码无关的事：读不读资料、读哪些、按什么格式输出。界面、CLI、HTTP 三个入口读同一份 JSON，加技能不用改任何 Python。用户改过的版本写到 `data/agent/skills/` 而不是覆盖内置文件，升级时内置技能可以放心替换。

**技能和工具为什么要分开**
技能是「流程」，工具是「动作」。总结文档不需要碰系统，只需要一段提示词加上检索来的上下文，这是技能；把结果存成 Excel 要写磁盘，这是工具。分开之后，技能可以零风险地随便加、随便改，工具则必须过权限。Agent 模式就是把两者串起来：`run_skill` 定义步骤，`excel_write` 负责落地。

**为什么默认只放开读写工具**
权限分五级是因为风险不是二元的。读知识库、写本地文件最坏结果是多出一个文件；发邮件意味着内容出了本机；执行 Python 和 SQL 意味着模型能读系统里的任意数据；删库、改配置这类不可逆操作必须单独一档。默认只开前两级，是因为大部分知识库任务到这就够了。`execute` / `danger` 除了开关还要再勾一次「我了解风险」，是故意让这件事多一步——误点一下不会造成后果。

**Python 执行的双保险**
界面里的勾选存在 `data/agent/permissions.json`，是可以被脚本改的；`.env` 里的 `PYTHON_EXEC_ENABLED` 只有手动改文件才能变。两把锁同时打开才真正执行，任何一把关着都直接返回错误。执行本身走 `-I -B` 隔离子进程，带黑名单正则（`subprocess`、`socket`、`os.system`、`shutil.rmtree` 等）和超时。要强调的是：**这不是真正的安全沙箱**，黑名单能挡住误操作，挡不住刻意绕过，跑不可信代码请用容器。

**为什么 SQL 只做只读**
自然语言转 SQL 最容易出事的地方不是语法，是 `DELETE` 忘了写 `WHERE`。所以连接串本身用 `mode=ro`（SQLite URI）打开，语句层面再拦一层写关键字，只放行 `SELECT` / `WITH`。两道加起来，即使模型生成了 `DROP TABLE` 也只是报错。需要写库请走业务接口，不要让模型直接连生产库。

**MCP 为什么不用现成 SDK**
标准库就够：stdio 起子进程、按行收发 JSON-RPC 2.0，`initialize` → `tools/list` → `tools/call` 三步。自己实现的好处是零依赖、能看清每一步在传什么、出问题好排查。代价是只支持 stdio 传输，不支持 HTTP SSE。

**租户隔离为什么放在 get_collection 里**
权限判定最怕「各入口各查一遍」——迟早有人加新入口忘了查。把判定钉在唯一必经之路（拿向量集合句柄）上，界面、HTTP、CLI、Agent 工具、后台任务全都自然受限。代价是每个调用点多一次 JSON 读取，实测在 0.1ms 量级，可以忽略。

**缓存为什么按「库 + 参数 + 模型」做键，而不是按用户**
权限是按库划的：能读同一个库的人，本来就该看到同样的答案。按用户做键会让缓存形同虚设。多轮对话不进缓存（同一问在不同上下文里答案不同），导入 / 删除 / 重建后整库失效——宁可重算也不给过期引用。

**限流为什么三层**
Key 层按创建时设定的 rpm 走，这是给外部系统承诺的服务等级；用户层挡住单个账号的失控循环；IP 层是大容量的安全网，只拦「同一台机器疯狂刷」。三层各一个令牌桶，40 行代码，不需要 Redis。

**业务数据为什么从 JSON 搬进数据库**
JSON 是全文件覆盖写：两个人同时建库会丢一个，多副本部署时更是各写各的。搬进 `src/db.py` 之后，事务、唯一约束、按时间筛选都是现成的。为了让单机零配置仍能跑，默认落 SQLite，配了 `DATABASE_URL` 自动切 PostgreSQL，同一套 SQL 由这层屏蔽方言差异（占位符、`ON CONFLICT`、布尔）。

**监控为什么落 JSONL 而不是直接进数据库**
调用流水是只追加、按时间读、量级远大于业务数据。JSONL + 按大小轮转不需要任何依赖，`tail` 就能看，出问题时不会因为数据库挂了连日志一起丢。等要接 Prometheus 时，再从这个文件读数即可。

**评估为什么用文件名标相关文档**
chunk id 会随切片参数变化，写进评估集等于把数据集绑死在某一版索引上，改一次 `CHUNK_SIZE` 整批标注全废。文件名是人能标的、稳定的。需要更精细时就补 `relevant_chunks`，两者是「或」的关系。

## 10. 当前边界

- 默认单机部署：不配 `DATABASE_URL` / `REDIS_URL` 时用 SQLite + 进程内队列，只适合单实例
- OCR 只认印刷体，手写、低分辨率扫描件识别率有限；无线框、空格错位的表格仍可能退化成文本
- 图片理解是「文本描述进索引」，不是多模态向量：能按描述检索，但相似图不会自动聚类
- 五种切片策略都按字符 / 句子 / 标题边界，尚未做语义切片（按主题聚类切）
- 表格按「首行 = 表头」处理：没有表头或首行是标题行的表会错位，需在 Excel 里补一行表头
- 表格只取单元格的显示值（`data_only`）：公式结果没计算过（文件从未被 Excel 打开保存）会读成空
- 单个工作表最多索引 2000 行，超出部分不参与检索（末尾会说明截断了多少）
- 上传文件未做病毒扫描，仅限制大小
- 全量重建仍会把整个库重算一遍，文档多了会慢；日常增量更新不受影响
- BM25 索引常驻内存，片段数到十万级需要换成独立检索引擎
- 桌面窗口是「原生壳 + 本地服务」，不是编译成 exe；仍需 Python 环境
- 窗口每次打开都是新会话，对话记录不跨次保留
- 若直接关掉 cmd 窗口（而非点窗口的 × ），后台 Streamlit 可能残留；
  下次启动会自动复用该实例，不会报端口冲突
- 首次打开窗口需要等模型加载，前几秒白屏属正常

Agent / 插件相关的边界：

- `python_exec` 是黑名单 + 超时，**不是安全沙箱**，跑不可信代码请用容器
- 只装了标准库驱动，MySQL / PostgreSQL 需要自己 `pip install pymysql` / `psycopg2-binary`
- MCP 只支持 stdio 传输，不支持 HTTP / SSE；子进程随会话结束关闭
- 邮件只能走 SMTP，不支持 OAuth2（Gmail 之类需要单独配置应用专用密码）
- 工具执行是同步阻塞的，一次只跑一个；同一轮里模型请求多个工具会串行执行
- `AGENT_MAX_STEPS` 用满后强制收口，复杂任务可能需要调大，但步数越多越容易跑偏
- Excel / Word / PDF 生成只做基础排版，复杂图表、公式、脚注不在范围内
- 权限配置是全局的，没有按用户或按会话隔离

企业级的边界：

- 业务数据默认落在本机 SQLite（`data/platform.db`），适合单机；多实例需要配 `DATABASE_URL`
  指向同一个 PostgreSQL。隔离判定仍然只在 `src/access.py` 一处
- 限流计数在进程内存里，重启归零；多实例需要外置（Redis INCR 即可，当前未做）
- HTTP 没有现成的注册接口：用户只能由管理员在界面或 `/users` 创建，访客自助注册未做
- 会话 token 走 URL 参数保持登录（`?s=...`），刷新不掉线，但会出现在浏览器历史里；
  桌面窗口模式下不外泄，浏览器部署建议走反向代理加 Cookie
- `AUTH_ENABLED=false` 时 HTTP 接口对**本机所有进程**开放（等同管理员），不要在这种
  模式下监听 `0.0.0.0`

测试与部署的边界：

- 评估的「相关性」以文件名/片段为粒度，同一文件里的无关片段也会被算作相关；
  需要句子级评估就得标 `relevant_chunks`
- 答案相似度是字符二元组 Jaccard，短答案敏感、长答案会偏低，只适合做趋势与回归对比，
  不适合当绝对分数；要更准就开 LLM 判分
- 费用是按公开价目表估算的，账单以供应商为准；`estimated=true` 的记录 token 是估的
- `VECTOR_BACKEND=pgvector` 尚未实现，只留了接口与 `export_chunks()` 导出能力
- Redis 依赖 `pip install redis`；未装或连不上会静默回落本地实现，监控页会显示当前后端
- 多副本还要求 `data/kb`、`data/chroma`、`data/jobs/payloads` 在共享存储上
- Docker 镜像包含 torch + chromadb，体积 3~4GB；embedding 模型首次启动才下载
- 操作日志、审计日志按 2MB 轮转，只保留当前文件；要长期归档请自行外发

## 11. 后续可做

1. 引用跳转到原文对应位置
2. 会话持久化与导出
3. 多模态向量（CLIP / bge-visualized）：按画面相似度检索，而不只是把图片描述当文本
4. 把 HTTP 接口换到 FastAPI + 网关，补自动 OpenAPI 文档
5. 工具权限按会话授权，而不是全局开关
6. MCP 支持 HTTP / SSE 传输，以及远程 Server 的连接管理
7. 技能支持多步骤编排（技能里再引用技能）
8. Agent 执行过程可中断、可回退单步
9. 用户自助注册与邮箱验证，访客申请权限的审批流
10. 限流计数外置到 Redis；账号体系接入 LDAP / 企业微信扫码
11. 向量库迁移到 pgvector（接口与导出能力已就位），去掉本地 chroma 目录
12. ~~评估集版本化与回归门禁：低于基线分数时阻止发布~~（已实现：`eval.py gate` + CI eval-gate job）
13. 把 LLM 流水接到 Prometheus / OTLP，做告警而不只是展示
14. 熔断状态改由 API 网关集中管理；多副本共享 circuit_state（当前各副本独立）
15. 幻觉检测升级为 NLI 模型逐句蕴含判分（当前是启发式 + 可选 LLM judge）
