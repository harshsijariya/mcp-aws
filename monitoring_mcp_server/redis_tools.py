"""ElastiCache Redis inventory and CloudWatch monitoring tools.

Metrics live in AWS/ElastiCache and are keyed by CacheClusterId (the node id).
In a replication group each node is its own CacheClusterId, typically
<group>-00N, so per-node metrics are the right granularity for hit rate and lag.
"""

from __future__ import annotations

from typing import Annotated, Any

from loguru import logger
from mcp.server.fastmcp import FastMCP
from pydantic import Field

from monitoring_mcp_server.aws_client import get_aws_client, handle_aws_errors, resolve_region
from monitoring_mcp_server.metrics import MetricSpec, auto_period, fetch_metrics
from monitoring_mcp_server.models import MetricsResponse, RedisListResponse, RedisNode

NAMESPACE = "AWS/ElastiCache"

# EngineCPUUtilization is the one to watch on multi-core nodes: Redis is largely
# single-threaded, so overall CPUUtilization can look low while the engine core saturates.
REDIS_METRICS = [
    MetricSpec("CPUUtilization", "Average", "Percent"),
    MetricSpec("EngineCPUUtilization", "Average", "Percent"),
    MetricSpec("EngineCPUUtilization", "Maximum", "Percent", label="EngineCPUUtilization_peak"),
    MetricSpec("DatabaseMemoryUsagePercentage", "Average", "Percent"),
    MetricSpec("FreeableMemory", "Average", "Bytes"),
    MetricSpec("BytesUsedForCache", "Average", "Bytes"),
    MetricSpec("CurrConnections", "Average", "Count"),
    MetricSpec("NewConnections", "Sum", "Count"),
    MetricSpec("Evictions", "Sum", "Count"),
    MetricSpec("Reclaimed", "Sum", "Count"),
    MetricSpec("CacheHits", "Sum", "Count"),
    MetricSpec("CacheMisses", "Sum", "Count"),
    MetricSpec("CacheHitRate", "Average", "Percent"),
    MetricSpec("ReplicationLag", "Average", "Seconds"),
    MetricSpec("ReplicationBytes", "Average", "Bytes"),
    MetricSpec("CurrItems", "Average", "Count"),
    MetricSpec("NetworkBytesIn", "Sum", "Bytes"),
    MetricSpec("NetworkBytesOut", "Sum", "Bytes"),
    MetricSpec("SwapUsage", "Average", "Bytes"),
    MetricSpec("IsMaster", "Maximum", "Count"),
]


def register(mcp: FastMCP) -> None:
    """Register ElastiCache Redis tools."""

    @mcp.tool()
    @handle_aws_errors("list_redis_clusters")
    def list_redis_clusters(
        region: Annotated[str | None, Field(description="AWS region. Defaults to AWS_REGION.")] = None,
        profile_name: Annotated[str | None, Field(description="AWS profile name override.")] = None,
    ) -> RedisListResponse:
        """List ElastiCache Redis nodes with status, node type, and replication group."""
        region = resolve_region(region)
        ec = get_aws_client("elasticache", region, profile_name)
        clusters: list[RedisNode] = []
        for page in ec.get_paginator("describe_cache_clusters").paginate(ShowCacheNodeInfo=False):
            for c in page.get("CacheClusters", []):
                if (c.get("Engine") or "").lower() != "redis":
                    continue
                clusters.append(
                    RedisNode(
                        cache_cluster_id=c["CacheClusterId"],
                        status=c.get("CacheClusterStatus"),
                        node_type=c.get("CacheNodeType"),
                        engine=c.get("Engine"),
                        engine_version=c.get("EngineVersion"),
                        num_nodes=c.get("NumCacheNodes"),
                        replication_group_id=c.get("ReplicationGroupId"),
                        availability_zone=c.get("PreferredAvailabilityZone"),
                    )
                )
        logger.info(f"list_redis_clusters: {len(clusters)} nodes in {region}")
        return RedisListResponse(
            region=region,
            count=len(clusters),
            clusters=clusters,
            message="No Redis nodes found in this region." if not clusters else None,
        )

    @mcp.tool()
    @handle_aws_errors("list_redis_replication_groups")
    def list_redis_replication_groups(
        region: Annotated[str | None, Field(description="AWS region. Defaults to AWS_REGION.")] = None,
        profile_name: Annotated[str | None, Field(description="AWS profile name override.")] = None,
    ) -> dict[str, Any]:
        """List Redis replication groups with members, failover config, and endpoints.

        The member_clusters values are the CacheClusterIds to pass to get_redis_metrics.
        """
        region = resolve_region(region)
        ec = get_aws_client("elasticache", region, profile_name)
        groups = []
        for page in ec.get_paginator("describe_replication_groups").paginate():
            for g in page.get("ReplicationGroups", []):
                groups.append(
                    {
                        "replication_group_id": g.get("ReplicationGroupId"),
                        "description": g.get("Description"),
                        "status": g.get("Status"),
                        "member_clusters": g.get("MemberClusters", []),
                        "multi_az": g.get("MultiAZ"),
                        "automatic_failover": g.get("AutomaticFailover"),
                        "cluster_enabled": g.get("ClusterEnabled"),
                        "node_type": g.get("CacheNodeType"),
                        "at_rest_encryption": g.get("AtRestEncryptionEnabled"),
                        "transit_encryption": g.get("TransitEncryptionEnabled"),
                    }
                )
        return {
            "region": region,
            "count": len(groups),
            "groups": groups,
            "message": "No replication groups found in this region." if not groups else None,
        }

    @mcp.tool()
    @handle_aws_errors("get_redis_metrics")
    def get_redis_metrics(
        cache_cluster_id: Annotated[
            str, Field(description="ElastiCache node id (CacheClusterId), e.g. my-redis-001.")
        ],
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
        """Get a CloudWatch health snapshot for one ElastiCache Redis node.

        Covers CPU and engine CPU (the meaningful one for single-threaded Redis),
        memory usage and freeable memory, connections, evictions and reclaims,
        hit rate, replication lag, item count, network I/O, and swap.
        """
        region = resolve_region(region)
        metrics = fetch_metrics(
            namespace=NAMESPACE,
            specs=REDIS_METRICS,
            dimensions=[{"Name": "CacheClusterId", "Value": cache_cluster_id}],
            window_minutes=window_minutes,
            period_seconds=period_seconds,
            region=region,
            profile_name=profile_name,
            include_datapoints=include_datapoints,
        )
        empty = all(m.datapoint_count == 0 for m in metrics.values())
        return MetricsResponse(
            resource_id=cache_cluster_id,
            resource_type="elasticache-redis-node",
            region=region,
            window_minutes=window_minutes,
            period_seconds=auto_period(window_minutes, period_seconds),
            metrics=metrics,
            message=(
                "No metrics in this window — check the node id (usually <group>-00N) and region."
                if empty
                else None
            ),
        )
