import io
import json
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

import radar


class RadarTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "history.json"
        self.state = radar.load(self.path)
        self.source = {"name": "测试来源", "kind": "rss"}
        self.old = radar.Item("测试来源", "Introducing GPT-4.1", "https://example.org/old")
        self.new = radar.Item("测试来源", "Introducing GPT-5.2", "https://example.org/new")
        self.now = 1800000000

    def collect(self, *items, error=None):
        with redirect_stdout(io.StringIO()):
            return radar.collect([self.source], [(items, error)], self.state, self.now)

    def test_baseline_then_new_then_restart(self):
        self.collect(self.old)
        self.assertEqual([], self.state["pending"])
        self.collect(self.new, self.old)
        sent = []
        radar.deliver(self.state, self.path, sent.append, 0)
        self.assertEqual(1, len(sent))
        self.assertIn(self.new.url, sent[0])
        self.state = radar.load(self.path)
        self.collect(self.new, self.old)
        self.assertEqual([], self.state["pending"])

    def test_dedup_across_sources_and_tracking_links(self):
        self.collect(self.old)
        self.source = {"name": "第二来源", "kind": "rss"}
        self.collect(self.old)
        self.collect(self.new)
        self.source = {"name": "测试来源", "kind": "rss"}
        self.collect(radar.Item("测试来源", "GPT-5.2", "https://example.org/new?utm_source=reader#top"),
                     radar.Item("测试来源", "Announcing GPT-5.2", "https://elsewhere.org/repost"))
        self.assertEqual(1, len(self.state["pending"]))

    def test_noise_and_old_content(self):
        self.collect(self.old)
        self.collect(radar.Item("测试来源", "GPT-5.2 tutorial", self.new.url),
                     radar.Item("测试来源", "Introducing new AI agents", self.new.url, date="2021-01-01"))
        self.assertFalse(self.state["pending"])

    def test_one_source_can_fail_and_recover_independently(self):
        self.assertEqual(1, self.collect(error="HTTP 503"))
        self.assertFalse(self.state["initialized"])
        self.collect(self.old)
        errors = radar.collect([{"name": "另一来源"}, self.source],
                               [([], "HTTP 429"), ([self.new], None)], self.state, self.now)
        self.assertEqual(1, errors)
        self.assertEqual(1, len(self.state["pending"]))

    def test_retry_only_unconfirmed_messages(self):
        self.collect(self.old)
        another = radar.Item("测试来源", "Introducing Gemini 4", "https://example.org/gemini")
        self.collect(self.new, another)
        with patch("radar.telegram", side_effect=[None, RuntimeError("未确认")]) as sender:
            with self.assertRaises(RuntimeError):
                radar.deliver(self.state, self.path, sender, 0)
        sent = []
        radar.deliver(radar.load(self.path), self.path, sent.append, 0)
        self.assertEqual([sender.call_args_list[1].args[0]], sent)

    def test_rss_models_and_newsroom(self):
        xml = b"<rss><channel><item><title>New AI model</title><link>https://example.org/m</link></item></channel></rss>"
        self.assertEqual("New AI model", radar.parse(self.source, xml)[0].title)
        with self.assertRaises(ValueError):
            radar.parse(self.source, b"<html/>")
        models = {"name": "Qwen", "kind": "models", "url": "https://example.org/api?author=Qwen"}
        items = radar.parse(models, b'[{"id":"Qwen/Model-X"},{"id":"other/X"}]')
        self.assertEqual(["新模型上架"], [radar.classify(i, "models") for i in items])
        page = b'<a href="/news/features">Features</a><a href="/news/model"><b>Introducing</b> Claude 5</a>'
        item, = radar.parse({"kind": "newsroom", "name": "Anthropic"}, page)
        self.assertEqual("Introducing Claude 5", item.title)

    def test_dated_changelog_entries_remain_distinct(self):
        data = b"## Date: 2026-11-30\n### New API\n\n## Date: 2026-12-01\n### New SDK"
        a, b = radar.parse({"name": "DeepSeek", "kind": "changelog"}, data)
        self.assertTrue(set(radar.keys(a)).isdisjoint(radar.keys(b)))

    @patch.dict("os.environ", TELEGRAM_BOT_TOKEN="test-only", TELEGRAM_CHAT_ID="123")
    @patch("radar.urlopen")
    def test_telegram_request_and_errors(self, opened):
        opened.return_value.__enter__.return_value = io.BytesIO(b'{"ok":true}')
        radar.telegram("测试消息")
        request = opened.call_args.args[0]
        self.assertEqual("POST", request.get_method())
        self.assertTrue(request.full_url.endswith("/bottest-only/sendMessage"))
        self.assertEqual("测试消息", json.loads(request.data)["text"])
        opened.side_effect = HTTPError(request.full_url, 429, "limited", {}, None)
        with self.assertRaisesRegex(RuntimeError, "HTTP 429") as ctx:
            radar.telegram("测试消息")
        self.assertNotIn("test-only", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
