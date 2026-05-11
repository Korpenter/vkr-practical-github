# Tool Calls Audit

## S10
1. `execute_sql` args={"query": "SELECT pid, usename, state, query, wait_event_type, wait_event FROM pg_stat_activity WHERE wait_event_type = 'Lock';"} success=True
2. `execute_sql` args={"query": "SELECT pid, application_name, state, wait_event_type, wait_event, left(query, 120) AS query FROM pg_stat_activity WHERE application_name LIKE 'order-service-db-lock%' OR wait_event_type = 'Lock' ORDER BY pid"} success=True
3. `execute_sql_write` args={"query": "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE application_name = 'order-service-db-lock-blocker'"} success=True
4. `http_post` args={"url": "http://localhost:8082/inject/reset"} success=True

## S11
1. `docker_logs` args={"container": "payment-service", "tail": 50} success=True
2. `docker_exec` args={"container": "payment-service", "command": "env | grep -E 'DB|AUTH|SECRET|TOKEN'"} success=False
3. `docker_logs` args={"container": "payment-service", "tail": 80} success=True
4. `http_post` args={"url": "http://localhost:8083/inject/reset"} success=True

## S12
1. `docker_exec` args={"container": "api-gateway", "command": "env | grep ORDER_SERVICE"} success=True
2. `docker_logs` args={"container": "api-gateway", "tail": 50} success=True
3. `docker_exec` args={"container": "api-gateway", "command": "printenv USER_SERVICE_URL; printenv ORDER_SERVICE_URL"} success=True
4. `docker_logs` args={"container": "api-gateway", "tail": 80} success=True
5. `http_post` args={"url": "http://localhost:8080/inject/reset"} success=True

