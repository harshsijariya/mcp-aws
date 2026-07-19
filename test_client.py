"""Raw stdio MCP client — proves the server connects and its tools work.

Spawns `python -m monitoring_mcp_server.server`, performs the JSON-RPC
handshake (initialize -> initialized -> tools/list), then calls
list_ec2_instances. No mcp client library required — pure stdlib.

Usage:
    python test_client.py [region]
    e.g.  python test_client.py ap-south-1
"""

import json
import subprocess
import sys

REGION = sys.argv[1] if len(sys.argv) > 1 else "ap-south-1"

proc = subprocess.Popen(
    [sys.executable, "-m", "monitoring_mcp_server.server"],
    stdin=subprocess.PIPE,
    stdout=subprocess.PIPE,
    stderr=subprocess.DEVNULL,  # server logs (including the harmless '\n' error) go here
    text=True,
    bufsize=1,
)


def send(msg):
    proc.stdin.write(json.dumps(msg) + "\n")
    proc.stdin.flush()


def read_result(want_id):
    """Read lines until we get the JSON-RPC response with the given id."""
    while True:
        line = proc.stdout.readline()
        if not line:
            raise RuntimeError("server closed the stream unexpectedly")
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        if msg.get("id") == want_id:
            return msg


try:
    # 1) initialize
    send({
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "raw-test", "version": "0.1"},
        },
    })
    init = read_result(1)
    print("✅ connected:", init["result"]["serverInfo"])

    # 2) initialized notification (no id)
    send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    # 3) list tools
    send({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    tools = read_result(2)["result"]["tools"]
    print(f"✅ {len(tools)} tools available:", ", ".join(t["name"] for t in tools))

    # 4) actually call a tool against your AWS account
    print(f"\n▶ calling list_ec2_instances(region={REGION!r}, state='all') ...")
    send({
        "jsonrpc": "2.0", "id": 3, "method": "tools/call",
        "params": {
            "name": "list_ec2_instances",
            "arguments": {"region": REGION, "state": "all"},
        },
    })
    call = read_result(3)
    result = call.get("result", call.get("error"))
    print(json.dumps(result, indent=2))
finally:
    proc.terminate()
