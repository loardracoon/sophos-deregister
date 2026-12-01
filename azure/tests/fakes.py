"""In-memory Sophos client for handler tests."""
from datetime import datetime, timedelta, timezone

from sophos_deregister.sophos import SophosEndpoint

NOW = datetime.now(timezone.utc)
OLD = NOW - timedelta(hours=5)


def server(id_, hostname, group=r"AZURE\VMSS-web", seen=OLD):
    return SophosEndpoint(id_, hostname, group, seen)


class FakeSophos:
    def __init__(self, servers=(), fail=None):
        self.servers = list(servers)
        self.fail = fail
        self.deleted = []
        self.found = []

    def find_servers(self, hostname):
        if self.fail:
            raise self.fail
        self.found.append(hostname)
        # Like hostnameContains: substring, so the exact-match rule is exercised.
        return [s for s in self.servers if hostname.lower() in s.hostname.lower()]

    def list_servers(self, prefixes):
        return [s for s in self.servers if s.group_name.lower().startswith(tuple(p.lower() for p in prefixes))]

    def list_all_servers(self):
        return list(self.servers)

    def find_by_cloud_instance(self, instance_id):
        if self.fail:
            raise self.fail
        self.found.append(instance_id)
        return [s for s in self.servers if (s.cloud_instance_id or "").lower() == instance_id.lower()]

    def delete(self, endpoint_id):
        self.deleted.append(endpoint_id)
        return "deleted"
