"""Exercise teardown safeguards without AWS credentials or a deployment checkout."""
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

import destroy


class TeardownTests(unittest.TestCase):
    def setUp(self):
        self.account = "1" * 12
        self.config = {
            "account": self.account,
            "lambda_roles": {"devices": "service-role/devices"},
            "sqs_queues": ["jobs"],
            "ses_domain": "example.com",
        }
        self.aws = Mock()
        self.enterContext(patch.object(destroy, "AWS", return_value=self.aws))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "teardown.json"
        self.enterContext(patch.object(destroy, "TEARDOWN_CONFIG", self.path))

    def invoke(self, *args):
        self.path.write_text(json.dumps(self.config))
        self.out = io.StringIO()
        with patch("sys.argv", ["destroy.py", *args]), redirect_stdout(self.out), redirect_stderr(self.out):
            destroy.main()

    def operations(self):
        return [call.args[:2] for call in self.aws.call_args_list]

    def test_preview_keeps_checking_after_a_denied_lookup(self):
        self.aws.side_effect = [{"Account": self.account}, RuntimeError("denied"), {}]
        with self.assertRaisesRegex(RuntimeError, "Preview incomplete"):
            self.invoke("lambda/devices", "ses/example.com")
        self.assertIn("unverified", self.out.getvalue())
        self.assertEqual(self.operations(), [
            ("sts", "get-caller-identity"), ("lambda", "get-function-configuration"),
            ("sesv2", "get-email-identity"),
        ])

    def test_apply_requires_an_account_and_exact_targets(self):
        for args in [(), ("123", "lambda/devices"), (self.account,), (self.account, "lambda/*")]:
            with self.subTest(args=args), self.assertRaises(SystemExit):
                self.invoke("--apply", *args)
        self.aws.assert_not_called()

    def test_invalid_private_targets_fail_before_aws_calls(self):
        for field, value in [("sqs_queues", ["jobs", "jobs"]), ("ses_domain", "")]:
            with self.subTest(field=field), patch.dict(self.config, {field: value}):
                with self.assertRaises(ValueError):
                    self.invoke()
        self.aws.assert_not_called()

    def test_apply_requires_caller_and_private_account_to_match(self):
        other = "2" * 12
        for caller, configured in [(other, self.account), (self.account, other)]:
            self.config["account"] = configured
            self.aws.return_value = {"Account": caller}
            with self.subTest(caller=caller), self.assertRaises(SystemExit):
                self.invoke("--apply", self.account, "lambda/devices")
            self.assertEqual(self.operations(), [("sts", "get-caller-identity")])
            self.aws.reset_mock()

    def test_role_mismatch_stops_apply(self):
        self.aws.side_effect = [{"Account": self.account}, ["function", "unexpected-role"]]
        with self.assertRaisesRegex(RuntimeError, "Execution role"):
            self.invoke("--apply", self.account, "lambda/devices")
        self.assertEqual(len(self.operations()), 2)

    def test_later_lookup_failure_prevents_earlier_deletion(self):
        role = f"arn:aws:iam::{self.account}:role/service-role/devices"
        self.aws.side_effect = [{"Account": self.account}, ["function", role], RuntimeError("denied")]
        with self.assertRaisesRegex(RuntimeError, "denied"):
            self.invoke("--apply", self.account, "lambda/devices", "ses/example.com")
        self.assertEqual(self.operations()[-1], ("sesv2", "get-email-identity"))
        self.assertNotIn(("lambda", "delete-function"), self.operations())

    def test_distribution_blocks_bucket_and_other_deletions(self):
        self.aws.side_effect = [{"Account": self.account}, {}, {}, {"ETag": "still-present"}]
        with self.assertRaisesRegex(RuntimeError, "before emptying"):
            self.invoke("--apply", self.account, "ses/example.com", f"s3/{destroy.SITE}")
        self.assertEqual(self.operations(), [
            ("sts", "get-caller-identity"), ("sesv2", "get-email-identity"),
            ("s3api", "head-bucket"), ("cloudfront", "get-distribution-config"),
        ])

    def test_queue_lookup_fallback_uses_only_exact_match(self):
        url = f"https://example.com/{self.account}/jobs"
        self.aws.side_effect = [{"Account": self.account}, None, {"QueueUrls": [url + "-old", url]}, {}]
        self.invoke("--apply", self.account, "sqs/jobs")
        self.aws.assert_called_with("sqs", "delete-queue", "--queue-url", url)

    def test_missing_queue_is_a_no_op(self):
        self.aws.side_effect = [{"Account": self.account}, None, {"QueueUrls": []}]
        self.invoke("--apply", self.account, "sqs/jobs")
        self.assertIn("absent", self.out.getvalue())
        self.assertEqual(self.operations()[-1], ("sqs", "list-queues"))
