# MyRAG AI — RAG 知识库系统

**Windows 安装包**：[下载 MyRAG-Setup-1.0.0.exe（394 MB）](https://github.com/qiuqiuhan/RAG-AI/releases/latest)　·　从源码跑看下面的「快速开始」

基于 **LangChain / LangGraph** 的 RAG 知识库问答系统：Vue 3 前台 + Chroma 向量库 + DeepSeek 生成。
既能当个人单机问答工具（`AUTH_ENABLED=false`），也能当多部门按账号隔离的团队知识库平台。

## 界面预览

| 问答首页 | 记忆星图 |
| --- | --- |
| ![问答首页](docs/screenshots/01-chat.png) | ![记忆星图](docs/screenshots/06-memory-map.png) |
| **数据浏览（邮件接入）** | **远程文档（跨机器只读）** |
| ![数据浏览](docs/screenshots/05-data-browse.png) | ![远程文档](docs/screenshots/02-remote-share.png) |

另外还有[数据统计](docs/screenshots/03-stats.png)与[知识管理](docs/screenshots/04-knowledge.png)两张，都在 `docs/screenshots/`。

## 能做什么

**问答与检索**

- 混合检索（向量 + BM25）+ CrossEncoder 重排；回答逐句标出处，点 `[1]` 直接翻开原文对应页并双重高亮
- 父子切片：检索用子块、回答给父块；切片带 `chunk_id` / 章节 / 页码 / 版本，可全链路追溯
- 表格单独切片并保留表头，代码文件保留函数与类名
- 每条回答可点赞 / 点踩，点踩草稿直接导出成评估数据集

**文档与知识**

- PDF / Word / Excel / Markdown / 图片 OCR / 代码等常见格式；扫描件走本地 OCR，低置信度入库时标注
- 知识管理五项：多知识库 ACL、文档版本与一键回滚、知识图谱、自动摘要、统计分析
- 对话历史按「用户 × 知识库」隔离，可搜索、续聊、收藏

**接外部系统**

- 企业内容源：飞书 / 企微 / 钉钉 / Confluence / Git 主动拉取，交给计划任务增量同步
- 数据浏览：先看清单与入库状态，再决定同步哪一条，浏览不写库
- 远程文档：SSH 只读共享，跨机器浏览或复制进本机库，对方文件改不了
- 邮件（IMAP）与数据库（只读 SQL）直连，IM 机器人里也能问

**默认带的安全**

- 出站 PII 脱敏、密级外发闸门、Prompt 注入拦截、`trace_id` 全链路回放
- 嵌入 / OCR 并发闸门、熔断与故障转移、备份脚本（按份数轮转）

## 快速开始（源码）

```bash
python -m venv .venv && .venv\Scripts\Activate.ps1    # Windows；macOS / Linux 用 source .venv/bin/activate
pip install -r requirements.txt
```

把 `.env.example` 复制成 `.env`，填上 `LLM_API_KEY`，然后：

```bash
python api.py         # 接口服务  127.0.0.1:8600
python serve_web.py   # 前台 + 反代 127.0.0.1:8787，浏览器打开这个地址
```

Windows 也可以直接双击 `run-api.bat` / `run-web.bat`。只用现成界面**不需要 Node.js**（`web/dist` 已构建好）；
要改前端源码才需要：`cd web && npm install && npm run dev`（Vite 5173）。

首次运行会下载嵌入模型（约 100 MB）；国内网络在 `.env` 里设 `HF_ENDPOINT=https://hf-mirror.com`。

## 项目结构（骨架）

```text
api.py / serve_web.py   # 接口入口 / 前台静态服务 + /api 反代（只用标准库）
src/                    # 全部业务逻辑：http_api/ 路由、integrations/ 内容源、RAG 链路
web/                    # Vue 3 前台，dist/ 是构建产物
tests/                  # 29 套自检（run_tests.py 统一入口）
scripts/                # 评估出题、导出 OpenAPI、下载重排模型
skills/                 # 7 个技能定义
docs/                   # 说明文档与 OpenAPI 快照
```

逐目录说明见 [docs/项目结构.md](docs/项目结构.md)。

## 文档

| 文档 | 里面有什么 |
| --- | --- |
| [配置与运行](docs/配置与运行.md) | 环境要求、安装、30+ 环境变量、启动与端口、评估与部署 |
| [测试与部署](docs/测试与部署.md) | 评估口径、LLM 监控、日志、Docker、多副本要求、CI、备份、六阶段治理设计 |
| [功能详解](docs/功能详解.md) | 完整功能清单与多租户权限模型 |
| [项目结构](docs/项目结构.md) | 逐目录说明 |
| [设计与边界](docs/设计与边界.md) | 几个关键设计决定、当前边界、后续可做 |
| [企业内容源接入](docs/企业内容源接入.md) | 五个内容源的配置步骤 |
| [旧版界面迭代](docs/旧版界面迭代.md) | Streamlit 时代的界面记录（归档） |

## 注意

- 单机模式必须 `AUTH_ENABLED=false`：前台没有登录页，开着鉴权会全 401；`8600` / `8787` 默认只监听本机，别直接暴露公网
- `web/dist` 是提交进仓库的构建产物，改了前端源码记得 `npm run build`
- 安装包内置 ONNX 嵌入 / 重排模型，不预置任何 API Key；Key 在「系统设置 → 模型」里自己填