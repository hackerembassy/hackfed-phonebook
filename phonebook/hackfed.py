from __future__ import annotations

import json
import re
from dataclasses import dataclass
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .config import Config
from .errors import UpstreamError


HACKFED_URL = "https://directory.hackfed.org/telephony.json"


class _DirectoryRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urlsplit(newurl)
        if target.scheme != "https" or target.netloc != urlsplit(HACKFED_URL).netloc:
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_opener = build_opener(_DirectoryRedirect())


@dataclass(frozen=True)
class Exchange:
    org_name: str
    exchange_id: str
    prefix: str


def fetch_exchange(config: Config) -> Exchange:
    # Keep FreePBX credentials and its optional TLS override scoped to the PBX.
    request = Request(HACKFED_URL, headers={"Accept": "application/json", "User-Agent": "hackfed-phonebook"})
    if request.type != "https":
        raise UpstreamError("Hackfed directory requires HTTPS")
    try:
        with _opener.open(request, timeout=config.request_timeout_seconds) as response:
            payload = json.load(response)
    except HTTPError as error:
        error.close()
        raise UpstreamError(f"Hackfed directory returned HTTP {error.code}") from None
    except (OSError, HTTPException):
        raise UpstreamError("Could not reach Hackfed directory") from None
    except (ValueError, RecursionError):
        raise UpstreamError("Hackfed directory returned invalid JSON") from None

    if not isinstance(payload, dict) or not isinstance(payload.get("orgs"), list):
        raise UpstreamError("Invalid Hackfed directory")
    matches = [org for org in payload["orgs"] if isinstance(org, dict) and org.get("orgId") == config.hackfed_org_id]
    if len(matches) != 1:
        raise UpstreamError(f"Expected exactly one Hackfed organization with orgId={config.hackfed_org_id}")
    org = matches[0]
    name = org.get("name")
    if not isinstance(name, str) or not name.strip():
        raise UpstreamError("Invalid Hackfed organization name")

    records = org.get("exchanges")
    if not isinstance(records, list) or not records:
        raise UpstreamError("Missing Hackfed exchanges")
    matches = [
        record for record in records
        if isinstance(record, dict) and record.get("id") == config.hackfed_exchange_id
    ]
    if len(matches) != 1:
        raise UpstreamError("Expected exactly one matching Hackfed exchange")
    prefix = matches[0].get("prefix")
    if not isinstance(prefix, str) or not re.fullmatch(r"\+?[1-9][0-9]*", prefix):
        raise UpstreamError("Invalid Hackfed exchange prefix")
    return Exchange(name.strip(), config.hackfed_exchange_id, "+" + prefix.removeprefix("+"))
