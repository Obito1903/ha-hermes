# Hermes for Home Assistant

A custom Home Assistant integration for connecting Assist to a
[Hermes Agent](https://hermes-agent.nousresearch.com/) gateway.

## Status

This project is in early development. Gateway configuration and profile
allowlisting and conversation agents are implemented. A two-turn conversation
has been tested against a live Hermes gateway, but full Assist pipeline and
voice-device acceptance testing remains outstanding.

The first milestone supports multiple conversation usages, each with
its own Hermes profile and optional model settings. Hermes controls Home
Assistant through its own MCP tools; this integration does not expose Home
Assistant tools to Hermes.

## Gateway configuration

Enable the Hermes API server and profile multiplexing, and create a dedicated
restricted profile with its own API key. Configure its tools and permissions
in Hermes: this integration cannot restrict what a profile can do. In Home
Assistant, add Hermes and enter the gateway base URL, TLS verification setting,
profile name (suggested: `ha`), and profile API key. Setup checks gateway health
and authenticates the profile. Use HTTPS with certificate verification whenever
possible; HTTP sends the key unencrypted.

The integration's options allow additional profiles only after an explicit
security confirmation. Each requires its own key and may have broader access
than the restricted default. A rejected key can be updated through Home
Assistant's reauthentication flow, including when a conversation request
rejects the key.

Usages can be added to a gateway and configured with an allowlisted profile,
response style, instructions, timeouts, and optional provider and model
overrides. Choosing a non-default profile requires confirmation for each usage.
Provider and model choices come from Hermes when available; manual input is
also supported. Each conversation usage creates a conversation entity that
can be selected in an Assist pipeline. Task usages do not create entities yet.
Conversation history is kept by Hermes; only the new user turn and configured
instructions are sent. Sessions reset after the usage's idle timeout and when
the integration reloads. Home Assistant user, device area and local time are
included in the context when available.

To try the current development version, copy `custom_components/hermes` into
your Home Assistant configuration's `custom_components` directory, restart
Home Assistant, configure a gateway and add a conversation usage. Select the
resulting agent in an Assist pipeline. This is not yet a released HACS version.

Diagnostics downloads omit unknown configuration fields and redact gateway
URLs, profile names and keys, and usage instructions. Review the complete
Home Assistant diagnostics file before sharing it.

## Development

Use Python 3.14.2 or newer and install the development dependencies:

```shell
python -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements-dev.txt
python -m pytest
python -m ruff check .
python -m ruff format --check .
```

GitHub Actions also runs Home Assistant's hassfest and HACS validation.

## License

[Apache License 2.0](LICENSE).
