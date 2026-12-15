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
   deleting servers and storage. IP-restricted tokens must allow those runners'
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

From PowerShell, replace the example image tag with the image to test:

```powershell
gh workflow run upcloud-10k.yml --repo sagdelen/temporal-mongodb-tests --ref main -f temporal_version=1.30.0-mongo.148
```

Optionally add `-f mongodb_version=7.0.28`. The workflow accepts only `main`.
Use the Actions page or `gh run list --repo sagdelen/temporal-mongodb-tests
--workflow upcloud-10k.yml` to find and inspect the run. The load command has
an 18-hour hard timeout; the self-hosted job is capped at 20 hours. No claim is
made that this workload will finish within either limit. The current upstream
omes revision is recorded in the artifact; it is not pinned.

The `upcloud-10k-<run-id>-<attempt>` artifact contains the omes result and log,
container logs, disk usage, summary when available, and omes revision. It is
retained for seven days. The result is successful only when omes reports 10,000
started and succeeded iterations and zero failed iterations. Artifacts are
best-effort: a VM crash or forced cancellation can prevent upload.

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

References: [UpCloud server API](https://developers.upcloud.com/1.3/8-servers/),
[UpCloud server plans](https://upcloud.com/docs/products/cloud-servers/configurations/),
and [GitHub runner API](https://docs.github.com/en/rest/actions/self-hosted-runners).
