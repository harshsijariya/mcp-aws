"""EKS inventory and CloudWatch Container Insights monitoring tools.

Container Insights must be enabled on the cluster for ContainerInsights metrics
to exist. Inventory tools work regardless; metric tools say so explicitly when
no data is found, so an empty result is never ambiguous.
"""

from __future__ import annotations

from typing import Annotated, Any

from loguru import logger
from mcp.server.fastmcp import FastMCP
from pydantic import Field

from monitoring_mcp_server.aws_client import get_aws_client, handle_aws_errors, resolve_region
from monitoring_mcp_server.metrics import MetricSpec, auto_period, fetch_metrics
from monitoring_mcp_server.models import EksCluster, EksListResponse, EksNodegroup, MetricsResponse

NAMESPACE = "ContainerInsights"

EKS_CLUSTER_METRICS = [
    MetricSpec("cluster_node_count", "Average", "Count"),
    MetricSpec("cluster_failed_node_count", "Maximum", "Count"),
    MetricSpec("node_cpu_utilization", "Average", "Percent"),
    MetricSpec("node_cpu_utilization", "Maximum", "Percent", label="node_cpu_utilization_peak"),
    MetricSpec("node_memory_utilization", "Average", "Percent"),
    MetricSpec("node_memory_utilization", "Maximum", "Percent", label="node_memory_utilization_peak"),
    MetricSpec("node_filesystem_utilization", "Average", "Percent"),
    MetricSpec("node_network_total_bytes", "Average", "Bytes/Second"),
    MetricSpec("pod_cpu_utilization", "Average", "Percent"),
    MetricSpec("pod_memory_utilization", "Average", "Percent"),
    MetricSpec("pod_number_of_container_restarts", "Sum", "Count"),
    MetricSpec("cluster_running_pod_count", "Average", "Count"),
]

EKS_NAMESPACE_METRICS = [
    MetricSpec("pod_cpu_utilization", "Average", "Percent"),
    MetricSpec("pod_memory_utilization", "Average", "Percent"),
    MetricSpec("pod_number_of_container_restarts", "Sum", "Count"),
    MetricSpec("namespace_number_of_running_pods", "Average", "Count"),
]

EKS_SERVICE_METRICS = [
    MetricSpec("pod_cpu_utilization", "Average", "Percent"),
    MetricSpec("pod_memory_utilization", "Average", "Percent"),
    MetricSpec("pod_number_of_container_restarts", "Sum", "Count"),
    MetricSpec("service_number_of_running_pods", "Average", "Count"),
]


def _health_issues(block: dict[str, Any]) -> list[str]:
    return [
        f"{i.get('Code')}: {i.get('Message')}"
        for i in (block.get("health", {}) or {}).get("issues", [])
    ]


def register(mcp: FastMCP) -> None:
    """Register EKS tools."""

    @mcp.tool()
    @handle_aws_errors("list_eks_clusters")
    def list_eks_clusters(
        region: Annotated[str | None, Field(description="AWS region. Defaults to AWS_REGION.")] = None,
        profile_name: Annotated[str | None, Field(description="AWS profile name override.")] = None,
    ) -> EksListResponse:
        """List EKS clusters with status, version, endpoint, and any health issues."""
        region = resolve_region(region)
        eks = get_aws_client("eks", region, profile_name)
        names: list[str] = []
        paginator = eks.get_paginator("list_clusters")
        for page in paginator.paginate():
            names.extend(page.get("clusters", []))

        clusters: list[EksCluster] = []
        for name in names:
            d = eks.describe_cluster(name=name).get("cluster", {})
            clusters.append(
                EksCluster(
                    name=d.get("name", name),
                    status=d.get("status"),
                    version=d.get("version"),
                    platform_version=d.get("platformVersion"),
                    endpoint=d.get("endpoint"),
                    created_at=d["createdAt"].isoformat() if d.get("createdAt") else None,
                    vpc_id=(d.get("resourcesVpcConfig") or {}).get("vpcId"),
                    health_issues=_health_issues(d),
                )
            )
        logger.info(f"list_eks_clusters: {len(clusters)} clusters in {region}")
        return EksListResponse(
            region=region,
            count=len(clusters),
            clusters=clusters,
            message="No EKS clusters found in this region." if not clusters else None,
        )

    @mcp.tool()
    @handle_aws_errors("list_eks_nodegroups")
    def list_eks_nodegroups(
        cluster_name: Annotated[str, Field(description="EKS cluster name.")],
        region: Annotated[str | None, Field(description="AWS region. Defaults to AWS_REGION.")] = None,
        profile_name: Annotated[str | None, Field(description="AWS profile name override.")] = None,
    ) -> dict[str, Any]:
        """List managed node groups for a cluster with scaling config and health issues.

        Useful when cluster CPU/memory looks wrong and you need to see whether the
        node groups are correctly sized or reporting health problems.
        """
        region = resolve_region(region)
        eks = get_aws_client("eks", region, profile_name)
        names: list[str] = []
        for page in eks.get_paginator("list_nodegroups").paginate(clusterName=cluster_name):
            names.extend(page.get("nodegroups", []))

        groups: list[EksNodegroup] = []
        for n in names:
            d = eks.describe_nodegroup(clusterName=cluster_name, nodegroupName=n).get("nodegroup", {})
            scaling = d.get("scalingConfig", {}) or {}
            groups.append(
                EksNodegroup(
                    name=d.get("nodegroupName", n),
                    status=d.get("status"),
                    instance_types=d.get("instanceTypes", []),
                    capacity_type=d.get("capacityType"),
                    desired_size=scaling.get("desiredSize"),
                    min_size=scaling.get("minSize"),
                    max_size=scaling.get("maxSize"),
                    health_issues=_health_issues(d),
                )
            )
        return {
            "cluster_name": cluster_name,
            "region": region,
            "count": len(groups),
            "nodegroups": [g.model_dump() for g in groups],
            "message": "No managed node groups found (the cluster may use Fargate or self-managed nodes)."
            if not groups
            else None,
        }

    def _cluster_metrics(
        cluster_name: str,
        extra_dims: list[dict[str, str]],
        specs: list[MetricSpec],
        resource_type: str,
        resource_id: str,
        region: str | None,
        window_minutes: int,
        period_seconds: int | None,
        include_datapoints: bool,
        profile_name: str | None,
    ) -> MetricsResponse:
        region = resolve_region(region)
        dims = [{"Name": "ClusterName", "Value": cluster_name}] + extra_dims
        metrics = fetch_metrics(
            namespace=NAMESPACE,
            specs=specs,
            dimensions=dims,
            window_minutes=window_minutes,
            period_seconds=period_seconds,
            region=region,
            profile_name=profile_name,
            include_datapoints=include_datapoints,
        )
        empty = all(m.datapoint_count == 0 for m in metrics.values())
        return MetricsResponse(
            resource_id=resource_id,
            resource_type=resource_type,
            region=region,
            window_minutes=window_minutes,
            period_seconds=auto_period(window_minutes, period_seconds),
            metrics=metrics,
            message=(
                "No Container Insights data. Enable Container Insights on the cluster "
                "(the CloudWatch agent / amazon-cloudwatch-observability addon), or check the name and region."
                if empty
                else None
            ),
        )

    @mcp.tool()
    @handle_aws_errors("get_eks_cluster_metrics")
    def get_eks_cluster_metrics(
        cluster_name: Annotated[str, Field(description="EKS cluster name.")],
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
        """Get cluster-wide Container Insights metrics for an EKS cluster.

        Node and pod CPU/memory (average and peak), node counts, failed nodes,
        filesystem utilization, network throughput, running pods, and container restarts.
        """
        return _cluster_metrics(
            cluster_name, [], EKS_CLUSTER_METRICS, "eks-cluster", cluster_name,
            region, window_minutes, period_seconds, include_datapoints, profile_name,
        )

    @mcp.tool()
    @handle_aws_errors("get_eks_namespace_metrics")
    def get_eks_namespace_metrics(
        cluster_name: Annotated[str, Field(description="EKS cluster name.")],
        namespace_name: Annotated[str, Field(description="Kubernetes namespace, e.g. default.")],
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
        """Get pod CPU/memory, restarts, and running pod count for a Kubernetes namespace."""
        return _cluster_metrics(
            cluster_name, [{"Name": "Namespace", "Value": namespace_name}],
            EKS_NAMESPACE_METRICS, "eks-namespace", f"{cluster_name}/{namespace_name}",
            region, window_minutes, period_seconds, include_datapoints, profile_name,
        )

    @mcp.tool()
    @handle_aws_errors("get_eks_service_metrics")
    def get_eks_service_metrics(
        cluster_name: Annotated[str, Field(description="EKS cluster name.")],
        service_name: Annotated[str, Field(description="Kubernetes service name.")],
        namespace_name: Annotated[str, Field(description="Kubernetes namespace of the service.")] = "default",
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
        """Get pod CPU/memory, restarts, and running pod count for a specific Kubernetes service."""
        return _cluster_metrics(
            cluster_name,
            [
                {"Name": "Service", "Value": service_name},
                {"Name": "Namespace", "Value": namespace_name},
            ],
            EKS_SERVICE_METRICS, "eks-service", f"{cluster_name}/{namespace_name}/{service_name}",
            region, window_minutes, period_seconds, include_datapoints, profile_name,
        )
