#!/bin/bash
# Lab VM custom data: installs the Sophos agent registered as az-<VM resource name>.
# lab.ps1 replaces __VAULT__ and __GROUP__ before creating the scale set.
set -euo pipefail
[ -d /opt/sophos-spl ] && exit 0
IMDS=http://169.254.169.254/metadata
NAME=$(curl -s -H Metadata:true "$IMDS/instance/compute/name?api-version=2021-02-01&format=text")
# The installer URL (contains the tenant token) is in Key Vault; retry while the identity's role assignment propagates.
URL=""
for _ in $(seq 1 30); do
  TOKEN=$(curl -s -H Metadata:true "$IMDS/identity/oauth2/token?api-version=2018-02-01&resource=https%3A%2F%2Fvault.azure.net" \
          | python3 -c 'import json,sys; print(json.load(sys.stdin).get("access_token",""))' || true)
  URL=$(curl -s -H "Authorization: Bearer $TOKEN" "https://__VAULT__.vault.azure.net/secrets/sophos-linux-installer-url?api-version=7.4" \
        | python3 -c 'import json,sys; print(json.load(sys.stdin).get("value",""))' || true)
  [ -n "$URL" ] && break
  sleep 20
done
cd /tmp && curl -sSLo SophosSetup.sh "$URL" && chmod +x SophosSetup.sh
# No --products: the tenant's default licensed products are installed.
./SophosSetup.sh --group='__GROUP__' --override-hostname="az-$NAME"
