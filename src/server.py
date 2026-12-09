"""Loopback-only gateway to the Copilot Code model gateway (standalone sign-in or Copilot desktop)."""
import argparse
import base64
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import re
import select
import socket
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from datetime import datetime, timezone
from time import perf_counter
from urllib.parse import urlsplit, parse_qs

from adapter import (InvalidRequest, StreamAdapter, StreamContinuation, completion, iter_sse_batches,
                     remember_reply, restore_history, to_anthropic)
from continuation_cache import ThinkingCache
from app_config import load_config, set_upstream_proxy, upstream_connection
from usage_store import UsageStore, UsageObserver, sanitize_error_text
from model_selection import resolve_model, replace_model, default_auto_model, public_model_rows, litellm_catalog
from diagnostics import (DEFAULT_OPTIONS, EventLog, exception_fields, load_options, public_options, resources,
                         PACKAGE_VERSION, rate_limit_response, rate_limit_wait_seconds, request_metadata,
                         upstream_error_metadata)
from parent_lifetime import watch_parent
from authorization import AuthorizationMonitor, credential_timing, rejection_category, account_selection
from native_compat import (adapt_context_management, adapt_thinking_display, adapt_cache_ttl, adapt_tool_search_beta,
                           adapt_fallback_credit_beta, adapt_prompt_too_large)
from desktop_models import desktop_catalog, desktop_message_path
from token_refresh import TokenRefresher, claims
from paths import ROOT, SRC, private_install_dir

# One million tokens can exceed 4 MiB, particularly in JSON-escaped text.
MAX_BODY = 32 * 1024 * 1024


class ProxyHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 128

    def __init__(self, address, handler, options, event_log):
        self.options, self.event_log = public_options(options), event_log
        self.stats_lock = threading.Lock()
        self.stats = dict.fromkeys(('active_requests', 'active_connections', 'completed_requests'), 0)
        self.started, self.next_sample = time.monotonic(), 0
        self.upstream_timeout = options['upstream_timeout']
        self.client_timeout = options['client_timeout']
        cache_ttl = options.get('thinking_cache_ttl_seconds', DEFAULT_OPTIONS['thinking_cache_ttl_seconds'])
        cache_path = private_install_dir('continuations') / 'cache.sqlite3' if cache_ttl == -1 else None
        self.thinking_cache = ThinkingCache(ttl=cache_ttl, path=cache_path) if cache_ttl else None
        super().__init__(address, handler)

    def server_close(self):
        super().server_close()
        if self.thinking_cache is not None:
            self.thinking_cache.close()

    def count(self, name, amount=1):
        with self.stats_lock:
            self.stats[name] += amount

    def snapshot(self):
        with self.stats_lock:
            result = dict(self.stats)
        monitor = getattr(self, 'authorization_monitor', None)
        refresher = getattr(self, 'token_refresher', None)
        return {**result, **self.options, **resources(), **(monitor.snapshot() if monitor else {}),
                **(refresher.snapshot() if refresher else {'token_refresh_enabled': False}),
                'uptime_seconds': round(time.monotonic()-self.started),
                'local_throttling': False,
                'logging_healthy': self.event_log.healthy,
                'usage_recording_healthy': not getattr(self, 'usage_write_failed', False)}

    def process_request(self, request, address):
        self.count('active_connections')
        try:
            super().process_request(request, address)
        except BaseException:
            self.count('active_connections', -1)
            raise

    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            self.count('active_connections', -1)

    def handle_error(self, request, address):
        # Base server prints exception messages; those may contain upstream/request data.
        self.event_log.event('handler_error', **exception_fields(sys.exception()))

    def service_actions(self):
        if time.monotonic() >= self.next_sample:
            # Initial interactive setup may finish after the worker has started.
            # Discover its atomic profile publication without restarting active chats.
            if getattr(self, 'discover_token_profile', False) and not getattr(self, 'token_refresher', None):
                try:
                    refresher = TokenRefresher.from_profile(self.event_log)
                    if refresher:
                        self.token_refresher = refresher
                        refresher.start()
                except Exception as exc:
                    self.event_log.event('token_refresh_failed', reason='invalid_refresh_configuration',
                                         **exception_fields(exc))
            self.event_log.event('resource_sample', **self.snapshot())
            self.next_sample = time.monotonic() + 30


def error_body(message, code='invalid_request', kind='invalid_request_error'):
    return {'error': {'message': message, 'type': kind, 'param': None, 'code': code}}


def sse_frame(payload):
    return ('data: ' + json.dumps(payload, ensure_ascii=False) + '\n\n').encode('utf-8')


def token_expired(headers):
    return credential_timing(headers)['credential_timing'] == 'expired'


def conversation_id(request):
    """Keep Claude Code tool turns in one gateway conversation when it supplies a session ID."""
    metadata = request.get('metadata') if isinstance(request, dict) else None
    user_id = metadata.get('user_id') if isinstance(metadata, dict) else None
    if isinstance(user_id, str):
        try:
            parsed = json.loads(user_id)
            candidate = parsed.get('session_id') if isinstance(parsed, dict) else None
        except ValueError:
            match = re.search(r'(?:^|_)session_([0-9a-fA-F-]{36})(?:_|$)', user_id)
            candidate = match[1] if match else None
        try:
            value = uuid.UUID(candidate)
            if value.version == 4:
                return str(value)
        except (ValueError, TypeError, AttributeError):
            pass
    return str(uuid.uuid4())


_LOCAL_TOOL_ID = re.compile(r'([A-Za-z0-9_-]{1,35})__cdp1_([A-Za-z0-9_-]{22})')


def _session_uuid(value):
    if not isinstance(value, str) or len(value) != 36:
        return None
    try:
        parsed = uuid.UUID(value)
    except ValueError:
        return None
    return parsed.hex if parsed.version in (4, 7) and str(parsed) == value.lower() else None


def session_route(path):
    if path.startswith('/sessions/'):
        url = urlsplit(path)
        match = re.fullmatch(r'/sessions/([^/]+)(/v1/(?:chat/completions|models|model/info)|/model_group/info)', url.path)
        if match and _session_uuid(match[1]):
            return url._replace(path=match[2]).geturl(), match[1]
    return path, None


def continuation_session(request, incoming, url_session=None):
    metadata = request.get('metadata') if isinstance(request, dict) else None
    explicit = incoming.get_all('X-Proxy-Session-Id', [])
    bridge_headers = incoming.get_all('X-LiteLLM-Session-Id', [])
    if len(explicit) > 1 or len(bridge_headers) > 1:
        return None, None
    automatic = explicit == ['auto']
    if automatic:
        explicit = []
    if url_session is not None:
        explicit.append(url_session)
    if isinstance(metadata, dict) and 'session_id' in metadata:
        explicit.append(metadata['session_id'])
    bridge = bridge_headers[0] if bridge_headers else ''
    automatic = automatic or re.fullmatch(r'vscode-chat-[0-9a-f]{12}', bridge) is not None
    if bridge and not bridge.startswith(('vscode-chat-', 'vscode-window-', 'vscode-folder-')):
        explicit.append(bridge)

    markers = set()
    tagged_assistant = False
    messages = request.get('messages') if isinstance(request, dict) else None
    if automatic and isinstance(messages, list):
        for message in messages:
            if not isinstance(message, dict):
                continue
            if message.get('role') == 'assistant' and isinstance(message.get('tool_calls'), list):
                fields = ((call, 'id') for call in message['tool_calls'] if isinstance(call, dict))
            elif message.get('role') == 'tool':
                fields = ((message, 'tool_call_id'),)
            else:
                continue
            for item, field in fields:
                value = item.get(field)
                match = _LOCAL_TOOL_ID.fullmatch(value) if isinstance(value, str) else None
                if match:
                    item[field] = match[1]
                    markers.add(match[2])
                    tagged_assistant |= field == 'id'
    if len(markers) > 1 or (markers and not tagged_assistant):
        return None, None
    if explicit:
        identifiers = {_session_uuid(value) for value in explicit}
        if len(identifiers) == 1 and None not in identifiers:
            return 'client:' + identifiers.pop(), None
        return None, None
    if not automatic:
        return None, None
    if markers:
        tag = markers.pop()
        return 'bridge:' + tag, tag
    return None, base64.urlsafe_b64encode(uuid.uuid4().bytes).rstrip(b'=').decode('ascii')


def tag_tool_calls(calls, tag):
    if tag:
        for call in calls:
            value = call.get('id')
            if isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9_-]{1,35}', value):
                call['id'] = value + '__cdp1_' + tag


def continuation_scope(session, base, headers, refresher):
    if not session:
        return None
    account = claims(headers.get('Authorization', '').removeprefix('Bearer '))
    tenant, owner = account.get('tid'), account.get('oid')
    if not account and getattr(refresher, 'standalone', False):
        tenant, owner = refresher.settings.get('tenant_id'), refresher.settings.get('object_id')
    if all(isinstance(part, str) and 0 < len(part) <= 128 for part in (tenant, owner)):
        return (base, tenant.casefold(), owner.casefold(), session)
    return None


def redact_secret(text, headers=None, limit=500):
    if not isinstance(text, str):
        return ''
    secret = (headers or {}).get('Authorization', '')
    if secret:
        text = text.replace(secret, '[redacted]').replace(secret.removeprefix('Bearer '), '[redacted]')
    return sanitize_error_text(text, limit)


def extract_upstream_error_detail(raw, headers=None, response=None):
    detail = {'error_code': '', 'error_type': '', 'error_message': '', 'retry_after': '', 'upstream_request_id': ''}
    try:
        data = json.loads(raw)
        error = data.get('error') if isinstance(data, dict) else None
        if isinstance(error, dict):
            detail['error_code'] = redact_secret(error.get('code', ''), headers, 120)
            detail['error_type'] = redact_secret(error.get('type', ''), headers, 120)
            detail['error_message'] = redact_secret(error.get('message', ''), headers, 500)
    except (ValueError, TypeError, AttributeError):
        pass
    if response is not None:
        detail['retry_after'] = redact_secret(response.getheader('Retry-After', '') or '', headers, 64)
        req_id = (response.getheader('Request-Id') or response.getheader('x-request-id')
                  or response.getheader('x-ms-request-id') or '')
        detail['upstream_request_id'] = redact_secret(req_id, headers, 120)
    return detail


def upstream_error(status, raw, headers, authenticate=''):
    if status == 401:
        result = error_body('Copilot rejected the current credential (401). Run "Sign In.cmd" in the proxy shortcuts folder (or refresh Copilot Code sign-in), '
                          'then retry. Claude Code /login does not renew this credential.',
                          'copilot_authentication_rejected', 'authentication_error')
        result['error']['upstream_error_category'] = rejection_category(raw, authenticate)
        return result
    if status == 403:
        category = rejection_category(raw, authenticate)
        result = error_body('Copilot denied this request (403); this alone does not prove authorization expired. '
                          f'Upstream category: {category}. Run Check Authorization.cmd in this proxy folder. '
                          'Claude Code /login does not renew Copilot authorization.',
                          'copilot_access_denied', 'permission_error')
        result['error']['upstream_error_category'] = category
        return result
    if status == 429:
        return error_body('Copilot returned a usage or rate limit. Retry later.', 'upstream_rate_limit', 'rate_limit_error')
    message = f'Copilot upstream returned HTTP {status}.'
    try:
        detail = json.loads(raw).get('error', {}).get('message')
        if isinstance(detail, str):
            message = detail[:2000]
    except (ValueError, AttributeError):
        pass
    secret = headers.get('Authorization', '')
    if secret:
        message = message.replace(secret, '[redacted]').replace(secret.removeprefix('Bearer '), '[redacted]')
    message = re.sub(r'eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+', '[redacted]', message)
    return error_body(message, 'upstream_error', 'api_error' if status >= 500 else 'invalid_request_error')


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    server_version = 'CopilotLocalProxy/1.0'
    sys_version = ''

    def setup(self):
        super().setup()
        self.connection.settimeout(getattr(self.server, 'client_timeout', 60))
        self.stream_started = False

    def diagnostic(self, event, **fields):
        log = getattr(self.server, 'event_log', None)
        if log:
            log.event(event, request_id=getattr(self, 'request_id', ''),
                      stage=getattr(self, 'request_stage', 'local'), **fields)

    def count(self, name, amount=1):
        if hasattr(self.server, 'count'):
            self.server.count(name, amount)

    def log_message(self, *_args):
        # No prompt, response, URL query, token, or header logging.
        pass

    def record_error_detail(self, code='', error_type='', message='', retry_after='', upstream_request_id='', overwrite=False):
        for attr, value in (
            ('error_code', code),
            ('error_type', error_type),
            ('error_message', message),
            ('retry_after', retry_after),
            ('upstream_request_id', upstream_request_id),
        ):
            if value and (overwrite or not getattr(self, attr, '')):
                setattr(self, attr, value)

    def send_json(self, status, payload, extra_headers=None):
        if status >= 400 and isinstance(payload, dict):
            error = payload.get('error')
            if isinstance(error, dict):
                self.record_error_detail(
                    code=error.get('code') or error.get('upstream_error_category') or '',
                    error_type=error.get('type', ''),
                    message=error.get('message', ''),
                )
        raw = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        self.request_stage = 'client_write'
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(raw)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Connection', 'close')
        if hasattr(self, 'request_id'):
            self.send_header('X-Proxy-Request-Id', self.request_id)
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.close_connection = True
        self.wfile.write(raw)

    def send_response(self, code, message=None):
        self.response_status = code
        self.request_stage = 'client_write'
        super().send_response(code, message)

    def send_asset(self, name, content_type):
        raw = (SRC / 'web' / name).read_bytes()
        self.send_response(200)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(raw)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Content-Security-Policy', "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'")
        self.send_header('Connection', 'close')
        self.end_headers()
        self.close_connection = True
        self.wfile.write(raw)

    def guard(self):
        allowed = {f'127.0.0.1:{self.server.server_port}', f'localhost:{self.server.server_port}'}
        if self.headers.get('Host', '').lower() not in allowed or self.headers.get('Origin'):
            self.send_json(403, error_body('Only local API clients are allowed.', 'local_clients_only'))
            return False
        return True

    def get_config(self, refresh=False):
        try:
            refresher = getattr(self.server, 'token_refresher', None)
            return refresher.get_config(refresh=refresh) if refresher else load_config()
        except Exception as exc:
            self.failure_code = 'copilot_unavailable'
            self.diagnostic('config_error', **exception_fields(exc))
            self.send_json(503, error_body('Copilot upstream authorization is unavailable. Run "Sign In.cmd" in shortcuts '
                                          '(or sign in to Copilot Code) under this Windows account and retry.',
                                          'copilot_unavailable', 'api_error'))
            return None

    def do_GET(self):
        if not self.guard():
            return
        self.path, _ = session_route(self.path)
        path = urlsplit(self.path).path
        if path == '/livez':
            # Watchdog liveness is independent of account, upstream and usage database health.
            self.send_json(200, {'status': 'alive', 'service': 'copilot-desktop-proxy',
                                'pid': os.getpid(), 'supervisor_pid': getattr(self.server, 'supervisor_pid', 0)})
            return
        if path == '/diagnostics':
            self.send_json(200, {'service': 'copilot-desktop-proxy', 'pid': os.getpid(), 'version': PACKAGE_VERSION,
                                'supervisor_pid': getattr(self.server, 'supervisor_pid', 0),
                                **(self.server.snapshot() if hasattr(self.server, 'snapshot') else {})})
            return
        if path == '/authorization':
            # Explicit read-only troubleshooting; regular liveness/diagnostics stay independent of accounts.
            refresher = getattr(self.server, 'token_refresher', None)
            summary = ({'database_selection': 'not_used'} if getattr(refresher, 'standalone', False)
                       else account_selection(ROOT))
            try:
                _, headers, _ = refresher.get_config(refresh=False) if refresher else load_config()
                summary.update(credential_readable=True, **credential_timing(headers))
                if refresher:
                    summary.update(refresher.snapshot())
            except Exception as exc:
                summary.update(credential_readable=False, **exception_fields(exc))
            self.send_json(200, {'service': 'copilot-desktop-proxy', 'pid': os.getpid(),
                                'version': PACKAGE_VERSION, **summary})
            return
        assets = {'/': ('index.html', 'text/html; charset=utf-8'),
                  '/usage-viewer': ('index.html', 'text/html; charset=utf-8'),
                  '/dashboard.css': ('dashboard.css', 'text/css; charset=utf-8'),
                  '/dashboard.js': ('dashboard.js', 'text/javascript; charset=utf-8')}
        if path in assets:
            self.send_asset(*assets[path])
            return
        if path == '/usage':
            query = parse_qs(urlsplit(self.path).query)
            try:
                period = query.get('period', ['month'])[0]
                if period not in ('day', 'week', 'month'):
                    raise ValueError()
                outcome = query.get('outcome', [''])[0]
                if outcome not in ('', 'all', 'error'):
                    raise ValueError()
                page = int(query.get('page', ['1'])[0])
                offset = int(query.get('offset', ['0'])[0])
                if not -840 <= offset <= 840:
                    raise ValueError()
                report = self.server.usage_store.report(
                    period, query.get('model', [''])[0], page, offset, outcome=outcome)
                report['recording_healthy'] = not getattr(self.server, 'usage_write_failed', False)
                self.send_json(200, report)
            except ValueError:
                self.send_json(400, error_body('Invalid report period, page or timezone offset.'))
            except Exception:
                self.send_json(503, error_body('Local usage statistics are unavailable.', 'usage_unavailable'))
            return
        if path not in ('/health', '/v1/models', '/desktop/v1/models', '/v1/model/info', '/model_group/info'):
            self.send_json(404, error_body('Use /v1/models or /v1/chat/completions.', 'not_found'))
            return
        config = self.get_config()
        if not config:
            return
        _, headers, models = config
        if path == '/desktop/v1/models':
            self.send_json(200, desktop_catalog(models))
            return
        if path in ('/v1/model/info', '/model_group/info'):
            try:
                result = litellm_catalog(models, groups=path == '/model_group/info')
            except ValueError:
                self.send_json(503, error_body('Model catalog contains invalid reasoning metadata.',
                                               'invalid_model_catalog', 'api_error'))
                return
            self.send_json(200, result)
            return
        if path == '/health':
            expired = token_expired(headers)
            self.send_json(503 if expired else 200, {'status': 'authorization_expired' if expired else 'ready',
                'service': 'copilot-desktop-proxy', 'default_model': resolve_model('copilot-auto', models),
                'default_alias': default_auto_model(models),
                'default_reasoning_effort': self.server.default_effort, 'scope': 'loopback',
                'upstream_access_verified': False, **credential_timing(headers)})
        else:
            self.send_json(200, {'object': 'list', 'has_more': False, 'data': public_model_rows(models)})

    def do_POST(self):
        # All forwarding, compatibility, accounting and isolation below stays
        # shared with the native API. The Desktop prefix never reaches Loki.
        self.path, self.url_session = session_route(self.path)
        self.path = desktop_message_path(self.path)
        self.request_id = uuid.uuid4().hex
        self.request_stage, self.failure_code = 'validation', None
        self.body_bytes, self.upstream_status = 0, 0
        self.usage_observer = UsageObserver()
        self.response_status = 500
        self.usage_model, self.usage_streaming = 'unknown', False
        self.usage_outcome = None
        self.error_code, self.error_type, self.error_message = '', '', ''
        self.retry_after, self.upstream_request_id = '', ''
        self.authorization_timing = {}
        self.request_metrics = {}
        self.request_started = perf_counter()
        timestamp = datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')
        try:
            self.handle_model_request()
        finally:
            path = urlsplit(self.path).path
            store = getattr(self.server, 'usage_store', None)
            status = self.response_status
            # A token count is one JSON object with no message completion event. Its read and
            # write failures already set usage_outcome or a non-200 status.
            complete = self.usage_observer.complete or path == '/v1/messages/count_tokens'
            outcome = self.usage_outcome or ('success' if status == 200 else 'error')
            if not self.usage_outcome and status == 200 and (self.usage_observer.failed or not complete):
                outcome = 'incomplete'
            should_record = path in ('/v1/chat/completions', '/v1/messages') or (
                path == '/v1/messages/count_tokens' and outcome != 'success')
            if store and should_record:
                try:
                    if outcome != 'success':
                        if self.usage_observer.failed:
                            self.record_error_detail(
                                code=self.usage_observer.error_code or 'upstream_stream_error',
                                error_type=self.usage_observer.error_type,
                                message=self.usage_observer.error_message,
                            )
                        elif outcome == 'disconnected':
                            self.record_error_detail(
                                code=self.failure_code or 'client_disconnect',
                                message='Client disconnected before response completed.',
                            )
                        elif outcome == 'incomplete':
                            self.record_error_detail(
                                code=self.failure_code or 'stream_incomplete',
                                message='Response stream ended before completion.',
                            )
                        elif self.failure_code:
                            self.record_error_detail(code=self.failure_code)
                    protocol = ('anthropic-count' if path == '/v1/messages/count_tokens'
                                else 'anthropic' if path == '/v1/messages' else 'openai')
                    store.record({'id': self.request_id, 'timestamp': timestamp, 'model': self.usage_model,
                                  'protocol': protocol,
                                  'streaming': int(self.usage_streaming), 'status': status, 'outcome': outcome,
                                  'duration_ms': round(self.elapsed_ms()),
                                  'usage_known': int(self.usage_observer.known), **self.usage_observer.tokens,
                                  'error_code': self.error_code, 'error_type': self.error_type,
                                  'error_message': self.error_message, 'retry_after': self.retry_after,
                                  'upstream_request_id': self.upstream_request_id})
                except Exception as exc:
                    self.server.usage_write_failed = True
                    self.diagnostic('usage_write_failed', **exception_fields(exc))
            self.count('completed_requests')
            self.diagnostic('request_finished', protocol='anthropic' if path.startswith('/v1/messages') else 'openai',
                            model=self.usage_model, streaming=self.usage_streaming, status=self.response_status,
                            upstream_status=self.upstream_status, body_bytes=self.body_bytes,
                            duration_ms=self.elapsed_ms(),
                            outcome=self.usage_outcome or ('success' if self.response_status == 200 and
                                complete and not self.usage_observer.failed else 'error'),
                            reason=self.failure_code or 'none', **self.authorization_timing, **self.request_metrics)

    def elapsed_ms(self):
        return round((perf_counter() - self.request_started) * 1000, 3)

    @contextmanager
    def upstream_phase(self, stage):
        self.request_stage = stage
        start = perf_counter()
        try:
            yield
        finally:
            key = stage + '_ms'
            self.request_metrics[key] = round(self.request_metrics.get(key, 0) + (perf_counter() - start) * 1000, 3)

    def wait_for_retry(self, seconds):
        remaining = float(seconds)
        while remaining > 0:
            if getattr(self.server, '_BaseServer__shutdown_request', False):
                raise RuntimeError('Proxy shutting down during rate-limit wait.')
            step = min(remaining, 0.25)
            before = perf_counter()
            try:
                readable, _, _ = select.select([self.connection], [], [], step)
            except (ValueError, TypeError, OSError):
                time.sleep(step)
                readable = ()
            if readable:
                try:
                    if not self.connection.recv(1, socket.MSG_PEEK):
                        raise ConnectionResetError('Client closed connection during rate-limit wait.')
                except BlockingIOError:
                    pass
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    raise
                except OSError as exc:
                    raise ConnectionResetError('Client socket unavailable during rate-limit wait.') from exc
                time.sleep(min(step, 0.05))
            elapsed = perf_counter() - before
            remaining -= elapsed if elapsed > 0 else step

    def handle_model_request(self):
        connection = None
        active = False
        headers = {}
        try:
            if not self.guard():
                return
            route = urlsplit(self.path)
            native = route.path in ('/v1/messages', '/v1/messages/count_tokens')
            if route.path != '/v1/chat/completions' and not native:
                self.send_json(404, error_body('Use /v1/chat/completions or /v1/messages.', 'not_found'))
                return
            if self.headers.get('Transfer-Encoding'):
                self.send_json(400, error_body('Chunked request bodies are not supported.'))
                return
            if self.headers.get('Content-Type', '').split(';')[0].strip().lower() != 'application/json':
                self.send_json(415, error_body('Content-Type must be application/json.'))
                return
            try:
                size = int(self.headers.get('Content-Length', '0'))
            except ValueError:
                raise InvalidRequest('Invalid Content-Length.') from None
            if size <= 0 or size > MAX_BODY:
                self.send_json(413, error_body('Request body must be between 1 byte and 32 MiB.', 'body_size_limit'))
                return
            self.body_bytes = size
            self.count('active_requests')
            active = True
            self.request_stage = 'client_read'
            self.diagnostic('request_started', body_bytes=size)
            raw = self.rfile.read(size)
            if len(raw) != size:
                raise InvalidRequest('Request body was incomplete.')
            try:
                request = json.loads(raw)
            except (ValueError, UnicodeError):
                raise InvalidRequest('Request body must be valid UTF-8 JSON.') from None
            self.request_stage = 'configuration'
            config = self.get_config(refresh=True)
            if not config:
                return
            base, headers, models = config
            endpoint = urlsplit(base)
            self.authorization_timing = {**credential_timing(headers),
                'credential_observed_at': datetime.now(timezone.utc).isoformat(timespec='milliseconds')}
            if token_expired(headers):
                self.failure_code = 'copilot_credential_expired'
                self.diagnostic('authorization_rejected', reason=self.failure_code, **credential_timing(headers))
                self.send_json(401, error_body('The stored Copilot credential has expired. Run "Sign In.cmd" in the proxy shortcuts folder (or refresh Copilot Code sign-in), '
                    'then retry. Claude Code /login does not renew this credential.',
                    self.failure_code, 'authentication_error'))
                return
            if isinstance(request, dict) and isinstance(request.get('model'), str):
                try:
                    resolved_model = resolve_model(request['model'], models)
                    if native and resolved_model != request['model']:
                        raw = replace_model(raw, resolved_model)
                except ValueError as exc:
                    raise InvalidRequest(str(exc)) from None
                request['model'] = resolved_model
            if native:
                if not isinstance(request, dict):
                    raise InvalidRequest('The JSON body must be an object.')
                if request.get('model') not in {m['model_id'] for m in models}:
                    raise InvalidRequest('Unknown model. Use GET /v1/models for available models.')
                if not isinstance(request.get('stream', False), bool):
                    raise InvalidRequest('stream must be a boolean.')
                # Temporary DF Opus 5.5 workaround, keyed by the actual backend and
                # resolved model (including Auto); see native_compat.py / README.
                wire_body, payload, context_adapted = adapt_context_management(raw, request,
                    upstream_host=endpoint.hostname, resolved_model=request['model'],
                    enabled=getattr(self.server, 'options', {}).get('loki_context_management_compat', True))
                wire_body, payload, beta, display_adapted = adapt_thinking_display(
                    wire_body, payload, self.headers.get('anthropic-beta', ''),
                    upstream_host=endpoint.hostname, resolved_model=request['model'],
                    enabled=route.path == '/v1/messages' and
                    getattr(self.server, 'options', {}).get('loki_thinking_display_compat', True))
                beta, tool_search_adapted = adapt_tool_search_beta(beta, upstream_host=endpoint.hostname,
                    enabled=getattr(self.server, 'options', {}).get('loki_tool_search_beta_compat', True))
                beta, fallback_credit_adapted = adapt_fallback_credit_beta(beta, upstream_host=endpoint.hostname,
                    enabled=getattr(self.server, 'options', {}).get('loki_fallback_credit_beta_compat', True))
                if beta:
                    headers['anthropic-beta'] = beta
                wire_body, payload, cache_ttl_adapted = adapt_cache_ttl(wire_body, payload,
                    upstream_host=endpoint.hostname, resolved_model=request['model'],
                    enabled=getattr(self.server, 'options', {}).get('loki_cache_ttl_compat', True))
            else:
                context_adapted = False
                display_adapted = False
                cache_ttl_adapted = False
                tool_search_adapted = False
                fallback_credit_adapted = False
                cache = getattr(self.server, 'thinking_cache', None)
                session, tag = continuation_session(request, self.headers, self.url_session)
                self.reply_tool_tag = tag if cache is not None else None
                scope = continuation_scope(session or ('bridge:' + tag if tag else None), base, headers,
                                           getattr(self.server, 'token_refresher', None))
                payload = to_anthropic(request, models, self.server.default_effort)
                self.continuation_prefix = None
                if cache is not None:
                    self.request_metrics['thinking_cache_scoped'] = scope is not None
                    if scope:
                        self.continuation_prefix = restore_history(cache, scope, payload, self.request_metrics)
                # Escape isolated UTF-16 surrogates but send ordinary Unicode directly.
                wire_body = json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8', 'backslashreplace')
            self.usage_model = payload['model']
            self.usage_streaming = payload.get('stream', False)
            include_usage = bool((request.get('stream_options') or {}).get('include_usage')) if not native else False
            headers.update({'Content-Type': 'application/json', 'anthropic-version': '2023-06-01',
                            'X-ConversationId': conversation_id(request), 'X-ClientCallId': str(uuid.uuid4())})
            if native and self.headers.get('anthropic-version'):
                headers['anthropic-version'] = self.headers['anthropic-version']
            features = request_metadata(payload, route.path, headers.get('anthropic-beta', ''))
            features['context_management_compat_applied'] = context_adapted
            features['thinking_display_compat_applied'] = display_adapted
            features['cache_ttl_compat_applied'] = cache_ttl_adapted
            features['tool_search_beta_compat_applied'] = tool_search_adapted
            features['fallback_credit_beta_compat_applied'] = fallback_credit_adapted
            features['upstream_environment'] = {'loki.delve.office.com': 'prod',
                'df.loki.delve.office.com': 'df'}.get(endpoint.hostname, 'other')
            upstream_path = endpoint.path + (route.path if native else '/v1/messages')
            if native and route.query:
                upstream_path += '?' + route.query
            self.request_metrics['upstream_body_bytes'] = len(wire_body)
            # Retry an explicit HTTP 401 once before any response has reached the
            # client, and honor bounded Retry-After cooldowns on OpenAI 429s where
            # VS Code / LiteLLM cannot back off. Never replay a partial stream,
            # disconnect, timeout, 403 or native Messages 429.
            max_429_wait = 0 if native else getattr(self.server, 'options', {}).get(
                'openai_rate_limit_retry_seconds', DEFAULT_OPTIONS['openai_rate_limit_retry_seconds'])
            refreshed_401 = False
            retries_429 = 0
            waited_429 = 0.0
            attempt = 0
            while True:
                attempt += 1
                self.request_metrics['upstream_attempts'] = attempt
                with self.upstream_phase('upstream_connect'):
                    connection = upstream_connection(endpoint.hostname, timeout=30)
                    connection.connect()
                with self.upstream_phase('upstream_send'):
                    connection.request('POST', upstream_path, wire_body, headers)
                with self.upstream_phase('upstream_header_wait'):
                    connection.sock.settimeout(self.server.upstream_timeout)
                    response = connection.getresponse()
                self.request_metrics['upstream_headers_ms'] = self.elapsed_ms()
                refresher = getattr(self.server, 'token_refresher', None)
                if response.status == 401 and not refreshed_401 and refresher:
                    refreshed_401 = True
                    self.diagnostic('upstream_401_refresh', upstream_status=401)
                    renewed = refresher.after_401(headers.get('Authorization', '').removeprefix('Bearer '))
                    if not renewed:
                        break
                    response.close()
                    connection.close()
                    connection = None
                    headers['Authorization'] = 'Bearer ' + renewed
                    self.authorization_timing = credential_timing(headers)
                    self.diagnostic('upstream_401_retry', upstream_status=401)
                    continue
                if response.status == 429 and max_429_wait > 0 and retries_429 < 3:
                    _, limit_fields = rate_limit_response(response.getheader)
                    wait = rate_limit_wait_seconds(response.getheader, limit_fields)
                    if wait is not None and 0 < wait <= max_429_wait and waited_429 + wait <= max(max_429_wait, 210):
                        raw_429 = response.read(64 * 1024)
                        response.close()
                        connection.close()
                        connection = None
                        retries_429 += 1
                        waited_429 += wait
                        self.request_metrics['upstream_429_retries'] = retries_429
                        self.diagnostic('upstream_429_retry', upstream_status=429,
                                        retry_seconds=round(wait, 3), **upstream_error_metadata(raw_429), **limit_fields)
                        self.request_stage = 'client_retry_wait'
                        wait_started = perf_counter()
                        try:
                            self.wait_for_retry(wait)
                        finally:
                            self.request_metrics['upstream_retry_wait_ms'] = round(
                                self.request_metrics.get('upstream_retry_wait_ms', 0) + (perf_counter() - wait_started) * 1000, 3)
                        if token_expired(headers):
                            _, fresh_headers, _ = refresher.get_config(refresh=True) if refresher else load_config()
                            if fresh_headers.get('Authorization'):
                                headers['Authorization'] = fresh_headers['Authorization']
                                self.authorization_timing = credential_timing(headers)
                        continue
                break
            del raw, wire_body, request, payload
            self.upstream_status = response.status
            self.diagnostic('upstream_response', upstream_status=response.status, model=self.usage_model,
                            **features, **self.request_metrics)
            self.request_stage = 'upstream_read'
            if response.status != 200:
                self.failure_code = 'upstream_http_error'
                raw = response.read(64 * 1024)
                detail = extract_upstream_error_detail(raw, headers, response)
                self.record_error_detail(
                    code=detail['error_code'],
                    error_type=detail['error_type'],
                    message=detail['error_message'],
                    retry_after=detail['retry_after'],
                    upstream_request_id=detail['upstream_request_id'],
                    overwrite=True,
                )
                # Exact PROD prompt-scan 413 -> 400 "prompt is too long" so Claude Code compacts; see native_compat.
                too_large = adapt_prompt_too_large(response.status, raw, upstream_host=endpoint.hostname,
                    enabled=native and getattr(self.server, 'options', {}).get('loki_prompt_too_large_compat', True))
                retry_headers, limit_fields = rate_limit_response(response.getheader) if response.status == 429 else ({}, {})
                self.diagnostic('upstream_http_error', upstream_status=response.status,
                                prompt_too_large_compat_applied=too_large is not None, **upstream_error_metadata(raw),
                                **limit_fields)
                if too_large:
                    self.record_error_detail(code='prompt_too_large')
                    self.send_json(*too_large)
                    return
                if response.status in (401, 403):
                    self.failure_code = 'upstream_authentication_rejected' if response.status == 401 else 'upstream_access_denied'
                    self.diagnostic('authorization_rejected', upstream_status=response.status,
                                    upstream_error_category=rejection_category(raw, response.getheader('WWW-Authenticate', '')),
                                    **credential_timing(headers))
                error = upstream_error(response.status, raw, headers, response.getheader('WWW-Authenticate', ''))
                if native:
                    error = {'type': 'error', 'error': error['error']}
                self.send_json(response.status, error, retry_headers)
                return
            if native:
                self.forward_native(response, self.usage_streaming)
                return
            if not self.usage_streaming:
                raw = response.read(32 * 1024 * 1024 + 1)
                if len(raw) > 32 * 1024 * 1024:
                    raise RuntimeError('Upstream response too large.')
                result = json.loads(raw)
                if result.get('type') != 'message':
                    raise RuntimeError('Unexpected upstream response.')
                self.usage_observer.event(result)
                reply = completion(result, self.usage_model)
                if self.continuation_prefix is not None:
                    remember_reply(cache, self.continuation_prefix, reply['choices'][0]['message'], self.request_metrics)
                tag_tool_calls(reply['choices'][0]['message'].get('tool_calls', ()), self.reply_tool_tag)
                self.send_json(200, reply)
                return
            self.forward_openai_stream(response, headers, include_usage)
        except InvalidRequest as exc:
            self.failure_code = 'invalid_request'
            self.send_json(400, error_body(str(exc)))
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError) as exc:
            self.diagnostic('connection_error', **exception_fields(exc))
            if self.request_stage.startswith('upstream'):
                self.report_error(502, 'The upstream connection was interrupted.', 'upstream_disconnect')
            else:
                self.usage_outcome, self.failure_code = 'disconnected', 'client_disconnect'
        except (TimeoutError, socket.timeout) as exc:
            self.diagnostic('timeout', **exception_fields(exc))
            if self.request_stage.startswith('client'):
                self.report_error(408, 'The local client connection timed out.', 'client_timeout')
            else:
                self.report_error(504, 'The upstream request timed out.', 'upstream_timeout')
        except Exception as exc:
            self.diagnostic('request_error', **exception_fields(exc))
            self.report_error(502, 'The upstream connection failed or returned an invalid response.', 'upstream_failure')
        finally:
            try:
                if connection:
                    connection.close()
            finally:
                if active:
                    self.count('active_requests', -1)

    def send_event(self, payload):
        self.request_stage = 'client_write'
        self.wfile.write(sse_frame(payload))
        self.wfile.flush()
        self.request_stage = 'upstream_read'

    def forward_openai_stream(self, response, headers, include_usage):
        if 'text/event-stream' not in response.getheader('Content-Type', ''):
            raise RuntimeError('Expected an upstream event stream.')
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
        self.send_header('Cache-Control', 'no-cache, no-store')
        self.send_header('Connection', 'close')
        self.send_header('X-Accel-Buffering', 'no')
        self.send_header('X-Proxy-Request-Id', self.request_id)
        self.end_headers()
        self.stream_started, self.close_connection = True, True
        self.request_stage = 'upstream_read'
        adapter = StreamAdapter(self.usage_model, include_usage)
        capture = StreamContinuation() if self.continuation_prefix is not None else None
        metrics = self.request_metrics
        metrics.update(stream_event_count=0, stream_write_count=0, stream_ping_count=0,
                       stream_signed_blocks_out=0, stream_redacted_blocks_out=0)
        pending = []
        write_seconds = 0.

        def flush():
            nonlocal write_seconds
            if not pending:
                return
            body = b''.join(pending)
            pending.clear()
            self.request_stage = 'client_write'
            before = perf_counter()
            try:
                self.wfile.write(body)
                self.wfile.flush()
            finally:
                write_seconds += perf_counter() - before
            metrics['stream_write_count'] += 1
            self.request_stage = 'upstream_read'

        try:
            for batch in iter_sse_batches(response):
                received_ms = self.elapsed_ms()
                for event in batch:
                    metrics.setdefault('upstream_first_event_ms', received_ms)
                    metrics['stream_event_count'] += 1
                    self.usage_observer.event(event)
                    if capture is not None:
                        capture.observe(event)
                    if event.get('type') == 'error':
                        self.failure_code = 'upstream_stream_error'
                        pending.append(sse_frame(upstream_error(502, json.dumps(event), headers)))
                        return
                    if event.get('type') == 'ping':
                        metrics['stream_ping_count'] += 1
                    for chunk in adapter.feed(event):
                        delta = chunk['choices'][0]['delta'] if chunk['choices'] else {}
                        tag_tool_calls(delta.get('tool_calls', ()), self.reply_tool_tag)
                        pending.append(sse_frame(chunk))
                        for block in delta.get('thinking_blocks', ()):
                            if block['type'] == 'redacted_thinking':
                                metrics['stream_redacted_blocks_out'] += 1
                            elif block.get('signature'):
                                metrics['stream_signed_blocks_out'] += 1
                        kind = ('text' if delta.get('content') else 'tool' if delta.get('tool_calls')
                                else 'reasoning' if delta.get('reasoning_content') else None)
                        if kind and f'upstream_first_{kind}_ms' not in metrics:
                            metrics[f'upstream_first_{kind}_ms'] = received_ms
                            flush()
                            metrics[f'client_first_{kind}_ms'] = self.elapsed_ms()
                        elif len(pending) >= 16:
                            flush()
                    if adapter.finished:
                        if capture is not None:
                            remember_reply(self.server.thinking_cache, self.continuation_prefix,
                                           capture.message(self.usage_model), metrics)
                        pending.append(b'data: [DONE]\n\n')
                        return
                flush()  # Never wait for more upstream bytes with a client event pending.
            raise RuntimeError('Upstream stream ended before message_stop.')
        finally:
            try:
                flush()  # Includes the terminal frame, or valid deltas before a malformed frame.
            finally:
                metrics['stream_write_ms'] = round(write_seconds * 1000, 3)

    def forward_native(self, response, streaming):
        if not streaming:
            raw = response.read(32 * 1024 * 1024 + 1)
            if len(raw) > 32 * 1024 * 1024:
                raise RuntimeError('Upstream response too large.')
            try:
                self.usage_observer.event(json.loads(raw))
            except ValueError:
                pass
            self.send_response(200)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(raw)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Connection', 'close')
            self.end_headers()
            self.close_connection = True
            self.wfile.write(raw)
            return
        if 'text/event-stream' not in response.getheader('Content-Type', ''):
            raise RuntimeError('Expected an upstream event stream.')
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
        self.send_header('Cache-Control', 'no-cache, no-store')
        self.send_header('Connection', 'close')
        self.send_header('X-Accel-Buffering', 'no')
        self.send_header('X-Proxy-Request-Id', self.request_id)
        self.end_headers()
        self.stream_started, self.close_connection = True, True
        self.request_stage = 'upstream_read'
        while True:
            block = response.read1(65536)
            if not block:
                raise RuntimeError('Upstream stream ended before message_stop.')
            self.usage_observer.feed(block)
            self.request_stage = 'client_write'
            self.wfile.write(block)
            self.wfile.flush()
            self.request_stage = 'upstream_read'
            if self.usage_observer.failed:
                self.usage_outcome, self.failure_code = 'error', 'upstream_stream_error'
                return
            if self.usage_observer.complete:
                return

    def report_error(self, status, message, code):
        self.failure_code, self.usage_outcome = code, 'error'
        self.record_error_detail(code=code, error_type='api_error', message=message)
        try:
            payload = error_body(message, code, 'api_error')
            if self.stream_started:
                if urlsplit(self.path).path == '/v1/messages':
                    self.wfile.write(b'event: error\n')
                    self.send_event({'type': 'error', 'error': payload['error']})
                else:
                    self.send_event(payload)
            else:
                self.send_json(status, payload)
        except OSError:
            pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int)
    parser.add_argument('--default-effort', choices=['none', 'low', 'medium', 'high', 'xhigh', 'max'], default='xhigh')
    parser.add_argument('--timeout', type=int, default=None)
    parser.add_argument('--usage-db', default=str(ROOT / '.data' / 'usage.sqlite3'))
    args = parser.parse_args()
    root = ROOT
    log, server, parent_watch = EventLog(root / 'proxy.log', errors_path=root / 'proxy-errors.log'), None, None
    authorization_monitor = None
    token_refresher = None
    try:
        log.event('worker_starting', stage='options')
        options = load_options(root)
        if args.port is None:
            args.port = options['port']
        if args.timeout is not None:
            if not 30 <= args.timeout <= 1800:
                raise ValueError('Timeout must be between 30 and 1800 seconds.')
            options['upstream_timeout'] = args.timeout
        set_upstream_proxy(options['upstream_proxy'])
        # Bind even when authorization is temporarily unavailable; /health reports the problem.
        log.event('worker_starting', stage='bind')
        server = ProxyHTTPServer(('127.0.0.1', args.port), Handler, options, log)
        server.default_effort = args.default_effort
        server.supervisor_pid = int(os.environ.get('COPILOT_PROXY_SUPERVISOR_PID', '0'))
        parent_watch = watch_parent(server.supervisor_pid, server, log)
        try:
            token_refresher = TokenRefresher.from_profile(log)
        except Exception as exc:
            log.event('token_refresh_failed', reason='invalid_refresh_configuration', **exception_fields(exc))
        server.token_refresher = token_refresher
        server.discover_token_profile = True
        if token_refresher:
            token_refresher.start()
        authorization_monitor = AuthorizationMonitor(
            EventLog(root / 'authorization.log', max_bytes=1024*1024, backups=3),
            lambda: server.token_refresher.get_config(refresh=False) if server.token_refresher else load_config())
        server.authorization_monitor = authorization_monitor
        authorization_monitor.start()
        log.event('worker_starting', stage='usage_init')
        try:
            server.usage_store = UsageStore(args.usage_db)
        except Exception as exc:
            server.usage_write_failed = True
            log.event('usage_init_failed', **exception_fields(exc))
        log.event('worker_ready', port=args.port, **public_options(options), **resources())
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        log.event('worker_fatal', **exception_fields(exc))
        return 1
    finally:
        if server and getattr(server, 'token_refresher', None):
            server.token_refresher.close()
        if authorization_monitor:
            authorization_monitor.close()
        if parent_watch:
            parent_watch[0].set()
            parent_watch[1].join(timeout=2)
        if server:
            server.server_close()
        log.event('worker_stopped')
        log.close()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
