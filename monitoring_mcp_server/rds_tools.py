"""RDS inventory and CloudWatch monitoring tools."""

from __future__ import annotations

from typing import Annotated, Any

from loguru import logger
from mcp.server.fastmcp import FastMCP
from pydantic import Field

from monitoring_mcp_server.aws_client import get_aws_client, handle_aws_errors, resolve_region
from monitoring_mcp_server.metrics import MetricSpec, auto_period, fetch_metrics
from monitoring_mcp_server.models import MetricsResponse, RdsInstance, RdsListResponse

NAMESPACE = "AWS/RDS"

# Core RDS health signals. Latency metrics are seconds; Aurora-only metrics are
# included and simply report no data on non-Aurora engines.
RDS_METRICS = [
    MetricSpec("CPUUtilization", "Average", "Percent"),
    MetricSpec("DatabaseConnections", "Average", "Count"),
    MetricSpec("DatabaseConnections", "Maximum", "Count", label="DatabaseConnections_peak"),
    MetricSpec("FreeableMemory", "Average", "Bytes"),
    MetricSpec("FreeStorageSpace", "Average", "Bytes"),
    MetricSpec("ReadIOPS", "Average", "Count/Second"),
    MetricSpec("WriteIOPS", "Average", "Count/Second"),
    MetricSpec("ReadLatency", "Average", "Seconds"),
    MetricSpec("WriteLatency", "Average", "Seconds"),
    MetricSpec("ReadThroughput", "Average", "Bytes/Second"),
    MetricSpec("WriteThroughput", "Average", "Bytes/Second"),
    MetricSpec("DiskQueueDepth", "Average", "Count"),
    MetricSpec("ReplicaLag", "Average", "Seconds"),
    MetricSpec("SwapUsage", "Average", "Bytes"),
    MetricSpec("BurstBalance", "Average", "Percent"),
    MetricSpec("NetworkReceiveThroughput", "Average", "Bytes/Second"),
    MetricSpec("NetworkTransmitThroughput", "Average", "Bytes/Second"),
]


def register(mcp: FastMCP) -> None:
    """Register RDS tools."""

    @mcp.tool()
    @handle_aws_errors("list_rds_instances")
    def list_rds_instances(
        region: Annotated[str | None, Field(description="AWS region. Defaults to AWS_REGION.")] = None,
        engine: Annotated[
            str | None, Field(description="Filter by engine, e.g. postgres, mysql, aurora-mysql.")
        ] = None,
        max_items: Annotated[int, Field(description="Maximum instances to return (default 100).")] = 100,
        profile_name: Annotated[str | None, Field(description="AWS profile name override.")] = None,
    ) -> RdsListResponse:
        """List RDS database instances with engine, class, storage, and endpoint.

        Use this to discover db_instance_identifier values before calling
        get_rds_instance_metrics.
        """
        region = resolve_region(region)
        rds = get_aws_client("rds", region, profile_name)
        paginator = rds.get_paginator("describe_db_instances")
        pages = paginator.paginate(PaginationConfig={"MaxItems": max_items + 1})

        instances: list[RdsInstance] = []
        total = 0
        for page in pages:
            for db in page.get("DBInstances", []):
                if engine and engine.lower() not in (db.get("Engine") or "").lower():
                    continue
                total += 1
                if len(instances) >= max_items:
                    continue
                instances.append(
                    RdsInstance(
                        db_instance_identifier=db["DBInstanceIdentifier"],
                        status=db.get("DBInstanceStatus"),
                        engine=db.get("Engine"),
                        engine_version=db.get("EngineVersion"),
                        instance_class=db.get("DBInstanceClass"),
                        multi_az=db.get("MultiAZ"),
                        storage_gb=db.get("AllocatedStorage"),
                        storage_type=db.get("StorageType"),
                        endpoint=(db.get("Endpoint") or {}).get("Address"),
                        port=(db.get("Endpoint") or {}).get("Port"),
                        availability_zone=db.get("AvailabilityZone"),
                        cluster_identifier=db.get("DBClusterIdentifier"),
                        publicly_accessible=db.get("PubliclyAccessible"),
                    )
                )

        has_more = total > len(instances)
        logger.info(f"list_rds_instances: {len(instances)} instances in {region}")
        return RdsListResponse(
            region=region,
            count=len(instances),
            instances=instances,
            has_more_results=has_more,
            message="No RDS instances found in this region." if not instances else None,
        )

    @mcp.tool()
    @handle_aws_errors("list_rds_clusters")
    def list_rds_clusters(
        region: Annotated[str | None, Field(description="AWS region. Defaults to AWS_REGION.")] = None,
        profile_name: Annotated[str | None, Field(description="AWS profile name override.")] = None,
    ) -> dict[str, Any]:
        """List Aurora/RDS DB clusters with engine, status, members, and endpoints."""
        region = resolve_region(region)
        rds = get_aws_client("rds", region, profile_name)
        paginator = rds.get_paginator("describe_db_clusters")
        clusters = []
        for page in paginator.paginate():
            for c in page.get("DBClusters", []):
                clusters.append(
                    {
                        "cluster_identifier": c.get("DBClusterIdentifier"),
                        "status": c.get("Status"),
                        "engine": c.get("Engine"),
                        "engine_version": c.get("EngineVersion"),
                        "endpoint": c.get("Endpoint"),
                        "reader_endpoint": c.get("ReaderEndpoint"),
                        "multi_az": c.get("MultiAZ"),
                        "members": [
                            {
                                "instance": m.get("DBInstanceIdentifier"),
                                "is_writer": m.get("IsClusterWriter"),
                            }
                            for m in c.get("DBClusterMembers", [])
                        ],
                    }
                )
        return {
            "region": region,
            "count": len(clusters),
            "clusters": clusters,
            "message": "No DB clusters found in this region." if not clusters else None,
        }

    @mcp.tool()
    @handle_aws_errors("get_rds_instance_metrics")
    def get_rds_instance_metrics(
        db_instance_identifier: Annotated[str, Field(description="RDS instance identifier.")],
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
        """Get a CloudWatch health snapshot for one RDS instance.

        Covers CPU, connections, freeable memory, free storage, read/write IOPS,
        latency and throughput, disk queue depth, replica lag, swap, and burst
        balance — in a single GetMetricData call.
        """
        region = resolve_region(region)
        metrics = fetch_metrics(
            namespace=NAMESPACE,
            specs=RDS_METRICS,
            dimensions=[{"Name": "DBInstanceIdentifier", "Value": db_instance_identifier}],
            window_minutes=window_minutes,
            period_seconds=period_seconds,
            region=region,
            profile_name=profile_name,
            include_datapoints=include_datapoints,
        )
        empty = all(m.datapoint_count == 0 for m in metrics.values())
        return MetricsResponse(
            resource_id=db_instance_identifier,
            resource_type="rds-instance",
            region=region,
            window_minutes=window_minutes,
            period_seconds=auto_period(window_minutes, period_seconds),
            metrics=metrics,
            message=(
                "No metrics in this window — check the identifier and region, or the instance may be stopped."
                if empty
                else None
            ),
        )
