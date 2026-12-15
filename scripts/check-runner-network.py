#!/usr/bin/env python3
"""Fail before starting containers if the dedicated runner's bindings are unsafe."""

import json
import re
import sys


def validate(config, version):
    match = re.fullmatch(r"([0-9]+)\.[0-9]+\.[0-9]+(?:[-+].*)?", version)
    if not match or int(match[1]) < 28:
        raise ValueError("Docker Engine 28+ is required for loopback port isolation")
    expected = {"mongodb": {27017}, "temporal-server": {7233, 7234, 7235, 7239}}
    for service_name, service in config["services"].items():
        if service.get("network_mode") or service.get("privileged"):
            raise ValueError(f"Unsafe networking mode for {service_name}")
        ports = service.get("ports", [])
        if any(port.get("host_ip") != "127.0.0.1" or port.get("protocol") != "tcp"
               for port in ports):
            raise ValueError(f"Non-loopback port binding for {service_name}")
        if service_name in expected:
            published = {int(port["published"]) for port in ports}
            if published != expected.pop(service_name):
                raise ValueError(f"Unexpected published ports for {service_name}")
    if expected:
        raise ValueError("Required test services are missing")
    for network in config["networks"].values():
        if network.get("driver", "bridge") != "bridge" or network.get("driver_opts") or network.get("external"):
            raise ValueError("Dedicated runner requires default NAT bridge networking")
    print("Verified Docker 28+ and loopback-only Compose port bindings")


if __name__ == "__main__":
    try:
        validate(json.load(sys.stdin), sys.argv[1])
    except (ValueError, KeyError, TypeError, IndexError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        sys.exit(1)
