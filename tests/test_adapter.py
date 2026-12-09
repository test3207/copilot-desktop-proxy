import io
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from adapter import (DEFAULT_MAX_TOKENS, MAX_SSE_EVENT_BYTES, InvalidRequest, StreamAdapter, StreamContinuation,
                     completion, iter_sse, to_anthropic)
from continuation_cache import ThinkingCache

CATALOG = [{'model_id': 'claude-opus-5', 'supported_reasoning_efforts': '["low","high","xhigh"]'}]


class AdapterTests(unittest.TestCase):
    def test_round_trip_tool_conversation(self):
        request = {'model': 'claude-opus-5', 'reasoning_effort': 'none', 'messages': [
            {'role': 'developer', 'content': 'Use the calculator.'},
            {'role': 'user', 'content': 'Add 2 and 3.'},
            {'role': 'assistant', 'content': None, 'tool_calls': [
                {'id': 'call_1', 'type': 'function', 'function': {'name': 'add', 'arguments': '{"a":2,"b":3}'}}]},
            {'role': 'tool', 'tool_call_id': 'call_1', 'content': '5'}]}
        upstream = to_anthropic(request, CATALOG)
        self.assertEqual(upstream['messages'][1]['content'][0]['input'], {'a': 2, 'b': 3})
        self.assertEqual(upstream['messages'][2]['content'][0]['tool_use_id'], 'call_1')
        self.assertEqual(upstream['system'][0]['text'], 'Use the calculator.')
        response = completion({'id': 'test_message', 'model': 'claude-opus-5', 'content': [
            {'type': 'text', 'text': '5'}], 'stop_reason': 'end_turn',
            'usage': {'input_tokens': 3, 'cache_read_input_tokens': 4, 'output_tokens': 2}}, 'claude-opus-5')
        self.assertEqual(response['choices'][0]['message']['content'], '5')
        self.assertEqual(response['usage']['total_tokens'], 9)

    def test_stream_tool_indexes_skip_thinking_blocks(self):
        adapter = StreamAdapter('claude-opus-5', include_usage=True)
        events = [
            {'type': 'message_start', 'message': {'id': 'test', 'usage': {'input_tokens': 5}}},
            {'type': 'content_block_start', 'index': 0, 'content_block': {'type': 'thinking', 'thinking': ''}},
            {'type': 'content_block_start', 'index': 1, 'content_block': {'type': 'tool_use', 'id': 'call_1', 'name': 'add'}},
            {'type': 'content_block_delta', 'index': 1, 'delta': {'type': 'input_json_delta', 'partial_json': '{"a":'}},
            {'type': 'content_block_delta', 'index': 1, 'delta': {'type': 'input_json_delta', 'partial_json': '2}'}},
            {'type': 'message_delta', 'delta': {'stop_reason': 'tool_use'}, 'usage': {'output_tokens': 6}},
            {'type': 'message_stop'}]
        chunks = [chunk for event in events for chunk in adapter.feed(event)]
        calls = [c['choices'][0]['delta']['tool_calls'][0] for c in chunks if c['choices'] and 'tool_calls' in c['choices'][0]['delta']]
        self.assertTrue(all(call['index'] == 0 for call in calls))
        self.assertEqual(json.loads(''.join(c['function'].get('arguments', '') for c in calls)), {'a': 2})
        self.assertEqual(chunks[-2]['choices'][0]['finish_reason'], 'tool_calls')
        self.assertEqual(chunks[-1]['usage']['total_tokens'], 11)
        self.assertTrue(adapter.finished)

    def test_nonstream_assistant_continuation_round_trips_without_fabricating_blocks(self):
        blocks = [{'type': 'thinking', 'thinking': 'fixture summary', 'signature': 'signed-1'},
                  {'type': 'redacted_thinking', 'data': 'opaque-fixture'},
                  {'type': 'thinking', 'thinking': '', 'signature': 'signed-2'}]
        call = {'type': 'tool_use', 'id': 'c1', 'name': 'lookup', 'input': {'n': 1}}
        reply = completion({'content': [*blocks, call], 'stop_reason': 'tool_use'},
                           'claude-opus-5')['choices'][0]['message']
        self.assertEqual(reply['thinking_blocks'], blocks)
        self.assertEqual(reply['reasoning_content'], 'fixture summary')
        request = {'messages': [{'role': 'user', 'content': 'fixture'}, reply,
                                {'role': 'tool', 'tool_call_id': 'c1', 'content': 'ok'}]}
        self.assertEqual(to_anthropic(request, CATALOG)['messages'][1]['content'], [*blocks, call])
        del reply['thinking_blocks']
        self.assertEqual(to_anthropic(request, CATALOG)['messages'][1]['content'], [call])

    def test_continuation_rejects_malformed_or_nonassistant_history_without_echo(self):
        signed = {'type': 'thinking', 'thinking': '', 'signature': 'PRIVATE'}
        for role, value in [('user', [signed]), ('system', [signed]), ('tool', [signed]),
                            ('assistant', signed), ('assistant', [{'type': 'thinking', 'thinking': 'PRIVATE'}]),
                            ('assistant', [{'type': 'redacted_thinking', 'data': None}]),
                            ('assistant', [{'type': 'text', 'text': 'PRIVATE'}])]:
            request = {'messages': [{'role': 'user', 'content': 'begin'},
                                   {'role': role, 'content': 'ok', 'thinking_blocks': value}]}
            with self.subTest(role=role, value=value):
                with self.assertRaisesRegex(InvalidRequest, 'thinking_blocks') as err:
                    to_anthropic(request, CATALOG)
                self.assertNotIn('PRIVATE', str(err.exception))

    def test_signed_stream_never_publishes_partial_or_oversized_signatures(self):
        adapter = StreamAdapter('fixture')
        def append(index, part):
            return adapter.feed({'type': 'content_block_delta', 'index': index,
                                 'delta': {'type': 'signature_delta', 'signature': part}})
        self.assertEqual(append(1, 'A'), [])
        self.assertEqual(append(2, 'B'), [])
        self.assertEqual(append(1, 'C'), [])
        result = adapter.feed({'type': 'content_block_stop', 'index': 1})
        self.assertEqual(result[0]['choices'][0]['delta']['thinking_blocks'],
                         [{'type': 'thinking', 'thinking': '', 'signature': 'AC'}])
        with self.assertRaisesRegex(ValueError, 'ended inside'):
            adapter.feed({'type': 'message_stop'})
        self.assertFalse(adapter.finished)
        with self.assertRaisesRegex(ValueError, 'size limit'):
            append(2, 'X' * (1024 * 1024))

    def test_unicode_sse_and_incomplete_stream(self):
        wire = ': heartbeat\r\nevent: content_block_delta\r\ndata: {"type":"content_block_delta","index":0,\r\ndata: "delta":{"type":"text_delta","text":"你好"}}\r\n\r\n'
        events = list(iter_sse(io.BytesIO(wire.encode())))
        adapter = StreamAdapter('claude-opus-5')
        chunk = adapter.feed(events[0])[0]
        self.assertEqual(chunk['choices'][0]['delta']['content'], '你好')
        self.assertFalse(adapter.finished)

    def test_fragmented_sse_preserves_utf8_multiline_cr_and_eof(self):
        class OneByteReads(io.BytesIO):
            def read1(self, size):
                return super().read1(min(size, 1))

        wire = ': heartbeat\r\ndata: {"text":\rdata: "你好"}\r\rdata: {"last":true}'
        self.assertEqual(list(iter_sse(OneByteReads(wire.encode()))), [{'text': '你好'}, {'last': True}])

    def test_required_tool_does_not_enable_incompatible_default_thinking(self):
        result = to_anthropic({'messages': [{'role': 'user', 'content': 'Compute.'}],
            'tools': [{'type': 'function', 'function': {'name': 'add'}}], 'tool_choice': 'required'}, CATALOG)
        self.assertNotIn('thinking', result)
        self.assertEqual(result['tool_choice']['type'], 'any')

    def test_invalid_cache_policy_is_not_silently_dropped_or_widened(self):
        for marker in (None, {'type': 'ephemeral', 'scope': 'unexpected'}, {'type': 'ephemeral', 'ttl': '1h'}):
            with self.subTest(marker=marker), self.assertRaisesRegex(InvalidRequest, 'cache_control'):
                to_anthropic({'messages': [{'role': 'user', 'content': [
                    {'type': 'text', 'text': 'test', 'cache_control': marker}]}]}, CATALOG)

    def test_thinking_cache_restores_stripped_blocks_across_turns_with_7_day_sliding_ttl(self):
        now = [1_000_000.0]
        cache = ThinkingCache(clock=lambda: now[0])
        self.addCleanup(cache.close)
        self.assertEqual(cache.ttl, 7 * 86400)
        blocks = [{'type': 'thinking', 'thinking': 'step reasoning', 'signature': 'sig-1'},
                  {'type': 'redacted_thinking', 'data': 'redacted-1'}]
        tool_call = {'id': 'call_abc__vscode-1', 'type': 'function',
                     'function': {'name': 'read_file', 'arguments': '{"path":"a.py"}'}}
        within_turn = {'model': 'claude-opus-5', 'messages': [
            {'role': 'user', 'content': 'Read a.py'},
            {'role': 'assistant', 'content': [{'type': 'text', 'text': 'Reading', 'cache_control': {'type': 'ephemeral'}}],
             'thinking_blocks': blocks, 'tool_calls': [tool_call]},
            {'role': 'tool', 'tool_call_id': 'call_abc__vscode-1', 'content': 'ok'}]}
        first_wire = to_anthropic(within_turn, CATALOG, thinking_cache=cache, cache_scope='chat-a')
        self.assertEqual(first_wire['max_tokens'], DEFAULT_MAX_TOKENS)
        self.assertEqual(DEFAULT_MAX_TOKENS, 32_000)

        # Advance 6 days: within 7-day TTL; access slides expiry forward another 7 days.
        now[0] += 6 * 24 * 3600
        next_turn = {'model': 'claude-opus-5', 'messages': [
            {'role': 'user', 'content': 'Read a.py'},
            {'role': 'assistant', 'content': [{'type': 'text', 'text': 'Reading', 'cache_control': {'type': 'ephemeral'}}],
             'tool_calls': [tool_call]},
            {'role': 'tool', 'tool_call_id': 'call_abc__vscode-1', 'content': 'ok'},
            {'role': 'assistant', 'content': 'Done.'},
            {'role': 'user', 'content': 'Follow up question'}]}
        metrics = {}
        for scope in (None, '', 'chat-b'):
            other = to_anthropic(next_turn, CATALOG, thinking_cache=cache, cache_scope=scope)
            self.assertEqual([block['type'] for block in other['messages'][1]['content']], ['text', 'tool_use'])
        second_wire = to_anthropic(next_turn, CATALOG, thinking_cache=cache, metrics=metrics, cache_scope='chat-a')
        self.assertEqual(metrics['thinking_cache_restored_count'], 2)
        self.assertEqual(json.dumps(second_wire['messages'][:2], separators=(',', ':')),
                         json.dumps(first_wire['messages'][:2], separators=(',', ':')))

        # Advance another 6 days (12 days since insert, 6 days since last hit): still alive!
        now[0] += 6 * 24 * 3600
        self.assertEqual(len(to_anthropic(next_turn, CATALOG, thinking_cache=cache, cache_scope='chat-a')['messages'][1]['content']), 4)

        # Advance past 7 days of inactivity: only visible history remains.
        now[0] += 7 * 24 * 3600 + 1
        expired_wire = to_anthropic(next_turn, CATALOG, thinking_cache=cache, cache_scope='chat-a')
        self.assertEqual([b['type'] for b in expired_wire['messages'][1]['content']], ['text', 'tool_use'])

    def test_thinking_cache_enforces_entry_and_byte_bounds(self):
        for entries, size in ((2, 4096), (50, 200)):
            with self.subTest(entries=entries, size=size):
                cache = ThinkingCache(max_entries=entries, max_bytes=size)
                self.addCleanup(cache.close)
                for index in range(5):
                    with cache.batch() as batch:
                        cache.exchange(*batch, bytes([index]), [{'type': 'thinking', 'thinking': 'x' * 44, 'signature': 's'}])
                with cache.batch() as batch:
                    self.assertIsNone(cache.exchange(*batch, b'\x00', []))
                    self.assertIsNotNone(cache.exchange(*batch, b'\x04', []))

    @unittest.skipUnless(os.name == 'nt', 'Windows current-user data protection')
    def test_persistent_continuation_after_restart(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / 'continuations.sqlite3'
            blocks = [{'type': 'thinking', 'thinking': 'private fixture summary', 'signature': 'private fixture signature'}]
            store = ThinkingCache(ttl=-1, path=path, clock=lambda: 1)
            try:
                with store.batch() as batch:
                    store.exchange(*batch, b'fixture-key', blocks)
            finally:
                store.close()
            self.assertNotIn(b'private fixture', path.read_bytes())
            reopened = ThinkingCache(ttl=-1, path=path, clock=lambda: 365 * 86400)
            try:
                with reopened.batch() as batch:
                    self.assertIsNone(reopened.exchange(*batch, b'other-key', []))
                    self.assertEqual(reopened.exchange(*batch, b'fixture-key', []), blocks)
            finally:
                reopened.close()

    def test_unavailable_store_keeps_client_supplied_history(self):
        with TemporaryDirectory() as folder:
            blocker = Path(folder) / 'not-a-folder'
            blocker.touch()
            store = ThinkingCache(ttl=-1, path=blocker / 'cache.sqlite3')
            try:
                blocks = [{'type': 'thinking', 'thinking': '', 'signature': 'fixture'}]
                request = {'messages': [{'role': 'user', 'content': 'begin'},
                                        {'role': 'assistant', 'content': 'answer', 'thinking_blocks': blocks}]}
                metrics = {}
                wire = to_anthropic(request, CATALOG, thinking_cache=store, cache_scope='session', metrics=metrics)
                self.assertEqual(wire['messages'][1]['content'][:-1], blocks)
                self.assertEqual(metrics, {'thinking_cache_unavailable': True})
            finally:
                store.close()

    def test_partial_or_oversized_stream_has_no_replay_record(self):
        capture = StreamContinuation()
        capture.observe({'type': 'content_block_start', 'index': 0, 'content_block': {'type': 'thinking'}})
        self.assertEqual(capture.message('model'), {})
        capture.observe({'type': 'content_block_delta', 'index': 0,
                         'delta': {'type': 'thinking_delta', 'thinking': 'x' * MAX_SSE_EVENT_BYTES}})
        capture.observe({'type': 'content_block_stop', 'index': 0})
        self.assertEqual(capture.message('model'), {})

    def test_invalid_requests(self):
        for request in [[], {'messages': []}, {'messages': [{'role': 'tool', 'content': 'value'}]},
                        {'messages': [{'role': 'user', 'content': 'Hi'}], 'model': 'unknown'},
                        {'messages': [{'role': 'user', 'content': 'Hi'}], 'n': 2},
                        {'messages': [{'role': 'user', 'content': [{'type': 'image_url', 'image_url': 'invalid'}]}]},
                        {'messages': [{'role': 'user', 'content': 'Hi'}], 'response_format': {'type': 'json_schema', 'json_schema': 'invalid'}},
                        {'messages': [{'role': 'user', 'content': 'Hi'}], 'max_tokens': -1}]:
            with self.subTest(request=request), self.assertRaises(InvalidRequest):
                to_anthropic(request, CATALOG)


if __name__ == '__main__':
    unittest.main()
