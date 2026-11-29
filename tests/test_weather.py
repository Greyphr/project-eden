"""Weather tool: configuration gate, Open-Meteo calls, and what the model is told."""
import asyncio

import httpx
import pytest

from eden.agent import ChatAgent
from eden.config import Settings
from eden.egress import EgressClient
from eden.llm.router import LLMRouter
from eden.local_intents import format_result, match_intent
from eden.persona import build_system_prompt, build_unverified_prompt

FORECAST = {"current": {"time": "2026-11-29T12:00", "temperature_2m": 28.5, "weather_code": 61,
                        "wind_speed_10m": 12.0, "precipitation": 1.2}}
EXPECTED = {"time": "2026-11-29T12:00", "temperature_c": 28.5, "conditions": "light rain",
            "wind_kmh": 12.0, "precipitation_mm": 1.2}
HOME_ERROR = "Home location is not set. Add HOME_LAT and HOME_LON to .env."


def forecast_response():
    return httpx.Response(200, json=FORECAST)


def install(services, settings, handler):
    """Mock the one outbound client; the host allowlist stays exactly as it is in production."""
    services.http = EgressClient(settings.allowed_hosts, transport=httpx.MockTransport(handler))


def set_coords(settings, lat, lon):
    object.__setattr__(settings, "home_lat", lat)     # frozen Settings, tests only
    object.__setattr__(settings, "home_lon", lon)


@pytest.fixture
def home(settings):
    set_coords(settings, 6.5244, 3.3792)
    return settings


async def test_no_coordinates_is_an_actionable_tool_error(gateway, guest, services, settings):
    set_coords(settings, None, None)
    r = await gateway.invoke(guest, "get_weather", {}, channel="text")
    assert r.status == "error" and r.message == HOME_ERROR
    entry = next(e for e in services.audit.tail() if e["action"] == "tool.error")
    assert entry["detail"]["error_type"] == "ToolError"


async def test_home_forecast_success(gateway, owner, services, home):
    seen = []
    install(services, home, lambda req: (seen.append(req), forecast_response())[1])
    r = await gateway.invoke(owner, "get_weather", {}, channel="text")
    assert r.status == "ok" and r.data == EXPECTED
    assert seen[0].url.path == "/v1/forecast"
    assert seen[0].url.params["latitude"] == "6.5244" and seen[0].url.params["longitude"] == "3.3792"


async def test_timeout_is_retried_once(gateway, owner, services, home):
    calls = []

    def handler(req):
        calls.append(req)
        if len(calls) == 1:
            raise httpx.TimeoutException("slow")
        return forecast_response()

    install(services, home, handler)
    r = await gateway.invoke(owner, "get_weather", {}, channel="text")
    assert r.status == "ok" and r.data == EXPECTED and len(calls) == 2


async def test_forecast_http_500_is_a_tool_error(gateway, owner, services, home):
    install(services, home, lambda req: httpx.Response(500))
    r = await gateway.invoke(owner, "get_weather", {}, channel="text")
    assert r.status == "error" and r.message == "The weather service returned HTTP 500."


async def test_named_place_lookup(gateway, owner, services, home):
    seen = []

    def handler(req):
        seen.append(req)
        if req.url.host == "geocoding-api.open-meteo.com":
            return httpx.Response(200, json={"results": [{"latitude": 51.5, "longitude": -0.12}]})
        return forecast_response()

    install(services, home, handler)
    r = await gateway.invoke(owner, "get_weather", {"place": "London"}, channel="text")
    assert r.status == "ok" and r.data == EXPECTED
    assert seen[0].url.params["name"] == "London" and seen[0].url.params["count"] == "1"
    assert seen[1].url.params["latitude"] == "51.5"


async def test_unknown_place_is_a_tool_error(gateway, owner, services, home):
    calls = []
    install(services, home, lambda req: (calls.append(req), httpx.Response(200, json={"results": []}))[1])
    r = await gateway.invoke(owner, "get_weather", {"place": "Nowhere"}, channel="text")
    assert r.status == "error" and r.message == "I could not find that place."
    assert len(calls) == 1                                   # no forecast call for a place we cannot resolve


async def test_place_is_limited_to_80_chars(gateway, owner, services, home):
    r = await gateway.invoke(owner, "get_weather", {"place": "x" * 81}, channel="text")
    assert r.status == "denied" and "Expected:" in r.message


def test_weather_is_hidden_when_coordinates_are_unset(owner, services, settings, registry, gateway):
    set_coords(settings, None, None)
    assert "weather" not in build_system_prompt(owner, [], "Tester", "UTC", "text").lower()
    assert "weather" not in build_unverified_prompt("Tester", "UTC").lower()
    assert "get_weather" not in {d["name"] for d in registry.declarations("owner", services=services)}
    assert "weather" not in ChatAgent(services, registry, gateway, LLMRouter([])).system_prompt(owner, "text").lower()


def test_weather_is_offered_when_coordinates_are_set(owner, services, home, registry):
    assert "report the weather at home" in build_system_prompt(owner, [], "Tester", "UTC", "text",
                                                                weather_enabled=True)
    assert "the time and the weather" in build_unverified_prompt("Tester", "UTC", weather_enabled=True)
    assert "get_weather" in {d["name"] for d in registry.declarations("owner", services=services)}


def test_offline_intent_reports_the_tool_error(gateway, services, settings):
    set_coords(settings, None, None)
    user = services.users.create_user("off", "Offline", "guest", "correct horse battery")
    tool, args = match_intent("weather")
    result = asyncio.run(gateway.invoke(user, tool, args, channel="text"))
    assert tool == "get_weather"
    assert format_result(tool, result.data, result.message, result.status) == HOME_ERROR


def test_bad_home_lat_does_not_crash_settings_load(monkeypatch):
    monkeypatch.setenv("HOME_LAT", "not-a-number")
    monkeypatch.setenv("HOME_LON", " 3.3792 ")
    s = Settings.load()
    assert s.home_lat is None and s.home_lon == 3.3792
