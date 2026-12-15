# On-demand UpCloud 10k run

This workflow runs one `throughput_stress` scenario, not the sharded `weekly`
or duration-based `soak` mode. It requires exactly 10,000 successful outer
iterations at maximum concurrency 50. It uses Ubuntu 24.04 in `fi-hel1`, one
`STARTER-4xCPU-16GB` server, a 50 GiB boot disk, and a **separate 100 GiB**
disk mounted at `/var/lib/docker`. The latter holds MongoDB's Docker volumes.
Check UpCloud availability, quotas and current pricing first; storage beyond
the plan allowance and the VM are billable.

## One-time setup

1. Enable GitHub Actions for this repository. On Windows, run `gh auth status`
   and confirm the active account has repository admin access. If `GH_TOKEN`
   or `GITHUB_TOKEN` overrides the desired stored identity, clear it in the
   PowerShell session before running `gh` commands.
2. Store the existing UpCloud API **token**, without pasting it into chat or
   putting it in a command, file, or shell history:

   ```powershell
   gh secret set UPCLOUD_API_TOKEN --repo sagdelen/temporal-mongodb-tests
   ```

   Paste it into the CLI's interactive prompt. It must allow API operations
   from GitHub-hosted runners, including listing, creating, stopping and
   deleting servers and storage, rebuilding the stopped server, resizing and
   labeling its rebuilt boot disk, and managing its firewall rules.
   IP-restricted tokens must allow those runners'
   changing IP addresses. Keep the token valid for cleanup and recovery.
3. Create a separate, repository-restricted fine-grained GitHub PAT with
   **Administration: read and write** and **Actions: read**. Store it via the
   same CLI identity:

   ```powershell
   gh secret set RUNNER_ADMIN_TOKEN --repo sagdelen/temporal-mongodb-tests
   ```

   Paste it into the prompt, not the command line. Rotate it before expiry.
   The workflow's `GITHUB_TOKEN` cannot grant repository Administration, so
   it cannot replace this credential. The CLI identity's access to the runner
   registration-token endpoint was checked, but that does not verify a newly
   created PAT or its permissions.

Only the GitHub-hosted provisioning and recovery jobs receive these two
secrets. The VM receives an expiring one-hour GitHub registration token through
UpCloud user data, not the UpCloud or administrator token. User data is
accessible from inside the VM. The runner is ephemeral, has no default labels,
and receives an unpredictable per-run label. **This is a public repository:**
labels are routing hints, not an authorization boundary, and an eligible
untrusted workflow could target a runner if it learns the label. Restrict who
can run/modify workflows and approve fork workflows; do not use this runner for
untrusted PR code or grant it production access. GitHub recommends private
repositories for self-hosted runners. Review the public-repository risk before
enabling this workflow.

## Start and inspect

Run the separate, short **smoke dispatch first** after configuring secrets.
It provisions the same VM and disks and uses the same firewall, isolation,
artifact and cleanup lifecycle, but requires exactly **100** successful outer
iterations at concurrency 50. Its scenario timeout is 15 minutes; its test job
limit is 60 minutes. Setup still takes time and is billable.

```powershell
gh workflow run upcloud-smoke.yml --repo sagdelen/temporal-mongodb-tests --ref main -f temporal_version=1.30.0-mongo.148
```

After inspecting smoke results and cleanup, start the **10k dispatch**:

```powershell
gh workflow run upcloud-10k.yml --repo sagdelen/temporal-mongodb-tests --ref main -f temporal_version=1.30.0-mongo.148
```

Optionally add `-f mongodb_version=7.0.28`. The workflow accepts only `main`.
Use the Actions page or `gh run list --repo sagdelen/temporal-mongodb-tests
--workflow upcloud-10k.yml` to find and inspect the run. The load command has
an 18-hour hard timeout; the self-hosted job is capped at 20 hours. No claim is
made that this workload will finish within either limit. The current upstream
omes revision is recorded in the artifact; it is not pinned. The workflow
checks out Omes before setup and installs the Go version from that checkout's
`go.mod` through `actions/setup-go`. `GOTOOLCHAIN=local` prevents a separate
automatic toolchain download from the Go module proxy during the load.
For Omes dependencies, the Go module proxy is tried first; if it fails (including
HTTP 403 on a module archive), Go tries the source repository directly. Go's
module checksum verification remains enabled.
The 10k dispatch does not expose a count or smoke input: a smoke result cannot
satisfy its 10,000-iteration success gate.

The `upcloud-10k-<run-id>-<attempt>` artifact contains the omes result and log,
container logs, disk usage, summary when available, and omes revision. During
the load, `resource-usage.log` samples container CPU/memory, host CPU (`vmstat`),
host memory (`free`), filesystem usage (`df`), and disk I/O counters
(`/proc/diskstats`) every 60 seconds. Sampling failures are recorded in that
log. Artifacts are retained for seven days. The result is successful only when
omes reports 10,000 started and succeeded iterations and zero failed iterations. Artifacts are
best-effort: a VM crash or forced cancellation can prevent upload.
Smoke artifacts are named `upcloud-smoke-100-<run-id>-<attempt>` and require
100 started and succeeded iterations, with zero failures.

## Network isolation before the workload

The UpCloud API auto-starts new servers and has no inline public firewall rule
field or stopped-create option. Simply enabling `firewall` at creation does not
prove that its initial rules deny incoming traffic. To avoid a guest-service
exposure window, provisioning initially creates **blank boot storage with no
OS or user data**, enables the provider firewall, and disables network boot
and VNC. The empty machine is stopped before an OS is installed.

While stopped, provisioning replaces the Public & Utility firewall policy and
checks it through the API. By default, only DHCP replies and DNS/NTP UDP replies
to high client ports are accepted inbound; all other inbound IPv4/IPv6 traffic,
including SSH, MongoDB and Temporal TCP ports, is dropped. Outbound traffic and
the provider's automatic return traffic for outbound TCP remain available.
There are no private SDN interfaces. After the documented two-minute firewall
propagation interval, provisioning verifies the policy again, rebuilds the
stopped VM from Ubuntu, verifies the firewall a final time, and only then
starts the OS. Any missing, disabled or mismatched policy blocks that start.
The new boot volume is resized back to 50 GiB before boot. Rebuild failures
and any new unlabeled boot volume are included in resource recovery.

`upcloud-firewall-<run-id>-<attempt>` records the last pre-OS-start API policy
readback. This is control-plane evidence, **not an external packet-filter
test**. The starter requests asynchronous boot and reads server state rather
than treating a request timeout as proof of failure or submitting another
start. An uncertain create is looked up by its exact ownership label, not retried.

As an independent defense, these workflows set `HOST_BIND_ADDRESS=127.0.0.1`
and validate the rendered Compose configuration **before starting containers**.
All published ports must bind loopback, and Docker must be version 28 or newer
with normal NAT bridge networking. Older Docker versions had a documented
same-L2 loopback publishing exposure and are rejected. This does not rely on
UFW or Docker-bypassed host INPUT rules. Other local and existing CI modes
retain their default `0.0.0.0` bindings. Containers communicate internally on
the bridge network; the load generator uses localhost. See Docker's
[port-publishing documentation](https://docs.docker.com/engine/network/port-publishing/).

## Cleanup and recovery

An independent GitHub-hosted job attempts cleanup on success, failure and
ordinary cancellation. It stops the uniquely labeled server, deletes it with
its disks and backups, removes orphaned matching disks, and removes any matching
runner registration. It refuses to delete a server with unexpected attached
storage. A separate hourly GitHub-hosted reaper checks matching resources for
completed attempts and attempts older than 26 hours. It can also be started
after a canceled run has completed:

```powershell
gh workflow run upcloud-reaper.yml --repo sagdelen/temporal-mongodb-tests --ref main
```

The 26-hour limit can terminate a stuck or long-running test. Scheduled Actions
may be delayed, disabled after public-repository inactivity, or fail because of
expired tokens, GitHub/UpCloud outages or account limits. Forced cancellation
can also prevent cleanup. **Neither cleanup nor cost control is guaranteed.**
Check both workflow results and the UpCloud console after every run, especially
after a failed create request: delete the exact
`temporal-mongodb-upcloud-<run-id>-<attempt>` server and its `-boot` and
`-data` disks if they remain, and remove its runner in repository Actions
settings. Don't delete unrelated resources. Restore valid credentials before
retrying recovery. No VM is created by the reaper.

### Retain a run for diagnosis

Both dispatches default to `cleanup=true`. Set `cleanup=false` only when
you intend to pay for the retained infrastructure. The VM, boot disk and data
disk are named `temporal-mongodb-upcloud-<run-id>-<attempt>-retained` (disks
append `-boot` or `-data`). The marker is assigned **at creation** so both
cleanup paths leave the exact attempt alone even after a timeout, before
runner registration, or while an unlabeled replacement disk is being rebuilt.
When the test job can run its final steps, it stops the containers without
removing them or their volumes so their state stays available for diagnosis.
**Billing can continue even after the job ends or the VM stops.** When ready,
manually delete that server and its disks in UpCloud, and remove any remaining
runner registration in GitHub; the orphan reaper intentionally won't do it.

Optional diagnostic SSH accepts a dedicated Ed25519 **public** key and one
public IPv4 source address. Store the operator's IPv4 address (not a CIDR) in
`UPCLOUD_DIAGNOSTIC_SOURCE` with `gh secret set`. Pass only the public key in
`diagnostic_ssh_key`; keep the private key local. For example, from PowerShell:

```powershell
gh secret set UPCLOUD_DIAGNOSTIC_SOURCE --repo sagdelen/temporal-mongodb-tests
$publicKey = (Get-Content "$HOME\.ssh\upcloud-diagnostics.pub" -Raw).Trim()
gh workflow run upcloud-10k.yml --repo sagdelen/temporal-mongodb-tests --ref main -f temporal_version=1.30.0-mongo.148 -f cleanup=false -f "diagnostic_ssh_key=$publicKey"
```

Only that IPv4 address can reach TCP 22; the provider rule is set before boot
and its source address is redacted in the public firewall report. The provision
log prints the VM address; connect with `ssh -i "$HOME\.ssh\upcloud-diagnostics"
diagnostics@<vm-ip>` after the guest reaches bootstrap. The diagnostic account
has `sudo` access but no password or SSH forwarding. Use the dedicated key
only for this VM, verify the host fingerprint when an independent record is
available, and don't forward an SSH agent. No provider or GitHub admin
credentials are installed on the VM. If boot fails before SSH setup, inspect
the retained resources and server state in the UpCloud panel; don't widen the
firewall to troubleshoot. Without a diagnostic key, inbound SSH remains closed.

References: [UpCloud server API](https://developers.upcloud.com/1.3/8-servers/),
[UpCloud firewall API](https://developers.upcloud.com/1.3/11-firewall/),
[UpCloud server plans](https://upcloud.com/docs/products/cloud-servers/configurations/),
and [GitHub runner API](https://docs.github.com/en/rest/actions/self-hosted-runners).
