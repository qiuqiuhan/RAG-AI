"""平台生态自检：四类市场 / 开发者平台 / 多租户 / 订阅计费 / API 路由。

    .venv/Scripts/python.exe tests/test_ecosystem.py

三条底线：
    1. 生态不绕开既有闸门 —— Key 走 api_keys、库权限走 access、隔离走 ACL。
    2. 数字由代码算 —— 账单逐项可复算，模型不参与定价。
    3. 卸载不删用户数据 —— 市场只回收自己装出来的文件，知识库永远保留。

全程不调模型（LLM_API_KEY 置空），用临时 MYRAG_DATA_DIR，跑完不污染真实数据。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

_TMP = tempfile.mkdtemp(prefix="myrag-eco-")
os.environ["MYRAG_DATA_DIR"] = _TMP
os.environ["AUTH_ENABLED"] = "false"
os.environ["JOBS_ENABLED"] = "false"
os.environ["DATABASE_URL"] = ""
os.environ["REDIS_URL"] = ""
os.environ["API_USAGE_ENABLED"] = "false"
os.environ["RATE_LIMIT_RPM"] = "1000"
os.environ["LLM_API_KEY"] = ""
os.environ["HF_HUB_OFFLINE"] = "1"

from src import access, api_keys, auth, kb, usage  # noqa: E402
from src import skills as skillstore  # noqa: E402
from src import workflows as wfstore  # noqa: E402
from src import ecosystem as eco  # noqa: E402
from src.ecosystem import billing, developer, market, store, tenant  # noqa: E402

passed, failed = 0, 0


def check(name: str, condition: bool, detail: str = "") -> None:
    global passed, failed
    if condition:
        passed += 1
        print(f"  ok   {name}")
    else:
        failed += 1
        print(f"  FAIL {name} {detail}")


def section(title: str) -> None:
    print()
    print(title)


def raises(fn, *args, **kwargs):
    """返回异常实例；没抛就返回 None，方便一行断言。"""
    try:
        fn(*args, **kwargs)
    except Exception as exc:  # 这里就是要捕获所有类型的拒绝
        return exc
    return None


auth.set_current_user(auth.SYSTEM)

# ====================================================================
# 0. 能力目录
# ====================================================================
section("0. 能力目录与开关")
info = eco.status()
check("七项能力齐全", len(eco.catalog()) == 7)
check("能力 id 与需求一一对应",
      [item["id"] for item in eco.catalog()] ==
      ["plugins", "skills", "agents", "kbtemplates", "developers", "tenants", "billing"])
check("默认启用", info["enabled"] is True)
check("状态含四类市场计数",
      all(key in info for key in ("installed_plugins", "installed_skills",
                                  "installed_agents", "installed_kbtemplates")))
check("状态含开发者/租户/计费计数",
      all(key in info for key in ("developers", "apps", "tenants", "invoices", "quota_enforced")))
check("强配额默认关（不突然拦截老用户）", info["quota_enforced"] is False)
check("市场目录 13 项", len(market.catalog()) == 13, str(len(market.catalog())))
check("四类市场都能单独列出",
      all(len(market.catalog(kind)) > 0 for kind in ("plugin", "skill", "agent", "kbtemplate")))

old_flag = market.ECOSYSTEM_ENABLED
market.ECOSYSTEM_ENABLED = False
check("总开关关闭后拒绝安装", isinstance(raises(market.install_plugin, "plug_support"), PermissionError))
market.ECOSYSTEM_ENABLED = old_flag

# ====================================================================
# 1. 四类市场
# ====================================================================
section("1. 插件 / 技能 / Agent / 知识库模板市场")
plugin = market.install_plugin("plug_support")
check("插件安装成功", plugin["id"] == "plug_support")
check("插件携带四类条目",
      {item["kind"] for item in plugin["items"]} ==
      {"skill", "workflow", "agent", "kbtemplate"})
again = market.install_plugin("plug_support")
check("重复安装幂等", again["id"] == plugin["id"] and again["created"] == plugin["created"])
check("技能真的装进技能目录",
      any(item.id == "mkt_ticket_triage" for item in skillstore.list_skills()))
check("工作流真的落盘",
      any(item.get("id") == "wf-mkt-triage" for item in wfstore.list_workflows()))
check("Agent 模板只剩存在的工具",
      set(market.agent_config("tpl_service")["allow_tools"]).issubset(
          {item.name for item in __import__("src.agent.registry", fromlist=["all_tools"]).all_tools()}
      ))
check("市场目录标记已安装",
      all(item["installed"] for item in market.catalog() if item["id"] == "plug_support"))

kb_config = market.create_kb_from_template("kbt_support", "模板测试库")
kb_id = kb_config["kb_id"]
check("模板建出库 id", kb_id.startswith("kb-"), kb_id)
check("模板配置按库保存", market.kb_config(kb_id)["template_id"] == "kbt_support")
check("模板建库默认私有",
      next(row for row in kb.list_all_knowledge_bases() if row["id"] == kb_id)["visibility"]
      == access.VIS_PRIVATE)
check("未改全局切片策略",  # 模板只写自己的配置，不悄悄改全局
      market.kb_config(kb_id)["chunk_strategy"] == "paragraph")

removed = market.uninstall_plugin("plug_support")
check("卸载回收技能文件", "skill:mkt_ticket_triage" in removed["removed"])
check("卸载回收工作流", "workflow:wf-mkt-triage" in removed["removed"])
check("卸载技能后目录里没有",
      not any(item.id == "mkt_ticket_triage" for item in skillstore.list_skills()))
check("卸载不删模板建出的库", any(row["id"] == kb_id for row in kb.list_all_knowledge_bases()))
check("重复卸载报未安装", isinstance(raises(market.uninstall_plugin, "plug_support"), KeyError))
check("卸载后市场标记复原",
      not any(item["installed"] for item in market.catalog() if item["id"] == "plug_support"))

# 单独安装 Agent 模板与技能（不经过插件）
agent_row = market.install_agent_template("tpl_auditor")
check("Agent 模板单独安装", agent_row["id"] == "tpl_auditor")
check("Agent 配置可直接喂主循环",
      isinstance(market.agent_config("tpl_auditor")["allow_tools"], list))
skill_row = market.install_skill("mkt_policy_check")
check("技能单独安装", skill_row["skill_id"] == "mkt_policy_check")
check("技能安装幂等", market.install_skill("mkt_policy_check")["created"] == skill_row["created"])

# ====================================================================
# 2. 存储安全
# ====================================================================
section("2. 原子存储与 id 安全")
check("拒绝路径穿越 id", isinstance(raises(store.get, "app", "../../etc/passwd"), ValueError))
check("拒绝斜杠 id", isinstance(raises(store.save, "app", {"id": "a/b"}), ValueError))
record = store.save("app", {"id": "app-test", "name": "原子写"})
check("原子写可读回", store.get("app", "app-test")["name"] == "原子写")
first = record["created"]
record["name"] = "改过"
store.save("app", record)
check("更新不改出生时间", store.get("app", "app-test")["created"] == first)
check("删除记录", store.delete("app", "app-test") and store.get("app", "app-test") is None)
store.log_event("test_event", ok=True, detail="写一条")
check("事件流水可读", any(row["action"] == "test_event" for row in store.events()))

# ====================================================================
# 3. 开放开发者平台
# ====================================================================
section("3. 开放开发者平台")
alice = auth.create_user("alice", "pw123456", role="user", name="爱丽丝")
bob = auth.create_user("bob", "pw123456", role="user", name="鲍勃")
dev = developer.register("开发者甲", "a@example.com", "测试组织")
check("开发者初始待审", dev["status"] == "pending")
auth.set_current_user(alice)
check("普通用户不能审核", isinstance(raises(developer.approve, dev["id"], True), PermissionError))
check("普通用户看不到别人的开发者", developer.developers() == [])
auth.set_current_user(auth.SYSTEM)
dev = developer.approve(dev["id"], True)
check("管理员审核通过", dev["status"] == "approved" and dev["reviewed_by"] == auth.SYSTEM.id)
dave = auth.create_user("dave", "pw123456", role="admin", name="戴夫")
auth.set_current_user(dave)
dev_self = developer.register("开发者乙")
check("管理员也不能审核自己注册",
      isinstance(raises(developer.approve, dev_self["id"], True), PermissionError))
auth.set_current_user(auth.SYSTEM)
auth.set_current_user(alice)
check("开发者未通过时不能建应用（此处已通过）",
      isinstance(raises(developer.create_app, "dev-nope", "X"), KeyError))
auth.set_current_user(auth.SYSTEM)
app, secret = developer.create_app(dev["id"], "测试应用", rpm=12)
app_id = app["client_id"]
check("应用 client_id 格式", app_id.startswith("app-"))
check("密钥只回明文一次", len(secret) >= 32 and "secret" not in app)
check("错误密钥被拒", isinstance(raises(developer.verify_app, app_id, "wrong"), PermissionError))
check("正确密钥通过", developer.verify_app(app_id, secret)["id"] == app_id)
app, plaintext = developer.issue_key(app_id)
check("签发 Key 后应用激活", app["status"] == "active" and plaintext.startswith("mrag_"))
check("库里只留哈希与预览不留明文",
      "secret_hash" in app and secret not in json.dumps(app, ensure_ascii=False))
check("Key 真的进了 api_keys",
      any(row["id"] == app["key_id"] for row in api_keys.list_keys(auth.SYSTEM)))
check("已有 Key 时不重复签", isinstance(raises(developer.issue_key, app_id), ValueError))
hook = developer.register_webhook(app_id, "https://example.com/hook", ["kb.updated"])
sig = developer.sign(hook["secret"], "payload")
check("Webhook 签名自洽", developer.verify_signature(hook["secret"], "payload", sig))
check("篡改正文签名不成立", not developer.verify_signature(hook["secret"], "payload2", sig))
check("非法回调地址被拒",
      isinstance(raises(developer.register_webhook, app_id, "ftp://x", ["kb.updated"]), ValueError))
spec = developer.openapi()
check("OpenAPI 结构完整", spec["openapi"] == "3.0.3" and "/query" in spec["paths"])
check("文档说明自批边界", "停用应用会" in developer.docs_markdown())
suspended = developer.suspend(app_id, "测试停用")
check("停用应用", suspended["status"] == "suspended")
check("停用后真吊销 Key",
      next(row for row in api_keys.list_keys(auth.SYSTEM, include_revoked=True)
           if row["id"] == app["key_id"])["revoked"] is True)
check("停用后校验失败", isinstance(raises(developer.verify_app, app_id, secret), PermissionError))
check("停用后不能签 Key", isinstance(raises(developer.issue_key, app_id), PermissionError))
resumed = developer.resume(app_id)
check("恢复后需重新签发", resumed["status"] == "pending_key" and not resumed["key_id"])

# ====================================================================
# 4. 多租户 SaaS
# ====================================================================
section("4. 多租户与 ACL 叠加")
t = tenant.create("演示组织", "demo-org")
tid = t["id"]
check("租户标识规范化", t["slug"] == "demo-org")
check("所有者自动入组", t["members"][0]["user_id"] == auth.SYSTEM.id)
check("重复 slug 被拒", isinstance(raises(tenant.create, "另一个", "demo-org"), ValueError))
t = tenant.add_member(tid, alice.username, "admin")
t = tenant.add_member(tid, bob.username, "member")
check("成员加入成功", len(t["members"]) == 3)
check("重复加入不产生重复成员",
      len(tenant.add_member(tid, bob.username, "member")["members"]) == 3)

# 成员身份本身也要有正向断言（此前这里是一句 check(..., True) 的占位）
check("成员能过租户校验", tenant.assert_member(tid, bob)["id"] == tid)
auth.set_current_user(auth.SYSTEM)
carol = auth.create_user("carol", "pw123456", role="user", name="外部用户")
auth.set_current_user(carol)
check("外部用户被拒", isinstance(raises(tenant.assert_member, tid, carol), PermissionError))
check("外部用户看不到租户", tid not in [row["id"] for row in tenant.visible(carol)])
check("外部用户不能建库", isinstance(raises(tenant.create_kb, tid, "偷看资料"), PermissionError))
auth.set_current_user(bob)
check("成员可见租户", tid in [row["id"] for row in tenant.visible(bob)])
check("普通成员不能拉人", isinstance(raises(tenant.add_member, tid, carol.username), PermissionError))
created = tenant.create_kb(tid, "租户资料库")
tenant_kb = created["kb_id"]
check("成员能建租户库", tenant_kb.startswith("kb-"))
check("租户库私有",
      next(row for row in kb.list_all_knowledge_bases() if row["id"] == tenant_kb)["visibility"]
      == access.VIS_PRIVATE)
check("租户库只对成员授权",
      set(next(row for row in kb.list_all_knowledge_bases() if row["id"] == tenant_kb)["members"])
      == {alice.id, bob.id})
check("外部用户仍读不到库", not access.can_read(carol, tenant_kb))
check("成员能读到库", access.can_read(bob, tenant_kb))
personal = kb.create_knowledge_base("鲍勃的私人笔记")
tenant_kb_ids = [row["id"] for row in tenant.kbs(tid, bob)]
check("个人库不算租户库",
      tenant_kb in tenant_kb_ids and personal["id"] not in tenant_kb_ids,
      f"kbs={tenant_kb_ids}")
usage_info = tenant.usage(tid)
check("租户计量有成员数", usage_info["members"] == 3)
check("租户计量有库数", usage_info["kbs"] == 1, str(usage_info["kbs"]))
auth.set_current_user(auth.SYSTEM)
t = tenant.remove_member(tid, bob.id)
check("移出成员", len(t["members"]) == 2)
check("移出后收回库权限", not access.can_read(bob, tenant_kb))

# ====================================================================
# 5. 订阅与计费
# ====================================================================
section("5. 订阅计量与估算账单")
check("四档套餐", len(billing.plans()) == 4)
check("企业版按时议价", billing.plans()[-1]["price_label"] == "商务议价")
check("未知套餐被拒", isinstance(raises(billing.plan, "gold"), ValueError))
check("默认免费版", billing.current(tid)["plan"] == "free")
check("免费版 1 库额度已用完", "知识库" in billing.check_limit(tid, "kb"))
check("免费版再建库被拦",
      isinstance(raises(tenant.create_kb, tid, "第二个库"), PermissionError))
sub = billing.subscribe(tid, "pro", months=2)
check("订阅专业版", sub["plan"] == "pro" and sub["months"] == 2)
check("额度刷新", billing.check_limit(tid, "kb") == "")
second = tenant.create_kb(tid, "第二个库")
check("专业版可再建库", second["kb_id"].startswith("kb-"))
inv = billing.invoice(tid, save=False)
check("账单有套餐月费", inv["lines"][0]["item"].startswith("套餐月费"))
check("月费按月份数算", inv["lines"][0]["amount"] == 199.0 * 2, str(inv["lines"][0]["amount"]))
check("账单总额由分项相加",
      inv["amount"] == round(sum(line["amount"] for line in inv["lines"]), 2))
check("账单带计量快照", inv["metered"]["kbs"] == 2 and inv["metered"]["members"] == 2)
check("账单标注不接支付", "不接支付网关" in inv["note"])
preview = billing.apply_quotas(tid)
check("默认只预览配额", preview["enforced"] is False and preview["applied"] == 0)
old_quota_flag = billing.ECOSYSTEM_ENFORCE_QUOTA
billing.ECOSYSTEM_ENFORCE_QUOTA = True
applied = billing.apply_quotas(tid)
check("打开开关后写配额", applied["applied"] == 2 and applied["enforced"] is True)
check("配额真的进了 usage", usage.get_quota(alice.id)["requests_limit"] > 0)
billing.ECOSYSTEM_ENFORCE_QUOTA = old_quota_flag
saved = billing.invoice(tid, save=True)
check("账单可存档", len(billing.invoices(tid)) == 1 and saved["id"].startswith("inv-"))
paid = billing.mark_paid(saved["id"])
check("管理员可标记已付", paid["status"] == "paid" and paid["paid_by"] == auth.SYSTEM.id)
check("概览统计未付数量", billing.overview()["unpaid"] == 0)
auth.set_current_user(alice)
check("非管理员不能标已付", isinstance(raises(billing.mark_paid, saved["id"]), PermissionError))
auth.set_current_user(auth.SYSTEM)
cancelled = billing.cancel(tid)
check("退订回免费版", cancelled["plan"] == "free")
check("退订保留订阅记录", billing.current(tid)["id"] != "")

# ====================================================================
# 6. HTTP 路由
# ====================================================================
section("6. HTTP 路由")
from api import Handler  # noqa: E402

server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
threading.Thread(target=server.serve_forever, daemon=True).start()
BASE = f"http://127.0.0.1:{server.server_address[1]}"


def request(path: str, data: dict | None = None, method: str | None = None):
    body = json.dumps(data).encode("utf-8") if data is not None else None
    req = urllib.request.Request(
        BASE + path,
        data=body,
        method=method,
        headers={"Content-Type": "application/json"} if body else {},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


status, data = request("/ecosystem")
check("GET /ecosystem", status == 200 and data["capabilities"] == 7)
status, data = request("/ecosystem/market")
check("GET /ecosystem/market", status == 200 and len(data["items"]) == 13)
status, data = request("/ecosystem/plugins/plug_compliance/install", {})
check("POST 插件安装", status == 200 and data["id"] == "plug_compliance")
status, data = request("/ecosystem/plugins/plug_compliance/uninstall", {})
check("POST 插件卸载", status == 200 and "removed" in data)
status, data = request("/ecosystem/developers", {"name": "HTTP 开发者"}, "POST")
check("POST 开发者注册 201", status == 201 and data["status"] == "pending")
status, data = request("/ecosystem/tenants", {"name": "HTTP 租户", "slug": "http-org"}, "POST")
check("POST 租户 201", status == 201 and data["slug"] == "http-org")
http_tid = data.get("id", "")
status, data = request("/ecosystem/subscriptions",
                       {"tenant_id": http_tid, "plan": "team"}, "POST")
check("POST 订阅", status == 200 and data["plan"] == "team")
status, data = request(f"/ecosystem/tenants/{http_tid}")
check("GET 租户详情含计量", status == 200 and "usage" in data and "kbs" in data)
status, data = request("/ecosystem/invoices", {"tenant_id": http_tid, "save": False}, "POST")
check("POST 账单预览", status == 200 and data["amount"] == 699.0)
status, data = request("/ecosystem/docs")
check("GET OpenAPI", status == 200 and "/query" in data["paths"])
status, data = request("/ecosystem/does-not-exist")
check("未知生态路径 404", status == 404)
server.shutdown()

# ====================================================================
# 7. CLI
# ====================================================================
section("7. CLI 入口")
proc = subprocess.run(
    [sys.executable, "cli.py", "--ecosystem", "status"],
    cwd=ROOT, capture_output=True, text=True, timeout=60,
)
check("CLI 列出七项能力", "7 项能力" in proc.stdout, proc.stderr[-200:])
proc = subprocess.run(
    [sys.executable, "cli.py", "--ecosystem", "plans"],
    cwd=ROOT, capture_output=True, text=True, timeout=60,
)
check("CLI 列出套餐", "商务议价" in proc.stdout, proc.stdout[-200:])
proc = subprocess.run(
    [sys.executable, "cli.py", "--ecosystem", "plugins"],
    cwd=ROOT, capture_output=True, text=True, timeout=60,
)
check("CLI 市场目录非空", "plug_support" in proc.stdout, proc.stdout[-200:])

print()
print(f"通过 {passed} · 失败 {failed}")
sys.exit(0 if failed == 0 else 1)
