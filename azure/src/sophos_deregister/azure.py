"""Azure side, stdlib only: VM delete events, termination evidence, live inventory, Activity Log, Key Vault.

Authenticates with the Function App's managed identity (IDENTITY_ENDPOINT / IDENTITY_HEADER).
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urlencode

from .sophos import _urllib_http

log = logging.getLogger(__name__)

ARM = "https://management.azure.com"
ARM_RESOURCE = "https://management.azure.com/"
VAULT_RESOURCE = "https://vault.azure.net"
VM_API = "2024-07-01"
ACTIVITY_API = "2015-04-01"
VAULT_API = "7.4"
DELETE_EVENT = "Microsoft.Resources.ResourceDeleteSuccess"
DELETE_OPERATION = "microsoft.compute/virtualmachines/delete"
VM_URI = re.compile(
    r"/subscriptions/([0-9a-f-]{36})/resourceGroups/([\w.()-]{1,90})/providers/Microsoft\.Compute/virtualMachines/"
    r"([A-Za-z0-9_][A-Za-z0-9._-]{0,63})", re.IGNORECASE)
ACTIVITY_LOG_DAYS = 89  # the Activity Log keeps 90 days

Http = Callable[[urllib.request.Request], tuple[int, dict]]

_tokens: dict[str, tuple[str, float]] = {}  # survives warm invocations: {resource: (token, expires_at)}


class AzureApiError(RuntimeError):
    pass


@dataclass(frozen=True)
class VmDeletion:
    subscription: str
    resource_group: str
    name: str  # VM resource name: the key registered in Sophos (az-<name>)
    resource_id: str


def parse_event(event_type, data) -> list[VmDeletion]:
    """Event Grid ResourceDeleteSuccess for a VM (standalone or VMSS Flexible instance) -> deletion."""
    if event_type != DELETE_EVENT or not isinstance(data, dict):
        return []
    if str(data.get("operationName", "")).lower() != DELETE_OPERATION or data.get("status", "Succeeded") != "Succeeded":
        return []
    m = VM_URI.fullmatch(str(data.get("resourceUri", "")))
    if not m:
        return []
    return [VmDeletion(m.group(1).lower(), m.group(2), m.group(3), m.group(0))]


class AzureClient:
    def __init__(self, http: Http | None = None, env: Mapping[str, str] | None = None):
        self._http = http or _urllib_http
        self._env = os.environ if env is None else env

    def _token(self, resource: str) -> str:
        cached = _tokens.get(resource)
        if cached and time.time() < cached[1] - 120:
            return cached[0]
        endpoint, header = self._env.get("IDENTITY_ENDPOINT"), self._env.get("IDENTITY_HEADER")
        if not (endpoint and header):
            raise AzureApiError("managed identity is not available (IDENTITY_ENDPOINT/IDENTITY_HEADER unset)")
        url = f"{endpoint}?{urlencode({'resource': resource, 'api-version': '2019-08-01'})}"
        status, body = self._http(urllib.request.Request(url, headers={"X-IDENTITY-HEADER": header}))
        if status != 200 or "access_token" not in body:
            raise AzureApiError(f"managed identity token request failed with status {status}")
        _tokens[resource] = (body["access_token"], float(body.get("expires_on", time.time() + 300)))
        return body["access_token"]

    def _get(self, url: str, resource: str = ARM_RESOURCE) -> tuple[int, dict]:
        status, body = self._http(urllib.request.Request(url, headers={
            "Authorization": f"Bearer {self._token(resource)}", "Accept": "application/json"}))
        log.debug("GET %s -> %s", url.split("?")[0], status)
        return status, body

    def _pages(self, url: str):
        """Yield the `value` items of an ARM list, following nextLink; raise on any non-200 page."""
        while url:
            status, body = self._get(url)
            if status != 200:
                raise AzureApiError(f"GET {url.split('?')[0]} returned {status}")
            yield from body.get("value", [])
            url = body.get("nextLink")

    def get_secret(self, uri: str) -> dict:
        status, body = self._get(f"{uri}?api-version={VAULT_API}", VAULT_RESOURCE)
        if status != 200:
            raise AzureApiError(f"Key Vault secret read failed with status {status}")
        return json.loads(body["value"])

    def is_terminated(self, d: VmDeletion) -> bool:
        """The VM no longer exists. A VM with the same name existing again is not evidence: skip it."""
        try:
            status, _ = self._get(f"{ARM}{d.resource_id}?api-version={VM_API}")
        except AzureApiError as e:
            log.warning("VM lookup failed for %s: %s", d.name, e)
            return False
        if status == 404:
            return True
        log.info("VM lookup for %s returned %s", d.name, status)
        return False

    def live_vm_names(self, subscriptions: tuple[str, ...]) -> set[str] | None:
        """Names of every VM in the subscriptions (stopped ones included); None if any page fails."""
        if not subscriptions:
            return None
        live: set[str] = set()
        try:
            for sub in subscriptions:
                url = f"{ARM}/subscriptions/{quote(sub)}/providers/Microsoft.Compute/virtualMachines?api-version={VM_API}"
                live.update(vm["name"].lower() for vm in self._pages(url))
        except AzureApiError as e:
            log.error("inventory failed: %s", e)
            return None
        return live

    def deletion_times(self, subscriptions: tuple[str, ...]) -> dict[str, datetime] | None:
        """Latest successful VM delete per VM name, from the Activity Log (90-day retention); None on failure."""
        if not subscriptions:
            return None
        now = datetime.now(timezone.utc)
        since = (now - timedelta(days=ACTIVITY_LOG_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
        flt = f"eventTimestamp ge '{since}' and eventTimestamp le '{now.strftime('%Y-%m-%dT%H:%M:%SZ')}' and resourceProvider eq 'Microsoft.Compute'"
        times: dict[str, datetime] = {}
        try:
            for sub in subscriptions:
                query = urlencode({"api-version": ACTIVITY_API, "$filter": flt,
                                   "$select": "eventTimestamp,operationName,status,resourceId"})
                url = f"{ARM}/subscriptions/{quote(sub)}/providers/Microsoft.Insights/eventtypes/management/values?{query}"
                for e in self._pages(url):
                    if ((e.get("operationName") or {}).get("value", "").lower() != DELETE_OPERATION
                            or (e.get("status") or {}).get("value") != "Succeeded"):
                        continue
                    name = str(e.get("resourceId", "")).rsplit("/", 1)[-1].lower()
                    # Activity Log uses 7 fractional digits; keep 6 so any Python 3.x parses it.
                    ts = datetime.fromisoformat(re.sub(r"(\.\d{6})\d+", r"\1", e["eventTimestamp"]).replace("Z", "+00:00"))
                    if name and (name not in times or ts > times[name]):
                        times[name] = ts
        except AzureApiError as e:
            log.error("activity log query failed: %s", e)
            return None
        return times
