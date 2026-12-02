# Known issues, limitations and risks

Applies to both options and all clouds. Cloud-specific items are at the end of each cloud's `AUTOMATED.md`.

## Validation status

| Cloud | Automated option | Script option |
|---|---|---|
| AWS | Unit tests. Deployed in a lab account with Amazon Linux 2023 instances: lifecycle-hook, state-change and reconcile paths, dry run and real deletion, hostname and `cloud_id` strategies, fixed reused names, idempotent second events. Windows instances and the CloudTrail fallback (terminations older than EC2's retention) were not exercised. | Unit tests. Uses the same reconciliation code as the function. |
| Google Cloud | Unit tests and `terraform validate` only. **Not yet deployed end to end.** | Unit tests. |
| Azure | Unit tests. Deployed in a lab subscription (Flex Consumption) with an Ubuntu 22.04 Flexible scale set: scale-out and scale-in, direct VM delete, reconcile (Activity Log evidence and the 2 h wait), dry run and real deletion. Duplicate records, reconciliation deletes, watched subscriptions other than the function's own, and Windows were not exercised. | Unit tests. VM inventory and Activity Log read through `az login` in the lab subscription; not yet run end to end against Sophos. |

## Known issues

Behaviors observed in tests or not stated in the Sophos API documentation. The code is written around them, but they can
change without notice.

- **Reusing a hostname does not reuse the Sophos record.** Every new VM registers a new record, even with the same name,
  so groups with fixed names accumulate records with the same hostname. Use `cloud_id` on AWS for that case.
- **`lastSeenAt` and `health` are not liveness signals.** Records of instances that were already terminated have shown a
  `lastSeenAt` later than the termination and `health=good`. The code never uses them as evidence.
- **Undocumented API details the code relies on:**
  - The group path is built from `groupHierarchy`, because the docs do not say whether `group.name` is a full path.
  - `cloud.instanceId` is documented for AWS and Azure only.
  - The case sensitivity of `hostnameContains` is not documented, so exact matching is done client-side.
  - A 404 on `DELETE` is not documented; it is treated as "already deleted".
- **The termination time on AWS comes from parsing EC2's `StateTransitionReason` text.** If its format changes,
  reconciliation counts the wait from "now" and later falls back to CloudTrail. Deletions get delayed; they never happen
  early.
- **License usage lags.** The Sophos Licensing API reflected changes within minutes in tests, but the refresh schedule is
  not documented. Check usage in Fusion rather than assuming it is real time.

## Limitations

- **One Sophos tenant per deployment or run, server records only** (`type=server`). Workstations and other device types
  are out of scope.
- **The agent must be installed at boot.** Images with the agent already registered (gold images that keep the agent
  identity, or a baked `--override-hostname`) produce clones that the code cannot tell apart. It aborts instead of
  deleting.
- **Reconciliation needs an instance ID it can read from the Sophos record:** the hostname strategy (all clouds) or
  `cloud_id` (AWS). With the AWS tag or DynamoDB strategies, only the automated option's event mode works.
- **Evidence has a retention window:** CloudTrail keeps 90 days (AWS), the Admin Activity audit log 400 days (GCP)
  and the Activity Log 90 days (Azure). Older terminations are left to the native inactive-device rule, so **run the
  script at least every 80 days** on AWS and Azure.
- **No automatic retries.** A failed event raises an alert (AWS and Azure also keep a dead-letter copy); the next reconciliation
  picks it up.
- **API rate limits.** Sophos enforces 100 calls per minute per credential. Listing all servers (`cloud_id`,
  reconciliation) costs pages in proportion to tenant size, so large tenants with big scale-in bursts may hit 429s,
  which are retried at most 3 times.
- **Windows is not validated.** Neither the Windows installer flags (they vary between versions) nor the Windows agent
  reporting `cloud.instanceId` have been tested.

## Risks

- **Deleting the record of a live VM.** On Windows, deleting a device also turns off its protection (the agent stays
  installed). A deleted record can be restored for 30 days. The safety rules make this unlikely, so the remaining risk
  comes mostly from **configuration**:
  - group prefixes that are too broad: `AWS` also matches `AWSLegacy\…`, so end prefixes with `\`;
  - several accounts, regions, projects or subscriptions sharing one tenant and one group prefix, while only some of
    them are inventoried;
  - a hostname template that also matches non-autoscaled servers.
- **The API credential can delete any device in the tenant.** The group allow-list is enforced by this code, not by
  Sophos. Use the least-privileged role, rotate it, and restrict who can change the function or run the script. With
  the script option, the credential is on the operator's machine during the run.
- **The installer URL contains the tenant's registration token.** Keep it in a parameter or secret store, never in
  plain user data or startup scripts.
- **License and billing assumptions.** This code lowers the counted usage. It does not change how your contract
  measures ephemeral servers (peak vs average), so confirm that with Sophos or your partner.
- **Provider changes.** Changes in the Sophos API or in cloud event formats can break matching or evidence. Most such
  failures are fail-safe (`skip` or `abort`), but re-run the lab after platform updates; unit tests cannot catch
  them.
- **Cost.** Script option: none in the cloud (read-only API calls). Automated option: small but not zero (functions,
  logs, alarms, secrets, KMS on AWS, schedulers).
