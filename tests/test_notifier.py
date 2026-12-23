import pytest

from app.bot.notifier import TelegramNotifier


class _FakeResp:
    def read(self):
        return b"ok"

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


@pytest.mark.asyncio
async def test_notifier_disabled_no_http(monkeypatch):
    called = {"n": 0}

    def fake_urlopen(*args, **kwargs):
        called["n"] += 1
        return _FakeResp()

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    notifier = TelegramNotifier(token="t", chat_id="c", enabled=False)
    res = await notifier.send_message("hello")
    assert res.sent is False
    assert res.reason == "alerts_disabled"
    assert called["n"] == 0


@pytest.mark.asyncio
async def test_notifier_not_configured_no_http(monkeypatch):
    called = {"n": 0}

    def fake_urlopen(*args, **kwargs):
        called["n"] += 1
        return _FakeResp()

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    notifier = TelegramNotifier(token="", chat_id="", enabled=True)
    res = await notifier.send_message("hello")
    assert res.sent is False
    assert res.reason == "not_configured"
    assert called["n"] == 0


@pytest.mark.asyncio
async def test_notifier_configured_one_http_call(monkeypatch):
    calls = []

    def fake_urlopen(req, timeout=10):
        calls.append((req.full_url, req.data, timeout))
        return _FakeResp()

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    notifier = TelegramNotifier(token="TOKEN", chat_id="123", enabled=True)
    res = await notifier.send_message("hello")
    assert res.sent is True
    assert res.reason == "sent"
    assert len(calls) == 1
    assert calls[0][0] == "https://api.telegram.org/botTOKEN/sendMessage"
    assert b'"chat_id": "123"' in calls[0][1]
    assert b'"text": "hello"' in calls[0][1]
