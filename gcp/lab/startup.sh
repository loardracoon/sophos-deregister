#!/bin/bash
# Lab VM startup script: installs the Sophos agent once, registered as gce-<numeric instance id>.
set -euo pipefail
[ -d /opt/sophos-spl ] && exit 0   # startup scripts run on every boot

# Installer URL (contains the tenant token) lives in Secret Manager; the VM service account can read it.
URL=$(gcloud secrets versions access latest --secret=sdr-lab-installer-url)
IID=$(curl -s -H 'Metadata-Flavor: Google' http://metadata.google.internal/computeMetadata/v1/instance/id)
cd /tmp && curl -sSLo SophosSetup.sh "$URL" && chmod +x SophosSetup.sh
# No --products: the tenant's default licensed products are installed.
./SophosSetup.sh --group='GCP\sdr-lab' --override-hostname="gce-$IID"
