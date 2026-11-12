import json
import pathlib
import sys
import threading
import unittest
import urllib.error
import urllib.request
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))

import grok_bridge


class FakeBridge:
    def __init__(self, url='https://grok.com/', selector='textarea'):
        self.url = url
        self.selector = selector

    def _osa(self, script, timeout=30):
        return self.url

    def _js(self, script, timeout=30):
        return self.url

    def _wait_ready(self, timeout=20):
        return self.selector


class DoctorTests(unittest.TestCase):
    def test_release_version_is_publishable_patch(self):
        self.assertEqual(grok_bridge.VERSION, 'v3.1.1')

    def test_redact_url_removes_path_query_and_fragment(self):
        redacted = grok_bridge.redact_url('https://grok.com/chat/private-id?q=private#frag')

        self.assertEqual(redacted, 'https://grok.com/...')
        self.assertNotIn('private', redacted)

    @mock.patch.object(grok_bridge.sys, 'platform', 'darwin')
    @mock.patch.object(grok_bridge.shutil, 'which', return_value='/usr/bin/osascript')
    def test_doctor_ok_on_grok(self, _which):
        result = grok_bridge.doctor(FakeBridge())

        self.assertEqual(result['status'], 'ok')
        self.assertTrue(all(check['ok'] for check in result['checks']))

    @mock.patch.object(grok_bridge.sys, 'platform', 'darwin')
    @mock.patch.object(grok_bridge.shutil, 'which', return_value='/usr/bin/osascript')
    def test_doctor_guides_when_safari_not_on_grok(self, _which):
        result = grok_bridge.doctor(FakeBridge(url='https://example.com/'))

        self.assertEqual(result['status'], 'error')
        grok_check = next(c for c in result['checks'] if c['name'] == 'grok.com open')
        self.assertFalse(grok_check['ok'])
        self.assertIn('Open Safari and sign in to https://grok.com.', grok_check['next_steps'])

    @mock.patch.object(grok_bridge.sys, 'platform', 'linux')
    @mock.patch.object(grok_bridge.shutil, 'which', return_value=None)
    def test_doctor_reports_missing_macos_tools(self, _which):
        result = grok_bridge.doctor(FakeBridge())

        self.assertEqual(result['status'], 'error')
        self.assertIn('[FAIL] macOS: linux', grok_bridge.format_doctor(result))

    def test_parser_accepts_bind_alias(self):
        args = grok_bridge.build_parser().parse_args(['--bind','127.0.0.1','--port','19999'])

        self.assertEqual(args.host, '127.0.0.1')
        self.assertEqual(args.port, 19999)
        self.assertFalse(args.shared_tab)
        self.assertFalse(args.foreground_fallback)

    def test_parser_defaults_to_loopback_bind(self):
        args = grok_bridge.build_parser().parse_args([])

        self.assertEqual(args.host, '127.0.0.1')
        self.assertEqual(args.port, 19998)

    def test_parser_accepts_background_tab_options(self):
        args = grok_bridge.build_parser().parse_args([
            '--shared-tab',
            '--foreground-fallback',
            '--tab-name',
            'test-tab',
        ])

        self.assertTrue(args.shared_tab)
        self.assertTrue(args.foreground_fallback)
        self.assertEqual(args.tab_name, 'test-tab')

    def test_send_selectors_cover_chinese_and_english_ui(self):
        selectors = set(grok_bridge.SEND_SELECTORS)

        self.assertIn('button[aria-label="Send"]', selectors)
        self.assertIn('button[aria-label="Submit"]', selectors)
        self.assertIn('button[aria-label="发送"]', selectors)
        self.assertIn('button[aria-label="提交"]', selectors)


class ExtractResponseTests(unittest.TestCase):
    def test_extracts_answer_after_prompt_from_main_text(self):
        before = 'Imagine\nPrivate\n\nAsk Grok\n\n'
        prompt = '请只回复 grok-bridge-ok'
        after = f'{before}{prompt}\ngrok-bridge-ok\nShare\nCompare'

        self.assertEqual(grok_bridge.extract_response(before, after, prompt), 'grok-bridge-ok')

    def test_extracts_answer_from_delta_when_prompt_is_not_rendered(self):
        before = 'Imagine\nPrivate\n\nAsk Grok\n\n'
        after = f'{before}grok-bridge-ok'

        self.assertEqual(grok_bridge.extract_response(before, after, 'hidden prompt'), 'grok-bridge-ok')

    def test_rejects_sidebar_history_page_chrome(self):
        chrome = '\n'.join([
            'Toggle Sidebar',
            'Search',
            'Chat',
            'History',
            'Today',
            'Yesterday',
            'Imagine',
            'Private',
            'Ask Grok',
            'Enter voice mode',
        ]) + '\n' + ('old title ' * 20)

        self.assertTrue(grok_bridge.looks_like_page_chrome(chrome))
        self.assertEqual(grok_bridge.extract_response('', chrome, '请只回复 grok-bridge-ok'), '')

    def test_cleans_thinking_timing_and_followup_suggestions(self):
        raw = 'Thought for 5s\ngrok-bridge-ok\n\n656ms\n请详细解释 grok-bridge-ok\n介绍 xAI 最新项目'

        self.assertEqual(grok_bridge.clean_text(raw), 'grok-bridge-ok')


class FakeHTTPBridge:
    def __init__(self):
        self.chats = []
        self.new_calls = 0

    def chat(self, prompt, timeout=120):
        self.chats.append((prompt, timeout))
        return {'status': 'ok', 'response': 'pong', 'elapsed': 0.1}

    def health(self):
        return {'status': 'ok', 'version': grok_bridge.VERSION}

    def history(self):
        return {'status': 'ok', 'content': ''}

    def new_chat(self):
        self.new_calls += 1


class HTTPTests(unittest.TestCase):
    def setUp(self):
        self.old_bridge = grok_bridge.b
        self.fake = FakeHTTPBridge()
        grok_bridge.b = self.fake
        self.server = grok_bridge.ThreadedHTTPServer(('127.0.0.1', 0), grok_bridge.H)
        self.base = f'http://127.0.0.1:{self.server.server_address[1]}'
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        grok_bridge.b = self.old_bridge

    def request(self, path, data=None):
        req = urllib.request.Request(self.base + path, data=data, method='POST' if data is not None else 'GET')
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read() or b'null')
        except urllib.error.HTTPError as e:
            body = e.read()
            return e.code, json.loads(body) if body else None

    def test_invalid_json_is_400(self):
        status, body = self.request('/chat', b'not json')
        self.assertEqual(status, 400)
        self.assertEqual(body['status'], 'error')

    def test_non_object_json_is_400(self):
        self.assertEqual(self.request('/chat', b'[]')[0], 400)

    def test_missing_or_blank_prompt_is_400(self):
        self.assertEqual(self.request('/chat', b'{}')[0], 400)
        self.assertEqual(self.request('/chat', b'{"prompt":"   "}')[0], 400)
        self.assertEqual(self.fake.chats, [])

    def test_bad_timeout_is_400(self):
        status, body = self.request('/chat', b'{"prompt":"hi","timeout":"abc"}')
        self.assertEqual(status, 400)
        self.assertIn('timeout', body['error'])
        self.assertEqual(self.request('/chat', b'{"prompt":"hi","timeout":0}')[0], 400)

    def test_valid_chat(self):
        status, body = self.request('/chat', b'{"prompt":"hi","timeout":"30"}')
        self.assertEqual(status, 200)
        self.assertEqual(body['status'], 'ok')
        self.assertEqual(self.fake.chats, [('hi', 30.0)])

    def test_default_timeout_is_120(self):
        self.request('/chat', b'{"prompt":"hi"}')
        self.assertEqual(self.fake.chats[0][1], 120)

    def test_new_uses_new_chat(self):
        status, body = self.request('/new', b'{}')
        self.assertEqual((status, body), (200, {'status': 'ok'}))
        self.assertEqual(self.fake.new_calls, 1)

    def test_health_ok(self):
        status, body = self.request('/health')
        self.assertEqual(status, 200)
        self.assertEqual(body['status'], 'ok')

    def test_unknown_path_is_404(self):
        self.assertEqual(self.request('/nope')[0], 404)
        self.assertEqual(self.request('/nope', b'{}')[0], 404)


if __name__ == '__main__':
    unittest.main()
