"""Own a local llama-server process for embeddings."""
import importlib.util
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
from urllib.request import ProxyHandler, build_opener

from .inference_server import NoRedirect


def launcher_options(config):
    options = config.get('embeddings', {})
    return (options.get('server_executable'),
            options.get('torch_lib') or config.get('model', {}).get('torch_lib'),
            options.get('gpu_layers', 0))


def child_environment(torch_lib):
    env = os.environ.copy()
    if os.name != 'nt':
        return env
    if not torch_lib:
        spec = importlib.util.find_spec('torch')
        if spec and spec.origin:
            candidate = Path(spec.origin).parent / 'lib'
            if candidate.is_dir():
                torch_lib = str(candidate)
    if torch_lib:
        if not Path(torch_lib).is_dir():
            raise ValueError(f'PyTorch DLL folder does not exist: {torch_lib}')
        env['PATH'] = str(torch_lib) + os.pathsep + env.get('PATH', '')
    return env


class EmbeddingServer:
    def __init__(self, model, executable, torch_lib, gpu_layers):
        if not Path(model).is_file():
            raise ValueError(f'Embedding GGUF file does not exist: {model}')
        env = child_environment(torch_lib)
        with socket.socket() as listener:
            listener.bind(('127.0.0.1', 0))
            port = listener.getsockname()[1]
        self.base = f'http://127.0.0.1:{port}'
        self.process = None
        self.log = tempfile.TemporaryFile()
        try:
            if executable:
                command = [executable, '-m', model, '--alias', 'local-embedding', '--host', '127.0.0.1',
                           '--port', str(port), '--embedding', '-ngl', str(gpu_layers),
                           '-c', '2048', '-b', '2048', '-ub', '2048']
            else:
                command = [sys.executable, '-m', 'local_search.embedding_worker',
                           model, str(port), str(gpu_layers)]
                if torch_lib:
                    command.extend(['--torch-lib', torch_lib])
            self.process = subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL, stdout=self.log, stderr=subprocess.STDOUT, env=env,
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            deadline = time.monotonic() + 60
            opener = build_opener(ProxyHandler({}), NoRedirect())
            while time.monotonic() < deadline and self.process.poll() is None:
                try:
                    with opener.open(self.base + '/health', timeout=1):
                        pass
                    if self.process.poll() is None:
                        return
                except OSError:
                    time.sleep(.2)
            self.log.seek(max(0, os.fstat(self.log.fileno()).st_size-2000))
            detail = self.log.read().decode(errors='replace').strip()
            raise ValueError(f'Embedding server did not become ready: {detail}')
        except BaseException:
            self.close()
            raise

    def close(self):
        try:
            if self.process is not None and self.process.poll() is None:
                self.process.terminate()
                try:
                    self.process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait()
        finally:
            self.log.close()
