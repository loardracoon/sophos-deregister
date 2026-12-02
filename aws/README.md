# sophos-deregister for AWS

Deletes the Sophos server record of a terminated EC2 instance (Auto Scaling groups or standalone). Pick one:

| | [Script](SCRIPT.md) | [Automated](AUTOMATED.md) |
|---|---|---|
| Runs | From your machine, with your AWS CLI credentials | As a Lambda function, deployed with AWS SAM |
| Record removed | At the next run, at least 2 h after the instance | Minutes after the instance (lifecycle hook) |
| Creates in AWS | Nothing | Lambda, EventBridge rules, Secrets Manager, KMS key, SQS, CloudWatch alarms |
| You need | Python + boto3, read-only access | Rights to deploy a CloudFormation stack with IAM roles |

Both start with the same step: instances install the Sophos agent at boot, registered as their instance ID or (any
hostname) reporting it to Sophos.

Also here: [`lab/`](lab/README.md), an end-to-end test of the automated option in a lab account. Background:
[How it works](../HOW-IT-WORKS.md), [Known issues, limitations and risks](../KNOWN-ISSUES.md).
