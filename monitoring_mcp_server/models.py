"""Typed response models. Structured output keeps tool results predictable for the model."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class MetricSeries(BaseModel):
    """One CloudWatch metric over a time window, with derived statistics."""

    metric_name: str
    statistic: str = "Average"
    unit: str | None = None
    period_seconds: int = 300
    datapoint_count: int = 0
    latest: float | None = None
    minimum: float | None = None
    maximum: float | None = None
    average: float | None = None
    label: str | None = None
    datapoints: list[dict[str, Any]] = Field(default_factory=list)
    note: str | None = None


class MetricsResponse(BaseModel):
    """Metrics for a single resource."""

    resource_id: str
    resource_type: str
    region: str
    window_minutes: int
    period_seconds: int
    metrics: dict[str, MetricSeries] = Field(default_factory=dict)
    message: str | None = None


class Ec2Instance(BaseModel):
    """An EC2 instance summary."""

    instance_id: str
    name: str | None = None
    instance_type: str | None = None
    state: str | None = None
    availability_zone: str | None = None
    private_ip: str | None = None
    public_ip: str | None = None
    vpc_id: str | None = None
    launch_time: str | None = None
    tags: dict[str, str] = Field(default_factory=dict)


class Ec2ListResponse(BaseModel):
    """A page of EC2 instances."""

    region: str
    count: int
    instances: list[Ec2Instance] = Field(default_factory=list)
    has_more_results: bool = False
    message: str | None = None


class EksCluster(BaseModel):
    """An EKS cluster summary."""

    name: str
    status: str | None = None
    version: str | None = None
    platform_version: str | None = None
    endpoint: str | None = None
    created_at: str | None = None
    vpc_id: str | None = None
    health_issues: list[str] = Field(default_factory=list)


class EksListResponse(BaseModel):
    """A page of EKS clusters."""

    region: str
    count: int
    clusters: list[EksCluster] = Field(default_factory=list)
    message: str | None = None


class EksNodegroup(BaseModel):
    """An EKS managed node group summary."""

    name: str
    status: str | None = None
    instance_types: list[str] = Field(default_factory=list)
    capacity_type: str | None = None
    desired_size: int | None = None
    min_size: int | None = None
    max_size: int | None = None
    health_issues: list[str] = Field(default_factory=list)


class RdsInstance(BaseModel):
    """An RDS database instance summary."""

    db_instance_identifier: str
    status: str | None = None
    engine: str | None = None
    engine_version: str | None = None
    instance_class: str | None = None
    multi_az: bool | None = None
    storage_gb: int | None = None
    storage_type: str | None = None
    endpoint: str | None = None
    port: int | None = None
    availability_zone: str | None = None
    cluster_identifier: str | None = None
    publicly_accessible: bool | None = None


class RdsListResponse(BaseModel):
    """A page of RDS instances."""

    region: str
    count: int
    instances: list[RdsInstance] = Field(default_factory=list)
    has_more_results: bool = False
    message: str | None = None


class RedisNode(BaseModel):
    """An ElastiCache Redis node summary."""

    cache_cluster_id: str
    status: str | None = None
    node_type: str | None = None
    engine: str | None = None
    engine_version: str | None = None
    num_nodes: int | None = None
    replication_group_id: str | None = None
    availability_zone: str | None = None


class RedisListResponse(BaseModel):
    """A page of ElastiCache Redis nodes."""

    region: str
    count: int
    clusters: list[RedisNode] = Field(default_factory=list)
    message: str | None = None


class AlarmSummary(BaseModel):
    """A CloudWatch alarm summary."""

    alarm_name: str
    alarm_type: str = "MetricAlarm"
    state: str | None = None
    state_reason: str | None = None
    metric_name: str | None = None
    namespace: str | None = None
    dimensions: dict[str, str] = Field(default_factory=dict)
    threshold: float | None = None
    comparison_operator: str | None = None
    evaluation_periods: int | None = None
    state_updated_at: str | None = None
    actions_enabled: bool | None = None


class AlarmsResponse(BaseModel):
    """A page of CloudWatch alarms."""

    region: str
    count: int
    alarms: list[AlarmSummary] = Field(default_factory=list)
    has_more_results: bool = False
    message: str | None = None
