# mLock

## Project Layout

Consider - https://medium.com/@benbjohnson/standard-package-layout-7cdbc8391fc1

## Test Dependencies

I'm not sure how to use `mockgen` properly with gomod, so I'm doing a `GO111MODULE=on go get github.com/golang/mock/mockgen@latest` and then adding it to the path `export PATH="$HOME/go/bin:$PATH"`. :(

## Infrastructure teardown

Use Python 3, AWS CLI v2 and the sibling private configuration checkout. Both preview and apply read `../mLock-config/config/teardown.json`. It contains the expected AWS account, Lambda role paths, SQS queue names and SES domain. Review it if the deployment changes.

### Preview

Run `make destroy` from the repository root for a **read-only preview**. The default profile is `mLock-dev` in `us-west-1`. To change profiles, run `./bin/destroy.py --profile PROFILE`.

The preview lists the exact targets, including the Lambda execution roles and DynamoDB table IDs. It checks the queue listing if an SQS lookup reports a missing queue. A failed lookup is marked `unverified`. The preview completes the remaining checks and exits unsuccessfully if any lookup failed.

### Remove selected resources

Before applying, hand off guest access and thermostat control, freeze deployments, stop job producers and webhooks, and detach triggers and API routes. Verify ownership of each target, especially generic function and table names. Confirm other senders no longer need the SES identity.

**Deletion discards queued messages, table data and all versions of site objects.** Arrange any required backups first. Remove DNS references to the site before retiring CloudFront and S3.

1. Preview the exact targets with `make destroy TARGETS="SERVICE/NAME ..."`.
2. After reviewing the account and target list, run `make destroy-apply ACCOUNT_ID=ACCOUNT_ID TARGETS="SERVICE/NAME ..."` with the 12-digit account ID. The equivalent Python command is `./bin/destroy.py --apply ACCOUNT_ID SERVICE/NAME ...`.
3. Rerun the preview to verify what remains, including after a partial failure.

Apply checks the caller account and selected Lambda roles against the private configuration. It inspects every selected target before deleting any. Select the distribution and bucket together to disable and delete CloudFront first. The script also checks that the distribution is gone immediately before emptying the bucket.

### Scope

The script covers the deployed Lambda functions, two SQS queues, seven current DynamoDB tables, regional SES identity, CloudFront distribution and site bucket.

Review API Gateway, EventBridge, event source mappings, dead-letter queues, IAM roles and policies, CloudWatch logs and alarms, ACM, Route 53, legacy databases, snapshots and backups separately. Check for shared dependencies before removal. Retire external integrations, credentials and on-site services with the property operator, then reconcile remaining charges.

Run the offline tests with `python3 -m unittest discover -s bin -p 'test_destroy.py'` using Python 3.12. They use a temporary configuration and mock AWS calls.
