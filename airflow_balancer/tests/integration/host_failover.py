from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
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
        return method == "GET" and details.id == "observer"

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
    visible = viewer_rows()
    assert [row["name"] for row in visible] == ["first", "second"]
    assert visible[0]["state"] == "Unreachable · Stale"
    assert visible[0]["age"] >= 20
    assert visible[1]["state"] == "Unreachable"
    assert failed.task_id and failed.task_id in visible[0]["url"]
    assert host_rows(lambda _: False) == []


if __name__ == "__main__":
    from airflow.configuration import conf

    run(Path(conf.get("core", "dags_folder")))
