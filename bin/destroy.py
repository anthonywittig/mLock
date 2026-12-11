#!/usr/bin/env python3
"""Preview or remove individually selected mLock resources using AWS CLI v2."""
import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import unquote

REGION = "us-west-1"
SITE = "mlock-site"
DISTRIBUTION = "E3RMAC8N7J8VMP"
DEPLOY = Path(__file__).resolve().with_name("deploy-backend.sh")
TEARDOWN_CONFIG = DEPLOY.parents[2] / "mLock-config" / "config" / "teardown.json"


def load_config():
    try:
        config = json.loads(TEARDOWN_CONFIG.read_text())
    except FileNotFoundError:
        raise RuntimeError(f"Missing {TEARDOWN_CONFIG}. Check out the private configuration first.")
    if not isinstance(config, dict):
        raise ValueError("Expected a JSON object in the teardown configuration.")
    domain = config.get("ses_domain")
    queues = config.get("sqs_queues")
    if not isinstance(domain, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]*", domain):
        raise ValueError("Expected an SES domain in the teardown configuration.")
    if (not isinstance(queues, list) or not queues
            or any(not isinstance(q, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", q) for q in queues)
            or len(set(queues)) != len(queues)):
        raise ValueError("Expected distinct standard SQS queue names in the teardown configuration.")
    return config


def targets(config):
    # The deployer uses each Lambda directory's basename as the function name.
    functions = [Path(line.split()[1]).name for line in DEPLOY.read_text().splitlines()
                 if line.startswith("./deploy-lambda/run.sh ")]
    return {
        "lambda": functions,
        "sqs": config["sqs_queues"],
        "dynamodb": ["AuditLog_v1", "ClimateControl_v1", "Device_v1", "Miscellaneous_v1",
                     "Property_v2", "Unit_v2", "Users_v2"],
        "ses": [config["ses_domain"]],
        "cloudfront": [DISTRIBUTION],
        "s3": [SITE],
    }


class AWS:
    def __init__(self, profile):
        self.prefix = ["aws", "--profile", profile, "--region", REGION, "--output", "json",
                       "--no-cli-pager"]

    def __call__(self, *args, missing=()):
        proc = subprocess.run(self.prefix + list(args), text=True, capture_output=True,
                              env={**os.environ, "AWS_CLI_AUTO_PROMPT": "off"})
        if proc.returncode:
            match = re.search(r"An error occurred \(([^)]+)\)", proc.stderr)
            if match and match[1] in missing:
                return None
            raise RuntimeError(proc.stderr.strip() or f"AWS CLI exited with {proc.returncode}")
        return json.loads(proc.stdout) if proc.stdout.strip() else {}


def distribution(aws):
    return aws("cloudfront", "get-distribution-config", "--id", DISTRIBUTION,
               missing=("NoSuchDistribution",))


def inspect(aws, account, kind, name, expected_roles=None):
    if kind == "lambda":
        result = aws("lambda", "get-function-configuration", "--function-name", name,
                     "--query", "[FunctionArn,Role]", missing=("ResourceNotFoundException",))
        if result and expected_roles is not None:
            role = expected_roles.get(name)
            if not role or result[1] != f"arn:aws:iam::{account}:role/{role}":
                raise RuntimeError(f"Execution role for {name} differs from the teardown configuration.")
        return " via ".join(result) if result else None
    if kind == "sqs":
        result = aws("sqs", "get-queue-url", "--queue-name", name,
                     "--queue-owner-aws-account-id", account,
                     missing=("AWS.SimpleQueueService.NonExistentQueue", "QueueDoesNotExist"))
        if result:
            return result["QueueUrl"]
        # GetQueueUrl can return NonExistentQueue when access is denied.
        queues = aws("sqs", "list-queues", "--queue-name-prefix", name, "--page-size", "1000")
        return next((url for url in queues.get("QueueUrls", [])
                     if url.endswith(f"/{account}/{name}")), None)
    if kind == "dynamodb":
        result = aws("dynamodb", "describe-table", "--table-name", name, "--query",
                     "Table.[TableArn,TableId]", missing=("ResourceNotFoundException",))
        return " id=".join(result) if result else None
    if kind == "ses":
        result = aws("sesv2", "get-email-identity", "--email-identity", name,
                     missing=("NotFoundException",))
        return f"{name} ({REGION})" if result is not None else None
    if kind == "cloudfront":
        result = distribution(aws)
        if result:
            origins = result["DistributionConfig"]["Origins"]["Items"]
            return ", ".join(origin["DomainName"] for origin in origins)
        return None
    result = aws("s3api", "head-bucket", "--bucket", name, "--expected-bucket-owner", account,
                 missing=("404", "NoSuchBucket"))
    return f"s3://{name} (all versions)" if result is not None else None


def delete_distribution(aws):
    result = distribution(aws)
    if result is None:
        return
    config = result["DistributionConfig"]
    if config["Enabled"]:
        config["Enabled"] = False
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "distribution.json"
            path.write_text(json.dumps(config))
            aws("cloudfront", "update-distribution", "--id", DISTRIBUTION, "--if-match",
                result["ETag"], "--distribution-config", f"file://{path}")
    aws("cloudfront", "wait", "distribution-deployed", "--id", DISTRIBUTION)
    result = distribution(aws)
    if result and result["DistributionConfig"]["Enabled"]:
        raise RuntimeError("Distribution was re-enabled. Check for a concurrent deployment.")
    if result:
        aws("cloudfront", "delete-distribution", "--id", DISTRIBUTION, "--if-match", result["ETag"])


def require_distribution_removed(aws):
    if distribution(aws) is not None:
        raise RuntimeError(f"Remove cloudfront/{DISTRIBUTION} before emptying s3/{SITE}.")


def delete_bucket(aws, account):
    require_distribution_removed(aws)
    args = ["--bucket", SITE, "--expected-bucket-owner", account]
    # Re-list the first page after each deletion so retries also handle delete markers.
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "objects.json"
        while True:
            page = aws("s3api", "list-object-versions", *args, "--no-paginate",
                       "--max-keys", "1000", "--encoding-type", "url")
            objects = [{"Key": unquote(obj["Key"]), "VersionId": obj["VersionId"]}
                       for group in ("Versions", "DeleteMarkers") for obj in page.get(group, [])]
            if not objects:
                break
            path.write_text(json.dumps({"Objects": objects, "Quiet": True}))
            response = aws("s3api", "delete-objects", *args, "--delete", f"file://{path}")
            if response.get("Errors"):
                raise RuntimeError(f"S3 object deletion failed: {response['Errors'][0]['Code']}")
    aws("s3api", "delete-bucket", *args)


def destroy(aws, account, kind, name, details):
    if kind == "lambda":
        aws("lambda", "delete-function", "--function-name", name)
    elif kind == "sqs":
        aws("sqs", "delete-queue", "--queue-url", details)
    elif kind == "dynamodb":
        aws("dynamodb", "delete-table", "--table-name", name)
        aws("dynamodb", "wait", "table-not-exists", "--table-name", name)
    elif kind == "ses":
        aws("sesv2", "delete-email-identity", "--email-identity", name)
    elif kind == "cloudfront":
        delete_distribution(aws)
    elif kind == "s3":
        delete_bucket(aws, account)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", default="mLock-dev")
    parser.add_argument("--apply", metavar="ACCOUNT_ID",
                        help="delete the named targets in this account after review")
    parser.add_argument("targets", nargs="*", metavar="SERVICE/NAME",
                        help="exact targets from the preview (default: preview all)")
    args = parser.parse_args()
    if args.apply is not None and (not re.fullmatch(r"[0-9]{12}", args.apply) or not args.targets):
        parser.error("--apply requires a 12-digit AWS account ID and at least one exact target")
    config = load_config()
    known = [f"{kind}/{name}" for kind, names in targets(config).items() for name in names]
    unknown = set(args.targets) - set(known)
    if unknown:
        parser.error("unknown targets: " + ", ".join(sorted(unknown)))
    aws = AWS(args.profile)
    account = aws("sts", "get-caller-identity")["Account"]
    if args.apply is not None and args.apply != account:
        parser.error(f"profile {args.profile} is using account {account}")
    expected_roles = None
    if args.apply:
        if config.get("account") != account:
            parser.error(f"account {account} differs from the mLock teardown configuration")
        expected_roles = config.get("lambda_roles")
        if not isinstance(expected_roles, dict):
            parser.error("lambda_roles must be a mapping in the teardown configuration")
    print(f"{'Apply' if args.apply else 'Preview'} | {args.profile} | {account} | {REGION}", flush=True)
    found = []
    unverified = []
    for target in known:
        if args.targets and target not in args.targets:
            continue
        kind, name = target.split("/", 1)
        try:
            details = inspect(aws, account, kind, name, expected_roles)
        except RuntimeError as exc:
            if args.apply:
                raise
            print(f"{target:<43} unverified: {exc}", file=sys.stderr, flush=True)
            unverified.append(target)
            continue
        print(f"{target:<43} {details if details is not None else 'absent'}", flush=True)
        if details is not None:
            found.append((kind, name, details))
    if unverified:
        raise RuntimeError("Preview incomplete. Could not verify: " + ", ".join(unverified))
    if args.apply:
        present = {kind for kind, name, details in found}
        if "s3" in present and "cloudfront" not in present:
            require_distribution_removed(aws)
        for kind, name, details in found:
            print(f"Removing {kind}/{name}", flush=True)
            destroy(aws, account, kind, name, details)


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, ValueError) as exc:
        sys.exit(str(exc))
