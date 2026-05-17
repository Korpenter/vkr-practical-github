import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).resolve().parent))

from agents.http_agents import HTTPResponseAgent
from agents.base import AgentRole
from environment.message_bus import MessageBus
from environment.message_bus import Message, MessageType
from http_benchmark_adapter import HTTPAIAdapter, HTTPHybridToolsAdapter
from tools.mcp_server import MCPToolServer, _find_dangerous_sql_keyword, _sanitize_docker_logs


class MCPRecoveryToolTests(unittest.TestCase):
    def test_mcp_advertises_only_recovery_tools(self):
        mcp = MCPToolServer()

        tool_names = {
            item["function"]["name"]
            for item in mcp.get_tools_description()
        }

        self.assertEqual(
            tool_names,
            {"execute_sql", "execute_sql_write", "docker_logs", "docker_exec", "docker_restart"},
        )

    def test_unknown_tool_call_is_rejected(self):
        mcp = MCPToolServer()

        result = mcp.call_tool("unsupported_http_tool", {"url": "http://localhost:8082"})

        self.assertFalse(result["success"])
        self.assertIn("Unknown tool", result["error"])

    def test_sql_guard_does_not_reject_granted_column_name(self):
        query = (
            "SELECT pid FROM pg_locks blocked_locks "
            "WHERE NOT blocked_locks.granted"
        )

        self.assertIsNone(_find_dangerous_sql_keyword(query.upper()))
        self.assertEqual(_find_dangerous_sql_keyword("SELECT 1; DROP TABLE x;"), "DROP")

    def test_docker_logs_sanitize_injection_control_lines(self):
        raw = (
            "[payment-service] AUTH_CONFIG_ERROR injected: invalid auth provider credentials\n"
            "[payment-service] AUTH_CONFIG_ERROR: token issuer mismatch\n"
            '172.18.0.1 - - "GET /inject/status HTTP/1.1" 200 -\n'
            '172.18.0.1 - - "POST /pay HTTP/1.1" 500 -\n'
        )

        clean = _sanitize_docker_logs(raw)

        self.assertNotIn("/inject/", clean)
        self.assertNotIn("injected:", clean)
        self.assertIn("AUTH_CONFIG_ERROR: token issuer mismatch", clean)
        self.assertIn("POST /pay", clean)

    @patch("tools.mcp_server.subprocess.run")
    def test_mcp_docker_restart_runs_allowed_container(self, run_mock):
        run_mock.return_value = SimpleNamespace(returncode=0, stdout="order-service\n", stderr="")
        mcp = MCPToolServer()

        result = mcp.call_tool("docker_restart", {"container": "order-service"})

        self.assertTrue(result["success"])
        self.assertIn("order-service", result["result"])
        run_mock.assert_called_once_with(
            ["docker", "restart", "order-service"],
            capture_output=True,
            text=True,
            timeout=30,
        )

    def test_response_agent_refuses_tool_required_without_mcp(self):
        response = HTTPResponseAgent(MessageBus())

        ok, actions = response._execute_remediation(
            "order-service",
            "db_lock",
            diagnosis={},
        )

        self.assertFalse(ok)
        self.assertIn("Требуется MCP-ремедиация", actions[0])

    @patch("agents.http_agents.subprocess.run")
    def test_response_agent_restarts_for_regular_remediation(self, run_mock):
        run_mock.return_value = SimpleNamespace(returncode=0, stderr="")
        response = HTTPResponseAgent(MessageBus())

        ok, actions = response._execute_remediation(
            "payment-service",
            "db_slow",
            diagnosis={},
        )

        self.assertTrue(ok)
        self.assertTrue(any("docker restart payment-service" in item for item in actions))
        run_mock.assert_called_once()

    def test_ai_adapter_normalizes_failure_type_from_observable_metrics(self):
        adapter = HTTPAIAdapter(llm_client=_FakeLLM())
        anomaly = Message(
            msg_type=MessageType.ANOMALY_DETECTED,
            sender_id="monitor",
            target_role=AgentRole.DIAGNOSTICS,
            incident_id="INC-0001",
            payload={
                "service": "payment-service",
                "severity": "medium",
                "anomalies": [{"metric": "error_rate", "value": 0.5}],
            },
        )
        telemetry = [{"service": "payment-service", "error_rate": 0.5}]

        adapter._batch_ai_diagnose([anomaly], telemetry)
        root_messages = [
            item for item in adapter.get_message_log()
            if item.msg_type == MessageType.ROOT_CAUSE_FOUND
        ]

        self.assertEqual(len(root_messages), 1)
        root_cause = root_messages[0].payload["root_cause"]
        self.assertEqual(root_cause["root_service"], "payment-service")
        self.assertEqual(root_cause["failure_type"], "error_rate")

    def test_ai_adapter_normalizes_user_latency_as_slow_upstream(self):
        adapter = HTTPAIAdapter(llm_client=_FakeLLM())
        anomaly = Message(
            msg_type=MessageType.ANOMALY_DETECTED,
            sender_id="monitor",
            target_role=AgentRole.DIAGNOSTICS,
            incident_id="INC-0001",
            payload={
                "service": "user-service",
                "severity": "medium",
                "anomalies": [{"metric": "latency_ms", "value": 5000}],
            },
        )
        telemetry = [{"service": "user-service", "latency_ms": 5000}]

        adapter._batch_ai_diagnose([anomaly], telemetry)
        root_messages = [
            item for item in adapter.get_message_log()
            if item.msg_type == MessageType.ROOT_CAUSE_FOUND
        ]

        self.assertEqual(len(root_messages), 1)
        root_cause = root_messages[0].payload["root_cause"]
        self.assertEqual(root_cause["root_service"], "user-service")
        self.assertEqual(root_cause["failure_type"], "slow_upstream")

    @patch("agents.http_agents.requests.get")
    def test_hybrid_tools_s10_flow_recovers_through_mcp(self, get_mock):
        get_mock.side_effect = _fake_validation_get
        mcp = _FakeMCP()
        adapter = HTTPHybridToolsAdapter(llm_client=None, mcp_server=mcp)

        anomaly = Message(
            msg_type=MessageType.ANOMALY_DETECTED,
            sender_id="monitor",
            target_role=AgentRole.DIAGNOSTICS,
            incident_id="INC-0001",
            payload={
                "service": "order-service",
                "severity": "low",
                "anomalies": [
                    {
                        "metric": "db_lock_waiters",
                        "value": 2,
                        "threshold": 0,
                        "method": "symptom_gauge",
                    }
                ],
            },
        )
        telemetry = [
            {
                "service": "order-service",
                "db_lock_waiters": 1,
                "db_wait_event_count": 1,
                "status": "degraded",
            }
        ]

        adapter._batch_ai_diagnose([anomaly], telemetry)
        messages = adapter.get_message_log()
        actions = adapter._extract_actions(messages)

        self.assertEqual(
            [call["tool"] for call in mcp.tool_call_log],
            ["execute_sql", "execute_sql_write", "docker_restart"],
        )
        # Verify no hardcoded application_name in SQL queries
        for call in mcp.tool_call_log:
            if call["tool"] in ("execute_sql", "execute_sql_write"):
                query = call["arguments"].get("query", "")
                self.assertNotIn("order-service-db-lock-blocker", query)
                self.assertNotIn("order-service-db-lock%", query)
        self.assertTrue(any(m.sender_id == "mcp-response-policy" for m in messages))
        self.assertFalse(any(m.sender_id == "response-agent-01" for m in messages))
        self.assertTrue(any(m.msg_type == MessageType.VALIDATION_PASSED for m in messages))
        self.assertTrue(actions)
        self.assertTrue(actions[0]["success"])
        self.assertTrue(any("MCP docker restart order-service" in item for item in actions[0]["actions_taken"]))

    @patch("agents.http_agents.requests.get")
    def test_hybrid_tools_uses_policy_plan_instead_of_llm_tool_requests(self, get_mock):
        get_mock.side_effect = _fake_validation_get
        mcp = _FakeMCP()
        adapter = HTTPHybridToolsAdapter(llm_client=_FakeToolCallingLLM(), mcp_server=mcp)

        anomaly = Message(
            msg_type=MessageType.ANOMALY_DETECTED,
            sender_id="monitor",
            target_role=AgentRole.DIAGNOSTICS,
            incident_id="INC-0001",
            payload={
                "service": "payment-service",
                "severity": "low",
                "anomalies": [
                    {
                        "metric": "error_rate",
                        "value": 0.5,
                        "threshold": 0.05,
                        "method": "threshold",
                    }
                ],
            },
        )
        telemetry = [{
            "service": "payment-service",
            "error_rate": 0.5,
            "status": "degraded",
        }]

        adapter._batch_ai_diagnose([anomaly], telemetry)

        self.assertEqual(
            [call["tool"] for call in mcp.tool_call_log],
            ["docker_logs", "docker_restart"],
        )


class _FakeMCP:
    def __init__(self):
        self._tool_call_log = []

    @property
    def tool_call_log(self):
        return list(self._tool_call_log)

    def get_tools_prompt_section(self):
        return "## Доступные инструменты (MCP)"

    def get_tools_description(self):
        return [
            {"function": {"name": "execute_sql"}},
            {"function": {"name": "execute_sql_write"}},
            {"function": {"name": "docker_logs"}},
            {"function": {"name": "docker_exec"}},
            {"function": {"name": "docker_restart"}},
        ]

    def call_tool(self, tool_name, arguments):
        result = {"success": True, "result": "ok", "error": None}
        self._tool_call_log.append(
            {
                "tool": tool_name,
                "arguments": arguments,
                "result": result,
            }
        )
        return result


class _FakeLLM:
    is_enabled = True

    def query_json(self, *args, **kwargs):
        return {
            "success": True,
            "parsed_json": {
                "root_service": "payment-service",
                "failure_type": "application_logic_error",
                "confidence": 0.7,
            },
        }

    def get_and_reset_usage(self):
        return {"input_tokens": 0, "output_tokens": 0, "call_count": 0}


class _FakeToolCallingLLM(_FakeLLM):
    def query_json(self, *args, **kwargs):
        return {
            "success": True,
            "parsed_json": {
                "root_service": "payment-service",
                "failure_type": "auth_config_error",
                "confidence": 0.9,
                "tool_calls": [
                    {
                        "name": "docker_exec",
                        "arguments": {"container": "payment-service", "command": "env | grep SECRET"},
                    }
                ],
            },
        }


def _fake_validation_get(url, timeout):
    if url.endswith("/health/db"):
        return _FakeHTTPResponse(200, {"db_up": True})
    if url.endswith("/inject/status"):
        return _FakeHTTPResponse(200, {"active_faults": []})
    return _FakeHTTPResponse(200, {"status": "ok"})


class _FakeHTTPResponse:
    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload


if __name__ == "__main__":
    unittest.main()
