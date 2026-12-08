import ast
from datetime import timedelta

from airflow_pydantic import PythonTask

from .observations import read_host_snapshot


def select_observed_host(collector: str, hosts: dict[str, str], max_age_seconds: int = 600) -> str:
    """Return the SSH destination of the first eligible inventory host."""
    if not hosts or max_age_seconds <= 0:
        raise ValueError("Supply at least one host and a positive maximum age")
    if any(not name.strip() or not destination.strip() for name, destination in hosts.items()):
        raise ValueError("Inventory names and SSH destinations must be nonempty")
    rejected = []
    for name, destination in hosts.items():
        snapshot = read_host_snapshot(collector, name)
        if snapshot is None:
            reason = "never observed"
        elif not snapshot.reachable:
            reason = "unreachable"
        elif snapshot.last_success is None or snapshot.last_success.observed_at < snapshot.attempted_at:
            reason = "latest probe returned no measurements"
        elif snapshot.freshness(timedelta(seconds=max_age_seconds)) == "stale":
            reason = "stale"
        else:
            return destination
        rejected.append(f"{name}: {reason}")
    raise RuntimeError(f"No eligible host in {collector}: {', '.join(rejected)}")


class _SelectionTask(PythonTask):
    def render(self, raw=False, dag_from_context=False, airflow_major_version=2, **kwargs):
        imports, globals_, task = super().render(raw=True, dag_from_context=dag_from_context, airflow_major_version=airflow_major_version, **kwargs)
        imports = [item for item in imports if not (isinstance(item, ast.ImportFrom) and item.module == __name__)]
        globals_.append(
            ast.parse(
                "def select_observed_host(collector, hosts, max_age_seconds=600):\n"
                "    from airflow_balancer.placement import select_observed_host as select\n"
                "    return select(collector, hosts, max_age_seconds)\n"
            ).body[0]
        )
        if raw:
            return imports, globals_, task
        return [ast.unparse(item) for item in imports], [ast.unparse(item) for item in globals_], ast.unparse(task)


def host_selection_task(*, collector: str, hosts: dict[str, str], max_age_seconds: int = 600, **task_options):
    """Build a PythonTask whose rendered DAG imports Balancer only during selection."""
    return _SelectionTask(
        python_callable=select_observed_host,
        op_kwargs={"collector": collector, "hosts": dict(hosts), "max_age_seconds": max_age_seconds},
        **task_options,
    )
