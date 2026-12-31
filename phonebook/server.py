from __future__ import annotations

import json
import logging
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from typing import Any

from .cache import ExtensionCache
from .config import Config
from .errors import ConfigurationError, UpstreamError
from .extensions import phone_contacts
from .freepbx import FreePBXClient
from .hackfed import fetch_exchange
from .renderers import render_c60_phonebook, render_yealink_phonebook


LOGGER = logging.getLogger("phonebook")
EXTENSIONS_SCHEMA_BODY = files("phonebook").joinpath("extensions.schema.json").read_bytes()
EXTENSIONS_SCHEMA = json.loads(EXTENSIONS_SCHEMA_BODY)
EXTENSIONS_SCHEMA_PATH = EXTENSIONS_SCHEMA["properties"]["$schema"]["const"]
EXTENSIONS_ERROR_SCHEMA_REF = EXTENSIONS_SCHEMA["$defs"]["error"]["properties"]["$schema"]["const"]


def _extensions_response(snapshot: dict[str, Any]) -> dict[str, Any]:
    fields = EXTENSIONS_SCHEMA["properties"]
    contact_fields = fields["extensions"]["items"]["properties"]
    payload = {key: value for key, value in snapshot.items() if key in fields}
    payload["$schema"] = EXTENSIONS_SCHEMA_PATH
    dropped = snapshot.keys() - payload.keys()
    payload["extensions"] = []
    for contact in snapshot["extensions"]:
        entry = {}
        for key, value in contact.items():
            if key in contact_fields:
                entry[key] = value
            else:
                dropped.add(f"extensions[].{key}")
        payload["extensions"].append(entry)
    if dropped:
        LOGGER.warning("fields outside the schema dropped: %s", sorted(dropped))
    return payload


def make_handler(cache: ExtensionCache) -> type[BaseHTTPRequestHandler]:
    xml_renderers = {
        "/yealink.xml": render_yealink_phonebook,
        "/poly/000000000000-directory.xml": render_c60_phonebook,
    }

    class PhonebookHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/extensions" or self.path in xml_renderers:
                renderer = xml_renderers.get(self.path)
                try:
                    snapshot = cache.get()
                    if renderer is not None:
                        contacts = phone_contacts(snapshot["extensions"], snapshot.get("prefix"))
                        self._send_body(200, renderer(contacts), "text/xml; charset=utf-8")
                    else:
                        self._send_json(200, _extensions_response(snapshot))
                except (ConfigurationError, UpstreamError) as error:
                    LOGGER.error("Unable to load phonebook: %s", error)
                    if renderer is not None:
                        # Signal failure rather than replace contacts with a fake error contact.
                        self._send_body(502, renderer([]), "text/xml; charset=utf-8")
                    else:
                        self._send_json(502, {"$schema": EXTENSIONS_ERROR_SCHEMA_REF, "error": str(error)})
            elif self.path == EXTENSIONS_SCHEMA_PATH:
                self._send_body(200, EXTENSIONS_SCHEMA_BODY, "application/schema+json")
            elif self.path == "/health":
                self._send_json(200, cache.status())
            else:
                self._send_json(404, {"error": "not found"})

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
            self._send_body(status, body, "application/json; charset=utf-8")

        def _send_body(self, status: int, body: bytes, content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            LOGGER.info("%s - %s", self.address_string(), format % args)

    return PhonebookHandler


def create_server(config: Config, client: FreePBXClient | None = None) -> ThreadingHTTPServer:
    api_client = client or FreePBXClient(config)

    def fetch_metadata() -> dict[str, str]:
        metadata = {"timezone": config.timezone}
        if not config.hackfed_org_id:
            return metadata
        metadata["org_id"] = config.hackfed_org_id
        try:
            exchange = fetch_exchange(config)
        except UpstreamError as error:
            LOGGER.warning("Using local extensions without Hackfed metadata: %s", error)
            return metadata
        return {
            **metadata,
            "org_name": exchange.org_name,
            "exchange_id": exchange.exchange_id,
            "prefix": exchange.prefix,
        }

    cache = ExtensionCache(api_client.fetch_extensions, config.cache_ttl_seconds, fetch_metadata)
    return ThreadingHTTPServer((config.host, config.port), make_handler(cache))
