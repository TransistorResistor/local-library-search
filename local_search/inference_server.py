"""HTTP inference adapter for OpenAI-compatible chat servers."""
from contextlib import closing
import json
import os
import time
import queue
import socket
import threading
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def validate_server(settings):
    address = settings.get('server_url', '').strip().rstrip('/')
    url = urlsplit(address)
    if (url.scheme not in ('http', 'https') or not url.hostname
            or url.username is not None or url.query or url.fragment):
        raise ValueError('Server URL must be an HTTP(S) base URL without credentials or query parameters')
    if not settings.get('server_model', '').strip():
        raise ValueError('Enter the inference server model ID')
    if settings.get('server_protocol', 'llama.cpp') not in ('llama.cpp', 'OpenAI-compatible'):
        raise ValueError('Invalid inference server protocol')
    context, output = settings.get('context', 12000), settings.get('output', 2000)
    if type(context) is not int or type(output) is not int or not 64 <= output < context:
        raise ValueError('Set the server context and a smaller output reserve')
    timeout = settings.get('server_timeout', 180)
    if type(timeout) not in (int, float) or not 0 < timeout <= 3600:
        raise ValueError('Server timeout must be between 0 and 3600 seconds')


class InferenceServer:
    def __init__(self, settings):
        validate_server(settings)
        address = settings['server_url'].strip().rstrip('/')
        self.base = address if address.endswith('/v1') else address + '/v1'
        self.name = settings['server_model'].strip()
        self.protocol = settings.get('server_protocol', 'llama.cpp')
        self.context = settings.get('context', 12000)
        self.output = settings.get('output', 2000)
        self.thinking = settings.get('thinking', False)
        self.timeout = settings.get('server_timeout', 180)
        self.schema_supported = settings.get('server_json_schema', self.protocol == 'llama.cpp')
        self.headers = {'Content-Type': 'application/json'}
        key_env = settings.get('server_key_env', '').strip()
        if key_env:
            key = os.environ.get(key_env)
            if not key:
                raise ValueError(f'Server API key environment variable {key_env} is empty')
            self.headers['Authorization'] = 'Bearer ' + key
        self.opener = build_opener(NoRedirect())
        self.cancel_event = None
        self.last_timing = None
        self._counts = {}
        self._can_count = self.protocol == 'llama.cpp'

    def close(self):
        self.opener.close()

    def diagnostics(self):
        return {'model': self.name, 'endpoint': self.base, 'runtime': self.protocol,
                'context': self.context, 'output': self.output,
                'token_counting': 'server' if self._can_count else 'conservative estimate',
                'last_generation': self.last_timing}

    def _cancelled(self):
        return self.cancel_event is not None and self.cancel_event.is_set()

    def _request(self, path, payload):
        request = Request(self.base + path, json.dumps(payload).encode('utf-8'), headers=self.headers)
        try:
            return self.opener.open(request, timeout=self.timeout)
        except HTTPError as error:
            status = error.code
            error.close()
            raise ServerResponseError(status) from None
        except (URLError, TimeoutError, OSError) as error:
            raise InferenceServerError(f'Inference server connection failed ({type(error).__name__})') from None

    def _lines(self, path, payload, deadline=None):
        """Deliver response lines within one wall-clock deadline."""
        pending = queue.Queue(maxsize=32)
        stopped = threading.Event()
        active = []
        if deadline is None:
            deadline = time.monotonic() + self.timeout

        def send(item):
            while not stopped.is_set():
                try:
                    pending.put(item, timeout=.05)
                    return
                except queue.Full:
                    pass

        def read():
            try:
                with self._request(path, payload) as response:
                    raw = getattr(getattr(response, 'fp', None), 'raw', None)
                    active.append(getattr(raw, '_sock', None))
                    if stopped.is_set():
                        return
                    for line in response:
                        if stopped.is_set():
                            return
                        send(line)
            except Exception as error:
                send(error)
            finally:
                send(None)

        if self._cancelled():
            return
        threading.Thread(target=read, daemon=True).start()
        try:
            while not self._cancelled():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise InferenceServerError('Inference request exceeded its time limit')
                try:
                    item = pending.get(timeout=min(.05, remaining))
                except queue.Empty:
                    continue
                if item is None:
                    return
                if isinstance(item, Exception):
                    raise item
                yield item
        finally:
            stopped.set()
            if active and active[0] is not None:
                try:
                    active[0].shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    def _messages(self, messages):
        payload = {'model': self.name, 'messages': messages}
        if self.protocol == 'llama.cpp':
            payload.update(chat_template_kwargs={'enable_thinking': self.thinking}, reasoning_format='none')
        return payload

    @staticmethod
    def count_text(text):
        # UTF-8 byte count is a conservative estimate for notebook budgeting.
        return len(text.encode('utf-8'))

    def count(self, messages):
        payload = self._messages(messages)
        key = json.dumps(payload, ensure_ascii=False)
        if key in self._counts:
            return self._counts[key]
        count = None
        if self._can_count and not self._cancelled():
            try:
                body = b''.join(self._lines('/chat/completions/input_tokens', payload))
                if not self._cancelled():
                    count = json.loads(body)['input_tokens']
            except ServerResponseError as error:
                if error.status not in (404, 405, 501):
                    raise
                self._can_count = False
            except (ValueError, KeyError, TypeError) as error:
                if isinstance(error, InferenceServerError):raise
                raise InferenceServerError('Invalid server token-count response') from None
        if type(count) is not int or count < 0:
            count = 64 + sum(32 + self.count_text(message['content']) for message in messages)
        if len(self._counts) >= 64:
            self._counts.clear()
        if not self._cancelled():
            self._counts[key] = count
        return count

    supports_output_budget = True

    def complete_json(self, messages, schema, on_event=None, max_tokens=None):
        return self.complete(messages, on_event=on_event, json_schema=schema, max_tokens=max_tokens)

    def complete(self, messages, on_event=None, json_schema=None, max_tokens=None):
        output = self.output if max_tokens is None else min(self.output, max_tokens)
        started = time.perf_counter()
        deadline = time.monotonic() + self.timeout
        reserved = self.count(messages) + output
        if reserved > self.context and not self._cancelled():
            raise ValueError('Prompt plus output reserve exceeds the configured server context cap')
        constrained = json_schema is not None and self.schema_supported and not self.thinking
        payload = {**self._messages(messages), 'max_tokens': output, 'temperature': 0,
                   'stream': True, 'stream_options': {'include_usage': True}}
        if constrained:
            payload['response_format'] = {
                'type': 'json_schema',
                'json_schema': {'name': 'library_response', 'strict': True, 'schema': json_schema},
            }
        runtime = time.perf_counter()
        if on_event:
            on_event({'type': 'phase', 'text': 'Waiting for inference server'})
        text = []
        first = last = finish = None
        usage = {}
        native_timing = {}
        if not self._cancelled():
            try:
                with closing(self._lines('/chat/completions', payload, deadline)) as response:
                    for line in response:
                        if self._cancelled():
                            break
                        if not line.startswith(b'data:'):
                            continue
                        data = line[5:].strip()
                        if data == b'[DONE]':
                            break
                        try:
                            event = json.loads(data)
                        except ValueError:
                            raise InferenceServerError('Invalid inference server streaming response') from None
                        if event.get('error'):
                            raise InferenceServerError('Inference server returned a streaming error')
                        usage = event.get('usage') or usage
                        native_timing = event.get('timings') or native_timing
                        if not event.get('choices'):
                            continue
                        choice = event['choices'][0]
                        finish = choice.get('finish_reason') or finish
                        content = choice.get('delta', {}).get('content')
                        if isinstance(content, str) and content:
                            last = time.perf_counter()
                            if first is None:
                                first = last
                            text.append(content)
                            if on_event:
                                on_event({'type': 'text', 'text': content})
            except (OSError, TimeoutError) as error:
                raise InferenceServerError(f'Inference stream interrupted ({type(error).__name__})') from None
        if not self._cancelled() and finish not in ('stop', 'length'):
            raise InferenceServerError('Inference server ended without a complete text response')
        ended = time.perf_counter()
        generated = usage.get('completion_tokens')
        rate = ((generated - 1) / (last - first)
                if type(generated) is int and generated > 1 and first is not None and last > first else None)
        native_rate = native_timing.get('predicted_per_second')
        if type(native_rate) in (int, float) and native_rate > 0:
            rate = native_rate
        self.last_timing = {'preparation_seconds': runtime - started,
                            'inference_seconds': ended - runtime,
                            'postprocessing_seconds': 0.0,
                            'total_seconds': ended - started,
                            'first_output_seconds': first - started if first is not None else None,
                            'approx_decode_tokens_per_second': rate,
                            'server_timings': native_timing}
        if on_event:
            on_event({'type': 'stream_end', 'approx_decode_tokens_per_second': rate})
        return {'choices': [{'text': ''.join(text), 'finish_reason': finish}],
                'usage': usage, 'timings': self.last_timing, 'reserved_total': reserved,
                'json_schema_constrained': constrained}


class InferenceServerError(ValueError):
    pass


class ServerResponseError(InferenceServerError):
    def __init__(self, status):
        self.status = status
        super().__init__(f'Inference server returned HTTP {status}. Check its URL, model ID and authentication.')
