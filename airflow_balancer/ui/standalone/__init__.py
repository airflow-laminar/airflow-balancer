import os
from logging import getLogger
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, Request
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from hydra.errors import HydraException
from omegaconf.errors import OmegaConfBaseException

from ..functions import get_dags_folder, get_hosts_from_yaml, get_yaml_files

_static_path = Path(__file__).parent.parent.parent / "extension"
_static_airflow_path = Path(__file__).parent / "static"

__all__ = ("build_app", "main")

log = getLogger(__name__)


class AD(dict):
    __slots__ = ()
    __getattr__ = dict.__getitem__
    __setattr__ = dict.__setitem__


def _url_for(name: str, filename: str, **kwargs) -> str:
    if name == "Airflow Balancer.static":
        return f"static/{filename}"
    return ""


def build_app(*, dependencies: list[Any] | None = None, hosts_dependency=None) -> FastAPI:
    # Create a FastAPI instance
    app = FastAPI(dependencies=dependencies)

    # Serve static files
    app.mount(
        "/static",
        StaticFiles(directory=_static_path),
        name="static",
    )

    app.mount(
        "/static_airflow",
        StaticFiles(directory=_static_airflow_path),
        name="static_airflow",
    )

    # Templates
    templates = Jinja2Templates(
        directory=[
            Path(__file__).parent.parent / "templates" / "airflow_balancer",
            Path(__file__).parent / "templates",
        ],
    )

    # Mount top level routes
    # @app.get("/favicon.ico", include_in_schema=False, response_class=FileResponse)
    # async def readFavicon():
    #     return FileResponse(_static_path / "img" / "favicon.png")

    # Facsimile of Flask Appbuilder + Airflow templates
    fab_common_mock = {
        "request": AD(url_for=_url_for),
        "live_enabled": hosts_dependency is not None,
        "base_template": "airflow_mock.html",
        "appbuilder": AD(
            app_theme="",
            app_name="airflow-balancer",
            app_icon="",
            menu=AD(get_list=list, extra_classes=None),
            languages={},
            get_url_for_index="/",
            get_url_for_login="",
        ),
        "get_flashed_messages": lambda *args, **kwargs: [],
        "current_user": AD(is_anonymous=True),
        "session": {"locale": "en"},
        "_": lambda *args, **kwargs: "",
        "baselib": AD(get_nonce=lambda: ""),
    }

    @app.get("/")
    async def home(request: Request, embedded: bool = False):
        dags_folder = get_dags_folder() or os.environ.get("AIRFLOW_HOME") or Path(__file__).parent.parent.parent / "tests"
        if not dags_folder:
            return templates.TemplateResponse(request, "404.html", {**fab_common_mock, "embedded": embedded})
        yamls, yamls_airflow_config = get_yaml_files(dags_folder)
        return templates.TemplateResponse(
            request,
            "home.html",
            {"yamls": yamls, "yamls_airflow_config": yamls_airflow_config, "embedded": embedded, **fab_common_mock},
        )

    if hosts_dependency is not None:

        @app.get("/live")
        def live(request: Request, embedded: bool = False, rows=Depends(hosts_dependency)):  # noqa: B008
            return templates.TemplateResponse(request, "live.html", {"rows": rows, "embedded": embedded, **fab_common_mock})

    @app.get("/hosts")
    async def hosts(request: Request, yaml: str = ""):
        if not yaml:
            return templates.TemplateResponse(request, "500.html", {"yaml": "- yaml file not specified", **fab_common_mock})
        if not Path(yaml).is_file():
            return templates.TemplateResponse(request, "500.html", {"yaml": yaml, **fab_common_mock})
        try:
            config = get_hosts_from_yaml(yaml)
        except (FileNotFoundError, HydraException, OmegaConfBaseException):
            log.exception(f"Error loading YAML file {yaml}")
            return templates.TemplateResponse(request, "500.html", {"yaml": yaml, **fab_common_mock})
        return templates.TemplateResponse(request, "hosts.html", {"config": config, **fab_common_mock})

    return app


def main():
    from uvicorn import run

    app = build_app()

    # Run the application using Uvicorn
    run(app, host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
