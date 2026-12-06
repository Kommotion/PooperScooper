import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@pytest.fixture(autouse=True)
def _isolate_error_alerts(monkeypatch: pytest.MonkeyPatch):
    """Prevent tests from reading real config.json or posting to real error webhooks."""
    from cogs.utils import error_alerts

    class _FakeAsyncWebhook:
        def __init__(self) -> None:
            self.calls: list[tuple[str, dict[str, str], dict[str, Any]]] = []

        async def __call__(
            self, url: str, headers: dict[str, str], payload: dict[str, Any]
        ) -> None:
            self.calls.append((url, headers, payload))

    class _FakeSyncWebhook:
        def __init__(self) -> None:
            self.calls: list[tuple[str, dict[str, str], dict[str, Any]]] = []

        def __call__(
            self, url: str, headers: dict[str, str], payload: dict[str, Any]
        ) -> None:
            self.calls.append((url, headers, payload))

    _fake_post_webhook = _FakeAsyncWebhook()
    _fake_post_webhook_sync = _FakeSyncWebhook()

    def _unconfigured_load_config(*args: Any, **kwargs: Any) -> SimpleNamespace:
        return SimpleNamespace(
            error_webhook_url="",
            error_webhook_key="",
            error_webhook_key_header="",
        )

    monkeypatch.setattr(error_alerts, "_post_webhook", _fake_post_webhook)
    monkeypatch.setattr(error_alerts, "_post_webhook_sync", _fake_post_webhook_sync)
    monkeypatch.setattr(error_alerts, "load_config", _unconfigured_load_config)

    original_excepthook = sys.excepthook
    try:
        yield
    finally:
        error_alerts.uninstall_excepthook()
        if sys.excepthook is error_alerts._excepthook_wrapper:
            sys.excepthook = original_excepthook
        error_alerts.get_reporter().reset_limits()
