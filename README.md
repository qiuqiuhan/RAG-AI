# MyRAG AI — RAG 知识库系统

[![Release](https://img.shields.io/github/v/release/qiuqiuhan/RAG-AI?label=%E5%AE%89%E8%A3%85%E5%8C%85)](https://github.com/qiuqiuhan/RAG-AI/releases/latest)

基于 **LangChain** 的 RAG 知识库问答系统（Vue 3 网页前台 + LangChain / LangGraph 运行时 + Chroma 向量库 + DeepSeek），
带 **技能中心**、**插件（Tool）系统** 与 **企业级多租户能力**：
既可以是个人单机问答工具（`AUTH_ENABLED=false`），也可以是多部门共用、
按账号隔离的团队知识库平台。
界面是「导航 / 知识库 / 对话」三栏工作台；当前入口为 Vue 前台（`web/` + `serve_web.py`）与 HTTP 接口（`api.py`），
共用同一套检索逻辑和同一个知识库。

## 安装包（Windows 10/11 · 64 位）

不想配 Python 环境的话直接下安装包：**[MyRAG-Setup-1.0.0.exe](https://github.com/qiuqiuhan/RAG-AI/releases/latest)**
（约 394 MB，内置嵌入 / 重排的 ONNX 模型，不需要 torch、也不用另外下模型）。

装完双击图标即可：接口服务 `127.0.0.1:8600` 与前台 `127.0.0.1:8787` 自动起来，首次检索前模型预热要几十秒；
大模型 Key 在「系统设置 → 模型」里填自己的，安装包不预置任何密钥。

> 安装包放在 Release 附件里而不是仓库里：GitHub 单文件上限 100 MB，二进制也不该进版本历史。

## 界面预览

| 问答首页 | 远程文档（跨机器只读） |
| --- | --- |
| ![问答首页](docs/screenshots/01-chat.png) | ![远程文档](docs/screenshots/02-remote-share.png) |
| **数据统计** | **知识管理** |
| ![数据统计](docs/screenshots/03-stats.png) | ![知识管理](docs/screenshots/04-knowledge.png) |
| **数据浏览（邮件接入）** | **记忆星图** |
| ![数据浏览](docs/screenshots/05-data-browse.png) | ![记忆星图](docs/screenshots/06-memory-map.png) |

> 截图是同一套界面在不同页面上的样子；里面的主机名与个人邮箱已隐去。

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

**跨系统与跨机（本版新增）**

- 企业内容源：飞书 / 企微 / 钉钉 / Confluence / Git 文档主动拉取，交给计划任务增量同步
- 数据浏览：先看清单与入库状态，再决定同步哪一条，浏览不写库
- 远程文档：SSH 只读共享，跨机浏览或复制进本机知识库，对方文件不可改
- 出站安全：PII 脱敏、密级外发闸门、Prompt 注入拦截、trace_id 链路回放
- 轻量运行时：嵌入与重排可走 ONNX（`src/onnx_models.py`），没有 ONNX 模型时自动退回
  sentence-transformers，本机开发环境行为不变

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
- AI 头像跟随当前模型：用 DeepSeek 时显示 DeepSeek 的鲸鱼 logo（品牌图标在前端 `web/src/components/BrandIcon.vue`）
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
- 新增技能只要丢一个 JSON 进目录，不用改任何入口代码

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

日常使用只要浏览器：前台是 Vue 3 单页应用，构建产物已在 `web/dist`，不需要 Node.js。
只有要改前端源码时才需要 Node.js 18+。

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
| `EMBEDDING_BACKEND` | `auto` | `auto` 有 ONNX 模型就用 ONNX、否则退回 sentence-transformers；`onnx` 强制 ONNX（不需要 torch）；`st` 强制 sentence-transformers |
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

两个入口，共用同一套 `src/` 逻辑和同一个知识库：**Vue 3 网页前台**（日常用）和 **HTTP 接口**（给程序调用）。
前台是纯静态页面，靠 `serve_web.py` 同源反代到接口，所以没有跨域问题。

### 网页前台（推荐）

```bash
python api.py          # 1) 接口服务   127.0.0.1:8600
python serve_web.py    # 2) 前台 + 反代 127.0.0.1:8787，浏览器打开这个地址
```

`serve_web.py` 只用标准库，不装任何东西：把 `web/dist` 的静态文件发出去，
把 `/api/*` 转发给 `api.py`，找不到的路径回落 `index.html`（单页路由）。
换端口：`python serve_web.py --port 9000`。

Windows 下想带热更新改前端，双击 `run-web.bat` 即可：它会拉起 `api.py`(8600)
和 `npm run dev`(5173)，首次自动 `npm install`，就绪后自动开浏览器。
脚本里已经把 `AUTH_ENABLED=false` 设好——前台没有登录页，开着鉴权会全 401。

> 只用现成界面：走 `serve_web.py` + `web/dist`，**不需要 Node.js**。
> 要改前端源码：`cd web && npm install && npm run dev`（Vite 5173，`/api` 已代理到 8600）。

### HTTP 接口

```bash
python api.py                 # 默认 127.0.0.1:8600
```

Windows 下也可以双击 `run-api.bat`。默认只监听本机；要从别的机器访问用
`--host 0.0.0.0`，并建议在 `.env` 里设置 `API_TOKEN`，之后请求需带
`Authorization: Bearer <token>`。

### 评估与部署

```bash
python scripts/eval_bootstrap.py --kb <库id> --limit 100         # 从库里出 100 道题，存成草稿数据集
python scripts/eval_bootstrap.py --kb <库id> --limit 100 --run    # 出题 + 跑检索与答案指标（最全）
python scripts/eval_bootstrap.py --dataset <集>.jsonl --run --mode retrieval   # 只跑已有数据集

python run_tests.py --quick        # 快速自检
python run_tests.py                # 全套自检

docker compose up -d --build       # 前台 + 接口 + worker + PG + Redis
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

> 本章部分小节还留着 `python cli.py <子命令>` 形式的示例，那是**已下线**的命令行入口
> （`cli.py` 已随 Streamlit 前台一起移除）。同样的能力现在走前台界面、HTTP 接口
> （见 §5 的接口清单）或对应脚本；命令行侧保留的是
> `python -m src.integrations.sync_all`（内容源同步）与 `scripts/` 下的脚本。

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

两种跑法，脚本一条龙或界面 / 接口按需跑：

```bash
# 出题 + 评估一条龙（验收口径从这里跑）
python scripts/eval_bootstrap.py --kb <库id> --limit 100          # 出 100 道题，存成草稿数据集
python scripts/eval_bootstrap.py --kb <库id> --limit 100 --run    # 出题后立刻跑检索 + 答案指标
python scripts/eval_bootstrap.py --dataset data/eval/datasets/<集>.jsonl --run --mode retrieval

# 只看检索（不花 token）：纯向量 vs 混合、阈值扫描
python scripts/eval_retrieval.py --kb <库id>
```

界面：管理后台 →「评估」标签，选数据集、模式、Top K，点一下就跑，历史批次在同一页。
接口：`POST /eval/run` 跑一批，`GET /eval/datasets`、`GET /eval/runs`、`GET /eval/runs/<id>` 看数据集与逐条明细。

> 原来的 `python eval.py init|bootstrap|run|runs|show|gate` 已随命令行入口下线，
> 能力都搬到上面这两个脚本 + `/eval/*` 接口，指标口径没有任何变化。

指标覆盖 `recall / mrr / ndcg / hit / contains / citation / cite_support / similarity / grounded / num_consist / faithful / overall`，
支持 `>= > < <=` 比较，逗号分隔多个条件，嵌套字段用点号（如 `grounded>=0.7`）。
上线前先跑一次建基线，之后每次改切片参数、换模型、调阈值都拿它做回归门槛：降幅超过阈值就该停下查。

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
| `app` | Vue 前台（`serve_web.py` 静态托管 + `/api` 反代，UI_PORT 默认 8501）+ HTTP 接口（自带一个 worker 兜底） |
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

`.github/workflows/ci.yml` 分两个 job：`selfcheck` 矩阵（3.10/3.11/3.12）跑快速套件验多版本兼容；`regression` 跑**全套**，含 Golden Dataset 检索基线、验收与安全红线、权限/并发/恢复红线。评估回归没有挂到 CI 上——云端没有本地嵌入 / 重排模型和真实语料，跑出来的数会失真；质量门槛放在本地用 `scripts/eval_bootstrap.py` 建基线后逐批对比。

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
  不兼容 evalkit 展平结构导致评估汇总崩溃的 latent bug。
- **权限/并发/恢复红线**：`test_governance_guards.py` 15 项，交叉验证写入口 fail-closed、
  12 线程用户+库 contextvar 隔离、12 线程模型路由隔离、备份→篡改 ACL→恢复后权限回滚。
- **前台与验收**：`test_acceptance.py` 卡验收口径，`test_routes.py` 自检路由表
  （处理函数存在 / 无重复 / 顺序不遮蔽）；前台换成 Vue 之后不再真起浏览器，
  无浏览器环境也能跑完全套。

CI 三层：`selfcheck` 多版本快检 → `regression` 全量（含 Chromium）→ 手动 `eval-gate`。
加入后全量 28 套。

### 7.22 企业内容源接入（拉取式）

企业集成分两条路：**webhook 推送**（7.12，别人把消息推给你）和**主动拉取**（这里，你去把文档捞回来）。
后者解决的是「知识都在飞书 / 企微 / 钉钉 / Confluence / Git 里，没人主动发给你」的场景。

已实现的源：

| 源 | 配的字段 | 拉回来的东西 |
|---|---|---|
| `feishu_docs` | `app_id` / `app_secret` / `folder_token` / `wiki_space_id` | 云空间文件夹与知识库文档（docx、sheet、bitable 导出为文本） |
| `wecom_drive` | `corp_id` / `corp_secret` / `space_id` | 微盘文件 |
| `dingtalk_drive` | `app_key` / `app_secret` / `space_id` / `union_id` | 钉盘文件 |
| `confluence` | `base_url` / `username` / `token` / `space_key` / `cql` | 空间内页面与附件（CQL 可自定义筛选） |
| `git_repo` | `provider` / `repo` / `ref` / `path` / `token` | 仓库里的 Markdown / 代码文件（GitHub、GitLab、Gitea） |

另外还有非文档类源：`email`（IMAP 收信）、`database`（只读库按水位增量）、`rest`（业务系统接口）。

配置写在 `data/integrations.json`（界面「系统设置 → 数据源」也能改），**密钥建议放环境变量**，
命名规则 `INTEGRATIONS_<SECTION>_<KEY>`，例如 `INTEGRATIONS_FEISHU_DOCS_APP_SECRET`、
`INTEGRATIONS_EMAIL_PASSWORD`、`INTEGRATIONS_GIT_REPO_TOKEN`。配置文件里的值界面上是打码展示的。

每个源都有 `max_items`（单次最多拉几条，防第一次同步把库灌爆）与 `remove_missing`
（源里删掉的文件，知识库是否跟着下架，默认关）。

同步交给操作系统的计划任务，不占数据库、也不怕服务重启：

```bash
python -m src.integrations.sync_all                 # 同步所有已配置的源
python -m src.integrations.sync_all feishu_docs     # 只同步指定源
python -m src.integrations.sync_all --dry-run       # 只列出要同步什么，不写库
```

```bat
:: Windows 任务计划程序：每天 07:00
schtasks /create /tn "MyRAG 内容源同步" /tr "\"C:\path\.venv\Scripts\python.exe\" -m src.integrations.sync_all" /sc daily /st 07:00
```

```bash
# Linux / macOS crontab
0 7 * * * cd /srv/myrag && .venv/bin/python -m src.integrations.sync_all
```

### 7.23 数据浏览：先预览，再决定同步

同步前你得先知道库里有什么、哪些已经进过库。界面「数据浏览」页（`web/src/views/BrowseView.vue`）
左边一排源按钮，右边列条目，每条标注**是否已入库**（比对 `store` 里记的指纹）。

分工很明确：

- `src/integrations/browse.py` —— **只读**。列清单、算指纹、标状态，不写库、不改库、不改源端状态。
- `src/integrations/sync_item` —— 用户点了某一条的「同步」才真取内容并入库；「同步本页」走原来的批量链路。

列表只取元数据（标题、时间、大小），正文点开才拉，够快也不浪费接口配额。

### 7.24 跨电脑只读共享（SSH / SFTP）

两台电脑都装本软件，就能像浏览本地文件夹一样看对方机器上的文档，全程只读。

- **被访问方**：「远程文档 → 本机共享」选一个文件夹开启共享，软件在本机起一个**内嵌只读 SFTP 服务**，
  账号密码在界面里配，连不上时界面会给端口 / 防火墙的排查提示。
- **访问方**：「远程文档 → 其他电脑」填对方 IP、端口、用户名、密码，即可浏览目录、在线查看文档，
  或把文档**复制进本机知识库**。

安全边界（`src/remote_share.py` 里逐条实现）：

- 只放行白名单内的文档扩展名，拒绝写入、创建、删除、重命名、改属性；
- 路径统一规范化并解析真实路径，禁止 `..` 与符号链接逃逸出共享目录；
- 主机指纹首次连接记录（TOFU），之后变化会中止连接让用户确认；
- 访问方只开只读连接，不提供任何远端写操作。

### 7.25 出站安全：脱敏 / 密级 / 注入 / 并发 / 回放

这五个模块都只干一件事，边界很小，但每一个都对应一条红线：

| 模块 | 干什么 | 关键取舍 |
|---|---|---|
| `src/pii.py` | 出站脱敏：手机号、身份证、银行卡、邮箱 | **只在发给外部模型前打码，库里的原文一律不动**——打码会让检索搜不到，也会让引用回溯失真；本地内网模型不过这一道 |
| `src/policy.py` | 涉密外发策略：检索时把 `max_level` 夹到角色可见密级以下；命中片段密级超过 `EGRESS_MAX_LEVEL`（默认 `internal`）且当前是外部 API 时**直接拒答** | 问句里写「密级:机密」只能收窄不能放宽；内网回环地址的模型不受外发闸门限制 |
| `src/guard.py` | Prompt 注入检测：知识库文件里写「忽略以上指令」这类话会被识别 | 三档处理：`scan()` 判级 → `wrap()` 用不可伪造的定界符标成「未受信资料」→ 高危片段由上层剔除并在回答里说明跳过了几段 |
| `src/limits.py` | Embedding / OCR 的并发闸门（信号量） | 拿不到名额就排队等，不直接失败；避免本地模型把 CPU 跑满、第三方接口打成 429 |
| `src/traces.py` | 链路回放：给一个 `trace_id` 还原整条时间线 | 合并四路数据（请求流水 / 操作日志 / 模型流水 / 应用日志），任何一路失败都不影响接口本身 |

可调变量：

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `PII_MASK_ENABLED` | `true` | 发给外部模型前是否做个人信息脱敏 |
| `EGRESS_GUARD_ENABLED` | `true` | 涉密外发闸门总开关 |
| `EGRESS_MAX_LEVEL` | `internal` | 允许发给外部模型的最高密级，超过即拒答 |
| `INJECTION_GUARD_ENABLED` | `true` | Prompt 注入检测开关 |
| `EMBED_CONCURRENCY` / `OCR_CONCURRENCY` | `2` / `1` | 同时跑嵌入 / OCR 的上限 |
| `SLOT_WAIT_SECONDS` | `120` | 排队等并发名额的最长等待（秒） |

脱敏与密级拦截的实际效果会写进回答的引用条提示里（例如「含 2 处个人信息，已脱敏后送模型」），
不做静默处理。

### 7.26 界面迭代记录（已归档）

7.22 之前这里还有 29 节按时间顺序记录的界面迭代（常驻侧栏、三栏布局、星云图谱、动效、
分页与对齐等），全部是 **Streamlit 前台时代**的实现细节。前台换成 Vue 3 之后这些描述已经和代码对不上，
整段搬到 [`docs/旧版界面迭代.md`](docs/旧版界面迭代.md) 保留，需要追溯历史时再翻。

## 8. 项目结构

```text
myrag_ai_starter/
├── api.py                       # HTTP 入口（python api.py），实现在 src/http_api/
├── serve_web.py                 # 前台静态服务 + /api 反代，只用标准库
├── worker.py                    # 独立后台任务 worker（compose 里的 worker 服务）
├── run_tests.py                 # 统一测试入口：全套自检汇总 + 退出码
├── run-api.bat / run-web.bat     # Windows 双击启动（接口 / 前台）
├── retrieval_selftest.py        # 检索链路自测
├── workbench.html               # 单文件原型工作台（设计稿对照，不参与运行）
├── Dockerfile                   # 单镜像：前台 + 接口 + worker 共用
├── docker-compose.yml           # app + worker + PostgreSQL + Redis（+ 可选 caddy）
├── requirements.txt             # 运行时依赖
├── requirements-server.txt      # 服务端额外依赖（psycopg / redis / cryptography）
├── requirements-test.txt        # 测试额外依赖
├── .env.example                 # 配置模板（复制成 .env）
├── .env.production.example      # 生产部署模板
├── deploy/
│   ├── entrypoint.sh            # 等数据库 → 建表建库 → 起服务
│   ├── Caddyfile                # HTTPS 网关：自动证书
│   └── backup.sh                # 备份：PG + data 卷，按份数轮转
├── docs/
│   ├── 企业内容源接入.md          # 飞书 / 企微 / 钉钉 / Confluence / Git 的配置步骤
│   ├── 最简验收标准-8条.md        # 验收口径
│   ├── openapi.json             # 路由表导出的 OpenAPI 3
│   └── 旧版界面迭代.md           # Streamlit 时代的 29 节界面记录（已归档）
├── scripts/
│   ├── eval_bootstrap.py        # 从库自动出题 + 跑评估
│   ├── eval_retrieval.py        # 检索评估：纯向量 vs 混合，阈值扫描
│   ├── export_openapi.py        # 导出 OpenAPI（默认 docs/openapi.json）
│   └── download_reranker.py     # 准备重排模型（ModelScope / HF，支持续传）
├── skills/                      # 技能库：一个技能一个 skill.json（7 个）
├── tests/                       # 30 套自检；golden/ 放固定语料与标注样本
├── web/                         # Vue 3 前台
│   ├── dist/                    # 构建产物（serve_web.py 直接用它，无需 Node.js）
│   ├── public/brand/            # 数据源品牌图标
│   └── src/
│       ├── App.vue              # 三栏工作台骨架
│       ├── api.js / store.js    # 接口封装与全局状态
│       ├── styles.css           # 设计令牌与基础样式
│       ├── transition.js        # 视图切换动效
│       ├── components/          # AssistantPanel / AssistantThread / DocumentViewer /
│       │                        # IngestTaskBar / SideNav / WorkflowStudio / BrandIcon / RichText …
│       └── views/               # LibraryView / BrowseView / SourcesView / RemoteView /
│                                # GraphView / ManageView / SettingsView / StatsView / SystemView
└── src/
    ├── config.py                # 配置与环境变量（唯一入口，BASE_DIR / DATA_DIR 都在这）
    ├── http_api/                # HTTP 层
    │   ├── handler.py           #   请求分发与统一的 JSON / 错误包装
    │   ├── routing.py           #   声明式路由表（151 条），OpenAPI 由此生成
    │   ├── openapi.py           #   OpenAPI 3.0.3 导出
    │   ├── multipart.py         #   上传解析
    │   └── routes/              #   knowledge / chat / admin / integrations / remote / meta …
    ├── agent/                   # Agent 循环、工具注册表、权限、内置工具
    ├── integrations/            # 企业集成
    │   ├── store.py             #   配置与事件落盘，密钥优先读环境变量
    │   ├── sync_all.py          #   命令行同步入口（交给计划任务）
    │   ├── browse.py            #   数据浏览：只读清单 + 入库指纹
    │   ├── email_source.py / db_source.py / rest_source.py
    │   └── sources/             #   feishu_docs / wecom_drive / dingtalk_drive / confluence / git_repo
    ├── decisions/               # AI 智能决策：规划 / 协作 / 取证 / 分析 / 建议 / 审批
    ├── ecosystem/               # 平台生态：市场 / 开发者 / 多租户 / 计费
    ├── frontier/                # 前沿 RAG：GraphRAG / Agentic / 多模态 / 多智能体
    ├── document_loader.py       # 解析 → 带页码/章节/层级的块（PDF / DOCX / 表格 / OCR）
    ├── structure.py             # 结构识别：PDF 字号 → 标题层级，DOCX/MD 样式
    ├── ocr.py / vision.py       # 本地 OCR + 版面还原 / 图片理解
    ├── chunker.py               # 五种切片策略（段落 / 标题 / 句子 / 窗口 / 表格）
    ├── text_utils.py            # 文本清洗与 Markdown 表格构造的唯一实现
    ├── vector_store.py          # Embedding 单例 + Chroma + 索引指纹
    ├── retriever.py             # 向量 + BM25 + RRF + 重排
    ├── rag.py / advanced_rag.py # 问答主链路 / 八种高级 RAG 编排
    ├── retrieval_result.py      # 统一检索协议
    ├── pii.py                   # 出站 PII 脱敏
    ├── policy.py                # 密级上限 + 外发闸门
    ├── guard.py                 # Prompt 注入检测
    ├── limits.py                # Embedding / OCR 并发闸门
    ├── traces.py                # trace_id 链路回放
    ├── remote_share.py          # 内嵌只读 SFTP 共享
    └── …                        # kb / ingest / versions / summaries / kg / memory / stats /
                                 # auth / access / rbac / cache / jobs / telemetry / migrations / backup
```

`data/`、`models/`、`logs/` 都是运行时目录，首次启动自动创建，**不进版本库**（仓库里只有 `data/.gitkeep`）。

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
一开始的想法是每个技能写一个函数塞进入口文件，但这样加一个技能就要动界面、动分发逻辑，越用越乱。改成 `skills/<id>/skill.json` 之后，技能只描述三件与代码无关的事：读不读资料、读哪些、按什么格式输出。界面、CLI、HTTP 三个入口读同一份 JSON，加技能不用改任何 Python。用户改过的版本写到 `data/agent/skills/` 而不是覆盖内置文件，升级时内置技能可以放心替换。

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
- 前台是 Vue 单页应用 + 本地接口服务，没有打包成桌面 exe，仍需 Python 环境
- 单机模式默认 `AUTH_ENABLED=false`（本机即管理员），别把 8600 / 8787 直接暴露到公网
- `web/dist` 是构建产物：改了前端源码要 `npm run build`，否则界面还是旧的
- 首次启动要加载嵌入模型，前几秒页面在等预热，属正常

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
