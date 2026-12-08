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
    finally:
        for key, value in (("include_header", old_header), ("max_chars", old_cap)):
            if value is None:
                fwd.FWD.pop(key, None)
            else:
                fwd.FWD[key] = value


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
        assert sent == [("person", "张三", "【管理员 转发】\n引用原文")], sent
        assert "已转发到个人" in replies[-1]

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


if __name__ == "__main__":
    for fn in (
        test_match_command,
        test_parse_target_body,
        test_quoted_text,
        test_build_message_header_and_cap,
        test_handle_command_routes_and_gates,
    ):
        fn()
        print("PASS", fn.__name__)
