import logging
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlparse

import pytest

from sophos_deregister import sophos
from sophos_deregister.config import load_config
from sophos_deregister.sophos import SophosApiError, SophosClient, SophosEndpoint

SECRET = "s3cr3t-value-XYZ"
TENANT = "11111111-2222-3333-4444-555555555555"
REGION_HOST = "https://api-us03.central.sophos.com"


def cfg(**extra):
    env = {"SOPHOS_SECRET": "https://kv-lab.vault.azure.net/secrets/sophos", "ALLOWED_GROUP_PREFIXES": "AZURE"}
    env.update(extra)
    return load_config(env)


@pytest.fixture(autouse=True)
def clean_cache(monkeypatch):
    sophos._cache.clear()
    monkeypatch.setattr(sophos, "_sleep", lambda s: None)


class FakeHttp:
    """Routes by (method, path); each route holds a list of responses consumed in order (last one repeats)."""

    def __init__(self, routes=None, whoami=None):
        self.calls = []
        self.tokens = 0
        self.routes = {
            ("POST", "/api/v2/oauth2/token"): [(200, {"access_token": "tok-1", "expires_in": 3600})],
            ("GET", "/whoami/v1"): [(200, whoami or {"id": TENANT, "idType": "tenant", "apiHosts": {"dataRegion": REGION_HOST}})],
        }
        self.routes.update(routes or {})

    def __call__(self, req):
        url = urlparse(req.full_url)
        key = (req.get_method(), url.path)
        self.calls.append(req)
        if key[1] == "/api/v2/oauth2/token":
            self.tokens += 1
        queue = self.routes[key]
        return queue.pop(0) if len(queue) > 1 else queue[0]

    def api_calls(self):
        return [c for c in self.calls if "/endpoint/v1/" in c.full_url]


def client(http, **extra):
    return SophosClient(cfg(**extra), http=http, secret_loader=lambda arn: {"client_id": "cid", "client_secret": SECRET})


def ep(id_, hostname, hierarchy=("AWS", "ASG-web"), last_seen="2026-11-27T10:00:00.000Z"):
    item = {"id": id_, "hostname": hostname, "type": "server", "lastSeenAt": last_seen,
            "group": {"id": "g", "name": hierarchy[-1]} if hierarchy else None}
    if hierarchy:
        # Sophos lists the hierarchy from the endpoint's own group up to the top-level group.
        item["groupHierarchy"] = [{"id": f"g{i}", "name": n} for i, n in enumerate(reversed(hierarchy))]
    return item


def test_token_then_whoami_resolves_host_and_tenant():
    http = FakeHttp({("GET", "/endpoint/v1/endpoints"): [(200, {"items": [], "pages": {}})]})
    client(http).find_servers("i-0abc")
    token_req = http.calls[0]
    assert token_req.full_url == "https://id.sophos.com/api/v2/oauth2/token"
    form = parse_qs(token_req.data.decode())
    assert form["grant_type"] == ["client_credentials"] and form["scope"] == ["token"]
    assert http.calls[1].full_url == "https://api.central.sophos.com/whoami/v1"
    (call,) = http.api_calls()
    assert call.full_url.startswith(REGION_HOST + "/endpoint/v1/endpoints?")
    assert call.get_header("X-tenant-id") == TENANT
    assert call.get_header("Authorization") == "Bearer tok-1"


@pytest.mark.parametrize("id_type", ["partner", "organization"])
def test_partner_without_tenant_id_raises(id_type):
    http = FakeHttp(whoami={"id": "p", "idType": id_type, "apiHosts": {"global": "https://api.central.sophos.com"}})
    with pytest.raises(SophosApiError):
        client(http).find_servers("i-0abc")


def test_partner_with_tenant_id_and_host_works():
    http = FakeHttp({("GET", "/endpoint/v1/endpoints"): [(200, {"items": []})]},
                    whoami={"id": "p", "idType": "partner", "apiHosts": {}})
    client(http, SOPHOS_TENANT_ID=TENANT, SOPHOS_API_HOST=REGION_HOST).find_servers("i-0abc")
    (call,) = http.api_calls()
    assert call.get_header("X-tenant-id") == TENANT and call.full_url.startswith(REGION_HOST)


def test_api_host_override_skips_whoami_host():
    http = FakeHttp({("GET", "/endpoint/v1/endpoints"): [(200, {"items": []})]})
    client(http, SOPHOS_API_HOST="https://api-eu01.central.sophos.com/").find_servers("i-0abc")
    (call,) = http.api_calls()
    assert call.full_url.startswith("https://api-eu01.central.sophos.com/endpoint/v1/endpoints?")
    assert call.get_header("X-tenant-id") == TENANT


def test_tenant_and_host_override_skip_whoami_entirely():
    http = FakeHttp({("GET", "/endpoint/v1/endpoints"): [(200, {"items": []})]})
    client(http, SOPHOS_TENANT_ID=TENANT, SOPHOS_API_HOST=REGION_HOST).find_servers("i-0abc")
    assert not [c for c in http.calls if "whoami" in c.full_url]


def test_find_servers_passes_type_server_and_hostname():
    http = FakeHttp({("GET", "/endpoint/v1/endpoints"): [(200, {"items": [ep("e1", "i-0abc")]})]})
    found = client(http).find_servers("i-0abc")
    q = parse_qs(urlparse(http.api_calls()[0].full_url).query)
    assert q["type"] == ["server"] and q["hostnameContains"] == ["i-0abc"] and q["view"] == ["full"]
    assert found == [SophosEndpoint("e1", "i-0abc", "AWS\\ASG-web", datetime(2026, 11, 27, 10, tzinfo=timezone.utc))]


def test_group_falls_back_to_group_name_without_hierarchy():
    item = {"id": "e1", "hostname": "h", "group": {"id": "g", "name": "Servers"}}
    assert SophosEndpoint.from_api(item).group_name == "Servers"
    assert SophosEndpoint.from_api({"id": "e1", "hostname": "h"}).group_name is None


def test_list_servers_paginates_and_filters_groups():
    http = FakeHttp({("GET", "/endpoint/v1/endpoints"): [
        (200, {"items": [ep("e1", "i-01"), ep("e2", "dc01", hierarchy=("Domain Controllers",))], "pages": {"nextKey": "k2"}}),
        (200, {"items": [ep("e3", "i-03", hierarchy=("aws", "ASG-x")), ep("e4", "x", hierarchy=None)], "pages": {}}),
    ]})
    found = client(http).list_servers(("AWS\\",))
    assert [e.id for e in found] == ["e1", "e3"]
    second = parse_qs(urlparse(http.api_calls()[1].full_url).query)
    assert second["pageFromKey"] == ["k2"] and second["type"] == ["server"]


def test_delete_200_returns_deleted():
    http = FakeHttp({("DELETE", "/endpoint/v1/endpoints/e1"): [(200, {"deleted": True})]})
    assert client(http).delete("e1") == "deleted"
    assert http.api_calls()[0].get_header("X-tenant-id") == TENANT


def test_delete_404_returns_not_found():
    http = FakeHttp({("DELETE", "/endpoint/v1/endpoints/e1"): [(404, {})]})
    assert client(http).delete("e1") == "not_found"


def test_delete_other_error_raises():
    http = FakeHttp({("DELETE", "/endpoint/v1/endpoints/e1"): [(403, {"error": "forbidden"})]})
    with pytest.raises(SophosApiError):
        client(http).delete("e1")


def test_401_refreshes_token_once():
    http = FakeHttp({("DELETE", "/endpoint/v1/endpoints/e1"): [(401, {}), (200, {"deleted": True})]})
    assert client(http).delete("e1") == "deleted"
    assert http.tokens == 2

    sophos._cache.clear()
    http = FakeHttp({("DELETE", "/endpoint/v1/endpoints/e1"): [(401, {})]})
    with pytest.raises(SophosApiError):
        client(http).delete("e1")
    assert http.tokens == 2


@pytest.mark.parametrize("status", [429, 500, 503])
def test_429_backoff_three_attempts(monkeypatch, status):
    sleeps = []
    monkeypatch.setattr(sophos, "_sleep", sleeps.append)
    http = FakeHttp({("DELETE", "/endpoint/v1/endpoints/e1"): [(status, {}), (status, {}), (200, {"deleted": True})]})
    assert client(http).delete("e1") == "deleted"
    assert len(sleeps) == 2

    http = FakeHttp({("DELETE", "/endpoint/v1/endpoints/e1"): [(status, {})]})
    with pytest.raises(SophosApiError):
        client(http).delete("e1")
    assert len(http.api_calls()) == 3


def test_token_cached_across_warm_invocations(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(sophos, "_now", lambda: now[0])
    http = FakeHttp({("DELETE", "/endpoint/v1/endpoints/e1"): [(200, {"deleted": True})]})
    client(http).delete("e1")
    client(http).delete("e1")
    assert http.tokens == 1 and len([c for c in http.calls if "whoami" in c.full_url]) == 1
    now[0] += 3600 - 59  # inside the 60 s safety margin
    client(http).delete("e1")
    assert http.tokens == 2


def test_token_failure_raises_without_secret():
    http = FakeHttp({("POST", "/api/v2/oauth2/token"): [(400, {"error": "invalid_client"})]})
    with pytest.raises(SophosApiError) as exc:
        client(http).delete("e1")
    assert SECRET not in str(exc.value)


def test_secret_never_logged(caplog):
    caplog.set_level(logging.DEBUG)
    http = FakeHttp({
        ("GET", "/endpoint/v1/endpoints"): [(200, {"items": [ep("e1", "i-0abc")]})],
        ("DELETE", "/endpoint/v1/endpoints/e1"): [(401, {}), (500, {}), (200, {"deleted": True})],
    })
    c = client(http)
    c.find_servers("i-0abc")
    c.delete("e1")
    assert caplog.records, "client should log its API calls"
    assert SECRET not in caplog.text and "tok-1" not in caplog.text


def test_cloud_instance_id_parsed():
    item = {"id": "e1", "hostname": "h", "cloud": {"provider": "aws", "instanceId": "i-0abc"}}
    assert SophosEndpoint.from_api(item).cloud_instance_id == "i-0abc"
    assert SophosEndpoint.from_api({"id": "e1", "hostname": "h"}).cloud_instance_id is None
    azure = {"id": "e1", "hostname": "h", "cloud": {"provider": "azure", "instanceId": "vm-1"}}
    assert SophosEndpoint.from_api(azure).cloud_instance_id is None


def test_list_uses_largest_page_size_the_api_allows():
    # Default page size would need ~200 calls on a 10k-server tenant (rate limit: 100/min).
    http = FakeHttp({("GET", "/endpoint/v1/endpoints"): [
        (200, {"items": [ep("e1", "i-01")], "pages": {"size": 50, "maxSize": 500, "nextKey": "k2"}}),
        (200, {"items": [ep("e2", "i-02")], "pages": {"size": 500, "maxSize": 500}}),
    ]})
    client(http).list_servers(("AWS\\",))
    first, second = (parse_qs(urlparse(c.full_url).query) for c in http.api_calls())
    assert "pageSize" not in first
    assert second["pageSize"] == ["500"] and second["pageFromKey"] == ["k2"]


def test_find_by_cloud_instance_lists_all_servers():
    http = FakeHttp({("GET", "/endpoint/v1/endpoints"): [(200, {"items": [
        {**ep("e1", "APP-A101"), "cloud": {"provider": "aws", "instanceId": "i-0abc"}},
        {**ep("e2", "APP-A101"), "cloud": {"provider": "aws", "instanceId": "i-0fff"}},
        ep("e3", "APP-A102")]})]})
    assert [e.id for e in client(http).find_by_cloud_instance("I-0ABC")] == ["e1"]
    q = parse_qs(urlparse(http.api_calls()[0].full_url).query)
    assert q["type"] == ["server"] and q["view"] == ["full"] and "hostnameContains" not in q
