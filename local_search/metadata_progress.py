"""Batch progress shared by the metadata worker and its desktop controls."""
import json
import sys
import time


PREFIX = 'METADATA_PROGRESS '


def emit_progress(event):
    print(PREFIX + json.dumps(event), file=sys.stderr, flush=True)


class ExtractionProgress:
    def __init__(self, total, emit):
        self.total = total
        self.emit = emit
        self.finished = 0
        self.decode_tokens = 0
        self.decode_seconds = 0.0
        self.started = None
        self.publish()

    def start(self):
        self.started = time.monotonic()
        self.publish()

    def row(self, result=None):
        self.finished += 1
        for attempt in (result or {}).get('attempts', []):
            rate = attempt.get('timings', {}).get('approx_decode_tokens_per_second')
            count = attempt.get('usage', {}).get('completion_tokens', 0)
            if isinstance(rate, (int, float)) and rate > 0 and type(count) is int and count > 1:
                self.decode_tokens += count - 1
                self.decode_seconds += (count - 1) / rate
        self.publish()

    def publish(self):
        if self.emit is not None:
            self.emit({
                'total': self.total,
                'finished': self.finished,
                'elapsed': None if self.started is None else time.monotonic() - self.started,
                'decode_rate': self.decode_tokens / self.decode_seconds if self.decode_seconds else None,
            })


def format_progress(event, elapsed_since_update=0):
    finished = event['finished']
    total = event['total']
    remaining = max(0, total - finished)
    elapsed = event['elapsed']
    row_rate = finished * 60 / max(elapsed + elapsed_since_update, 0.01) if finished and elapsed is not None else None
    speed = event['decode_rate']
    if remaining == 0:
        eta = '0s'
    elif row_rate is None:
        eta = 'estimating' if elapsed is not None else 'waiting for model'
    else:
        seconds = round(remaining * 60 / row_rate)
        minutes, seconds = divmod(seconds, 60)
        eta = f'{minutes}m {seconds:02d}s' if minutes else f'{seconds}s'
    decode = f'{speed:.1f}' if speed is not None else '—'
    rows = f'{row_rate:.2f}' if row_rate is not None else '—'
    return f'{finished}/{total} rows · {remaining} remaining · {decode} avg decode tok/s · {rows} rows/min · ETA {eta}'
