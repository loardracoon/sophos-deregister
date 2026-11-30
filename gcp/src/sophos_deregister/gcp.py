"""GCP side, stdlib only: delete audit entries, termination evidence, live inventory, Secret Manager.

Authenticates with the function's service account through the metadata server.
"""
from __future__ import annotations

import base64
import binascii
import json
import logging
import time
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from urllib.parse import quote, urlencode

from .events import SCHEDULED
from .sophos import _urllib_http

log = logging.getLogger(__name__)

TOKEN_URL = "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token"
COMPUTE = "https://compute.googleapis.com/compute/v1"
LOGGING = "https://logging.googleapis.com/v2/entries:list"
SECRETS = "https://secretmanager.googleapis.com/v1"
DELETE_METHODS = ("v1.compute.instances.delete", "beta.compute.instances.delete")

Http = Callable[[urllib.request.Request], tuple[int, dict]]

_token: dict = {}  # survives warm invocations: {"value", "expires_at"}


class GcpApiError(RuntimeError):
    pass


@dataclass(frozen=True)
class GceDeletion:
    project: str
    zone: str
    name: str
    instance_id: str  # numeric, unique, never reused (names are reused by MIG recreate/autohealing)


def parse_event(data) -> list[GceDeletion] | Literal["reconcile"]:
    """Pub/Sub CloudEvent data (Cloud Functions gen2) -> completed VM deletions, or the reconcile marker."""
    try:
        payload = json.loads(base64.b64decode(data["message"]["data"], validate=True))
    except (TypeError, KeyError, ValueError, binascii.Error):
        return []
    if not isinstance(payload, dict):
        return []
    if payload.get("detail-type") == SCHEDULED:
        return "reconcile"
    proto = payload.get("protoPayload") or {}
    if proto.get("methodName") not in DELETE_METHODS:
        return []
    if not (payload.get("operation") or {}).get("last"):
        return []  # only the completion entry: the VM is gone
    if (proto.get("status") or {}).get("code"):
        return []  # the delete failed
    labels = (payload.get("resource") or {}).get("labels") or {}
    iid, zone, project = labels.get("instance_id", ""), labels.get("zone"), labels.get("project_id")
    name = str(proto.get("resourceName", "")).rsplit("/", 1)[-1]
    if not (iid.isdigit() and zone and project and name):
        return []
    return [GceDeletion(project, zone, name, iid)]


class GcpClient:
    def __init__(self, http: Http | None = None):
        self._http = http or _urllib_http

    def _access_token(self) -> str:
        if _token.get("value") and time.time() < _token["expires_at"] - 60:
            return _token["value"]
        status, body = self._http(urllib.request.Request(TOKEN_URL, headers={"Metadata-Flavor": "Google"}))
        if status != 200 or "access_token" not in body:
            raise GcpApiError(f"metadata token request failed with status {status}")
        _token.update(value=body["access_token"], expires_at=time.time() + int(body.get("expires_in", 300)))
        return _token["value"]

    def _call(self, method: str, url: str, body: dict | None = None) -> tuple[int, dict]:
        headers = {"Authorization": f"Bearer {self._access_token()}", "Accept": "application/json"}
        data = None
        if body is not None:
            data, headers["Content-Type"] = json.dumps(body).encode(), "application/json"
        status, resp = self._http(urllib.request.Request(url, data=data, method=method, headers=headers))
        log.debug("%s %s -> %s", method, url.split("?")[0], status)
        return status, resp

    def get_secret(self, name: str) -> dict:
        status, body = self._call("GET", f"{SECRETS}/{name}:access")
        if status != 200:
            raise GcpApiError(f"secret access failed with status {status}")
        return json.loads(base64.b64decode(body["payload"]["data"]))

    def is_terminated(self, d: GceDeletion) -> bool:
        """The deleted VM is gone: 404, or the name now belongs to a recreated VM with another id."""
        url = f"{COMPUTE}/projects/{quote(d.project)}/zones/{quote(d.zone)}/instances/{quote(d.name)}"
        try:
            status, body = self._call("GET", url)
        except GcpApiError as e:
            log.warning("instance lookup failed for %s: %s", d.instance_id, e)
            return False
        if status == 404:
            return True
        if status == 200:
            return str(body.get("id")) != d.instance_id
        log.warning("instance lookup for %s returned %s", d.instance_id, status)
        return False

    def deletion_time(self, instance_id: str, projects: tuple[str, ...]) -> datetime | None:
        """Reconcile evidence: time of the completed delete in the Admin Activity audit log (400-day retention)."""
        if not instance_id.isdigit() or not projects:
            return None
        methods = " OR ".join(f'"{m}"' for m in DELETE_METHODS)
        query = {
            "resourceNames": [f"projects/{p}" for p in projects],
            "filter": (f'resource.type="gce_instance" AND resource.labels.instance_id="{instance_id}" '
                       f"AND protoPayload.methodName=({methods}) AND operation.last=true"),
            "orderBy": "timestamp desc",
            "pageSize": 1,
        }
        try:
            status, body = self._call("POST", LOGGING, query)
        except GcpApiError as e:
            log.warning("audit log lookup failed for %s: %s", instance_id, e)
            return None
        if status != 200:
            log.warning("audit log lookup for %s returned %s", instance_id, status)
            return None
        entries = body.get("entries") or []
        return datetime.fromisoformat(entries[0]["timestamp"].replace("Z", "+00:00")) if entries else None

    def live_instance_ids(self, projects: tuple[str, ...]) -> set[str] | None:
        """Every VM id in the projects (stopped ones included); None if any page fails."""
        if not projects:
            return None
        live: set[str] = set()
        try:
            for project in projects:
                token = None
                while True:
                    q = {"maxResults": 500, **({"pageToken": token} if token else {})}
                    status, body = self._call("GET", f"{COMPUTE}/projects/{quote(project)}/aggregated/instances?{urlencode(q)}")
                    if status != 200 or body.get("unreachables"):
                        log.error("inventory failed in %s: status %s", project, status)
                        return None
                    for scope in (body.get("items") or {}).values():
                        live.update(str(i["id"]) for i in scope.get("instances", []))
                    token = body.get("nextPageToken")
                    if not token:
                        break
        except GcpApiError as e:
            log.error("inventory failed: %s", e)
            return None
        return live
