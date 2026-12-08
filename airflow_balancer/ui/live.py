from datetime import UTC, datetime, timedelta
from urllib.parse import quote, urlencode


def _collector_url(dag_id, snapshot, airflow3):
    if not snapshot.run_id:
        return None
    prefix = "../dags/" + quote(dag_id, safe="")
    if airflow3:
        run = prefix + "/runs/" + quote(snapshot.run_id, safe="")
        return run + "/tasks/" + quote(snapshot.task_id, safe="") if snapshot.task_id else run
    return prefix + "/grid?" + urlencode({"dag_run_id": snapshot.run_id, "task_id": snapshot.task_id or "", "tab": "logs"})


def host_rows(can_read):
    from airflow.models import Variable
    from airflow.models.dag import DagModel, DagTag
    from airflow.models.serialized_dag import SerializedDagModel
    from airflow.utils.session import create_session
    from airflow_pydantic.migration import _airflow_3
    from sqlalchemy import select

    from ..observations import HostSnapshot, _variable_key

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
            query = select(Variable).where(Variable.key.in_(list(inventory.values())))
            if hasattr(Variable, "team_name") and hasattr(DagModel, "get_team_name"):
                query = query.where(Variable.team_name == DagModel.get_team_name(dag_id))
            stored = {str(entry.key): str(entry.val) for entry in session.scalars(query)}
            for name, key in inventory.items():
                try:
                    snapshot = HostSnapshot.model_validate_json(stored[key]) if key in stored else None
                except ValueError:
                    rows.append({"name": name, "collector": dag_id, "state": "Invalid snapshot"})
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
                    url = _collector_url(dag_id, snapshot, _airflow_3())
                rows.append({"name": name, "collector": dag_id, "state": state, "snapshot": snapshot, "age": age, "url": url})
        return rows
