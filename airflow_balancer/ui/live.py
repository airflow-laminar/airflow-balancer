import os
from datetime import UTC, datetime, timedelta
from functools import cache
from urllib.parse import parse_qs, quote, unquote, urlencode


def _task_url(dag_id, snapshot, airflow3):
    if not snapshot.run_id:
        return None
    prefix = "../dags/" + quote(dag_id, safe="")
    map_index = getattr(snapshot, "map_index", -1)
    if airflow3:
        run = prefix + "/runs/" + quote(snapshot.run_id, safe="")
        if not snapshot.task_id:
            return run
        task = run + "/tasks/" + quote(snapshot.task_id, safe="")
        return f"{task}/mapped/{map_index}" if map_index >= 0 else task
    params = {"dag_run_id": snapshot.run_id, "task_id": snapshot.task_id or "", "tab": "logs"}
    if map_index >= 0:
        params["map_index"] = str(map_index)
    return prefix + "/grid?" + urlencode(params)


def _workload_link(url, dag_id):
    if not url or url.username or url.password:
        return None
    parts = (url.path or "").strip("/").split("/")
    if "dags" in parts:
        index = parts.index("dags") + 1
        if index < len(parts) and unquote(parts[index]) == dag_id:
            return str(url)
    elif parts[-1] == "log" and parse_qs(url.query or "").get("dag_id") == [dag_id]:
        return str(url)
    return None


def _supervisor_rows(bindings, data, now):
    if not bindings:
        return {}

    instances = {}
    max_age = 0
    missing = "Not observed"
    if data is not None:
        try:
            from airflow_supervisor.airflow.viewer import SupervisorSnapshot
        except ModuleNotFoundError as error:
            if error.name != "airflow_supervisor":
                raise
            missing = "Install airflow-supervisor on the Airflow UI server"
        else:
            try:
                snapshot = SupervisorSnapshot.model_validate_json(data)
            except ValueError:
                missing = "Invalid Supervisor snapshot"
            else:
                max_age = snapshot.max_age
                instances = {value.instance_id: value for value in snapshot.instances}

    by_host = {}
    for host, instance_id, workload in bindings:
        value = instances.get(instance_id)
        if value and value.control and value.control.dag_id != workload:
            continue
        status = missing
        row = {"id": instance_id, "dag_id": workload, "value": value}
        if value:
            row["run_url"] = _workload_link(value.run_url, workload)
            row["log_url"] = _workload_link(value.log_url, workload)
            status = "Reachable" if value.reachable else "Unreachable"
            if (now - value.attempted_at).total_seconds() >= max_age:
                status += " · Stale"
        by_host.setdefault(host, []).append({**row, "status": status})
    return by_host


def _add_running_tasks(rows, session, can_read, airflow3):
    from airflow.models.renderedtifields import RenderedTaskInstanceFields
    from airflow.models.taskinstance import TaskInstance
    from sqlalchemy import JSON, select, type_coerce

    hosts = {}
    for index, row in enumerate(rows):
        row["tasks"] = []
        for name in {row["name"].lower().rstrip("."), row["ssh_host"].lower().rstrip(".")}:
            hosts.setdefault(name, set()).add(index)
    if not hosts:
        return

    running = TaskInstance.state == "running"
    dag_ids = [dag_id for dag_id in session.scalars(select(TaskInstance.dag_id).where(running).distinct()) if can_read(dag_id)]
    if not dag_ids:
        return
    ssh_operator = TaskInstance.operator.in_(["SSHOperator", "SSHRemoteJobOperator"])
    tasks = (
        select(
            TaskInstance.dag_id,
            TaskInstance.run_id,
            TaskInstance.task_id,
            TaskInstance.map_index,
            TaskInstance.hostname,
            type_coerce(RenderedTaskInstanceFields.rendered_fields, JSON)["remote_host"].as_string().label("remote_host"),
        )
        .outerjoin(TaskInstance.rendered_task_instance_fields.and_(ssh_operator))
        .where(running, TaskInstance.dag_id.in_(dag_ids))
        .order_by(TaskInstance.dag_id, TaskInstance.run_id, TaskInstance.task_id, TaskInstance.map_index)
    )
    for task in session.execute(tasks):
        workers = hosts.get((task.hostname or "").lower().rstrip("."), set())
        destinations = hosts.get((task.remote_host or "").lower().rstrip("."), set()) if isinstance(task.remote_host, str) else set()
        for index in workers | destinations:
            roles = [name for name, matches in (("Worker", workers), ("SSH", destinations)) if index in matches]
            rows[index]["tasks"].append(
                {
                    "dag": task.dag_id,
                    "task": task.task_id,
                    "index": task.map_index,
                    "run": task.run_id,
                    "role": " + ".join(roles),
                    "url": _task_url(task.dag_id, task, airflow3),
                }
            )


def host_rows(can_read):
    from airflow.models import Variable
    from airflow.models.dag import DagModel, DagTag
    from airflow.models.serialized_dag import SerializedDagModel
    from airflow.utils.session import create_session
    from airflow_pydantic.migration import _airflow_3
    from sqlalchemy import select

    from ..observations import HostSnapshot, _variable_key

    can_read = cache(can_read)
    airflow3 = _airflow_3()
    active = DagModel.is_stale.is_(False) if hasattr(DagModel, "is_stale") else DagModel.is_active.is_(True)
    with create_session() as session:
        ids = session.scalars(
            select(DagTag.dag_id)
            .join(DagModel, DagModel.dag_id == DagTag.dag_id)
            .where(active, DagTag.name == "airflow-balancer-collector")
            .order_by(DagTag.dag_id)
        ).all()
        rows = []
        now = datetime.now(UTC)
        for dag_id in ids:
            if not can_read(dag_id):
                continue
            dag = SerializedDagModel.get_dag(dag_id, session=session)
            if dag is None:
                continue
            inventory = {name: _variable_key(dag_id, name) for name in dag.params.get("balancer_hosts", [])}
            bindings = [
                (host, instance, workload)
                for host, instances in dag.params.get("balancer_supervisors", {}).items()
                for instance, workload in instances.items()
                if host in inventory and can_read(workload)
            ]
            supervisor_key = os.environ.get("AIRFLOW_SUPERVISOR_SNAPSHOT_KEY", "airflow-supervisor:instances")
            keys = list(inventory.values())
            if bindings:
                keys.append(supervisor_key)
            query = select(Variable).where(Variable.key.in_(keys))
            if hasattr(Variable, "team_name") and hasattr(DagModel, "get_team_name"):
                query = query.where(Variable.team_name == DagModel.get_team_name(dag_id))
            stored = {str(entry.key): str(entry.val) for entry in session.scalars(query)}
            supervisors = _supervisor_rows(bindings, stored.get(supervisor_key), now)
            host_pools = dag.params.get("balancer_pools", {})
            ssh_hosts = dag.params.get("balancer_ssh_hosts", {})
            for name, key in inventory.items():
                row = {"name": name, "collector": dag_id, "supervisors": supervisors.get(name, [])}
                row["ssh_host"] = ssh_hosts.get(name, name)
                row["pools"] = [
                    {
                        "name": pool,
                        "url": "../pools?" + urlencode({"name_pattern": pool}) if airflow3 else "../pool/list/?" + urlencode({"_flt_3_pool": pool}),
                    }
                    for pool in host_pools.get(name, [])
                ]
                try:
                    snapshot = HostSnapshot.model_validate_json(stored[key]) if key in stored else None
                except ValueError:
                    rows.append({**row, "state": "Invalid snapshot"})
                    continue
                state = "Never observed"
                age = None
                url = None
                if snapshot:
                    freshness = snapshot.freshness(timedelta(minutes=10), now=now)
                    state = "Unreachable" if not snapshot.reachable else ("Probe error" if snapshot.errors else "Reachable")
                    if freshness == "stale":
                        state += " · Stale"
                    if snapshot.last_success:
                        age = max(0, int((now - snapshot.last_success.observed_at).total_seconds()) // 60)
                    url = _task_url(dag_id, snapshot, airflow3)
                rows.append({**row, "state": state, "snapshot": snapshot, "age": age, "url": url})
        _add_running_tasks(rows, session, can_read, airflow3)
        return rows
