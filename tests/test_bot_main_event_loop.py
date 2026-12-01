"""Регрессия запуска бота без asyncio DeprecationWarning на Python 3.12+."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.bot.lifecycle import (
    LITEROUTER_MODEL_REFRESH_SECONDS,
    _acquire_process_lock,
    _ensure_lock_available,
    _restore_clarify_pending,
    _schedule_literouter_model_refresh,
    refresh_literouter_models_job,
)


def test_entrypoint_installs_event_loop_without_deprecation_warning():
    code = (
        "import asyncio, warnings\n"
        "from app.bot.__main__ import _install_event_loop\n"
        "warnings.simplefilter('error', DeprecationWarning)\n"
        "loop = _install_event_loop()\n"
        "assert asyncio.get_event_loop() is loop\n"
        "loop.close()\n"
    )
    result = subprocess.run(
        [sys.executable, "-W", "error::DeprecationWarning", "-c", code],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_restore_clarify_pending_skips_malformed_records():
    restored = _restore_clarify_pending({
        "-100:42": {"original": "вопрос"},
        "broken": {"original": "bad"},
        "-100:43": "broken",
    })

    assert restored == {(-100, 42): {"original": "вопрос"}}


def test_literouter_model_refresh_is_scheduled_hourly():
    captured = {}

    class JobQueue:
        def run_repeating(self, callback, **kwargs):
            captured["callback"] = callback
            captured.update(kwargs)
            return "job"

    application = SimpleNamespace(job_queue=JobQueue(), bot_data={})
    settings = SimpleNamespace(literouter_enabled=True, literouter_api_key="key")

    _schedule_literouter_model_refresh(application, settings)

    assert captured == {
        "callback": refresh_literouter_models_job,
        "interval": 3600,
        "first": 3600,
        "name": "literouter_models_refresh",
    }
    assert application.bot_data["literouter_models_job"] == "job"
    assert LITEROUTER_MODEL_REFRESH_SECONDS == 3600


@pytest.fixture()
def _reset_literouter_refresh_state():
    import app.bot.lifecycle as lifecycle

    lifecycle._literouter_refresh_last_failed = False
    yield
    lifecycle._literouter_refresh_last_failed = False


def _run_model_refresh(monkeypatch, *, current, refreshed=None, error=None):
    import asyncio

    import app.bot.lifecycle as lifecycle

    monkeypatch.setattr(lifecycle, "get_literouter_models", lambda settings: tuple(current))
    settings = SimpleNamespace(literouter_enabled=True, literouter_api_key="key")

    async def fake_refresh(settings):
        if error is not None:
            raise lifecycle.LiteRouterError(error)
        return tuple(refreshed if refreshed is not None else current)

    monkeypatch.setattr(lifecycle, "refresh_literouter_model_order", fake_refresh)
    asyncio.run(lifecycle._refresh_literouter_models(settings))


def test_model_refresh_set_unchanged_logs_nothing(monkeypatch, caplog, _reset_literouter_refresh_state):
    with caplog.at_level("DEBUG"):
        _run_model_refresh(monkeypatch, current=("a:free", "b:free"))

    assert "обновлён" not in caplog.text
    assert "Не удалось" not in caplog.text


def test_model_refresh_set_changed_logs_only_diff(monkeypatch, caplog, _reset_literouter_refresh_state):
    with caplog.at_level("INFO"):
        _run_model_refresh(
            monkeypatch,
            current=("a:free", "b:free"),
            refreshed=("b:free", "c:free"),
        )

    info_lines = [r.message for r in caplog.records if r.levelno == 20]
    assert len(info_lines) == 1
    assert "+ c:free" in info_lines[0]
    assert "- a:free" in info_lines[0]
    # Полный список моделей в INFO-лог (и в лог-группу) больше не пишется.
    assert "b:free, c:free" not in info_lines[0]


def test_model_refresh_failure_warns_once_until_recovery(monkeypatch, caplog, _reset_literouter_refresh_state):
    with caplog.at_level("WARNING"):
        _run_model_refresh(monkeypatch, current=("a:free",), error="timeout")
        _run_model_refresh(monkeypatch, current=("a:free",), error="timeout")
        assert len([r for r in caplog.records if r.levelno == 30]) == 1

        # Восстановление: без предупреждения, затем новая неудача снова пишет.
        _run_model_refresh(monkeypatch, current=("a:free",))
        assert len([r for r in caplog.records if r.levelno == 30]) == 1

        _run_model_refresh(monkeypatch, current=("a:free",), error="timeout")
        assert len([r for r in caplog.records if r.levelno == 30]) == 2


def test_lock_check_rejects_running_process(monkeypatch, tmp_path: Path):
    lock_path = tmp_path / "bot.lock"
    lock_path.write_text("123", encoding="utf-8")
    monkeypatch.setattr("app.bot.lifecycle._process_is_alive", lambda pid: True)

    with pytest.raises(RuntimeError, match="уже запущен"):
        _ensure_lock_available(lock_path)


def test_lock_check_allows_stale_or_malformed_lock(monkeypatch, tmp_path: Path):
    lock_path = tmp_path / "bot.lock"
    lock_path.write_text("not-a-pid", encoding="utf-8")
    _ensure_lock_available(lock_path)

    lock_path.write_text("123", encoding="utf-8")
    monkeypatch.setattr("app.bot.lifecycle._process_is_alive", lambda pid: False)
    _ensure_lock_available(lock_path)


def test_process_lock_rejects_second_process_and_releases_on_close(tmp_path: Path):
    lock_path = tmp_path / "bot.lock"
    first_fd = _acquire_process_lock(lock_path)
    try:
        with pytest.raises(RuntimeError, match="уже запущен"):
            _acquire_process_lock(lock_path)
    finally:
        import app.bot.lifecycle as lifecycle
        import os

        if lifecycle.fcntl is not None:
            lifecycle.fcntl.flock(first_fd, lifecycle.fcntl.LOCK_UN)
        os.close(first_fd)


def test_process_lock_has_non_posix_fallback(monkeypatch, tmp_path: Path):
    import app.bot.lifecycle as lifecycle
    import os

    lock_path = tmp_path / "bot.lock"
    monkeypatch.setattr(lifecycle, "fcntl", None)
    lock_fd = _acquire_process_lock(lock_path)
    try:
        assert lock_path.read_text(encoding="utf-8") == str(os.getpid())
    finally:
        os.close(lock_fd)


@pytest.mark.skipif(os.name != "nt", reason="Проверяет Windows-проверку PID")
def test_windows_process_probe_does_not_use_os_kill(monkeypatch):
    import app.bot.lifecycle as lifecycle

    monkeypatch.setattr(lifecycle.psutil, "pid_exists", lambda pid: True)
    monkeypatch.setattr(
        lifecycle.os,
        "kill",
        lambda *_args: (_ for _ in ()).throw(AssertionError("os.kill нельзя вызывать на Windows")),
    )

    assert lifecycle._process_is_alive(123) is True
