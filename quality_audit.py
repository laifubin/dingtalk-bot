# -*- coding: utf-8 -*-
"""离线回答质量审计（owner 2026-12-03 ②：低分案例回流优化提示词）。

用法：
    python quality_audit.py [N]        # 抽样最近 N 条（默认 30）

读取 answer_log.jsonl 里 bot-a 的真实问答，用强模型（STRONG_CHAIN）
逐条按「准确性/相关性/完整性/语气」四维打分，输出：
  - quality_report.md   汇总报告（平均分、低分率、问题标签统计、逐条明细）
  - 低分案例（总分 < 12/20 或出现幻觉/泄漏标签）单独列出，供回流优化提示词。
"""
import json
import os
import sys
from collections import Counter

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.chdir(os.path.dirname(os.path.abspath(__file__)))

import bot as g

QA_LOG = g._QA_LOG_FILE
REPORT = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                      "quality_report.md")

SCORE_SYSTEM = (
    "你是回答质量质检员。根据【问题】和【回答】打分，只基于这两者判断：\n"
    "- 准确性(1-5)：回答中的事实/推断是否有依据、有无编造\n"
    "- 相关性(1-5)：是否回答了问题本身，有无答非所问\n"
    "- 完整性(1-5)：是否覆盖问题的要点（多问是否漏答）\n"
    "- 语气(1-5)：是否自然、简洁、适合群聊\n"
    "严格输出 JSON（不要其他文字）：\n"
    '{"accuracy":x,"relevance":x,"completeness":x,"tone":x,'
    '"low":true/false,'
    '"tags":["幻觉"|"提示词泄漏"|"答非所问"|"空洞泛谈"|"漏答"|"过时信息"|"无"],'
    '"note":"一句话改进建议（面向提示词优化）"}\n'
    "判定 low=true 的条件：任一维度 <=2，或 accuracy+relevance <=5，"
    "或 tags 里有 幻觉/提示词泄漏/答非所问。"
)


def load_entries(n):
    if not os.path.exists(QA_LOG):
        return []
    with open(QA_LOG, encoding="utf-8") as f:
        rows = [json.loads(x) for x in f if x.strip()]
    return rows[-n:]


def score_one(entry):
    q = (entry.get("question") or "")[:300]
    a = (entry.get("answer") or "")[:1200]
    user = (f"【问题】{q}\n【回答】{a}")
    raw = g.llm_request(
        [{"role": "system", "content": SCORE_SYSTEM},
         {"role": "user", "content": user}],
        prefer_chain=g.STRONG_CHAIN or None,
        max_tokens=300, temperature=0.1,
    )
    raw = (raw or "").strip()
    m = None
    for token in ("{",):
        i = raw.find(token)
        if i >= 0:
            j = raw.rfind("}")
            if j > i:
                m = raw[i:j + 1]
            break
    if not m:
        raise ValueError(f"no json in reply: {raw[:120]}")
    data = json.loads(m)
    total = (int(data.get("accuracy", 0)) + int(data.get("relevance", 0))
             + int(data.get("completeness", 0)) + int(data.get("tone", 0)))
    return {
        "ts": entry.get("ts"), "intent": entry.get("intent"),
        "model": entry.get("model"), "q": q, "a": a,
        "scores": data, "total": total,
        "low": bool(data.get("low")) or total < 12,
    }


def main(n=30):
    entries = load_entries(n)
    if not entries:
        print("answer_log.jsonl 为空，暂无样本可审计")
        return
    results, failed = [], 0
    for i, e in enumerate(entries, 1):
        try:
            r = score_one(e)
            results.append(r)
            print(f"[{i}/{len(entries)}] {r['total']}/20 low={r['low']} "
                  f"{r['scores'].get('tags')} {r['q'][:40]}")
        except Exception as exc:
            failed += 1
            print(f"[{i}/{len(entries)}] 评分失败: {str(exc)[:100]}")
    if not results:
        print("全部评分失败")
        return
    avg = sum(r["total"] for r in results) / len(results)
    lows = [r for r in results if r["low"]]
    tag_stat = Counter(t for r in lows for t in r["scores"].get("tags", [])
                       if t and t != "无")
    intent_stat = Counter(r["intent"] for r in results)

    def bar(v):
        return "★" * int(v) + "☆" * (5 - int(v))

    md = ["# 回答质量离线审计报告", "",
          f"- 样本：{len(results)} 条（评分失败 {failed} 条），"
          f"平均总分 **{avg:.1f}/20**",
          f"- 低分案例：**{len(lows)} 条**（{len(lows) / len(results) * 100:.0f}%）",
          f"- 意图分布：{dict(intent_stat)}",
          f"- 低分标签统计：{dict(tag_stat) if tag_stat else '无'}", ""]
    if lows:
        md += ["## 低分案例（回流优化提示词）", ""]
        for r in lows:
            md += [f"### [{r['ts']}] {r['intent']} 总分 {r['total']}/20 "
                   f"准{r['scores'].get('accuracy')}/相{r['scores'].get('relevance')}"
                   f"/完{r['scores'].get('completeness')}/语{r['scores'].get('tone')}",
                   f"- 标签：{r['scores'].get('tags')}",
                   f"- 建议：{r['scores'].get('note')}",
                   f"- **问题**：{r['q']}",
                   f"- **回答**：{r['a'][:500]}", ""]
    md += ["## 全部明细", ""]
    md += [f"| 时间 | 意图 | 总分 | 低分 | 问题 |",
           f"| --- | --- | --- | --- | --- |"]
    for r in results:
        md.append(f"| {r['ts']} | {r['intent']} | {r['total']}/20 | "
                  f"{'⚠️' if r['low'] else ''} | {r['q'][:30]} |")
    with open(REPORT, "w", encoding="utf-8") as f:
        f.write("\n".join(md))
    print(f"\n平均 {avg:.1f}/20，低分 {len(lows)}/{len(results)}"
          f"，报告已写入 {REPORT}")


if __name__ == "__main__":
    n = int(sys.argv[1]) if len(sys.argv) > 1 else 30
    main(n)
