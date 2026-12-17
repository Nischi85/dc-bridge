"""auto-sync retries a service once when it can't be reached (a container mid-restart)."""
import asyncio

import httpx

from dcbridge import poller


def _run(monkeypatch, outcomes):
    """Run _sync_with_retry against a fake sync that raises/returns per `outcomes`."""
    calls = []
    sleeps = []

    async def fake_sync(*args):
        calls.append(args)
        outcome = outcomes[len(calls) - 1]
        if isinstance(outcome, Exception):
            raise outcome

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(poller.asyncio, "sleep", fake_sleep)
    ok = asyncio.run(poller._sync_with_retry("sonarr", fake_sync, "cfg"))
    return ok, len(calls), sleeps


def test_success_needs_one_call(monkeypatch):
    assert _run(monkeypatch, [None]) == (True, 1, [])


def test_connect_error_then_success(monkeypatch):
    ok, calls, sleeps = _run(monkeypatch, [httpx.ConnectError("refused"), None])
    assert (ok, calls) == (True, 2)
    assert sleeps == [poller.AUTO_SYNC_RETRY_DELAY_SECONDS]


def test_still_unreachable_gives_up_after_one_retry(monkeypatch):
    err = httpx.ConnectError("refused")
    ok, calls, _ = _run(monkeypatch, [err, err])
    assert (ok, calls) == (False, 2)


def test_other_errors_are_not_retried(monkeypatch):
    ok, calls, sleeps = _run(monkeypatch, [ValueError("bad payload")])
    assert (ok, calls, sleeps) == (False, 1, [])
