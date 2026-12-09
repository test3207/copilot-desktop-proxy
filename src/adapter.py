"""OpenAI Chat Completions <-> Anthropic Messages, including SSE tool calls."""
import hashlib
import json
import sqlite3
import time
import uuid

MAX_SSE_EVENT_BYTES = 1024 * 1024
DEFAULT_MAX_TOKENS = 32_000


class InvalidRequest(ValueError):
    pass


def copy_cache_control(source, target):
    if 'cache_control' not in source:
        return
    marker = source['cache_control']
    if marker not in ({'type': 'ephemeral'}, {'type': 'ephemeral', 'ttl': '5m'}):
        raise InvalidRequest('cache_control must be ephemeral with the default or 5m TTL.')
    target['cache_control'] = marker


def continuation_block(block):
    if isinstance(block, dict):
        if (block.get('type') == 'thinking' and isinstance(block.get('thinking'), str)
                and isinstance(block.get('signature'), str) and block['signature']):
            return block
        if (block.get('type') == 'redacted_thinking' and
                isinstance(block.get('data'), str) and block['data']):
            return block
    raise ValueError('thinking_blocks requires signed thinking or redacted_thinking blocks.')


def content_blocks(content):
    if content is None:
        return []
    if isinstance(content, str):
        return [{'type': 'text', 'text': content}] if content else []
    if not isinstance(content, list):
        raise InvalidRequest('Message content must be a string or an array.')
    blocks = []
    for part in content:
        if not isinstance(part, dict):
            raise InvalidRequest('Content parts must be objects.')
        if part.get('type') == 'text' and isinstance(part.get('text'), str):
            blocks.append({'type': 'text', 'text': part['text']})
        elif part.get('type') == 'image_url':
            image = part.get('image_url')
            if not isinstance(image, dict) or not isinstance(image.get('url'), str):
                raise InvalidRequest('image_url requires an object containing a URL string.')
            url = image['url']
            if url.startswith('data:image/') and ';base64,' in url:
                meta, data = url.split(';base64,', 1)
                source = {'type': 'base64', 'media_type': meta[5:], 'data': data}
            elif url.startswith('https://'):
                source = {'type': 'url', 'url': url}
            else:
                raise InvalidRequest('Images require an HTTPS URL or a base64 data URL.')
            blocks.append({'type': 'image', 'source': source})
        else:
            raise InvalidRequest('Unsupported message content type.')
        copy_cache_control(part, blocks[-1])
    return blocks


def _encoded(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':')).encode('ascii')


def _without_marker(block):
    result = {key: value for key, value in block.items() if key != 'cache_control'}
    if result.get('type') == 'tool_result' and isinstance(result.get('content'), list):
        result['content'] = [_without_marker(child) for child in result['content']]
    return result


def restore_history(cache, scope, payload, metrics):
    prefix = hashlib.sha256(_encoded([scope, payload['model'], payload.get('thinking'),
                                     [_without_marker(block) for block in payload.get('system', ())],
                                     [_without_marker(tool) for tool in payload.get('tools', ())]]))
    pending = []
    try:
        with cache.batch() as (conn, now):
            for message in payload['messages']:
                blocks = message['content']
                signed = [block for block in blocks if block['type'] in ('thinking', 'redacted_thinking')]
                visible = [_without_marker(block) for block in blocks if block['type'] not in ('thinking', 'redacted_thinking')]
                prefix.update(_encoded([message['role'], visible]))
                if message['role'] != 'assistant' or not visible:
                    continue
                if signed and (blocks[:len(signed)] != signed or any(set(block) not in (
                        {'type', 'thinking', 'signature'}, {'type', 'data'}) for block in signed)):
                    continue
                restored = cache.exchange(conn, now, prefix.digest(), signed)
                if restored:
                    pending.append((message, [continuation_block(block) for block in restored]))
    except (OSError, sqlite3.Error, ValueError, TypeError):
        if metrics is not None:
            metrics['thinking_cache_unavailable'] = True
        return
    for message, signed in pending:
        message['content'] = signed + message['content']
    if pending and metrics is not None:
        metrics['thinking_cache_restored_count'] = sum(len(signed) for _, signed in pending)
    return prefix


def remember_reply(cache, prefix, message, metrics):
    if prefix is None or not message.get('thinking_blocks'):
        return
    try:
        signed = []
        for block in message['thinking_blocks']:
            fields = ('type', 'thinking', 'signature') if block['type'] == 'thinking' else ('type', 'data')
            signed.append(continuation_block({key: block[key] for key in fields}))
        visible = content_blocks(message.get('content'))
        for call in message.get('tool_calls', ()):
            visible.append({'type': 'tool_use', 'id': call['id'], 'name': call['function']['name'],
                            'input': json.loads(call['function']['arguments'])})
        if visible:
            key = prefix.copy()
            key.update(_encoded(['assistant', visible]))
            with cache.batch() as batch:
                cache.exchange(*batch, key.digest(), signed)
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError):
        metrics['thinking_cache_unavailable'] = True


class StreamContinuation:
    """Collect only a bounded, complete reply for clients that omit signed blocks."""

    def __init__(self):
        self.parts, self.closed, self.size = {}, set(), 0

    def observe(self, event):
        kind = event.get('type')
        if self.parts is None or kind not in ('content_block_start', 'content_block_delta', 'content_block_stop'):
            return
        try:
            index = event['index']
            self.size += len(_encoded(event))
            if self.size > MAX_SSE_EVENT_BYTES or type(index) is not int or index < 0 or index in self.closed:
                raise ValueError()
            if kind == 'content_block_start':
                if index in self.parts:
                    raise ValueError()
                self.parts[index] = (dict(event['content_block']), {})
            elif kind == 'content_block_delta':
                delta = event['delta']
                field = {'thinking_delta': 'thinking', 'signature_delta': 'signature',
                         'text_delta': 'text', 'input_json_delta': 'partial_json'}[delta['type']]
                self.parts[index][1].setdefault(field, []).append(delta[field])
            elif index in self.parts:
                self.closed.add(index)
            else:
                raise ValueError()
        except (ValueError, KeyError, TypeError):
            self.parts = None

    def message(self, model):
        if not self.parts or len(self.parts) != len(self.closed):
            return {}
        content = []
        try:
            for index in sorted(self.parts):
                block, fragments = self.parts[index]
                for field, chunks in fragments.items():
                    if field == 'partial_json':
                        block['input'] = json.loads(''.join(chunks))
                    else:
                        block[field] = block.get(field, '') + ''.join(chunks)
                content.append(block)
            return completion({'content': content}, model)['choices'][0]['message']
        except (ValueError, KeyError, TypeError):
            return {}


def to_anthropic(request, catalog, default_effort='xhigh', thinking_cache=None, metrics=None, *, cache_scope=None):
    if not isinstance(request, dict):
        raise InvalidRequest('The JSON body must be an object.')
    model = request.get('model') or 'claude-opus-5'
    models = {m['model_id']: m for m in catalog}
    if not isinstance(model, str) or model not in models:
        raise InvalidRequest('Unknown model. Use GET /v1/models for the available models.')
    if request.get('n', 1) != 1:
        raise InvalidRequest('Only n=1 is supported.')
    for key in ('logprobs', 'top_logprobs', 'logit_bias', 'seed', 'audio', 'modalities',
                'prediction', 'functions', 'function_call', 'frequency_penalty', 'presence_penalty'):
        if request.get(key) is not None:
            raise InvalidRequest(f'{key} is not supported by this gateway.')
    if not isinstance(request.get('stream', False), bool):
        raise InvalidRequest('stream must be a boolean.')
    source_messages = request.get('messages')
    if not isinstance(source_messages, list) or not source_messages:
        raise InvalidRequest('messages must be a nonempty array.')
    messages, system = [], []
    for message in source_messages:
        if not isinstance(message, dict):
            raise InvalidRequest('Each message must be an object.')
        role = message.get('role')
        history = message.get('thinking_blocks')
        if history is not None and (role != 'assistant' or not isinstance(history, list)):
            raise InvalidRequest('thinking_blocks must be an array on an assistant message.')
        if role in ('system', 'developer'):
            blocks = content_blocks(message.get('content'))
            if any(b['type'] != 'text' for b in blocks):
                raise InvalidRequest('System and developer messages must contain text only.')
            system.extend(blocks)
            continue
        if role == 'tool':
            if not isinstance(message.get('tool_call_id'), str) or not message['tool_call_id']:
                raise InvalidRequest('Tool results require tool_call_id.')
            blocks = [{'type': 'tool_result', 'tool_use_id': message['tool_call_id'],
                       'content': content_blocks(message.get('content'))}]
            copy_cache_control(message, blocks[0])
            role = 'user'
        elif role in ('user', 'assistant'):
            blocks = content_blocks(message.get('content'))
            if history:
                try:
                    blocks = [continuation_block(block) for block in history] + blocks
                except ValueError as exc:
                    raise InvalidRequest(str(exc)) from None
            calls = message.get('tool_calls') or []
            if not isinstance(calls, list) or (calls and role != 'assistant'):
                raise InvalidRequest('tool_calls are only valid in assistant messages.')
            for call in calls:
                try:
                    function = call['function']
                    arguments = json.loads(function['arguments'])
                    if call.get('type') != 'function' or not isinstance(arguments, dict):
                        raise ValueError()
                    blocks.append({'type': 'tool_use', 'id': call['id'],
                                   'name': function['name'], 'input': arguments})
                except (KeyError, TypeError, ValueError):
                    raise InvalidRequest('Tool calls require an id, function name, and JSON object arguments.') from None
        else:
            raise InvalidRequest('Unsupported message role.')
        if not blocks:
            raise InvalidRequest('Messages must contain content or tool calls.')
        if messages and messages[-1]['role'] == role:
            messages[-1]['content'].extend(blocks)
        else:
            messages.append({'role': role, 'content': blocks})
    if not messages or messages[0]['role'] != 'user':
        raise InvalidRequest('The first non-system message must have role user.')
    max_tokens = request.get('max_completion_tokens', request.get('max_tokens', DEFAULT_MAX_TOKENS))
    if isinstance(max_tokens, bool) or not isinstance(max_tokens, int) or max_tokens < 1:
        raise InvalidRequest('max_tokens must be a positive integer.')
    result = {'model': model, 'max_tokens': max_tokens, 'messages': messages,
              'stream': request.get('stream', False)}
    if system:
        result['system'] = system
    if request.get('tools') is not None:
        if not isinstance(request['tools'], list):
            raise InvalidRequest('tools must be an array.')
        tools = []
        for tool in request['tools']:
            try:
                function = tool['function']
                if tool['type'] != 'function' or not isinstance(function['name'], str):
                    raise ValueError()
                tools.append({'name': function['name'], 'description': function.get('description', ''),
                              'input_schema': function.get('parameters', {'type': 'object', 'properties': {}})})
            except (KeyError, TypeError, ValueError):
                raise InvalidRequest('Only function tools are supported.') from None
            copy_cache_control(tool, tools[-1])
        if tools:
            result['tools'] = tools
    choice = request.get('tool_choice')
    if choice is not None:
        if isinstance(choice, str) and choice in ('auto', 'none', 'required'):
            result['tool_choice'] = {'type': {'required': 'any'}.get(choice, choice)}
        elif isinstance(choice, dict) and choice.get('type') == 'function':
            function = choice.get('function')
            name = function.get('name') if isinstance(function, dict) else None
            if not isinstance(name, str) or not name:
                raise InvalidRequest('A forced tool choice requires a function name.')
            result['tool_choice'] = {'type': 'tool', 'name': name}
        else:
            raise InvalidRequest('Unsupported tool_choice.')
    if request.get('parallel_tool_calls') is not None:
        if not isinstance(request['parallel_tool_calls'], bool):
            raise InvalidRequest('parallel_tool_calls must be boolean.')
        result.setdefault('tool_choice', {'type': 'auto'})['disable_parallel_tool_use'] = not request['parallel_tool_calls']
    if 'tool_choice' in result and not result.get('tools'):
        if result['tool_choice']['type'] not in ('none', 'auto'):
            raise InvalidRequest('tool_choice requires tools.')
        result.pop('tool_choice')
    supported = json.loads(models[model].get('supported_reasoning_efforts') or '[]')
    default = default_effort if default_effort in supported else ('high' if 'high' in supported else 'none')
    forced_tool = result.get('tool_choice', {}).get('type') in ('any', 'tool')
    if forced_tool or 'temperature' in request or 'top_p' in request:
        default = 'none'
    effort = request.get('reasoning_effort', default)
    if effort is None:
        effort = default
    if effort != 'none':
        if not isinstance(effort, str) or effort not in supported:
            raise InvalidRequest('Unsupported reasoning_effort for this model.')
        if forced_tool or 'temperature' in request or 'top_p' in request:
            raise InvalidRequest('Explicit reasoning cannot be combined with forced tools or sampling controls.')
        result['thinking'] = {'type': 'adaptive'}
        result['output_config'] = {'effort': effort}
    for key in ('temperature', 'top_p'):
        if key in request:
            result[key] = request[key]
    if request.get('stop') is not None:
        stops = request['stop']
        if isinstance(stops, str):
            stops = [stops]
        if not isinstance(stops, list) or any(not isinstance(s, str) for s in stops):
            raise InvalidRequest('stop must be a string or array of strings.')
        result['stop_sequences'] = stops
    response_format = request.get('response_format')
    if response_format and response_format != {'type': 'text'}:
        if not isinstance(response_format, dict) or response_format.get('type') != 'json_schema':
            raise InvalidRequest('Structured output requires response_format.type=json_schema.')
        definition = response_format.get('json_schema')
        schema = definition.get('schema') if isinstance(definition, dict) else None
        if not isinstance(schema, dict):
            raise InvalidRequest('A JSON schema is required.')
        result.setdefault('output_config', {})['format'] = {'type': 'json_schema', 'schema': schema}
    options = request.get('stream_options') or {}
    if not isinstance(options, dict):
        raise InvalidRequest('stream_options must be an object.')
    if 'include_usage' in options and not isinstance(options['include_usage'], bool):
        raise InvalidRequest('stream_options.include_usage must be boolean.')
    if thinking_cache is not None and thinking_cache.ttl != 0 and cache_scope:
        restore_history(thinking_cache, cache_scope, result, metrics)
    return result


def finish_reason(reason):
    return {'tool_use': 'tool_calls', 'max_tokens': 'length', 'refusal': 'content_filter'}.get(reason, 'stop')


def usage(data):
    prompt = sum(data.get(k, 0) or 0 for k in ('input_tokens', 'cache_read_input_tokens', 'cache_creation_input_tokens'))
    completion = data.get('output_tokens', 0) or 0
    return {'prompt_tokens': prompt, 'completion_tokens': completion, 'total_tokens': prompt + completion,
            'prompt_tokens_details': {'cached_tokens': data.get('cache_read_input_tokens', 0) or 0}}


def completion(response, model):
    text, reasoning, calls, continuation = [], [], [], []
    for block in response.get('content', []):
        if block['type'] == 'text':
            text.append(block.get('text', ''))
        elif block['type'] == 'thinking':
            reasoning.append(block.get('thinking', ''))
            if block.get('signature'):
                continuation.append(continuation_block(block))
        elif block['type'] == 'redacted_thinking':
            continuation.append(continuation_block(block))
        elif block['type'] == 'tool_use':
            calls.append({'id': block['id'], 'type': 'function', 'function': {
                'name': block['name'], 'arguments': json.dumps(block.get('input', {}), ensure_ascii=False)}})
    message = {'role': 'assistant', 'content': ''.join(text) or (None if calls else '')}
    if reasoning:
        message['reasoning_content'] = ''.join(reasoning)
    if continuation:
        message['thinking_blocks'] = continuation
    if calls:
        message['tool_calls'] = calls
    return {'id': 'chatcmpl-' + response.get('id', uuid.uuid4().hex), 'object': 'chat.completion',
            'created': int(time.time()), 'model': response.get('model', model),
            'choices': [{'index': 0, 'message': message, 'finish_reason': finish_reason(response.get('stop_reason'))}],
            'usage': usage(response.get('usage', {}))}


def iter_sse_batches(response):
    """Each iterator consumes only bytes already returned by one upstream read."""
    line = bytearray()
    data = []
    event_bytes = 0
    skip_lf = False

    def parse(block):
        nonlocal event_bytes, skip_lf
        if skip_lf and block.startswith(b'\n'):
            block = block[1:]
        skip_lf = block.endswith(b'\r')
        parts = block.replace(b'\r\n', b'\n').replace(b'\r', b'\n').split(b'\n')
        for index, part in enumerate(parts):
            line.extend(part)
            if len(line) > MAX_SSE_EVENT_BYTES:
                raise RuntimeError('Upstream SSE event exceeded the size limit.')
            if index == len(parts) - 1:
                break
            if line.startswith(b'data:'):
                event_bytes += len(line) + 1
                if event_bytes > MAX_SSE_EVENT_BYTES:
                    raise RuntimeError('Upstream SSE event exceeded the size limit.')
                data.append(line[5:].lstrip(b' '))
            elif not line and data:
                event = json.loads(b'\n'.join(data).decode('utf-8'))
                data.clear()
                event_bytes = 0
                yield event
            line.clear()

    while block := response.read1(16 * 1024):
        yield parse(block)
    if line or data:
        yield parse(b'\n\n')


def iter_sse(response):
    for batch in iter_sse_batches(response):
        yield from batch


class StreamAdapter:
    def __init__(self, model, include_usage=False):
        self.model, self.include_usage = model, include_usage
        self.id, self.created = 'chatcmpl-' + uuid.uuid4().hex, int(time.time())
        self.tools, self.token_usage, self.finished = {}, {}, False
        self.signatures = {}
        self.signature_bytes = 0

    def _append_signature(self, index, fragment):
        if type(index) is not int or index < 0 or not isinstance(fragment, str):
            raise ValueError('Invalid upstream signature delta.')
        if fragment:
            data = fragment.encode('utf-8')
            self.signature_bytes += len(data)
            if self.signature_bytes > MAX_SSE_EVENT_BYTES:
                raise ValueError('Upstream continuation exceeded the size limit.')
            self.signatures.setdefault(index, bytearray()).extend(data)

    def chunk(self, delta, reason=None, choices=True):
        return {'id': self.id, 'object': 'chat.completion.chunk', 'created': self.created,
                'model': self.model, 'choices': [{'index': 0, 'delta': delta, 'finish_reason': reason}] if choices else []}

    def feed(self, event):
        kind = event.get('type')
        if kind == 'message_start':
            message = event['message']
            self.id = 'chatcmpl-' + message['id']
            self.model = message.get('model', self.model)
            self.token_usage.update(message.get('usage', {}))
            return [self.chunk({'role': 'assistant', 'content': ''})]
        if kind == 'content_block_start':
            block = event['content_block']
            if block['type'] == 'redacted_thinking':
                return [self.chunk({'thinking_blocks': [continuation_block(block)]})]
            if block['type'] == 'thinking':
                if block.get('signature'):
                    self._append_signature(event['index'], block['signature'])
                if block.get('thinking'):
                    return [self.chunk({'reasoning_content': block['thinking']})]
            if block['type'] == 'tool_use':
                index = len(self.tools)
                self.tools[event['index']] = index
                return [self.chunk({'tool_calls': [{'index': index, 'id': block['id'], 'type': 'function',
                    'function': {'name': block['name'], 'arguments': ''}}]})]
            if block['type'] == 'text' and block.get('text'):
                return [self.chunk({'content': block['text']})]
        if kind == 'content_block_delta':
            delta = event['delta']
            if delta['type'] == 'text_delta':
                return [self.chunk({'content': delta['text']})]
            if delta['type'] == 'thinking_delta':
                return [self.chunk({'reasoning_content': delta['thinking']})]
            if delta['type'] == 'signature_delta':
                self._append_signature(event['index'], delta['signature'])
            if delta['type'] == 'input_json_delta':
                return [self.chunk({'tool_calls': [{'index': self.tools[event['index']],
                    'function': {'arguments': delta['partial_json']}}]})]
        if kind == 'content_block_stop':
            signature = self.signatures.pop(event['index'], None)
            if signature:
                self.signature_bytes -= len(signature)
                # LiteLLM folds preceding summary deltas into this closing metadata-only part.
                return [self.chunk({'thinking_blocks': [{'type': 'thinking', 'thinking': '',
                                                         'signature': signature.decode('utf-8')}]})]
        if kind == 'message_delta':
            self.token_usage.update(event.get('usage', {}))
            reason = event.get('delta', {}).get('stop_reason')
            if reason:
                return [self.chunk({}, finish_reason(reason))]
        if kind == 'message_stop':
            if self.signatures:
                raise ValueError('Upstream stream ended inside a signed thinking block.')
            self.finished = True
            if self.include_usage:
                chunk = self.chunk({}, choices=False)
                chunk['usage'] = usage(self.token_usage)
                return [chunk]
        return []
