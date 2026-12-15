#!/usr/bin/env python3
"""Provision and recover the dedicated, disposable UpCloud Actions runner."""

import base64
import binascii
import calendar
import http.client
import ipaddress
import json
import os
import re
import secrets
import shlex
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

REPO = "sagdelen/temporal-mongodb-tests"
PREFIX = "temporal-mongodb-upcloud-"
ATTEMPT_NAME = re.compile(PREFIX + r"([1-9][0-9]*)-([1-9][0-9]*)(-retained)?")
PLAN = "STARTER-4xCPU-16GB"
TEMPLATE = "01000000-0000-4000-8000-000030240200"
ZONE = "fi-hel1"
MAX_AGE = 26 * 60 * 60
FIREWALL_RULES = [
    {"direction": "in", "action": "accept", "family": "IPv4", "protocol": "udp",
     "source_port_start": "67", "source_port_end": "67",
     "destination_port_start": "68", "destination_port_end": "68"},
    *[
        {"direction": "in", "action": "accept", "family": "IPv4", "protocol": "udp",
         "source_port_start": port, "source_port_end": port,
         "destination_port_start": "32768", "destination_port_end": "65535"}
        for port in ("53", "123")
    ],
    {"direction": "out", "action": "accept"},
    {"direction": "in", "action": "drop"},
]


class UpcloudError(RuntimeError):
    def __init__(self, method, path, status):
        super().__init__(f"UpCloud {method} {path.split('?')[0]} returned HTTP {status}")
        self.status = status


def upcloud(method, path, body=None, missing_ok=False, timeout=60):
    token = os.environ.get("UPCLOUD_API_TOKEN")
    if not token:
        raise RuntimeError("UPCLOUD_API_TOKEN is not set")
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(
        "https://api.upcloud.com/1.3/" + path,
        data=data,
        method=method,
        headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            result = response.read()
            return json.loads(result) if result else {}
    except urllib.error.HTTPError as error:
        if missing_ok and error.code == 404:
            return None
        raise UpcloudError(method, path, error.code) from error


def github(method, path):
    result = subprocess.run(
        ["gh", "api", "--method", method, path],
        capture_output=True, text=True, check=False,
    )
    if result.returncode:
        raise RuntimeError(f"GitHub {method} {path} failed: {result.stderr.strip()}")
    return json.loads(result.stdout) if result.stdout.strip() else {}


def runners():
    result = subprocess.run(
        ["gh", "api", "--paginate", "--slurp", f"repos/{REPO}/actions/runners?per_page=100"],
        capture_output=True, text=True, check=False,
    )
    if result.returncode:
        raise RuntimeError(f"GitHub runner listing failed: {result.stderr.strip()}")
    return [runner for page in json.loads(result.stdout) for runner in page["runners"]]


def identity(run, attempt, retain=False):
    if not re.fullmatch(r"[1-9][0-9]*", run) or not re.fullmatch(r"[1-9][0-9]*", attempt):
        raise ValueError("Invalid run ID or attempt")
    return f"{PREFIX}{run}-{attempt}" + ("-retained" if retain else "")


def diagnostic_access(retain, key, source):
    if not key:
        return "", FIREWALL_RULES
    if not retain:
        raise ValueError("Diagnostic SSH requires cleanup off")
    fields = key.split()
    try:
        blob = base64.b64decode(fields[1], validate=True) if len(fields) >= 2 else b""
    except binascii.Error:
        blob = b""
    if (not fields or fields[0] != "ssh-ed25519" or len(blob) != 51
            or not blob.startswith(b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20")):
        raise ValueError("Diagnostic SSH requires a valid Ed25519 public key")
    try:
        address = ipaddress.IPv4Address(source)
    except ValueError:
        raise ValueError("Set UPCLOUD_DIAGNOSTIC_SOURCE to one public IPv4 address") from None
    if not address.is_global or address.is_multicast:
        raise ValueError("Set UPCLOUD_DIAGNOSTIC_SOURCE to one public IPv4 address")
    rule = {"direction": "in", "action": "accept", "family": "IPv4", "protocol": "tcp",
            "source_address_start": str(address), "source_address_end": str(address),
            "destination_port_start": "22", "destination_port_end": "22"}
    return " ".join(fields[:2]), [*FIREWALL_RULES[:-1], rule, FIREWALL_RULES[-1]]


def bootstrap(name, label, registration, download, diagnostic_key=""):
    values = [name, label, registration, download["download_url"], download["sha256_checksum"]]
    name, label, registration, url, checksum = map(shlex.quote, values)
    diagnostics = ""
    if diagnostic_key:
        authorized_key = shlex.quote("restrict,pty " + diagnostic_key)
        diagnostics = f"""useradd -m -s /bin/bash diagnostics
install -d -m 0700 -o diagnostics -g diagnostics /home/diagnostics/.ssh
install -m 0600 -o diagnostics -g diagnostics /dev/null /home/diagnostics/.ssh/authorized_keys
echo {authorized_key} > /home/diagnostics/.ssh/authorized_keys
printf '%s\\n' 'diagnostics ALL=(ALL) NOPASSWD: ALL' > /etc/sudoers.d/90-diagnostics
chmod 0440 /etc/sudoers.d/90-diagnostics
visudo -cf /etc/sudoers.d/90-diagnostics
if ! command -v sshd >/dev/null; then
    apt-get update
    apt-get install -y openssh-server
fi
systemctl start ssh.socket || systemctl start ssh.service
"""
    return f"""#!/bin/bash
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
{diagnostics}apt-get update
apt-get install -y docker.io docker-compose-v2 jq netcat-openbsd curl ca-certificates procps
systemctl stop docker.socket docker.service
for i in {{1..60}}; do [ -b /dev/vdb ] && break; sleep 2; done
test "$(blockdev --getsize64 /dev/vdb)" = 107374182400
test -z "$(blkid -p -o value -s TYPE /dev/vdb || true)"
mkfs.ext4 -F /dev/vdb
mkdir -p /var/lib/docker
echo "UUID=$(blkid -s UUID -o value /dev/vdb) /var/lib/docker ext4 defaults,nofail 0 2" >> /etc/fstab
mount /var/lib/docker
systemctl enable --now docker
useradd -m -s /bin/bash runner
usermod -aG docker runner
install -d -o runner -g runner /home/runner/actions-runner
cd /home/runner/actions-runner
curl -fsSL --retry 3 {url} -o runner.tar.gz
echo "{checksum}  runner.tar.gz" | sha256sum -c -
tar xzf runner.tar.gz
rm runner.tar.gz
./bin/installdependencies.sh
chown -R runner:runner /home/runner/actions-runner
runuser -u runner -- ./config.sh --unattended --url https://github.com/{REPO} --token {registration} --name {name} --labels {label} --no-default-labels --ephemeral
runuser -u runner -- ./run.sh
"""


def wait_stopped(uuid, stop=False):
    for _ in range(60):
        server = upcloud("GET", "server/" + uuid)["server"]
        if server["state"] == "stopped":
            return server
        if server["state"] == "started":
            if not stop:
                raise RuntimeError("Server unexpectedly started before the OS boot gate")
            try:
                upcloud("POST", "server/" + uuid + "/stop", {"stop_server": {"stop_type": "hard"}})
            except UpcloudError as error:
                if error.status != 409:
                    raise
        elif server["state"] != "maintenance":
            raise RuntimeError("Unexpected server state: " + server["state"])
        time.sleep(10)
    raise RuntimeError("Server did not reach the stopped state")


def verify_firewall(uuid, expected_rules=FIREWALL_RULES):
    server = upcloud("GET", "server/" + uuid)["server"]
    if server["state"] != "stopped" or server.get("firewall") != "on":
        raise RuntimeError("Refusing OS boot: server must be stopped with the provider firewall enabled")
    rules = upcloud("GET", "server/" + uuid + "/firewall_rule")["firewall_rules"]["firewall_rule"]
    normalized = [
        {key: str(value) for key, value in rule.items()
         if key not in ("position", "comment") and value != ""}
        for rule in rules
    ]
    if normalized != expected_rules:
        raise RuntimeError("Refusing OS boot: provider firewall rules do not match the deny-in policy")
    return rules


def boot_storage(server, name):
    disks = [disk["storage"] for disk in server["storage_devices"]["storage_device"]
             if disk["address"] == "virtio:0" and disk["storage_title"] == name + "-boot"]
    if len(disks) != 1:
        raise RuntimeError("Expected exactly one owned boot disk at virtio:0")
    return disks[0]


def ambiguous_write(error):
    if isinstance(error, UpcloudError):
        return error.status in (408, 429) or 500 <= error.status < 600
    return isinstance(error, (TimeoutError, ConnectionError, urllib.error.URLError, http.client.HTTPException))


def start_server(uuid):
    path = "server/" + uuid
    try:
        upcloud("POST", path + "/start", {"server": {"start_type": "async"}})
    except (OSError, RuntimeError, http.client.HTTPException) as error:
        if not ambiguous_write(error):
            raise
        print(f"Start outcome uncertain ({type(error).__name__}); observing server state without resending start",
              file=sys.stderr, flush=True)
    deadline = time.monotonic() + 180
    for _ in range(36):
        if time.monotonic() >= deadline:
            break
        try:
            state = upcloud("GET", path, timeout=10)["server"]["state"]
        except (OSError, RuntimeError, http.client.HTTPException) as error:
            if not ambiguous_write(error):
                raise
            print(f"Server state temporarily unavailable ({type(error).__name__})", file=sys.stderr, flush=True)
        else:
            if state == "started":
                return
            if state not in ("stopped", "maintenance"):
                raise RuntimeError(f"Server {uuid} entered unexpected state after start: {state}")
        time.sleep(5)
    raise RuntimeError(f"Server {uuid} did not reach started state; start was not resent")


def prepare_os(uuid, name, ssh_key, make_user_data, expected_rules=FIREWALL_RULES):
    server = wait_stopped(uuid, stop=True)
    boot_disk = boot_storage(server, name)
    if expected_rules != FIREWALL_RULES:
        addresses = [ip["address"] for ip in server["ip_addresses"]["ip_address"]
                     if ip["access"] == "public" and ip["family"] == "IPv4"]
        if len(addresses) != 1:
            raise RuntimeError("Expected one public IPv4 address for diagnostic SSH")
        print(f"Diagnostic SSH endpoint (available after guest bootstrap): diagnostics@{addresses[0]}", flush=True)
    upcloud("PUT", "server/" + uuid + "/firewall_rule",
            {"firewall_rules": {"firewall_rule": expected_rules}})
    verify_firewall(uuid, expected_rules)
    # UpCloud documents up to two minutes for provider firewall propagation.
    time.sleep(120)
    verify_firewall(uuid, expected_rules)
    upcloud("POST", "server/" + uuid + "/rebuild", {"server_rebuild": {
        "clone_source": TEMPLATE, "detach_disk": boot_disk, "delete_detached_disk": "yes",
        "storage_title": name + "-boot", "password_delivery": "none",
        "login_user": {"username": "root", "create_password": "no",
                       "ssh_keys": {"ssh_key": [ssh_key]}},
        "user_data": make_user_data(),
    }})
    server = wait_stopped(uuid)
    rebuilt = boot_storage(server, name)
    size = int(upcloud("GET", "storage/" + rebuilt)["storage"]["size"])
    if size > 50:
        raise RuntimeError("Refusing to shrink an unexpectedly large rebuilt boot disk")
    changes = {"labels": [{"key": "tm-run", "value": name}]}
    if size < 50:
        changes.update(size=50, filesystem_resize="yes")
    upcloud("PUT", "storage/" + rebuilt, {"storage": changes})
    for _ in range(60):
        disk = upcloud("GET", "storage/" + rebuilt)["storage"]
        if disk["state"] == "online" and int(disk["size"]) == 50:
            break
        time.sleep(10)
    else:
        raise RuntimeError("Rebuilt boot storage did not become ready")
    rules = verify_firewall(uuid, expected_rules)
    report = os.environ.get("FIREWALL_REPORT")
    if report:
        with open(report, "w", encoding="utf-8") as output:
            public_rules = [{key: "[redacted]" if key.startswith("source_address_") and value else value
                             for key, value in rule.items()} for rule in rules]
            json.dump({"server": uuid, "checked_at": int(time.time()),
                       "firewall": "on", "rules": public_rules, "before_os_start": True}, output, indent=2)
    start_server(uuid)


def create_server(request, name):
    try:
        return upcloud("POST", "server", request)["server"]
    except (OSError, RuntimeError, http.client.HTTPException) as error:
        if not ambiguous_write(error):
            raise
        print(f"Create outcome uncertain for {name} ({type(error).__name__}); looking up ownership without retry",
              file=sys.stderr, flush=True)
        for _ in range(12):
            try:
                matches = labeled("server", name)
            except (OSError, RuntimeError, http.client.HTTPException) as read_error:
                if not ambiguous_write(read_error):
                    raise
            else:
                if len(matches) == 1 and matches[0]["title"] == name:
                    return matches[0]
                if matches:
                    raise RuntimeError(f"Cannot identify a unique created server for {name}") from error
            time.sleep(5)
        raise RuntimeError(f"Create could not be confirmed; check UpCloud for {name} and its disks") from error


def provision(run, attempt, retain=False, diagnostic_key="", diagnostic_source=""):
    name = identity(run, attempt, retain)
    if retain:
        print(f"::warning::Cleanup OFF for {name}. The VM and disks may continue billing until manually deleted.",
              flush=True)
    diagnostic_key, rules = diagnostic_access(retain, diagnostic_key, diagnostic_source)
    label = "upcloud-" + secrets.token_hex(16)
    downloads = github("GET", f"repos/{REPO}/actions/runners/downloads")
    download = next(item for item in downloads if item["os"] == "linux" and item["architecture"] == "x64")
    if not re.fullmatch(r"[0-9a-f]{64}", download["sha256_checksum"]):
        raise RuntimeError("GitHub runner checksum is invalid")
    if not download["download_url"].startswith("https://github.com/actions/runner/releases/download/"):
        raise RuntimeError("Unexpected GitHub runner download URL")
    with tempfile.TemporaryDirectory() as directory:
        key = os.path.join(directory, "ephemeral")
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", key], check=True)
        with open(key + ".pub", encoding="utf-8") as public_key:
            ssh_key = public_key.read().strip()

    def disk(action, suffix, size, address):
        result = {"action": action, "title": name + suffix, "size": size,
                  "address": address, "labels": [{"key": "tm-run", "value": name}]}
        if action == "clone":
            result["storage"] = TEMPLATE
        return result

    request = {"server": {
        "zone": ZONE, "title": name, "hostname": name + ".local",
        "plan": PLAN, "metadata": "yes", "simple_backup": "no", "firewall": "on",
        "boot_order": "disk", "remote_access_enabled": "no",
        "labels": {"label": [{"key": "tm-run", "value": name}]},
        "password_delivery": "none",
        "login_user": {"username": "root", "create_password": "no", "ssh_keys": {"ssh_key": [ssh_key]}},
        "storage_devices": {"storage_device": [disk("create", "-boot", 50, "virtio:0"),
                                                disk("create", "-data", 100, "virtio:1")]},
        "networking": {"interfaces": {"interface": [
            {"type": kind, "bootable": "no", "ip_addresses": {"ip_address": [{"family": "IPv4"}]}}
            for kind in ("public", "utility")]}},
    }}
    # Never retry this non-idempotent request; cleanup recovers by its unique label.
    server = create_server(request, name)
    print(f"Created server {server['uuid']} for {name}", flush=True)
    prepare_os(server["uuid"], name, ssh_key, lambda: bootstrap(
        name, label, github("POST", f"repos/{REPO}/actions/runners/registration-token")["token"],
        download, diagnostic_key,
    ), rules)
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        output.write(f"label={label}\n")
    deadline = time.monotonic() + 25 * 60
    while time.monotonic() < deadline:
        if any(r["name"] == name and r["status"] == "online" for r in runners()):
            print("Ephemeral runner is online", flush=True)
            return
        time.sleep(15)
    raise RuntimeError("Runner did not come online within 25 minutes")


def labeled(kind, name):
    if kind == "storage/private":
        # A rebuild can create its new disk before we can add the ownership label.
        return [disk for disk in upcloud("GET", kind)["storages"]["storage"]
                if disk["title"] in (name + "-boot", name + "-data")
                or {"key": "tm-run", "value": name} in disk.get("labels", [])]
    path = kind + "?" + urllib.parse.urlencode({"label": "tm-run=" + name})
    result = upcloud("GET", path)
    return result["servers"]["server"] if kind == "server" else result["storages"]["storage"]


def cleanup(name):
    match = ATTEMPT_NAME.fullmatch(name)
    if not match:
        raise ValueError("Refusing to clean an invalid resource name")
    if match[3]:
        raise ValueError("Refusing automatic cleanup of explicitly retained resources")
    for server in labeled("server", name):
        if server["title"] != name:
            raise RuntimeError("Refusing to delete a server with a mismatched title")
        uuid = server["uuid"]
        for _ in range(60):
            details = upcloud("GET", "server/" + uuid, missing_ok=True)
            if details is None:
                break
            details = details["server"]
            devices = details["storage_devices"]["storage_device"]
            if any(d["storage_title"] not in (name + "-boot", name + "-data") for d in devices):
                raise RuntimeError("Refusing to delete a server with unexpected attached storage")
            if details["state"] == "stopped":
                try:
                    upcloud("DELETE", "server/" + uuid + "?storages=1&backups=delete", missing_ok=True)
                    break
                except UpcloudError as error:
                    if error.status != 409:
                        raise
            elif details["state"] in ("started", "error"):
                try:
                    upcloud("POST", "server/" + uuid + "/stop", {"stop_server": {"stop_type": "hard"}})
                except UpcloudError as error:
                    if error.status != 409:
                        raise
            time.sleep(10)
        else:
            raise RuntimeError(f"Server {uuid} did not stop; manual cleanup required")
    for _ in range(30):
        disks = labeled("storage/private", name)
        if not disks:
            break
        for disk in disks:
            if disk["title"] not in (name + "-boot", name + "-data") or disk["type"] != "normal":
                raise RuntimeError("Refusing to delete unexpected storage")
            detail = upcloud("GET", "storage/" + disk["uuid"], missing_ok=True)
            if detail is None:
                continue
            if detail["storage"].get("servers", {}).get("server"):
                continue
            if detail["storage"]["state"] == "online":
                try:
                    upcloud("DELETE", "storage/" + disk["uuid"] + "?backups=delete", missing_ok=True)
                except UpcloudError as error:
                    if error.status != 409:
                        raise
        time.sleep(10)
    else:
        raise RuntimeError(f"Storage remains for {name}; manual cleanup required")
    for runner in runners():
        if runner["name"] == name:
            github("DELETE", f"repos/{REPO}/actions/runners/{runner['id']}")
    print(f"Cleanup complete for {name}", flush=True)


def reaper():
    servers = upcloud("GET", "server?label=tm-run")["servers"]["server"]
    disks = upcloud("GET", "storage/private")["storages"]["storage"]
    names = {x["title"] for x in servers}
    names.update(x["title"].removesuffix("-boot").removesuffix("-data")
                 for x in disks if x["title"].startswith(PREFIX))
    names.update(x["name"] for x in runners() if x["name"].startswith(PREFIX))
    failures = []
    for name in sorted(names):
        match = ATTEMPT_NAME.fullmatch(name)
        if not match:
            print(f"Skipping unrecognized resource {name}", file=sys.stderr)
            continue
        if match[3]:
            print(f"Preserving {name}; billing may continue until manually deleted", flush=True)
            continue
        try:
            run = github("GET", f"repos/{REPO}/actions/runs/{match[1]}/attempts/{match[2]}")
            created = time.strptime(run["created_at"], "%Y-%m-%dT%H:%M:%SZ")
            age = time.time() - calendar.timegm(created)
            if run["status"] == "completed" or age > MAX_AGE:
                cleanup(name)
        except (RuntimeError, ValueError, KeyError, OSError) as error:
            failures.append(name)
            print(f"Recovery failed for {name}: {error}", file=sys.stderr)
    if failures:
        raise RuntimeError("Recovery failed for: " + ", ".join(failures))


def main():
    if len(sys.argv) == 2 and sys.argv[1] == "provision":
        provision(os.environ["GITHUB_RUN_ID"], os.environ["GITHUB_RUN_ATTEMPT"],
                  retain=os.environ.get("RETAIN_RESOURCES") == "true",
                  diagnostic_key=os.environ.get("DIAGNOSTIC_SSH_KEY", ""),
                  diagnostic_source=os.environ.get("DIAGNOSTIC_SOURCE", ""))
    elif len(sys.argv) == 2 and sys.argv[1] == "cleanup":
        cleanup(identity(os.environ["GITHUB_RUN_ID"], os.environ["GITHUB_RUN_ATTEMPT"]))
    elif len(sys.argv) == 2 and sys.argv[1] == "reap":
        reaper()
    else:
        raise ValueError("Usage: upcloud-runner.py provision|cleanup|reap")


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, ValueError, KeyError, OSError, subprocess.SubprocessError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        sys.exit(1)
