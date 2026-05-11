"""
Synthetic benchmark scenario catalog.

The catalog is intentionally small and deterministic: S1-S9 cover the
synthetic subset that can be executed entirely in memory against
environment.service_graph.ServiceGraph.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class SyntheticScenario:
    """Configuration for one synthetic benchmark scenario."""

    scenario_id: str
    name: str
    category: str
    target_service: str
    failure_type: str
    severity: float = 1.0
    ground_truth_label: str = ""
    ground_truth_aliases: list[str] = field(default_factory=list)
    multi_inject: list[dict[str, Any]] | None = None
    expected_impacted: list[str] = field(default_factory=list)
    max_ticks: int = 20

    @property
    def all_ground_truth_aliases(self) -> list[str]:
        aliases = [self.ground_truth_label, *self.ground_truth_aliases]
        return [alias for alias in aliases if alias]


SYNTHETIC_SCENARIOS: dict[str, SyntheticScenario] = {
    "S1": SyntheticScenario(
        scenario_id="S1",
        name="Каскадный отказ БД",
        category="A",
        target_service="database-primary",
        failure_type="crash",
        severity=1.0,
        ground_truth_label="database-primary.crash",
        ground_truth_aliases=[
            "database-primary",
            "db-primary",
            "db_primary.crash",
            "database-primary.failure",
        ],
        expected_impacted=[
            "database-primary",
            "payment-service",
            "inventory-service",
            "user-service",
            "product-service",
            "order-service",
            "api-gateway",
        ],
    ),
    "S2": SyntheticScenario(
        scenario_id="S2",
        name="Деградация primary-БД",
        category="A",
        target_service="database-primary",
        failure_type="resource_degradation",
        severity=0.7,
        ground_truth_label="database-primary.degradation",
        ground_truth_aliases=[
            "database-primary",
            "db-primary.degradation",
            "db_primary.degradation",
        ],
        expected_impacted=[
            "database-primary",
            "payment-service",
            "inventory-service",
            "user-service",
            "product-service",
            "order-service",
            "api-gateway",
        ],
    ),
    "S3": SyntheticScenario(
        scenario_id="S3",
        name="Деградация payment-service",
        category="A",
        target_service="payment-service",
        failure_type="resource_degradation",
        severity=0.5,
        ground_truth_label="payment-service.degradation",
        ground_truth_aliases=["payment-service", "payment.degradation"],
        expected_impacted=["payment-service", "order-service", "api-gateway"],
    ),
    "S4": SyntheticScenario(
        scenario_id="S4",
        name="CPU spike с ложным следом",
        category="B",
        target_service="user-service",
        failure_type="multi",
        severity=1.0,
        ground_truth_label="user-service.cpu_spike",
        ground_truth_aliases=["user-service", "user.cpu_spike"],
        multi_inject=[
            {"target_service": "user-service", "failure_type": "cpu_spike", "severity": 1.0},
            {"target_service": "notification-service", "failure_type": "resource_degradation", "severity": 0.4},
        ],
        expected_impacted=["user-service", "api-gateway"],
    ),
    "S5": SyntheticScenario(
        scenario_id="S5",
        name="Утечка памяти в payment-service",
        category="D",
        target_service="payment-service",
        failure_type="memory_leak",
        severity=1.0,
        ground_truth_label="payment-service.memory_leak",
        ground_truth_aliases=["payment-service", "payment.memory_leak"],
        expected_impacted=["payment-service", "order-service", "api-gateway"],
    ),
    "S6": SyntheticScenario(
        scenario_id="S6",
        name="Составной отказ: два независимых сервиса",
        category="C",
        target_service="payment-service",
        failure_type="multi",
        severity=0.7,
        ground_truth_label="payment-service.compound",
        ground_truth_aliases=[
            "payment-service",
            "payment-service.memory_leak",
            "payment-service.degradation",
            "payment.compound",
            "database-primary",
            "database-primary.degradation",
        ],
        multi_inject=[
            {
                "target_service": "payment-service",
                "failure_type": "memory_leak",
                "severity": 1.0,
            },
            {
                "target_service": "database-primary",
                "failure_type": "resource_degradation",
                "severity": 0.5,
            },
        ],
        expected_impacted=[
            "payment-service",
            "database-primary",
            "order-service",
            "api-gateway",
            "inventory-service",
            "user-service",
            "product-service",
        ],
    ),
    "S7": SyntheticScenario(
        scenario_id="S7",
        name="CPU spike в api-gateway",
        category="Ctrl",
        target_service="api-gateway",
        failure_type="cpu_spike",
        severity=1.0,
        ground_truth_label="api-gateway.cpu_spike",
        ground_truth_aliases=["api-gateway", "gateway.cpu_spike"],
        expected_impacted=["api-gateway"],
    ),
    "S8": SyntheticScenario(
        scenario_id="S8",
        name="Сильная деградация primary-БД",
        category="A",
        target_service="database-primary",
        failure_type="resource_degradation",
        severity=0.9,
        ground_truth_label="database-primary.degradation",
        ground_truth_aliases=[
            "database-primary",
            "db-primary.degradation",
            "db_primary.degradation",
        ],
        expected_impacted=[
            "database-primary",
            "payment-service",
            "inventory-service",
            "user-service",
            "product-service",
            "order-service",
            "api-gateway",
        ],
    ),
    "S9": SyntheticScenario(
        scenario_id="S9",
        name="Деградация order-service",
        category="A",
        target_service="order-service",
        failure_type="resource_degradation",
        severity=0.8,
        ground_truth_label="order-service.degradation",
        ground_truth_aliases=["order-service", "order.degradation"],
        expected_impacted=["order-service", "api-gateway"],
    ),
}


def get_synthetic_scenario(scenario_id: str) -> SyntheticScenario:
    """Return a scenario by ID or raise a helpful error."""
    try:
        return SYNTHETIC_SCENARIOS[scenario_id]
    except KeyError as exc:
        available = ", ".join(SYNTHETIC_SCENARIOS)
        raise ValueError(f"Unknown synthetic scenario {scenario_id!r}. Available: {available}") from exc


def list_synthetic_scenarios() -> list[str]:
    """Return scenario IDs in canonical order."""
    return list(SYNTHETIC_SCENARIOS.keys())
