"""Serve embeddings from the app's llama-cpp-python installation."""
import argparse
from http.server import BaseHTTPRequestHandler, HTTPServer
import json

from .model import DLLDirectories


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('model')
    parser.add_argument('port', type=int)
    parser.add_argument('gpu_layers', type=int)
    parser.add_argument('--torch-lib')
    args = parser.parse_args()
    dlls = DLLDirectories(args.torch_lib)
    try:
        from llama_cpp import Llama

        model = Llama(model_path=args.model, embedding=True, n_gpu_layers=args.gpu_layers,
                      n_ctx=2048, n_batch=2048, n_ubatch=2048, verbose=False)
        try:
            class Handler(BaseHTTPRequestHandler):
                def send_json(self, status, payload):
                    body = json.dumps(payload).encode()
                    self.send_response(status)
                    self.send_header('Content-Type', 'application/json')
                    self.send_header('Content-Length', str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def do_GET(self):
                    if self.path == '/health':
                        self.send_json(200, {'status': 'ok'})
                    else:
                        self.send_error(404)

                def do_POST(self):
                    if self.path != '/v1/embeddings':
                        self.send_error(404)
                        return
                    try:
                        length = int(self.headers.get('Content-Length', '0'))
                        if self.headers.get_content_type() != 'application/json' or not 0 < length <= 2_000_000:
                            raise ValueError('Expected a JSON request body')
                        inputs = json.loads(self.rfile.read(length))['input']
                        if not isinstance(inputs, list) or not 1 <= len(inputs) <= 16 or any(
                                not isinstance(value, str) for value in inputs):
                            raise ValueError('Expected 1–16 text inputs')
                        result = model.create_embedding(inputs, model='local-embedding')
                        for item in result['data']:
                            vector = item['embedding']
                            if not vector or not isinstance(vector[0], (float, int)):
                                raise ValueError('Choose a GGUF model with sentence-level pooling')
                    except (ValueError, TypeError, KeyError, RuntimeError) as error:
                        self.send_json(400, {'error': str(error)})
                        return
                    self.send_json(200, result)

            with HTTPServer(('127.0.0.1', args.port), Handler) as server:
                server.serve_forever()
        finally:
            model.close()
    finally:
        dlls.close()


if __name__ == '__main__':
    main()
