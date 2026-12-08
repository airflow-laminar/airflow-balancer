from __future__ import annotations

from logging import getLogger
from pathlib import Path

from airflow.plugins_manager import AirflowPlugin
from hydra.errors import HydraException
from omegaconf.errors import OmegaConfBaseException

from .live import host_rows

__all__ = (
    "AirflowBalancerViewerPlugin",
    "AirflowBalancerViewerPluginView",
)

log = getLogger(__name__)

try:
    from airflow.api_fastapi.auth.managers.models.resource_details import AccessView
    from airflow.api_fastapi.core_api.security import requires_access_view
except ImportError:
    from airflow.security import permissions
    from airflow.www.auth import has_access
    from flask import Blueprint, request
    from flask_appbuilder import BaseView, expose

    from .functions import get_dags_folder, get_hosts_from_yaml, get_yaml_files

    class AirflowBalancerViewerPluginView(BaseView):
        """Creating a Flask-AppBuilder View"""

        default_view = "home"

        @expose("/live")
        @has_access([(permissions.ACTION_CAN_READ, permissions.RESOURCE_WEBSITE)])
        def live(self):
            from airflow.auth.managers.models.resource_details import DagDetails
            from airflow.www.auth import get_auth_manager

            manager = get_auth_manager()
            rows = host_rows(lambda dag_id: manager.is_authorized_dag(method="GET", details=DagDetails(id=dag_id)))
            return self.render_template("airflow_balancer/live.html", rows=rows)

        @expose("/hosts")
        @has_access([(permissions.ACTION_CAN_READ, permissions.RESOURCE_WEBSITE)])
        def hosts(self):
            """Create hosts view"""
            yaml = request.args.get("yaml")
            if not yaml:
                return self.render_template("airflow_balancer/500.html", yaml="- yaml file not specified")
            if not Path(yaml).is_file():
                return self.render_template("airflow_balancer/500.html", yaml=yaml)
            try:
                config = get_hosts_from_yaml(yaml)
            except (FileNotFoundError, HydraException, OmegaConfBaseException):
                log.exception(f"Error loading YAML file {yaml}")
                return self.render_template("airflow_balancer/500.html", yaml=yaml)
            return self.render_template("airflow_balancer/hosts.html", config=config)

        @expose("/")
        @has_access([(permissions.ACTION_CAN_READ, permissions.RESOURCE_WEBSITE)])
        def home(self):
            """Create default view"""
            # Locate the dags folder
            dags_folder = get_dags_folder()
            if not dags_folder:
                return self.render_template("airflow_balancer/404.html", live_enabled=True)
            yamls, yamls_airflow_config = get_yaml_files(dags_folder)
            return self.render_template("airflow_balancer/home.html", yamls=yamls, yamls_airflow_config=yamls_airflow_config, live_enabled=True)

    # Instantiate a view
    airflow_balancer_viewer_plugin_view = AirflowBalancerViewerPluginView()

    # Creating a flask blueprint
    bp = Blueprint(
        "Airflow Balancer",
        __name__,
        template_folder="templates",
        static_folder=str(Path(__file__).parent.parent / "extension"),
        static_url_path="/static/airflow-balancer",
    )

    # Create menu items
    docs_link_subitem = {
        "label": "Airflow Balancer Docs",
        "name": "Airflow Balancer Docs",
        "href": "https://airflow-laminar.github.io/airflow-balancer/",
        "category": "Docs",
    }

    view_subitem = {"label": "Airflow Balancer Viewer", "category": "Browse", "name": "Laminar", "view": airflow_balancer_viewer_plugin_view}

    class AirflowBalancerViewerPlugin(AirflowPlugin):
        """Defining the plugin class"""

        name = "Airflow Balancer"
        flask_blueprints: list = [bp]  # noqa: RUF012
        appbuilder_views: list = [view_subitem]  # noqa: RUF012
        appbuilder_menu_items: list = [docs_link_subitem]  # noqa: RUF012

else:
    from urllib.parse import urlsplit

    from airflow.api_fastapi.app import get_auth_manager
    from airflow.api_fastapi.auth.managers.models.resource_details import DagDetails
    from airflow.api_fastapi.core_api.security import get_user
    from airflow.configuration import conf
    from airflow.models import DagModel
    from fastapi import Depends

    from .standalone import build_app

    def permitted_hosts(user=Depends(get_user)):  # noqa: B008
        manager = get_auth_manager()

        def can_read(dag_id):
            details = {"id": dag_id}
            if hasattr(DagModel, "get_team_name"):
                details["team_name"] = DagModel.get_team_name(dag_id)
            return manager.is_authorized_dag(method="GET", details=DagDetails(**details), user=user)

        return host_rows(can_read)

    class AirflowBalancerViewerPluginView:  # type: ignore[no-redef]
        pass

    api_path = urlsplit(conf.get("api", "base_url", fallback="") or "").path.rstrip("/")

    class AirflowBalancerViewerPlugin(AirflowPlugin):  # type: ignore[no-redef]
        """Airflow 3 FastAPI viewer plugin."""

        name = "Airflow Balancer"
        fastapi_apps: list = [  # noqa: RUF012
            {
                "app": build_app(dependencies=[Depends(requires_access_view(AccessView.WEBSITE))], hosts_dependency=permitted_hosts),
                "url_prefix": "/airflow-balancer",
                "name": "Airflow Balancer Viewer",
            }
        ]
        react_apps: list = [  # noqa: RUF012
            {
                "name": "Airflow Balancer Viewer",
                "url_route": "airflow-balancer",
                "bundle_url": f"{api_path}/airflow-balancer/static_airflow/viewer.js",
                "destination": "nav",
                "category": "browse",
            },
        ]
        external_views: list = [  # noqa: RUF012
            {
                "name": "Airflow Balancer Docs",
                "href": "https://airflow-laminar.github.io/airflow-balancer/",
                "destination": "nav",
                "category": "docs",
            },
        ]
