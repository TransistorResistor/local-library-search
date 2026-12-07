"""Manage a GGUF instance and its process-wide inference lease."""
import time
from contextlib import contextmanager

from .inference_lock import InferenceLease


def open_model(settings):
    from .model import GGUF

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
