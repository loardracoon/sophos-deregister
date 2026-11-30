"""In-memory Sophos client for handler tests."""
from datetime import datetime, timedelta, timezone

from sophos_deregister.sophos import SophosEndpoint

NOW = datetime.now(timezone.utc)
OLD = NOW - timedelta(hours=5)


def server(id_, hostname, group=r"GCP\MIG-web", seen=OLD):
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

    def delete(self, endpoint_id):
        self.deleted.append(endpoint_id)
        return "deleted"
