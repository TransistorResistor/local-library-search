"""Integration checks for the inference adapter against a loopback HTTP server."""
import json
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from local_search.metadata import extract
from local_search.metadata_profile import validate_profile
from local_search.model_session import model_session


class InferenceServerTests(unittest.TestCase):
    def test_streaming_completion_and_metadata_repair(self):
        requests = []
        outputs = iter(['READY', '{"author":',
                        '{"author":{"value":"Sam","evidence":[]}}',
                        '{"author":{"value":"Sam","evidence":[]}}'])

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                requests.append((self.path, body))
                self.send_response(200)
                if self.path.endswith('/input_tokens'):
                    self.end_headers()
                    self.wfile.write(b'{"input_tokens":250}')
                    return
                self.send_header('Content-Type', 'text/event-stream')
                self.end_headers()
                text = next(outputs)
                events = [
                    {'choices': [{'delta': {'content': text}, 'finish_reason': None}]},
                    {'choices': [{'delta': {}, 'finish_reason': 'stop'}]},
                    {'choices': [], 'usage': {'completion_tokens': 10, 'prompt_tokens': 250},
                     'timings': {'predicted_per_second': 42}},
                ]
                for event in events:
                    self.wfile.write(b'data: ' + json.dumps(event).encode() + b'\n\n')
                self.wfile.write(b'data: [DONE]\n\n')

        with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                settings = {'backend': 'server', 'server_model': 'test', 'thinking': True,
                            'server_url': f'http://127.0.0.1:{server.server_port}/v1'}
                with model_session(settings) as model:
                    messages = [{'role': 'user', 'content': 'Say READY'}]
                    events = []
                    self.assertEqual(model.count(messages), 250)
                    reply = model.complete(messages, on_event=events.append)
                    self.assertEqual(reply['choices'][0]['text'], 'READY')
                    self.assertEqual(reply['timings']['approx_decode_tokens_per_second'], 42)
                    self.assertEqual(sum(path.endswith('/input_tokens') for path, _ in requests), 1)
                    self.assertIn({'type': 'text', 'text': 'READY'}, events)

                    profile = validate_profile({'name': 'test', 'fields': [
                        {'name': 'author', 'type': 'string', 'evidence': False},
                    ]})
                    text = 'Written by Sam'
                    source = {'source_id': 1, 'title': 'Test', 'total_chars': len(text),
                              'front': text, 'back': text, 'page_ranges': []}
                    result = extract(source, model, profile)
                    self.assertEqual(result['metadata']['author']['value'], 'Sam')
                    self.assertFalse(result['attempts'][0]['json_schema_constrained'])
                    self.assertTrue(result['attempts'][1]['json_schema_constrained'])
                    self.assertTrue(model.thinking)
                    completion_requests = [body for path, body in requests
                                           if path.endswith('/chat/completions')]
                    self.assertNotIn('response_format', completion_requests[-2])
                    self.assertEqual(completion_requests[-1]['chat_template_kwargs'],
                                     {'enable_thinking': False})
                    self.assertIn('response_format', completion_requests[-1])
                    second = extract(dict(source, source_id=2), model, profile)
                    self.assertEqual(second['metadata']['author']['value'], 'Sam')
            finally:
                server.shutdown()
                thread.join()


    def test_cancel_before_response_headers(self):
        seen = threading.Event()
        release = threading.Event()
        cancel = threading.Event()

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                seen.set()
                release.wait(5)

        with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                settings = {'backend': 'server', 'server_model': 'test',
                            'server_protocol': 'OpenAI-compatible', 'server_timeout': 5,
                            'server_url': f'http://127.0.0.1:{server.server_port}'}
                with model_session(settings) as model:
                    model.cancel_event = cancel
                    def stop():
                        if seen.wait(2):
                            cancel.set()
                    stopper = threading.Thread(target=stop)
                    stopper.start()
                    start = time.monotonic()
                    result = model.complete([{'role': 'user', 'content': 'Test'}], max_tokens=80)
                    stopper.join()
                    self.assertTrue(seen.is_set())
                    self.assertLess(time.monotonic()-start, 2)
                    self.assertEqual(result['choices'][0]['text'], '')
                    self.assertEqual(result['reserved_total'], model.count([{'role': 'user', 'content': 'Test'}])+80)
            finally:
                release.set()
                server.shutdown()
                thread.join()
