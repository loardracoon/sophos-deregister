import base64
from datetime import datetime, timezone
import json
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

from sophos_deregister import gcp
from sophos_deregister.gcp import GceDeletion, GcpClient

FIX = Path(__file__).parent / "fixtures"
IID = "4567890123456789012"
DELETION = GceDeletion("proj-a", "us-central1-a", "web-mig-x7k2", IID)


def pubsub(payload):
    """CloudEvent data of a Pub/Sub messagePublished event, as Cloud Functions gen2 delivers it."""
    return {"message": {"data": base64.b64encode(json.dumps(payload).encode()).decode()}, "subscription": "s"}


def audit_entry():
    return json.loads((FIX / "gce_delete_audit.json").read_text())


@pytest.fixture(autouse=True)
def clean_token():
    gcp._token.clear()


class FakeHttp:
    def __init__(self, routes):
        self.calls = []
        self.routes = {("GET", "/computeMetadata/v1/instance/service-accounts/default/token"):
                       [(200, {"access_token": "ya29.tok", "expires_in": 3599})], **routes}

    def __call__(self, req):
        url = urlparse(req.full_url)
        self.calls.append(req)
        queue = self.routes[(req.get_method(), url.path)]
        return queue.pop(0) if len(queue) > 1 else queue[0]

    def api(self):
        return [c for c in self.calls if "metadata.google.internal" not in c.full_url]


# --- parse_event --------------------------------------------------------------


def test_parse_delete_audit_entry():
    assert gcp.parse_event(pubsub(audit_entry())) == [DELETION]


def test_parse_scheduled_event():
    assert gcp.parse_event(pubsub({"detail-type": "Scheduled Event"})) == "reconcile"


def test_parse_ignores_operation_start_entry():
    entry = audit_entry()
    entry["operation"] = {"id": "op", "producer": "compute.googleapis.com", "first": True}
    assert gcp.parse_event(pubsub(entry)) == []


def test_parse_ignores_failed_delete():
    entry = audit_entry()
    entry["protoPayload"]["status"] = {"code": 7, "message": "PERMISSION_DENIED"}
    assert gcp.parse_event(pubsub(entry)) == []


@pytest.mark.parametrize("method", ["v1.compute.instances.stop", "v1.compute.instances.insert", "compute.instances.preempted"])
def test_parse_ignores_other_methods(method):
    # A preempted Spot VM with action STOP is stopped, not deleted.
    entry = audit_entry()
    entry["protoPayload"]["methodName"] = method
    assert gcp.parse_event(pubsub(entry)) == []


def test_parse_accepts_beta_delete():
    entry = audit_entry()
    entry["protoPayload"]["methodName"] = "beta.compute.instances.delete"
    assert gcp.parse_event(pubsub(entry)) == [DELETION]


@pytest.mark.parametrize("data", [{}, {"message": {}}, {"message": {"data": "not-base64!"}}, None, "x",
                                  {"message": {"data": base64.b64encode(b"[1,2]").decode()}}])
def test_parse_garbage_returns_empty(data):
    assert gcp.parse_event(data) == []


def test_parse_rejects_non_numeric_instance_id():
    entry = audit_entry()
    entry["resource"]["labels"]["instance_id"] = 'x" OR true'
    assert gcp.parse_event(pubsub(entry)) == []


# --- client -------------------------------------------------------------------

INSTANCE_PATH = "/compute/v1/projects/proj-a/zones/us-central1-a/instances/web-mig-x7k2"


def test_deleted_instance_is_terminated():
    http = FakeHttp({("GET", INSTANCE_PATH): [(404, {})]})
    assert GcpClient(http).is_terminated(DELETION) is True
    assert http.api()[0].get_header("Authorization") == "Bearer ya29.tok"


def test_recreated_instance_with_same_name_is_terminated():
    # MIG autohealing/recreate keeps the name but assigns a new numeric id: the old VM is gone.
    http = FakeHttp({("GET", INSTANCE_PATH): [(200, {"id": "1111", "name": "web-mig-x7k2", "status": "RUNNING"})]})
    assert GcpClient(http).is_terminated(DELETION) is True


@pytest.mark.parametrize("status", ["RUNNING", "STOPPING", "TERMINATED", "SUSPENDED"])
def test_same_instance_still_present_is_not_terminated(status):
    # GCE "TERMINATED" means stopped: the VM still exists and keeps its Sophos record.
    http = FakeHttp({("GET", INSTANCE_PATH): [(200, {"id": IID, "status": status})]})
    assert GcpClient(http).is_terminated(DELETION) is False


@pytest.mark.parametrize("status", [403, 500, 0])
def test_api_error_is_not_terminated(status):
    http = FakeHttp({("GET", INSTANCE_PATH): [(status, {})]})
    assert GcpClient(http).is_terminated(DELETION) is False


def test_token_cached():
    http = FakeHttp({("GET", INSTANCE_PATH): [(404, {})]})
    c = GcpClient(http)
    c.is_terminated(DELETION)
    c.is_terminated(DELETION)
    assert len([x for x in http.calls if "metadata" in x.full_url]) == 1
    assert http.calls[0].get_header("Metadata-flavor") == "Google"


def test_get_secret():
    secret = {"client_id": "cid", "client_secret": "s3cr3t"}
    http = FakeHttp({("GET", "/v1/projects/p/secrets/sophos/versions/latest:access"):
                     [(200, {"payload": {"data": base64.b64encode(json.dumps(secret).encode()).decode()}})]})
    assert GcpClient(http).get_secret("projects/p/secrets/sophos/versions/latest") == secret


def test_get_secret_error_raises_without_value():
    http = FakeHttp({("GET", "/v1/projects/p/secrets/sophos/versions/latest:access"): [(403, {"error": {}})]})
    with pytest.raises(gcp.GcpApiError):
        GcpClient(http).get_secret("projects/p/secrets/sophos/versions/latest")


def agg(*ids, token=None):
    body = {"items": {"zones/us-central1-a": {"instances": [{"id": i, "name": f"vm-{i}"} for i in ids]},
                      "zones/europe-west1-b": {"warning": {"code": "NO_RESULTS_ON_PAGE"}}}}
    if token:
        body["nextPageToken"] = token
    return body


def test_live_instances_all_projects_and_pages():
    http = FakeHttp({
        ("GET", "/compute/v1/projects/proj-a/aggregated/instances"): [(200, agg("1", "2", token="t2")), (200, agg("3"))],
        ("GET", "/compute/v1/projects/proj-b/aggregated/instances"): [(200, agg())],
    })
    assert GcpClient(http).live_instance_ids(("proj-a", "proj-b")) == {"1", "2", "3"}
    second = parse_qs(urlparse(http.api()[1].full_url).query)
    assert second["pageToken"] == ["t2"]


@pytest.mark.parametrize("response", [(403, {}), (500, {}), (200, {**agg("1"), "unreachables": ["zones/asia-east1-a"]})])
def test_live_instances_none_on_any_failure(response):
    http = FakeHttp({
        ("GET", "/compute/v1/projects/proj-a/aggregated/instances"): [(200, agg("1"))],
        ("GET", "/compute/v1/projects/proj-b/aggregated/instances"): [response],
    })
    assert GcpClient(http).live_instance_ids(("proj-a", "proj-b")) is None


def test_live_instances_without_projects_is_unknown():
    assert GcpClient(FakeHttp({})).live_instance_ids(()) is None


def test_deletion_time_from_audit_log():
    http = FakeHttp({("POST", "/v2/entries:list"): [(200, {"entries": [audit_entry()]})]})
    assert GcpClient(http).deletion_time(IID, ("proj-a", "proj-b")) == datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
    body = json.loads(http.api()[0].data)
    assert body["resourceNames"] == ["projects/proj-a", "projects/proj-b"]
    assert f'resource.labels.instance_id="{IID}"' in body["filter"]
    assert "compute.instances.delete" in body["filter"] and "operation.last=true" in body["filter"]
    assert body["orderBy"] == "timestamp desc"


@pytest.mark.parametrize("response", [(200, {}), (200, {"entries": []}), (403, {}), (0, {})])
def test_no_deletion_time(response):
    http = FakeHttp({("POST", "/v2/entries:list"): [response]})
    assert GcpClient(http).deletion_time(IID, ("proj-a",)) is None


def test_deletion_time_rejects_non_numeric_id():
    assert GcpClient(FakeHttp({})).deletion_time('1" OR "1', ("proj-a",)) is None
