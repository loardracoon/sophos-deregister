import json
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

from sophos_deregister import azure
from sophos_deregister.azure import AzureClient, VmDeletion

FIX = Path(__file__).parent / "fixtures"
EVENT = json.loads((FIX / "vm_delete_event.json").read_text())
SUB = "11111111-2222-3333-4444-555555555555"
VM_URI = f"/subscriptions/{SUB}/resourceGroups/rg-web/providers/Microsoft.Compute/virtualMachines/web_1a2b3c4d"
DELETION = VmDeletion(SUB, "rg-web", "web_1a2b3c4d", VM_URI)
ENV = {"IDENTITY_ENDPOINT": "http://localhost:8081/msi/token", "IDENTITY_HEADER": "hdr-123"}


@pytest.fixture(autouse=True)
def clean_tokens():
    azure._tokens.clear()


class FakeHttp:
    def __init__(self, routes):
        self.calls = []
        self.routes = {("GET", "/msi/token"): [(200, {"access_token": "eyJ.tok", "expires_on": "4102444800"})], **routes}

    def __call__(self, req):
        url = urlparse(req.full_url)
        self.calls.append(req)
        queue = self.routes[(req.get_method(), url.path)]
        return queue.pop(0) if len(queue) > 1 else queue[0]

    def api(self):
        return [c for c in self.calls if "/msi/token" not in c.full_url]


def client(http):
    return AzureClient(http, env=ENV)


# --- parse_event -------------------------------------------------------------------


def test_parse_vm_delete_event():
    assert azure.parse_event(EVENT["eventType"], EVENT["data"]) == [DELETION]


def test_parse_is_case_insensitive_on_operation_and_path():
    data = {**EVENT["data"], "operationName": "MICROSOFT.COMPUTE/VIRTUALMACHINES/DELETE",
            "resourceUri": VM_URI.replace("resourceGroups", "RESOURCEGROUPS").replace("Microsoft.Compute", "microsoft.compute")}
    assert azure.parse_event(EVENT["eventType"], data) == [VmDeletion(SUB, "rg-web", "web_1a2b3c4d", data["resourceUri"])]


@pytest.mark.parametrize("operation", ["Microsoft.Compute/disks/delete", "Microsoft.Compute/virtualMachines/write",
                                       "Microsoft.Compute/virtualMachineScaleSets/delete"])
def test_parse_ignores_other_operations(operation):
    assert azure.parse_event(EVENT["eventType"], {**EVENT["data"], "operationName": operation}) == []


@pytest.mark.parametrize("event_type", ["Microsoft.Resources.ResourceDeleteFailure", "Microsoft.Resources.ResourceWriteSuccess", None])
def test_parse_ignores_other_event_types(event_type):
    assert azure.parse_event(event_type, EVENT["data"]) == []


def test_parse_ignores_failed_status():
    assert azure.parse_event(EVENT["eventType"], {**EVENT["data"], "status": "Failed"}) == []


@pytest.mark.parametrize("uri", ["", "/subscriptions/s/resourceGroups/rg/providers/Microsoft.Compute/disks/d",
                                 VM_URI + "/extensions/x", VM_URI.replace("web_1a2b3c4d", "bad name")])
def test_parse_rejects_unexpected_resource_uri(uri):
    assert azure.parse_event(EVENT["eventType"], {**EVENT["data"], "resourceUri": uri}) == []


@pytest.mark.parametrize("data", [None, "x", [], {}])
def test_parse_garbage_returns_empty(data):
    assert azure.parse_event(EVENT["eventType"], data) == []


# --- managed identity, Key Vault ----------------------------------------------------


def test_managed_identity_token_cached_per_resource():
    http = FakeHttp({("GET", VM_URI): [(404, {})]})
    c = client(http)
    c.is_terminated(DELETION)
    c.is_terminated(DELETION)
    tokens = [x for x in http.calls if "/msi/token" in x.full_url]
    assert len(tokens) == 1
    q = parse_qs(urlparse(tokens[0].full_url).query)
    assert q["resource"] == ["https://management.azure.com/"] and tokens[0].get_header("X-identity-header") == "hdr-123"
    assert http.api()[0].get_header("Authorization") == "Bearer eyJ.tok"


def test_missing_identity_endpoint_is_an_error():
    with pytest.raises(azure.AzureApiError):
        AzureClient(FakeHttp({}), env={}).get_secret("https://kv-sdr.vault.azure.net/secrets/s")


def test_get_secret_from_key_vault():
    secret = {"client_id": "cid", "client_secret": "s3cr3t"}
    http = FakeHttp({("GET", "/secrets/sophos-api-credential"): [(200, {"value": json.dumps(secret), "id": "x"})]})
    assert client(http).get_secret("https://kv-sdr.vault.azure.net/secrets/sophos-api-credential") == secret
    token_req = http.calls[0]
    assert parse_qs(urlparse(token_req.full_url).query)["resource"] == ["https://vault.azure.net"]
    assert "api-version=7.4" in http.api()[0].full_url


def test_get_secret_error_raises_without_value():
    http = FakeHttp({("GET", "/secrets/s"): [(403, {"error": {"code": "Forbidden"}})]})
    with pytest.raises(azure.AzureApiError) as exc:
        client(http).get_secret("https://kv-sdr.vault.azure.net/secrets/s")
    assert "s3cr3t" not in str(exc.value)


# --- termination evidence -----------------------------------------------------------


def test_deleted_vm_is_terminated():
    http = FakeHttp({("GET", VM_URI): [(404, {"error": {"code": "ResourceNotFound"}})]})
    assert client(http).is_terminated(DELETION) is True
    assert "api-version=" in http.api()[0].full_url


@pytest.mark.parametrize("status", [200, 403, 500, 0])
def test_existing_vm_or_error_is_not_terminated(status):
    # 200: a VM with this name exists again (or was never deleted); without its old vmId we cannot tell, so skip.
    http = FakeHttp({("GET", VM_URI): [(status, {"name": "web_1a2b3c4d"})]})
    assert client(http).is_terminated(DELETION) is False


# --- inventory ------------------------------------------------------------------------

VMS_PATH = f"/subscriptions/{SUB}/providers/Microsoft.Compute/virtualMachines"


def vms(*names, next_link=None):
    body = {"value": [{"name": n, "properties": {"vmId": f"id-{n}"}} for n in names]}
    if next_link:
        body["nextLink"] = next_link
    return body


def test_live_vm_names_all_subscriptions_and_pages():
    http = FakeHttp({
        ("GET", VMS_PATH): [(200, vms("Web_A", "web_b", next_link=f"https://management.azure.com{VMS_PATH}?api-version=x&$skiptoken=t2")),
                            (200, vms("web_c"))],
        ("GET", "/subscriptions/sub-b/providers/Microsoft.Compute/virtualMachines"): [(200, vms())],
    })
    assert client(http).live_vm_names((SUB, "sub-b")) == {"web_a", "web_b", "web_c"}
    assert "skiptoken=t2" in http.api()[1].full_url


@pytest.mark.parametrize("response", [(403, {}), (500, {}), (0, {})])
def test_live_vm_names_none_on_any_failure(response):
    http = FakeHttp({("GET", VMS_PATH): [(200, vms("web_a"))],
                     ("GET", "/subscriptions/sub-b/providers/Microsoft.Compute/virtualMachines"): [response]})
    assert client(http).live_vm_names((SUB, "sub-b")) is None


def test_live_vm_names_without_subscriptions_is_unknown():
    assert client(FakeHttp({})).live_vm_names(()) is None


# --- reconcile evidence: Activity Log -------------------------------------------------

LOG_PATH = f"/subscriptions/{SUB}/providers/Microsoft.Insights/eventtypes/management/values"


def log_entry(name, operation="Microsoft.Compute/virtualMachines/delete", status="Succeeded", ts="2026-11-30T16:18:42.1234567Z"):
    rid = f"/subscriptions/{SUB}/resourceGroups/RG-WEB/providers/Microsoft.Compute/virtualMachines/{name}"
    return {"operationName": {"value": operation}, "status": {"value": status}, "resourceId": rid, "eventTimestamp": ts}


def test_deletion_times_from_activity_log():
    http = FakeHttp({("GET", LOG_PATH): [
        (200, {"value": [log_entry("Web_A"), log_entry("web_a", status="Started"), log_entry("web_b", operation="Microsoft.Compute/virtualMachines/write")],
               "nextLink": f"https://management.azure.com{LOG_PATH}?api-version=2015-04-01&$skiptoken=p2"}),
        (200, {"value": [log_entry("web_c", ts="2026-11-29T01:02:03Z")]}),
    ]})
    times = client(http).deletion_times((SUB,))
    assert times == {"web_a": datetime(2026, 11, 30, 16, 18, 42, 123456, tzinfo=timezone.utc),
                     "web_c": datetime(2026, 11, 29, 1, 2, 3, tzinfo=timezone.utc)}
    first = parse_qs(urlparse(http.api()[0].full_url).query)
    assert "eventTimestamp ge" in first["$filter"][0] and "resourceProvider eq 'Microsoft.Compute'" in first["$filter"][0]


def test_deletion_times_keeps_latest_per_name():
    http = FakeHttp({("GET", LOG_PATH): [(200, {"value": [log_entry("web_a", ts="2026-11-01T00:00:00Z"),
                                                          log_entry("web_a", ts="2026-11-30T00:00:00Z")]})]})
    assert client(http).deletion_times((SUB,))["web_a"] == datetime(2026, 11, 30, tzinfo=timezone.utc)


@pytest.mark.parametrize("response", [(403, {}), (500, {}), (0, {})])
def test_deletion_times_none_on_failure(response):
    http = FakeHttp({("GET", LOG_PATH): [response]})
    assert client(http).deletion_times((SUB,)) is None
