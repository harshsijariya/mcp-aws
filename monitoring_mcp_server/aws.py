"""AWS client helpers and shared CloudWatch utilities.

Credentials come from the standard AWS credential chain (env vars, shared config,
SSO, or instance/EKS IRSA role). The default region can be set with AWS_REGION.
All operations are read-only.
"""

import os
from datetime import datetime, timedelta, timezone
from typing import Any

import boto3
from botocore.config import Config
from loguru import logger

DEFAULT_REGION = os.environ.get("AWS_REGION", os.environ.get("AWS_DEFAULT_REGION", "us-east-1"))

_BOTO_CONFIG = Config(
    retries={"max_attempts": 3, "mode": "standard"},
    user_agent_extra="monitoring-mcp-server/0.1.0",
)


def get_client(service: str, region: str | None = None) -> Any:
    """Return a boto3 client for a service in the given region (or the default)."""
    session_kwargs: dict[str, Any] = {}
    profile = os.environ.get("AWS_PROFILE")
    if profile:
        session_kwargs["profile_name"] = profile
    session = boto3.Session(**session_kwargs)
    return session.client(service, region_name=region or DEFAULT_REGION, config=_BOTO_CONFIG)


def resolve_time_range(period_minutes: int) -> tuple[datetime, datetime]:
    """Return (start, end) UTC datetimes spanning the last `period_minutes`."""
    end = datetime.now(timezone.utc)
    start = end - timedelta(minutes=max(1, period_minutes))
    return start, end


def get_metric_statistics(
    namespace: str,
    metric_name: str,
    dimensions: list[dict[str, str]],
    period_minutes: int = 60,
    stat: str = "Average",
    period_seconds: int = 300,
    unit: str | None = None,
    region: str | None = None,
) -> dict[str, Any]:
    """Fetch a single CloudWatch metric series and return a compact summary.

    Returns the datapoints (sorted by time) plus latest/min/max/avg helpers so
    an agent can reason about the metric without extra math.
    """
    cw = get_client("cloudwatch", region)
    start, end = resolve_time_range(period_minutes)

    kwargs: dict[str, Any] = {
        "Namespace": namespace,
        "MetricName": metric_name,
        "Dimensions": dimensions,
        "StartTime": start,
        "EndTime": end,
        "Period": period_seconds,
        "Statistics": [stat],
    }
    if unit:
        kwargs["Unit"] = unit

    resp = cw.get_metric_statistics(**kwargs)
    points = sorted(resp.get("Datapoints", []), key=lambda d: d["Timestamp"])

    series = [
        {"timestamp": p["Timestamp"].isoformat(), "value": p.get(stat), "unit": p.get("Unit")}
        for p in points
    ]
    values = [p[stat] for p in points if stat in p]

    summary: dict[str, Any] = {
        "namespace": namespace,
        "metric_name": metric_name,
        "dimensions": dimensions,
        "statistic": stat,
        "period_seconds": period_seconds,
        "window_minutes": period_minutes,
        "datapoint_count": len(series),
        "datapoints": series,
    }
    if values:
        summary.update(
            latest=series[-1]["value"],
            minimum=min(values),
            maximum=max(values),
            average=round(sum(values) / len(values), 4),
        )
    else:
        summary["note"] = "No datapoints returned for this window (check dimensions/region/time)."
    return summary


def batch_metrics(
    namespace: str,
    metrics: list[dict[str, Any]],
    dimensions: list[dict[str, str]],
    period_minutes: int,
    period_seconds: int,
    region: str | None,
) -> dict[str, Any]:
    """Fetch several metrics for the same dimension set and return keyed results."""
    out: dict[str, Any] = {}
    for m in metrics:
        name = m["name"]
        try:
            out[name] = get_metric_statistics(
                namespace=namespace,
                metric_name=name,
                dimensions=dimensions,
                period_minutes=period_minutes,
                stat=m.get("stat", "Average"),
                period_seconds=period_seconds,
                unit=m.get("unit"),
                region=region,
            )
        except Exception as e:  # noqa: BLE001 - surface per-metric errors, keep going
            logger.warning(f"metric {name} failed: {e}")
            out[name] = {"error": str(e)}
    return out
