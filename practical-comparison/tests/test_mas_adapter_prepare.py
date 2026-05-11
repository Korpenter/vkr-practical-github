import json
import tempfile
import unittest
from pathlib import Path

from mas_adapter.run_mas import (
    HttpResult,
    ServiceEndpoint,
    build_service_observation,
    collect_observation_frame,
    parse_prometheus_text,
    write_artifacts,
)


class MasAdapterPreparationTests(unittest.TestCase):
    def test_parse_prometheus_text_groups_labeled_values(self):
        metrics = parse_prometheus_text(
            """
            # HELP gateway_requests_total Total requests
            gateway_requests_total{status="200"} 7
            gateway_requests_total{status="502"} 2
            gateway_cpu_spike_active 1
            bad_line_without_value
            """
        )

        self.assertEqual(metrics["gateway_requests_total"], [7.0, 2.0])
        self.assertEqual(metrics["gateway_cpu_spike_active"], [1.0])
        self.assertNotIn("bad_line_without_value", metrics)

    def test_build_observation_maps_gateway_cpu_signal(self):
        endpoint = ServiceEndpoint(
            name="api-gateway",
            base_url="http://example.test",
            container="api-gateway",
        )

        observation = build_service_observation(
            endpoint,
            HttpResult(True, 200, json.dumps({"status": "ok"})),
            "\n".join(
                [
                    "gateway_cpu_spike_active 1",
                    "gateway_upstream_timeout_seconds 30",
                    "gateway_upstream_duration_seconds_count 2",
                    "gateway_upstream_duration_seconds_sum 6",
                ]
            ),
            HttpResult(
                True,
                200,
                json.dumps(
                    {
                        "service": "api-gateway",
                        "active_faults": ["cpu_spike", "timeout_mask(30)"],
                    }
                ),
            ),
        )

        self.assertEqual(observation["service"], "api-gateway")
        self.assertEqual(observation["status"], "healthy")
        self.assertEqual(observation["cpu_usage"], 95.0)
        self.assertEqual(observation["signals"]["gateway_cpu_spike_active"], 1.0)
        self.assertEqual(observation["signals"]["gateway_upstream_timeout_seconds"], 30.0)
        self.assertEqual(observation["signals"]["gateway_upstream_latency_ms"], 3000.0)
        self.assertEqual(observation["faults"]["active_faults"], ["cpu_spike", "timeout_mask(30)"])

    def test_collect_observation_frame_uses_injected_fetch(self):
        endpoint = ServiceEndpoint(
            name="payment-service",
            base_url="http://payment.test",
            container="payment-service",
            dependencies=("db-primary",),
        )

        def fake_fetch(url: str, timeout: float):
            self.assertEqual(timeout, 1.5)
            if url.endswith("/health"):
                return HttpResult(True, 503, json.dumps({"status": "degraded", "db": False}))
            return HttpResult(True, 200, "payment_memory_leak_mb 64\n")

        frame = collect_observation_frame(
            services=(endpoint,),
            timeout=1.5,
            fetch=fake_fetch,
            collected_at="2026-05-10T00:00:00+00:00",
        )

        self.assertEqual(frame["schema_version"], "mas-observation-frame/v1")
        self.assertEqual(frame["services"][0]["status"], "degraded")
        self.assertEqual(frame["services"][0]["memory_usage"], 84.0)
        self.assertEqual(frame["services"][0]["dependencies"], ["db-primary"])

    def test_write_artifacts_creates_contract_files(self):
        frame = {
            "schema_version": "mas-observation-frame/v1",
            "collected_at": "2026-05-10T00:00:00+00:00",
            "source": "test",
            "services": [{"service": "api-gateway"}],
        }

        with tempfile.TemporaryDirectory() as temp_dir:
            paths = write_artifacts(frame, Path(temp_dir))

            for path in paths.values():
                self.assertTrue(Path(path).exists())

            latest = json.loads(Path(paths["latest_observation"]).read_text(encoding="utf-8"))
            timeline = json.loads(Path(paths["latest_timeline"]).read_text(encoding="utf-8"))

        self.assertEqual(latest["schema_version"], "mas-observation-frame/v1")
        self.assertEqual(timeline["events"][0]["type"], "telemetry_collected")


if __name__ == "__main__":
    unittest.main()
