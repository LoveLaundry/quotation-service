"""/health verifies DB reachability (503 when down); /live stays cheap."""
import json

from quotation_service import main as quotation_main


async def test_live_is_cheap():
    assert await quotation_main.live() == {"status": "ok"}


async def test_health_ok(monkeypatch):
    monkeypatch.setattr(quotation_main, "_database_reachable", lambda: True)
    response = await quotation_main.health()
    assert response.status_code == 200
    body = json.loads(response.body)
    assert body["status"] == "ok"
    assert body["security"]["rate_limiting"] is True


async def test_health_degraded_returns_503(monkeypatch):
    monkeypatch.setattr(quotation_main, "_database_reachable", lambda: False)
    response = await quotation_main.health()
    assert response.status_code == 503
    body = json.loads(response.body)
    assert body["status"] == "degraded"
