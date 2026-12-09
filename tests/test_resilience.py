"""Real loopback load tests: concurrent forwarding, liveness, streaming and safe diagnostics."""
from concurrent.futures import ThreadPoolExecutor
import http.client
import io
import json
import os
from pathlib import Path
from tests import CONFIG, SRC
import socket
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import time
import unittest
import uuid
from unittest.mock import patch
import zipfile

from adapter import iter_sse
from continuation_cache import ThinkingCache
from collect_diagnostics import collect
from diagnostics import DEFAULT_OPTIONS, EventLog, load_options
from server import Handler, ProxyHTTPServer
from supervisor import probe, hidden_process_options
from test_native_api import CATALOG, FakeResponse, FakeUpstream
from usage_store import UsageStore


class ResilienceTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory(prefix='proxy load ')
        self.root = Path(self.temp.name)
        self.log = EventLog(self.root / 'proxy.log')
        # Exercise upgrades that preserve a pre-1.1.7 options file.
        (self.root / 'proxy-options.json').write_text('{"max_concurrency":2,"max_connections":8}')
        self.server = ProxyHTTPServer(('127.0.0.1', 0), Handler, load_options(self.root), self.log)
        self.server.default_effort = 'xhigh'
        self.server.usage_store = UsageStore(self.root / 'usage.sqlite3')
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.server.server_port

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.wait_for(lambda: self.server.snapshot()['active_connections'] == 0)
        self.log.close()
        self.temp.cleanup()

    def wait_for(self, predicate, timeout=5):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate(): return
            time.sleep(.01)
        self.fail('Timed out: ' + str(self.server.snapshot()))

    def post(self, body, path='/v1/messages', headers=None):
        client = http.client.HTTPConnection('127.0.0.1', self.port, timeout=15)
        try:
            client.request('POST', path, body, {'Content-Type': 'application/json', **(headers or {})})
            response = client.getresponse()
            return response.status, response.read()
        finally:
            client.close()

    def test_parallel_large_and_small_requests_all_reach_upstream_without_waiting(self):
        gate, connected = threading.Event(), []
        class WaitingUpstream(FakeUpstream):
            def getresponse(inner):
                connected.append(True)
                if not gate.wait(10): raise TimeoutError()
                return inner.response
        body = json.dumps({'model': 'claude-opus-5', 'messages': [{'role': 'user', 'content': 'x'*(5*1024*1024)}],
                           'max_tokens': 16}).encode()
        def factory(*args, **kwargs):
            return WaitingUpstream(FakeResponse(b'{"type":"message","content":[]}'))
        with patch('server.load_config', return_value=('https://example.invalid', {}, CATALOG)), \
             patch('server.http.client.HTTPSConnection', side_effect=factory), ThreadPoolExecutor(12) as pool:
            small = b'{"model":"claude-opus-5","messages":[],"max_tokens":16}'
            pending = [pool.submit(self.post, body if i < 2 else small) for i in range(12)]
            try:
                # Every request must reach upstream while earlier responses are still pending.
                self.wait_for(lambda: len(connected) == 12)
                self.assertTrue(probe(self.port, os.getpid(), 1))
                self.assertEqual(self.server.snapshot()['active_requests'], 12)
                self.assertFalse(self.server.snapshot()['local_throttling'])
            finally:
                gate.set()
            self.assertEqual([future.result()[0] for future in pending], [200]*12)
        self.wait_for(lambda: self.server.snapshot()['active_requests'] == 0)

    def test_concurrent_sessions_keep_request_headers_streams_and_usage_isolated(self):
        count = 4
        gate = threading.Barrier(count)
        sessions = [str(uuid.uuid4()) for _ in range(count)]
        captures, lock = {}, threading.Lock()

        def stream_for(index):
            events = [{'type': 'message_start', 'message': {'usage': {'input_tokens': index + 1}}},
                      {'type': 'content_block_delta', 'delta': {'type': 'text_delta', 'text': 'synthetic-' + str(index)}},
                      {'type': 'message_delta', 'usage': {'output_tokens': index + 11}},
                      {'type': 'message_stop'}]
            return b''.join(b'data: ' + json.dumps(event).encode() + b'\n\n' for event in events)

        class FragmentedResponse(FakeResponse):
            def read1(inner, size):
                return super().read1(min(size, 13))

        class IsolatedUpstream(FakeUpstream):
            def __init__(inner, *_args, **_kwargs):
                super().__init__(None)

            def request(inner, method, path, body, headers):
                request = json.loads(body)
                index = int(request['messages'][0]['content'])
                inner.response = FragmentedResponse(stream_for(index), 'text/event-stream')
                with lock:
                    captures[index] = (body, dict(headers))

            def getresponse(inner):
                gate.wait(timeout=10)
                return inner.response

        bodies = [json.dumps({'model': 'claude-opus-5', 'stream': True,
                              'messages': [{'role': 'user', 'content': str(index)}],
                              'metadata': {'user_id': json.dumps({'account_uuid': 'synthetic-account', 'session_id': session})}}).encode()
                  for index, session in enumerate(sessions)]
        with patch('server.load_config', side_effect=lambda: ('https://example.invalid', {}, CATALOG)), \
             patch('server.http.client.HTTPSConnection', side_effect=IsolatedUpstream), ThreadPoolExecutor(count) as pool:
            pending = [pool.submit(self.post, body) for body in bodies]
            for index, future in enumerate(pending):
                self.assertEqual(future.result(), (200, stream_for(index)))
        self.wait_for(lambda: self.server.snapshot()['active_requests'] == 0)
        self.wait_for(lambda: self.server.usage_store.report()['totals']['requests'] == count)
        for index, session in enumerate(sessions):
            self.assertEqual(captures[index][0], bodies[index])
            self.assertEqual(captures[index][1]['X-ConversationId'], session)
        self.assertEqual(len({headers['X-ClientCallId'] for _, headers in captures.values()}), count)
        events = self.server.usage_store.report()['events']
        self.assertEqual(sorted((event['input_tokens'], event['output_tokens']) for event in events),
                         [(index + 1, index + 11) for index in range(count)])
        self.assertTrue(all(event['outcome'] == 'success' for event in events))

    def test_more_than_32_open_connections_can_all_receive_liveness_responses(self):
        clients = []
        try:
            for _ in range(40):
                client = socket.create_connection(('127.0.0.1', self.port), timeout=2)
                client.sendall(b'GET /livez HTTP/1.1\r\n')  # Deliberately incomplete headers.
                clients.append(client)
            self.wait_for(lambda: self.server.snapshot()['active_connections'] == 40)
            self.assertTrue(probe(self.port, os.getpid(), 1))
            for client in clients:
                client.sendall(f'Host: 127.0.0.1:{self.port}\r\nConnection: close\r\n\r\n'.encode())
                response = http.client.HTTPResponse(client)
                try:
                    response.begin()
                    self.assertEqual(response.status, 200)
                    self.assertEqual(json.loads(response.read())['status'], 'alive')
                finally:
                    response.close()
        finally:
            for client in clients: client.close()
        self.wait_for(lambda: self.server.snapshot()['active_connections'] == 0)
        self.assertTrue(probe(self.port, os.getpid(), 1))

    def test_native_stop_finishes_without_waiting_for_upstream_eof(self):
        class KeepOpen(FakeResponse):
            def read1(inner, size):
                if inner.tell() == len(inner.getvalue()):
                    raise AssertionError('Must not wait for EOF after message_stop')
                return super().read1(size)
        wire = b'event: message_stop\ndata: {"type":"message_stop"}\n\n'
        with patch('server.load_config', return_value=('https://example.invalid', {}, CATALOG)), \
             patch('server.http.client.HTTPSConnection', return_value=FakeUpstream(KeepOpen(wire, 'text/event-stream'))):
            self.assertEqual(self.post(b'{"model":"claude-opus-5","stream":true,"messages":[]}'), (200, wire))

    def test_native_truncated_stream_emits_protocol_error_and_clears_active_count(self):
        wire = b'data: {"type":"message_start","message":{}}\n\n'
        with patch('server.load_config', return_value=('https://example.invalid', {}, CATALOG)), \
             patch('server.http.client.HTTPSConnection', return_value=FakeUpstream(FakeResponse(wire, 'text/event-stream'))):
            status, raw = self.post(b'{"model":"claude-opus-5","stream":true,"messages":[]}')
        self.assertEqual(status, 200)
        self.assertIn(b'event: error\ndata: {"type": "error"', raw)
        self.wait_for(lambda: self.server.snapshot()['active_requests'] == 0)
        self.wait_for(lambda: self.server.usage_store.report()['totals']['requests'] == 1)
        self.assertEqual(self.server.usage_store.report()['events'][0]['outcome'], 'error')

    def test_native_forwards_stop_blank_line_even_when_it_arrives_in_another_read(self):
        class SplitStop(FakeResponse):
            def read1(inner, size):
                return super().read1(min(size, len(inner.getvalue()) - 1) if inner.tell() == 0 else size)
        wire = b'event: message_stop\ndata: {"type":"message_stop"}\n\n'
        with patch('server.load_config', return_value=('https://example.invalid', {}, CATALOG)), \
             patch('server.http.client.HTTPSConnection', return_value=FakeUpstream(SplitStop(wire, 'text/event-stream'))):
            self.assertEqual(self.post(b'{"model":"claude-opus-5","stream":true,"messages":[]}'), (200, wire))

    def test_native_multiline_stop_finishes_before_next_transport_read(self):
        class StopThenDisconnect(FakeResponse):
            def read1(inner, size):
                if inner.tell() == len(inner.getvalue()):
                    raise http.client.IncompleteRead(b'')
                return super().read1(size)
        wire = b'event: message_stop\ndata: {"type":\ndata: "message_stop"}\n\n'
        with patch('server.load_config', return_value=('https://example.invalid', {}, CATALOG)), \
             patch('server.http.client.HTTPSConnection', return_value=FakeUpstream(StopThenDisconnect(wire, 'text/event-stream'))):
            self.assertEqual(self.post(b'{"model":"claude-opus-5","stream":true,"messages":[]}'), (200, wire))

    def test_remote_429_is_preserved_for_both_api_protocols(self):
        body = b'{"model":"claude-opus-5","messages":[{"role":"user","content":"test"}],"max_tokens":16}'
        for path, delay in (('/v1/messages', '19'), ('/v1/chat/completions', 'Thu, 03 Dec 2026 06:40:00 GMT')):
            with self.subTest(path=path):
                upstream = FakeUpstream(FakeResponse(b'{"error":{"type":"rate_limit_error"}}', status=429))
                headers = {'retry-after': delay, 'anthropic-ratelimit-input-tokens-remaining': '0',
                           'x-ratelimit-limit-requests': '150', 'set-cookie': 'PRIVATE_COOKIE'}
                client = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
                self.addCleanup(client.close)
                with patch('server.load_config', return_value=('https://example.invalid', {}, CATALOG)), \
                     patch('server.http.client.HTTPSConnection', return_value=upstream) as connect, \
                     patch.object(upstream.response, 'getheader', side_effect=lambda k, d=None: headers.get(k.lower(), d)):
                    client.request('POST', path, body, {'Content-Type': 'application/json'})
                    with client.getresponse() as response:
                        self.assertEqual(response.status, 429)
                        self.assertEqual(response.getheader('Retry-After'), delay)
                        self.assertIsNone(response.getheader('Set-Cookie'))
                        payload = json.load(response)
                connect.assert_called_once()
                self.assertEqual(upstream.captured[0], 'POST')
                self.assertEqual(payload['error']['code'], 'upstream_rate_limit')
                self.assertEqual(payload.get('type'), 'error' if path == '/v1/messages' else None)
        self.wait_for(lambda: self.server.snapshot()['active_connections'] == 0)
        records = [json.loads(line) for line in (self.root/'proxy.log').read_text().splitlines()]
        finished = [record for record in records if record['event'] == 'request_finished']
        self.assertEqual(len(finished), 2)
        self.assertTrue(all(record['upstream_status'] == 429 and record['reason'] == 'upstream_http_error'
                            for record in finished))
        errors = [record for record in records if record['event'] == 'upstream_http_error']
        self.assertEqual([r['retry_after_kind'] for r in errors], ['seconds', 'http_date'])
        self.assertEqual(errors[0]['retry_after_seconds'], 19)
        self.assertEqual(errors[1]['retry_after_at'], '2026-12-03T06:40:00+00:00')
        for record in errors:
            self.assertEqual(record['anthropic_input_tokens_remaining'], 0)
            self.assertEqual(record['x_ratelimit_requests_limit'], 150)
        self.assertNotIn('PRIVATE_COOKIE', json.dumps(records))

    def test_error_requests_record_sanitized_details_and_filter_in_usage_endpoint(self):
        from urllib.error import HTTPError
        from urllib.request import urlopen
        body = b'{"model":"claude-opus-5","messages":[{"role":"user","content":"test"}],"max_tokens":16}'
        upstream_body = b'{"error":{"message":"Upstream rate limited. Bearer SECRET_TOKEN_123","type":"rate_limit_error","code":"rate_limited"}}'
        upstream = FakeUpstream(FakeResponse(
            upstream_body, status=429,
            headers={'Content-Type': 'application/json', 'Retry-After': '60', 'Request-Id': 'req-429-abc'},
        ))
        with patch('server.load_config', return_value=('https://example.invalid', {'Authorization': 'Bearer SECRET_TOKEN_123'}, CATALOG)), \
             patch('server.http.client.HTTPSConnection', return_value=upstream):
            status, _ = self.post(body, '/v1/messages')
        self.assertEqual(status, 429)
        self.wait_for(lambda: self.server.usage_store.report()['totals']['errors'] == 1)
        url = f'http://127.0.0.1:{self.server.server_port}'
        with urlopen(url + '/usage?period=day&outcome=error') as response:
            report = json.loads(response.read())
        self.assertEqual(report['outcome'], 'error')
        self.assertEqual(report['events_total'], 1)
        event = report['events'][0]
        self.assertEqual(event['status'], 429)
        self.assertEqual(event['error_code'], 'rate_limited')
        self.assertEqual(event['error_type'], 'rate_limit_error')
        self.assertEqual(event['retry_after'], '60')
        self.assertEqual(event['upstream_request_id'], 'req-429-abc')
        self.assertIn('Upstream rate limited.', event['error_message'])
        self.assertNotIn('SECRET_TOKEN_123', event['error_message'])
        self.assertEqual(report['error_summary'][0]['count'], 1)
        with self.assertRaises(HTTPError) as exc:
            urlopen(url + '/usage?period=day&outcome=invalid')
        self.assertEqual(exc.exception.code, 400)

    def test_upstream_timeout_is_logged_without_exception_or_request_contents(self):
        with patch('server.load_config', return_value=('https://example.invalid', {}, CATALOG)), \
             patch('server.http.client.HTTPSConnection', side_effect=TimeoutError('PRIVATE_EXCEPTION_CONTENT')):
            status, raw = self.post(b'{"model":"claude-opus-5","messages":[{"role":"user","content":"PRIVATE_BODY_CONTENT"}]}')
        self.assertEqual(status, 504)
        self.wait_for(lambda: self.server.snapshot()['active_connections'] == 0)
        log = (self.root / 'proxy.log').read_text()
        self.assertIn('upstream_timeout', log)
        self.assertIn('TimeoutError', log)
        self.assertNotIn('PRIVATE_', log)
        self.assertNotIn('PRIVATE_', raw.decode())
        finished = next(r for r in map(json.loads, log.splitlines()) if r['event'] == 'request_finished')
        self.assertIn('upstream_connect_ms', finished)
        self.assertNotIn('upstream_send_ms', finished)
        self.assertNotIn('upstream_header_wait_ms', finished)

    def test_transport_phases_separate_connect_send_and_headers_across_retry(self):
        clock = [100.0]
        class TimedUpstream(FakeUpstream):
            def connect(inner):
                clock[0] += .01225
            def request(inner, *args):
                clock[0] += .0025
                super().request(*args)
            def getresponse(inner):
                clock[0] += .020125
                return super().getresponse()
        class Refresher:
            def get_config(inner, refresh=False):
                return ('https://example.invalid', {}, CATALOG)
            def after_401(inner, _old):
                clock[0] += .1
                return 'test-renewed'
            def snapshot(inner):
                return {}
        first = TimedUpstream(FakeResponse(b'{}', status=401))
        second = TimedUpstream(FakeResponse(b'{"type":"message","content":[]}'))
        with patch.object(self.server, 'token_refresher', Refresher(), create=True), \
             patch('server.perf_counter', side_effect=lambda: clock[0], create=True), \
             patch('server.upstream_connection', side_effect=[first, second]):
            status, _ = self.post(b'{"model":"claude-opus-5","messages":[{"role":"user","content":"test"}]}',
                                  '/v1/chat/completions')
            self.wait_for(lambda: self.server.snapshot()['active_connections'] == 0)
        self.assertEqual(status, 200)
        self.assertEqual(first.captured[2], second.captured[2])
        records = list(map(json.loads, (self.root/'proxy.log').read_text().splitlines()))
        for row in (next(r for r in records if r['event'] == kind) for kind in ('upstream_response', 'request_finished')):
            self.assertEqual(row['upstream_attempts'], 2)
            self.assertEqual(row['upstream_body_bytes'], len(first.captured[2]))
            self.assertEqual(row['upstream_connect_ms'], 24.5)
            self.assertEqual(row['upstream_send_ms'], 5)
            self.assertEqual(row['upstream_header_wait_ms'], 40.25)
            self.assertAlmostEqual(row['upstream_headers_ms'], 169.75, delta=0.5)

    def test_403_logs_safe_reason_and_credential_timing_without_replay(self):
        upstream = FakeUpstream(FakeResponse(b'{"error":{"code":"Forbidden","message":"PRIVATE_RESPONSE"}}', status=403))
        with patch('server.load_config', return_value=('https://example.invalid', {}, CATALOG)) as config, \
             patch('server.credential_timing', return_value={'credential_timing':'not_expired','credential_expires_in_seconds':100}), \
             patch('server.http.client.HTTPSConnection', return_value=upstream) as connect:
            status, raw = self.post(b'{"model":"claude-opus-5","messages":[]}')
        self.assertEqual(status, 403)
        self.assertEqual(json.loads(raw)['error']['type'], 'permission_error')
        config.assert_called_once()
        connect.assert_called_once()
        self.wait_for(lambda: self.server.snapshot()['active_connections'] == 0)
        log = (self.root/'proxy.log').read_text()
        self.assertNotIn('PRIVATE_', log)
        records = [json.loads(line) for line in log.splitlines()]
        rejection = next(record for record in records if record['event'] == 'authorization_rejected')
        self.assertEqual(rejection['upstream_error_category'], 'access_denied')
        self.assertEqual(rejection['credential_timing'], 'not_expired')
        self.assertEqual(rejection['upstream_status'], 403)

    def test_authorization_endpoint_is_local_metadata_without_an_upstream_probe(self):
        client = http.client.HTTPConnection('127.0.0.1', self.port, timeout=3)
        try:
            with patch('server.load_config', return_value=('https://example.invalid', {}, CATALOG)), \
                 patch('server.account_selection', return_value={'database_selection':'explicit','matches_saved_account':False}), \
                 patch('server.http.client.HTTPSConnection', side_effect=AssertionError('No upstream access')):
                client.request('GET', '/authorization')
                response = client.getresponse()
                data = json.loads(response.read())
            self.assertEqual(response.status, 200)
            self.assertTrue(data['credential_readable'])
            self.assertEqual(data['credential_timing'], 'unknown')
            self.assertFalse(data['matches_saved_account'])
        finally:
            client.close()

    def test_success_log_links_request_to_credential_timing_used_for_forwarding(self):
        timing = {'credential_timing': 'not_expired', 'credential_expires_in_seconds': 900,
                  'credential_expires_at': '2026-10-12T10:00:00+00:00',
                  'credential_issued_at': '2026-10-12T09:00:00+00:00', 'credential_lifetime_seconds': 3600}
        upstream = FakeUpstream(FakeResponse(b'{"type":"message","content":[]}'))
        with patch('server.load_config', return_value=('https://example.invalid', {}, CATALOG)), \
             patch('server.credential_timing', return_value=timing), \
             patch('server.http.client.HTTPSConnection', return_value=upstream):
            status, _ = self.post(b'{"model":"claude-opus-5","messages":[]}')
        self.assertEqual(status, 200)
        self.wait_for(lambda: self.server.snapshot()['active_connections'] == 0)
        records = [json.loads(line) for line in (self.root/'proxy.log').read_text().splitlines()]
        finished = next(row for row in records if row['event'] == 'request_finished')
        response = next(row for row in records if row['event'] == 'upstream_response')
        self.assertEqual(finished['request_id'], response['request_id'])
        self.assertEqual(finished['upstream_status'], 200)
        self.assertEqual(finished['credential_expires_at'], timing['credential_expires_at'])
        self.assertEqual(finished['credential_lifetime_seconds'], 3600)
        self.assertIn('credential_observed_at', finished)

    def test_request_features_for_success_and_400_preserve_wire_body_headers_and_status(self):
        body = b'{ "model":"claude-opus-5", "messages":[{"role":"system","content":"PRIVATE_SYSTEM","output_config":{"effort":"high"}},{"role":"user","content":"PRIVATE_PROMPT"}], "max_tokens":64, "thinking":{"type":"adaptive"}, "output_config":{"effort":"high"}, "tools":[{"name":"PRIVATE_TOOL","defer_loading":true}], "metadata":{"user_id":"PRIVATE_SESSION"} }'
        beta = 'context-1m-2025-08-07,advanced-tool-use-2025-11-20,mid-conversation-system-2026-04-07,PRIVATE_HEADER'
        for status, host in ((200, 'loki.delve.office.com'), (400, 'df.loki.delve.office.com')):
            upstream = FakeUpstream(FakeResponse(
                b'{"type":"message","content":[]}' if status == 200 else
                b'{"error":{"type":"invalid_request_error","code":"PRIVATE_CODE","message":"Upstream rejected the request."}}', status=status))
            with self.subTest(status=status), \
                 patch('server.load_config', return_value=('https://' + host + '/api/v1/llmapi', {}, CATALOG)), \
                 patch('server.http.client.HTTPSConnection', return_value=upstream) as connect:
                received, result = self.post(body, '/v1/messages?beta=true', {'anthropic-beta': beta})
            self.assertEqual(received, status)
            connect.assert_called_once()
            self.assertEqual(upstream.captured[1], '/api/v1/llmapi/v1/messages?beta=true')
            self.assertEqual(upstream.captured[2], body)
            self.assertEqual(upstream.captured[3]['anthropic-beta'], beta)
            if status == 400:
                self.assertEqual(json.loads(result)['error']['message'], 'Upstream rejected the request.')
                self.assertEqual(json.loads(result)['error']['type'], 'invalid_request_error')
        self.wait_for(lambda: self.server.snapshot()['active_connections'] == 0)
        text = (self.root/'proxy.log').read_text()
        self.assertNotIn('PRIVATE', text)
        records = [json.loads(line) for line in text.splitlines()]
        responses = [record for record in records if record['event'] == 'upstream_response']
        self.assertEqual(len(responses), 2)
        for record in responses:
            self.assertEqual(record['request_metadata_version'], 2)
            self.assertEqual(record['endpoint_kind'], 'messages')
            self.assertTrue(record['request_metadata_complete'])
            self.assertEqual(record['upstream_environment'], 'df' if record['upstream_status'] == 400 else 'prod')
            self.assertEqual(record['thinking_mode'], 'adaptive')
            self.assertEqual(record['effort_mode'], 'high')
            self.assertEqual(record['tool_count'], 1)
            self.assertEqual(record['deferred_tool_count'], 1)
            self.assertEqual(record['max_tokens'], 64)
            self.assertEqual(record['beta_unknown_count'], 1)
            self.assertTrue(record['beta_context_1m'])
            self.assertTrue(record['beta_mid_conversation_system'])
            self.assertEqual(record['message_role_system_count'], 1)
            self.assertEqual(record['message_role_user_count'], 1)
            self.assertEqual(record['message_output_config_count'], 1)
            self.assertEqual(record['message_effort_count'], 1)
        errors = [record for record in records if record['event'] == 'upstream_http_error']
        self.assertEqual(len(errors), 1)
        self.assertTrue(errors[0]['upstream_generic_rejection'])
        self.assertEqual(errors[0]['upstream_error_code'], 'other')
        self.assertFalse(any(record['event'] == 'authorization_rejected' for record in records))

    def test_count_tokens_error_is_distinguishable_without_logging_url_or_error_text(self):
        upstream = FakeUpstream(FakeResponse(b'<html>PRIVATE_RESPONSE</html>', status=404))
        with patch('server.load_config', return_value=('https://example.invalid', {}, CATALOG)), \
             patch('server.http.client.HTTPSConnection', return_value=upstream):
            status, _ = self.post(b'{"model":"claude-opus-5","messages":[]}', '/v1/messages/count_tokens?PRIVATE_QUERY')
        self.assertEqual(status, 404)
        self.wait_for(lambda: self.server.snapshot()['active_connections'] == 0)
        text = (self.root/'proxy.log').read_text()
        self.assertNotIn('PRIVATE', text)
        records = [json.loads(line) for line in text.splitlines()]
        response = next(record for record in records if record['event'] == 'upstream_response')
        self.assertEqual(response['endpoint_kind'], 'count_tokens')
        self.assertEqual(response['upstream_environment'], 'other')
        error = next(record for record in records if record['event'] == 'upstream_http_error')
        self.assertFalse(error['upstream_error_json'])

    def test_count_tokens_success_is_not_incomplete_but_an_error_body_still_fails(self):
        # A token count has no message completion event; only real failures reach usage.
        def finished():
            return [row for row in map(json.loads, (self.root/'proxy.log').read_text().splitlines())
                    if row['event'] == 'request_finished']
        for count, (raw, outcome, recorded) in enumerate(((b'{"input_tokens":3}', 'success', 0),
                (b'{"type":"error","error":{"type":"api_error"}}', 'error', 1)), 1):
            upstream = FakeUpstream(FakeResponse(raw))
            with self.subTest(outcome=outcome), \
                 patch('server.load_config', return_value=('https://example.invalid', {}, CATALOG)), \
                 patch('server.http.client.HTTPSConnection', return_value=upstream):
                status, _ = self.post(b'{"model":"claude-opus-5","messages":[]}', '/v1/messages/count_tokens')
                self.assertEqual(status, 200)
                self.wait_for(lambda: len(finished()) == count)
                self.assertEqual(finished()[-1]['outcome'], outcome)
                self.assertEqual(self.server.usage_store.report()['totals']['requests'], recorded)

    def test_loki_keep_all_compat_only_changes_df_opus55_and_preserves_other_wire_values(self):
        class Gateway(FakeUpstream):
            def request(inner, method, path, body, headers):
                super().request(method, path, body, headers)
                # Reject retained directives even outside the workaround's scope:
                # prove that a 400 does not trigger broader rewriting or a retry.
                rejected = 'context_management' in json.loads(body)
                inner.response = FakeResponse(b'{"error":{"message":"Upstream rejected the request."}}' if rejected
                    else b'{"type":"message","content":[]}', status=400 if rejected else 200)
        directive = b'"context_management":{"edits":[{"type":"clear_thinking_20251015","keep":"all"}]},'
        rest = b'"messages":[{"role":"user","content":"\\u4f60\\u597d"}],"thinking":{"type":"adaptive"},"output_config":{"effort":"xhigh"},"tools":[{"name":"synthetic","defer_loading":true,"input_schema":{"type":"object"}}],"max_tokens":256'
        catalog = [{'model_id': model} for model in ('claude-opus-5.5', 'claude-opus-5',
                   'claude-sonnet-5.5', 'claude-haiku-5.5', 'claude-opus-6')]
        beta = 'context-1m-2025-08-07,context-management-2025-06-27,advanced-tool-use-2025-11-20'
        for host in ('loki.delve.office.com', 'df.loki.delve.office.com'):
            for entry in catalog:
                model = entry['model_id']
                model_field = b'"model":' + json.dumps(model).encode() + b','
                body = b'{' + directive + model_field + rest + b'}'
                affected = host == 'df.loki.delve.office.com' and model == 'claude-opus-5.5'
                with self.subTest(host=host, model=model):
                    upstream = Gateway(None)
                    with patch('server.load_config', return_value=('https://' + host + '/api/v1/llmapi', {}, catalog)), \
                         patch('server.http.client.HTTPSConnection', return_value=upstream) as connect, \
                         patch.object(upstream, 'request', wraps=upstream.request) as send:
                        status, _ = self.post(body, headers={'anthropic-beta': beta})
                    self.assertEqual(status, 200 if affected else 400)
                    connect.assert_called_once_with(host, timeout=30)
                    send.assert_called_once()
                    self.assertEqual(upstream.captured[2], b'{' + model_field + rest + b'}' if affected else body)
                    self.assertEqual(upstream.captured[3]['anthropic-beta'], beta)
        self.wait_for(lambda: self.server.snapshot()['active_connections'] == 0)
        rows = [json.loads(line) for line in (self.root/'proxy.log').read_text().splitlines()]
        responses = [row for row in rows if row['event'] == 'upstream_response']
        self.assertEqual(len(responses), 10)
        for row in responses:
            affected = row['upstream_environment'] == 'df' and row['model'] == 'claude-opus-5.5'
            self.assertEqual(row['context_management_compat_applied'], affected)
            self.assertEqual(row['has_context_management'], not affected)
        self.assertTrue(all(row['beta_context_management'] for row in responses))

    def test_loki_compat_uses_actual_model_after_auto_and_1m_alias_resolution(self):
        directive = b'"context_management":{"edits":[{"type":"clear_thinking_20251015","keep":"all"}]},'
        rest = b'"messages":[],"max_tokens":64'
        for resolved in ('claude-opus-5.5', 'claude-opus-5-5', 'claude-opus-6'):
            catalog = CATALOG + [{'model_id': resolved}]
            for alias in ('copilot-auto[1m]', 'copilot-opus', resolved.replace('.', '-') + '[1m]'):
                body = b'{' + directive + b'"model":' + json.dumps(alias).encode() + b',' + rest + b'}'
                affected = resolved != 'claude-opus-6'
                upstream = FakeUpstream(FakeResponse(b'{"type":"message","content":[]}'))
                with self.subTest(resolved=resolved, alias=alias), \
                     patch('server.load_config', return_value=('https://df.loki.delve.office.com/api/v1/llmapi', {}, catalog)), \
                     patch('server.http.client.HTTPSConnection', return_value=upstream):
                    status, _ = self.post(body)
                self.assertEqual(status, 200)
                expected = b'{' + (b'' if affected else directive) + b'"model":' + json.dumps(resolved).encode() + b',' + rest + b'}'
                self.assertEqual(upstream.captured[2], expected)

    def test_loki_compat_opt_out_and_real_context_edits_are_not_silently_rewritten(self):
        catalog = CATALOG + [{'model_id': 'claude-opus-5.5'}]
        for enabled, edit in ((False, {'type': 'clear_thinking_20251015', 'keep': 'all'}),
                              (True, {'type': 'clear_tool_uses_20250919'})):
            self.server.options['loki_context_management_compat'] = enabled
            body = json.dumps({'model': 'claude-opus-5.5', 'messages': [], 'context_management': {'edits': [edit]}}).encode()
            upstream = FakeUpstream(FakeResponse(b'{"error":{"type":"invalid_request_error"}}', status=400))
            with patch('server.load_config', return_value=('https://df.loki.delve.office.com', {}, catalog)), \
                 patch('server.http.client.HTTPSConnection', return_value=upstream) as connect:
                status, _ = self.post(body)
            self.assertEqual(status, 400)
            connect.assert_called_once()
            self.assertEqual(upstream.captured[2], body)
        self.wait_for(lambda: self.server.snapshot()['active_connections'] == 0)
        rows = [json.loads(line) for line in (self.root/'proxy.log').read_text().splitlines()]
        self.assertTrue(all(not row['context_management_compat_applied'] for row in rows if row['event'] == 'upstream_response'))

    def test_loki_compat_option_defaults_on_for_old_files_and_requires_boolean(self):
        path = self.root/'proxy-options.json'
        path.write_text('{}')
        self.assertTrue(load_options(self.root)['loki_context_management_compat'])
        path.write_text('{"loki_context_management_compat":false}')
        self.assertFalse(load_options(self.root)['loki_context_management_compat'])
        for value in (0, 1, 'true', None, []):
            path.write_text(json.dumps({'loki_context_management_compat': value}))
            with self.assertRaises(ValueError):
                load_options(self.root)

    def test_thinking_display_compat_scope_aliases_and_wire_preservation(self):
        display_beta = 'thinking-display-updates-2026-08-18'
        beta = 'context-1m-2025-08-07,' + display_beta + ',advanced-tool-use-2025-11-20'
        preserved = b'"messages":[{"role":"user","content":"PRIVATE_PROMPT"},{"role":"system","content":"PRIVATE_SYSTEM"}],"tools":[{"name":"PRIVATE_TOOL","input_schema":{"type":"object"},"defer_loading":true}],"output_config":{"effort":"xhigh"},"max_tokens":2.56e2'
        stream = b'data: {"type":"message_start","message":{"usage":{"input_tokens":26}}}\n\ndata: {"type":"message_delta","usage":{"output_tokens":4}}\n\ndata: {"type":"message_stop"}\n\n'

        class Gateway(FakeUpstream):
            def request(inner, method, path, body, headers):
                super().request(method, path, body, headers)
                # This synthetic validator requires both parts to be removed;
                # it does not claim the real server rejects each part alone.
                rejected = ('display' in json.loads(body)['thinking'] or
                            display_beta in headers.get('anthropic-beta', ''))
                inner.response = FakeResponse(b'{"error":{"message":"Upstream rejected the request."}}'
                    if rejected else stream, 'application/json' if rejected else 'text/event-stream',
                    status=400 if rejected else 200)

        cases = (
            ('df.loki.delve.office.com', 'claude-opus-5.5', True, '/v1/messages', False, True),
            ('df.loki.delve.office.com', 'claude-opus-5-5[1m]', True, '/v1/messages?beta=true', False, True),
            ('df.loki.delve.office.com', 'copilot-auto[1m]', True, '/v1/messages', False, True),
            ('df.loki.delve.office.com', 'copilot-auto[1m]', True, '/v1/messages', True, False),
            ('loki.delve.office.com', 'claude-opus-5.5', True, '/v1/messages', False, False),
            ('df.loki.delve.office.com', 'claude-opus-5', True, '/v1/messages', False, False),
            ('df.loki.delve.office.com', 'claude-sonnet-5.5', True, '/v1/messages', False, False),
            ('df.loki.delve.office.com', 'claude-opus-5.5', False, '/v1/messages', False, False),
            ('df.loki.delve.office.com', 'claude-opus-5.5', True, '/v1/messages/count_tokens', False, False),
        )
        for host, model, enabled, path, future, affected in cases:
            catalog = [{'model_id': m} for m in ('claude-opus-5.5', 'claude-opus-5', 'claude-sonnet-5.5')]
            if future:
                catalog.append({'model_id': 'claude-opus-6'})
            body = b'{"model":' + json.dumps(model).encode() + b',"stream":true,"thinking":{ "display":"updates", "type":"adaptive" },' + preserved + b'}'
            self.server.options['loki_thinking_display_compat'] = enabled
            upstream = Gateway(None)
            with self.subTest(host=host, model=model, enabled=enabled, path=path, future=future), \
                 patch('server.load_config', return_value=('https://' + host + '/api/v1/llmapi', {}, catalog)), \
                 patch('server.http.client.HTTPSConnection', return_value=upstream) as connect, \
                 patch.object(upstream, 'request', wraps=upstream.request) as send:
                status, response = self.post(body, path, {'anthropic-beta': beta})
            connect.assert_called_once_with(host, timeout=30)
            send.assert_called_once()
            self.assertEqual(status, 200 if affected else 400)
            self.assertIn(preserved, upstream.captured[2])
            self.assertEqual(upstream.captured[3]['anthropic-beta'], beta.replace(display_beta + ',', '') if affected else beta)
            if affected:
                self.assertEqual(response, stream)
                self.assertIn(b'"thinking":{ "type":"adaptive" }', upstream.captured[2])
            else:
                self.assertIn(b'"thinking":{ "display":"updates", "type":"adaptive" }', upstream.captured[2])
            if future:
                self.assertEqual(json.loads(upstream.captured[2])['model'], 'claude-opus-6')
        self.wait_for(lambda: self.server.snapshot()['active_connections'] == 0)
        text = (self.root/'proxy.log').read_text()
        self.assertNotIn('PRIVATE', text)
        rows = [json.loads(line) for line in text.splitlines()]
        responses = [r for r in rows if r['event'] == 'upstream_response']
        self.assertEqual(len(responses), len(cases))
        for row, case in zip(responses, cases):
            self.assertEqual(row['thinking_display_compat_applied'], case[-1])
            self.assertEqual(row['thinking_mode'], 'adaptive')
            self.assertEqual(row['thinking_display_mode'], 'absent' if case[-1] else 'updates')
            self.assertEqual(row['beta_thinking_display_updates'], not case[-1])
            self.assertTrue(row['beta_context_1m'])
            self.assertTrue(row['beta_advanced_tool_use'])

    def test_tool_search_beta_is_renamed_only_for_prod_and_body_bytes_are_preserved(self):
        refused, accepted = 'tool-search-tool-2025-10-19', 'advanced-tool-use-2025-11-20'
        beta = 'claude-code-20250219,interleaved-thinking-2025-05-14,' + refused
        body = (b'{"model":"claude-opus-5.5","stream":true,"messages":[{"role":"user","content":"PRIVATE_PROMPT"},'
                b'{"role":"assistant","content":[{"type":"tool_use","id":"toolu_1","name":"ToolSearch","input":{"query":"PRIVATE_QUERY"}}]},'
                b'{"role":"user","content":[{"type":"tool_result","tool_use_id":"toolu_1","content":[{"type":"tool_reference","tool_name":"PRIVATE_TOOL"}]}]}],'
                b'"tools":[{"name":"ToolSearch","input_schema":{"type":"object"}},'
                b'{"name":"PRIVATE_TOOL","description":"PRIVATE_DESC","input_schema":{"type":"object"},"defer_loading":true}],"max_tokens":2.56e2}')
        stream = b'data: {"type":"message_start","message":{"usage":{"input_tokens":26}}}\n\ndata: {"type":"message_delta","usage":{"output_tokens":4}}\n\ndata: {"type":"message_stop"}\n\n'

        class Gateway(FakeUpstream):
            def request(inner, method, path, body, headers):
                super().request(method, path, body, headers)
                rejected = refused in headers.get('anthropic-beta', '')
                inner.response = FakeResponse(b'{"error":{"message":"The requested anthropic-beta feature is not supported."}}'
                    if rejected else stream, 'application/json' if rejected else 'text/event-stream',
                    status=400 if rejected else 200)

        cases = (
            ('loki.delve.office.com', True, '/v1/messages', True),
            ('loki.delve.office.com', True, '/v1/messages?beta=true', True),
            ('loki.delve.office.com', False, '/v1/messages', False),
            ('df.loki.delve.office.com', True, '/v1/messages', False),
        )
        for host, enabled, path, affected in cases:
            self.server.options['loki_tool_search_beta_compat'] = enabled
            upstream = Gateway(None)
            with self.subTest(host=host, enabled=enabled, path=path), \
                 patch('server.load_config', return_value=('https://' + host + '/api/v1/llmapi', {}, [{'model_id': 'claude-opus-5.5'}])), \
                 patch('server.http.client.HTTPSConnection', return_value=upstream) as connect:
                status, response = self.post(body, path, {'anthropic-beta': beta})
            connect.assert_called_once_with(host, timeout=30)
            self.assertEqual(upstream.captured[2], body)
            self.assertEqual(upstream.captured[3]['anthropic-beta'], beta.replace(refused, accepted) if affected else beta)
            self.assertEqual(status, 200 if affected else 400)
            if affected:
                self.assertEqual(response, stream)
        self.wait_for(lambda: self.server.snapshot()['active_connections'] == 0)
        text = (self.root/'proxy.log').read_text()
        self.assertNotIn('PRIVATE', text)
        responses = [r for r in map(json.loads, text.splitlines()) if r['event'] == 'upstream_response']
        self.assertEqual([r['tool_search_beta_compat_applied'] for r in responses], [c[-1] for c in cases])
        self.assertTrue(all(r['beta_tool_search'] != r['tool_search_beta_compat_applied'] for r in responses))
        self.assertEqual([r['beta_advanced_tool_use'] for r in responses], [c[-1] for c in cases])
        self.assertTrue(all(r['beta_unknown_count'] == 0 and r['deferred_tool_count'] == 1 and r['tool_reference_count'] == 1
                            for r in responses))
        errors = [r for r in map(json.loads, text.splitlines()) if r['event'] == 'upstream_http_error']
        self.assertEqual(len(errors), sum(not c[-1] for c in cases))
        self.assertTrue(all(r['upstream_beta_unsupported'] and not r['upstream_generic_rejection'] for r in errors))

    def test_tool_search_beta_option_defaults_on_and_requires_boolean(self):
        path = self.root/'proxy-options.json'
        path.write_text('{}')
        self.assertTrue(load_options(self.root)['loki_tool_search_beta_compat'])
        path.write_text('{"loki_tool_search_beta_compat":false}')
        self.assertFalse(load_options(self.root)['loki_tool_search_beta_compat'])
        self.assertTrue(load_options(self.root)['loki_cache_ttl_compat'])
        for value in (0, 1, 'true', None, []):
            path.write_text(json.dumps({'loki_tool_search_beta_compat': value}))
            with self.assertRaises(ValueError):
                load_options(self.root)

    def test_fallback_credit_beta_is_dropped_only_for_prod_and_body_bytes_are_preserved(self):
        refused = 'fallback-credit-2026-06-01'
        body = b'{"model":"claude-opus-5.5","messages":[{"role":"user","content":"PRIVATE_PROMPT"}],"max_tokens":2.56e2}'
        reply = b'{"id":"msg_1","type":"message","content":[],"usage":{"input_tokens":3,"output_tokens":1}}'

        class Gateway(FakeUpstream):
            def request(inner, method, path, body, headers):
                super().request(method, path, body, headers)
                rejected = refused in headers.get('anthropic-beta', '')
                inner.response = FakeResponse(b'{"error":{"message":"The requested anthropic-beta feature is not supported."}}'
                    if rejected else reply, 'application/json', status=400 if rejected else 200)

        mixed = 'claude-code-20250219, ' + refused + ' ,effort-2025-11-24'
        cases = (
            ('loki.delve.office.com', True, mixed, 'claude-code-20250219,effort-2025-11-24', True),
            ('loki.delve.office.com', True, refused, None, True),
            ('loki.delve.office.com', True, 'claude-code-20250219', 'claude-code-20250219', False),
            ('loki.delve.office.com', False, mixed, mixed, False),
            ('df.loki.delve.office.com', True, mixed, mixed, False),
        )
        for host, enabled, beta, sent, affected in cases:
            self.server.options['loki_fallback_credit_beta_compat'] = enabled
            upstream = Gateway(None)
            with self.subTest(host=host, enabled=enabled, beta=beta), \
                 patch('server.load_config', return_value=('https://' + host + '/api/v1/llmapi', {}, [{'model_id': 'claude-opus-5.5'}])), \
                 patch('server.http.client.HTTPSConnection', return_value=upstream):
                status, response = self.post(body, '/v1/messages', {'anthropic-beta': beta})
            self.assertEqual(upstream.captured[2], body)
            self.assertEqual(upstream.captured[3].get('anthropic-beta'), sent)
            self.assertEqual(status, 400 if refused in (sent or '') else 200)
        self.wait_for(lambda: self.server.snapshot()['active_connections'] == 0)
        text = (self.root/'proxy.log').read_text()
        self.assertNotIn('PRIVATE', text)
        self.assertNotIn(refused, text)
        responses = [r for r in map(json.loads, text.splitlines()) if r['event'] == 'upstream_response']
        self.assertEqual([r['fallback_credit_beta_compat_applied'] for r in responses], [c[-1] for c in cases])
        self.assertEqual([r['beta_fallback_credit'] for r in responses],
                         [refused in (c[3] or '') for c in cases])

    def test_fallback_credit_beta_option_defaults_on_and_requires_boolean(self):
        path = self.root/'proxy-options.json'
        path.write_text('{}')
        self.assertTrue(load_options(self.root)['loki_fallback_credit_beta_compat'])
        path.write_text('{"loki_fallback_credit_beta_compat":false}')
        self.assertFalse(load_options(self.root)['loki_fallback_credit_beta_compat'])
        self.assertTrue(load_options(self.root)['loki_tool_search_beta_compat'])
        for value in (0, 1, 'true', None, []):
            path.write_text(json.dumps({'loki_fallback_credit_beta_compat': value}))
            with self.assertRaises(ValueError):
                load_options(self.root)

    def test_prod_prompt_scan_413_is_returned_as_prompt_too_long_400_only_where_eligible(self):
        dlp = (b'{"error":{"message":"The request text exceeds the configured prompt data protection scan limit.",'
               b'"type":"invalid_request_error","code":"prompt_dlp_content_too_large"}}')
        body = b'{"model":"claude-opus-5.5","stream":true,"max_tokens":64,"messages":[{"role":"user","content":"PRIVATE_PROMPT"}]}'
        cases = (
            ('loki.delve.office.com', True, '/v1/messages?beta=true', True),
            ('loki.delve.office.com', False, '/v1/messages', False),
            ('df.loki.delve.office.com', True, '/v1/messages', False),
            ('loki.delve.office.com', True, '/v1/chat/completions', False),
        )
        for host, enabled, path, affected in cases:
            self.server.options['loki_prompt_too_large_compat'] = enabled
            upstream = FakeUpstream(FakeResponse(dlp, status=413))
            with self.subTest(host=host, enabled=enabled, path=path), \
                 patch('server.load_config', return_value=('https://' + host + '/api/v1/llmapi', {}, [{'model_id': 'claude-opus-5.5'}])), \
                 patch('server.http.client.HTTPSConnection', return_value=upstream):
                status, response = self.post(body, path)
            error = json.loads(response)['error']
            if affected:
                self.assertEqual(status, 400)
                self.assertEqual(json.loads(response)['type'], 'error')
                self.assertEqual(error['type'], 'invalid_request_error')
                self.assertEqual(error['code'], 'prompt_too_long')
                self.assertTrue(error['message'].startswith('prompt is too long'))
                self.assertIn('capability_rejected: prompt_too_long', error['message'])
            else:
                self.assertEqual(status, 413)
                self.assertEqual(error['message'], 'The request text exceeds the configured prompt data protection scan limit.')
        self.wait_for(lambda: self.server.snapshot()['active_connections'] == 0)
        text = (self.root/'proxy.log').read_text()
        self.assertNotIn('PRIVATE', text)
        self.assertNotIn('scan limit', text)
        records = [json.loads(line) for line in text.splitlines()]
        errors = [r for r in records if r['event'] == 'upstream_http_error']
        self.assertEqual([r['prompt_too_large_compat_applied'] for r in errors], [c[-1] for c in cases])
        self.assertTrue(all(r['upstream_status'] == 413 and r['upstream_error_code'] == 'prompt_dlp_content_too_large'
                            for r in errors))
        finished = [r for r in records if r['event'] == 'request_finished']
        self.assertEqual({r['request_id']: (r['status'], r['upstream_status']) for r in finished},
                         {r['request_id']: (400 if r['prompt_too_large_compat_applied'] else 413, 413) for r in errors})

    def test_prompt_too_large_option_defaults_on_and_requires_boolean(self):
        path = self.root/'proxy-options.json'
        path.write_text('{}')
        self.assertTrue(load_options(self.root)['loki_prompt_too_large_compat'])
        path.write_text('{"loki_prompt_too_large_compat":false}')
        self.assertFalse(load_options(self.root)['loki_prompt_too_large_compat'])
        for value in (0, 1, 'true', None, []):
            path.write_text(json.dumps({'loki_prompt_too_large_compat': value}))
            with self.assertRaises(ValueError):
                load_options(self.root)

    def test_thinking_display_header_is_omitted_when_no_other_beta_remains(self):
        body = b'{"model":"claude-opus-5.5","stream":true,"thinking":{"type":"adaptive","display":"updates"},"messages":[],"context_management":{"edits":[{"type":"clear_thinking_20251015","keep":"all"}]}}'
        upstream = FakeUpstream(FakeResponse(b'{"error":{"message":"Still rejected."}}', status=400))
        with patch('server.load_config', return_value=('https://df.loki.delve.office.com/api/v1/llmapi', {}, [{'model_id': 'claude-opus-5.5'}])), \
             patch('server.http.client.HTTPSConnection', return_value=upstream) as connect, \
             patch.object(upstream, 'request', wraps=upstream.request) as send:
            status, response = self.post(body, headers={'anthropic-beta': 'thinking-display-updates-2026-08-18'})
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(response)['error']['message'], 'Still rejected.')
        connect.assert_called_once()
        send.assert_called_once()
        self.assertNotIn('anthropic-beta', upstream.captured[3])
        parsed = json.loads(upstream.captured[2])
        self.assertNotIn('context_management', parsed)
        self.assertEqual(parsed['thinking'], {'type': 'adaptive'})

    def test_thinking_display_option_is_independent_defaults_on_and_requires_boolean(self):
        path = self.root/'proxy-options.json'
        path.write_text('{"loki_context_management_compat":false}')
        self.assertTrue(load_options(self.root)['loki_thinking_display_compat'])
        self.assertFalse(load_options(self.root)['loki_context_management_compat'])
        path.write_text('{"loki_thinking_display_compat":false}')
        self.assertFalse(load_options(self.root)['loki_thinking_display_compat'])
        self.assertTrue(load_options(self.root)['loki_context_management_compat'])
        for value in (0, 1, 'true', None, []):
            path.write_text(json.dumps({'loki_thinking_display_compat': value}))
            with self.assertRaises(ValueError):
                load_options(self.root)

    def test_openai_diagnostics_describe_adapted_payload_without_adding_native_beta(self):
        upstream = FakeUpstream(FakeResponse(b'{"error":{"type":"invalid_request_error"}}', status=400))
        with patch('server.load_config', return_value=('https://example.invalid', {}, CATALOG)), \
             patch('server.http.client.HTTPSConnection', return_value=upstream):
            status, _ = self.post(b'{"model":"claude-opus-5","messages":[{"role":"user","content":"PRIVATE_PROMPT"}],"max_tokens":64}',
                '/v1/chat/completions', {'anthropic-beta': 'PRIVATE_HEADER'})
        self.assertEqual(status, 400)
        self.assertNotIn('anthropic-beta', upstream.captured[3])
        payload = json.loads(upstream.captured[2])
        self.wait_for(lambda: self.server.snapshot()['active_connections'] == 0)
        text = (self.root/'proxy.log').read_text()
        self.assertNotIn('PRIVATE', text)
        response = next(json.loads(line) for line in text.splitlines() if json.loads(line)['event'] == 'upstream_response')
        self.assertEqual(response['endpoint_kind'], 'chat_completions')
        self.assertEqual(response['beta_count'], 0)
        self.assertEqual(response['thinking_mode'], payload['thinking']['type'])
        self.assertEqual(response['effort_mode'], payload['output_config']['effort'])

    def test_multiline_sse_event_has_total_size_bound(self):
        raw = (b'data: ' + b' '*600000 + b'\n')*2 + b'\n'
        with self.assertRaisesRegex(RuntimeError, 'size limit'):
            list(iter_sse(io.BytesIO(raw)))

    def test_openai_flushes_sparse_deltas_before_next_read_and_batches_bursts(self):
        def frame(event):
            return b'data: ' + json.dumps(event).encode() + b'\n\n'

        def text(value):
            return frame({'type': 'content_block_delta', 'delta': {'type': 'text_delta', 'text': value}})

        received = threading.Event()
        blocks = iter([frame({'type': 'ping'}) + text('first') + text('second'),
                       text('burst') * 40 + frame({'type': 'message_stop'}) + b'data: invalid\n\n'])

        class GatedResponse(FakeResponse):
            reads = 0

            def read1(inner, size):
                inner.reads += 1
                if inner.reads == 2 and not received.wait(4):
                    raise AssertionError('Proxy waited for another upstream read before flushing.')
                return next(blocks)

        upstream = FakeUpstream(GatedResponse(b'', 'text/event-stream'))
        with patch('server.load_config', return_value=('https://example.invalid', {}, CATALOG)), \
             patch('server.upstream_connection', return_value=upstream):
            conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=6)
            try:
                conn.request('POST', '/v1/chat/completions',
                             b'{"model":"claude-opus-5","messages":[{"role":"user","content":"fixture"}],"stream":true}',
                             {'Content-Type': 'application/json'})
                with conn.getresponse() as response:
                    self.assertEqual(response.status, 200)
                    for expected in ('first', 'second'):
                        self.assertEqual(json.loads(response.readline()[6:])['choices'][0]['delta']['content'], expected)
                        self.assertEqual(response.readline(), b'\n')
                    received.set()
                    frames = response.read().split(b'\n\n')
            finally:
                received.set()
                conn.close()
        self.assertEqual(frames[-2:], [b'data: [DONE]', b''])
        self.assertEqual([json.loads(f[6:])['choices'][0]['delta']['content'] for f in frames[:-2]], ['burst'] * 40)
        self.wait_for(lambda: self.server.snapshot()['active_connections'] == 0)
        records = [json.loads(line) for line in (self.root/'proxy.log').read_text().splitlines()]
        row = next(r for r in records if r['event'] == 'request_finished')
        self.assertLessEqual(row['upstream_headers_ms'], row['upstream_first_event_ms'])
        self.assertLessEqual(row['upstream_first_event_ms'], row['upstream_first_text_ms'])
        self.assertLessEqual(row['upstream_first_text_ms'], row['client_first_text_ms'])
        self.assertEqual(row['stream_event_count'], 44)
        self.assertLess(row['stream_write_count'], 10)
        self.assertNotIn('upstream_first_tool_ms', row)

    def test_openai_flushes_valid_pending_delta_before_malformed_event(self):
        event = b'data: {"type":"content_block_delta","delta":{"type":"text_delta","text":"kept"}}\n\n'
        upstream = FakeUpstream(FakeResponse(event * 2 + b'data: malformed\n\n', 'text/event-stream'))
        with patch('server.load_config', return_value=('https://example.invalid', {}, CATALOG)), \
             patch('server.upstream_connection', return_value=upstream):
            status, body = self.post(b'{"model":"claude-opus-5","messages":[{"role":"user","content":"fixture"}],"stream":true}',
                                     '/v1/chat/completions')
        self.assertEqual(status, 200)
        frames = [json.loads(line[6:]) for line in body.splitlines() if line.startswith(b'data: ')]
        self.assertEqual([f['choices'][0]['delta']['content'] for f in frames[:-1]], ['kept', 'kept'])
        self.assertIn('error', frames[-1])
        self.assertNotIn(b'[DONE]', body)

    def test_openai_streamed_continuation_and_next_tool_result_on_the_wire(self):
        events = [
            {'type': 'content_block_start', 'index': 0, 'content_block': {'type': 'thinking', 'thinking': ''}},
            {'type': 'content_block_delta', 'index': 0, 'delta': {'type': 'signature_delta', 'signature': 'PRIVATE-'}},
            {'type': 'content_block_delta', 'index': 0, 'delta': {'type': 'signature_delta', 'signature': 'signature'}},
            {'type': 'content_block_stop', 'index': 0},
            {'type': 'content_block_start', 'index': 1, 'content_block': {'type': 'redacted_thinking', 'data': 'PRIVATE-data'}},
            {'type': 'content_block_stop', 'index': 1},
            {'type': 'content_block_start', 'index': 2, 'content_block': {'type': 'tool_use', 'id': 'c', 'name': 'lookup', 'input': {}}},
            {'type': 'content_block_delta', 'index': 2, 'delta': {'type': 'input_json_delta', 'partial_json': '{}'}},
            {'type': 'content_block_stop', 'index': 2},
            {'type': 'message_delta', 'delta': {'stop_reason': 'tool_use'}}, {'type': 'message_stop'}]
        wire = b''.join(b'data: ' + json.dumps(e).encode() + b'\n\n' for e in events)
        first = FakeUpstream(FakeResponse(wire, 'text/event-stream'))
        second = FakeUpstream(FakeResponse(b'{"type":"message","content":[]}'))
        user = {'role': 'user', 'content': 'begin'}
        session = {'X-LiteLLM-Session-Id': 'vscode-chat-012345abcdef'}
        self.enterContext(patch('server.claims', return_value={'tid': 'tenant-a', 'oid': 'account-a'}))
        with patch('server.load_config', return_value=('https://example.invalid', {}, CATALOG)), \
             patch('server.upstream_connection', side_effect=[first, second]):
            status, body = self.post(json.dumps({'messages': [user], 'stream': True}).encode(), '/v1/chat/completions', session)
            self.assertEqual(status, 200)
            self.assertTrue(body.endswith(b'data: [DONE]\n\n'))
            deltas = [json.loads(line[6:])['choices'][0]['delta'] for line in body.splitlines()
                      if line.startswith(b'data: {')]
            blocks = [b for d in deltas for b in d.get('thinking_blocks', [])]
            self.assertEqual(blocks, [{'type': 'thinking', 'thinking': '', 'signature': 'PRIVATE-signature'},
                                      {'type': 'redacted_thinking', 'data': 'PRIVATE-data'}])
            self.assertFalse(any(d.get('reasoning_content') or d.get('content') for d in deltas))
            tool, args = [d['tool_calls'][0] for d in deltas if 'tool_calls' in d]
            self.assertNotEqual(tool['id'], 'c')
            self.assertEqual((tool['index'], args['index']), (0, 0))
            tool['function']['arguments'] = args['function']['arguments']
            history = [user, {'role': 'assistant', 'tool_calls': [tool]},
                       {'role': 'tool', 'tool_call_id': tool['id'], 'content': 'ok'}]
            status, _ = self.post(json.dumps({'messages': history}).encode(), '/v1/chat/completions', session)
            self.assertEqual(status, 200)
        messages = json.loads(second.captured[2])['messages']
        self.assertEqual(messages[1]['content'], [*blocks, events[6]['content_block']])
        self.assertEqual(messages[2]['content'][0]['tool_use_id'], 'c')
        # Next user turn strips thinking_blocks on historical assistant messages; the server's
        # in-memory ThinkingCache restores the exact prefix bytes without persisting private data.
        third = FakeUpstream(FakeResponse(b'{"type":"message","content":[{"type":"text","text":"ok"}]}'))
        stripped_history = [user, {'role': 'assistant', 'tool_calls': [tool]},
                            {'role': 'tool', 'tool_call_id': tool['id'], 'content': 'ok'},
                            {'role': 'assistant', 'content': 'first reply'},
                            {'role': 'user', 'content': 'next turn'}]
        with patch('server.load_config', return_value=('https://example.invalid', {}, CATALOG)), \
             patch('server.upstream_connection', return_value=third):
            status, _ = self.post(json.dumps({'messages': stripped_history}).encode(), '/v1/chat/completions', session)
            self.assertEqual(status, 200)
        restored_messages = json.loads(third.captured[2])['messages']
        self.assertEqual(restored_messages[:2], messages[:2])
        self.wait_for(lambda: self.server.snapshot()['active_connections'] == 0)
        log = (self.root/'proxy.log').read_text()
        self.assertNotIn('PRIVATE', log)
        records = [json.loads(line) for line in log.splitlines()]
        sent = next(r for r in records if r['event'] == 'request_finished' and r['streaming'])
        self.assertEqual((sent['stream_signed_blocks_out'], sent['stream_redacted_blocks_out']), (1, 1))
        self.assertNotIn('upstream_first_reasoning_ms', sent)
        self.assertTrue(any(r['event'] == 'upstream_response' and r['content_thinking_count'] == 1
                            and r['content_redacted_thinking_count'] == 1 for r in records))
        self.assertEqual(sum(r['event'] == 'upstream_response' and r.get('thinking_cache_restored_count') == 2
                     for r in records), 2)

    @unittest.skipUnless(os.name == 'nt', 'Windows current-user data protection')
    def test_cli_continuation_persists_only_in_its_session_account_model_and_backend(self):
        path = self.root / 'private' / 'continuations.sqlite3'
        session = str(uuid.uuid4())
        user = {'role': 'user', 'content': 'shared question'}
        blocks = [{'type': 'redacted_thinking', 'data': 'PRIVATE-continuation'}]
        assistant = {'role': 'assistant', 'content': 'same text in both sessions'}
        base = 'https://example.invalid'
        catalog = [{'model_id': name} for name in ('model-a', 'model-b')]

        def send(headers, *, owner='account-a', tenant='tenant-a', upstream=base,
                 model='model-a', metadata=None, route='/v1/chat/completions', first=False):
            content = [*blocks, {'type': 'text', 'text': assistant['content']}] if first else []
            fake = FakeUpstream(FakeResponse(json.dumps({'type': 'message', 'content': content}).encode()))
            history = [user] if first else [user, assistant, {'role': 'user', 'content': 'continue'}]
            body = {'messages': history, 'model': model, 'metadata': metadata}
            with patch('server.claims', return_value={'tid': tenant, 'oid': owner}), \
                 patch('server.load_config', return_value=(upstream, {}, catalog)), \
                 patch('server.upstream_connection', return_value=fake):
                status, _ = self.post(json.dumps(body).encode(), route, headers)
            self.assertEqual(status, 200)
            self.assertNotIn('/sessions/', fake.captured[1])
            if not first:
                return json.loads(fake.captured[2])['messages'][1]['content'][:-1]

        self.server.thinking_cache.close()
        self.server.thinking_cache = ThinkingCache(ttl=-1, path=path)
        send({'X-Proxy-Session-Id': session}, first=True)
        self.server.thinking_cache.close()
        self.server.thinking_cache = ThinkingCache(ttl=-1, path=path)
        self.assertEqual(send({}, metadata={'session_id': session}), blocks)
        header = {'X-LiteLLM-Session-Id': session}
        self.assertEqual(send(header), blocks)
        self.assertEqual(send({}, route='/sessions/' + session + '/v1/chat/completions'), blocks)
        self.assertEqual(send(header, route='/sessions/' + str(uuid.uuid4()) + '/v1/chat/completions'), [])
        for options in ({'owner': 'account-b'}, {'tenant': 'tenant-b'}, {'upstream': base + '/other'},
                        {'model': 'model-b'}, {'owner': ''}, {'metadata': {'session_id': str(uuid.uuid4())}}):
            with self.subTest(options=options):
                self.assertEqual(send(header, **options), [])
        for other in ({}, {'X-Proxy-Session-Id': 'not-a-session-uuid'}, {'X-Proxy-Session-Id': str(uuid.uuid4())},
                      {'X-LiteLLM-Session-Id': 'vscode-folder-012345abcdef'},
                      {'X-LiteLLM-Session-Id': 'vscode-chat-012345abcdef'}):
            self.assertEqual(send(other), [])
        self.assertNotIn(session.encode(), path.read_bytes())
        self.assertNotIn(b'PRIVATE-continuation', path.read_bytes())
        self.assertNotIn(b'shared question', path.read_bytes())
        user['content'] = 'edited opening'
        self.assertEqual(send(header), [])

    def test_independent_litellm_chats_with_same_opening_receive_different_handles(self):
        session = {'X-LiteLLM-Session-Id': 'vscode-chat-012345abcdef'}
        raw = b'{"type":"message","content":[{"type":"tool_use","id":"call","name":"f","input":{}}]}'
        def post(body):
            upstream = FakeUpstream(FakeResponse(raw))
            with patch('server.upstream_connection', return_value=upstream):
                status, result = self.post(json.dumps(body).encode(), '/v1/chat/completions', session)
            self.assertEqual(status, 200)
            return json.loads(result)['choices'][0]['message'], json.loads(upstream.captured[2])
        self.enterContext(patch('server.load_config', return_value=('https://example.invalid', {}, CATALOG)))
        self.enterContext(patch('server.claims', return_value={'tid': 'tenant', 'oid': 'account'}))
        user = {'role': 'user', 'content': 'identical opening'}
        first, _ = post({'messages': [user]})
        other, _ = post({'messages': [user]})
        self.assertNotEqual(first['tool_calls'][0]['id'], other['tool_calls'][0]['id'])
        def history(reply):
            return {'messages': [user, reply, {'role': 'tool', 'tool_call_id': reply['tool_calls'][0]['id'], 'content': 'ok'}]}
        first['thinking_blocks'] = [{'type': 'thinking', 'thinking': '', 'signature': 'fixture'}]
        post(history(first))
        _, outbound = post(history(other))
        self.assertEqual([block['type'] for block in outbound['messages'][1]['content']], ['tool_use'])
        self.assertEqual(outbound['messages'][1]['content'][0]['id'], 'call')

    def test_openai_429_with_bounded_retry_after_waits_and_succeeds_or_aborts_on_disconnect(self):
        rate_limited = FakeUpstream(FakeResponse(
            b'{"error":{"type":"rate_limit_error","code":"rate_limited","message":"Upstream rate limited."}}',
            status=429, headers={'Content-Type': 'application/json', 'Retry-After': '60'}))
        succeeded = FakeUpstream(FakeResponse(b'{"type":"message","content":[{"type":"text","text":"recovered"}]}'))
        waits = []
        body = b'{"model":"claude-opus-5","messages":[{"role":"user","content":"test"}],"max_tokens":32}'
        with patch('server.load_config', return_value=('https://example.invalid', {}, CATALOG)), \
             patch('server.upstream_connection', side_effect=[rate_limited, succeeded]), \
             patch.object(Handler, 'wait_for_retry', side_effect=lambda s: waits.append(s)):
            status, raw = self.post(body, '/v1/chat/completions')
        self.assertEqual(status, 200)
        self.assertEqual(waits, [60.0])
        self.assertEqual(json.loads(raw)['choices'][0]['message']['content'], 'recovered')
        self.assertEqual(rate_limited.captured[2], succeeded.captured[2])

        # Retry-After above openai_rate_limit_retry_seconds (default 65s) returns 429 immediately.
        long_limit = FakeUpstream(FakeResponse(
            b'{"error":{"type":"rate_limit_error"}}', status=429, headers={'Retry-After': '120'}))
        with patch('server.load_config', return_value=('https://example.invalid', {}, CATALOG)), \
             patch('server.upstream_connection', return_value=long_limit) as connect, \
             patch.object(Handler, 'wait_for_retry', side_effect=AssertionError('Must not wait >65s')):
            status, _ = self.post(body, '/v1/chat/completions')
        self.assertEqual(status, 429)
        connect.assert_called_once()

        # Client disconnect during cooldown wait aborts without a second upstream call or 502 error.
        wait_entered = threading.Event()
        disconnect_limit = FakeUpstream(FakeResponse(
            b'{"error":{"type":"rate_limit_error"}}', status=429, headers={'Retry-After': '5'}))
        never_called = FakeUpstream(FakeResponse(b'{"type":"message","content":[]}'))
        orig_wait = Handler.wait_for_retry

        def signaled_wait(handler_self, seconds):
            wait_entered.set()
            return orig_wait(handler_self, seconds)

        with patch('server.load_config', return_value=('https://example.invalid', {}, CATALOG)), \
             patch('server.upstream_connection', side_effect=[disconnect_limit, never_called]) as connect2, \
             patch.object(Handler, 'wait_for_retry', signaled_wait):
            sock = socket.create_connection(('127.0.0.1', self.port), timeout=5)
            try:
                sock.sendall(f'POST /v1/chat/completions HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\n'
                             f'Content-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n'.encode() + body)
                self.assertTrue(wait_entered.wait(3))
            finally:
                sock.close()
            self.wait_for(lambda: self.server.snapshot()['active_requests'] == 0)
            self.assertEqual(connect2.call_count, 1)

        self.wait_for(lambda: self.server.snapshot()['active_connections'] == 0)
        records = [json.loads(line) for line in (self.root/'proxy.log').read_text().splitlines()]
        retry_events = [r for r in records if r['event'] == 'upstream_429_retry']
        self.assertEqual(len(retry_events), 2)
        self.assertEqual(retry_events[0]['retry_seconds'], 60.0)
        finished_ok = next(r for r in records if r['event'] == 'request_finished' and r['status'] == 200)
        self.assertEqual((finished_ok['upstream_attempts'], finished_ok['upstream_429_retries']), (2, 1))
        self.assertIn('upstream_retry_wait_ms', finished_ok)
        finished_disc = next(r for r in records if r['event'] == 'request_finished' and r['outcome'] == 'disconnected')
        self.assertEqual(finished_disc['reason'], 'client_disconnect')

    def test_rotating_logs_and_offline_export_exclude_private_files(self):
        log = EventLog(self.root / 'supervisor.log', max_bytes=250, backups=2)
        try:
            for _ in range(20):
                log.event('recover', reason='worker_exited', exit_code=2, authorization='PRIVATE_FIELD')
        finally:
            log.close()
        self.assertTrue((self.root / 'supervisor.log.2').exists())
        (self.root / 'server.stderr.log').write_text('PRIVATE_STDERR')
        (self.root / 'local-options.json').write_text('PRIVATE_PATH')
        (self.root / 'proxy.log').write_text('{"event":"request_error","headers":"PRIVATE_HEADER"}\nPRIVATE_RAW_LINE\n')
        (self.root / 'proxy-errors.log.9').write_text('{"event":"timeout","stage":"upstream","body":"PRIVATE_BODY"}\nPRIVATE_RAW_LINE\n')
        (self.root / 'authorization.log').write_text(json.dumps({'event': 'authorization_expiry_advanced',
            'credential_expires_at': '2026-10-12T10:00:00+00:00', 'credential_expiry_change_seconds': 3600,
            'authorization': 'PRIVATE_TOKEN', 'claims': {'sub': 'PRIVATE_ACCOUNT'}}) + '\n')
        with patch('collect_diagnostics.status', return_value={'running': False, 'port': -1}):
            archive = collect(self.root)
        with zipfile.ZipFile(archive) as output:
            self.assertIn('authorization.log', output.namelist())
            self.assertEqual(json.loads(output.read('proxy-errors.log.9')), {'event': 'timeout', 'stage': 'upstream'})
            self.assertEqual(json.loads(output.read('authorization.log'))['credential_expiry_change_seconds'], 3600)
            self.assertNotIn('server.stderr.log', output.namelist())
            self.assertNotIn('usage.sqlite3', output.namelist())
            for name in output.namelist():
                self.assertNotIn(b'PRIVATE_', output.read(name))

    def test_disk_logging_failure_does_not_break_request(self):
        with patch.object(self.log.handler, 'emit', side_effect=OSError('disk unavailable')):
            self.log.event('resource_sample')
        self.assertFalse(self.log.healthy)
        self.assertTrue(probe(self.port, os.getpid(), 1))

    def test_runtime_options_are_validated(self):
        self.assertEqual(load_options(self.root), DEFAULT_OPTIONS)
        path = self.root / 'proxy-options.json'
        path.write_text('{"max_concurrency":2,"max_connections":8,"upstream_timeout":900}')
        self.assertEqual(load_options(self.root), {**DEFAULT_OPTIONS, 'upstream_timeout': 900})
        for raw in ('{"client_timeout":0}', '{"upstream_timeout":true}', '{"unknown":2}',
                    '{"upstream_timeout":1801}'):
            path.write_text(raw)
            with self.assertRaises(ValueError): load_options(self.root)

    def test_real_worker_keeps_listening_when_account_and_usage_storage_are_unavailable(self):
        worker_root = self.root / 'isolated worker'
        (worker_root / 'src').mkdir(parents=True)
        for name in ('server.py', 'app_config.py', 'adapter.py', 'continuation_cache.py', 'model_selection.py', 'usage_store.py', 'diagnostics.py', 'parent_lifetime.py', 'authorization.py', 'native_compat.py', 'desktop_models.py', 'token_refresh.py', 'paths.py'):
            shutil.copyfile(SRC / name, worker_root / 'src' / name)
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
        (worker_root / 'not-a-directory').write_bytes(b'fixture')
        worker = subprocess.Popen([sys.executable, '-B', str(worker_root/'src'/'server.py'), '--port', str(port),
                                   '--usage-db', str(worker_root/'not-a-directory'/'usage.sqlite3')],
                                  env={**os.environ, 'COPILOT_PROXY_DB': str(worker_root/'missing-account.db')},
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **hidden_process_options())
        try:
            self.wait_for(lambda: probe(port, worker.pid, .2))
            for path in ('/health', '/usage'):
                client = http.client.HTTPConnection('127.0.0.1', port, timeout=2)
                try:
                    client.request('GET', path)
                    response = client.getresponse()
                    self.assertEqual(response.status, 503)
                    response.read()
                finally:
                    client.close()
            self.assertTrue(probe(port, worker.pid, .2))
            self.assertIsNone(worker.poll())
        finally:
            worker.terminate()
            worker.wait(timeout=5)
        log = (worker_root / 'proxy.log').read_text()
        self.assertIn('usage_init_failed', log)
        self.assertIn('config_error', log)
        self.assertNotIn('missing-account.db', log)


if __name__ == '__main__':
    unittest.main()
