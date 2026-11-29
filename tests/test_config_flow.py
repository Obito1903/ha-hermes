"""Tests for gateway configuration and profile management."""

import asyncio
import json
from unittest.mock import patch

import pytest
from aiohttp import web
from homeassistant import data_entry_flow
from homeassistant.components import conversation
from homeassistant.components.diagnostics import REDACTED
from homeassistant.config_entries import SOURCE_USER, ConfigEntryState
from homeassistant.core import Context, HomeAssistant
from homeassistant.helpers import area_registry, device_registry, entity_registry
from homeassistant.helpers.chat_session import async_get_chat_session
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import MockConfigEntry

from custom_components.hermes.client import HermesTimeoutError
from custom_components.hermes.const import (
    CONF_BASE_URL,
    CONF_DEFAULT_PROFILE,
    CONF_MULTIPLEX_PROFILES,
    CONF_PROFILES,
    CONF_REAUTH_PROFILE,
)

pytestmark = pytest.mark.usefixtures("socket_enabled")


@pytest.fixture
async def gateway(aiohttp_server):
    """Provide an authenticated mock gateway with a base path."""
    state = {
        "keys": {"restricted": "restricted-key", "other": "other-key"},
        "requests": [],
        "health": {"status": "ok", "platform": "hermes-agent"},
        "capabilities": {
            "features": {"session_continuity_header": "X-Hermes-Session-Id"}
        },
        "health_status": 200,
        "capabilities_status": 200,
        "model_options_status": 200,
        "model_options": {
            "providers": [
                {"slug": "one", "models": ["one-model"]},
                {"slug": "two", "models": ["two-model"]},
            ]
        },
        "chat_requests": [],
        "chat_status": 200,
        "chat_events": [
            {"choices": [{"delta": {"content": "Hello "}, "finish_reason": None}]},
            {"choices": [{"delta": {"content": "there"}, "finish_reason": "stop"}]},
        ],
    }

    async def health(request):
        state["requests"].append((request.path, request.headers.get("Authorization")))
        return web.json_response(state["health"], status=state["health_status"])

    async def capabilities(request):
        auth = request.headers.get("Authorization")
        state["requests"].append((request.path, auth))
        if auth != f"Bearer {state['keys'].get(request.match_info['profile'])}":
            return web.Response(status=401)
        return web.json_response(
            state["capabilities"], status=state["capabilities_status"]
        )

    async def model_options(request):
        auth = request.headers.get("Authorization")
        state["requests"].append((request.path, auth))
        if auth != f"Bearer {state['keys'].get(request.match_info['profile'])}":
            return web.Response(status=401)
        return web.json_response(
            state["model_options"], status=state["model_options_status"]
        )

    async def chat(request):
        state["chat_requests"].append(
            {
                "profile": request.match_info["profile"],
                "authorization": request.headers.get("Authorization"),
                "session_id": request.headers["X-Hermes-Session-Id"],
                "session_key": request.headers["X-Hermes-Session-Key"],
                "idempotency": request.headers["Idempotency-Key"],
                "body": await request.json(),
            }
        )
        if state["chat_status"] != 200:
            return web.Response(status=state["chat_status"])
        body = "".join(
            f"data: {json.dumps(event)}\n\n" for event in state["chat_events"]
        )
        return web.Response(
            text=body + "data: [DONE]\n\n", content_type="text/event-stream"
        )

    app = web.Application()
    app.router.add_get("/prefix/health", health)
    app.router.add_get("/prefix/p/{profile}/v1/capabilities", capabilities)
    app.router.add_get("/prefix/p/{profile}/api/model/options", model_options)
    app.router.add_post("/prefix/p/{profile}/v1/chat/completions", chat)
    server = await aiohttp_server(app)
    state["url"] = str(server.make_url("/prefix"))
    return state


def user_input(gateway, **overrides):
    return {
        "base_url": gateway["url"],
        "verify_ssl": True,
        "multiplex_profiles": True,
        "name": "restricted",
        "api_key": "restricted-key",
    } | overrides


async def start_flow(hass):
    assert await async_setup_component(hass, "homeassistant", {})
    return await hass.config_entries.flow.async_init(
        "hermes", context={"source": SOURCE_USER}
    )


async def test_create_entry_and_reject_duplicate(hass: HomeAssistant, gateway) -> None:
    """Create one validated entry per normalized URL, including its default profile."""
    form = await start_flow(hass)
    assert form["type"] is data_entry_flow.FlowResultType.FORM
    result = await hass.config_entries.flow.async_configure(
        form["flow_id"], user_input(gateway, base_url=gateway["url"] + "/")
    )
    assert result["type"] is data_entry_flow.FlowResultType.CREATE_ENTRY
    entry = result["result"]
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert entry.unique_id == gateway["url"]
    assert entry.data == {
        CONF_BASE_URL: gateway["url"],
        "verify_ssl": True,
        CONF_MULTIPLEX_PROFILES: True,
        CONF_DEFAULT_PROFILE: "restricted",
        CONF_PROFILES: [{"name": "restricted", "api_key": "restricted-key"}],
    }
    assert (
        gateway["requests"]
        == [
            ("/prefix/health", None),
            ("/prefix/p/restricted/v1/capabilities", "Bearer restricted-key"),
        ]
        * 2
    )
    duplicate = await start_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        duplicate["flow_id"], user_input(gateway)
    )
    assert result["type"] is data_entry_flow.FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert len(gateway["requests"]) == 4


@pytest.mark.parametrize(
    ("overrides", "field", "error"),
    [
        ({"base_url": "https://user:secret@example.com"}, "base_url", "invalid_url"),
        ({"base_url": "http://example.com:bad"}, "base_url", "invalid_url"),
        ({"base_url": "https://example.com/?token=secret"}, "base_url", "invalid_url"),
        ({"name": "../other"}, "name", "invalid_profile"),
        ({"api_key": " \n"}, "api_key", "invalid_key"),
    ],
)
async def test_invalid_input_never_reaches_gateway(
    hass: HomeAssistant, gateway, overrides, field, error
) -> None:
    form = await start_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        form["flow_id"], user_input(gateway, **overrides)
    )
    assert result["errors"][field] == error
    assert not gateway["requests"]


@pytest.mark.parametrize(
    ("change", "error"),
    [
        ({"keys": {"restricted": "different"}}, "invalid_auth"),
        ({"health": {"status": "not-ready"}}, "invalid_response"),
        ({"capabilities": {"features": []}}, "invalid_response"),
        ({"capabilities_status": 503}, "invalid_response"),
        ({"health_status": 302}, "invalid_response"),
    ],
)
async def test_gateway_errors(hass: HomeAssistant, gateway, change, error) -> None:
    gateway.update(change)
    form = await start_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        form["flow_id"], user_input(gateway)
    )
    assert result["errors"] == {"base": error}
    assert not hass.config_entries.async_entries("hermes")


async def test_connection_and_timeout_errors(
    hass: HomeAssistant, gateway, unused_tcp_port
):
    form = await start_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        form["flow_id"],
        user_input(gateway, base_url=f"http://127.0.0.1:{unused_tcp_port}"),
    )
    assert result["errors"] == {"base": "cannot_connect"}
    with patch(
        "custom_components.hermes.config_flow.HermesClient.validate",
        side_effect=HermesTimeoutError("timeout"),
    ):
        result = await hass.config_entries.flow.async_configure(
            form["flow_id"], user_input(gateway)
        )
    assert result["errors"] == {"base": "timeout"}


async def make_entry(hass, gateway):
    assert await async_setup_component(hass, "homeassistant", {})
    entry = MockConfigEntry(
        domain="hermes",
        unique_id=gateway["url"],
        data={
            CONF_BASE_URL: gateway["url"],
            "verify_ssl": True,
            CONF_DEFAULT_PROFILE: "restricted",
            CONF_PROFILES: [{"name": "restricted", "api_key": "restricted-key"}],
        },
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    gateway["requests"].clear()
    return entry


async def test_add_profile_requires_confirmation(hass: HomeAssistant, gateway) -> None:
    entry = await make_entry(hass, gateway)
    form = await hass.config_entries.options.async_init(entry.entry_id)
    duplicate = await hass.config_entries.options.async_configure(
        form["flow_id"], {"name": "restricted", "api_key": "anything"}
    )
    assert duplicate["errors"] == {"name": "profile_exists"}
    confirm = await hass.config_entries.options.async_configure(
        form["flow_id"], {"name": "other", "api_key": "other-key"}
    )
    assert confirm["step_id"] == "confirm"
    assert confirm["description_placeholders"] == {"profile": "other"}
    assert not gateway["requests"]
    assert len(entry.data[CONF_PROFILES]) == 1
    result = await hass.config_entries.options.async_configure(confirm["flow_id"], {})
    assert result["type"] is data_entry_flow.FlowResultType.CREATE_ENTRY
    assert entry.data[CONF_PROFILES] == [
        {"name": "restricted", "api_key": "restricted-key"},
        {"name": "other", "api_key": "other-key"},
    ]
    assert gateway["requests"] == [
        ("/prefix/health", None),
        ("/prefix/p/other/v1/capabilities", "Bearer other-key"),
    ]


async def test_unapproved_or_invalid_profile_not_added(hass: HomeAssistant, gateway):
    entry = await make_entry(hass, gateway)
    form = await hass.config_entries.options.async_init(entry.entry_id)
    confirm = await hass.config_entries.options.async_configure(
        form["flow_id"], {"name": "other", "api_key": "wrong"}
    )
    result = await hass.config_entries.options.async_configure(confirm["flow_id"], {})
    assert result["errors"] == {"base": "invalid_auth"}
    assert result["step_id"] == "init"
    assert len(entry.data[CONF_PROFILES]) == 1
    confirm = await hass.config_entries.options.async_configure(
        result["flow_id"], {"name": "other", "api_key": "other-key"}
    )
    assert confirm["step_id"] == "confirm"
    result = await hass.config_entries.options.async_configure(confirm["flow_id"], {})
    assert result["type"] is data_entry_flow.FlowResultType.CREATE_ENTRY


async def test_reauth_updates_only_selected_profile(hass: HomeAssistant, gateway):
    entry = await make_entry(hass, gateway)
    hass.config_entries.async_update_entry(
        entry,
        data={
            **entry.data,
            CONF_PROFILES: [
                *entry.data[CONF_PROFILES],
                {"name": "other", "api_key": "old-key"},
            ],
        },
    )
    entry.async_start_reauth(hass, data={CONF_REAUTH_PROFILE: "other"})
    await hass.async_block_till_done()
    flows = hass.config_entries.flow.async_progress_by_handler("hermes")
    assert len(flows) == 1
    assert flows[0]["step_id"] == "reauth_confirm"
    result = await hass.config_entries.flow.async_configure(flows[0]["flow_id"])
    assert result["description_placeholders"]["profile"] == "other"
    invalid = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"api_key": "wrong"}
    )
    assert invalid["errors"] == {"base": "invalid_auth"}
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"api_key": "other-key"}
    )
    assert result["reason"] == "reauth_successful"
    await hass.async_block_till_done()
    assert entry.data[CONF_PROFILES] == [
        {"name": "restricted", "api_key": "restricted-key"},
        {"name": "other", "api_key": "other-key"},
    ]
    assert entry.state is ConfigEntryState.LOADED


async def test_default_profile_401_starts_reauth(hass: HomeAssistant, gateway):
    entry = await make_entry(hass, gateway)
    gateway["keys"]["restricted"] = "new-key"
    assert not await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_ERROR
    flows = hass.config_entries.flow.async_progress_by_handler("hermes")
    assert len(flows) == 1
    assert flows[0]["step_id"] == "reauth_confirm"
    result = await hass.config_entries.flow.async_configure(
        flows[0]["flow_id"], {"api_key": "new-key"}
    )
    assert result["reason"] == "reauth_successful"
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED


async def test_client_timeout_on_health(aiohttp_server):
    """Bound gateway validation requests with the configured timeout."""
    from aiohttp import ClientSession

    from custom_components.hermes.client import HermesClient

    async def slow_health(request):
        await asyncio.sleep(0.1)
        return web.json_response({"status": "ok"})

    app = web.Application()
    app.router.add_get("/health", slow_health)
    server = await aiohttp_server(app)
    async with ClientSession() as session:
        client = HermesClient(session, str(server.make_url("/")))
        with pytest.raises(HermesTimeoutError):
            await client.validate(profile="ha", api_key="key", timeout=0.01)


async def test_invalid_json_and_redirects_do_not_leak_keys(aiohttp_server):
    """Malformed responses and redirects fail without sending a key to another URL."""
    from aiohttp import ClientSession

    from custom_components.hermes.client import (
        HermesClient,
        HermesHTTPError,
        HermesProtocolError,
    )

    requests = []
    malformed = True

    async def health(request):
        return web.json_response({"status": "ok"})

    async def capabilities(request):
        requests.append(request.path)
        if malformed:
            return web.Response(text="{invalid", content_type="application/json")
        return web.Response(status=302, headers={"Location": "/other"})

    async def other(request):
        requests.append(request.path)
        return web.json_response({"features": {}})

    app = web.Application()
    app.router.add_get("/health", health)
    app.router.add_get("/p/ha/v1/capabilities", capabilities)
    app.router.add_get("/other", other)
    server = await aiohttp_server(app)
    async with ClientSession() as session:
        client = HermesClient(session, str(server.make_url("/")))
        with pytest.raises(HermesProtocolError):
            await client.validate(profile="ha", api_key="key", timeout=1)
        malformed = False
        with pytest.raises(HermesHTTPError):
            await client.validate(profile="ha", api_key="key", timeout=1)
    assert requests == ["/p/ha/v1/capabilities"] * 2


def usage_input(**overrides):
    return {
        "name": "Voice",
        "profile": "restricted",
        "kind": "conversation",
        "style": "speech",
        "timeout": 60,
        "session_idle": 300,
    } | overrides


async def start_usage(hass, entry):
    await hass.async_block_till_done()
    return await hass.config_entries.subentries.async_init(
        (entry.entry_id, "usage"), context={"source": "user"}
    )


async def test_usage_creation_uses_provider_specific_models(hass, gateway):
    """Use only allowlisted profiles and offer models from the chosen provider."""
    entry = await make_entry(hass, gateway)
    form = await start_usage(hass, entry)
    assert form["step_id"] == "init"
    provider = await hass.config_entries.subentries.async_configure(
        form["flow_id"],
        usage_input(reasoning_effort="low", instructions="Be concise."),
    )
    assert provider["step_id"] == "provider"
    assert gateway["requests"] == [
        ("/prefix/p/restricted/api/model/options", "Bearer restricted-key")
    ]
    selector = next(iter(provider["data_schema"].schema.values()))
    assert selector.config["options"] == ["one", "two"]
    model = await hass.config_entries.subentries.async_configure(
        provider["flow_id"], {"provider": "one"}
    )
    assert model["step_id"] == "model"
    selector = next(iter(model["data_schema"].schema.values()))
    assert selector.config["options"] == ["one-model"]
    assert selector.config["custom_value"]
    result = await hass.config_entries.subentries.async_configure(
        model["flow_id"], {"model": "custom-model"}
    )
    assert result["type"] is data_entry_flow.FlowResultType.CREATE_ENTRY
    usage = next(iter(entry.subentries.values()))
    assert usage.title == "Voice"
    assert usage.data == {
        "profile": "restricted",
        "kind": "conversation",
        "style": "speech",
        "reasoning_effort": "low",
        "instructions": "Be concise.",
        "timeout": 60,
        "session_idle": 300,
        "provider": "one",
        "model": "custom-model",
    }


@pytest.mark.parametrize(
    ("status", "response", "error"),
    [
        (404, {}, "discovery_unavailable"),
        (503, {}, "invalid_response"),
        (200, {"providers": "invalid"}, "invalid_response"),
    ],
)
async def test_model_discovery_failure_allows_manual_settings(
    hass, gateway, status, response, error
):
    entry = await make_entry(hass, gateway)
    gateway["model_options_status"] = status
    gateway["model_options"] = response
    form = await start_usage(hass, entry)
    provider = await hass.config_entries.subentries.async_configure(
        form["flow_id"], usage_input()
    )
    assert provider["errors"] == {"base": error}
    model = await hass.config_entries.subentries.async_configure(
        provider["flow_id"], {"provider": "manual-provider"}
    )
    result = await hass.config_entries.subentries.async_configure(
        model["flow_id"], {"model": "manual-model"}
    )
    assert result["type"] is data_entry_flow.FlowResultType.CREATE_ENTRY
    usage = next(iter(entry.subentries.values()))
    assert usage.data["provider"] == "manual-provider"
    assert usage.data["model"] == "manual-model"


async def test_extra_profile_requires_confirmation_per_usage(hass, gateway):
    entry = await make_entry(hass, gateway)
    hass.config_entries.async_update_entry(
        entry,
        data={
            **entry.data,
            CONF_PROFILES: [
                *entry.data[CONF_PROFILES],
                {"name": "other", "api_key": "other-key"},
            ],
        },
    )
    form = await start_usage(hass, entry)
    confirm = await hass.config_entries.subentries.async_configure(
        form["flow_id"], usage_input(profile="other")
    )
    assert confirm["step_id"] == "confirm"
    assert confirm["description_placeholders"]["profile"] == "other"
    assert not gateway["requests"]
    assert not entry.subentries
    provider = await hass.config_entries.subentries.async_configure(
        confirm["flow_id"], {}
    )
    assert provider["step_id"] == "provider"
    assert gateway["requests"] == [
        ("/prefix/p/other/api/model/options", "Bearer other-key")
    ]
    result = await hass.config_entries.subentries.async_configure(
        provider["flow_id"], {}
    )
    assert result["type"] is data_entry_flow.FlowResultType.CREATE_ENTRY
    assert next(iter(entry.subentries.values())).data["profile"] == "other"


async def test_removed_profile_cannot_be_used(hass, gateway):
    entry = await make_entry(hass, gateway)
    hass.config_entries.async_update_entry(
        entry,
        data={
            **entry.data,
            CONF_PROFILES: [
                *entry.data[CONF_PROFILES],
                {"name": "other", "api_key": "other-key"},
            ],
        },
    )
    form = await start_usage(hass, entry)
    confirm = await hass.config_entries.subentries.async_configure(
        form["flow_id"], usage_input(profile="other")
    )
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_PROFILES: entry.data[CONF_PROFILES][:1]}
    )
    result = await hass.config_entries.subentries.async_configure(
        confirm["flow_id"], {}
    )
    assert result["reason"] == "profile_not_allowed"
    assert not gateway["requests"]
    assert not entry.subentries


async def test_unallowlisted_profile_is_rejected_before_http(hass, gateway):
    entry = await make_entry(hass, gateway)
    form = await start_usage(hass, entry)
    with pytest.raises(data_entry_flow.InvalidData):
        await hass.config_entries.subentries.async_configure(
            form["flow_id"], usage_input(profile="not-allowed")
        )
    assert not gateway["requests"]
    assert not entry.subentries


async def test_profile_removed_after_discovery_cannot_be_saved(hass, gateway):
    entry = await make_entry(hass, gateway)
    form = await start_usage(hass, entry)
    provider = await hass.config_entries.subentries.async_configure(
        form["flow_id"], usage_input()
    )
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_PROFILES: []}
    )
    result = await hass.config_entries.subentries.async_configure(
        provider["flow_id"], {}
    )
    assert result["reason"] == "profile_not_allowed"
    assert not entry.subentries


async def test_model_discovery_401_reauthenticates_selected_profile(hass, gateway):
    entry = await make_entry(hass, gateway)
    hass.config_entries.async_update_entry(
        entry,
        data={
            **entry.data,
            CONF_PROFILES: [
                *entry.data[CONF_PROFILES],
                {"name": "other", "api_key": "old-key"},
            ],
        },
    )
    form = await start_usage(hass, entry)
    confirm = await hass.config_entries.subentries.async_configure(
        form["flow_id"], usage_input(profile="other")
    )
    result = await hass.config_entries.subentries.async_configure(
        confirm["flow_id"], {}
    )
    assert result["reason"] == "reauth_required"
    await hass.async_block_till_done()
    reauths = hass.config_entries.flow.async_progress_by_handler("hermes")
    assert len(reauths) == 1
    reauth = await hass.config_entries.flow.async_configure(reauths[0]["flow_id"])
    assert reauth["description_placeholders"]["profile"] == "other"
    assert not entry.subentries


async def test_usage_reconfigure_and_duplicate_name(hass, gateway):
    entry = await make_entry(hass, gateway)
    form = await start_usage(hass, entry)
    provider = await hass.config_entries.subentries.async_configure(
        form["flow_id"], usage_input()
    )
    await hass.config_entries.subentries.async_configure(provider["flow_id"], {})
    usage = next(iter(entry.subentries.values()))
    duplicate = await start_usage(hass, entry)
    result = await hass.config_entries.subentries.async_configure(
        duplicate["flow_id"], usage_input(name="voice")
    )
    assert result["errors"] == {"name": "name_exists"}
    reconfigure = await hass.config_entries.subentries.async_init(
        (entry.entry_id, "usage"),
        context={"source": "reconfigure", "subentry_id": usage.subentry_id},
    )
    provider = await hass.config_entries.subentries.async_configure(
        reconfigure["flow_id"], usage_input(name="Chat", style="rich", timeout=30)
    )
    result = await hass.config_entries.subentries.async_configure(
        provider["flow_id"], {}
    )
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()
    assert usage.title == "Chat"
    assert usage.data["style"] == "rich"
    assert usage.data["timeout"] == 30


async def test_profile_change_after_invalid_input_clears_old_model(hass, gateway):
    entry = await make_entry(hass, gateway)
    hass.config_entries.async_update_entry(
        entry,
        data={
            **entry.data,
            CONF_PROFILES: [
                *entry.data[CONF_PROFILES],
                {"name": "other", "api_key": "other-key"},
            ],
        },
    )
    form = await start_usage(hass, entry)
    provider = await hass.config_entries.subentries.async_configure(
        form["flow_id"], usage_input()
    )
    model = await hass.config_entries.subentries.async_configure(
        provider["flow_id"], {"provider": "one"}
    )
    await hass.config_entries.subentries.async_configure(
        model["flow_id"], {"model": "one-model"}
    )
    await hass.async_block_till_done()
    usage = next(iter(entry.subentries.values()))
    form = await hass.config_entries.subentries.async_init(
        (entry.entry_id, "usage"),
        context={"source": "reconfigure", "subentry_id": usage.subentry_id},
    )
    invalid = await hass.config_entries.subentries.async_configure(
        form["flow_id"], usage_input(name=" ", profile="other")
    )
    assert invalid["errors"] == {"name": "invalid_name"}
    confirm = await hass.config_entries.subentries.async_configure(
        form["flow_id"], usage_input(profile="other")
    )
    assert confirm["step_id"] == "confirm"
    provider = await hass.config_entries.subentries.async_configure(
        confirm["flow_id"], {}
    )
    provider_key = next(iter(provider["data_schema"].schema))
    assert (
        not provider_key.description
        or "suggested_value" not in provider_key.description
    )


async def create_usage(
    hass, entry, *, provider_name=None, model_name=None, **overrides
):
    """Create a usage through the UI and wait for its entity to load."""
    form = await start_usage(hass, entry)
    provider = await hass.config_entries.subentries.async_configure(
        form["flow_id"], usage_input(**overrides)
    )
    if provider["step_id"] == "confirm":
        provider = await hass.config_entries.subentries.async_configure(
            provider["flow_id"], {}
        )
    if provider_name:
        model = await hass.config_entries.subentries.async_configure(
            provider["flow_id"], {"provider": provider_name}
        )
        await hass.config_entries.subentries.async_configure(
            model["flow_id"], {"model": model_name}
        )
    else:
        await hass.config_entries.subentries.async_configure(provider["flow_id"], {})
    await hass.async_block_till_done()
    return next(
        subentry
        for subentry in entry.subentries.values()
        if subentry.title == overrides.get("name", "Voice")
    )


def usage_entity_id(hass, entry, usage):
    entities = entity_registry.async_entries_for_config_entry(
        entity_registry.async_get(hass), entry.entry_id
    )
    return next(
        entity.entity_id
        for entity in entities
        if entity.config_subentry_id == usage.subentry_id
    )


@pytest.fixture
async def single_gateway(aiohttp_server):
    """Provide the add-on's direct API without its dashboard or profile routes."""
    state = {"key": "restricted-key", "requests": [], "chat": [], "models": []}

    async def models(request):
        state["requests"].append((request.path, request.headers.get("Authorization")))
        if request.headers.get("Authorization") != f"Bearer {state['key']}":
            return web.Response(status=401)
        return web.json_response({"object": "list", "data": state["models"]})

    async def chat(request):
        state["requests"].append((request.path, request.headers.get("Authorization")))
        if request.headers.get("Authorization") != f"Bearer {state['key']}":
            return web.Response(status=401)
        state["chat"].append(
            {
                "body": await request.json(),
                "session_id": request.headers["X-Hermes-Session-Id"],
                "session_key": request.headers["X-Hermes-Session-Key"],
            }
        )
        return web.Response(
            body=(
                b'data: {"choices":[{"delta":{"content":"Hello"},'
                b'"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'
            ),
            content_type="text/event-stream",
        )

    app = web.Application()
    app.router.add_get("/prefix/v1/models", models)
    app.router.add_post("/prefix/v1/chat/completions", chat)
    server = await aiohttp_server(app)
    state["url"] = str(server.make_url("/prefix"))
    return state


async def test_single_profile_setup_conversation_and_reauth(hass, single_gateway):
    """Connect to the direct API, retain sessions and reauthenticate its key."""
    form = await start_flow(hass)
    invalid = await hass.config_entries.flow.async_configure(
        form["flow_id"],
        user_input(single_gateway, multiplex_profiles=False, api_key="wrong"),
    )
    assert invalid["errors"] == {"base": "invalid_auth"}
    result = await hass.config_entries.flow.async_configure(
        form["flow_id"], user_input(single_gateway, multiplex_profiles=False)
    )
    entry = result["result"]
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert entry.data[CONF_MULTIPLEX_PROFILES] is False
    assert single_gateway["requests"] == [
        ("/prefix/v1/models", "Bearer wrong"),
        ("/prefix/v1/models", "Bearer restricted-key"),
        ("/prefix/v1/models", "Bearer restricted-key"),
    ]

    options = await hass.config_entries.options.async_init(entry.entry_id)
    assert options["type"] is data_entry_flow.FlowResultType.ABORT
    assert options["reason"] == "single_profile"
    usage = await create_usage(
        hass, entry, provider_name="manual-provider", model_name="manual-model"
    )
    assert all(path == "/prefix/v1/models" for path, _ in single_gateway["requests"])
    agent_id = usage_entity_id(hass, entry, usage)
    first = await conversation.async_converse(
        hass, "Hello", None, Context(), language="en", agent_id=agent_id
    )
    assert first.response.speech["plain"]["speech"] == "Hello"
    assert single_gateway["chat"][0]["body"]["provider"] == "manual-provider"
    assert single_gateway["chat"][0]["body"]["model"] == "manual-model"
    await conversation.async_converse(
        hass,
        "Again",
        first.conversation_id,
        Context(),
        language="en",
        agent_id=agent_id,
    )
    assert (
        single_gateway["chat"][0]["session_id"]
        == single_gateway["chat"][1]["session_id"]
    )
    assert (
        single_gateway["chat"][0]["session_key"]
        == single_gateway["chat"][1]["session_key"]
    )
    assert (
        single_gateway["requests"][-2:]
        == [("/prefix/v1/chat/completions", "Bearer restricted-key")] * 2
    )

    single_gateway["key"] = "new-key"
    entry.async_start_reauth(hass, data={CONF_REAUTH_PROFILE: "restricted"})
    await hass.async_block_till_done()
    flows = hass.config_entries.flow.async_progress_by_handler("hermes")
    result = await hass.config_entries.flow.async_configure(
        flows[0]["flow_id"], {"api_key": "new-key"}
    )
    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_PROFILES][0]["api_key"] == "new-key"
    assert single_gateway["requests"][-1] == ("/prefix/v1/models", "Bearer new-key")


async def test_single_profile_rejects_malformed_models(hass, single_gateway):
    """A successful HTTP response must still contain a model list."""
    single_gateway["models"] = "not-a-list"
    form = await start_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        form["flow_id"], user_input(single_gateway, multiplex_profiles=False)
    )
    assert result["errors"] == {"base": "invalid_response"}


async def test_conversation_streaming_sessions_context_and_lifecycle(hass, gateway):
    """Stream through the HA agent, isolate sessions, and reload usage changes."""
    entry = await make_entry(hass, gateway)
    voice = await create_usage(
        hass,
        entry,
        provider_name="one",
        model_name="one-model",
        instructions="Be helpful.",
        reasoning_effort="low",
    )
    chat = await create_usage(hass, entry, name="Chat", style="rich")
    task = await create_usage(hass, entry, name="Task", kind="task")
    voice_id = usage_entity_id(hass, entry, voice)
    chat_id = usage_entity_id(hass, entry, chat)
    assert not [
        entity
        for entity in entity_registry.async_entries_for_config_entry(
            entity_registry.async_get(hass), entry.entry_id
        )
        if entity.config_subentry_id == task.subentry_id
    ]
    agent = conversation.async_get_agent(hass, voice_id)
    assert agent.supports_streaming
    assert agent.supported_languages == "*"

    user = await hass.auth.async_create_user("Alex")
    context = Context(user_id=user.id)
    area = area_registry.async_get(hass).async_create("Kitchen")
    device = device_registry.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={("test", "speaker")},
    )
    device_registry.async_get(hass).async_update_device(device.id, area_id=area.id)
    deltas = []
    with (
        async_get_chat_session(hass, None, context=context) as session,
        conversation.async_get_chat_log(
            hass,
            session,
            chat_log_delta_listener=lambda _log, delta: deltas.append(delta),
        ),
    ):
        first = await conversation.async_converse(
            hass,
            "Hello",
            session.conversation_id,
            context,
            language="en",
            agent_id=voice_id,
            device_id=device.id,
        )
    assert first.response.speech["plain"]["speech"] == "Hello there"
    assert [delta.get("content") for delta in deltas if delta.get("content")] == [
        "Hello ",
        "there",
    ]
    first_request = gateway["chat_requests"][-1]
    assert first_request["profile"] == "restricted"
    assert first_request["authorization"] == "Bearer restricted-key"
    body = first_request["body"]
    assert body["provider"] == "one"
    assert body["model"] == "one-model"
    assert body["model_options"] == {"reasoning_effort": "low"}
    assert body["messages"][-1] == {"role": "user", "content": "Hello"}
    system = body["messages"][0]["content"]
    assert all(
        text in system
        for text in ("Be helpful.", "Alex", "Kitchen", "local time", "no markdown")
    )
    assert "tools" not in body

    await conversation.async_converse(
        hass,
        "Follow up",
        first.conversation_id,
        context,
        language="en",
        agent_id=voice_id,
    )
    second = gateway["chat_requests"][-1]
    assert second["session_id"] == first_request["session_id"]
    assert second["session_key"] == first_request["session_key"]
    assert second["idempotency"] != first_request["idempotency"]
    assert second["body"]["messages"][-1] == {"role": "user", "content": "Follow up"}
    assert len(second["body"]["messages"]) == 2

    await conversation.async_converse(
        hass, "New", None, context, language="en", agent_id=voice_id
    )
    assert gateway["chat_requests"][-1]["session_id"] != first_request["session_id"]
    await conversation.async_converse(
        hass, "Other usage", None, context, language="en", agent_id=chat_id
    )
    assert gateway["chat_requests"][-1]["session_key"] != first_request["session_key"]
    await conversation.async_converse(
        hass,
        "Other caller",
        first.conversation_id,
        Context(),
        language="en",
        agent_id=voice_id,
    )
    assert gateway["chat_requests"][-1]["session_key"] != first_request["session_key"]
    agent = conversation.async_get_agent(hass, voice_id)
    agent._sessions = {
        key: (value[0], value[1] - 301) for key, value in agent._sessions.items()
    }
    await conversation.async_converse(
        hass,
        "After idle",
        first.conversation_id,
        context,
        language="en",
        agent_id=voice_id,
    )
    assert gateway["chat_requests"][-1]["session_id"] != first_request["session_id"]

    satellite = entity_registry.async_get(hass).async_get_or_create(
        "assist_satellite", "test", "satellite"
    )
    entity_registry.async_get(hass).async_update_entity(
        satellite.entity_id, area_id=area.id
    )
    await conversation.async_converse(
        hass,
        "Satellite",
        None,
        context,
        language="en",
        agent_id=voice_id,
        satellite_id=satellite.entity_id,
    )
    assert "Kitchen" in gateway["chat_requests"][-1]["body"]["messages"][0]["content"]

    hass.config_entries.async_update_subentry(
        entry, voice, data={**voice.data, "kind": "task"}
    )
    await hass.async_block_till_done()
    assert conversation.async_get_agent(hass, voice_id) is None
    hass.config_entries.async_remove_subentry(entry, chat.subentry_id)
    await hass.async_block_till_done()
    assert conversation.async_get_agent(hass, chat_id) is None


@pytest.mark.parametrize(
    ("status", "events", "expected"),
    [
        (401, [], "L'authentification Hermes"),
        (503, [], "Désolé"),
        (
            200,
            [
                {"choices": [{"delta": {"content": "Partial"}, "finish_reason": None}]},
                {
                    "choices": [{"delta": {}, "finish_reason": "error"}],
                    "error": {"message": "admission_conflict"},
                },
            ],
            "Désolé",
        ),
        (200, [{"choices": [{"delta": {}, "finish_reason": "stop"}]}], "Désolé"),
    ],
)
async def test_conversation_errors_are_localized_and_safe(
    hass, gateway, status, events, expected
):
    entry = await make_entry(hass, gateway)
    usage = await create_usage(hass, entry)
    agent_id = usage_entity_id(hass, entry, usage)
    gateway["chat_status"] = status
    gateway["chat_events"] = events
    context = Context()
    deltas = []
    with (
        async_get_chat_session(hass, None, context=context) as session,
        conversation.async_get_chat_log(
            hass,
            session,
            chat_log_delta_listener=lambda _log, delta: deltas.append(delta),
        ),
    ):
        result = await conversation.async_converse(
            hass,
            "Bonjour",
            session.conversation_id,
            context,
            language="fr",
            agent_id=agent_id,
        )
    assert result.response.speech["plain"]["speech"].startswith(expected)
    assert result.response.error_code == "unknown"
    assert deltas[-1]["content"].startswith(expected)
    if status == 401:
        await hass.async_block_till_done()
        flow = hass.config_entries.flow.async_progress_by_handler("hermes")[0]
        reauth = await hass.config_entries.flow.async_configure(flow["flow_id"])
        assert reauth["description_placeholders"]["profile"] == "restricted"


async def test_conversation_length_timeout_and_allowlist(hass, gateway):
    entry = await make_entry(hass, gateway)
    usage = await create_usage(hass, entry)
    agent_id = usage_entity_id(hass, entry, usage)
    gateway["chat_events"] = [
        {
            "choices": [{"delta": {"content": "Short"}, "finish_reason": "length"}],
            "error": {"message": "budget exhausted"},
        }
    ]
    result = await conversation.async_converse(
        hass, "Hello", None, Context(), language="en", agent_id=agent_id
    )
    assert result.response.speech["plain"]["speech"] == "Short"

    async def timeout(**kwargs):
        raise HermesTimeoutError("timeout")
        yield

    with patch.object(entry.runtime_data, "stream_chat", timeout):
        result = await conversation.async_converse(
            hass, "Hello", None, Context(), language="en", agent_id=agent_id
        )
    assert "too long" in result.response.speech["plain"]["speech"]
    count = len(gateway["chat_requests"])
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_PROFILES: []}
    )
    result = await conversation.async_converse(
        hass, "Hello", None, Context(), language="en", agent_id=agent_id
    )
    assert "not allowed" in result.response.speech["plain"]["speech"]
    assert len(gateway["chat_requests"]) == count


async def test_conversation_401_reauthenticates_selected_profile(hass, gateway):
    entry = await make_entry(hass, gateway)
    hass.config_entries.async_update_entry(
        entry,
        data={
            **entry.data,
            CONF_PROFILES: [
                *entry.data[CONF_PROFILES],
                {"name": "other", "api_key": "other-key"},
            ],
        },
    )
    usage = await create_usage(hass, entry, profile="other")
    gateway["chat_status"] = 401
    result = await conversation.async_converse(
        hass,
        "Hello",
        None,
        Context(),
        language="en",
        agent_id=usage_entity_id(hass, entry, usage),
    )
    assert result.response.error_code == "unknown"
    await hass.async_block_till_done()
    flow = hass.config_entries.flow.async_progress_by_handler("hermes")[0]
    reauth = await hass.config_entries.flow.async_configure(flow["flow_id"])
    assert reauth["description_placeholders"]["profile"] == "other"


async def test_diagnostics_download_redacts_sensitive_settings(
    hass, gateway, hass_client
):
    """The actual HA download must not disclose secrets or free-text instructions."""
    entry = await make_entry(hass, gateway)
    hass.config_entries.async_update_entry(
        entry,
        data={
            **entry.data,
            "future_token": "unknown-entry-secret",
            CONF_PROFILES: [
                *entry.data[CONF_PROFILES],
                {
                    "name": "other",
                    "api_key": "other-key",
                    "future_token": "nested-secret",
                },
            ],
        },
    )
    usage = await create_usage(
        hass,
        entry,
        provider_name="one",
        model_name="one-model",
        instructions="private prompt",
    )
    task_usage = await create_usage(hass, entry, name="Task", kind="task")
    hass.config_entries.async_update_subentry(
        entry, usage, data={**usage.data, "future_token": "unknown-usage-secret"}
    )
    hass.config_entries.async_update_subentry(
        entry, task_usage, data={**task_usage.data, "profile": "removed"}
    )
    await hass.async_block_till_done()
    assert await async_setup_component(hass, "diagnostics", {})
    await hass.async_block_till_done()
    client = await hass_client()
    response = await client.get(f"/api/diagnostics/config_entry/{entry.entry_id}")
    assert response.status == 200
    content = await response.text()
    for secret in (
        gateway["url"],
        "restricted-key",
        "other-key",
        "private prompt",
        "unknown-entry-secret",
        "nested-secret",
        "unknown-usage-secret",
    ):
        assert secret not in content
    diagnostics = json.loads(content)["data"]
    assert diagnostics["gateway"] == {
        "base_url": REDACTED,
        "verify_ssl": True,
        "default_profile": REDACTED,
        "profiles": [
            {"name": REDACTED, "api_key": REDACTED},
            {"name": REDACTED, "api_key": REDACTED},
        ],
    }
    voice, task = diagnostics["usages"]
    assert voice["profile_allowlisted"]
    assert voice["data"]["instructions"] == REDACTED
    assert voice["data"]["profile"] == REDACTED
    assert voice["data"]["provider"] == "one"
    assert voice["data"]["model"] == "one-model"
    assert task["data"]["kind"] == "task"
    assert not task["profile_allowlisted"]
    assert entry.data[CONF_PROFILES][0]["api_key"] == "restricted-key"
    assert usage.data["instructions"] == "private prompt"
