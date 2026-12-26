# -*- coding: utf-8 -*-

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

from fastapi.testclient import TestClient

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:                                            # noqa: BLE001
    pass

_TMP = Path(tempfile.mkdtemp(prefix="wxbot-prompt-cards-")).resolve()
os.environ["WXBOT_DATA_ROOT"] = str(_TMP / "data")
os.environ.pop("BOT_ACCOUNT", None)

import admin.webapp as _webapp                              # noqa: E402
from prompts import prompt_files as PF                       # noqa: E402
from web_bundle import web_js_text                           # noqa: E402

WEB = BASE / "admin" / "web"
RESULTS = {"pass": 0, "fail": 0}


def ok(cond, msg):
    if cond:
        RESULTS["pass"] += 1
        print("  [OK] " + msg)
    else:
        RESULTS["fail"] += 1
        print("  [FAIL] " + msg)


def isolate_prompt_files():

    PF.FACTORY_DIR = _TMP / "defaults"
    (PF.FACTORY_DIR / "tool_desc").mkdir(parents=True, exist_ok=True)
    PF.TOOL_PLAN_PATH = _TMP / "data" / "tool_plan_sys.txt"
    PF.MEMORY_CLOSE_PATH = _TMP / "data" / "memory_close_sys.txt"


def make_client():
    cfg = {
        "web": {"host": "127.0.0.1", "port": 8787},
        "bot": {"name": "测试机器人", "groups": []},
        "ai": {},
        "accounts": {"registry_path": str(_TMP / "accounts.json")},
    }
    old_seed = _webapp._seed_persona
    _webapp._seed_persona = lambda *a, **k: None
    try:
        app = _webapp.create_app(None, None, cfg)
    finally:
        _webapp._seed_persona = old_seed
    return app, TestClient(app, base_url="http://127.0.0.1")


CARDS = [
    # endpoint, 自定义文件属性, 基线文件名, 代码默认属性, 人话名
    ("/api/tool_plan_sys", "TOOL_PLAN_PATH", "tool_plan_sys.md", "TOOL_PLAN_DEFAULT", "工具规划提示词"),
    ("/api/memory_close_sys", "MEMORY_CLOSE_PATH", "memory_close_sys.md", "MEMORY_CLOSE_DEFAULT", "记忆收尾提示词"),
]


# ============================================================
# 1) 加载 + 缺省值（首次 = 代码默认，播种到出厂基线）
# ============================================================
def case_load_defaults(client):
    print("\n1) 加载 + 缺省值：首次 GET = 代码默认（播种出厂基线）")
    for endpoint, path_attr, base_name, default_attr, label in CARDS:
        res = client.get(endpoint)
        ok(res.status_code == 200, "%s GET -> 200" % label)
        d = res.json()
        default = getattr(PF, default_attr)
        ok(bool(default.strip()), "%s 代码默认非空（%d 字）" % (label, len(default)))
        ok(d.get("text") == default, "%s 首次加载 = 代码默认（逐字）" % label)
        ok(d.get("custom") is False, "%s 首次 custom=false" % label)
        ok(d.get("source") == "baseline", "%s 首次 source=baseline" % label)
        ok(d.get("length") == len(default), "%s length = 实际字数" % label)
        ok(d.get("default") == default and d.get("default_length") == len(default),
           "%s default/default_length 跟着出厂基线" % label)
        ok(d.get("code_default") == default, "%s code_default 是代码里的播种源" % label)
        ok(d.get("wired") is False, "%s 默认 off 时 wired=false" % label)
        ok(isinstance(d.get("note"), str) and "已接第" in d.get("note", "")
           and ("off" in d.get("note", "") or "auto" in d.get("note", "")),
           "%s note 说明已接但当前 off（不误导）" % label)
        ok(Path(getattr(PF, path_attr)).name in (d.get("path") or ""),
           "%s path 指出自定义文件落在 data/ 下" % label)
        bl = PF.FACTORY_DIR / base_name
        ok(bl.is_file(), "%s 出厂基线已播种：%s" % (label, base_name))
        ok(bl.read_text(encoding="utf-8").strip() == default,
           "%s 出厂基线内容 = 代码默认" % label)


def case_baseline_wins(client):
    print("\n2) 缺省值优先级：出厂基线文件 > 代码常量（基线归用户管）")
    custom_base = "这是改过的出厂基线：只判断要不要查知识库。"
    PF.write_baseline("tool_plan_sys.md", custom_base)
    try:
        d = client.get("/api/tool_plan_sys").json()
        ok(d.get("text") == custom_base, "基线文件存在 -> 生效文本 = 基线文件（不是代码常量）")
        ok(d.get("custom") is False and d.get("source") == "baseline",
           "仍然算「出厂默认」（custom=false / source=baseline）")
        ok(d.get("default") == custom_base, "default 也指向当前基线")
        ok(d.get("code_default") == PF.TOOL_PLAN_DEFAULT,
           "code_default 仍是代码里的播种源（两者可不同）")
        # 另一张卡不受影响
        d2 = client.get("/api/memory_close_sys").json()
        ok(d2.get("text") == PF.MEMORY_CLOSE_DEFAULT, "另一张卡仍然是它自己的默认（互不影响）")
    finally:
        PF.write_baseline("tool_plan_sys.md", PF.TOOL_PLAN_DEFAULT)


# ============================================================
# 3) 保存 + 重新载入（GET 现读 data 覆盖）
# ============================================================
def case_save_reload(client):
    print("\n3) 保存 + 重新载入：PUT 落 data 覆盖 -> 再 GET 读回同一份")
    custom = "自定义工具规划：拿不准就 need_tools=false，只允许 kb。"
    res = client.put("/api/tool_plan_sys", json={"text": custom})
    ok(res.status_code == 200, "PUT 工具规划 -> 200")
    d = res.json()
    ok(d.get("ok") is True and d.get("custom") is True and d.get("source") == "file",
       "PUT 返回 ok/custom=true/source=file")
    ok(d.get("text") == custom and d.get("length") == len(custom), "PUT 回显保存后的文本/字数")
    ok(PF.TOOL_PLAN_PATH.is_file(), "自定义文件已写到 data/tool_plan_sys.txt（临时根）")
    ok(PF.TOOL_PLAN_PATH.read_text(encoding="utf-8") == custom, "文件内容逐字一致")
    # 重新载入 = 再 GET 一次（刷新页面 / 切回 tab 走的就是这条）
    d2 = client.get("/api/tool_plan_sys").json()
    ok(d2.get("text") == custom and d2.get("custom") is True,
       "重新载入（GET）读回自定义文本")
    ok(d2.get("default") == PF.TOOL_PLAN_DEFAULT, "重新载入时 default 仍是出厂基线")
    # 另一张卡不受影响
    d3 = client.get("/api/memory_close_sys").json()
    ok(d3.get("text") == PF.MEMORY_CLOSE_DEFAULT and d3.get("custom") is False,
       "保存工具规划不会改到记忆收尾")
    # 记忆收尾同样跑一遍
    mem = "自定义记忆收尾：只记作者纠正，别的都留空。"
    r4 = client.put("/api/memory_close_sys", json={"text": mem})
    ok(r4.status_code == 200 and r4.json().get("text") == mem, "PUT 记忆收尾 -> 200 且回显")
    ok(PF.MEMORY_CLOSE_PATH.read_text(encoding="utf-8") == mem, "记忆收尾覆盖文件已写")
    ok(client.get("/api/memory_close_sys").json().get("text") == mem, "记忆收尾重新载入读到自定义")
    ok(client.get("/api/tool_plan_sys").json().get("text") == custom,
       "两张卡各自独立（工具规划仍是它自己的自定义）")


# ============================================================
# 4) 恢复默认：清空保存 = 删覆盖 + 回出厂基线
# ============================================================
def case_reset(client):
    print("\n4) 恢复默认：PUT 空文本 = 删覆盖 + 回出厂基线")
    for endpoint, path_attr, _base, default_attr, label in CARDS:
        res = client.put(endpoint, json={"text": "   \n  "})
        ok(res.status_code == 200, "%s 清空保存 -> 200" % label)
        d = res.json()
        ok(d.get("custom") is False and d.get("source") == "baseline",
           "%s 恢复后 custom=false / source=baseline" % label)
        ok(d.get("text") == getattr(PF, default_attr), "%s 恢复后文本 = 出厂基线" % label)
        ok(not Path(getattr(PF, path_attr)).exists(), "%s 自定义文件已删除" % label)
        ok(client.get(endpoint).json().get("text") == getattr(PF, default_attr),
           "%s 重新载入仍是出厂基线" % label)


# ============================================================
# 5) 同步到出厂：写新基线 + 清覆盖
# ============================================================
def case_sync(client):
    print("\n5) 同步到出厂：POST sync -> 写新基线 + 清覆盖；空内容 400")
    new_base = "新出厂：工具规划只输出 JSON，最多 1 个只读工具。"
    res = client.post("/api/tool_plan_sys/sync", json={"text": new_base})
    ok(res.status_code == 200, "POST 工具规划 sync -> 200")
    d = res.json()
    ok(d.get("ok") is True and d.get("custom") is False and d.get("source") == "baseline",
       "sync 返回 ok/custom=false/source=baseline")
    ok(d.get("text") == new_base, "sync 回显新基线")
    bl = PF.FACTORY_DIR / "tool_plan_sys.md"
    ok(bl.read_text(encoding="utf-8").strip() == new_base, "出厂基线文件已更新")
    ok(not PF.TOOL_PLAN_PATH.exists(), "sync 顺手清掉自定义覆盖（状态最干净）")
    ok(client.get("/api/tool_plan_sys").json().get("text") == new_base,
       "之后 GET = 新基线")
    # 先自定义再 sync：覆盖被清掉，生效文本 = 新基线
    client.put("/api/tool_plan_sys", json={"text": "临时自定义"})
    client.post("/api/tool_plan_sys/sync", json={"text": new_base})
    d2 = client.get("/api/tool_plan_sys").json()
    ok(d2.get("text") == new_base and d2.get("custom") is False,
       "自定义后再 sync -> 生效文本回到新基线")
    ok(client.post("/api/tool_plan_sys/sync", json={"text": "  "}).status_code == 400,
       "sync 空内容 -> 400")
    # 记忆收尾同步
    mem_base = "新出厂：记忆收尾只输出 memory_candidates，不写不发。"
    r = client.post("/api/memory_close_sys/sync", json={"text": mem_base})
    ok(r.status_code == 200 and (PF.FACTORY_DIR / "memory_close_sys.md")
       .read_text(encoding="utf-8").strip() == mem_base, "记忆收尾 sync 写入新基线")
    ok(client.get("/api/memory_close_sys").json().get("text") == mem_base,
       "记忆收尾 GET = 新基线")


# ============================================================
# 6) 参数契约 + 旧卡片不破
# ============================================================
def case_contract(client, app):
    print("\n6) 参数契约 + 旧提示词路由仍在")
    for endpoint, _p, _b, _d, label in CARDS:
        r = client.put(endpoint, json={})
        ok(r.status_code == 400, "%s 缺 text -> 400" % label)

    paths = app.openapi().get("paths", {}) or {}
    for p in ("/api/persona", "/api/kbplan_sys", "/api/tail_reminder", "/api/summary_sys",
              "/api/search_sys", "/api/sticker_tags", "/api/tool_desc",
              "/api/tool_plan_sys", "/api/memory_close_sys"):
        ok(p in paths, "路由仍在：%s" % p)
    for name in ("SUMMARY_PATH", "SEARCH_PATH", "STICKER_PATH", "TAIL_PATH", "SUMMARY_DEFAULT",
                 "SEARCH_DEFAULT", "write_baseline", "clear_custom", "strip_md",
                 "tool_plan_text", "memory_close_text"):
        ok(hasattr(PF, name), "prompt registry 仍导出 %s" % name)
    ok(PF.strip_md("**加粗**") == "加粗", "strip_md 行为未变")
    # 两张新卡的方法齐全（GET/PUT + POST sync）
    for p, need in (("/api/tool_plan_sys", {"GET", "PUT"}),
                    ("/api/memory_close_sys", {"GET", "PUT"}),
                    ("/api/tool_plan_sys/sync", {"POST"}),
                    ("/api/memory_close_sys/sync", {"POST"})):
        got = {str(m).upper() for m in (paths.get(p) or {})}
        ok(need <= got, "%s 支持 %s（实际 %s）"
           % (p, "/".join(sorted(need)), "/".join(sorted(got)) or "无"))


# ============================================================
# 7) 工具规划统一提示词（task-19）
# ============================================================
def case_unified_tool_prompt():
    print("\n7) 工具规划统一提示词：角色 + search/web_search + 调用/不调用示例")
    baseline = (BASE / "prompts" / "defaults" / "tool_plan_sys.md").read_text(encoding="utf-8")
    for label, text in (("默认基线", baseline), ("TOOL_PLAN_DEFAULT", PF.TOOL_PLAN_DEFAULT)):
        ok("工具规划器" in text and "当前任务" in text, "%s 含角色/任务" % label)
        ok("search" in text and "web_search" in text, "%s 含两个工具说明" % label)
        ok("调用时输出格式示例" in text, "%s 含调用格式示例" % label)
        ok("不调用时输出格式示例" in text, "%s 含不调用格式示例" % label)
        ok("need_tools" in text and "calls" in text, "%s 含 JSON 兜底格式" % label)
        ok("不要调用不在其中的工具" in text, "%s 提醒按运行时 tools 为准" % label)
    ok(baseline.strip() == PF.TOOL_PLAN_DEFAULT.strip(),
       "prompts/defaults 与 TOOL_PLAN_DEFAULT 文案一致（不漂移）")


# ============================================================
# 8) 前端契约（静态）
# ============================================================
def case_tool_catalog(client):
    print("\n7) 工具目录说明：search（只读）+ web_search（可改）；模型工具 items 仍在")
    d = client.get("/api/tool_desc").json()
    cat = d.get("catalog") or []
    names = [x.get("name") for x in cat]
    ok("search" in names, "目录含 search（第 2 次规划工具）")
    ok("web_search" in names, "目录含 web_search（第 2 次规划工具）")
    s = next((x for x in cat if x.get("name") == "search"), {})
    w = next((x for x in cat if x.get("name") == "web_search"), {})
    ok(s.get("editable") is False and s.get("source") == "registry",
       "search 是协议定义只读（editable=false / source=registry）")
    ok(bool(str(s.get("text") or "").strip()), "search 有说明文本")
    ok(w.get("editable") is True, "web_search 仍可改（editable=true）")
    ok("editable" in d and "items" in d, "老字段 items/editable 保留（其它调用方不破）")
    tools = client.get("/api/tools").json()
    llm = [x.get("name") for x in (tools.get("items") or [])]
    ok("save_memory" in llm, "/api/tools items 含 save_memory（模型工具区要显示）")
    ok("web_search" in llm, "/api/tools items 含 web_search（模型工具区要显示）")


def case_frontend():
    print("\n8) 前端契约（方案 A）：分组 / 删记忆收尾卡 / 工具目录 / 摘要卡 / 时间线 / 用量 / 模型工具")
    html = (WEB / "index.html").read_text(encoding="utf-8")
    js = web_js_text(WEB)
    persona_js = (WEB / "js" / "pages" / "21-persona.js").read_text(encoding="utf-8")
    # 1. 左侧分组 + 阶段徽标
    ok(html.count('class="pm-group"') == 6, "左侧 6 个阶段分组（主回复基础/检索规划/工具规划/主回复/记忆判断/后台任务）")
    for grp in ("主回复基础", "检索规划", "工具规划", "主回复", "记忆判断", "后台任务"):
        ok(grp in html, "分组标题存在：%s" % grp)
    ok("第 1 次" not in html and "第 2 次" not in html and "第 3 次" not in html
       and "第 4 次" not in html, "可见文案不再出现「第 N 次」")
    ok("R1" not in html and "R2" not in html and "R3" not in html and "R4" not in html,
       "可见文案不再出现 R1/R2/R3/R4")
    ok(html.count('class="pm-badge"') >= 8, "每个菜单项都有阶段徽标（>=8 个）")
    ok(html.count('class="pcard-badge"') >= 8, "每张卡头部都有阶段徽标（>=8 个）")
    # 2. 删记忆收尾卡
    ok('data-pshow="memclose"' not in html and 'data-pcard="memclose"' not in html,
       "记忆收尾提示词 菜单/卡片已删除")
    ok('id="memCloseText"' not in html,
       "旧记忆收尾编辑框已删除")
    ok('id="auxRowsMemory"' in html,
       "记忆标准卡有 aux.memory 模型选择器")
    ok("renderAux('#auxRowsMemory', ['memory']" in persona_js,
       "记忆标准卡渲染 aux.memory 选择器")
    ok("function loadMemoryClose" not in js and "saveMemoryClose" not in js,
       "前端不再有记忆收尾加载/保存函数")
    # 3. 工具规划：一张卡、一个可编辑文本框（task-19）
    ok(html.count('data-pshow="toolplan"') == 1 and 'data-pshow="tool"' not in html,
       "工具规划只剩一个菜单项")
    ok(html.count('<div data-pcard="toolplan"') == 1 and 'data-pcard="tool"' not in html,
       "只有一张工具规划卡")
    ok("🧰 工具规划</h2>" in html and "工具规划提示词与工具目录" not in html,
       "菜单/卡标题统一为「工具规划」")
    ok(html.count('id="toolPlanText"') == 1, "只有一个可编辑文本框 #toolPlanText")
    ok('id="toolDescBox"' not in html and 'id="toolDescMeta"' not in html
       and 'id="toolDescReload"' not in html,
       "独立工具目录框已删除（不再有第二个 textarea）")
    ok('id="auxRowsToolPlan"' in html and 'id="toolPlanAdvanced"' in html,
       "保留辅助模型选择器 + 高级设置折叠")
    # 🔴 2026-12-05（阶段 6 小字精简）：原文案「一个文本框就是全部提示词…tools schema 由调用方
    #    自动挂载」被精简成「判断这一轮要不要用工具、用哪个。不回答用户，只做决定。」——
    #    实现细节（schema 由调用方挂载）删掉了，但「只有一个可编辑框」这个**契约**没变，
    #    所以保护意图改成钉结构：只有一个 #toolPlanText，且没有第二个工具说明框。
    ok(html.count('id="toolPlanText"') == 1 and 'id="toolDescBox"' not in html,
       "工具规划只有一个可编辑框（精简文案后仍钉结构，不钉旧措辞）")
    ok("loadToolDesc();" not in persona_js,
       "loadPersona 不再调用 loadToolDesc（后端接口保留兼容）")
    ok("联网工具说明（模型什么时候该调它们）" not in html, "旧工具卡不再存在")
    ok("function toolRegLlmCard" in js and "模型工具（LLM tools）" in js,
       "公共工具页有独立「模型工具（LLM tools）」区")
    # 4. 摘要卡 + aux.summary
    ok('data-pshow="summary"' in html and 'data-pcard="summary"' in html,
       "后台「摘要压缩」卡存在")
    ok('id="auxRowsSummary"' in html, "摘要卡有 aux.summary 模型选择器容器")
    ok("renderAux('#auxRowsSummary', ['summary']" in persona_js,
       "摘要卡渲染 aux.summary 选择器")
    ok('id="sumBgEvent"' in html and 'id="sumBgList"' in html,
       "摘要卡有当前摘要列表 + 最近一次压缩事件")
    # 🔴 2026-12-05（阶段 7 人设按需加载）：loadPersona 不再一次拉全部 8 张卡，
    #    改成 PERSONA_CARD_LOADERS 按需拉。保护意图 = 「摘要卡有 loader、且在按需表里」。
    ok("function loadSummaryCard" in persona_js and "summary: loadSummaryCard" in persona_js,
       "摘要卡在按需加载表里（PERSONA_CARD_LOADERS.summary）")
    # 2026-12-06 夜（审计 A02 + 切号必须重拉）：loadPersona 增加可选 force —— **切号**时用

    ok("function personaLoadCard" in persona_js and "personaLoadCard(personaCurrentCard(" in persona_js,
       "loadPersona 只拉当前可见的那张卡（不再并发 10+ 个 GET）")
    ok("loadPersona(true)" in (WEB / "js" / "pages" / "70-accounts.js").read_text(encoding="utf-8"),
       "切号后强制重拉人设当前卡（force=true，缓存里的正文是旧号的）")
    # 5. 摘要压缩 = 独立后台事件（上下文页右侧）
    ok('id="sumEventBox"' in html and "function loadSummaryEvent" in js,
       "上下文页有独立摘要后台事件容器 + 渲染函数")
    ok("上一轮摘要" in js and "压缩范围" in js and "压缩水位" in js,
       "后台事件显示当前/上一轮摘要、范围、水位")
    # 6. 上下文时间线：业务名（检索规划/工具规划/工具执行/主回复/记忆判断）+ 空输出
    v2 = (WEB / "js" / "modals" / "context" / "10-v2.js").read_text(encoding="utf-8")
    for stage in ("检索规划", "工具规划", "工具执行", "主回复", "记忆判断"):
        ok(stage in v2, "时间线含阶段名 %s" % stage)
    ok("'R1'" not in v2 and "'R2'" not in v2 and "'R3'" not in v2 and "'R4'" not in v2,
       "时间线不再使用 R1/R2/R3/R4 作为可见阶段名")
    # 🔴 2026-12-06（用户：「左边看不懂」）：工具规划/执行/耗时三块合成**一个** toolRunHtml，
    #    旧的 toolPlanHtml / execHtml 已删（同一件事只准画一块）。
    for fn in ("toolRunHtml", "memoryHtml", "emptyNoteHtml"):
        ok(("function " + fn) in v2, "时间线有 %s" % fn)
    ok("工具执行" in v2 and "空输出" in v2 and "这轮用了" in v2,
       "时间线展示工具执行 / 空输出 / 人话工具清单")
    ok('ctxv2-node disabled">📤 发送' not in v2, "不可点击的「发送」卡已移除（改为纯信息）")
    ok("发送成功后才执行" not in v2 and "发送成功后才会做记忆判断" in v2,
       "发送 → 记忆判断 关系改为纯信息说明")
    # 7. 用量页：新增 toolplan / memory_judge
    utils = (WEB / "js" / "core" / "10-utils.js").read_text(encoding="utf-8")
    for kind in ("toolplan", "memory_judge", "memory_close", "kbplan", "reply", "summary",
                 "digest", "search"):
        ok((kind + ":") in utils, "用途映射含 %s" % kind)
    usage = (WEB / "js" / "pages" / "30-usage.js").read_text(encoding="utf-8")
    detail = (WEB / "js" / "pages" / "50-usage-detail.js").read_text(encoding="utf-8")
    ok("llmKindLabel" in usage and "llmKindDesc" in usage, "按用途拆分用中文名 + 说明")
    ok("llmKindLabel" in detail and "llmKindDesc" in detail, "用量明细筛选用业务名 + 协议名")
    ok("toolplan: { stage: '工具规划'" in utils and "memory_judge: { stage: '记忆判断'" in utils,
       "新增调用有业务名（工具规划 / 记忆判断）")
    ok("记忆收尾（旧）" in utils and "仅兼容读取" in utils,
       "旧 memory_close 标「记忆收尾（旧）」（B1）")
    settings = (WEB / "js" / "pages" / "40-settings.js").read_text(encoding="utf-8")
    ok("name: '工具规划'" in settings and "name: '记忆判断'" in settings,
       "模型页 aux 文案统一工具规划 / 记忆判断（B11）")
    ok("第 1 次" not in settings and "第 2 次" not in settings and "第 4 次" not in settings,
       "aux 文案不再出现「第 N 次」")
    # 🔴 2026-12-05（阶段 6）：这条原本钉的是「文案里列出了框里有什么」——
    #    那是给用户看的实现清单（角色/task + 两工具说明 + 两种格式示例），精简后删了。
    #    真正要保护的是「只有一个框」（上面那条已钉）+ 「没有第二个工具说明卡」（第 334 行）。
    ok('id="toolPlanText"' in html and "联网工具说明（模型什么时候该调它们）" not in html,
       "工具规划卡仍只有一个框、旧工具卡仍不存在（精简文案后改钉结构）")
    ok("docs/00_契约/08" not in html, "UI 不再引用旧契约 08")
    v2_src = (WEB / "js" / "modals" / "context" / "10-v2.js").read_text(encoding="utf-8")
    ok("memory_judge" in v2_src and "memory_close" in v2_src,
       "时间线读 memory_judge 并兼容 memory_close（A1）")
    ok("empty_output" in v2_src and "planError" in v2_src,
       "时间线把 empty_output 当合法空输出（A2）")


def main():
    isolate_prompt_files()
    app, client = make_client()
    case_load_defaults(client)
    case_baseline_wins(client)
    case_save_reload(client)
    case_reset(client)
    case_sync(client)
    case_contract(client, app)
    case_unified_tool_prompt()
    case_tool_catalog(client)
    case_frontend()
    print()
    if RESULTS["fail"]:
        print("[FAIL] %d/%d 项失败"
              % (RESULTS["fail"], RESULTS["pass"] + RESULTS["fail"]))
        return 1
    print("[OK] 共 %d 项检查通过" % RESULTS["pass"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
