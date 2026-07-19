"""EC2 inventory and CloudWatch monitoring tools."""

from __future__ import annotations

from typing import Annotated, Any

from loguru import logger
from mcp.server.fastmcp import FastMCP
from pydantic import Field

from monitoring_mcp_server.aws_client import get_aws_client, handle_aws_errors, resolve_region
from monitoring_mcp_server.metrics import MetricSpec, auto_period, fetch_metrics
from monitoring_mcp_server.models import Ec2Instance, Ec2ListResponse, MetricsResponse

NAMESPACE = "AWS/EC2"

# CPU credits only exist on burstable (t2/t3/t4g) families; absent elsewhere,
# which is why fetch_metrics reports "no data" rather than failing.
EC2_METRICS = [
    MetricSpec("CPUUtilization", "Average", "Percent"),
    MetricSpec("CPUUtilization", "Maximum", "Percent", label="CPUUtilization_peak"),
    MetricSpec("NetworkIn", "Sum", "Bytes"),
    MetricSpec("NetworkOut", "Sum", "Bytes"),
    MetricSpec("NetworkPacketsIn", "Sum", "Count"),
    MetricSpec("NetworkPacketsOut", "Sum", "Count"),
    MetricSpec("StatusCheckFailed", "Maximum", "Count"),
    MetricSpec("StatusCheckFailed_Instance", "Maximum", "Count"),
    MetricSpec("StatusCheckFailed_System", "Maximum", "Count"),
    MetricSpec("EBSReadBytes", "Sum", "Bytes"),
    MetricSpec("EBSWriteBytes", "Sum", "Bytes"),
    MetricSpec("EBSIOBalance%", "Average", "Percent"),
    MetricSpec("CPUCreditBalance", "Average", "Count"),
    MetricSpec("CPUSurplusCreditBalance", "Average", "Count"),
]


def _tags(instance: dict[str, Any]) -> dict[str, str]:
    return {t["Key"]: t["Value"] for t in instance.get("Tags", [])}


def register(mcp: FastMCP) -> None:
    """Register EC2 tools."""

    @mcp.tool()
    @handle_aws_errors("list_ec2_instances")
    def list_ec2_instances(
        region: Annotated[str | None, Field(description="AWS region. Defaults to AWS_REGION.")] = None,
        state: Annotated[
            str, Field(description="Filter by state: running, stopped, terminated, or all.")
        ] = "all",
        tag_key: Annotated[str | None, Field(description="Optional tag key to filter on.")] = None,
        tag_value: Annotated[
            str | None, Field(description="Optional tag value; used with tag_key.")
        ] = None,
        name_contains: Annotated[
            str | None, Field(description="Filter to instances whose Name tag contains this text.")
        ] = None,
        max_items: Annotated[int, Field(description="Maximum instances to return (default 100).")] = 100,
        profile_name: Annotated[str | None, Field(description="AWS profile name override.")] = None,
    ) -> Ec2ListResponse:
        """List EC2 instances with state, type, IPs, VPC, and tags.

        Supports filtering by lifecycle state, an arbitrary tag key/value, or a
        substring of the Name tag. Use this to discover instance ids before
        calling get_ec2_instance_metrics.
        """
        region = resolve_region(region)
        ec2 = get_aws_client("ec2", region, profile_name)

        filters: list[dict[str, Any]] = []
        if state and state.lower() != "all":
            filters.append({"Name": "instance-state-name", "Values": [state.lower()]})
        if tag_key and tag_value:
            filters.append({"Name": f"tag:{tag_key}", "Values": [tag_value]})
        elif tag_key:
            filters.append({"Name": "tag-key", "Values": [tag_key]})

        paginator = ec2.get_paginator("describe_instances")
        pages = paginator.paginate(
            Filters=filters, PaginationConfig={"MaxItems": max_items + 1}
        )

        instances: list[Ec2Instance] = []
        total = 0
        for page in pages:
            for reservation in page.get("Reservations", []):
                for inst in reservation.get("Instances", []):
                    tags = _tags(inst)
                    name = tags.get("Name")
                    if name_contains and name_contains.lower() not in (name or "").lower():
                        continue
                    total += 1
                    if len(instances) >= max_items:
                        continue
                    instances.append(
                        Ec2Instance(
                            instance_id=inst["InstanceId"],
                            name=name,
                            instance_type=inst.get("InstanceType"),
                            state=inst.get("State", {}).get("Name"),
                            availability_zone=inst.get("Placement", {}).get("AvailabilityZone"),
                            private_ip=inst.get("PrivateIpAddress"),
                            public_ip=inst.get("PublicIpAddress"),
                            vpc_id=inst.get("VpcId"),
                            launch_time=(
                                inst["LaunchTime"].isoformat() if inst.get("LaunchTime") else None
                            ),
                            tags=tags,
                        )
                    )

        has_more = total > len(instances)
        logger.info(f"list_ec2_instances: {len(instances)} instances in {region}")
        return Ec2ListResponse(
            region=region,
            count=len(instances),
            instances=instances,
            has_more_results=has_more,
            message=(
                "No instances matched the filters."
                if not instances
                else (f"Showing {len(instances)} of {total} (more available)." if has_more else None)
            ),
        )

    @mcp.tool()
    @handle_aws_errors("get_ec2_instance_metrics")
    def get_ec2_instance_metrics(
        instance_id: Annotated[str, Field(description="EC2 instance id, e.g. i-0123456789abcdef0.")],
        region: Annotated[str | None, Field(description="AWS region. Defaults to AWS_REGION.")] = None,
        window_minutes: Annotated[int, Field(description="Look-back window in minutes.")] = 60,
        period_seconds: Annotated[
            int | None, Field(description="Datapoint period. Auto-selected if omitted.")
        ] = None,
        include_datapoints: Annotated[
            bool, Field(description="Include the raw time series; false returns summary only.")
        ] = True,
        profile_name: Annotated[str | None, Field(description="AWS profile name override.")] = None,
    ) -> MetricsResponse:
        """Get a full CloudWatch health snapshot for one EC2 instance.

        Returns CPU (average and peak), network throughput and packets, all three
        status checks, EBS I/O, and burstable CPU credit balances — fetched in a
        single GetMetricData call. Metrics that do not apply to the instance
        family are returned with an explanatory note rather than omitted.
        """
        region = resolve_region(region)
        metrics = fetch_metrics(
            namespace=NAMESPACE,
            specs=EC2_METRICS,
            dimensions=[{"Name": "InstanceId", "Value": instance_id}],
            window_minutes=window_minutes,
            period_seconds=period_seconds,
            region=region,
            profile_name=profile_name,
            include_datapoints=include_datapoints,
        )
        empty = all(m.datapoint_count == 0 for m in metrics.values())
        return MetricsResponse(
            resource_id=instance_id,
            resource_type="ec2-instance",
            region=region,
            window_minutes=window_minutes,
            period_seconds=auto_period(window_minutes, period_seconds),
            metrics=metrics,
            message=(
                "No metrics in this window — the instance is likely stopped, or the id/region is wrong."
                if empty
                else None
            ),
        )

    @mcp.tool()
    @handle_aws_errors("get_ec2_instance_status")
    def get_ec2_instance_status(
        instance_id: Annotated[str, Field(description="EC2 instance id to check.")],
        region: Annotated[str | None, Field(description="AWS region. Defaults to AWS_REGION.")] = None,
        profile_name: Annotated[str | None, Field(description="AWS profile name override.")] = None,
    ) -> dict[str, Any]:
        """Get live instance/system status checks and any AWS scheduled events.

        Scheduled events matter operationally — they cover upcoming AWS-initiated
        reboots, retirements, and maintenance windows for the instance.
        """
        region = resolve_region(region)
        ec2 = get_aws_client("ec2", region, profile_name)
        resp = ec2.describe_instance_status(InstanceIds=[instance_id], IncludeAllInstances=True)
        statuses = resp.get("InstanceStatuses", [])
        if not statuses:
            return {
                "instance_id": instance_id,
                "region": region,
                "message": "No status returned — the instance id may not exist in this region.",
            }
        s = statuses[0]
        return {
            "instance_id": instance_id,
            "region": region,
            "state": s.get("InstanceState", {}).get("Name"),
            "instance_status": s.get("InstanceStatus", {}).get("Status"),
            "system_status": s.get("SystemStatus", {}).get("Status"),
            "attached_ebs_status": s.get("AttachedEbsStatus", {}).get("Status"),
            "scheduled_events": [
                {
                    "code": e.get("Code"),
                    "description": e.get("Description"),
                    "not_before": e["NotBefore"].isoformat() if e.get("NotBefore") else None,
                    "not_after": e["NotAfter"].isoformat() if e.get("NotAfter") else None,
                }
                for e in s.get("Events", [])
            ],
        }
