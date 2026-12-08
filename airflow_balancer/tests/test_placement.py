from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from airflow_config import load_config
from airflow_pydantic.migration import _airflow_3

from airflow_balancer.observations import HostSnapshot, HostUsage
from airflow_balancer.placement import select_observed_host


def test_select_fresh_host():
    now = datetime.now(UTC)
    candidates = {"first": "a.local", "second": "b.local"}
    healthy = HostSnapshot(host_name="first", reachable=True, attempted_at=now, errors=[], last_success=HostUsage(observed_at=now, load_1m=0))
    with patch("airflow_balancer.placement.read_host_snapshot", return_value=healthy):
        assert select_observed_host("observer", candidates) == "a.local"
    for bad in (None, healthy.model_copy(update={"reachable": False}), healthy.model_copy(update={"attempted_at": now + timedelta(minutes=1)})):
        with patch("airflow_balancer.placement.read_host_snapshot", side_effect=[bad, healthy]):
            assert select_observed_host("observer", candidates) == "b.local"
    old = now - timedelta(hours=1)
    stale = healthy.model_copy(update={"attempted_at": old, "last_success": HostUsage(observed_at=old)})
    with (
        patch("airflow_balancer.placement.read_host_snapshot", side_effect=[stale, None]),
        pytest.raises(RuntimeError, match="first: stale, second: never observed"),
    ):
        select_observed_host("observer", candidates)


def test_generated_placement(tmp_path):
    import ast
    from runpy import run_path

    pytest.importorskip("airflow")
    folder = tmp_path / "config"
    folder.mkdir()
    (folder / "jobs.yaml").write_text("""# @package _global_
_target_: airflow_config.Configuration
dags:
  reports:
    schedule: null
    tasks:
      place:
        _target_: airflow_balancer.placement.host_selection_task
        collector: observer
        hosts: {worker: worker.local}
      report:
        _target_: airflow_config.SSHTask
        dependencies: [place]
        ssh_conn_id: workers
        remote_host: "{{ ti.xcom_pull(task_ids='place') }}"
        command: hostname
""")
    config = load_config("config", "jobs", basepath=str(tmp_path / "generate.py"))
    config.generate(tmp_path, airflow_major_version=3 if _airflow_3() else 2)
    source = (tmp_path / "reports.py").read_text()
    assert all(
        not node.module.startswith(("airflow_balancer", "airflow_config", "airflow_pydantic"))
        for node in ast.parse(source).body
        if isinstance(node, ast.ImportFrom)
    )
    dag = run_path(str(tmp_path / "reports.py"))["dag"]
    task = dag.get_task("report")
    assert task.upstream_task_ids == {"place"}
    with patch("airflow_balancer.placement.select_observed_host", return_value="worker.local") as select:
        selector = dag.get_task("place")
        assert selector.python_callable(**selector.op_kwargs) == "worker.local"
        select.assert_called_once_with("observer", {"worker": "worker.local"}, 600)
    task.render_template_fields({"ti": type("TI", (), {"xcom_pull": lambda self, task_ids: "worker.local"})()})
    assert task.remote_host == "worker.local"
