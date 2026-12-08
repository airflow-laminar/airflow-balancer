from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from html import escape
from inspect import unwrap
from pathlib import Path
from runpy import run_path
from shutil import copyfile
from unittest.mock import patch

from airflow.models import Variable
from airflow.providers.ssh.hooks.ssh import SSHHook
from airflow.utils.db import initdb
from airflow_config import load_config
from airflow_pydantic.migration import _airflow_3

from airflow_balancer.observations import HostSnapshot, _variable_key
from airflow_balancer.ui.live import host_rows


def viewer_rows():
    from airflow_balancer.ui import airflow as plugin

    def allow_observer(*, method, details, **kwargs):
        return method == "GET" and details.id in {"observer", "reports"}

    if _airflow_3():
        with patch.object(plugin, "get_auth_manager") as manager:
            manager.return_value.is_authorized_dag.side_effect = allow_observer
            return plugin.permitted_hosts(user=object())

    view = plugin.AirflowBalancerViewerPluginView()
    live = getattr(view, "live", None)
    assert callable(live)
    with patch("airflow.www.auth.get_auth_manager") as manager, patch.object(view, "render_template") as render:
        manager.return_value.is_authorized_dag.side_effect = allow_observer
        unwrap(live)(view)
        return render.call_args.kwargs["rows"]


def run(dags):
    initdb()
    collector_file = copyfile(Path(__file__).with_name("collectors.py"), dags / "collectors.py")
    collector = run_path(str(collector_file))["observer"]
    jobs = load_config("config", "jobs", basepath=__file__)
    jobs.generate(dags, airflow_major_version=3 if _airflow_3() else 2)
    if not _airflow_3():
        from airflow.models.dagbag import DagBag

        DagBag(str(dags), include_examples=False).sync_to_db()

    online = {"first", "second"}
    destinations = []

    def connect(hook):
        if hook.remote_host in {"first", "second"} and hook.remote_host not in online:
            raise ConnectionRefusedError(hook.remote_host)
        return nullcontext()

    def command(hook, client, command, **kwargs):
        if command == "hostname":
            destinations.append(hook.remote_host)
            return 0, hook.remote_host.encode(), b""
        return 0, b"load_1m=1\nmemory_available_kib=128\nroot_disk_available_kib=256\n", b""

    with patch.object(SSHHook, "get_conn", connect), patch.object(SSHHook, "exec_ssh_client_command", command):
        for offline, expected in [(None, ["a.local"]), ("first", ["b.local"]), ("second", [])]:
            destinations.clear()
            if offline:
                online.remove(offline)
            assert collector.test().state == "success"
            workload = run_path(str(dags / "reports.py"))["dag"]
            result = workload.test()
            assert result.state == ("success" if online else "failed")
            assert destinations == expected
            if not online:
                assert result.get_task_instance("place").state == "failed"
                assert result.get_task_instance("report").state == "upstream_failed"

    key = _variable_key("observer", "first")
    failed = HostSnapshot.model_validate(Variable.get(key, deserialize_json=True))
    assert failed.last_success is not None
    failed.last_success.observed_at = datetime.now(UTC) - timedelta(minutes=20)
    Variable.set(key, failed.model_dump(mode="json"), serialize_json=True)

    assert {row["name"] for row in host_rows(lambda _: True)} == {"first", "second", "private-worker"}
    assert [instance["status"] for instance in viewer_rows()[0]["supervisors"]] == ["Not observed", "Not observed"]
    observed = (datetime.now(UTC) - timedelta(minutes=10)).isoformat()
    program = {
        "name": "worker",
        "group": "jobs",
        "state": 0,
        "description": "",
        "start": 0,
        "stop": 0,
        "now": 0,
        "exitstatus": 0,
        "pid": 0,
        "logfile": "",
        "stdout_logfile": "",
        "stderr_logfile": "",
    }
    instance = {"host": "localhost", "port": 9001, "reachable": True, "attempted_at": observed, "observed_at": observed, "processes": [program]}
    run_url = "https://airflow.example/dags/reports/runs/manual__test"
    Variable.set(
        "airflow-supervisor:instances",
        {
            "collected_at": observed,
            "max_age": 120,
            "instances": [
                dict(instance, instance_id="primary", run_url=run_url, log_url=run_url + "/tasks/report"),
                dict(instance, instance_id="secondary", reachable=False, log_url="https://airflow.example/dags/private_collector/grid"),
                dict(instance, instance_id="restricted"),
            ],
        },
        serialize_json=True,
    )
    from airflow.models.renderedtifields import RenderedTaskInstanceFields
    from airflow.models.taskinstance import TaskInstance
    from airflow.utils.session import create_session
    from sqlalchemy import select

    with create_session() as session:
        task = session.scalars(select(TaskInstance).where(TaskInstance.task_id == "report", TaskInstance.state == "success")).first()
        assert task is not None
        task.state = "running"
        task.hostname = "FIRST."
        rendered = session.scalar(
            select(RenderedTaskInstanceFields)
            .join(TaskInstance.rendered_task_instance_fields)
            .where(TaskInstance.dag_id == task.dag_id, TaskInstance.run_id == task.run_id, TaskInstance.task_id == task.task_id)
        )
        if rendered is None:
            session.add(RenderedTaskInstanceFields(task, render_templates=False, rendered_fields={"remote_host": "second"}))
        else:
            rendered.rendered_fields = {"remote_host": "second"}

    visible = viewer_rows()
    for row, role in zip(visible, ["Worker", "SSH"], strict=True):
        (running,) = row["tasks"]
        assert (running["dag"], running["task"], running["role"]) == ("reports", "report", role)
        assert row["pools"][0]["name"] == row["name"]
    assert all(not row["tasks"] for row in host_rows(lambda dag_id: dag_id == "observer"))
    assert [row["name"] for row in visible] == ["first", "second"]
    assert visible[0]["state"] == "Unreachable · Stale"
    assert visible[0]["age"] >= 20
    assert visible[1]["state"] == "Unreachable"
    assert failed.task_id and failed.task_id in visible[0]["url"]
    primary, secondary = visible[0]["supervisors"]
    assert (primary["id"], primary["status"], primary["run_url"]) == ("primary", "Reachable · Stale", run_url)
    assert primary["log_url"] == run_url + "/tasks/report"
    assert (secondary["id"], secondary["status"], secondary["log_url"]) == ("secondary", "Unreachable · Stale", None)
    assert visible[1]["supervisors"] == []

    from fastapi.testclient import TestClient

    from airflow_balancer.ui.standalone import build_app

    client = TestClient(build_app(hosts_dependency=lambda: visible))
    page = client.get("/live")
    assert page.status_code == 200
    assert "jobs:worker" in page.text and "STOPPED" in page.text
    assert run_url in page.text and observed[:16] in page.text
    assert "private_collector" not in page.text and "restricted" not in page.text
    embedded = client.get("/live", params={"embedded": True})
    for url in (run_url, primary["log_url"], visible[0]["url"], visible[0]["pools"][0]["url"], visible[1]["tasks"][0]["url"]):
        assert f'href="{escape(url)}" target="_top"' in embedded.text
    assert host_rows(lambda _: False) == []


if __name__ == "__main__":
    from airflow.configuration import conf

    run(Path(conf.get("core", "dags_folder")))
