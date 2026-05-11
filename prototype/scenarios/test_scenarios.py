"""
Набор тестовых сценариев для демонстрации работы
многоагентной системы обработки инцидентов.
"""

# Сценарий 1: Каскадный отказ базы данных
CASCADE_DB_FAILURE = {
    "name": "Каскадный отказ базы данных",
    "description": (
        "Отказ primary-базы данных вызывает каскадный сбой во всех "
        "зависимых сервисах: payment, inventory, user, product."
    ),
    "target_service": "database-primary",
    "failure_type": "crash",
}

# Сценарий 2: Утечка памяти в сервисе платежей
MEMORY_LEAK_PAYMENT = {
    "name": "Утечка памяти в платёжном сервисе",
    "description": (
        "Постепенная утечка памяти в payment-service приводит к "
        "деградации производительности и увеличению ошибок."
    ),
    "target_service": "payment-service",
    "failure_type": "memory_leak",
}

# Сценарий 3: Сетевая изоляция (network partition)
NETWORK_PARTITION = {
    "name": "Сетевая изоляция cache-redis",
    "description": (
        "Сетевой сбой изолирует Redis-кеш от остальной системы. "
        "Сервисы, зависящие от кеша, теряют возможность кеширования."
    ),
    "target_service": "cache-redis",
    "failure_type": "network_partition",
}

# Сценарий 4: Всплеск нагрузки на CPU
CPU_SPIKE_API = {
    "name": "Всплеск CPU на API Gateway",
    "description": (
        "Аномальный рост нагрузки на API Gateway при DDoS-подобном "
        "трафике. Задержки распространяются на все downstream-сервисы."
    ),
    "target_service": "api-gateway",
    "failure_type": "cpu_spike",
}

# Сценарий 5: Отказ поискового движка
SEARCH_ENGINE_FAILURE = {
    "name": "Отказ Elasticsearch",
    "description": (
        "Полный отказ search-elastic. Сервис product-service "
        "теряет возможность полнотекстового поиска."
    ),
    "target_service": "search-elastic",
    "failure_type": "crash",
}

# Полный набор сценариев
ALL_SCENARIOS = [
    CASCADE_DB_FAILURE,
    MEMORY_LEAK_PAYMENT,
    NETWORK_PARTITION,
    CPU_SPIKE_API,
    SEARCH_ENGINE_FAILURE,
]
