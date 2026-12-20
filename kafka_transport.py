"""Shared Kafka transport for the publisher and both consumer processes."""
import os
from urllib.parse import urlsplit


def broker_config(bootstrap=None):
    brokers = bootstrap or os.getenv("CADENCE_KAFKA_BOOTSTRAP_SERVERS", "127.0.0.1:9092")
    family = "v4" if brokers.startswith(("127.0.0.1:", "localhost:")) else "any"
    config = {"bootstrap.servers": brokers,
              "broker.address.family": os.getenv("CADENCE_KAFKA_ADDRESS_FAMILY", family)}
    mode = os.getenv("CADENCE_KAFKA_AUTH", "local")
    if mode == "local" and ":9098" not in brokers:
        return config
    if mode != "msk-iam":
        raise ValueError("Invalid Kafka authentication mode")
    region = os.environ["AWS_REGION"]
    for address in brokers.split(","):
        endpoint = urlsplit("//" + address)
        if (endpoint.port != 9098 or not endpoint.hostname or
                not endpoint.hostname.endswith(f".{region}.amazonaws.com") or
                endpoint.netloc != address or endpoint.username is not None):
            raise ValueError("Expected private regional MSK IAM brokers on port 9098")

    from aws_msk_iam_sasl_signer import MSKAuthTokenProvider

    def token(_config):
        value, expires_ms = MSKAuthTokenProvider.generate_auth_token(region)
        return value, expires_ms / 1000

    config.update({"security.protocol": "SASL_SSL", "sasl.mechanism": "OAUTHBEARER",
                   "oauth_cb": token, "ssl.endpoint.identification.algorithm": "https"})
    return config
