"""AWS client factory and error handling, modeled on the awslabs MCP servers.

Supports multi-profile access, adaptive retries, a descriptive user agent, and
translation of raw botocore errors into messages an agent can act on.
"""

from __future__ import annotations

import functools
from os import getenv
from typing import Any

from boto3 import Session
from botocore.config import Config
from botocore.exceptions import (
    BotoCoreError,
    ClientError,
    NoCredentialsError,
    ProfileNotFound,
)
from loguru import logger

from monitoring_mcp_server import MCP_SERVER_VERSION

DEFAULT_REGION = "us-east-1"

_CONFIG = Config(
    retries={"max_attempts": 5, "mode": "adaptive"},
    connect_timeout=10,
    read_timeout=60,
    user_agent_extra=f"md/monitoring#mcp#monitoring-mcp-server#{MCP_SERVER_VERSION}",
)


class AwsToolError(Exception):
    """A user-facing error with an actionable message."""


def resolve_region(region: str | None = None) -> str:
    """Resolve the effective region: explicit > AWS_REGION env > session > us-east-1."""
    if region:
        return region
    env = getenv("AWS_REGION") or getenv("AWS_DEFAULT_REGION")
    if env:
        return env
    try:
        return Session().region_name or DEFAULT_REGION
    except Exception:  # noqa: BLE001
        return DEFAULT_REGION


@functools.lru_cache(maxsize=32)
def _session(profile_name: str | None) -> Session:
    """Cache one boto3 Session per profile (sessions are thread-safe to reuse)."""
    try:
        return Session(profile_name=profile_name) if profile_name else Session()
    except ProfileNotFound as e:
        raise AwsToolError(
            f"AWS profile '{profile_name}' not found. Check ~/.aws/credentials "
            f"or unset the profile to use the default credential chain."
        ) from e


def get_aws_client(service_name: str, region: str | None = None, profile_name: str | None = None) -> Any:
    """Return a boto3 client for `service_name`, honoring region and profile overrides."""
    if profile_name is None:
        profile_name = getenv("AWS_PROFILE") or None
    session = _session(profile_name)
    return session.client(service_name, region_name=resolve_region(region), config=_CONFIG)


# Map common AWS error codes to guidance the model can relay to the user.
_ERROR_HINTS = {
    "AccessDenied": "The credentials lack permission for this call.",
    "AccessDeniedException": "The credentials lack permission for this call.",
    "UnauthorizedOperation": "The credentials lack permission for this call.",
    "UnrecognizedClientException": "Invalid credentials — the access key may be inactive or rotated.",
    "InvalidClientTokenId": "Invalid access key ID — it may have been deleted or rotated.",
    "SignatureDoesNotMatch": "The secret access key does not match the access key ID.",
    "ExpiredToken": "Temporary credentials expired. Refresh your SSO/STS session.",
    "ExpiredTokenException": "Temporary credentials expired. Refresh your SSO/STS session.",
    "RequestExpired": "Temporary credentials expired. Refresh your SSO/STS session.",
    "Throttling": "AWS throttled the request. Retry with a narrower time window.",
    "ThrottlingException": "AWS throttled the request. Retry with a narrower time window.",
    "RequestLimitExceeded": "AWS rate limit hit. Retry shortly or reduce the query size.",
    "ResourceNotFoundException": "The requested resource does not exist in this region.",
    "ClusterNotFoundException": "No such EKS cluster in this region.",
    "CacheClusterNotFound": "No such ElastiCache node in this region.",
    "DBInstanceNotFound": "No such RDS instance in this region.",
    "InvalidInstanceID.NotFound": "No such EC2 instance in this region.",
    "InvalidParameterValue": "One of the parameters was rejected by AWS — check ids and region.",
    "OptInRequired": "This region is not enabled for the account.",
}


def describe_aws_error(e: Exception, region: str, operation: str) -> str:
    """Build a readable, actionable error string from a botocore exception."""
    if isinstance(e, AwsToolError):
        return str(e)
    if isinstance(e, NoCredentialsError):
        return (
            "No AWS credentials found. Set AWS_PROFILE / AWS_REGION, or configure "
            "credentials with `aws configure`."
        )
    if isinstance(e, ClientError):
        err = e.response.get("Error", {})
        code = err.get("Code", "Unknown")
        msg = err.get("Message", str(e))
        hint = _ERROR_HINTS.get(code)
        base = f"{operation} failed in {region}: {code} — {msg}"
        return f"{base} {hint}" if hint else base
    if isinstance(e, BotoCoreError):
        return f"{operation} failed in {region}: {type(e).__name__} — {e}"
    return f"{operation} failed in {region}: {e}"


def handle_aws_errors(operation: str):
    """Decorator that converts botocore exceptions into AwsToolError with guidance.

    Tools stay readable while every AWS failure surfaces as an actionable message
    instead of a raw traceback.
    """

    def decorator(func):
        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            region = kwargs.get("region") or "the target region"
            try:
                return func(*args, **kwargs)
            except AwsToolError:
                raise
            except Exception as e:  # noqa: BLE001
                message = describe_aws_error(e, str(region), operation)
                logger.error(message)
                raise AwsToolError(message) from e

        return wrapper

    return decorator
