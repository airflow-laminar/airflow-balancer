from __future__ import annotations

from logging import getLogger
from pathlib import Path

from airflow.plugins_manager import AirflowPlugin
from hydra.errors import HydraException
from omegaconf.errors import OmegaConfBaseException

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
                return self.render_template("airflow_balancer/404.html")
            yamls, yamls_airflow_config = get_yaml_files(dags_folder)
            return self.render_template("airflow_balancer/home.html", yamls=yamls, yamls_airflow_config=yamls_airflow_config)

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
    from fastapi import Depends

    from .standalone import build_app

    class AirflowBalancerViewerPluginView:  # type: ignore[no-redef]
        pass

    class AirflowBalancerViewerPlugin(AirflowPlugin):  # type: ignore[no-redef]
        """Airflow 3 FastAPI viewer plugin."""

        name = "Airflow Balancer"
        fastapi_apps: list = [  # noqa: RUF012
            {
                "app": build_app(dependencies=[Depends(requires_access_view(AccessView.WEBSITE))]),
                "url_prefix": "/airflow-balancer",
                "name": "Airflow Balancer Viewer",
            }
        ]
        external_views: list = [  # noqa: RUF012
            {
                "name": "Airflow Balancer Viewer",
                "href": "/airflow-balancer/",
                "destination": "nav",
                "category": "browse",
                "url_route": "airflow-balancer",
            },
            {
                "name": "Airflow Balancer Docs",
                "href": "https://airflow-laminar.github.io/airflow-balancer/",
                "destination": "nav",
                "category": "docs",
            },
        ]
