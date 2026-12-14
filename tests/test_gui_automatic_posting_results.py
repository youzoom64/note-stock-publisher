from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from note_stock.store import JST, Store
from note_stock.commands import Commands
from note_stock.ui import MainWindow


@pytest.mark.parametrize('paused', [False, True])
@pytest.mark.parametrize('action,status', [
    ('edit', 'failed'), ('edit', 'draft'), ('save_note_draft', 'saved'),
    ('sync_articles', 'failed'), ('login', 'connected'), ('publish', 'failed'),
    ('verify', 'unknown'), ('edit', 'cancelled'),
])
def test_worker_result_preserves_timer_and_next_recurring_post(
        tmp_path, qt_application, monkeypatch, paused, action, status):
    store = Store(tmp_path)
    store.set_setting('account', 'tester')
    store.set_setting('account_verified', True)
    store.set_setting('paused', paused)
    store.set_setting('recurrence', {'days': list(range(7)), 'time': '09:00'})
    pid = store.create({'editor_kind': 'legacy', 'title': '次の定期投稿', 'body': '本文'})
    store.save(pid, '次の定期投稿', '本文', [], '', 'queued')
    store.checkpoint(pid, key='n123456789abc')
    window = MainWindow(store, offline=True)
    try:
        window.show()
        qt_application.processEvents()
        window.worker = SimpleNamespace(action=action, post=None, isRunning=lambda:False)
        assert window.timer.isActive()

        # Reproduce the GUI outcome signal that used to stop the timer on edit failure.
        window.worker_result(status, 'ブラウザーを閉じました', '')
        assert window.timer.isActive()
        assert store.setting('paused') is paused
        assert Commands(store, window).execute({'command':'status'})['result']['scheduler_active'] is True

        stamp = datetime(2030, 1, 1, 9, 0, tzinfo=JST).timestamp()
        monkeypatch.setattr('note_stock.store.now_ts', lambda:stamp)
        window.scheduler.last = stamp - 1
        publish = Mock()
        monkeypatch.setattr(window, 'start_worker', publish)
        window.timer.timeout.emit()
        if paused:
            publish.assert_not_called()
            assert store.get(pid)['status'] == 'queued'
        else:
            assert publish.call_count == 1
            assert publish.call_args.args[0] == 'publish'
            assert publish.call_args.args[1]['id'] == pid
            assert store.get(pid)['status'] == 'posting'
    finally:
        window.timer.stop()
        window.quitting = True
        window.close()
