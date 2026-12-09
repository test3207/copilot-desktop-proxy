"""Local, size-bounded storage for opaque continuation records."""
from contextlib import contextmanager
import ctypes
from ctypes import wintypes
import hashlib
import json
import os
import sqlite3
import threading
import time


def _protect(data, key, *, decrypt=False):
    if os.name != 'nt':
        raise OSError('Persistent continuation storage requires Windows DPAPI.')

    class Blob(ctypes.Structure):
        _fields_ = [('size', wintypes.DWORD), ('data', ctypes.POINTER(ctypes.c_ubyte))]

    def blob(value):
        return Blob(len(value), (ctypes.c_ubyte * len(value)).from_buffer_copy(value))

    library = ctypes.WinDLL('crypt32', use_last_error=True)
    transform = library.CryptUnprotectData if decrypt else library.CryptProtectData
    transform.argtypes = [ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.POINTER(Blob), ctypes.c_void_p,
                          ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob)]
    transform.restype = wintypes.BOOL
    source, entropy, result = blob(data), blob(key), Blob()
    if not transform(ctypes.byref(source), None, ctypes.byref(entropy), None, None, 1, ctypes.byref(result)):
        raise OSError('Continuation data protection failed.')
    free = ctypes.WinDLL('kernel32').LocalFree
    free.argtypes, free.restype = [ctypes.c_void_p], ctypes.c_void_p
    try:
        return ctypes.string_at(result.data, result.size)
    finally:
        ctypes.memset(result.data, 0, result.size)
        free(result.data)


class ThinkingCache:
    def __init__(self, ttl=7 * 86400, max_entries=8192, max_bytes=64 * 1024 * 1024, clock=time.time, *, path=None):
        if (ttl == -1) != (path is not None):
            raise ValueError('Persistent mode requires a private cache path and ttl=-1.')
        self.ttl, self.path, self.clock = ttl, path, clock
        self.max_entries, self.max_bytes = max_entries, max_bytes
        self.lock, self.db = threading.Lock(), None

    def _open(self):
        if self.db is None:
            if self.path is not None:
                self.path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(self.path or ':memory:', timeout=1, check_same_thread=False)
            try:
                conn.execute('CREATE TABLE IF NOT EXISTS continuation_v1 '
                             '(key BLOB PRIMARY KEY, digest BLOB NOT NULL, payload BLOB NOT NULL, touched REAL NOT NULL)')
                conn.execute('CREATE INDEX IF NOT EXISTS continuation_age ON continuation_v1(touched)')
            except BaseException:
                conn.close()
                raise
            self.db = conn
        return self.db

    def close(self):
        with self.lock:
            if self.db is not None:
                self.db.close()
                self.db = None

    @contextmanager
    def batch(self):
        with self.lock, self._open() as conn:
            now = self.clock()
            if self.ttl > 0:
                conn.execute('DELETE FROM continuation_v1 WHERE touched <= ?', (now - self.ttl,))
            yield conn, now
            count, size = conn.execute('SELECT count(*), coalesce(sum(length(payload)),0) FROM continuation_v1').fetchone()
            if count > self.max_entries or size > self.max_bytes:
                evict = []
                for key, length in conn.execute('SELECT key,length(payload) FROM continuation_v1 ORDER BY touched,rowid'):
                    evict.append((key,))
                    count, size = count - 1, size - length
                    if count <= self.max_entries and size <= self.max_bytes:
                        break
                conn.executemany('DELETE FROM continuation_v1 WHERE key=?', evict)

    def exchange(self, conn, now, key, blocks):
        if blocks:
            raw = json.dumps(blocks, separators=(',', ':')).encode('ascii')
            if len(raw) > self.max_bytes:
                conn.execute('DELETE FROM continuation_v1 WHERE key=?', (key,))
                return None
            digest = hashlib.sha256(raw).digest()
            if conn.execute('UPDATE continuation_v1 SET touched=? WHERE key=? AND digest=?',
                            (now, key, digest)).rowcount:
                return None
            payload = _protect(raw, key) if self.path is not None else raw
            if len(payload) <= self.max_bytes:
                conn.execute('INSERT OR REPLACE INTO continuation_v1 VALUES (?,?,?,?)', (key, digest, payload, now))
            else:
                conn.execute('DELETE FROM continuation_v1 WHERE key=?', (key,))
            return None
        row = conn.execute('SELECT payload FROM continuation_v1 WHERE key=?', (key,)).fetchone()
        if row is None:
            return None
        raw = _protect(row[0], key, decrypt=True) if self.path is not None else row[0]
        restored = json.loads(raw)
        conn.execute('UPDATE continuation_v1 SET touched=? WHERE key=?', (now, key))
        return restored