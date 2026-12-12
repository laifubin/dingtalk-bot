# -*- coding: utf-8 -*-
"""兜底链路耗时基准：测量“不命中本地意图”时的端到端响应耗时。

除最终发送外全部真实调用：
    analyse_intent_for_mode（本地引擎 / Dify 或本地 LLM 分类 / 指代消解）→
    ask_llm（回答生成）→ 发送（已 stub，不打扰群）

用法：
    python bench_fallback_latency.py
    python bench_fallback_latency.py "对于员工劳动合同关系转移这件事怎么看？"
    python bench_fallback_latency.py --reset-circuit
    python bench_fallback_latency.py --force-circuit-open
    python bench_fallback_latency.py --no-answer

注意：会真实请求 LLM / dws，可能产生 API 费用；仅 stub 发送动作。
"""
import argparse
import io
import os
import sys
import time

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bot as g  # noqa: E402

DEFAULT_CASES = [
    "对于员工劳动合同关系转移这件事怎么看？",
    "大家中午吃什么",
    "上海今天天气怎么样",
]


def main():
    parser = argparse.ArgumentParser(description="兜底链路耗时基准")
    parser.add_argument("cases", nargs="*", help="自定义问题；不传则使用内置三条样本")
    parser.add_argument(
        "--reset-circuit", action="store_true",
        help="开始时清零 Dify 分类熔断状态，便于复现首次失败链路",
    )
    parser.add_argument(
        "--force-circuit-open", action="store_true",
        help="强制视为熔断已打开，测量稳定态（跳过 Dify 白等）",
    )
    parser.add_argument(
        "--no-answer", action="store_true",
        help="只测意图分析，不调用回答生成",
    )
    args = parser.parse_args()

    backend = str(g.DIFY_CFG.get("classify_backend") or "local").lower()
    threshold = max(1, int(g.DIFY_CFG.get("classify_fail_threshold", 2)))
    cooldown = max(30, int(g.DIFY_CFG.get("classify_fail_cooldown", 600)))
    if args.reset_circuit:
        g._DIFY_CLASSIFY_FAILS = 0
        g._DIFY_CLASSIFY_OPEN_UNTIL = 0.0
    if args.force_circuit_open:
        g._DIFY_CLASSIFY_OPEN_UNTIL = time.time() + cooldown
    circuit = "OPEN" if g._dify_classify_tripped() else "CLOSED"
    print(f"[配置] classify_backend={backend} threshold={threshold} "
          f"cooldown={cooldown}s circuit={circuit}")
    print("[说明] 仅 stub 发送；意图分类、回答生成、dws 上下文均为真实调用。")

    sent = []
    g.send_webhook = lambda text, at_user_ids=None: (sent.append(text) or True)
    g.send_webhook_markdown = (
        lambda text, title=None, at_user_ids=None: (sent.append(text) or True)
    )

    owner = str((g.CFG.get("identity") or {}).get("owner_name") or "测试用户")
    event = {"sender": owner, "conversation_id": g.CFG["conversation_id"]}
    cases = args.cases or DEFAULT_CASES
    totals = []

    for content in cases:
        print("\n=== " + content[:60] + " ===")
        t0 = time.time()
        try:
            intent, words, low = g.analyse_intent_for_mode(
                event, content, msg_id="latency-probe", low_conf_ask=True,
                requester_at_ids=[], mode="@助手",
            )
            t1 = time.time()
            intent_sec = t1 - t0
            print(f"[意图分析] {intent_sec:.2f}s  "
                  f"type={intent.get('type')} low_conf={low}")
            if low:
                print("  -> low_conf 直接返回，未生成回答")
                totals.append(intent_sec)
                continue
            if args.no_answer:
                print(f"[总耗时]   {intent_sec:.2f}s（未生成回答）")
                totals.append(intent_sec)
                continue
            answer = g.ask_llm(words or content, owner)
            t2 = time.time()
            total = t2 - t0
            print(f"[生成回答] {t2-t1:.2f}s  len={len(answer or '')}")
            print(f"[总耗时]   {total:.2f}s")
            totals.append(total)
        except Exception as exc:
            print(f"ERROR {type(exc).__name__}: {str(exc)[:300]}")

    if totals:
        print(f"\n[平均耗时] {sum(totals) / len(totals):.2f}s "
              f"({len(totals)}/{len(cases)} 条成功)")


if __name__ == "__main__":
    main()
