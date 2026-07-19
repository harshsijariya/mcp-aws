"""Monitoring MCP Server — read-only AWS observability.

Covers EC2, EKS, RDS, ElastiCache Redis, and CloudWatch alarms/metrics.

Design notes:
  - Every tool is read-only. No create, modify, or delete calls exist anywhere.
  - Resource metrics are fetched with a single GetMetricData call per resource.
  - Every tool accepts optional `region` and `profile_name` overrides.
  - Logging goes to stderr so it never corrupts the JSON-RPC stream on stdout.

Configure with AWS_REGION and AWS_PROFILE, or pass region/profile_name per call.
"""

from __future__ import annotations

import sys

from loguru import logger
from mcp.server.fastmcp import FastMCP

from monitoring_mcp_server import MCP_SERVER_VERSION
from monitoring_mcp_server import (
    alarms_tools,
    ec2_tools,
    eks_tools,
    rds_tools,
    redis_tools,
)

# stdout is reserved for the MCP protocol; all logging must go to stderr.
logger.remove()
logger.add(sys.stderr, level="INFO")

mcp = FastMCP(
    "monitoring-mcp-server",
    instructions=(
        "Read-only AWS monitoring via CloudWatch. Discover resources with the list_* "
        "tools (EC2 instances, EKS clusters and node groups, RDS instances and clusters, "
        "ElastiCache Redis nodes), then pull a health snapshot with the matching "
        "get_*_metrics tool. get_active_alarms shows what is firing now; get_alarm_history "
        "distinguishes a one-off spike from a flapping alarm. For any service without a "
        "dedicated tool, use list_metrics to discover dimensions and get_metric_data to "
        "fetch the series. Every tool accepts optional 'region' and 'profile_name'; metric "
        "tools accept 'window_minutes' and auto-select a sensible period. Metrics with no "
        "data are returned with an explanatory note rather than silently omitted."
    ),
    dependencies=["boto3", "pydantic", "loguru"],
)

_MODULES = (ec2_tools, eks_tools, rds_tools, redis_tools, alarms_tools)

for module in _MODULES:
    module.register(mcp)
    logger.info(f"Registered {module.__name__}")

logger.info(f"monitoring-mcp-server v{MCP_SERVER_VERSION} ready")


def main() -> None:
    """Run the MCP server over stdio."""
    mcp.run()


if __name__ == "__main__":
    main()
