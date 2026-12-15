import base64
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
                 mock.patch.object(runner, "prepare_os") as prepare, \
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
        self.assertEqual(server["firewall"], "on")
        self.assertEqual(server["boot_order"], "disk")
        self.assertEqual(server["remote_access_enabled"], "no")
        self.assertTrue(all(nic["bootable"] == "no" for nic in server["networking"]["interfaces"]["interface"]))
        disks = server["storage_devices"]["storage_device"]
        self.assertEqual([(d["size"], d["address"]) for d in disks], [(50, "virtio:0"), (100, "virtio:1")])
        self.assertTrue(all(d["action"] == "create" and "storage" not in d for d in disks))
        self.assertNotIn("user_data", server)
        prepare.assert_called_once()

    def test_prepare_os_checks_firewall_before_rebuild_and_start(self):
        name = runner.identity("42", "1")
        events = []
        rebuilt = False

        def api(method, path, body=None, **kwargs):
            nonlocal rebuilt
            events.append((method, path, body))
            if path == "server/vm":
                started = any(e[:2] == ("POST", "server/vm/start") for e in events)
                return {"server": {"state": "started" if started else "stopped", "firewall": "on", "storage_devices": {
                    "storage_device": [{"address": "virtio:0", "storage_title": name + "-boot",
                                        "storage": "new-boot" if rebuilt else "blank-boot"}]}}}
            if method == "GET" and path.endswith("/firewall_rule"):
                return {"firewall_rules": {"firewall_rule": runner.FIREWALL_RULES}}
            if method == "POST" and path.endswith("/rebuild"):
                rebuilt = True
            if method == "GET" and path == "storage/new-boot":
                return {"storage": {"state": "online", "size": 50 if any(
                    e[:2] == ("PUT", "storage/new-boot") for e in events) else 25}}
            return {}

        with mock.patch.object(runner, "upcloud", side_effect=api), \
             mock.patch.object(runner.time, "sleep", side_effect=lambda n: events.append(("sleep", n))):
            runner.prepare_os("vm", name, "ssh-ed25519 test", lambda: "bootstrap")
        rebuild_index = next(i for i, e in enumerate(events) if e[:2] == ("POST", "server/vm/rebuild"))
        start_index = next(i for i, e in enumerate(events) if e[:2] == ("POST", "server/vm/start"))
        self.assertIn(("sleep", 120), events[:rebuild_index])
        self.assertEqual(sum(e[:2] == ("GET", "server/vm/firewall_rule") for e in events[:rebuild_index]), 2)
        self.assertIn(("GET", "server/vm/firewall_rule", None), events[rebuild_index:start_index])
        self.assertEqual(events[rebuild_index][2]["server_rebuild"]["detach_disk"], "blank-boot")
        resize = next(e[2]["storage"] for e in events if e[:2] == ("PUT", "storage/new-boot"))
        self.assertEqual(resize["size"], 50)
        self.assertEqual(resize["filesystem_resize"], "yes")
        self.assertEqual(events[start_index][2], {"server": {"start_type": "async"}})
        self.assertEqual(events[-1][:2], ("GET", "server/vm"))

    def test_timed_out_async_start_is_reconciled_without_reposting(self):
        with mock.patch.object(runner, "upcloud", side_effect=[
            TimeoutError("read timed out"), {"server": {"state": "maintenance"}},
            {"server": {"state": "started"}},
        ]) as api, mock.patch.object(runner.time, "sleep"):
            runner.start_server("vm")
        self.assertEqual([c.args[:2] for c in api.call_args_list],
                         [("POST", "server/vm/start"), ("GET", "server/vm"), ("GET", "server/vm")])

    def test_unconfirmed_start_is_never_reposted(self):
        with mock.patch.object(runner, "upcloud", side_effect=[
            TimeoutError("read timed out"), *[{"server": {"state": "stopped"}}] * 36,
        ]) as api, mock.patch.object(runner.time, "sleep"):
            with self.assertRaisesRegex(RuntimeError, "start was not resent"):
                runner.start_server("vm")
        self.assertEqual(sum(call.args[0] == "POST" for call in api.call_args_list), 1)

    def test_uncertain_create_recovers_exact_retained_name_without_reposting(self):
        name = runner.identity("42", "1", retain=True)
        server = {"uuid": "vm", "title": name}
        with mock.patch.object(runner, "upcloud", side_effect=TimeoutError) as api, \
             mock.patch.object(runner, "labeled", side_effect=[[], [server]]) as listing, \
             mock.patch.object(runner.time, "sleep"):
            self.assertEqual(runner.create_server({}, name), server)
        self.assertEqual(api.call_count, 1)
        self.assertEqual(listing.call_args_list, [mock.call("server", name)] * 2)

    def test_retention_marks_every_resource_before_create_can_fail(self):
        name = runner.identity("42", "1", retain=True)
        download = {"os": "linux", "architecture": "x64", "sha256_checksum": "a" * 64,
                    "download_url": "https://github.com/actions/runner/releases/download/v1/runner.tar.gz"}

        def keygen(command, **kwargs):
            Path(command[-1] + ".pub").write_text("ssh-ed25519 test", encoding="utf-8")

        with mock.patch.object(runner, "github", return_value=[download]), \
             mock.patch.object(runner.subprocess, "run", side_effect=keygen), \
             mock.patch.object(runner, "create_server", side_effect=RuntimeError("create failed")) as create:
            with self.assertRaisesRegex(RuntimeError, "create failed"):
                runner.provision("42", "1", retain=True)
        request, lookup_name = create.call_args.args
        server = request["server"]
        self.assertEqual(server["title"], lookup_name)
        self.assertEqual(server["labels"]["label"], [{"key": "tm-run", "value": name}])
        self.assertEqual([(disk["title"], disk["labels"]) for disk in server["storage_devices"]["storage_device"]],
                         [(name + suffix, [{"key": "tm-run", "value": name}]) for suffix in ("-boot", "-data")])

    def test_diagnostic_access_only_accepts_one_public_source_and_key(self):
        key = "ssh-ed25519 " + base64.b64encode(b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20" + bytes(32)).decode()
        configured_key, rules = runner.diagnostic_access(True, key + " operator", "1.1.1.1")
        self.assertEqual(configured_key, key)
        self.assertEqual(rules[-2], {"direction": "in", "action": "accept", "family": "IPv4", "protocol": "tcp",
                                     "source_address_start": "1.1.1.1", "source_address_end": "1.1.1.1",
                                     "destination_port_start": "22", "destination_port_end": "22"})
        self.assertEqual(rules[-1], {"direction": "in", "action": "drop"})
        for retain, supplied_key, source in (
            (False, key, "1.1.1.1"), (True, key, "0.0.0.0/0"), (True, key, "192.168.1.5"),
            (True, key, ""), (True, "ssh-ed25519 bad", "1.1.1.1"),
        ):
            with self.subTest(retain=retain, source=source), self.assertRaises(ValueError):
                runner.diagnostic_access(retain, supplied_key, source)

    def test_all_automatic_cleanup_preserves_retained_partial_resources(self):
        name = runner.identity("42", "2", retain=True)
        with mock.patch.object(runner, "upcloud") as api:
            with self.assertRaisesRegex(ValueError, "explicitly retained"):
                runner.cleanup(name)
            api.assert_not_called()
        with mock.patch.object(runner, "upcloud", side_effect=[
            {"servers": {"server": []}},
            {"storages": {"storage": [{"title": name + "-boot"}]}},
        ]), mock.patch.object(runner, "github") as github, \
             mock.patch.object(runner, "runners", return_value=[]), \
             mock.patch.object(runner, "cleanup") as cleanup:
            runner.reaper()
            github.assert_not_called()
            cleanup.assert_not_called()

    def test_later_firewall_changes_prevent_os_start(self):
        name = runner.identity("42", "1")
        for failing_check in (2, 3):
            events = []
            def api(method, path, body=None, **kwargs):
                events.append((method, path, body))
                if path == "server/vm":
                    return {"server": {"state": "stopped", "firewall": "on", "storage_devices": {
                        "storage_device": [{"address": "virtio:0", "storage_title": name + "-boot",
                                            "storage": "boot"}]}}}
                if method == "GET" and path.endswith("/firewall_rule"):
                    count = sum(e[:2] == ("GET", path) for e in events)
                    return {"firewall_rules": {"firewall_rule":
                            [] if count == failing_check else runner.FIREWALL_RULES}}
                if method == "GET" and path == "storage/boot":
                    return {"storage": {"state": "online", "size": 50}}
                return {}
            with self.subTest(failing_check=failing_check), \
                 mock.patch.object(runner, "upcloud", side_effect=api), \
                 mock.patch.object(runner.time, "sleep"):
                with self.assertRaisesRegex(RuntimeError, "firewall rules"):
                    runner.prepare_os("vm", name, "ssh-key", lambda: "bootstrap")
            self.assertFalse(any(e[:2] == ("POST", "server/vm/start") for e in events))
            for event in events:
                if event[:2] == ("PUT", "storage/boot"):
                    self.assertNotIn("size", event[2]["storage"])

    def test_firewall_mismatch_prevents_rebuild_or_start(self):
        for rules in ([], [{"direction": "in", "action": "accept"}],
                      runner.FIREWALL_RULES[:-1]):
            with self.subTest(rules=rules), \
                 mock.patch.object(runner, "wait_stopped", return_value={"storage_devices": {
                     "storage_device": [{"address": "virtio:0", "storage_title": runner.identity("42", "1") + "-boot",
                                         "storage": "blank-boot"}]}}), \
                 mock.patch.object(runner, "upcloud", side_effect=[
                     {}, {"server": {"state": "stopped", "firewall": "on"}},
                     {"firewall_rules": {"firewall_rule": rules}},
                 ]) as api:
                with self.assertRaisesRegex(RuntimeError, "firewall rules"):
                    runner.prepare_os("vm", runner.identity("42", "1"), "ssh-key", lambda: "bootstrap")
                self.assertFalse(any(c.args[0] == "POST" for c in api.call_args_list))

    def test_firewall_must_remain_enabled_and_stopped(self):
        for state, enabled in (("started", "on"), ("stopped", "off")):
            with mock.patch.object(runner, "upcloud", return_value={
                "server": {"state": state, "firewall": enabled}
            }):
                with self.assertRaisesRegex(RuntimeError, "Refusing OS boot"):
                    runner.verify_firewall("vm")

    def test_unlabeled_rebuild_storage_is_recoverable_by_exact_title(self):
        name = runner.identity("42", "1")
        disks = [{"title": name + "-boot", "uuid": "rebuilt"}, {"title": "other", "uuid": "keep"}]
        with mock.patch.object(runner, "upcloud", return_value={"storages": {"storage": disks}}):
            self.assertEqual(runner.labeled("storage/private", name), [disks[0]])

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
            if path == "storage/private":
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
