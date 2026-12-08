from datetime import UTC, datetime

from airflow_balancer import BalancerConfiguration, Host
from airflow_balancer.observations import create_host_observation_dag

observer = create_host_observation_dag(
    BalancerConfiguration(hosts=[Host(name="first"), Host(name="second")]),
    dag_id="observer",
    start_date=datetime(2024, 1, 1, tzinfo=UTC),
    schedule=None,
    use_local=False,
    supervisor_instances={"first": {"primary": "reports", "secondary": "reports", "restricted": "private_collector"}},
)
private = create_host_observation_dag(
    BalancerConfiguration(hosts=[Host(name="private-worker")]),
    dag_id="private_collector",
    start_date=datetime(2024, 1, 1, tzinfo=UTC),
    schedule=None,
)
