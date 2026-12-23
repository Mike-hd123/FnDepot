"""Brief, local evidence from authenticated backup-directory lookups."""

import hashlib
import json
import os
from pathlib import Path
import tempfile
import time

LOOKUP_LIFETIME = 120


class BackupPathLookups:
    def __init__(self, runtime_dir):
        self.path = Path(runtime_dir) / 'backup-path-lookups.json'
        self.entries = {}
        self.close()

    def close(self):
        try:
            self.path.unlink(missing_ok=True)
        except OSError:
            pass

    def observe(self, directory, device_id, exists, *, restore_task_id=None):
        now = int(time.time())
        record = hashlib.sha256(os.fsencode(directory)).hexdigest()[:24]
        self.entries = {key: entry for key, entry in self.entries.items()
                        if 0 <= now - entry['seenAt'] < LOOKUP_LIFETIME}
        entry = self.entries.get(record)
        if entry is None:
            # A lookup of an existing backup alone can be part of restore.
            if exists or len(self.entries) >= 128:
                return
            entry = {'seenAt': now, 'deviceIds': []}
            if restore_task_id is not None:
                entry['restoreTaskId'] = restore_task_id
        limit = 8 if restore_task_id is not None else 2
        if device_id in entry['deviceIds'] or len(entry['deviceIds']) >= limit:
            return
        entries = self.entries | {record: {**entry, 'deviceIds': [*entry['deviceIds'], device_id]}}
        fd, temporary = tempfile.mkstemp(prefix='.backup-path-lookups-', dir=self.path.parent)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as output:
                json.dump(entries, output)
            os.replace(temporary, self.path)
            self.entries = entries
        finally:
            Path(temporary).unlink(missing_ok=True)
