"""CloudWatch alarms and generic metric access."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Annotated, Any

from loguru import logger
from mcp.server.fastmcp import FastMCP
from pydantic import Field

from monitoring_mcp_server.aws_client import get_aws_client, handle_aws_errors, resolve_region
from monitoring_mcp_server.metrics import MetricSpec, auto_period, fetch_metrics
from monitoring_mcp_server.models import AlarmsResponse, AlarmSummary, MetricsResponse


def _metric_alarm(a: dict[str, Any]) -> AlarmSummary:
    return AlarmSummary(
        alarm_name=a.get("AlarmName", ""),
        alarm_type="MetricAlarm",
        state=a.get("StateValue"),
        state_reason=a.get("StateReason"),
        metric_name=a.get("MetricName"),
        namespace=a.get("Namespace"),
        dimensions={d["Name"]: d["Value"] for d in a.get("Dimensions", [])},
        threshold=a.get("Threshold"),
        comparison_operator=a.get("ComparisonOperator"),
        evaluation_periods=a.get("EvaluationPeriods"),
        state_updated_at=(
            a["StateUpdatedTimestamp"].isoformat() if a.get("StateUpdatedTimestamp") else None
        ),
        actions_enabled=a.get("ActionsEnabled"),
    )


def _composite_alarm(a: dict[str, Any]) -> AlarmSummary:
    return AlarmSummary(
        alarm_name=a.get("AlarmName", ""),
        alarm_type="CompositeAlarm",
        state=a.get("StateValue"),
        state_reason=a.get("StateReason"),
        state_updated_at=(
            a["StateUpdatedTimestamp"].isoformat() if a.get("StateUpdatedTimestamp") else None
        ),
        actions_enabled=a.get("ActionsEnabled"),
    )


def register(mcp: FastMCP) -> None:
    """Register CloudWatch alarm and metric tools."""

    @mcp.tool()
    @handle_aws_errors("get_active_alarms")
    def get_active_alarms(
        region: Annotated[str | None, Field(description="AWS region. Defaults to AWS_REGION.")] = None,
        max_items: Annotated[int, Field(description="Maximum alarms to return (default 50).")] = 50,
        profile_name: Annotated[str | None, Field(description="AWS profile name override.")] = None,
    ) -> AlarmsResponse:
        """Get every CloudWatch alarm currently in ALARM state.

        Includes both metric and composite alarms. Start here for an operational
        overview of what is firing right now.
        """
        region = resolve_region(region)
        cw = get_aws_client("cloudwatch", region, profile_name)
        pages = cw.get_paginator("describe_alarms").paginate(
            StateValue="ALARM",
            AlarmTypes=["MetricAlarm", "CompositeAlarm"],
            PaginationConfig={"MaxItems": max_items + 1},
        )
        alarms: list[AlarmSummary] = []
        total = 0
        for page in pages:
            for a in page.get("MetricAlarms", []):
                total += 1
                if len(alarms) < max_items:
                    alarms.append(_metric_alarm(a))
            for a in page.get("CompositeAlarms", []):
                total += 1
                if len(alarms) < max_items:
                    alarms.append(_composite_alarm(a))

        has_more = total > len(alarms)
        logger.info(f"get_active_alarms: {len(alarms)} active in {region}")
        return AlarmsResponse(
            region=region,
            count=len(alarms),
            alarms=alarms,
            has_more_results=has_more,
            message="No active alarms — everything is in OK or INSUFFICIENT_DATA."
            if not alarms
            else (f"Showing {len(alarms)} of {total} (more available)." if has_more else None),
        )

    @mcp.tool()
    @handle_aws_errors("describe_alarms")
    def describe_alarms(
        region: Annotated[str | None, Field(description="AWS region. Defaults to AWS_REGION.")] = None,
        alarm_name_prefix: Annotated[
            str | None, Field(description="Only alarms whose name starts with this prefix.")
        ] = None,
        state: Annotated[
            str, Field(description="Filter by state: OK, ALARM, INSUFFICIENT_DATA, or all.")
        ] = "all",
        max_items: Annotated[int, Field(description="Maximum alarms to return (default 50).")] = 50,
        profile_name: Annotated[str | None, Field(description="AWS profile name override.")] = None,
    ) -> AlarmsResponse:
        """List CloudWatch alarms, optionally filtered by name prefix and state.

        Use this to audit alarm coverage — for example, finding alarms stuck in
        INSUFFICIENT_DATA, which usually means the metric stopped reporting.
        """
        region = resolve_region(region)
        cw = get_aws_client("cloudwatch", region, profile_name)
        kwargs: dict[str, Any] = {
            "AlarmTypes": ["MetricAlarm", "CompositeAlarm"],
            "PaginationConfig": {"MaxItems": max_items + 1},
        }
        if alarm_name_prefix:
            kwargs["AlarmNamePrefix"] = alarm_name_prefix
        if state and state.lower() != "all":
            kwargs["StateValue"] = state.upper()

        alarms: list[AlarmSummary] = []
        total = 0
        for page in cw.get_paginator("describe_alarms").paginate(**kwargs):
            for a in page.get("MetricAlarms", []):
                total += 1
                if len(alarms) < max_items:
                    alarms.append(_metric_alarm(a))
            for a in page.get("CompositeAlarms", []):
                total += 1
                if len(alarms) < max_items:
                    alarms.append(_composite_alarm(a))

        has_more = total > len(alarms)
        return AlarmsResponse(
            region=region,
            count=len(alarms),
            alarms=alarms,
            has_more_results=has_more,
            message="No alarms matched the filters." if not alarms else None,
        )

    @mcp.tool()
    @handle_aws_errors("get_alarm_history")
    def get_alarm_history(
        alarm_name: Annotated[str, Field(description="Exact alarm name.")],
        region: Annotated[str | None, Field(description="AWS region. Defaults to AWS_REGION.")] = None,
        hours: Annotated[int, Field(description="How far back to look, in hours (default 24).")] = 24,
        max_items: Annotated[int, Field(description="Maximum history items (default 50).")] = 50,
        profile_name: Annotated[str | None, Field(description="AWS profile name override.")] = None,
    ) -> dict[str, Any]:
        """Get state-transition history for an alarm.

        Shows when it moved between OK / ALARM / INSUFFICIENT_DATA and why —
        essential for telling a one-off spike from a flapping alarm.
        """
        region = resolve_region(region)
        cw = get_aws_client("cloudwatch", region, profile_name)
        end = datetime.now(timezone.utc)
        start = end - timedelta(hours=max(1, hours))
        pages = cw.get_paginator("describe_alarm_history").paginate(
            AlarmName=alarm_name,
            HistoryItemType="StateUpdate",
            StartDate=start,
            EndDate=end,
            ScanBy="TimestampDescending",
            PaginationConfig={"MaxItems": max_items},
        )
        items = []
        for page in pages:
            for h in page.get("AlarmHistoryItems", []):
                items.append(
                    {
                        "timestamp": h["Timestamp"].isoformat() if h.get("Timestamp") else None,
                        "summary": h.get("HistorySummary"),
                    }
                )
        return {
            "alarm_name": alarm_name,
            "region": region,
            "hours": hours,
            "transition_count": len(items),
            "history": items,
            "message": "No state transitions in this window." if not items else None,
        }

    @mcp.tool()
    @handle_aws_errors("get_metric_data")
    def get_metric_data(
        namespace: Annotated[str, Field(description="CloudWatch namespace, e.g. AWS/ApplicationELB.")],
        metric_name: Annotated[str, Field(description="Metric name, e.g. TargetResponseTime.")],
        dimensions: Annotated[
            dict[str, str] | None,
            Field(description='Dimensions as a mapping, e.g. {"LoadBalancer": "app/my-lb/abc"}.'),
        ] = None,
        stat: Annotated[
            str, Field(description="Statistic: Average, Sum, Minimum, Maximum, SampleCount, or p95.")
        ] = "Average",
        region: Annotated[str | None, Field(description="AWS region. Defaults to AWS_REGION.")] = None,
        window_minutes: Annotated[int, Field(description="Look-back window in minutes.")] = 60,
        period_seconds: Annotated[
            int | None, Field(description="Datapoint period. Auto-selected if omitted.")
        ] = None,
        profile_name: Annotated[str | None, Field(description="AWS profile name override.")] = None,
    ) -> MetricsResponse:
        """Fetch any CloudWatch metric by namespace, name, and dimensions.

        An escape hatch for services without a dedicated tool here — ALB, Lambda,
        SQS, custom application metrics, and so on.
        """
        region = resolve_region(region)
        dims = [{"Name": k, "Value": v} for k, v in (dimensions or {}).items()]
        metrics = fetch_metrics(
            namespace=namespace,
            specs=[MetricSpec(metric_name, stat)],
            dimensions=dims,
            window_minutes=window_minutes,
            period_seconds=period_seconds,
            region=region,
            profile_name=profile_name,
        )
        return MetricsResponse(
            resource_id=f"{namespace}/{metric_name}",
            resource_type="cloudwatch-metric",
            region=region,
            window_minutes=window_minutes,
            period_seconds=auto_period(window_minutes, period_seconds),
            metrics=metrics,
        )

    @mcp.tool()
    @handle_aws_errors("list_metrics")
    def list_metrics(
        namespace: Annotated[str, Field(description="CloudWatch namespace to enumerate.")],
        metric_name: Annotated[
            str | None, Field(description="Optional exact metric name to filter on.")
        ] = None,
        region: Annotated[str | None, Field(description="AWS region. Defaults to AWS_REGION.")] = None,
        max_items: Annotated[int, Field(description="Maximum metrics to return (default 100).")] = 100,
        profile_name: Annotated[str | None, Field(description="AWS profile name override.")] = None,
    ) -> dict[str, Any]:
        """Discover which metrics and dimension combinations exist in a namespace.

        Use this when you know the service but not the exact dimension values to
        pass to get_metric_data.
        """
        region = resolve_region(region)
        cw = get_aws_client("cloudwatch", region, profile_name)
        kwargs: dict[str, Any] = {
            "Namespace": namespace,
            "PaginationConfig": {"MaxItems": max_items},
        }
        if metric_name:
            kwargs["MetricName"] = metric_name

        found = []
        for page in cw.get_paginator("list_metrics").paginate(**kwargs):
            for m in page.get("Metrics", []):
                found.append(
                    {
                        "metric_name": m.get("MetricName"),
                        "dimensions": {d["Name"]: d["Value"] for d in m.get("Dimensions", [])},
                    }
                )
        return {
            "namespace": namespace,
            "region": region,
            "count": len(found),
            "metrics": found,
            "message": "No metrics found — the namespace may be wrong or nothing has reported yet."
            if not found
            else None,
        }
