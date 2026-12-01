"""Minimal Sophos Fusion (Central) API client: token, tenant/host discovery, find, list, delete.

Never logs the client secret, the access token or full request headers.
"""
from __future__ import annotations

import json
import logging
import random
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from urllib.parse import quote, urlencode

from .config import Config

log = logging.getLogger(__name__)

TOKEN_URL = "https://id.sophos.com/api/v2/oauth2/token"
WHOAMI_URL = "https://api.central.sophos.com/whoami/v1"
TIMEOUT = 10
ATTEMPTS = 3
TOKEN_MARGIN = 60

Http = Callable[[urllib.request.Request], tuple[int, dict]]

# Survives warm Lambda invocations: {secret_id: {"token", "expires_at", "tenant_id", "api_host"}}
_cache: dict[str, dict] = {}
_sleep = time.sleep
_now = time.time


class SophosApiError(RuntimeError):
    pass


@dataclass(frozen=True)
class SophosEndpoint:
    id: str
    hostname: str
    group_name: str | None
    last_seen_at: datetime | None
    cloud_instance_id: str | None = None  # EC2 instance id reported by the agent (cloud.instanceId)

    @classmethod
    def from_api(cls, item: dict) -> SophosEndpoint:
        hierarchy = item.get("groupHierarchy") or []
        if hierarchy:
            # API lists own group first, top-level last; build "Top\Sub" like the installer's --group.
            group = "\\".join(g.get("name", "") for g in reversed(hierarchy))
        else:
            group = (item.get("group") or {}).get("name")
        seen = item.get("lastSeenAt")
        cloud = item.get("cloud") or {}
        return cls(
            id=item["id"],
            hostname=item.get("hostname") or "",
            group_name=group or None,
            last_seen_at=datetime.fromisoformat(seen.replace("Z", "+00:00")) if seen else None,
            cloud_instance_id=cloud.get("instanceId") if cloud.get("provider") == "aws" else None,
        )


def _urllib_http(req: urllib.request.Request) -> tuple[int, dict]:
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            status, raw = resp.status, resp.read()
    except urllib.error.HTTPError as e:
        status, raw = e.code, e.read()
    except (urllib.error.URLError, TimeoutError) as e:
        log.warning("network error calling %s: %s", req.full_url.split("?")[0], type(e).__name__)
        return 0, {}  # treated as retryable
    try:
        return status, json.loads(raw) if raw else {}
    except ValueError:
        return status, {}


def _load_secret(arn: str) -> dict:
    import boto3

    return json.loads(boto3.client("secretsmanager").get_secret_value(SecretId=arn)["SecretString"])


class SophosClient:
    def __init__(self, cfg: Config, http: Http | None = None, secret_loader: Callable[[str], dict] | None = None):
        self.cfg = cfg
        self._http = http or _urllib_http
        self._secret_loader = secret_loader or _load_secret
        self._state = _cache.setdefault(cfg.secret_id, {})

    # --- transport -------------------------------------------------------

    def _send(self, req_factory: Callable[[], urllib.request.Request]) -> tuple[int, dict]:
        """Send with backoff on 429/5xx/network errors (ATTEMPTS total)."""
        for attempt in range(1, ATTEMPTS + 1):
            req = req_factory()
            status, body = self._http(req)
            log.debug("%s %s -> %s", req.get_method(), req.full_url.split("?")[0], status)
            if status != 429 and status < 500 and status != 0:
                return status, body
            if attempt < ATTEMPTS:
                _sleep(random.uniform(0, min(30.0, 5.0 * 2.0**attempt)))  # up to 10 s, then 20 s: rides out a 429 window
        raise SophosApiError(f"{req.get_method()} {req.full_url.split('?')[0]} failed after {ATTEMPTS} attempts (last status {status})")

    def _token(self, force: bool = False) -> str:
        st = self._state
        if not force and st.get("token") and _now() < st["expires_at"] - TOKEN_MARGIN:
            return st["token"]
        secret = self._secret_loader(self.cfg.secret_id)
        form = urlencode({
            "grant_type": "client_credentials",
            "client_id": secret["client_id"],
            "client_secret": secret["client_secret"],
            "scope": "token",
        }).encode()
        status, body = self._send(lambda: urllib.request.Request(
            TOKEN_URL, data=form, method="POST",
            headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"}))
        if status != 200 or "access_token" not in body:
            raise SophosApiError(f"token request failed with status {status}")
        st["token"] = body["access_token"]
        st["expires_at"] = _now() + int(body.get("expires_in", 3600))
        log.info("obtained Sophos access token")
        return st["token"]

    def _resolve(self) -> tuple[str, str]:
        """Return (api_host, tenant_id), calling whoami only when config does not provide both."""
        st = self._state
        if "api_host" not in st:
            host, tenant = self.cfg.api_host, self.cfg.tenant_id
            if not (host and tenant):
                status, body = self._send(lambda: urllib.request.Request(
                    WHOAMI_URL, method="GET",
                    headers={"Authorization": f"Bearer {self._token()}", "Accept": "application/json"}))
                if status != 200:
                    raise SophosApiError(f"whoami failed with status {status}")
                if body.get("idType") == "tenant":
                    tenant = tenant or body.get("id")
                    host = host or (body.get("apiHosts") or {}).get("dataRegion")
                elif not tenant:
                    raise SophosApiError(f"credential is a {body.get('idType')} credential: set SOPHOS_TENANT_ID and SOPHOS_API_HOST")
                if not host:
                    raise SophosApiError("could not resolve the tenant API host: set SOPHOS_API_HOST")
            st["api_host"], st["tenant_id"] = host.rstrip("/"), tenant
            log.info("using Sophos tenant %s at %s", tenant, st["api_host"])
        return st["api_host"], st["tenant_id"]

    def _api(self, method: str, path: str, query: dict | None = None) -> tuple[int, dict]:
        host, tenant = self._resolve()
        url = host + path + ("?" + urlencode(query) if query else "")

        def make() -> urllib.request.Request:
            return urllib.request.Request(url, method=method, headers={
                "Authorization": f"Bearer {self._token()}", "X-Tenant-ID": tenant, "Accept": "application/json"})

        status, body = self._send(make)
        if status == 401:  # token revoked/expired early: refresh once
            self._token(force=True)
            status, body = self._send(make)
            if status == 401:
                raise SophosApiError(f"{method} {path} unauthorized after token refresh")
        return status, body

    # --- endpoints -------------------------------------------------------

    def _list(self, query: dict) -> Iterator[SophosEndpoint]:
        key, page_size = None, None
        while True:
            q = dict(query, **({"pageFromKey": key} if key else {}), **({"pageSize": page_size} if page_size else {}))
            status, body = self._api("GET", "/endpoint/v1/endpoints", q)
            if status != 200:
                raise SophosApiError(f"list endpoints failed with status {status}")
            for item in body.get("items", []):
                yield SophosEndpoint.from_api(item)
            pages = body.get("pages") or {}
            # Max page size is not documented; the API reports it, so use it from page 2 on (rate limit 100 calls/min).
            page_size = pages.get("maxSize") or page_size
            key = pages.get("nextKey")
            if not key:
                return

    def find_servers(self, hostname: str) -> list[SophosEndpoint]:
        return list(self._list({"type": "server", "hostnameContains": hostname, "view": "full"}))

    def list_all_servers(self) -> list[SophosEndpoint]:
        return list(self._list({"type": "server", "view": "full"}))

    def list_servers(self, group_prefixes: tuple[str, ...]) -> list[SophosEndpoint]:
        prefixes = tuple(p.casefold() for p in group_prefixes)
        return [e for e in self.list_all_servers() if e.group_name and e.group_name.casefold().startswith(prefixes)]

    def find_by_cloud_instance(self, instance_id: str) -> list[SophosEndpoint]:
        # shortcut: no documented API filter on cloud.instanceId, so this lists every server (paged at maxSize);
        # cache the listing per invocation or filter by groupIds if event volume on a large tenant hits the rate limit.
        iid = instance_id.casefold()
        return [e for e in self.list_all_servers() if (e.cloud_instance_id or "").casefold() == iid]

    def delete(self, endpoint_id: str) -> Literal["deleted", "not_found"]:
        status, _ = self._api("DELETE", f"/endpoint/v1/endpoints/{quote(endpoint_id, safe='')}")
        if status == 200:
            return "deleted"
        if status == 404:
            return "not_found"
        raise SophosApiError(f"delete endpoint {endpoint_id} failed with status {status}")
