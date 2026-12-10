"""Open and close local GGUF and server inference sessions."""
import time
from contextlib import contextmanager

from .inference_lock import InferenceLease


def open_model(settings):
    backend = settings.get('backend', 'gguf')
    if backend == 'server':
        from .inference_server import InferenceServer

        started = time.perf_counter()
        model = InferenceServer(settings)
        return model, None, time.perf_counter() - started
    if backend != 'gguf':
        raise ValueError('Model backend must be gguf or server')

    from .model import GGUF

    settings = {key: value for key, value in settings.items()
                if key != 'backend' and not key.startswith('server_')}
    lease = InferenceLease()
    started = time.perf_counter()
    try:
        model = GGUF(**settings)
    except BaseException:
        lease.close()
        raise
    return model, lease, time.perf_counter() - started


def close_model(model, lease):
    try:
        if model is not None:
            model.close()
    finally:
        if lease is not None:
            lease.close()


@contextmanager
def model_session(settings):
    model, lease, _ = open_model(settings)
    try:
        yield model
    finally:
        close_model(model, lease)
