from datetime import UTC, datetime, timedelta
from pathlib import Path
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
    config = load_config("config", "jobs", basepath=str(Path(__file__).with_name("integration")))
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
    with patch("airflow_balancer.placement.select_observed_host", return_value="a.local") as select:
        selector = dag.get_task("place")
        assert selector.python_callable(**selector.op_kwargs) == "a.local"
        select.assert_called_once_with("observer", {"first": "a.local", "second": "b.local"}, 600)
    task.render_template_fields({"ti": type("TI", (), {"xcom_pull": lambda self, task_ids: "a.local"})()})
    assert task.remote_host == "a.local"


def test_host_failover(tmp_path):
    import os
    import subprocess
    import sys

    pytest.importorskip("airflow")
    dags = tmp_path / "dags"
    dags.mkdir()
    # Airflow reads its database settings at import time.
    env = {key: value for key, value in os.environ.items() if not key.startswith("AIRFLOW_")}
    env.update(
        AIRFLOW_HOME=str(tmp_path),
        AIRFLOW__DATABASE__SQL_ALCHEMY_CONN=f"sqlite:///{tmp_path}/airflow.db",
        AIRFLOW__CORE__DAGS_FOLDER=str(dags),
        AIRFLOW__CORE__LOAD_EXAMPLES="False",
        AIRFLOW_CONN_WORKERS="ssh://test@unused.invalid",
    )
    result = subprocess.run(
        [sys.executable, "-m", "airflow_balancer.tests.integration.host_failover"],
        check=False,
        env=env,
        cwd=Path(__file__).resolve().parents[2],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        timeout=180,
    )
    assert result.returncode == 0, result.stdout
    assert "No eligible host in observer: first: unreachable, second: unreachable" in result.stdout
