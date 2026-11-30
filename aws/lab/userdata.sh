#!/bin/bash
# Lab instance user data: installs the Sophos agent registered with the EC2 instance id as hostname.
set -euo pipefail

# Installer URL (contains the tenant token) lives in SSM Parameter Store; the instance role can read it.
TOKEN=$(curl -sX PUT http://169.254.169.254/latest/api/token -H 'X-aws-ec2-metadata-token-ttl-seconds: 300')
IID=$(curl -s -H "X-aws-ec2-metadata-token: $TOKEN" http://169.254.169.254/latest/meta-data/instance-id)
REGION=$(curl -s -H "X-aws-ec2-metadata-token: $TOKEN" http://169.254.169.254/latest/meta-data/placement/region)
URL=$(aws ssm get-parameter --region "$REGION" --name /sdr-lab/linux-installer-url --with-decryption \
      --query Parameter.Value --output text)
cd /tmp && curl -sSLo SophosSetup.sh "$URL" && chmod +x SophosSetup.sh
# No --products: the tenant's default licensed products are installed.
./SophosSetup.sh --group='AWS\sdr-lab' --override-hostname="$IID"
