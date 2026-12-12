# -*- coding: utf-8 -*-
"""大白话分支合并回归：合并+构建+通知必须整体识别为 branch_merge。"""
import os
import sys
import io
import json

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bot as g  # noqa: E402
from llm_capability_router import CapabilityRouter  # noqa: E402

fails = []


def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name + " " + str(detail)[:180])
    if not cond:
        fails.append(name)


TEXT = "帮我把lfb-purchase分支合并到dev和test分支，然后构建，成功后告诉许惠敏：bug都改好发到测试了"

# 1) 能力声明存在且带硬边界
catalog = g._cmd_help.command_catalog() if g._cmd_help else []
r = CapabilityRouter(lambda *a, **k: '{"type":"chat","confidence":0.9}',
                     command_catalog=catalog)
system = r.build_messages(TEXT)[0]["content"]
check("branch_merge_capability", "branch_merge" in system and "合并到" in system, len(system))
check("no_jenkins_hijack_rule", "不要只选 jenkins 而漏掉合并" in system, "")

# 2) LLM 输出被归一化：槽位齐全、不会被拆成 jenkins
answer = json.dumps({
    "type": "branch_merge", "confidence": 0.97,
    "intent_words": "把 lfb-purchase 合并到 dev 和 test 后构建，成功通知许惠敏",
    "source_branches": ["lfb-purchase"], "target_branches": ["dev", "test"],
    "build_after": "yes", "notify_names": ["许惠敏"],
    "notify_message": "bug都改好发到测试了",
}, ensure_ascii=False)
r = CapabilityRouter(lambda *a, **k: answer, cache_seconds=0)
out = r.route(TEXT)
check("route_type", out.get("type") == "branch_merge", out)
check("sources", out.get("source_branches") == ["lfb-purchase"], out.get("source_branches"))
check("targets", out.get("target_branches") == ["dev", "test"], out.get("target_branches"))
check("build_flag", out.get("build_after") == "yes", out.get("build_after"))
check("notify_slots", out.get("notify_names") == ["许惠敏"]
      and out.get("notify_message") == "bug都改好发到测试了", out)

# 3) 还原成 canonical 语法后，既有解析器给出 2 个合并组合
srcs = [str(x).strip() for x in out.get("source_branches", []) if str(x).strip()]
tgts = [str(x).strip() for x in out.get("target_branches", []) if str(x).strip()]
canonical = "、".join(srcs) + ">" + "、".join(tgts) + " 构建"
pairs = g.parse_branch_merge_intents(canonical)
check("canonical_pairs", pairs == [
    ("lfb-purchase", "dev", True), ("lfb-purchase", "test", True)], pairs)

# 4) 通知字段仍走 admin 门控：非管理员传了也会被清空
orig_fpc = None
try:
    import feedback_patch_ctl as fpc
    orig_fpc = fpc.is_admin
    fpc.is_admin = lambda *a, **k: False
    group, names, msg = g.resolve_build_notify_targets(
        {"notify_names": ["许惠敏"], "notify_message": "bug都改好发到测试了"},
        canonical, {"sender": "普通成员"}, "普通成员")
    check("admin_gate", names == [] and msg == "" and group == "", (names, msg))
finally:
    if orig_fpc is not None:
        fpc.is_admin = orig_fpc

print("RESULT:", "ALL PASS" if not fails else f"FAILED {fails}")
sys.exit(0 if not fails else 1)
