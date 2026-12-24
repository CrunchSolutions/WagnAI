"""Offline tests for WagnAI's MCP internet integration.

Run with: python -m unittest discover -s tests -v
"""

from __future__ import annotations

import json
import os
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import agent_core  # noqa: E402
import mcp_client  # noqa: E402
import mcp_web_server as web  # noqa: E402
from mcp_integration import MCPManager  # noqa: E402

SAMPLE_DDG_HTML = """
<html><body>
<div class="result">
  <a rel="nofollow" class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com%2Fdocs&amp;rut=abc">Example Docs</a>
  <a class="result__snippet" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com%2Fdocs">Learn about example tooling.</a>
</div>
<div class="result">
  <a rel="nofollow" class="result__a" href="https://python.org/">Python</a>
  <a class="result__snippet">The Python programming language.</a>
</div>
</body></html>
"""

SAMPLE_PAGE_HTML = """
<html><head><title>Test Page</title><style>body { color: red; }</style></head>
<body><h1>Heading</h1><p>Hello <b>internet</b> world.</p>
<script>alert('ignore me')</script>
<a href="/next">Next page</a></body></html>
"""


class _TestHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = SAMPLE_PAGE_HTML.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        payload = self.rfile.read(length)
        body = json.dumps({"echo": payload.decode("utf-8")}).encode("utf-8")
        self.send_response(201)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


class LocalHTTPMixin:
    @classmethod
    def setUpClass(cls):
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _TestHandler)
        cls.http_port = cls.httpd.server_address[1]
        cls.http_thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.http_thread.start()
        cls.local_url = f"http://127.0.0.1:{cls.http_port}/page"

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.http_thread.join(timeout=2)


class WebServerUnitTests(LocalHTTPMixin, unittest.TestCase):
    def test_ddg_result_parser_decodes_redirect_links(self):
        parser = web._DDGResultParser()
        parser.feed(SAMPLE_DDG_HTML)
        self.assertEqual(len(parser.results), 2)
        self.assertEqual(parser.results[0]["title"], "Example Docs")
        self.assertEqual(parser.results[0]["url"], "https://example.com/docs")
        self.assertEqual(parser.results[0]["snippet"], "Learn about example tooling.")
        self.assertEqual(parser.results[1]["url"], "https://python.org/")

    def test_html_to_readable_text(self):
        title, text, links = web._ReadableTextParser().parse_bytes(SAMPLE_PAGE_HTML.encode("utf-8"), "text/html")
        self.assertEqual(title, "Test Page")
        self.assertIn("Hello internet world.", text)
        self.assertNotIn("alert", text)
        self.assertNotIn("color: red", text)
        self.assertIn(("Next page", "/next"), links)

    def test_web_search_formats_results(self):
        response = (200, {"content-type": "text/html"}, SAMPLE_DDG_HTML.encode("utf-8"), "https://html.duckduckgo.com/html/")
        with mock.patch.object(web, "_open_url", return_value=response):
            result = web.tool_web_search({"query": "example docs", "max_results": 5})
        self.assertIn("Example Docs", result)
        self.assertIn("https://example.com/docs", result)
        self.assertIn("Learn about example tooling.", result)

    def test_web_fetch_local_page(self):
        with mock.patch.dict(os.environ, {"WAGNAI_MCP_ALLOW_PRIVATE": "1"}):
            result = web.tool_web_fetch({"url": self.local_url, "include_links": True})
        self.assertIn("HTTP 200", result)
        self.assertIn("Title: Test Page", result)
        self.assertIn("Hello internet world.", result)
        self.assertIn("Next page ->", result)

    def test_http_request_post_json(self):
        with mock.patch.dict(os.environ, {"WAGNAI_MCP_ALLOW_PRIVATE": "1"}):
            result = web.tool_http_request(
                {"url": self.local_url, "method": "POST", "body": {"hello": "wagnai"}}
            )
        self.assertIn("HTTP 201", result)
        self.assertIn("hello", result)

    def test_private_addresses_blocked_by_default(self):
        os.environ.pop("WAGNAI_MCP_ALLOW_PRIVATE", None)
        result = web.tool_web_fetch({"url": self.local_url})
        self.assertIn("Blocked private/loopback", result)

    def test_json_rpc_method_dispatch(self):
        init = web.handle_message(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}}
        )
        self.assertEqual(init["result"]["serverInfo"]["name"], "wagnai-web")
        self.assertIsNone(web.handle_message({"jsonrpc": "2.0", "method": "notifications/initialized"}))
        listed = web.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        self.assertEqual({t["name"] for t in listed["result"]["tools"]}, {"web_search", "web_fetch", "http_request"})
        missing = web.handle_message({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "nope"}})
        self.assertEqual(missing["error"]["code"], -32602)


class RegressionTests(LocalHTTPMixin, unittest.TestCase):
    def test_content_sanitizer_strips_stray_tool_tokens(self):
        san = agent_core._ContentSanitizer()
        chunks = ["Answer text ", "<|constrain|>", "with details", "【assistant to=functions.mcp__web__web_fetch ", '<|message|>{"url":"x"}']
        emitted = "".join(filter(None, (san.feed(c) for c in chunks)))
        emitted += san.finish()
        self.assertEqual(emitted, "Answer text with details")

    def test_content_sanitizer_handles_split_marker(self):
        san = agent_core._ContentSanitizer()
        emitted = san.feed("Hello ") + san.feed("【") + san.feed("assistant to=functions.x")
        emitted += san.finish()
        self.assertEqual(emitted, "Hello ")

    def test_bing_result_parser_decodes_redirect_url(self):
        import base64
        import urllib.parse

        target = "https://docs.python.org/3/library/urllib.html"
        encoded = "a1" + base64.urlsafe_b64encode(target.encode()).decode().rstrip("=")
        href = "https://www.bing.com/ck/a?u=" + urllib.parse.quote(encoded)
        page = f'<ol id="b_results"><li class="b_algo"><h2><a href="{href}">urllib <b>docs</b></a></h2><p>URL handling modules.</p></li></ol>'
        parser = web._BingResultParser()
        parser.feed(page)
        self.assertEqual(len(parser.results), 1)
        self.assertEqual(parser.results[0]["url"], target)
        self.assertEqual(parser.results[0]["title"], "urllib docs")
        self.assertEqual(parser.results[0]["snippet"], "URL handling modules.")

    def test_search_falls_back_and_merges_providers(self):
        ddg = (200, {"content-type": "text/html"}, SAMPLE_DDG_HTML.encode("utf-8"), "https://html.duckduckgo.com/html/")
        bing_html = b'<ol id="b_results"><li class="b_algo"><h2><a href="https://example.com/docs">Example Docs</a></h2><p>Duplicate.</p></li><li class="b_algo"><h2><a href="https://example.org/more">More Docs</a></h2><p>Extra result.</p></li></ol>'
        bing = (200, {"content-type": "text/html"}, bing_html, "https://www.bing.com/search")
        wiki = (200, {"content-type": "application/json"}, b'{"query": {"search": []}}', "https://en.wikipedia.org/w/api.php")

        def fake_open(url, **kwargs):
            if "duckduckgo" in url:
                return ddg
            if "bing" in url:
                return bing
            return wiki

        with mock.patch.object(web, "_open_url", side_effect=fake_open) as opener:
            result = web.tool_web_search({"query": "example docs", "max_results": 5})
        urls = [call.args[0] for call in opener.call_args_list]
        self.assertTrue(any("duckduckgo" in u for u in urls))
        self.assertTrue(any("bing" in u for u in urls))
        self.assertIn("https://example.com/docs", result)
        self.assertIn("https://example.org/more", result)
        self.assertEqual(result.count("https://example.com/docs"), 1)

    def test_inprocess_allow_private_is_scoped(self):
        os.environ.pop("WAGNAI_MCP_ALLOW_PRIVATE", None)
        transport = mcp_client.InProcessTransport("web", {"handler": web.handle_message, "allow_private": True})
        payload = {
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "web_fetch", "arguments": {"url": self.local_url}},
        }
        result = transport.request(payload["method"], payload["params"])
        self.assertIn("Title: Test Page", result["content"][0]["text"])
        self.assertNotIn("WAGNAI_MCP_ALLOW_PRIVATE", os.environ)
        transport.allow_private = False
        result = transport.request(payload["method"], payload["params"])
        self.assertIn("Blocked private/loopback", result["content"][0]["text"])

    def test_chat_stream_drops_thinking_for_unsupported_model(self):
        agent_core._NO_THINK_MODELS.clear()
        calls = []

        class FakeClient:
            def chat(self, **kwargs):
                calls.append(kwargs)
                if "think" in kwargs:
                    raise RuntimeError('"llama3.2:latest" does not support thinking (status code: 400)')
                return iter([{"message": {"content": "ok"}}])

        events = []
        result = list(
            agent_core._chat_stream(FakeClient(), "llama3.2:latest", [{"role": "user", "content": "hi"}], False, {}, lambda k, p: events.append((k, p)))
        )
        self.assertEqual(result, [{"message": {"content": "ok"}}])
        self.assertEqual(len(calls), 2)
        self.assertNotIn("think", calls[1])
        self.assertIn("llama3.2:latest", agent_core._NO_THINK_MODELS)
        self.assertIn("status", dict(events))
        agent_core._NO_THINK_MODELS.clear()

    def test_choose_model_avoids_default_pull(self):
        class FakeClient:
            def list(self):
                return {
                    "models": [
                        {"model": "qwen3:14b", "size": 9_000_000_000},
                        {"model": "llama3.2:latest", "size": 2_000_000_000},
                    ]
                }

        events = []
        chosen = agent_core._choose_model(FakeClient(), "gpt-oss:20b", lambda k, p: events.append((k, p)))
        self.assertEqual(chosen, "llama3.2:latest")
        self.assertIn("model", dict(events))
        # Explicit custom model is never silently swapped.
        self.assertEqual(agent_core._choose_model(FakeClient(), "gpt-oss:120b", lambda k, p: None), "gpt-oss:120b")


class MCPClientTests(LocalHTTPMixin, unittest.TestCase):
    def setUp(self):
        self.config = ROOT / "tests" / "_mcp_config.json"
        self.config.write_text(
            json.dumps({
                "servers": {
                    "web": {
                        "command": "{python}",
                        "args": [str(ROOT / "mcp_web_server.py")],
                        "allow_private": True,
                    }
                }
            }),
            encoding="utf-8",
        )
        self.manager = MCPManager(config_path=self.config)
        os.environ.pop("WAGNAI_MCP_ALLOW_PRIVATE", None)

    def tearDown(self):
        self.manager.shutdown()
        self.config.unlink(missing_ok=True)

    def test_stdio_lifecycle_and_tool_discovery(self):
        status = self.manager.ensure_started()
        self.assertEqual(status["servers"], ["web"])
        self.assertEqual(status["tools"], 3)
        self.assertEqual(status["errors"], [])
        names = {spec["function"]["name"] for spec in self.manager.tool_definitions()}
        self.assertEqual(names, {"mcp__web__web_search", "mcp__web__web_fetch", "mcp__web__http_request"})
        self.assertIn("MCP: 1 server, 3 tools", self.manager.status_text())

    def test_tool_call_through_stdio(self):
        self.manager.ensure_started()
        output = self.manager.execute_tool("mcp__web__web_fetch", {"url": self.local_url})
        self.assertIn("Title: Test Page", output)
        self.assertIn("Hello internet world.", output)

    def test_agent_core_uses_mcp_tools(self):
        status = self.manager.ensure_started()
        self.assertEqual(status["tools"], 3)
        with mock.patch.object(agent_core, "_MANAGER", self.manager, create=True):
            # agent_core delegates through mcp_integration helpers; patch those directly.
            with (
                mock.patch.object(agent_core, "mcp_tool_definitions", self.manager.tool_definitions),
                mock.patch.object(agent_core, "execute_mcp_tool", self.manager.execute_tool),
                mock.patch.object(agent_core, "ensure_mcp", self.manager.ensure_started),
            ):
                names = {spec["function"]["name"] for spec in agent_core.all_tools()}
                self.assertTrue({"list_files", "read_file", "mcp__web__web_search"}.issubset(names))
                self.assertIn("mcp__web__web_search", agent_core.SYSTEM_MSG["content"])
                result = agent_core.execute_tool("mcp__web__web_fetch", {"url": self.local_url})
                self.assertIn("Title: Test Page", result)

    def test_inprocess_transport(self):
        config = ROOT / "tests" / "_inprocess_config.json"
        config.write_text("{}", encoding="utf-8")
        manager = MCPManager(config_path=config)
        manager.load_specs = lambda: {"web": {"handler": web.handle_message}}
        status = manager.ensure_started()
        self.assertEqual(status["tools"], 3)
        self.assertEqual(status["errors"], [])
        output = manager.execute_tool("mcp__web__web_search", {"query": "example", "max_results": 1})
        self.assertEqual(manager.status()["servers"], ["web"])
        self.assertIn("Search results", output)
        manager.shutdown()
        config.unlink(missing_ok=True)

    def test_disabled_server_and_bad_config(self):
        self.config.write_text(
            json.dumps({"servers": {"web": {"command": "{python}", "args": ["mcp_web_server.py"], "enabled": False}}}),
            encoding="utf-8",
        )
        status = self.manager.ensure_started()
        self.assertEqual(status["tools"], 0)
        self.assertEqual(status["errors"], [])


if __name__ == "__main__":
    unittest.main()
