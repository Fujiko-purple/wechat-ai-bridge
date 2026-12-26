import unittest
from unittest.mock import Mock, patch

from bridge.core import Conversation, segments
from bridge.transport import ilink, model, post
from bridge.wechat import Bridge


def dm(text="hello", peer="test-a", event=1):
    return dict(from_user_id=peer, message_id=event, message_type=1,
                context_token="synthetic-context",
                item_list=[{"type": 1, "text_item": {"text": text}}])


class Tests(unittest.TestCase):
    def setUp(self):
        self.ai = Mock(return_value="one\n\ntwo")
        self.chat = Conversation("example persona", [self.ai])
        self.call = Mock()
        self.bot = Bridge(self.chat, {"test-a", "test-b"}, self.call)

    def test_protocol_and_minimization(self):
        self.bot.handle(dm())
        self.assertEqual(self.ai.call_args.args[0], [
            {"role": "system", "content": "example persona"},
            {"role": "user", "content": "hello"}])
        self.assertEqual(self.call.call_count, 2)
        for call, word in zip(self.call.call_args_list, ["one", "two"]):
            op, data = call.args
            self.assertEqual(op, "sendmessage")
            self.assertEqual(data["msg"]["context_token"], "synthetic-context")
            self.assertEqual(data["msg"]["to_user_id"], "test-a")
            self.assertEqual(data["msg"]["item_list"][0]["text_item"]["text"], word)

    def test_filters(self):
        for change in [dict(group_id="group"), dict(message_type=2), dict(context_token=""),
                       dict(from_user_id="other"), dict(item_list=[{"type": 2}]),
                       dict(message_id=None)]:
            self.bot.handle({**dm(), **change})
        self.ai.assert_not_called()
        self.call.assert_not_called()

    def test_duplicate_and_isolation(self):
        self.bot.handle(dm())
        self.bot.handle(dm())
        self.bot.handle(dm("new", "test-b"))
        self.assertEqual(self.ai.call_count, 2)
        self.assertEqual(len(self.ai.call_args.args[0]), 2)

    def test_reset_and_limit(self):
        for i in range(10):
            self.bot.handle(dm(event=i))
        self.assertEqual(len(self.chat.history["test-a"]), 12)
        self.bot.handle(dm("/reset", event=10))
        self.assertNotIn("test-a", self.chat.history)
        self.assertEqual(self.ai.call_count, 10)

    def test_cursor(self):
        self.call.side_effect = [{"get_updates_buf": "next"}, {"get_updates_buf": ""}]
        self.bot.poll()
        self.bot.poll()
        self.call.assert_called_with("getupdates", {"get_updates_buf": "next"})
        self.assertEqual(self.bot.cursor, "next")

    def test_failure_does_not_commit_or_replay(self):
        self.call.side_effect = [{}, RuntimeError()]
        with self.assertRaises(RuntimeError):
            self.bot.handle(dm())
        self.bot.handle(dm())
        self.assertFalse(self.chat.history["test-a"])
        self.assertEqual(self.call.call_count, 2)

    def test_bad_event_does_not_block_batch(self):
        self.call.return_value = {"msgs": [None, dm()]}
        self.assertEqual(self.bot.poll(), 1)
        self.ai.assert_called_once()

    def test_circuit_recovery(self):
        first = Mock(side_effect=[TimeoutError(), "", "back"])
        clock = Mock(side_effect=[0, 0, 1, 1, 2, 2, 32])
        chat = Conversation("example", [first, self.ai], clock)
        send = Mock()
        for _ in range(4):
            chat.turn("peer", "text", send)
        self.assertEqual(first.call_count, 3)
        self.assertEqual(self.ai.call_count, 3)
        send.assert_called_with("back")

    def test_segments(self):
        long = "a" * 21
        self.assertEqual(segments(f"{long}\n\n{long}"), [long])
        self.assertEqual(segments("a\n\nb\n\nc\n\nd", 2), ["a\n\nb", "c\n\nd"])
        self.assertEqual(segments(" "), [])

    def test_insecure_url(self):
        with self.assertRaises(ValueError):
            post("http://example.invalid", "test", {})

    @patch("bridge.transport.post")
    def test_model(self, request):
        request.return_value = {"choices": [{"message": {"content": "reply"}}]}
        self.assertEqual(model("https://example.invalid", "test", "demo")([]), "reply")

    @patch("bridge.transport.post")
    def test_ilink_error(self, request):
        request.return_value = {"ret": -1, "errmsg": "private details"}
        with self.assertRaises(RuntimeError) as error:
            ilink("test", "getupdates", {})
        self.assertNotIn("private details", str(error.exception))

    @patch("bridge.transport.post")
    def test_inbox_to_reply(self, request):
        request.side_effect = [
            {"msgs": [dm()], "get_updates_buf": "next"},
            {"choices": [{"message": {"content": "Hello there"}}]},
            {"ret": 0},
        ]
        provider = model("https://example.invalid", "fake-model", "demo")
        bot = Bridge(Conversation("custom role", [provider]), {"test-a"},
                     lambda method, body: ilink("fake-bot", method, body))
        self.assertEqual(bot.poll(), 0)
        receive, generate, send = request.call_args_list
        self.assertTrue(receive.args[0].endswith("/getupdates"))
        self.assertEqual(generate.args[1], "fake-model")
        self.assertEqual(generate.args[2]["messages"][0]["content"], "custom role")
        self.assertNotIn("synthetic-context", str(generate))
        self.assertTrue(send.args[0].endswith("/sendmessage"))
        self.assertEqual(send.args[1], "fake-bot")
        self.assertEqual(send.args[2]["msg"]["item_list"][0]["text_item"]["text"],
                         "Hello there")
        self.assertEqual(bot.cursor, "next")
