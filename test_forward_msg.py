#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""forward_msg 单元测试：只测解析/拼装/路由，不发真实 dws 消息。"""
import forward_msg as fwd


def test_match_command():
    assert fwd.match_command("@bot-a /转发给 张三 你好") == ("person", "张三 你好")
    assert fwd.match_command("/转发到 「示例群」 大家好") == ("group", "「示例群」 大家好")
    assert fwd.match_command("/转发给") == ("person", "")
    assert fwd.match_command("/转发到\t示例群 hi") == ("group", "示例群 hi")
    assert fwd.match_command("普通聊天") is None


def test_parse_target_body():
    assert fwd.parse_target_body("张三 你好 世界") == ("张三", "你好 世界")
    assert fwd.parse_target_body("「示例群」 各位好") == ("示例群", "各位好")
    assert fwd.parse_target_body("张三") == ("张三", "")
    assert fwd.parse_target_body("") == ("", "")


def test_quoted_text():
    assert fwd.quoted_text({"quoted_message": {"content": "引用原文"}}) == "引用原文"
    assert fwd.quoted_text({"quotedMessage": {"text": " orig "}}) == "orig"
    assert fwd.quoted_text({}) == ""
    assert fwd.quoted_text({"quoted_message": "not-a-dict"}) == ""


def test_build_message_header_and_cap():
    old_header = fwd.FWD.get("include_header")
    old_cap = fwd.FWD.get("max_chars")
    try:
        fwd.FWD["include_header"] = True
        fwd.FWD["max_chars"] = 10
        out = fwd.build_message("管理员", "这是一段很长很长的文本")
        assert out.startswith("【管理员 转发】\n"), out
        assert out.endswith("…"), out
        fwd.FWD["include_header"] = False
        assert fwd.build_message("管理员", "原文") == "原文"
        fwd.FWD.pop("include_header", None)
        assert fwd.build_message("管理员", "**原文**") == "**原文**"
    finally:
        for key, value in (("include_header", old_header), ("max_chars", old_cap)):
            if value is None:
                fwd.FWD.pop(key, None)
            else:
                fwd.FWD[key] = value


def test_split_items_keeps_markdown():
    payload = "## 第一条\n\n- a\n- b\n===\n**第二条**\n\n> 引用"
    assert fwd.split_items(payload) == [
        "## 第一条\n\n- a\n- b",
        "**第二条**\n\n> 引用",
    ]
    assert fwd.split_items("只有一条\n\n保留空行") == ["只有一条\n\n保留空行"]


def test_quoted_texts():
    event = {
        "quoted_messages": [{"content": "第一条"}, {"text": "第二条"}],
        "quoted_message": {"content": "第一条"},
    }
    assert fwd.quoted_texts(event) == ["第一条", "第二条"]
    assert fwd.quoted_texts({"quoted_message": {"content": "单条"}}) == ["单条"]
    assert fwd.quoted_texts({}) == []


def test_handle_command_routes_and_gates():
    old = (fwd.is_enabled, fwd.is_admin, fwd.send_forward)
    sent = []
    replies = []
    try:
        fwd.is_enabled = lambda: True
        fwd.is_admin = lambda sender, sid: sender == "管理员"
        fwd.send_forward = lambda kind, target, message: sent.append(
            (kind, target, message))
        event = {"quoted_message": {"content": "引用原文"}}

        assert fwd.handle_command("管理员", "id1", event, "/转发给 张三",
                                  replies.append) is True
        assert sent == [("person", "张三", "引用原文")], sent
        assert "已转发到个人" in replies[-1]

        # 多条：合并为一条 markdown，保留各段格式，不加转发头。
        sent.clear()
        assert fwd.handle_command("管理员", "id1", {},
                                  "/转发给 张三 ## 一\n\n- a\n===\n**二**",
                                  replies.append) is True
        assert len(sent) == 1, sent
        assert sent[0][2] == "## 一\n\n- a\n\n---\n\n**二**", sent
        assert "已合并转发 2 条" in replies[-1]

        # 引用消息列表同样合并转发。
        sent.clear()
        multi = {"quoted_messages": [{"content": "**甲**"}, {"content": "- 乙"}]}
        assert fwd.handle_command("管理员", "id1", multi, "/转发到 示例群",
                                  replies.append) is True
        assert len(sent) == 1 and sent[0][2] == "**甲**\n\n---\n\n- 乙", sent

        assert fwd.handle_command("管理员", "id1", {}, "/转发到 示例群 各位好",
                                  replies.append) is True
        assert sent[-1][0] == "group" and sent[-1][1] == "示例群"

        # 非管理员：不消费消息，也不发送。
        before = len(sent)
        assert fwd.handle_command("别人", "id2", {}, "/转发给 张三 你好",
                                  replies.append) is False
        assert len(sent) == before

        # 普通聊天不是命令：不消费。
        assert fwd.handle_command("管理员", "id1", {}, "早上好",
                                  replies.append) is False

        # dws 失败：消息被消费并给出错误说明，不抛出。
        def boom(kind, target, message):
            raise RuntimeError("dws down")
        fwd.send_forward = boom
        assert fwd.handle_command("管理员", "id1", {}, "/转发给 张三 你好",
                                  replies.append) is True
        assert "失败" in replies[-1]
    finally:
        fwd.is_enabled, fwd.is_admin, fwd.send_forward = old


def test_parse_count_request():
    assert fwd.parse_count_request("上面10条") == ("all", 10)
    assert fwd.parse_count_request("左边5条") == ("others", 5)
    assert fwd.parse_count_request("右边二条") == ("self", 2)
    assert fwd.parse_count_request("最近 十五条") == ("all", 15)
    assert fwd.parse_count_request("普通内容") is None


def test_history_items_side_and_order():
    rows = [
        {"messageId": "cmd", "sender": "管理员", "senderId": "id1",
         "text": "/转发给 张三 上面2条", "createTime": "2026-12-09 10:03:00"},
        {"messageId": "m2", "sender": "管理员", "senderId": "id1",
         "text": "**自述**", "createTime": "2026-12-09 10:02:00"},
        {"messageId": "m1", "sender": "别人", "senderId": "x",
         "text": "他人发言", "createTime": "2026-12-09 10:01:00"},
    ]
    got = fwd.history_items(rows, "all", 2, "管理员", "id1", "cmd")
    assert len(got) == 2 and "他人发言" in got[0] and "自述" in got[1], got
    assert fwd.history_items(rows, "self", 2, "管理员", "id1", "cmd") == [
        "**管理员**（2026-12-09 10:02:00）\n**自述**"
    ]
    assert len(fwd.history_items(rows, "others", 2, "管理员", "id1", "cmd")) == 1


def test_count_request_merges_history():
    old = (fwd.is_enabled, fwd.is_admin, fwd.send_forward, fwd.fetch_recent_messages)
    sent = []
    replies = []
    rows = [
        {"messageId": "cmd", "sender": "管理员", "senderId": "id1",
         "text": "/转发给 张三 上面2条"},
        {"messageId": "m2", "sender": "管理员", "senderId": "id1", "text": "**二**"},
        {"messageId": "m1", "sender": "别人", "senderId": "x", "text": "一"},
    ]
    try:
        fwd.is_enabled = lambda: True
        fwd.is_admin = lambda sender, sid: sender == "管理员"
        fwd.fetch_recent_messages = lambda cid, n: rows
        fwd.send_forward = lambda kind, target, message: sent.append(
            (kind, target, message))
        event = {"conversation_id": "cid", "message_id": "cmd"}
        assert fwd.handle_command("管理员", "id1", event, "/转发给 张三 上面2条",
                                  replies.append) is True
        assert len(sent) == 1 and "一" in sent[0][2] and "**二**" in sent[0][2], sent
        assert sent[0][2].index("一") < sent[0][2].index("**二**")
        assert "已合并转发 2 条" in replies[-1]

        sent.clear()
        assert fwd.handle_command("管理员", "id1", event, "/转发给 张三 右边1条",
                                  replies.append) is True
        assert len(sent) == 1 and "**管理员**" in sent[0][2], sent
    finally:
        (fwd.is_enabled, fwd.is_admin, fwd.send_forward,
         fwd.fetch_recent_messages) = old


def test_send_forward_uses_markdown():
    old_run = fwd.subprocess.run

    class Proc:
        returncode = 0
        stdout = '{"ok":true}'
        stderr = ""

    seen = {}

    def fake_run(cmd, **kwargs):
        seen["cmd"] = cmd
        seen["input"] = kwargs.get("input")
        return Proc()

    try:
        fwd.subprocess.run = fake_run
        fwd.send_forward("person", "张三", "**原文**")
        assert "--markdown" in seen["cmd"], seen["cmd"]
        assert "--text" not in seen["cmd"], seen["cmd"]
        assert seen["input"] == "**原文**"
    finally:
        fwd.subprocess.run = old_run


if __name__ == "__main__":
    for fn in (
        test_match_command,
        test_parse_target_body,
        test_quoted_text,
        test_quoted_texts,
        test_split_items_keeps_markdown,
        test_parse_count_request,
        test_history_items_side_and_order,
        test_build_message_header_and_cap,
        test_send_forward_uses_markdown,
        test_handle_command_routes_and_gates,
        test_count_request_merges_history,
    ):
        fn()
        print("PASS", fn.__name__)
