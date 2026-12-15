import copy
import importlib.util
from pathlib import Path
import unittest

spec = importlib.util.spec_from_file_location(
    "runner_network", Path(__file__).resolve().parents[1] / "check-runner-network.py"
)
network = importlib.util.module_from_spec(spec)
spec.loader.exec_module(network)


class RunnerNetworkTests(unittest.TestCase):
    def setUp(self):
        self.config = {
            "services": {
                name: {"ports": [{"host_ip": "127.0.0.1", "protocol": "tcp", "published": str(port)}
                                  for port in ports]}
                for name, ports in {"mongodb": [27017], "temporal-server": [7233, 7234, 7235, 7239]}.items()
            },
            "networks": {"temporal-mongodb": {"driver": "bridge"}},
        }

    def test_loopback_nat_configuration(self):
        network.validate(self.config, "28.2.2")

    def test_rejects_all_interface_ipv4_ipv6_and_missing_binding(self):
        for address in ("0.0.0.0", "::", "", None):
            config = copy.deepcopy(self.config)
            config["services"]["mongodb"]["ports"][0]["host_ip"] = address
            with self.subTest(address=address), self.assertRaisesRegex(ValueError, "Non-loopback"):
                network.validate(config, "28.2.2")

    def test_rejects_docker_with_known_loopback_l2_exposure(self):
        with self.assertRaisesRegex(ValueError, "Docker Engine 28"):
            network.validate(self.config, "27.5.1")

    def test_rejects_host_network_and_routed_bridge(self):
        self.config["services"]["mongodb"]["network_mode"] = "host"
        with self.assertRaisesRegex(ValueError, "Unsafe networking"):
            network.validate(self.config, "28.2.2")
        del self.config["services"]["mongodb"]["network_mode"]
        self.config["networks"]["temporal-mongodb"]["driver_opts"] = {
            "com.docker.network.bridge.gateway_mode_ipv4": "routed"
        }
        with self.assertRaisesRegex(ValueError, "NAT"):
            network.validate(self.config, "28.2.2")

    def test_rejects_unverified_external_network(self):
        self.config["networks"]["temporal-mongodb"]["external"] = True
        with self.assertRaisesRegex(ValueError, "NAT"):
            network.validate(self.config, "28.2.2")


if __name__ == "__main__":
    unittest.main()
