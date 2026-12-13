"""The opt-in observability stack. Run: python -m unittest discover -s tests"""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import obs  # noqa: E402
import p4m  # noqa: E402

D = "local-projects4.me"


class RoutingTest(unittest.TestCase):
    def test_default_is_subdomain(self):
        self.assertEqual(obs.routing({}), "subdomain")
        self.assertEqual(obs.routing({"OBS_ROUTING": " Path "}), "path")

    def test_unknown_mode_is_an_error(self):
        with self.assertRaises(obs.ObsError):
            obs.routing({"OBS_ROUTING": "nope"})

    def test_hostname_and_url(self):
        self.assertEqual(obs.hostname(D, "subdomain"), f"grafana.{D}")
        self.assertEqual(obs.grafana_url(D, "subdomain"), f"https://grafana.{D}")
        self.assertEqual(obs.hostname(D, "path"), D)
        self.assertEqual(obs.grafana_url(D, "path"), f"https://{D}/grafana/")


class CaddyTest(unittest.TestCase):
    def test_subdomain_site(self):
        site = obs.caddy_site(D, "subdomain")
        self.assertTrue(site.startswith(f"grafana.{D} {{"))
        self.assertIn("reverse_proxy p4m-obs:3000", site)

    def test_path_site_keeps_the_prefix(self):
        site = obs.caddy_site(D, "path")
        self.assertTrue(site.startswith(f"{D} {{"))
        self.assertIn("handle /grafana* {", site)
        self.assertNotIn("uri strip_prefix", site)
        self.assertIn("reverse_proxy p4m-obs:3000", site)


class ComposeTest(unittest.TestCase):
    def test_path_mode_sets_the_sub_path_env(self):
        text = obs.compose_yml("backend", D, "path")
        self.assertIn(f'GF_SERVER_ROOT_URL: "https://{D}/grafana"', text)
        self.assertIn('GF_SERVER_SERVE_FROM_SUB_PATH: "true"', text)

    def test_subdomain_mode_has_no_sub_path(self):
        text = obs.compose_yml("backend", D, "subdomain")
        self.assertIn(f'GF_SERVER_ROOT_URL: "https://grafana.{D}"', text)
        self.assertNotIn("SERVE_FROM_SUB_PATH", text)

    def test_pinned_image_network_and_named_volume(self):
        text = obs.compose_yml("backend", D, "subdomain")
        self.assertRegex(text, r"image: grafana/otel-lgtm:\d+\.\d+\.\d+\n")
        self.assertIn("container_name: p4m-obs", text)
        self.assertIn("networks: [backend]", text)
        self.assertIn("obs_data:/data", text)
        # OTLP/HTTP reaches the host's loopback only (Talos), nothing else is published
        self.assertIn('ports:\n      - "127.0.0.1:4318:4318"\n', text)
        self.assertEqual(text.count("127.0.0.1:"), 1)
        self.assertNotIn("4317:", text)
        self.assertNotIn("3000:", text)


class ServiceEnvTest(unittest.TestCase):
    def test_endpoint_only_while_enabled(self):
        self.assertEqual(obs.service_env("gaia", True), {"OTEL_EXPORTER_OTLP_ENDPOINT": "http://p4m-obs:4318"})
        self.assertEqual(obs.service_env("gaia", False), {})

    def test_browser_app_is_left_out(self):
        self.assertEqual(obs.service_env("prometheus", True), {})


class P4mWiringTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        for target, value in (("OBS_DIR", self.dir / "obs"), ("OBS_MARKER", self.dir / "obs" / "enabled"),
                              ("PROXY_DIR", self.dir / "proxy")):
            patcher = mock.patch.object(p4m, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def enable(self, routing):
        p4m.OBS_DIR.mkdir(parents=True)
        p4m.OBS_MARKER.write_text("")
        patcher = mock.patch.object(p4m, "settings", return_value={"P4M_DOMAIN": D, "OBS_ROUTING": routing})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_stack_down_means_no_route_host_or_env(self):
        with mock.patch.object(p4m, "settings", return_value={"P4M_DOMAIN": D}):
            p4m.write_proxy()
            self.assertNotIn("grafana", (p4m.PROXY_DIR / "Caddyfile").read_text())
            self.assertNotIn(f"grafana.{D}", p4m.all_hostnames())
            for env in p4m.url_env().values():
                self.assertNotIn("OTEL_EXPORTER_OTLP_ENDPOINT", env)

    def test_subdomain_mode_routes_and_aliases_grafana(self):
        self.enable("subdomain")
        p4m.write_proxy()
        self.assertIn(f"grafana.{D} {{", (p4m.PROXY_DIR / "Caddyfile").read_text())
        self.assertIn(f"grafana.{D}", p4m.all_hostnames())
        self.assertIn(f"- grafana.{D}", (p4m.PROXY_DIR / "docker-compose.yml").read_text())

    def test_path_mode_routes_the_bare_domain(self):
        self.enable("path")
        p4m.write_proxy()
        self.assertIn("handle /grafana*", (p4m.PROXY_DIR / "Caddyfile").read_text())
        self.assertIn(D, p4m.all_hostnames())
        self.assertNotIn(f"grafana.{D}", p4m.all_hostnames())

    def test_services_get_the_endpoint_while_up(self):
        self.enable("subdomain")
        env = p4m.url_env()
        for svc in obs.OTEL_SERVICES:
            self.assertEqual(env[svc]["OTEL_EXPORTER_OTLP_ENDPOINT"], "http://p4m-obs:4318", svc)
        self.assertNotIn("OTEL_EXPORTER_OTLP_ENDPOINT", env["prometheus"])

    def test_bad_routing_is_a_clean_error(self):
        self.enable("nope")
        with self.assertRaises(p4m.P4MError):
            p4m.write_proxy()


class OtelServicesTest(unittest.TestCase):
    def test_every_otel_service_is_a_real_url_env_key(self):
        with mock.patch.object(p4m, "domain", return_value="p4m.test"):
            keys = set(p4m.base_url_env())
        self.assertEqual(set(obs.OTEL_SERVICES) - keys, set())


if __name__ == "__main__":
    unittest.main()
