from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, cast
from unittest.mock import MagicMock, Mock

import pytest
from airflow_config import load_config
from airflow_pydantic import Variable as VariableReference
from airflow_pydantic.migration import _airflow_3

from airflow_balancer import BalancerConfiguration, Host
from airflow_balancer.observations import HostSnapshot, HostUsage, _parse_usage, create_host_observation_dag, read_host_snapshot

if TYPE_CHECKING:
    from airflow.providers.standard.operators.python import PythonOperator

_now = datetime(2026, 1, 1, tzinfo=UTC)
_probe_output = b"load_1m=0.42\nmemory_available_kib=128\nroot_disk_available_kib=2048\n"


@pytest.fixture
def stores(monkeypatch):
    pytest.importorskip("airflow")
    if _airflow_3():
        from airflow.sdk import Variable
    else:
        from airflow.models import Variable

    values = {}
    monkeypatch.setattr(Variable, "get", lambda key, **kwargs: values.get(key))

    def set_variable(key, value, **kwargs):
        assert kwargs == {"serialize_json": True}
        values[key] = value

    monkeypatch.setattr(Variable, "set", set_variable)
    return values


def test_collect_hosts_independently_and_keep_last_success(stores, monkeypatch):
    stores["observer_password"] = {"password": "test-secret"}
    password = VariableReference(key="observer_password", deserialize_json=True)
    balancer = BalancerConfiguration(hosts=[Host(name="worker-a", password=password), Host(name="worker-b")])

    healthy_hook = MagicMock()
    healthy_hook.exec_ssh_client_command.return_value = 0, _probe_output, b""
    broken_hook = MagicMock()
    broken_hook.get_conn.side_effect = TimeoutError("test-secret")
    hooks = {"worker-a": healthy_hook, "worker-b": broken_hook}

    def hook(host, *, use_local):
        assert not use_local
        if host.name == "worker-a":
            assert host.password == "test-secret"
        return hooks[host.name]

    create_hook = Mock(side_effect=hook)
    monkeypatch.setattr(Host, "hook", lambda host, **kwargs: create_hook(host, **kwargs))
    dag = create_host_observation_dag(balancer, dag_id="observer", start_date=_now, schedule="*/5 * * * *", max_active_tasks=2, use_local=False)

    create_hook.assert_not_called()
    assert dag.max_active_tasks == 2
    assert dag.max_active_runs == 1
    assert not dag.catchup
    assert len(dag.tasks) == 2
    tasks = [cast("PythonOperator", task) for task in dag.tasks]
    assert all(not task.upstream_task_ids and not task.do_xcom_push and task.execution_timeout == timedelta(seconds=60) for task in tasks)
    assert read_host_snapshot(dag.dag_id, "worker-a") is None
    for task in reversed(tasks):
        task.python_callable()

    healthy = read_host_snapshot(dag.dag_id, "worker-a")
    assert healthy is not None and healthy.reachable
    assert healthy.errors == []
    assert healthy.last_success is not None and healthy.last_success.load_1m == 0.42
    assert healthy.last_success.memory_available_kib == 128
    assert healthy.last_success.root_disk_available_kib == 2048
    assert healthy.freshness(timedelta(minutes=5)) == "fresh"
    assert healthy.freshness(timedelta(minutes=5), now=healthy.last_success.observed_at + timedelta(minutes=5)) == "stale"
    healthy_hook.exec_ssh_client_command.assert_called_once()
    assert healthy_hook.exec_ssh_client_command.call_args.kwargs["timeout"] == 10
    healthy_hook.get_conn.return_value.__exit__.assert_called_once()

    broken = read_host_snapshot(dag.dag_id, "worker-b")
    assert broken is not None and not broken.reachable
    assert broken.errors == ["SSH connection failed (TimeoutError)"]
    assert broken.last_success is None
    assert broken.freshness(timedelta(minutes=5)) == "unknown"
    assert read_host_snapshot("other-observer", "worker-a") is None

    healthy_hook.exec_ssh_client_command.side_effect = TimeoutError("test-secret")
    cast("PythonOperator", dag.tasks[0]).python_callable()
    later = read_host_snapshot(dag.dag_id, "worker-a")
    assert later is not None and later.reachable
    assert later.errors == ["SSH command failed (TimeoutError)"]
    assert later.last_success == healthy.last_success
    assert later.attempted_at >= healthy.attempted_at
    assert all("test-secret" not in str(value) for key, value in stores.items() if key != "observer_password")


@pytest.mark.parametrize(
    ("exit_status", "output", "errors", "has_measurement"),
    [
        (
            0,
            b"load_1m=nan\nmemory_available_kib=128\nroot_disk_available_kib=-1\n",
            ["load_1m unavailable", "root_disk_available_kib unavailable"],
            True,
        ),
        (0, b"malformed", ["load_1m unavailable", "memory_available_kib unavailable", "root_disk_available_kib unavailable"], False),
        (2, b"", ["Unsupported operating system"], False),
    ],
)
def test_collect_partial_or_unsupported_host(stores, monkeypatch, exit_status, output, errors, has_measurement):
    hook = MagicMock()
    hook.exec_ssh_client_command.return_value = exit_status, output, b""
    monkeypatch.setattr(Host, "hook", Mock(return_value=hook))
    balancer = BalancerConfiguration(hosts=[Host(name="worker")])
    dag = create_host_observation_dag(balancer, dag_id="observer", start_date=_now, schedule=None)
    cast("PythonOperator", dag.tasks[0]).python_callable()
    snapshot = read_host_snapshot(dag.dag_id, "worker")
    assert snapshot is not None and snapshot.reachable
    assert snapshot.errors == errors
    if has_measurement:
        assert snapshot.last_success is not None
        assert snapshot.last_success == HostUsage(observed_at=snapshot.last_success.observed_at, memory_available_kib=128)
    else:
        assert snapshot.last_success is None
    assert HostSnapshot.model_validate(next(iter(stores.values()))).schema_version == 1


def test_build_collector_from_airflow_config():
    pytest.importorskip("airflow")
    config = load_config("config", "config")
    assert config.extensions is not None
    balancer = config.extensions["balancer"]
    assert isinstance(balancer, BalancerConfiguration)
    dag = create_host_observation_dag(balancer, dag_id="observer", start_date=_now, schedule=None)
    assert len(dag.task_ids) == 4
    assert set(dag.params["balancer_pools"]["host1"]) == {"host1", "named-port", "host1-8000"}
    assert dag.params["balancer_ssh_hosts"]["host1"] == "host1.local"


@pytest.mark.parametrize(
    "instances",
    [
        {"other": {"primary": "workload"}},
        {"a": {"primary": "workload"}, "b": {"primary": "workload"}},
        {"a": {"primary": ""}},
    ],
)
def test_invalid_supervisor_instances(instances):
    pytest.importorskip("airflow")
    inventory = BalancerConfiguration(hosts=[Host(name="a"), Host(name="b")])
    with pytest.raises(ValueError, match="Supervisor"):
        create_host_observation_dag(inventory, dag_id="observer", start_date=_now, schedule=None, supervisor_instances=instances)


def test_extended_host_measurements():
    output = (
        _probe_output + b"load_5m=0.30\nload_15m=0.27\nmemory_total_kib=256\n"
        b"physical_cores=4\nlogical_cpus=8\nprocesses=63\n"
        b"disk=100 78 20 80% /\ndisk=200 40 160 20% /mnt/shared data\ndisk=broken\n"
    )
    usage, errors = _parse_usage(output, _now)
    assert errors == ["Invalid filesystem measurement"]
    assert usage is not None
    assert (usage.load_1m, usage.load_5m, usage.load_15m) == (0.42, 0.30, 0.27)
    assert (usage.memory_available_kib, usage.memory_total_kib) == (128, 256)
    assert (usage.physical_cores, usage.logical_cpus, usage.processes) == (4, 8, 63)
    assert [(disk.mount, disk.total_kib, disk.used_kib, disk.available_kib, disk.percent_used) for disk in usage.filesystems] == [
        ("/", 100, 78, 20, 80),
        ("/mnt/shared data", 200, 40, 160, 20),
    ]
