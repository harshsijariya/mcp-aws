"""CloudWatch metric engine built on GetMetricData.

Why GetMetricData rather than GetMetricStatistics: one request can carry up to
500 metric queries, so a full health snapshot for a resource costs a single API
call instead of one call per metric. It also returns values in guaranteed
chronological order and pages cleanly via NextToken.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from monitoring_mcp_server.aws_client import get_aws_client
from monitoring_mcp_server.models import MetricSeries

# CloudWatch retains finer-grained data for shorter periods. Requesting a period
# that is too small for the window returns nothing, so pick the smallest period
# that is both valid for the window and keeps the datapoint count reasonable.
#   < 3 hours old   -> 1s/5s/10s/30s high resolution
#   <= 15 days      -> 60s
#   <= 63 days      -> 300s
#   <= 455 days     -> 3600s
_PERIOD_LADDER = [60, 300, 900, 3600, 21600, 86400]
_MAX_DATAPOINTS = 180


@dataclass(frozen=True)
class MetricSpec:
    """One metric to fetch: CloudWatch name, statistic, and unit."""

    name: str
    stat: str = "Average"
    unit: str | None = None
    label: str | None = None


def auto_period(window_minutes: int, requested: int | None = None) -> int:
    """Choose a period that respects CloudWatch retention and caps datapoint count."""
    if requested:
        return requested
    window_seconds = window_minutes * 60
    # Enforce retention floors.
    if window_minutes > 63 * 24 * 60:
        floor = 3600
    elif window_minutes > 15 * 24 * 60:
        floor = 300
    else:
        floor = 60
    for period in _PERIOD_LADDER:
        if period >= floor and window_seconds / period <= _MAX_DATAPOINTS:
            return period
    return 86400


def time_window(window_minutes: int) -> tuple[datetime, datetime]:
    """Return (start, end) UTC datetimes for the trailing window."""
    end = datetime.now(timezone.utc)
    return end - timedelta(minutes=max(1, window_minutes)), end


def _summarize(spec: MetricSpec, label: str, timestamps: list, values: list, period: int) -> MetricSeries:
    """Fold a raw CloudWatch result into a MetricSeries with derived statistics."""
    points = [
        {"t": ts.isoformat() if hasattr(ts, "isoformat") else str(ts), "v": v}
        for ts, v in zip(timestamps, values)
    ]
    if not values:
        return MetricSeries(
            metric_name=spec.name,
            statistic=spec.stat,
            unit=spec.unit,
            period_seconds=period,
            datapoint_count=0,
            datapoints=[],
            note="No data in this window (metric may not be published for this resource).",
        )
    return MetricSeries(
        metric_name=spec.name,
        statistic=spec.stat,
        unit=spec.unit,
        period_seconds=period,
        datapoint_count=len(values),
        latest=values[-1],
        minimum=min(values),
        maximum=max(values),
        average=round(sum(values) / len(values), 4),
        datapoints=points,
        label=label,
    )


def fetch_metrics(
    namespace: str,
    specs: list[MetricSpec],
    dimensions: list[dict[str, str]],
    window_minutes: int = 60,
    period_seconds: int | None = None,
    region: str | None = None,
    profile_name: str | None = None,
    include_datapoints: bool = True,
) -> dict[str, MetricSeries]:
    """Fetch many metrics for one dimension set in a single GetMetricData call.

    Returns a dict keyed by metric name. Metrics with no data are still present,
    carrying a `note` explaining the gap — an agent can then distinguish
    "healthy but idle" from "metric not published".
    """
    cw = get_aws_client("cloudwatch", region, profile_name)
    start, end = time_window(window_minutes)
    period = auto_period(window_minutes, period_seconds)

    queries: list[dict[str, Any]] = []
    index_to_spec: dict[str, MetricSpec] = {}
    for i, spec in enumerate(specs):
        qid = f"m{i}"
        index_to_spec[qid] = spec
        stat_block: dict[str, Any] = {
            "Metric": {
                "Namespace": namespace,
                "MetricName": spec.name,
                "Dimensions": list(dimensions),
            },
            "Period": period,
            "Stat": spec.stat,
        }
        if spec.unit:
            stat_block["Unit"] = spec.unit
        queries.append({"Id": qid, "MetricStat": stat_block, "ReturnData": True})

    results: dict[str, MetricSeries] = {}
    next_token: str | None = None
    collected: dict[str, dict[str, list]] = {}

    while True:
        kwargs: dict[str, Any] = {
            "MetricDataQueries": queries,
            "StartTime": start,
            "EndTime": end,
            "ScanBy": "TimestampAscending",
        }
        if next_token:
            kwargs["NextToken"] = next_token
        resp = cw.get_metric_data(**kwargs)

        for item in resp.get("MetricDataResults", []):
            bucket = collected.setdefault(
                item["Id"], {"timestamps": [], "values": [], "label": item.get("Label", "")}
            )
            bucket["timestamps"].extend(item.get("Timestamps", []))
            bucket["values"].extend(item.get("Values", []))

        next_token = resp.get("NextToken")
        if not next_token:
            break

    for qid, spec in index_to_spec.items():
        bucket = collected.get(qid, {"timestamps": [], "values": [], "label": spec.name})
        series = _summarize(spec, bucket.get("label", spec.name), bucket["timestamps"], bucket["values"], period)
        if not include_datapoints:
            series.datapoints = []
        results[spec.label or spec.name] = series

    return results
