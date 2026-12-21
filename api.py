"""MyRAG AI 的 HTTP 接口：只依赖标准库，不需要额外安装。

    python api.py                # 默认 127.0.0.1:8600
    python api.py --port 8600

接口：
    GET  /health                服务与知识库状态
    GET  /documents             当前知识库的文档列表
    POST /upload                上传文件（multipart 或裸字节 + X-Filename）
    POST /search                只做检索，不调用大模型
    POST /query                 检索 + 生成答案（返回答案与引用来源）
    DELETE /documents/<id>      删除文档
    GET  /knowledge_bases       知识库列表
    POST /knowledge_bases       新建 {"name": "..."}
    POST /knowledge_bases/<id>/activate   切换当前库
    DELETE /knowledge_bases/<id>          删除库（?confirm=1）
    POST /rebuild               重建索引 {"full": false}
    GET  /stats[?days=7]        当前库统计（版本 / 摘要 / 图谱 / 标签维度）
    GET  /documents/<id>/versions    文档版本列表
    POST /versions/<id>/restore      回滚到某个版本
    GET  /summaries             已保存的摘要（?type=document|kb）
    POST /summaries/document/<id>/generate  生成单文档摘要
    POST /summaries/kb/generate              生成知识库总览摘要
    GET  /graph                 知识图谱（实体 + 关系 + 统计）
    POST /graph/build           本地构建 / 重建图谱（allow_remote=true 需显式授权）
    POST /graph/import          导入用户自己的实体关系 JSON
    GET  /permissions           当前库权限概览
    POST /permissions/members   授权成员（需库管理权限）
    GET  /memories              当前用户的长期记忆列表
    POST /memories              新增记忆 {"content", "kind", "kb_id"}
    DELETE /memories/<id>       删除一条记忆
    POST /memories/extract      从对话抽取记忆 {"messages": [...]}
    GET  /models/routes         任务级模型路由
    GET  /models/capabilities   统一模型能力配置（LLM/Embedding/Reranker/Vision/ASR）
    POST /models/route          设置路由 {"task", "profile_id"}
    POST /models/check          并发体检所有模型档案
    GET  /workflows             工作流列表
    POST /workflows/run         运行工作流 {"id", "input"}
    GET  /chats                 当前库对话历史
    GET  /chats/<id>/export?format=markdown|json   导出对话
    DELETE /chats/<id>          删除对话
    GET  /api_usage              HTTP 调用统计（endpoint/status/延迟，管理员）
    GET  /usage[?period=month]   按用户使用量 + 配额告警（普通用户仅自己）
    GET  /usage/quota            某用户配额状态
    POST /usage/quota            设置用户配额（管理员）
    GET  /system_logs            系统运行日志查看（管理员）
    GET  /rbac                   角色-能力映射总览
    POST /rbac/role              设置某角色能力（管理员）
    POST /rbac/reset             恢复默认角色能力（管理员）
    GET  /api_keys/<id>/usage    某 Key 的调用明细
    POST /api_keys/<id>/rotate   轮转 Key（旧值立即失效）
    POST /api_usage/prune        清理 N 天前的调用流水（管理员）

    生产化（管理员）：
    GET  /circuit/status         模型熔断状态（档案/失败数/冷却）
    POST /circuit/reset          复位熔断（body: {"id": "可选"}）
    POST /hallucination/check    单条幻觉检测（body: answer + sources）
    GET  /backups[?stats=1]      备份列表 / 概览
    GET  /backups/<id>/verify    校验备份完整性（sha256 + tar）
    POST /backups                立即备份（body: kind/note）
    POST /backups/<id>/restore   恢复（body: dry_run / confirm=true / config_env / run_migrations）
    POST /backups/prune          按份数清理旧备份
    GET  /migrations/status      数据库 schema 版本 / 迁移计划 / 失败记录
    POST /migrations/up          升级到最新版本
    POST /migrations/down        回滚到指定版本 {"target": 0}
    POST /index/export           导出索引 bundle {"kb_id"}（含原始向量）
    POST /index/import           导入索引 bundle {"kb_id", "bundle", "replace", "strict_fingerprint"}

示例：
    curl -s http://127.0.0.1:8600/health
    curl -s -X POST http://127.0.0.1:8600/query ^
         -H "Content-Type: application/json" ^
         -d "{\"question\":\"播放器支持什么格式\"}"
    curl -s -F "file=@D:\\doc\\手册.pdf" http://127.0.0.1:8600/upload

所有接口都在本机运行；如果要从别的机器访问，用 --host 0.0.0.0，
并建议在 .env 里设置 API_TOKEN（请求需带 Authorization: Bearer <token>）。
"""

from __future__ import annotations

from src.http_api import Handler, LoggedHTTPServer, main

__all__ = ["Handler", "LoggedHTTPServer", "main"]

if __name__ == "__main__":
    main()
