import json
import faulthandler
import logging
import re
import sqlite3
import sys
import threading
import traceback
from datetime import datetime, timezone
from urllib.parse import urlsplit, urlunsplit

_write_lock = threading.RLock()
DEFAULT_ENABLED = True

_SECRET_KEY = (r'(?:password|passwd|pwd|(?:access[_-]?|refresh[_-]?|bot[_-]?)?token|'
               r'client[_-]?secret|api[_-]?key|authorization|cookie|session(?:[_-]?id)?|credentials?)')
_SECRET_VALUE = re.compile(
    r'''(["']?\b''' + _SECRET_KEY + r'''\b["']?\s*[:=]\s*)(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\s,;}\]]+)''',
    re.IGNORECASE)


def _safe_message(value):
    """Keep error details, without credentials, URL queries or frame locals."""
    try:
        text = str(value)
    except Exception:
        return '<exception message unavailable>'
    text = re.sub(r'(?im)\b(?:authorization|proxy-authorization|cookie|set-cookie)\s*:[^\r\n]+',
                  '[REDACTED HEADER]', text)
    text = _SECRET_VALUE.sub(r'\1[REDACTED]', text)
    text = re.sub(r'(?i)\bBearer\s+[^\s,;"\']+', 'Bearer [REDACTED]', text)
    text = re.sub(r'\b(?:mfa\.[\w-]{20,}|[\w-]{23,}\.[\w-]{6,}\.[\w-]{20,})\b',
                  '[REDACTED TOKEN]', text)

    def safe_url(match):
        raw = match.group(0)
        try:
            parts = urlsplit(raw)
            host = parts.netloc.rsplit('@', 1)[-1]
            path = re.sub(r'(/webhooks/[^/]+/)[^/]+', r'\1[REDACTED]', parts.path)
            return urlunsplit((parts.scheme, host, path,
                               '[REDACTED]' if parts.query else '',
                               '[REDACTED]' if parts.fragment else ''))
        except ValueError:
            return '[REDACTED URL]'

    text = re.sub(r'''https?://[^\s<>"']+''', safe_url, text)
    return text if len(text) <= 8192 else text[:8192] + ' [truncated]'


def _exception_details(exc):
    details = {'exception': type(exc).__name__, 'exception_module': type(exc).__module__,
               'message': _safe_message(exc),
               'stack': [f'{frame.filename}:{frame.lineno}:{frame.name}'
                         for frame in traceback.extract_tb(exc.__traceback__, limit=-12)]}
    for attribute, key in [('status', 'http_status'), ('code', 'discord_code'),
                           ('errno', 'errno'), ('winerror', 'winerror'),
                           ('sqlite_errorcode', 'sqlite_errorcode')]:
        value = getattr(exc, attribute, None)
        if type(value) is int:
            details[key] = value
    name = getattr(exc, 'sqlite_errorname', None)
    if isinstance(name, str) and re.fullmatch(r'SQLITE_[A-Z0-9_]+', name):
        details['sqlite_errorname'] = name
    return details

class Diagnostics:
    """Session diagnostics; the operational history lives separately in SQLite."""
    def __init__(self, store):
        self.store = store

    def enabled(self):
        session = getattr(self.store, 'diagnostic_session', None)
        return session.enabled if session else self.store.setting('diagnostics', DEFAULT_ENABLED)

    def record(self, event, **fields):
        try:
            with _write_lock:
                if not self.enabled():
                    return ""
                folder = self.store.root / "logs"
                folder.mkdir(exist_ok=True)
                row = {"at": datetime.now(timezone.utc).isoformat(), "event": event, **fields}
                with (folder / "diagnostics.jsonl").open("a", encoding="utf-8") as out:
                    out.write(json.dumps(row, ensure_ascii=False) + "\n")
            return ""
        except Exception as exc:
            return "診断ログを保存できません: " + str(exc)

    def error(self, event, exc=None, **fields):
        try:
            enabled = self.enabled()
        except Exception:
            return
        if not enabled:
            return
        if isinstance(exc, BaseException):
            fields.update(_exception_details(exc))
            seen = {id(exc)}
            cause = exc
            chain = []
            for _ in range(8):
                relation = 'cause' if cause.__cause__ is not None else 'context'
                cause = cause.__cause__ if cause.__cause__ is not None else (
                    None if cause.__suppress_context__ else cause.__context__)
                if cause is None or id(cause) in seen:
                    break
                seen.add(id(cause))
                chain.append({'relation': relation, **_exception_details(cause)})
            if chain:
                fields['exception_chain'] = chain
            if isinstance(exc, sqlite3.Error) or any(item['exception_module'] == 'sqlite3' for item in chain):
                database = getattr(self.store, 'db', None)
                if database is not None:
                    fields['database'] = str(database)
        elif isinstance(exc, str):
            fields['message'] = _safe_message(exc)
        self.record(event, level='error', **fields)


class ErrorHandler(logging.Handler):
    def __init__(self, diagnostics):
        super().__init__(logging.ERROR)
        self.diagnostics = diagnostics

    def emit(self, record):
        # Check the switch before formatting library messages or their arguments.
        try:
            if not self.diagnostics.enabled():
                return
        except Exception:
            return
        error = record.exc_info[1] if record.exc_info else record.getMessage()
        self.diagnostics.error('library_error', error,
                               logger=record.name, source=record.funcName, line=record.lineno)


class DiagnosticSession:
    """Enable error hooks for a single GUI session and reset logs once."""
    def __init__(self, store):
        self.store = store
        self.enabled = False
        self.started = False
        store.diagnostic_session = self
        self.log = Diagnostics(store)

    def configure(self, enabled):
        from PySide6.QtCore import qInstallMessageHandler

        with _write_lock:
            if enabled == self.enabled:
                return
            if not enabled:
                self.enabled = False
                for logger in self.loggers:
                    logger.removeHandler(self.handler)
                sys.excepthook = self.previous_hook
                threading.excepthook = self.previous_thread_hook
                qInstallMessageHandler(self.previous_qt_handler)
                faulthandler.disable()
                self.fatal.close()
                return
            folder = self.store.root / 'logs'
            folder.mkdir(exist_ok=True)
            if not self.started:
                (folder/'diagnostics.jsonl').write_text('',encoding='utf-8')
                (self.store.root/'startup.log').unlink(missing_ok=True)
            self.fatal = (folder/'fatal.log').open('a' if self.started else 'w',encoding='utf-8')
            faulthandler.enable(self.fatal, all_threads=True)
            self.previous_hook = sys.excepthook
            self.previous_thread_hook = threading.excepthook
            sys.excepthook = lambda _kind, error, _trace: self.log.error('unhandled_exception',error)
            threading.excepthook = lambda args: self.log.error('thread_exception',args.exc_value,thread=getattr(args.thread,'name',None))
            self.previous_qt_handler = qInstallMessageHandler(self.qt_message)
            self.handler = ErrorHandler(self.log)
            self.loggers = [logging.getLogger(name) for name in ('discord','aiohttp','asyncio')]
            for logger in self.loggers:
                logger.addHandler(self.handler)
            self.enabled = True
            self.started = True

    def qt_message(self, kind, context, message):
        if kind.name in {'QtCriticalMsg','QtFatalMsg'}:
            self.log.error('qt_error', message, severity=kind.name, source=context.file, line=context.line)
