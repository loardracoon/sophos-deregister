# sophos-deregister

Deletes the Sophos Fusion (Sophos Central) **server** record of a cloud VM after the VM is terminated, so its XDR
license is released instead of counting for 30 more days. For autoscaling groups on AWS, Google Cloud and Azure.

> [!IMPORTANT]
> **Unofficial example, not a Sophos product.** Not developed, endorsed or supported by Sophos, and provided with no
> warranty ([LICENSE](LICENSE)). Validate it in a lab account and a test tenant first, and read
> [Known issues, limitations and risks](KNOWN-ISSUES.md).

## 1. Choose an option

| | **Script** | **Automated** |
|---|---|---|
| What it is | A command you run (by hand or from cron/Task Scheduler) | A function deployed in your cloud |
| When a record goes away | At the next run, at least 2 h after the VM | Minutes after the VM |
| Creates in your cloud | Nothing | Function, event routing, secret store, logs, alert |
| Cost in your cloud | None (read-only API calls) | Cents to a few dollars a month |
| You need | Python, your cloud CLI login, read-only access | Rights to deploy the stack |
| Good for | Small environments, occasional scale-in, a first trial | Frequent autoscaling, no one to run a script |

**Not sure?** Pick **Script** if you can accept the license being released hours later, want nothing created in your
cloud, and someone or some machine can run it at least weekly. Otherwise pick **Automated**.

## 2. Choose your cloud

| Cloud | Script | Automated |
|---|---|---|
| **AWS** (EC2, Auto Scaling groups) | [aws/SCRIPT.md](aws/SCRIPT.md) | [aws/AUTOMATED.md](aws/AUTOMATED.md) (Lambda, SAM) |
| **Azure** (VMs, Flexible scale sets) | [azure/SCRIPT.md](azure/SCRIPT.md) | [azure/AUTOMATED.md](azure/AUTOMATED.md) (Functions, Terraform) |
| **Google Cloud** (Compute Engine, MIGs) | [gcp/SCRIPT.md](gcp/SCRIPT.md) | [gcp/AUTOMATED.md](gcp/AUTOMATED.md) (Cloud Functions, Terraform) |

Each cloud folder is self-contained: copy only the one you need.

## 3. What every option has in common

- **The VMs must register in Sophos with a predictable name** (or, on AWS, report their instance ID). Each guide starts
  with the boot script that does it.
- **Nothing is deleted until you say so:** the first runs are a dry run that only reports what it would delete.
- **Only servers in the Sophos groups you allow** can be deleted, and only with proof from the cloud that the VM is gone.
- **Every decision is logged** as one JSON line, and a deleted record can be restored in Fusion for 30 days.

## More

- [How it works](HOW-IT-WORKS.md): the problem, the two modes, safety rules, settings, repository layout, tests.
- [Known issues, limitations and risks](KNOWN-ISSUES.md), including what has been validated in each cloud.

## License

MIT. See [LICENSE](LICENSE). Provided as is, without warranty or support. Sophos, Sophos Central, Sophos Fusion and
Sophos XDR are trademarks of Sophos Ltd; AWS, Google Cloud and Microsoft Azure are trademarks of their owners. This
project is not affiliated with them.
