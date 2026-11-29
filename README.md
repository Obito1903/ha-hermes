# Hermes for Home Assistant

A custom Home Assistant integration for connecting Assist to a
[Hermes Agent](https://hermes-agent.nousresearch.com/) gateway.

## Status

This project is in early development. The integration does not yet connect to
Hermes or provide a conversation agent, and setup intentionally aborts. It is
not ready to install or use. The streaming HTTP client is not yet connected to
the integration or verified against a live Hermes gateway.

The planned first milestone supports multiple conversation usages, each with
its own Hermes profile and optional model settings. Hermes controls Home
Assistant through its own MCP tools; this integration will not expose Home
Assistant tools to Hermes.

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
Installation and gateway setup instructions will be added when setup is ready.

## License

[Apache License 2.0](LICENSE).
