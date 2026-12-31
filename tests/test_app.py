import json
import io
import os
import ssl
import threading
import unittest
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime
from http.client import IncompleteRead
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import MagicMock, PropertyMock, patch
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs
from urllib.request import urlopen

from jsonschema import Draft202012Validator, FormatChecker

from phonebook.cache import ExtensionCache
from phonebook.config import Config
from phonebook.errors import ConfigurationError, UpstreamError
from phonebook.extensions import hidden_extensions, normalize_extensions, phone_contacts
from phonebook.freepbx import FreePBXClient
from phonebook.hackfed import Exchange, fetch_exchange
from phonebook.renderers import render_c60_phonebook, render_yealink_phonebook
from phonebook.server import EXTENSIONS_SCHEMA, create_server, make_handler


FORMATS = FormatChecker()


@FORMATS.checks("date-time", raises=ValueError)
def is_datetime(value):
    return isinstance(value, str) and datetime.fromisoformat(value).tzinfo is not None


EXTENSIONS_VALIDATOR = Draft202012Validator(EXTENSIONS_SCHEMA, format_checker=FORMATS)


def wait_for_refresh(cache):
    with cache._condition:
        if not cache._condition.wait_for(lambda: not cache._refreshing, timeout=3):
            raise AssertionError("Cache refresh did not finish")


def graphql_payload(records, status=True):
    return {"data": {"fetchAllExtensions": {"status": status, "extension": records}}}


def hackfed_payload(name="Hacker Embassy", prefix="+7509101"):
    return {"orgs": [
        {"orgId": "other", "name": "Another org", "exchanges": [{"id": "primary", "prefix": "+123"}]},
        {"orgId": "xkem", "name": name, "exchanges": [
            {"id": "second", "prefix": "44123"},
            {"id": "primary", "prefix": prefix},
        ]},
    ]}


class TLSConfigurationTests(unittest.TestCase):
    def config_from_env(self, **overrides):
        with patch.dict(os.environ, {
            "FREEPBX_API_URL": "https://pbx.example.test/admin/api/api/gql",
            "FREEPBX_CLIENT_ID": "test-client",
            "FREEPBX_CLIENT_SECRET": "test-secret",
            **overrides,
        }, clear=True):
            return Config.from_env()

    def test_verification_enabled_by_default(self):
        self.assertTrue(self.config_from_env().tls_verify)

    def test_environment_defaults_match_dataclass_defaults(self):
        config = self.config_from_env()
        self.assertEqual(config, Config(
            api_url=config.api_url,
            client_id=config.client_id,
            client_secret=config.client_secret,
        ))

    def test_log_level_defaults_to_info(self):
        self.assertEqual(self.config_from_env().log_level, "INFO")

    def test_log_level_is_read_and_uppercased(self):
        self.assertEqual(self.config_from_env(LOG_LEVEL="debug").log_level, "DEBUG")

    def test_uses_system_timezone(self):
        config = self.config_from_env(SITE_TIMEZONE="Europe/Berlin")
        with patch("phonebook.config.datetime") as clock:
            clock.now.return_value.astimezone.return_value.tzname.return_value = "+04"
            self.assertEqual(config.timezone, "+04")

    def test_hackfed_configuration_replaces_site_fields(self):
        config = self.config_from_env(SITE_NAME="Example", SITE_SLUG="ExampleSite")
        self.assertEqual(config.hackfed_org_id, "")
        self.assertEqual(config.hackfed_exchange_id, "primary")
        self.assertEqual(self.config_from_env(HACKFED_EXCHANGE_ID="   ").hackfed_exchange_id, "primary")
        self.assertEqual(self.config_from_env(HACKFED_ORG_ID="   ").hackfed_org_id, "")
        config = self.config_from_env(HACKFED_ORG_ID=" xkem ", HACKFED_EXCHANGE_ID=" second ")
        self.assertEqual(config.hackfed_org_id, "xkem")
        self.assertEqual(config.hackfed_exchange_id, "second")

    def test_hide_tag_is_opt_in_and_trimmed(self):
        self.assertEqual(self.config_from_env().phonebook_hide_tag, "")
        self.assertEqual(self.config_from_env(FREEPBX_PHONEBOOK_HIDE_TAG="  ").phonebook_hide_tag, "")
        self.assertEqual(
            self.config_from_env(FREEPBX_PHONEBOOK_HIDE_TAG=" [phonebook:hidden] ").phonebook_hide_tag,
            "[phonebook:hidden]",
        )

    def test_boolean_values(self):
        for raw in ("true", " TRUE "):
            with self.subTest(raw=raw):
                self.assertIs(self.config_from_env(FREEPBX_TLS_VERIFY=raw).tls_verify, True)
        for raw in ("false", " FALSE "):
            with self.subTest(raw=raw):
                self.assertIs(self.config_from_env(FREEPBX_TLS_VERIFY=raw).tls_verify, False)

    def test_client_passes_scoped_tls_context(self):
        for verify in (True, False):
            with self.subTest(verify=verify), patch("phonebook.freepbx.build_opener") as build:
                open_url = build.return_value.open
                config = self.config_from_env(FREEPBX_TLS_VERIFY=str(verify))
                client = FreePBXClient(config)
                response = MagicMock()
                response.read.side_effect = [
                    json.dumps({"access_token": "test-token", "token_type": "Bearer", "expires_in": 3600}).encode(),
                    json.dumps(graphql_payload([])).encode(),
                ]
                open_url.return_value.__enter__.return_value = response
                self.assertEqual(client.fetch_extensions(), [])
                context = build.call_args.args[0]._context
                self.assertEqual(context.check_hostname, verify)
                self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED if verify else ssl.CERT_NONE)
                self.assertEqual(open_url.call_args.kwargs["timeout"], config.request_timeout_seconds)
                request = open_url.call_args.args[0]
                self.assertEqual(request.full_url, config.api_url)
                self.assertEqual(request.get_header("Authorization"), "Bearer test-token")
                self.assertEqual(request.method, "POST")

    def test_disabled_verification_logs_warning(self):
        with self.assertLogs("phonebook", level="WARNING") as logs:
            FreePBXClient(self.config_from_env(FREEPBX_TLS_VERIFY="false"))
        self.assertIn("verification is disabled", logs.output[0])
        self.assertNotIn("test-token", logs.output[0])


class OAuthTests(unittest.TestCase):
    def setUp(self):
        self.config = Config(
            api_url="https://pbx.example.test/admin/api/api/gql",
            client_id="test-client", client_secret="test-secret&+=",
        )

    def response(self, payload):
        response = MagicMock()
        response.__enter__.return_value.read.return_value = json.dumps(payload).encode()
        return response

    def token(self, **overrides):
        return {"access_token": "test-access-token", "token_type": "Bearer", "expires_in": 100, **overrides}

    def test_environment_configuration(self):
        env = {
            "FREEPBX_API_URL": self.config.api_url,
            "FREEPBX_CLIENT_ID": "test-client",
            "FREEPBX_CLIENT_SECRET": "test-secret",
        }
        with patch.dict(os.environ, env, clear=True):
            config = Config.from_env()
        self.assertEqual(config.client_id, "test-client")
        self.assertEqual(config.client_secret, "test-secret")
        self.assertNotIn("test-secret", repr(config))
        for missing in ("FREEPBX_CLIENT_ID", "FREEPBX_CLIENT_SECRET"):
            incomplete = {k: v for k, v in env.items() if k != missing}
            incomplete["FREEPBX_API_KEY"] = "Bearer legacy-token"
            with self.subTest(missing=missing), patch.dict(os.environ, incomplete, clear=True):
                with self.assertRaises(ConfigurationError):
                    Config.from_env()
        for legacy_key in ("", "Bearer legacy-token"):
            with self.subTest(legacy_key=legacy_key), patch.dict(os.environ, {
                "FREEPBX_API_URL": self.config.api_url,
                "FREEPBX_API_KEY": legacy_key,
            }, clear=True):
                with self.assertRaisesRegex(ConfigurationError, "FREEPBX_CLIENT_ID and FREEPBX_CLIENT_SECRET"):
                    Config.from_env()

    def test_token_request_reuse_and_early_renewal(self):
        client = FreePBXClient(self.config)
        with patch.object(client._opener, "open") as open_url, patch("phonebook.freepbx.time.monotonic", return_value=100) as clock:
            open_url.side_effect = [
                self.response(self.token()), self.response(graphql_payload([])),
                self.response(graphql_payload([])),
                self.response(self.token(access_token="replacement")), self.response(graphql_payload([])),
            ]
            client.fetch_extensions()
            clock.return_value = 189
            client.fetch_extensions()
            self.assertEqual(open_url.call_count, 3)
            clock.return_value = 190
            client.fetch_extensions()
            calls = open_url.call_args_list
            token_request = calls[0].args[0]
            self.assertEqual(token_request.full_url, "https://pbx.example.test/admin/api/api/token")
            self.assertEqual(token_request.method, "POST")
            self.assertEqual(token_request.get_header("Content-type"), "application/x-www-form-urlencoded")
            self.assertIsNone(token_request.get_header("Authorization"))
            self.assertEqual(parse_qs(token_request.data.decode()), {
                "grant_type": ["client_credentials"], "client_id": ["test-client"],
                "client_secret": ["test-secret&+="], "scope": ["gql:core:read"],
            })
            self.assertEqual(calls[1].args[0].get_header("Authorization"), "Bearer test-access-token")
            self.assertEqual(calls[4].args[0].get_header("Authorization"), "Bearer replacement")
            self.assertEqual(calls[0].kwargs["timeout"], self.config.request_timeout_seconds)

    def test_invalid_token_responses(self):
        payloads = [None, [], {}, {"error": "invalid_client"}]
        payloads += [self.token(expires_in=value) for value in (None, True, 0, -1, "bad", "nan", "inf")]
        payloads += [self.token(access_token=value) for value in (None, "", "bad\r\ntoken", 123)]
        payloads += [self.token(token_type="Basic")]
        for payload in payloads:
            with self.subTest(payload=payload):
                client = FreePBXClient(self.config)
                with patch.object(client._opener, "open", return_value=self.response(payload)):
                    with self.assertRaisesRegex(UpstreamError, "invalid token response"):
                        client.fetch_extensions()
                    self.assertEqual(client._access_token, "")

    def test_token_failures_are_sanitized(self):
        for error in (
            HTTPError(self.config.api_url, 401, "test-secret", {}, io.BytesIO(b'test-secret')),
            URLError("test-secret"), TimeoutError("test-secret"),
        ):
            client = FreePBXClient(self.config)
            with self.subTest(error=type(error)), patch.object(client._opener, "open", side_effect=error):
                with self.assertRaises(UpstreamError) as caught:
                    client.fetch_extensions()
                self.assertIn("token endpoint", str(caught.exception))
                self.assertNotIn("test-secret", str(caught.exception))
        client = FreePBXClient(self.config)
        response = self.response({})
        response.__enter__.return_value.read.return_value = b'not JSON test-secret'
        with patch.object(client._opener, "open", return_value=response):
            with self.assertRaisesRegex(UpstreamError, "token endpoint returned invalid JSON"):
                client.fetch_extensions()

    def test_truncated_response_marks_cache_degraded_and_delays_retry(self):
        client = FreePBXClient(self.config)
        cache = ExtensionCache(client.fetch_extensions, ttl_seconds=60)
        truncated = self.response({})
        truncated.__enter__.return_value.read.side_effect = IncompleteRead(b"private", 10)
        with patch.object(client._opener, "open", side_effect=[
            self.response(self.token()), self.response(graphql_payload([{"extensionId": "101"}])), truncated,
        ]) as requests:
            first = cache.get()
            cache._expires_at = 0
            with self.assertLogs("phonebook", level="WARNING"):
                cache.get()
                wait_for_refresh(cache)
            self.assertEqual(cache.status()["status"], "degraded")
            self.assertEqual(cache.status()["last_error"], "could not reach FreePBX API")
            self.assertEqual(cache.get(), {**first, "stale": True})
            self.assertEqual(requests.call_count, 3)

    def test_unauthorized_api_invalidates_token(self):
        client = FreePBXClient(self.config)
        with patch.object(client._opener, "open") as open_url:
            open_url.side_effect = [
                self.response(self.token()),
                HTTPError(self.config.api_url, 401, "Unauthorized", {}, io.BytesIO()),
                self.response(self.token(access_token="replacement")), self.response(graphql_payload([])),
            ]
            with self.assertRaisesRegex(UpstreamError, "API returned HTTP 401"):
                client.fetch_extensions()
            self.assertEqual(client._token_expires_at, 0)
            self.assertEqual(client.fetch_extensions(), [])
            self.assertEqual(open_url.call_count, 4)


class VisibilityTests(unittest.TestCase):
    response = OAuthTests.response
    token = OAuthTests.token

    def setUp(self):
        self.config = Config(
            api_url="https://pbx.example.test/admin/api/api/gql",
            client_id="test-client", client_secret="test-secret",
            phonebook_hide_tag="[phonebook:hidden]",
        )

    def test_filters_using_userman_metadata_and_adds_read_scope(self):
        client = FreePBXClient(self.config)
        records = [
            {"extensionId": "00101", "user": {"name": "Hidden"}},
            {"extensionId": "102", "user": {"name": "Visible"}},
            {"extensionId": "103", "user": {"name": "No linked account"}},
        ]
        metadata = {
            "00101": {"id": "1", "username": "not-an-extension", "description": "Retired [PHONEBOOK:HIDDEN]"},
            "102": {"id": "2", "username": "alice", "description": None},
        }
        with patch.object(client._opener, "open", side_effect=[
            self.response(self.token()), self.response(graphql_payload(records)), self.response(metadata),
        ]) as open_url:
            self.assertEqual(client.fetch_extensions(), [
                {"extension": "102", "name": "Visible"},
                {"extension": "103", "name": "No linked account"},
            ])
        calls = open_url.call_args_list
        self.assertEqual(parse_qs(calls[0].args[0].data.decode())["scope"],
                         ["gql:core:read rest:userman:read"])
        request = calls[2].args[0]
        self.assertEqual(request.full_url, "https://pbx.example.test/admin/api/api/rest/userman/extensions")
        self.assertEqual(request.method, "GET")
        self.assertIsNone(request.data)
        self.assertEqual(request.get_header("Authorization"), "Bearer test-access-token")
        self.assertEqual(calls[2].kwargs["timeout"], self.config.request_timeout_seconds)

    def test_empty_metadata_and_literal_case_insensitive_tag(self):
        for payload in ({}, []):
            self.assertEqual(hidden_extensions(payload, "[hidden]"), set())
        metadata = {
            "101": {"description": "[HIDDEN]"},
            "102": {"description": "hidden"},
            "103": {"description": "[hidden-other]"},
            "104": {"description": ""},
            "105": {"description": None},
        }
        self.assertEqual(hidden_extensions(metadata, "[hidden]"), {"101"})
        self.assertEqual(hidden_extensions(metadata, ""), set())

    def test_invalid_or_unauthorized_metadata_fails_refresh(self):
        for payload in (None, False, [None], {"status": False, "message": "unauthorized"},
                        {"101": None}, {"101": {}}, {"101": {"description": []}}):
            with self.subTest(payload=payload):
                client = FreePBXClient(self.config)
                with patch.object(client._opener, "open", side_effect=[
                    self.response(self.token()), self.response(graphql_payload([])), self.response(payload),
                ]):
                    with self.assertRaisesRegex(UpstreamError, "invalid extension metadata"):
                        client.fetch_extensions()

    def test_metadata_http_failure_is_sanitized_and_invalidates_token(self):
        client = FreePBXClient(self.config)
        with patch.object(client._opener, "open", side_effect=[
            self.response(self.token()), self.response(graphql_payload([])),
            HTTPError(self.config.api_url, 401, "secret metadata", {}, io.BytesIO(b"secret metadata")),
        ]):
            with self.assertRaisesRegex(UpstreamError, "User Management API returned HTTP 401") as caught:
                client.fetch_extensions()
        self.assertNotIn("secret metadata", str(caught.exception))
        self.assertEqual(client._token_expires_at, 0)

    def test_metadata_failure_keeps_filtered_snapshot(self):
        client = FreePBXClient(self.config)
        records = [{"extensionId": "101"}, {"extensionId": "102"}]
        with patch.object(client._opener, "open", side_effect=[
            self.response(self.token()), self.response(graphql_payload(records)),
            self.response({"101": {"description": "[phonebook:hidden]"}}),
            self.response(graphql_payload(records)), self.response({"status": False}),
        ]):
            cache = ExtensionCache(client.fetch_extensions, 60)
            first = cache.get()
            cache._expires_at = 0
            stale = cache.get()
            wait_for_refresh(cache)
            self.assertTrue(cache.get()["stale"])
        self.assertEqual(first["extensions"], [{"extension": "102", "name": "102"}])
        self.assertTrue(stale["stale"])
        self.assertEqual(stale["extensions"], first["extensions"])


class HackfedTests(unittest.TestCase):
    response = OAuthTests.response
    token = OAuthTests.token

    def setUp(self):
        self.config = Config(
            api_url="https://pbx.example.test/admin/api/api/gql",
            client_id="test-client", client_secret="test-secret", tls_verify=False,
            host="127.0.0.1", port=0, hackfed_org_id="xkem", request_timeout_seconds=7,
        )

    def test_public_request_is_independent_of_freepbx_credentials_and_tls(self):
        with patch("phonebook.hackfed._opener.open", return_value=self.response(hackfed_payload())) as get:
            self.assertEqual(fetch_exchange(self.config), Exchange("Hacker Embassy", "primary", "+7509101"))
        request = get.call_args.args[0]
        self.assertEqual(request.full_url, "https://directory.hackfed.org/telephony.json")
        self.assertEqual(request.get_method(), "GET")
        self.assertIsNone(request.data)
        self.assertIsNone(request.get_header("Authorization"))
        self.assertEqual(request.get_header("User-agent"), "hackfed-phonebook")
        self.assertEqual(get.call_args.kwargs, {"timeout": 7})

    def test_directory_requires_https_before_sending_request(self):
        with patch("phonebook.hackfed.HACKFED_URL", "http://directory.hackfed.org/telephony.json"), patch(
            "phonebook.hackfed._opener.open",
        ) as get:
            with self.assertRaisesRegex(UpstreamError, "requires HTTPS"):
                fetch_exchange(self.config)
            get.assert_not_called()

    def test_directory_only_follows_same_origin_https_redirects(self):
        for target in ("http://directory.hackfed.org/new", "https://other.example.test/new"):
            redirect = MagicMock(code=302, msg="Found")
            redirect.info.return_value = {"location": target}
            with self.subTest(target=target), patch(
                "urllib.request.AbstractHTTPHandler.do_open", side_effect=[redirect],
            ) as send:
                with self.assertRaisesRegex(UpstreamError, "HTTP 302"):
                    fetch_exchange(self.config)
                send.assert_called_once()

        redirect = MagicMock(code=302, msg="Found")
        redirect.info.return_value = {"location": "/new"}
        directory = self.response(hackfed_payload())
        directory.code = 200
        with patch("urllib.request.AbstractHTTPHandler.do_open", side_effect=[redirect, directory]) as send:
            self.assertEqual(fetch_exchange(self.config).prefix, "+7509101")
            self.assertEqual(send.call_args.args[1].full_url, "https://directory.hackfed.org/new")

    def test_default_exchange_does_not_select_a_different_exchange(self):
        directory = hackfed_payload()
        directory["orgs"][1]["exchanges"].pop()
        with patch("phonebook.hackfed._opener.open", return_value=self.response(directory)):
            with self.assertRaises(UpstreamError):
                fetch_exchange(self.config)

    def test_missing_or_ambiguous_exchange_keeps_local_numbers(self):
        client = MagicMock()
        client.fetch_extensions.return_value = [{"extension": "001", "name": "Alice"}]
        for exchange_id in ("", "unknown"):
            config = replace(self.config, hackfed_exchange_id=exchange_id)
            with self.subTest(exchange_id=exchange_id), self.assertLogs("phonebook", level="WARNING"), patch(
                "phonebook.hackfed._opener.open", return_value=self.response(hackfed_payload()),
            ):
                payload = self.read_extensions(config, client)
                self.assertNotIn("exchange_id", payload)
                self.assertNotIn("prefix", payload)
                self.assertEqual(payload["extensions"], client.fetch_extensions.return_value)

    def test_rejects_missing_ambiguous_or_invalid_data(self):
        duplicate_org = hackfed_payload()
        duplicate_org["orgs"].append(duplicate_org["orgs"][1])
        duplicate_exchange = hackfed_payload()
        duplicate_exchange["orgs"][1]["exchanges"].append({"id": "primary", "prefix": "+1415"})
        for payload in (
            None, {}, {"orgs": [None]},
            *({"orgs": [{"orgId": "xkem", "name": "Example", "exchanges": records}]}
              for records in (None, [], [None], [{"id": " ", "prefix": "+7"}], [{"prefix": "+7"}])),
            {"orgs": hackfed_payload()["orgs"][:1]}, duplicate_org, duplicate_exchange,
            hackfed_payload(name="  "), hackfed_payload(prefix=None), hackfed_payload(prefix=123),
            hackfed_payload(prefix="+1*"), hackfed_payload(prefix="++123"), hackfed_payload(prefix="012"),
        ):
            with self.subTest(payload=payload), patch("phonebook.hackfed._opener.open", return_value=self.response(payload)):
                with self.assertRaises(UpstreamError):
                    fetch_exchange(self.config)

    def test_request_failures_are_sanitized(self):
        for error in (HTTPError("url", 503, "private", {}, io.BytesIO(b"private")), URLError("private"),
                      TimeoutError("private")):
            with self.subTest(error=error), patch("phonebook.hackfed._opener.open", side_effect=error):
                with self.assertRaises(UpstreamError) as caught:
                    fetch_exchange(self.config)
                self.assertNotIn("private", str(caught.exception))
        response = self.response({})
        response.__enter__.return_value.read.return_value = b"not JSON"
        with patch("phonebook.hackfed._opener.open", return_value=response):
            with self.assertRaisesRegex(UpstreamError, "invalid JSON"):
                fetch_exchange(self.config)

    def read_extensions(self, config, client):
        with create_server(config, client) as service:
            thread = threading.Thread(target=service.handle_request)
            thread.start()
            with urlopen(f"http://127.0.0.1:{service.server_port}/extensions") as response:
                payload = json.load(response)
            thread.join()
            EXTENSIONS_VALIDATOR.validate(payload)
            return payload

    def test_only_visible_extensions_are_listed_for_the_selected_exchange(self):
        config = replace(self.config, tls_verify=True, phonebook_hide_tag="[hidden]", hackfed_exchange_id="second")
        client = FreePBXClient(config)
        records = graphql_payload([{"extensionId": "001"}, {"extensionId": "102"}])
        with patch.object(client._opener, "open", side_effect=[
            self.response(self.token()), self.response(records),
            self.response({"102": {"description": "[hidden]"}}),
        ]) as pbx, patch("phonebook.hackfed._opener.open", return_value=self.response(hackfed_payload())):
            payload = self.read_extensions(config, client)
        self.assertEqual(pbx.call_count, 3)
        visible = [{"extension": "001", "name": "001"}]
        self.assertEqual(payload["exchange_id"], "second")
        self.assertEqual(payload["prefix"], "+44123")
        self.assertEqual(payload["extensions"], visible)
        self.assertNotIn("exchanges", payload)

    def test_blank_org_id_keeps_json_and_phone_directories_local(self):
        client = MagicMock()
        client.fetch_extensions.return_value = [{"extension": "001", "name": "Alice"}]
        config = replace(self.config, hackfed_org_id="")
        with patch("phonebook.hackfed._opener.open") as get, create_server(config, client) as service:
            thread = threading.Thread(target=service.serve_forever)
            thread.start()
            try:
                base_url = f"http://127.0.0.1:{service.server_port}"
                with urlopen(base_url + "/extensions") as response:
                    payload = json.load(response)
                EXTENSIONS_VALIDATOR.validate(payload)
                self.assertEqual(set(payload), {"$schema", "extensions", "updated_at", "stale", "timezone"})
                self.assertEqual(payload["extensions"], client.fetch_extensions.return_value)
                for path, selector in (("/yealink.xml", "DirectoryEntry/Telephone"),
                                       ("/poly/000000000000-directory.xml", "item_list/item/ct")):
                    with urlopen(base_url + path) as response:
                        self.assertEqual([n.text for n in ET.fromstring(response.read()).findall(selector)], ["001"])
            finally:
                service.shutdown()
                thread.join()
        get.assert_not_called()

    def test_flat_extensions_include_local_dial_strings_and_allow_empty_directory(self):
        client = MagicMock()
        for contacts in ([], [{"extension": number, "name": number} for number in ("001", "*123", "local")]):
            client.fetch_extensions.return_value = contacts
            with patch("phonebook.hackfed._opener.open", return_value=self.response(hackfed_payload())):
                payload = self.read_extensions(self.config, client)
            self.assertEqual(payload["extensions"], contacts)
            self.assertNotIn("exchanges", payload)
            self.assertEqual(payload["prefix"], "+7509101")


class NormalizeExtensionsTests(unittest.TestCase):
    def test_normalizes_nested_records_and_sorts_numerically(self):
        payload = graphql_payload([
            {"extensionId": "20", "user": {"name": "Twenty"}},
            {"extensionId": "3", "user": {"name": "Three"}},
            {"extensionId": "100", "user": {"name": "One Hundred"}},
        ])

        self.assertEqual(
            normalize_extensions(payload),
            [
                {"extension": "3", "name": "Three"},
                {"extension": "20", "name": "Twenty"},
                {"extension": "100", "name": "One Hundred"},
            ],
        )

    def test_rejects_other_response_paths(self):
        payload = {"result": {"phones": [{"number": 101, "name": "Alice"}]}}

        with self.assertRaisesRegex(UpstreamError, "expected path"):
            normalize_extensions(payload)

    def test_accepts_empty_extension_list(self):
        self.assertEqual(normalize_extensions(graphql_payload([])), [])

    def test_falls_back_to_extension_when_user_is_null(self):
        self.assertEqual(
            normalize_extensions(graphql_payload([{"extensionId": "101", "user": None}])),
            [{"extension": "101", "name": "101"}],
        )

    def test_rejects_graphql_errors_and_invalid_responses(self):
        for payload in (
            {"errors": [{"message": "Not authorized"}]},
            dict(graphql_payload([]), errors=[{"message": "Partial failure"}]),
            graphql_payload([], status=False),
            graphql_payload(None),
            graphql_payload({"items": []}),
            graphql_payload([None]),
            graphql_payload([{"extensionId": "²"}]),
            {"data": None},
        ):
            with self.subTest(payload=payload), self.assertRaises(UpstreamError):
                normalize_extensions(payload)


class PhoneContactTests(unittest.TestCase):
    def test_prefixes_only_local_numbers(self):
        contacts = [
            {"extension": "001", "name": "Alice"}, {"extension": "*12", "name": "Local"},
            {"extension": "+44123", "name": "Office"}, {"extension": "sip:desk@example.org", "name": "Desk"},
        ]
        self.assertEqual(phone_contacts(contacts, "+44"), [
            {"extension": "+44001", "name": "Alice"}, {"extension": "*12", "name": "Local"},
            {"extension": "+44123", "name": "Office"}, {"extension": "sip:desk@example.org", "name": "Desk"},
        ])
        self.assertEqual(phone_contacts(contacts, None), contacts)
        self.assertEqual(phone_contacts([], "+44"), [])

    def test_renderers_keep_first_contact_for_each_final_dial_string(self):
        contacts = phone_contacts([
            {"extension": "001", "name": "Alice"},
            {"extension": "+44\x00001", "name": "Invalid"},
            {"extension": "+44001", "name": "Duplicate"},
            {"extension": "002", "name": "Bob"},
        ], "+44")
        yealink = ET.fromstring(render_yealink_phonebook(contacts))
        with self.assertLogs("phonebook", level="WARNING"):
            poly = ET.fromstring(render_c60_phonebook(contacts))
        expected = [("Alice", "+44001"), ("Bob", "+44002")]
        self.assertEqual([(e.findtext("Name"), e.findtext("Telephone")) for e in yealink], expected)
        self.assertEqual([(e.findtext("fn"), e.findtext("ct")) for e in poly.findall("item_list/item")], expected)


class YealinkPhonebookTests(unittest.TestCase):
    def test_schema_utf8_and_escaping(self):
        records = [
            {"name": 'Álice & <Team> "Support"', "extension": "00101"},
            {"name": "IP phone", "extension": "302@192.168.2.121"},
            {"name": "SIP phone", "extension": "sip:301@example.test?a=1&b=2"},
        ]
        body = render_yealink_phonebook(records)
        self.assertTrue(body.startswith(b"<?xml"))
        self.assertFalse(body.startswith(b"\xef\xbb\xbf"))
        self.assertIn(b"&amp;", body)
        self.assertIn(b"&lt;Team&gt;", body)
        root = ET.fromstring(body)
        self.assertEqual(root.tag, "YealinkIPPhoneDirectory")
        self.assertEqual(len(root), len(records))
        for entry, record in zip(root, records):
            self.assertEqual(entry.tag, "DirectoryEntry")
            self.assertEqual([child.tag for child in entry], ["Name", "Telephone"])
            self.assertEqual(entry.findtext("Name"), record["name"])
            self.assertEqual(entry.findtext("Telephone"), record["extension"])

    def test_empty_directory(self):
        root = ET.fromstring(render_yealink_phonebook([]))
        self.assertEqual(root.tag, "YealinkIPPhoneDirectory")
        self.assertEqual(len(root), 0)

    def test_invalid_xml_characters_and_name_limit(self):
        body = render_yealink_phonebook([
            {"name": "A\x00\x01\ud800\ufffe" + "é" * 110, "extension": "10\x002"},
        ])
        entry = ET.fromstring(body)[0]
        self.assertEqual(entry.findtext("Name"), "A" + "é" * 98)
        self.assertEqual(entry.findtext("Telephone"), "102")


class C60PhonebookTests(unittest.TestCase):
    def test_schema_utf8_and_escaping(self):
        records = [
            {"name": 'Álice & <Team> "Support"', "extension": "00101"},
            {"name": "Helpdesk", "extension": "sip:301@example.test?a=1&b=2"},
        ]
        body = render_c60_phonebook(records)
        self.assertTrue(body.startswith(b"<?xml"))
        self.assertFalse(body.startswith(b"\xef\xbb\xbf"))
        self.assertIn(b"&amp;", body)
        self.assertIn(b"&lt;Team&gt;", body)
        root = ET.fromstring(body)
        self.assertEqual(root.tag, "directory")
        self.assertEqual([child.tag for child in root], ["item_list"])
        entries = root.find("item_list")
        self.assertEqual(len(entries), 2)
        for entry, record in zip(entries, records):
            self.assertEqual(entry.tag, "item")
            self.assertEqual([child.tag for child in entry], ["fn", "ln", "ct"])
            self.assertEqual(entry.findtext("ct"), record["extension"])
        self.assertEqual(entries[0].findtext("fn"), "Álice")
        self.assertEqual(entries[0].findtext("ln"), '& <Team> "Support"')
        self.assertEqual(entries[1].findtext("ln"), "")

    def test_empty_directory(self):
        root = ET.fromstring(render_c60_phonebook([]))
        self.assertEqual(root.tag, "directory")
        self.assertEqual(len(root.find("item_list")), 0)

    def test_name_byte_limits_and_invalid_xml_characters(self):
        body = render_c60_phonebook([
            {"name": "A\x00\x01\ud800\ufffe" + "é" * 30 + " " + "😀" * 20, "extension": "102"},
        ])
        entry = ET.fromstring(body).find("item_list/item")
        self.assertEqual(entry.findtext("fn"), "A" + "é" * 19)
        self.assertEqual(entry.findtext("ln"), "😀" * 10)
        for tag in ("fn", "ln"):
            self.assertLessEqual(len(entry.findtext(tag).encode("utf-8")), 40)

    def test_blank_name_falls_back_to_contact(self):
        entry = ET.fromstring(render_c60_phonebook([
            {"name": " \x00 ", "extension": "00102"},
        ])).find("item_list/item")
        self.assertEqual(entry.findtext("fn"), "00102")

    def test_invalid_and_duplicate_contacts_are_skipped_without_repair(self):
        records = [
            {"name": "Skip", "extension": value}
            for value in ("", "  ", "10\x002", "x" * 129)
        ] + [
            {"name": "First", "extension": "00102"},
            {"name": "Duplicate", "extension": "00102"},
            {"name": "Maximum", "extension": "é" * 128},
        ]
        with self.assertLogs("phonebook", level="WARNING") as logs:
            entries = ET.fromstring(render_c60_phonebook(records)).find("item_list")
        self.assertEqual([entry.findtext("ct") for entry in entries], ["00102", "é" * 128])
        self.assertEqual(entries[0].findtext("fn"), "First")
        self.assertIn("omitted 5 contacts", logs.output[0])

    def test_contact_limit_does_not_modify_other_outputs(self):
        records = [{"name": f"Contact {i}", "extension": str(i)} for i in range(501)]
        with self.assertLogs("phonebook", level="WARNING"):
            body = render_c60_phonebook(records)
        entries = ET.fromstring(body).find("item_list")
        self.assertEqual(len(entries), 500)
        self.assertEqual(entries[-1].findtext("ct"), "499")
        self.assertLessEqual(len(body), 4 * 1024 * 1024)
        self.assertEqual(len(records), 501)
        self.assertEqual(len(ET.fromstring(render_yealink_phonebook(records))), 501)

    def test_serialized_size_limit_includes_escaping_and_wrapper(self):
        record = {"name": "&" * 40, "extension": "&" * 128}
        one = render_c60_phonebook([record])
        records = [record, {"name": "Second", "extension": "102"}]
        with patch("phonebook.renderers.POLY_C60_MAX_BYTES", len(one)), self.assertLogs("phonebook", level="WARNING"):
            self.assertEqual(render_c60_phonebook(records), one)
        with patch("phonebook.renderers.POLY_C60_MAX_BYTES", len(one) - 1), self.assertLogs("phonebook", level="WARNING"):
            self.assertEqual(render_c60_phonebook(records), render_c60_phonebook([]))


class ExtensionCacheTests(unittest.TestCase):
    def test_snapshot_stores_one_flat_extension_list(self):
        contacts = [{"extension": "001", "name": "Alice"}]
        metadata = {"org_id": "xkem", "exchange_id": "second", "prefix": "+44123"}
        cache = ExtensionCache(lambda: contacts, 60, lambda: metadata)
        snapshot = cache.get()
        self.assertNotIn("exchanges", snapshot)
        self.assertEqual(snapshot["extensions"], contacts)
        self.assertEqual(snapshot["exchange_id"], "second")
        self.assertEqual(snapshot["prefix"], "+44123")
        self.assertEqual(cache.get(), snapshot)

    def test_initial_requests_share_one_fetch_without_blocking_health(self):
        started = threading.Event()
        release = threading.Event()

        def fetch():
            started.set()
            self.assertTrue(release.wait(5))
            return []

        cache = ExtensionCache(MagicMock(side_effect=fetch), ttl_seconds=60)
        with ThreadPoolExecutor(max_workers=3) as pool:
            first = pool.submit(cache.get)
            try:
                self.assertTrue(started.wait(2))
                second = pool.submit(cache.get)
                status = pool.submit(cache.status).result(timeout=2)
                self.assertFalse(status["has_snapshot"])
                self.assertFalse(second.done())
            finally:
                release.set()
            self.assertEqual(first.result(), second.result())
        cache.fetch.assert_called_once()
        self.assertEqual(cache.get()["extensions"], [])

    def test_initial_waiter_keeps_failure_even_if_retry_finishes_first(self):
        started = threading.Event()
        waiting = threading.Event()

        def first_fetch():
            started.set()
            self.assertTrue(waiting.wait(3))
            raise UpstreamError("initial failure")

        cache = ExtensionCache(first_fetch, ttl_seconds=60)
        wait = cache._condition.wait

        def wait_with_retry(timeout=None):
            waiting.set()
            self.assertTrue(wait(timeout=3))
            # Simulate a retry winning the lock before this caller wakes up.
            cache.fetch = MagicMock(return_value=[])
            cache.get()

        with ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(cache.get)
            self.assertTrue(started.wait(2))
            with patch.object(cache._condition, "wait", side_effect=wait_with_retry):
                with self.assertRaisesRegex(UpstreamError, "initial failure"):
                    cache.get()
            with self.assertRaisesRegex(UpstreamError, "initial failure"):
                first.result(timeout=2)
        self.assertEqual(cache.get()["extensions"], [])
        cache.fetch.assert_called_once()

    def test_unexpected_initial_metadata_error_is_sanitized_and_allows_retry(self):
        metadata = MagicMock(side_effect=[RuntimeError("private"), {"prefix": "+44"}])
        cache = ExtensionCache(lambda: [], 60, metadata)
        with self.assertLogs("phonebook", level="ERROR"), self.assertRaises(UpstreamError) as caught:
            cache.get()
        self.assertNotIn("private", str(caught.exception))
        self.assertFalse(cache.status()["has_snapshot"])
        self.assertEqual(cache.status()["status"], "degraded")
        self.assertEqual(cache.get()["prefix"], "+44")

    def test_first_request_after_long_idle_returns_refreshed_directory(self):
        fetch = MagicMock(side_effect=[[], [{"extension": "100", "name": "Alice"}]])
        metadata = MagicMock(side_effect=[{"prefix": "+44"}, {"prefix": "+33"}])
        cache = ExtensionCache(fetch, 60, metadata)
        with patch("phonebook.cache.time.monotonic", return_value=0) as clock:
            cache.get()
            clock.return_value = 661
            refreshed = cache.get()
            self.assertFalse(refreshed["stale"])
            self.assertEqual(refreshed["extensions"], [{"extension": "100", "name": "Alice"}])
            self.assertEqual(refreshed["prefix"], "+33")

    def test_request_waits_for_running_refresh_only_after_ten_minutes_stale(self):
        fetch = MagicMock(side_effect=[[{"extension": "100", "name": "Alice"}], []])
        cache = ExtensionCache(fetch, ttl_seconds=60)
        with patch("phonebook.cache.time.monotonic", return_value=0) as clock:
            first = cache.get()
            # Keep the background refresh from publishing until the second request waits.
            with cache._condition:
                clock.return_value = 660
                self.assertEqual(cache.get(), {**first, "stale": True})
                clock.return_value = 661
                refreshed = cache.get()
            self.assertFalse(refreshed["stale"])
            self.assertEqual(refreshed["extensions"], [])
            self.assertEqual(fetch.call_count, 2)

    def test_failed_refresh_delays_retry_without_resetting_stale_age(self):
        fetch = MagicMock(side_effect=[
            [{"extension": "100", "name": "Alice"}], UpstreamError("temporary failure"), [],
        ])
        cache = ExtensionCache(fetch, ttl_seconds=60)
        with patch("phonebook.cache.time.monotonic", return_value=0) as clock:
            first = cache.get()
            with self.assertLogs("phonebook", level="WARNING"), cache._condition:
                clock.return_value = 660
                cache.get()
                clock.return_value = 661
                stale = cache.get()
            self.assertEqual(stale, {**first, "stale": True})
            self.assertEqual(cache.status()["status"], "degraded")
            clock.return_value = 720
            self.assertEqual(cache.get(), stale)
            self.assertEqual(fetch.call_count, 2)
            clock.return_value = 721
            refreshed = cache.get()
            self.assertFalse(refreshed["stale"])
            self.assertEqual(refreshed["extensions"], [])
            self.assertEqual(cache.status()["status"], "ok")

    def test_unexpected_refresh_error_is_sanitized_and_delays_retry(self):
        fetch = MagicMock(side_effect=[[{"extension": "100", "name": "Alice"}], ValueError("private"), []])
        cache = ExtensionCache(fetch, ttl_seconds=60)
        with patch("phonebook.cache.time.monotonic", return_value=0) as clock:
            first = cache.get()
            clock.return_value = 60
            with self.assertLogs("phonebook", level="WARNING") as logs:
                cache.get()
                wait_for_refresh(cache)
            self.assertEqual(cache.status()["status"], "degraded")
            self.assertNotIn("private", cache.status()["last_error"])
            self.assertNotIn("private", " ".join(logs.output))
            clock.return_value = 119
            self.assertEqual(cache.get(), {**first, "stale": True})
            wait_for_refresh(cache)
            self.assertEqual(fetch.call_count, 2)
            clock.return_value = 120
            cache.get()
            wait_for_refresh(cache)
            self.assertEqual(fetch.call_count, 3)
            self.assertEqual(cache.status()["status"], "ok")
            self.assertEqual(cache.get()["extensions"], [])

    def test_failed_refresh_stays_stale_until_successful_retry(self):
        fetch = MagicMock(side_effect=[
            [{"extension": "100", "name": "Alice"}], UpstreamError("temporary failure"), [],
        ])
        cache = ExtensionCache(fetch, ttl_seconds=60)
        first = cache.get()
        cache._expires_at = 0
        stale = cache.get()
        wait_for_refresh(cache)
        self.assertEqual(stale, {**first, "stale": True})
        self.assertEqual(cache.get(), stale)
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(cache.status()["status"], "degraded")
        cache._expires_at = 0
        self.assertEqual(cache.get(), stale)
        wait_for_refresh(cache)
        recovered = cache.get()
        self.assertFalse(recovered["stale"])
        self.assertEqual(recovered["extensions"], [])
        self.assertEqual(cache.status()["status"], "ok")
        self.assertEqual(fetch.call_count, 3)


class ApiIntegrationTests(unittest.TestCase):
    response = OAuthTests.response

    def setUp(self):
        self.received_api_key = None
        self.received_authorization = None
        self.received_body = None
        self.received_content_type = None
        self.token_requests = []
        self.hackfed = self.enterContext(patch("phonebook.hackfed._opener.open", return_value=self.response(hackfed_payload())))
        self.records = [{"extensionId": "101", "user": {"name": "Bob"}}]
        self.redirect_token = False
        test_case = self

        class UpstreamHandler(BaseHTTPRequestHandler):
            def do_POST(self):
                if self.path == "/admin/api/api/token":
                    test_case.token_requests.append(parse_qs(
                        self.rfile.read(int(self.headers["Content-Length"])).decode()
                    ))
                    if test_case.redirect_token:
                        self.send_response(302)
                        self.send_header("Location", "/unexpected-redirect")
                        self.end_headers()
                        return
                    body = json.dumps({
                        "access_token": "integration-token", "token_type": "Bearer", "expires_in": 3600,
                    }).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                test_case.received_api_key = self.headers.get("X-API-Key")
                test_case.received_authorization = self.headers.get("Authorization")
                test_case.received_content_type = self.headers.get("Content-Type")
                request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                test_case.received_body = request
                body = json.dumps(graphql_payload(test_case.records)).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format, *args):
                pass

        self.upstream = ThreadingHTTPServer(("127.0.0.1", 0), UpstreamHandler)
        self.upstream_thread = threading.Thread(target=self.upstream.serve_forever)
        self.upstream_thread.start()

        with patch.dict(os.environ, {
            "FREEPBX_API_URL": f"http://127.0.0.1:{self.upstream.server_port}/admin/api/api/gql",
            "FREEPBX_API_KEY": "Bearer test-access-token",
            "FREEPBX_CLIENT_ID": "integration-client",
            "FREEPBX_CLIENT_SECRET": "integration-secret",
            "FREEPBX_API_KEY_HEADER": "X-API-Key",
            "FREEPBX_API_METHOD": "DELETE",
            "FREEPBX_API_BODY": "not JSON",
            "FREEPBX_EXTENSIONS_PATH": "result.phones",
            "HACKFED_ORG_ID": " xkem ",
            "HOST": "127.0.0.1",
        }, clear=True):
            config = Config.from_env()
        for field in ("api_key", "api_method", "api_body", "extensions_path", "api_key_header", "prefix"):
            self.assertFalse(hasattr(config, field))
        # A zero port selects an ephemeral port for the test server.
        config = Config(**{**vars(config), "port": 0})
        client = FreePBXClient(config)
        self.fetch_extensions = MagicMock(wraps=client.fetch_extensions)
        client.fetch_extensions = self.fetch_extensions
        with patch("phonebook.server.make_handler", wraps=make_handler) as handler:
            self.service = create_server(config, client)
        self.cache = handler.call_args.args[0]
        self.service_thread = threading.Thread(target=self.service.serve_forever)
        self.service_thread.start()

    def tearDown(self):
        self.service.shutdown()
        self.service.server_close()
        self.service_thread.join()
        self.upstream.shutdown()
        self.upstream.server_close()
        self.upstream_thread.join()

    def test_fixed_graphql_post_ignores_legacy_environment_overrides(self):
        with urlopen(
            f"http://127.0.0.1:{self.service.server_port}/extensions"
        ) as response:
            payload = json.load(response)

        self.assertEqual(response.status, 200)
        self.assertEqual(self.received_authorization, "Bearer integration-token")
        self.assertEqual(len(self.token_requests), 1)
        self.assertIsNone(self.received_api_key)
        self.assertEqual(self.received_content_type, "application/json")
        self.assertEqual(set(self.received_body), {"query"})
        self.assertEqual(
            " ".join(self.received_body["query"].split()),
            "query { fetchAllExtensions { status message extension { extensionId user { name } } } }",
        )
        self.assertEqual(
            payload["extensions"], [{"extension": "101", "name": "Bob"}]
        )
        self.assertFalse(payload["stale"])
        self.assertIsNotNone(payload["updated_at"])

    def test_extensions_schema_endpoint_does_not_fetch_upstream(self):
        with urlopen(f"http://127.0.0.1:{self.service.server_port}/extensions.schema.json") as response:
            self.assertEqual(response.headers.get_content_type(), "application/schema+json")
            body = response.read()
            self.assertEqual(int(response.headers["Content-Length"]), len(body))
            self.assertEqual(json.loads(body), EXTENSIONS_SCHEMA)
        self.fetch_extensions.assert_not_called()
        self.hackfed.assert_not_called()

    def test_extensions_schema(self):
        Draft202012Validator.check_schema(EXTENSIONS_SCHEMA)
        with urlopen(f"http://127.0.0.1:{self.service.server_port}/extensions") as response:
            snapshot = json.load(response)
        local = {key: snapshot[key] for key in ("$schema", "timezone", "updated_at", "stale", "extensions")}
        for key in local:
            with self.subTest(missing=key):
                self.assertFalse(EXTENSIONS_VALIDATOR.is_valid({k: v for k, v in local.items() if k != key}))
        for key in ("org_name", "exchange_id", "prefix"):
            with self.subTest(field=key):
                partial = {**local, key: snapshot[key]}
                self.assertFalse(EXTENSIONS_VALIDATOR.is_valid(partial))
                EXTENSIONS_VALIDATOR.validate({**partial, "org_id": snapshot["org_id"]})
        for fields in (
            {"$schema": "/unknown.json"},
            {"stale": 1}, {"updated_at": "today"}, {"updated_at": "2026-02-29T00:00:00Z"},
            {"prefix": "+012"}, {"prefix": "+7509101\n"}, {"internal": "private"},
            {"extensions": [{"extension": "001"}]},
            {"extensions": [{"extension": 1, "name": "Alice"}]},
            {"extensions": [{"extension": "001", "name": "Alice", "description": "private"}]},
        ):
            with self.subTest(fields=fields):
                self.assertFalse(EXTENSIONS_VALIDATOR.is_valid({**snapshot, **fields}))

    def test_extensions_only_publishes_schema_fields(self):
        expected = {"$schema": "/extensions.schema.json", **self.cache.get()}
        url = f"http://127.0.0.1:{self.service.server_port}/extensions"
        with self.assertNoLogs("phonebook", level="WARNING"), urlopen(url) as response:
            self.assertEqual(json.load(response), expected)
        snapshot = {
            **expected,
            "$schema": "/unknown.json",
            "internal": "private",
            "extensions": [{**expected["extensions"][0], "description": "private"}],
        }
        with patch.object(self.cache, "get", return_value=snapshot):
            with self.assertLogs("phonebook", level="WARNING") as logs, urlopen(url) as response:
                self.assertEqual(json.load(response), expected)
        self.assertEqual(len(logs.output), 1)
        self.assertIn("internal", logs.output[0])
        self.assertIn("extensions[].description", logs.output[0])
        self.assertNotIn("private", logs.output[0])
        self.assertIn("internal", snapshot)
        self.assertIn("description", snapshot["extensions"][0])

    def test_extensions_initial_failure(self):
        with patch.object(self.fetch_extensions, "side_effect", UpstreamError("temporary failure")):
            with self.assertRaises(HTTPError) as caught:
                urlopen(f"http://127.0.0.1:{self.service.server_port}/extensions")
            with caught.exception as response:
                self.assertEqual(response.code, 502)
                payload = json.load(response)
                Draft202012Validator(EXTENSIONS_SCHEMA["$defs"]["error"]).validate(payload)
                self.assertEqual(payload, {
                    "$schema": "/extensions.schema.json#/$defs/error",
                    "error": "temporary failure",
                })

    def test_extensions_preserves_metadata_on_stale_snapshots(self):
        url = f"http://127.0.0.1:{self.service.server_port}/extensions"
        extensions = [{"extension": "001", "name": "Alice"}]
        with patch.object(self.fetch_extensions, "side_effect", [
            extensions, UpstreamError("temporary failure"),
        ]), patch.object(
            Config, "timezone", new_callable=PropertyMock, return_value="+04"
        ) as timezone:
            with urlopen(url) as response:
                fresh = json.load(response)
            self.cache._expires_at = 0
            with urlopen(url) as response:
                stale = json.load(response)
            wait_for_refresh(self.cache)

        EXTENSIONS_VALIDATOR.validate(fresh)
        EXTENSIONS_VALIDATOR.validate(stale)
        self.assertTrue(fresh["updated_at"].endswith("Z"))
        self.assertEqual(fresh, {
            "$schema": "/extensions.schema.json",
            "org_name": "Hacker Embassy",
            "org_id": "xkem",
            "timezone": "+04",
            "updated_at": fresh["updated_at"],
            "stale": False,
            "exchange_id": "primary",
            "prefix": "+7509101",
            "extensions": extensions,
        })
        self.assertEqual(stale, {**fresh, "stale": True})
        timezone.assert_called_once_with()
        self.hackfed.assert_called_once()

    def test_slow_refresh_serves_previous_directory_and_health(self):
        base_url = f"http://127.0.0.1:{self.service.server_port}"
        with urlopen(base_url + "/extensions") as response:
            first = json.load(response)
        started = threading.Event()
        release = threading.Event()

        def slow_directory(*args, **kwargs):
            started.set()
            if not release.wait(5):
                raise TimeoutError
            return self.response(hackfed_payload(prefix="+44"))

        self.records = [{"extensionId": "002", "user": {"name": "Alice"}}]
        self.hackfed.side_effect = slow_directory
        self.cache._expires_at = 0
        try:
            with urlopen(base_url + "/extensions", timeout=2) as response:
                self.assertEqual(json.load(response), {**first, "stale": True})
            self.assertTrue(started.wait(2))
            with urlopen(base_url + "/health", timeout=2) as response:
                self.assertTrue(json.load(response)["has_snapshot"])
            for path, selector in (("/yealink.xml", "DirectoryEntry/Telephone"),
                                   ("/poly/000000000000-directory.xml", "item_list/item/ct")):
                with urlopen(base_url + path, timeout=2) as response:
                    self.assertEqual(ET.fromstring(response.read()).findtext(selector), "+7509101101")
            with urlopen(base_url + "/extensions", timeout=2) as response:
                self.assertEqual(json.load(response), {**first, "stale": True})
        finally:
            release.set()
            wait_for_refresh(self.cache)
        with urlopen(base_url + "/extensions") as response:
            refreshed = json.load(response)
        self.assertFalse(refreshed["stale"])
        self.assertEqual(refreshed["prefix"], "+44")
        self.assertEqual(refreshed["extensions"], [{"extension": "002", "name": "Alice"}])
        self.assertEqual(self.fetch_extensions.call_count, 2)
        self.assertEqual(self.hackfed.call_count, 2)

    @patch.object(Config, "timezone", new_callable=PropertyMock, side_effect=["+04", "+05"])
    def test_hackfed_failure_falls_back_to_local_contacts_and_retries_on_refresh(self, timezone):
        self.hackfed.side_effect = [URLError("unreachable"), self.response(hackfed_payload())]
        url = f"http://127.0.0.1:{self.service.server_port}/extensions"
        with self.assertLogs("phonebook", level="WARNING"), urlopen(url) as response:
            local = json.load(response)
        with urlopen(url) as response:
            self.assertEqual(json.load(response), local)
        self.cache._expires_at = 0
        with urlopen(url) as response:
            self.assertEqual(json.load(response), {**local, "stale": True})
        wait_for_refresh(self.cache)
        with urlopen(url) as response:
            refreshed = json.load(response)
        self.assertFalse(refreshed["stale"])
        self.assertEqual(local["org_id"], "xkem")
        self.assertEqual(local["timezone"], "+04")
        self.assertEqual(refreshed["timezone"], "+05")
        self.assertNotIn("org_name", local)
        self.assertNotIn("exchange_id", local)
        self.assertNotIn("prefix", local)
        self.assertEqual(local["extensions"], [{"extension": "101", "name": "Bob"}])
        self.assertEqual(refreshed["org_name"], "Hacker Embassy")
        self.assertEqual(refreshed["exchange_id"], "primary")
        self.assertEqual(refreshed["prefix"], "+7509101")
        self.assertEqual(self.hackfed.call_count, 2)

    def test_invalid_hackfed_response_removes_previous_prefix(self):
        self.records = [{"extensionId": "001", "user": {"name": "Alice"}}]
        self.hackfed.side_effect = [self.response(hackfed_payload()), self.response(hackfed_payload(prefix=None))]
        base_url = f"http://127.0.0.1:{self.service.server_port}"
        with urlopen(base_url + "/extensions") as response:
            first = json.load(response)
        self.assertEqual(first["prefix"], "+7509101")
        self.cache._expires_at = 0
        with self.assertLogs("phonebook", level="WARNING"):
            with urlopen(base_url + "/extensions") as response:
                self.assertEqual(json.load(response), {**first, "stale": True})
            wait_for_refresh(self.cache)
        with urlopen(base_url + "/extensions") as response:
            local = json.load(response)
        self.assertFalse(local["stale"])
        self.assertNotIn("exchange_id", local)
        self.assertNotIn("prefix", local)
        self.assertEqual(local["extensions"], [{"extension": "001", "name": "Alice"}])
        for path, selector in (("/yealink.xml", "DirectoryEntry/Telephone"),
                               ("/poly/000000000000-directory.xml", "item_list/item/ct")):
            with urlopen(base_url + path) as response:
                self.assertEqual([n.text for n in ET.fromstring(response.read()).findall(selector)], ["001"])

    def test_hackfed_metadata_and_flat_xml_share_cache(self):
        self.records = [
            {"extensionId": "102", "user": {"name": "Bob"}},
            {"extensionId": "001", "user": {"name": "Alice"}},
        ]
        base_url = f"http://127.0.0.1:{self.service.server_port}"
        with urlopen(base_url + "/extensions") as response:
            payload = json.load(response)
        self.assertEqual(payload["org_name"], "Hacker Embassy")
        contacts = [{"extension": "001", "name": "Alice"}, {"extension": "102", "name": "Bob"}]
        self.assertEqual(payload["extensions"], contacts)
        self.assertEqual(payload["exchange_id"], "primary")
        self.assertNotIn("exchanges", payload)
        for path, selector in (("/yealink.xml", "DirectoryEntry/Telephone"),
                               ("/poly/000000000000-directory.xml", "item_list/item/ct")):
            with urlopen(base_url + path) as response:
                numbers = ET.fromstring(response.read()).findall(selector)
            self.assertEqual([number.text for number in numbers], ["+7509101001", "+7509101102"])
        with urlopen(base_url + "/extensions") as response:
            self.assertEqual(json.load(response), payload)
        self.hackfed.assert_called_once()
        self.fetch_extensions.assert_called_once()

    def test_xml_endpoint_shares_json_cache(self):
        base_url = f"http://127.0.0.1:{self.service.server_port}"
        with urlopen(base_url + "/extensions") as response:
            snapshot = json.load(response)
        with urlopen(base_url + "/yealink.xml") as response:
            body = response.read()
            self.assertEqual(response.status, 200)
            self.assertEqual(response.headers["Content-Type"], "text/xml; charset=utf-8")
            self.assertEqual(int(response.headers["Content-Length"]), len(body))
        entry = ET.fromstring(body)[0]
        self.assertEqual(entry.findtext("Name"), snapshot["extensions"][0]["name"])
        self.assertEqual(entry.findtext("Telephone"), "+7509101101")
        self.assertEqual(len(self.token_requests), 1)
        self.assertEqual(self.fetch_extensions.call_count, 1)

    def test_xml_endpoint_serves_stale_contacts_on_failure(self):
        with patch.object(self.fetch_extensions, "side_effect", [
            [{"extension": "101", "name": "Bob"}], UpstreamError("temporary failure"),
        ]):
            url = f"http://127.0.0.1:{self.service.server_port}/yealink.xml"
            with urlopen(url) as response:
                first = response.read()
            self.cache._expires_at = 0
            with urlopen(url) as response:
                self.assertEqual(response.status, 200)
                self.assertEqual(response.read(), first)
            wait_for_refresh(self.cache)
            self.assertEqual(self.cache.status()["status"], "degraded")
            self.assertEqual(self.fetch_extensions.call_count, 2)

    def test_c60_endpoint_shares_cache_with_json_and_yealink(self):
        base_url = f"http://127.0.0.1:{self.service.server_port}"
        with urlopen(base_url + "/extensions") as response:
            snapshot = json.load(response)
        with urlopen(base_url + "/poly/000000000000-directory.xml") as response:
            body = response.read()
            self.assertEqual(response.status, 200)
            self.assertEqual(response.headers["Content-Type"], "text/xml; charset=utf-8")
            self.assertEqual(int(response.headers["Content-Length"]), len(body))
            entry = ET.fromstring(body).find("item_list/item")
            self.assertEqual(entry.findtext("fn"), snapshot["extensions"][0]["name"])
            self.assertEqual(entry.findtext("ct"), "+7509101101")
        with urlopen(base_url + "/yealink.xml") as response:
            self.assertEqual(response.status, 200)
        self.assertEqual(self.fetch_extensions.call_count, 1)
        self.assertEqual(len(self.token_requests), 1)

    def test_c60_endpoint_serves_stale_contacts(self):
        base_url = f"http://127.0.0.1:{self.service.server_port}"
        with patch.object(self.fetch_extensions, "side_effect", [
            [{"extension": "101", "name": "Bob"}], UpstreamError("temporary failure"),
        ]):
            with urlopen(base_url + "/poly/000000000000-directory.xml") as response:
                first = response.read()
            self.cache._expires_at = 0
            with urlopen(base_url + "/poly/000000000000-directory.xml") as response:
                self.assertEqual(response.status, 200)
                self.assertEqual(response.read(), first)
            wait_for_refresh(self.cache)
            self.assertEqual(self.cache.status()["status"], "degraded")
            self.assertEqual(self.fetch_extensions.call_count, 2)

    def test_c60_endpoint_initial_failure(self):
        with patch.object(self.fetch_extensions, "side_effect", UpstreamError("temporary failure")):
            with self.assertRaises(HTTPError) as caught:
                urlopen(f"http://127.0.0.1:{self.service.server_port}/poly/000000000000-directory.xml")
            with caught.exception as response:
                self.assertEqual(response.code, 502)
                self.assertEqual(response.headers["Content-Type"], "text/xml; charset=utf-8")
                root = ET.fromstring(response.read())
                self.assertEqual(root.tag, "directory")
                self.assertEqual(len(root.find("item_list")), 0)

    def test_removed_c60_alias_is_not_served(self):
        with self.assertRaises(HTTPError) as caught:
            urlopen(f"http://127.0.0.1:{self.service.server_port}/c60.xml")
        with caught.exception as response:
            self.assertEqual(response.code, 404)
        self.assertEqual(self.fetch_extensions.call_count, 0)

    def test_c60_personal_directory_is_not_served(self):
        with self.assertRaises(HTTPError) as caught:
            urlopen(f"http://127.0.0.1:{self.service.server_port}/poly/64167ff599d0-directory.xml")
        with caught.exception as response:
            self.assertEqual(response.code, 404)
        self.assertEqual(self.fetch_extensions.call_count, 0)

    def test_root_global_directory_is_reserved_for_other_providers(self):
        with self.assertRaises(HTTPError) as caught:
            urlopen(f"http://127.0.0.1:{self.service.server_port}/000000000000-directory.xml")
        with caught.exception as response:
            self.assertEqual(response.code, 404)
        self.assertEqual(self.fetch_extensions.call_count, 0)

    def test_xml_endpoint_initial_failure(self):
        with patch.object(self.fetch_extensions, "side_effect", UpstreamError("temporary failure")):
            with self.assertRaises(HTTPError) as caught:
                urlopen(f"http://127.0.0.1:{self.service.server_port}/yealink.xml")
        with caught.exception as response:
            self.assertEqual(response.code, 502)
            self.assertEqual(response.headers["Content-Type"], "text/xml; charset=utf-8")
            root = ET.fromstring(response.read())
            self.assertEqual(root.tag, "YealinkIPPhoneDirectory")
            self.assertEqual(len(root), 0)

    def test_oauth_flow_over_http(self):
        client = FreePBXClient(Config(
            api_url=f"http://127.0.0.1:{self.upstream.server_port}/admin/api/api/gql",
            client_id="integration-client", client_secret="integration-secret&+",
        ))
        for _ in range(2):
            self.assertEqual(client.fetch_extensions(), [{"extension": "101", "name": "Bob"}])
        self.assertEqual(len(self.token_requests), 1)
        self.assertEqual(self.token_requests[0]["client_secret"], ["integration-secret&+"])
        self.assertEqual(self.received_authorization, "Bearer integration-token")

    def test_token_redirect_is_rejected(self):
        self.redirect_token = True
        client = FreePBXClient(Config(
            api_url=f"http://127.0.0.1:{self.upstream.server_port}/admin/api/api/gql",
            client_id="integration-client", client_secret="integration-secret",
        ))
        with self.assertRaisesRegex(UpstreamError, "token endpoint returned HTTP 302"):
            client.fetch_extensions()

    def test_health_endpoint_does_not_fetch_upstream(self):
        with urlopen(f"http://127.0.0.1:{self.service.server_port}/health") as response:
            payload = json.load(response)

        self.assertEqual(response.status, 200)
        self.assertEqual(payload["status"], "ok")
        self.assertFalse(payload["has_snapshot"])
        self.hackfed.assert_not_called()
        self.assertIsNone(self.received_authorization)
        self.assertIsNone(self.received_api_key)


if __name__ == "__main__":
    unittest.main()
