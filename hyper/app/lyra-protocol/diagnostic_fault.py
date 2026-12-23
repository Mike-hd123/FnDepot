"""Bounded, literal-only diagnostics. Never serialize an exception or its arguments."""
from collections import deque
import json
from pathlib import Path
import time

try:
    _fields = json.loads(Path(__file__).with_name('diagnostic_fields.json').read_bytes())
except (OSError, ValueError):
    _fields = {}
_TYPES = set(_fields.get('types', ()))
_FILES = set(_fields.get('files', ()))
_MESSAGES = set(_fields.get('messages', ()))


def fault_detail(error):
    detail, frames, seen = {}, [], set()
    while error is not None and id(error) not in seen and len(seen) < 8:
        seen.add(id(error))
        kind = type(error).__name__
        if kind in _TYPES:
            if 'type' not in detail:
                detail['type'] = kind
            elif kind != detail['type']:
                detail['cause'] = kind
            if len(error.args) == 1 and type(error.args[0]) is str and error.args[0] in _MESSAGES:
                detail.setdefault('text', error.args[0].replace(' ', '_'))
        # TLS library error numbers are not OS errno values.
        if isinstance(error, OSError) and not kind.startswith('SSL'):
            number = error.errno
            if type(number) is int and -255 <= number <= 4095 and number:
                detail['errno'] = number
        if kind == 'HTTPError':
            status = getattr(getattr(error, 'response', None), 'status_code', None)
            if type(status) is int and 400 <= status <= 599:
                detail['http'] = status
        tb = error.__traceback__
        while tb:
            file = Path(tb.tb_frame.f_code.co_filename).name
            if file in _FILES and file.endswith('.py') and 0 < tb.tb_lineno < 100000:
                frames.append(file[:-3] + '_py_' + str(tb.tb_lineno))
            tb = tb.tb_next
        error = error.__cause__ or error.__context__
    if frames:
        detail['stack'] = '-'.join(dict.fromkeys(reversed(frames[-5:])))
    return detail


class FaultWindow:
    """The worker publishes a small rolling window; the bridge consumes each ID once."""
    def __init__(self):
        self.items = deque(maxlen=8)
        self.sequence = 0

    def add(self, stage, detail):
        now = time.monotonic()
        if any(now - at < 30 and item['code'] == stage and item['detail'] == detail
               for at, item in self.items):
            return
        self.sequence += 1
        self.items.append((now, dict(seq=self.sequence, code=stage, detail=detail)))

    def snapshot(self):
        return [item for _, item in self.items]


def forward_faults(status, last, emit):
    for item in status.get('faults', ()):
        if item['seq'] > last:
            emit('diagnostic_error', code=item['code'], detail=item['detail'])
            last = item['seq']
    return last
