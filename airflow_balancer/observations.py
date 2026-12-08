from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from functools import partial
from hashlib import sha256
from logging import getLogger
from typing import TYPE_CHECKING, Annotated, Literal, cast

from airflow_pydantic.migration import _airflow_3
from pydantic import AwareDatetime, BaseModel, Field, NonNegativeInt, ValidationError

from .config import BalancerConfiguration, Host

if TYPE_CHECKING:
    from airflow.providers.ssh.hooks.ssh import SSHHook

__all__ = ("HostSnapshot", "HostUsage", "create_host_observation_dag", "read_host_snapshot")

_log = getLogger(__name__)
_probe_command = """export LC_ALL=C
[ "$(uname -s)" = Linux ] || exit 2
awk 'NR == 1 {print "load_1m=" $1; print "load_5m=" $2; print "load_15m=" $3}' /proc/loadavg 2>/dev/null
awk '$1 == "MemAvailable:" {print "memory_available_kib=" $2} $1 == "MemTotal:" {print "memory_total_kib=" $2}' /proc/meminfo 2>/dev/null
getconf _NPROCESSORS_ONLN 2>/dev/null | awk '$1 > 0 {print "logical_cpus=" $1}'
lscpu -p=socket,core 2>/dev/null | awk -F, '$1 ~ /^[0-9]+$/ && $2 ~ /^[0-9]+$/ {cores[$0]=1} END {for (c in cores) n++; if (n) print "physical_cores=" n}'
set -- /proc/[0-9]*
[ -d "$1" ] && echo "processes=$#"
df -Pk / 2>/dev/null | awk 'NR == 2 {print "root_disk_available_kib=" $4}'
df -lk -x tmpfs -x devtmpfs --output=size,used,avail,pcent,target 2>/dev/null | awk 'NR > 1 {sub(/^[[:space:]]+/, ""); print "disk=" $0}'
"""


class FilesystemUsage(BaseModel):
    mount: str
    total_kib: NonNegativeInt
    used_kib: NonNegativeInt
    available_kib: NonNegativeInt
    percent_used: NonNegativeInt


LoadAverage = Annotated[float, Field(ge=0, allow_inf_nan=False)]


class HostUsage(BaseModel):
    observed_at: AwareDatetime
    load_1m: LoadAverage | None = None
    load_5m: LoadAverage | None = None
    load_15m: LoadAverage | None = None
    memory_available_kib: NonNegativeInt | None = None
    memory_total_kib: NonNegativeInt | None = None
    physical_cores: NonNegativeInt | None = None
    logical_cpus: NonNegativeInt | None = None
    processes: NonNegativeInt | None = None
    root_disk_available_kib: NonNegativeInt | None = None
    filesystems: list[FilesystemUsage] = Field(default_factory=list)


class HostSnapshot(BaseModel):
    schema_version: Literal[1] = 1
    run_id: str | None = None
    task_id: str | None = None
    host_name: str
    attempted_at: AwareDatetime
    reachable: bool
    errors: list[str]
    last_success: HostUsage | None

    def freshness(self, max_age: timedelta, *, now: datetime | None = None) -> Literal["unknown", "stale", "fresh"]:
        if self.last_success is None:
            return "unknown"
        age = (now or datetime.now(UTC)) - self.last_success.observed_at
        return "stale" if age >= max_age else "fresh"


def _variable_key(dag_id: str, host_name: str) -> str:
    identity = json.dumps([dag_id, host_name])
    return f"airflow_balancer_host_{sha256(identity.encode()).hexdigest()}"


def _get_variable(key: str, *, deserialize_json: bool):
    if _airflow_3():
        from airflow.sdk import Variable

        return Variable.get(key, default=None, deserialize_json=deserialize_json)
    from airflow.models import Variable

    return Variable.get(key, default_var=None, deserialize_json=deserialize_json)


def read_host_snapshot(dag_id: str, host_name: str) -> HostSnapshot | None:
    """Read the latest observation for an inventory host from an Airflow task."""
    data = _get_variable(_variable_key(dag_id, host_name), deserialize_json=True)
    return None if data is None else HostSnapshot.model_validate(data)


def _parse_usage(output: bytes, observed_at: datetime) -> tuple[HostUsage | None, list[str]]:
    metrics = HostUsage.model_fields.keys() - {"observed_at", "filesystems"}
    data = {}
    disks = []
    errors = []
    for line in output.decode("utf-8", errors="replace").splitlines():
        field, _, value = line.partition("=")
        if field in metrics:
            data[field] = value
        elif field == "disk":
            try:
                total, used, available, percent, mount = value.split(None, 4)
                disks.append(
                    FilesystemUsage.model_validate(
                        {
                            "mount": mount,
                            "total_kib": total,
                            "used_kib": used,
                            "available_kib": available,
                            "percent_used": percent.removesuffix("%"),
                        }
                    )
                )
            except ValueError:
                if "Invalid filesystem measurement" not in errors:
                    errors.append("Invalid filesystem measurement")
    try:
        usage = HostUsage.model_validate({**data, "observed_at": observed_at, "filesystems": disks})
    except ValidationError as error:
        for item in error.errors():
            data.pop(str(item["loc"][0]))
        usage = HostUsage.model_validate({**data, "observed_at": observed_at, "filesystems": disks})
    errors.extend(f"{field} unavailable" for field in ("load_1m", "memory_available_kib", "root_disk_available_kib") if getattr(usage, field) is None)
    return (usage if disks or data else None), errors


def _collect_host(dag_id: str, host: Host, use_local: bool, run_id: str | None = None, ti=None) -> None:
    from airflow.exceptions import AirflowTaskTimeout

    if _airflow_3():
        from airflow.sdk import Variable
    else:
        from airflow.models import Variable

    attempted_at = datetime.now(UTC)
    reachable = False
    usage = None
    try:
        if host.password is not None and not isinstance(host.password, str):
            password = _get_variable(host.password.key, deserialize_json=bool(host.password.deserialize_json))
            if isinstance(password, dict):
                password = password.get("password")
            if not isinstance(password, str) or not password:
                raise ValueError("Configured SSH password is unavailable")
            host = host.model_copy(update={"password": password})
        hook = cast("SSHHook", host.hook(use_local=use_local))
        with hook.get_conn() as client:
            reachable = True
            status, stdout, _ = hook.exec_ssh_client_command(client, _probe_command, get_pty=False, environment=None, timeout=10)
    except (Exception, AirflowTaskTimeout) as error:  # noqa: BLE001
        stage = "SSH command" if reachable else "SSH connection"
        errors = [f"{stage} failed ({type(error).__name__})"]
    else:
        if status == 2:
            errors = ["Unsupported operating system"]
        elif status != 0:
            errors = [f"Host probe exited with status {status}"]
        else:
            usage, errors = _parse_usage(stdout, datetime.now(UTC))

    if usage is None:
        previous = read_host_snapshot(dag_id, host.name)
        usage = previous.last_success if previous is not None else None

    snapshot = HostSnapshot(
        run_id=run_id,
        task_id=getattr(ti, "task_id", None),
        host_name=host.name,
        attempted_at=attempted_at,
        reachable=reachable,
        errors=errors,
        last_success=usage,
    )
    Variable.set(_variable_key(dag_id, host.name), snapshot.model_dump(mode="json"), serialize_json=True)
    for error in errors:
        _log.warning("Host %s: %s", host.name, error)


def create_host_observation_dag(
    balancer: BalancerConfiguration,
    *,
    dag_id: str,
    start_date: datetime,
    schedule: str | timedelta | None,
    max_active_tasks: int = 8,
    use_local: bool = True,
    supervisor_instances: dict[str, dict[str, str]] | None = None,
):
    """Create a collector DAG with one task and snapshot per inventory host."""
    from airflow.providers.standard.operators.python import PythonOperator

    if _airflow_3():
        from airflow.sdk import DAG
        from airflow.sdk.definitions.param import ParamsDict
    else:
        from airflow.models.dag import DAG
        from airflow.models.param import ParamsDict

    if max_active_tasks < 1:
        raise ValueError("max_active_tasks must be positive")
    host_names = [host.name for host in balancer.hosts]
    params: dict = {"balancer_hosts": host_names}
    pools = {host.name: [host.pool.pool] for host in balancer.hosts if host.pool}
    for port in balancer.ports:
        if port.host and port.host.name in pools and port.pool not in pools[port.host.name]:
            pools[port.host.name].append(port.pool)
    params["balancer_pools"] = pools
    if use_local:
        params["balancer_ssh_hosts"] = {name: f"{name}.local" for name in host_names if "." not in name}
    if supervisor_instances:
        unknown = supervisor_instances.keys() - set(host_names)
        if unknown:
            raise ValueError(f"Unknown Supervisor inventory hosts: {sorted(unknown)}")
        seen = set()
        for instances in supervisor_instances.values():
            for instance, workload in instances.items():
                if not instance.strip() or not workload.strip() or instance in seen:
                    raise ValueError("Each Supervisor instance needs a unique name and a workload DAG ID")
                seen.add(instance)
        params["balancer_supervisors"] = supervisor_instances
    with DAG(
        dag_id=dag_id,
        start_date=start_date,
        schedule=schedule,
        catchup=False,
        tags=["airflow-balancer-collector"],
        params=ParamsDict(params),
        max_active_runs=1,
        max_active_tasks=max_active_tasks,
    ) as dag:
        for host in balancer.hosts:
            slug = re.sub(r"[^a-zA-Z0-9_.-]", "_", host.name)[:100]
            suffix = sha256(host.name.encode()).hexdigest()[:12]
            PythonOperator(
                task_id=f"collect_{slug}_{suffix}",
                python_callable=partial(_collect_host, dag_id, host, use_local),
                retries=0,
                execution_timeout=timedelta(seconds=60),
                do_xcom_push=False,
            )
    return dag
