import importlib.util
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

spec = importlib.util.spec_from_file_location(
    "upcloud_runner", Path(__file__).resolve().parents[1] / "upcloud-runner.py"
)
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)


class UpcloudRunnerTests(unittest.TestCase):
    def test_provision_has_dedicated_plan_disks_and_ephemeral_registration(self):
        requests = []
        download = {
            "os": "linux",
            "architecture": "x64",
            "download_url": "https://github.com/actions/runner/releases/download/v1/runner.tar.gz",
            "sha256_checksum": "a" * 64,
        }

        def github(method, path):
            return {"token": "short-lived"} if method == "POST" else [download]

        def upcloud(method, path, body=None, **kwargs):
            requests.append((method, path, body))
            return {"server": {"uuid": "test-uuid"}}

        def keygen(command, **kwargs):
            Path(command[-1] + ".pub").write_text("ssh-ed25519 test", encoding="utf-8")

        with tempfile.TemporaryDirectory() as temp:
            output = str(Path(temp) / "output")
            with mock.patch.dict(os.environ, {"GITHUB_OUTPUT": output}), \
                 mock.patch.object(runner, "github", side_effect=github), \
                 mock.patch.object(runner, "upcloud", side_effect=upcloud), \
                 mock.patch.object(runner.subprocess, "run", side_effect=keygen), \
                 mock.patch.object(runner, "runners", return_value=[
                     {"name": runner.identity("42", "1"), "status": "online"}
                 ]):
                runner.provision("42", "1")
            label = Path(output).read_text(encoding="utf-8").strip().split("=", 1)[1]
        self.assertRegex(label, r"^upcloud-[0-9a-f]{32}$")
        self.assertEqual(len(requests), 1)
        server = requests[0][2]["server"]
        self.assertEqual(server["plan"], "STARTER-4xCPU-16GB")
        self.assertEqual(server["simple_backup"], "no")
        disks = server["storage_devices"]["storage_device"]
        self.assertEqual([(d["size"], d["address"]) for d in disks], [(50, "virtio:0"), (100, "virtio:1")])
        self.assertIn("--no-default-labels --ephemeral", server["user_data"])
        self.assertIn(label, server["user_data"])
        self.assertNotIn("UPCLOUD_API_TOKEN", server["user_data"])

    def test_cleanup_deletes_server_disks_and_only_matching_runner(self):
        name = runner.identity("42", "1")
        calls = []

        def upcloud(method, path, body=None, **kwargs):
            calls.append((method, path))
            if path.startswith("server?"):
                return {"servers": {"server": [{"title": name, "uuid": "vm"}]}}
            if path == "server/vm":
                return {"server": {"state": "stopped", "storage_devices": {
                    "storage_device": [{"storage_title": name + "-data"}]}}}
            if path.startswith("storage/private?"):
                return {"storages": {"storage": []}}
            return {}

        with mock.patch.object(runner, "upcloud", side_effect=upcloud), \
             mock.patch.object(runner, "runners", return_value=[
                 {"name": name, "id": 9}, {"name": "unrelated", "id": 10}
             ]), mock.patch.object(runner, "github") as github:
            runner.cleanup(name)
        self.assertIn(("DELETE", "server/vm?storages=1&backups=delete"), calls)
        github.assert_called_once_with("DELETE", f"repos/{runner.REPO}/actions/runners/9")

    def test_cleanup_refuses_unexpected_attached_disk(self):
        name = runner.identity("42", "1")
        with mock.patch.object(runner, "labeled", return_value=[{"title": name, "uuid": "vm"}]), \
             mock.patch.object(runner, "upcloud", return_value={"server": {
                 "state": "stopped", "storage_devices": {"storage_device": [
                     {"storage_title": "someone-elses-disk"}]}}}) as api:
            with self.assertRaisesRegex(RuntimeError, "unexpected attached storage"):
                runner.cleanup(name)
            self.assertEqual(api.call_count, 1)

    def test_cleanup_retries_transient_stop_and_delete_conflicts(self):
        name = runner.identity("42", "1")
        responses = iter([
            {"server": {"state": "started", "storage_devices": {"storage_device": []}}},
            runner.UpcloudError("POST", "server/vm/stop", 409),
            {"server": {"state": "stopped", "storage_devices": {"storage_device": []}}},
            runner.UpcloudError("DELETE", "server/vm", 409),
            {"server": {"state": "stopped", "storage_devices": {"storage_device": []}}},
            {},
        ])
        def api(*args, **kwargs):
            result = next(responses)
            if isinstance(result, Exception):
                raise result
            return result
        with mock.patch.object(runner, "labeled", side_effect=[
            [{"title": name, "uuid": "vm"}], []
        ]), mock.patch.object(runner, "upcloud", side_effect=api), \
             mock.patch.object(runner, "runners", return_value=[]), \
             mock.patch.object(runner.time, "sleep"):
            runner.cleanup(name)

    def test_orphan_storage_is_deleted_only_when_detached(self):
        name = runner.identity("42", "1")
        disks = [{"title": name + "-data", "type": "normal", "uuid": "disk"}]
        listings = iter([[], disks, []])
        detail = {"storage": {"state": "online", "servers": {"server": []}}}
        with mock.patch.object(runner, "labeled", side_effect=lambda *args: next(listings)), \
             mock.patch.object(runner, "upcloud", return_value=detail) as api, \
             mock.patch.object(runner, "runners", return_value=[]), \
             mock.patch.object(runner.time, "sleep"):
            runner.cleanup(name)
        self.assertEqual(api.call_args_list[1].args[:2], ("DELETE", "storage/disk?backups=delete"))

    def test_reaper_uses_attempt_and_preserves_active_run(self):
        name = runner.identity("42", "2")
        with mock.patch.object(runner, "upcloud", side_effect=[
            {"servers": {"server": [{"title": name}]}},
            {"storages": {"storage": []}},
        ]), mock.patch.object(runner, "github", return_value={
            "status": "in_progress", "created_at": "2026-12-15T00:00:00Z"
        }) as github, mock.patch.object(runner, "runners", return_value=[]), \
             mock.patch.object(runner.time, "time", return_value=1797296400), \
             mock.patch.object(runner, "cleanup") as cleanup:
            runner.reaper()
        github.assert_called_once_with("GET", f"repos/{runner.REPO}/actions/runs/42/attempts/2")
        cleanup.assert_not_called()

    def test_reaper_cleans_completed_or_expired_attempts(self):
        name = runner.identity("42", "1")
        for status, now in (("completed", 1797292800), ("in_progress", 1797292800 + runner.MAX_AGE + 1)):
            with self.subTest(status=status), mock.patch.object(runner, "upcloud", side_effect=[
                {"servers": {"server": [{"title": name}]}},
                {"storages": {"storage": []}},
            ]), mock.patch.object(runner, "github", return_value={
                "status": status, "created_at": "2026-12-15T00:00:00Z"
            }), mock.patch.object(runner, "runners", return_value=[]), \
                 mock.patch.object(runner.time, "time", return_value=now), \
                 mock.patch.object(runner, "cleanup") as cleanup:
                runner.reaper()
            cleanup.assert_called_once_with(name)

    def test_reaper_finds_orphaned_registration(self):
        name = runner.identity("42", "1")
        with mock.patch.object(runner, "upcloud", side_effect=[
            {"servers": {"server": []}}, {"storages": {"storage": []}},
        ]), mock.patch.object(runner, "runners", return_value=[{"name": name}]), \
             mock.patch.object(runner, "github", return_value={
                 "status": "completed", "created_at": "2026-12-15T00:00:00Z"
             }), mock.patch.object(runner, "cleanup") as cleanup:
            runner.reaper()
        cleanup.assert_called_once_with(name)

    def test_reaper_continues_after_one_recovery_failure(self):
        first = runner.identity("42", "1")
        second = runner.identity("43", "1")
        with mock.patch.object(runner, "upcloud", side_effect=[
            {"servers": {"server": [{"title": first}, {"title": second}]}},
            {"storages": {"storage": []}},
        ]), mock.patch.object(runner, "runners", return_value=[]), \
             mock.patch.object(runner, "github", return_value={
                 "status": "completed", "created_at": "2026-12-15T00:00:00Z"
             }), mock.patch.object(runner, "cleanup", side_effect=[
                 RuntimeError("unavailable"), None
             ]) as cleanup:
            with self.assertRaisesRegex(RuntimeError, first):
                runner.reaper()
        self.assertEqual(cleanup.call_args_list, [mock.call(first), mock.call(second)])

    def test_rejects_bad_names(self):
        for run, attempt in [("0", "1"), ("42", "1/other"), ("42", "0")]:
            with self.assertRaises(ValueError):
                runner.identity(run, attempt)
        with self.assertRaises(ValueError):
            runner.cleanup("unrelated")


if __name__ == "__main__":
    unittest.main()
