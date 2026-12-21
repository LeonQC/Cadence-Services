"""No cloud access. Exercise client options using synthetic endpoints."""
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

import redis
from redis.connection import SSLConnection

sys.path.insert(0, str(Path.cwd()))
from cache_config import redis_url
from kafka_transport import broker_config


class CloudClients(unittest.TestCase):
    def test_local(self):
        with patch.dict(os.environ, {"REDIS_URL":"redis://redis:6379/2"}, clear=True):
            self.assertEqual(redis_url(), "redis://redis:6379/2")
            self.assertNotIn("oauth_cb", broker_config("kafka:9092"))
            with self.assertRaises(ValueError):
                broker_config("broker:9098")

    def test_tls(self):
        with patch.dict(os.environ, CADENCE_REDIS_HOST="primary.test.cache.amazonaws.com",
                        CADENCE_REDIS_TOKEN="test:pass/word"):
            client = redis.Redis.from_url(redis_url())
            pool = client.connection_pool
            self.assertIs(pool.connection_class, SSLConnection)
            self.assertEqual(pool.connection_kwargs["password"], "test:pass/word")
            self.assertEqual(pool.connection_kwargs["ssl_cert_reqs"], "required")
            self.assertTrue(pool.connection_kwargs["ssl_check_hostname"])
            os.environ["CADENCE_REDIS_TOKEN"] = ""
            with self.assertRaises(RuntimeError):
                redis_url()

    def test_msk(self):
        with patch.dict(os.environ, CADENCE_KAFKA_AUTH="msk-iam", AWS_REGION="us-west-2"):
            options = broker_config("boot-test.c1.kafka-serverless.us-west-2.amazonaws.com:9098")
            self.assertEqual(options["security.protocol"], "SASL_SSL")
            self.assertEqual(options["sasl.mechanism"], "OAUTHBEARER")
            with patch("aws_msk_iam_sasl_signer.MSKAuthTokenProvider.generate_auth_token",
                       return_value=("test", 1800000000000)) as signer:
                self.assertEqual(options["oauth_cb"](""), ("test", 1800000000))
                signer.assert_called_once_with("us-west-2")
            for wrong in ("kafka:9092", "example.org:9098", "boot.x.us-east-1.amazonaws.com:9098"):
                with self.assertRaises(ValueError):
                    broker_config(wrong)


if __name__ == "__main__":
    unittest.main()
