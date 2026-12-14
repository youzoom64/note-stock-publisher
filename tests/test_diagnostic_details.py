import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import Mock

from note_stock.diagnostics import Diagnostics, ErrorHandler
from note_stock.store import Store


def rows(store):
    return [json.loads(line) for line in (store.root/'logs'/'diagnostics.jsonl').read_text(encoding='utf-8').splitlines()]


def test_real_database_lock_records_message_stack_and_database(tmp_path):
    store = Store(tmp_path)
    # The running app caches this switch, so a DB error cannot prevent logging.
    store.diagnostic_session = SimpleNamespace(enabled=True)
    blocker = sqlite3.connect(store.db)
    reader = sqlite3.connect(store.db, timeout=0)
    try:
        blocker.execute('PRAGMA journal_mode=DELETE')
        blocker.execute('BEGIN EXCLUSIVE')
        try:
            reader.execute('SELECT value FROM settings')
        except sqlite3.OperationalError as exc:
            Diagnostics(store).error('automatic_posting_stopped', exc, action='scheduler')
            expected_code = getattr(exc, 'sqlite_errorcode', None)
        else:
            raise AssertionError('exclusive database lock was not reproduced')
    finally:
        reader.close()
        blocker.rollback()
        blocker.close()
    row = rows(store)[0]
    assert row['message'] == 'database is locked'
    assert row['exception'] == 'OperationalError'
    assert row['database'] == str(store.db)
    assert row['stack'][-1].endswith(':test_real_database_lock_records_message_stack_and_database')
    if expected_code is not None:
        assert row['sqlite_errorcode'] == expected_code
        assert row['sqlite_errorname'] == 'SQLITE_BUSY'


def test_cause_chain_and_os_error_codes_are_kept_without_frame_locals(tmp_path):
    store = Store(tmp_path)
    try:
        try:
            local_password = 'do-not-log-frame-locals'
            error = OSError(5, 'Input/output error', str(store.db))
            error.winerror = 1117
            raise error
        except OSError as exc:
            raise RuntimeError('read settings failed') from exc
    except RuntimeError as exc:
        Diagnostics(store).error('read_failed', exc)
    row = rows(store)[0]
    assert row['message'] == 'read settings failed'
    cause = row['exception_chain'][0]
    assert cause['relation'] == 'cause'
    assert cause['errno'] == 5 and cause['winerror'] == 1117
    assert 'Input/output error' in cause['message']
    assert local_password not in json.dumps(row)


def test_sqlite_codes_and_string_notifications(tmp_path):
    store = Store(tmp_path)
    error = sqlite3.OperationalError('disk I/O error')
    # These native attributes are available starting with Python 3.11.
    error.sqlite_errorcode = 10
    error.sqlite_errorname = 'SQLITE_IOERR'
    Diagnostics(store).error('db_failed', error)
    Diagnostics(store).error('gui_operation_error', '自動投稿を停止しました: disk I/O error')
    native, notification = rows(store)
    assert native['sqlite_errorcode'] == 10 and native['sqlite_errorname'] == 'SQLITE_IOERR'
    assert notification['message'] == '自動投稿を停止しました: disk I/O error'


def test_exception_credentials_are_redacted_including_nested_errors(tmp_path):
    store = Store(tmp_path)
    secrets = ['not-public-password', 'not-public-token', 'private-query',
               'private-user', 'private-pass', 'private-cookie', 'private-bearer', 'private-hook']
    try:
        try:
            raise ValueError('password="not-public-password" token=not-public-token '
                             'https://private-user:private-pass@example.com/page?code=private-query '
                             'https://discord.com/api/webhooks/123/private-hook')
        except ValueError as exc:
            raise RuntimeError('request failed\nCookie: session=private-cookie\nBearer private-bearer') from exc
    except RuntimeError as exc:
        Diagnostics(store).error('request_failed', exc)
    data = json.dumps(rows(store))
    assert all(secret not in data for secret in secrets)
    assert 'request failed' in data and 'example.com/page' in data and 'REDACTED' in data


def test_disabled_logging_does_not_format_or_create_files(tmp_path, monkeypatch):
    store = Store(tmp_path)
    store.set_setting('diagnostics', False)
    details = Mock(side_effect=AssertionError('disabled diagnostics collected details'))
    monkeypatch.setattr('note_stock.diagnostics._exception_details', details)
    Diagnostics(store).error('disabled', RuntimeError('not formatted'))
    details.assert_not_called()
    assert not (store.root/'logs').exists()
    store.set_setting('diagnostics', True)
    Diagnostics(store).error('enabled', 'first detail')
    original = (store.root/'logs'/'diagnostics.jsonl').read_bytes()
    store.set_setting('diagnostics', False)
    Diagnostics(store).error('disabled_again', 'second detail')
    assert (store.root/'logs'/'diagnostics.jsonl').read_bytes() == original


def test_scheduler_also_records_failure_to_save_stopped_state(tmp_path):
    from note_stock.ui import MainWindow
    store = Store(tmp_path)
    store.diagnostic_session = SimpleNamespace(enabled=True)
    store.set_setting = Mock(side_effect=sqlite3.OperationalError('disk I/O error'))
    screen = SimpleNamespace(quitting=False, dirty=False, pending_edit_id=None,
        busy=lambda:False, scheduler=SimpleNamespace(tick=Mock(side_effect=sqlite3.OperationalError('database is locked'))),
        timer=SimpleNamespace(stop=Mock()), store=store, refresh=Mock(), fail=Mock())
    MainWindow.tick(screen)
    first, second = rows(store)
    assert first['event'] == 'automatic_posting_stopped' and first['message'] == 'database is locked'
    assert second['event'] == 'automatic_posting_stop_state_failed' and second['message'] == 'disk I/O error'
    screen.timer.stop.assert_called_once()
    screen.fail.assert_called_once_with('自動投稿を停止しました: database is locked')


def test_library_error_keeps_safe_message_and_existing_http_codes(tmp_path):
    import logging
    store = Store(tmp_path)
    try:
        error = RuntimeError('request rejected: token=private-library-token')
        error.status, error.code = 400, 50035
        raise error
    except RuntimeError as exc:
        record = logging.LogRecord('discord', logging.ERROR, __file__, 1, 'unsafe body', (),
                                   (type(exc), exc, exc.__traceback__))
        ErrorHandler(Diagnostics(store)).emit(record)
    row = rows(store)[0]
    assert row['http_status'] == 400 and row['discord_code'] == 50035
    assert 'request rejected' in row['message'] and 'private-library-token' not in row['message']


def test_library_error_without_exception_keeps_message_but_does_not_format_when_disabled(tmp_path):
    import logging
    store = Store(tmp_path)
    handler = ErrorHandler(Diagnostics(store))
    record = logging.LogRecord('aiohttp', logging.ERROR, __file__, 1,
                               'request failed: token=%s', ('private-argument',), None)
    handler.emit(record)
    assert rows(store)[0]['message'] == 'request failed: token=[REDACTED]'
    store.set_setting('diagnostics', False)
    record.getMessage = Mock(side_effect=AssertionError('disabled logging formatted message'))
    handler.emit(record)
    record.getMessage.assert_not_called()
    assert len(rows(store)) == 1
