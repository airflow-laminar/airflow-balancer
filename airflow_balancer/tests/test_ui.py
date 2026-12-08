import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from airflow_pydantic.migration import _airflow_3
from fastapi.testclient import TestClient

from airflow_balancer import BalancerConfiguration
from airflow_balancer.testing import pools
from airflow_balancer.ui.functions import get_dags_folder, get_hosts_from_yaml, get_yaml_files
from airflow_balancer.ui.live import _task_url
from airflow_balancer.ui.standalone import build_app, main


class TestAirflowPlugin:
    def test_plugin(self):
        try:
            from airflow_balancer.ui.airflow import AirflowBalancerViewerPlugin, AirflowBalancerViewerPluginView
        except ImportError:
            return pytest.skip("Airflow not installed")

        AirflowBalancerViewerPluginView()
        plugin = AirflowBalancerViewerPlugin()
        if _airflow_3():
            assert hasattr(plugin, "fastapi_apps")
            assert hasattr(plugin, "external_views")
            assert hasattr(plugin, "react_apps")
            assert isinstance(plugin.fastapi_apps, list)
            assert isinstance(plugin.external_views, list)
            assert isinstance(plugin.react_apps, list)
            assert plugin.fastapi_apps[0]["url_prefix"] == "/airflow-balancer"
            viewer = plugin.react_apps[0]
            assert viewer["bundle_url"].startswith("/")
            assert viewer["bundle_url"].endswith("/airflow-balancer/static_airflow/viewer.js")
            assert viewer["category"] == "browse"
            assert viewer["url_route"] == "airflow-balancer"

    # def test_plugin_view(self):
    #     with patch("airflow_balancer.ui.viewer.expose") as mock_expose, \
    #         patch("airflow_balancer.ui.viewer.has_access") as mock_has_access, \
    #             patch("airflow_balancer.ui.viewer.request") as mock_request:
    #         from airflow_balancer.ui.viewer import AirflowBalancerViewerPluginView
    #         mock_expose.side_effect = lambda x: lambda f: f
    #         mock_has_access.side_effect = lambda x: lambda f: f
    #         pv = AirflowBalancerViewerPluginView()
    #         pv.home()


class TestPluginFunctions:
    def test_custom_pool_serialization(self, tmp_path):
        config_path = tmp_path / "balancer.yaml"
        config_path.write_text(
            "_target_: airflow_balancer.BalancerConfiguration\n"
            "hosts:\n"
            "  - name: worker1\n"
            "    size: 2\n"
            "    pool:\n"
            "      pool: compute-pool\n"
            "      slots: 2\n"
        )
        payload = json.loads(get_hosts_from_yaml(config_path))
        assert payload["hosts"][0]["pool"]["pool"] == "compute-pool"
        assert payload["hosts"][0]["pool"]["slots"] == 2

    def test_plugin_functions_get_yamls(self):
        root = Path(__file__).parent
        assert get_yaml_files(root / "config") == (
            [
                Path(root) / "config/extensions/default.yaml",
                Path(root) / "config/extensions/balancer.yaml",
                Path(root) / "config/extensions/second.yaml",
            ],
            [
                Path(root) / "config/config.yaml",
            ],
        )

    def test_plugin_functions_load_yamls(self):
        root = Path(__file__).parent
        with pools():
            assert isinstance(BalancerConfiguration.load_path(Path(root) / "config/extensions/default.yaml"), BalancerConfiguration)
            assert isinstance(BalancerConfiguration.load_path(Path(root) / "config/extensions/balancer.yaml"), BalancerConfiguration)

    def test_plugin_functions_get_hosts(self):
        root = Path(__file__).parent
        assert get_hosts_from_yaml(Path(root) / "config/extensions/default.yaml").startswith(
            '{"hosts":[{"name":"host0","username":"timkpaine","password":null,"'
        )
        assert get_hosts_from_yaml(Path(root) / "config/extensions/balancer.yaml").startswith(
            '{"hosts":[{"name":"host0","username":"test","password":null,"'
        )

    def test_plugin_functions_get_hosts_airflow_config(self):
        root = Path(__file__).parent
        assert get_hosts_from_yaml(Path(root) / "config/config.yaml").startswith('{"hosts":[{"name":"host0","username":"test","password":null,')


class TestPluginFunctionsDagsFolder:
    def test_get_dags_folder_prefers_environment(self, monkeypatch):
        monkeypatch.setenv("AIRFLOW__CORE__DAGS_FOLDER", "/from/env")
        assert get_dags_folder() == "/from/env"

    def test_get_dags_folder_falls_back_to_airflow_config(self, monkeypatch):
        try:
            from airflow.configuration import conf
        except ImportError:
            return pytest.skip("Airflow not installed")

        monkeypatch.delenv("AIRFLOW__CORE__DAGS_FOLDER", raising=False)
        assert get_dags_folder() == (conf.getsection("core") or {}).get("dags_folder")

    def test_get_yaml_files_skips_undecodable_files(self, tmp_path):
        (tmp_path / "good.yaml").write_text("_target_: airflow_balancer.BalancerConfiguration\nhosts: []\n")
        (tmp_path / "bad.yaml").write_bytes(b"\xff\xfe\x00\x81")
        yamls, _ = get_yaml_files(tmp_path)
        assert yamls == [tmp_path / "good.yaml"]


class TestStandaloneUI:
    def test_standalone_ui(self):
        app = build_app()
        client = TestClient(app)
        response = client.get("/")
        assert response.status_code == 200
        assert "airflow-balancer" in response.text
        assert "yaml file not specified" in client.get("/hosts").text
        assert "does-not-exist" in client.get("/hosts", params={"yaml": "/does-not-exist.yaml"}).text

    def test_standalone_ui_load_error(self, tmp_path):
        config = tmp_path / "config" / "unresolvable.yaml"
        config.parent.mkdir()
        config.write_text("# @package _global_\n_target_: airflow_config.Configuration\nenv: ${not_registered:}\n")
        response = TestClient(build_app()).get("/hosts", params={"yaml": str(config)})
        assert "Error loading yaml" in response.text

    def test_launch(self):
        with patch("uvicorn.run") as mock_run:
            main()
            mock_run.assert_called_once()

    def test_main(self):
        import airflow_balancer.ui.standalone.__main__  # noqa: F401


def test_live_hosts_page_renders_inventory_without_loading_yaml():
    rows = [{"name": "<worker>", "collector": "collect", "state": "Never observed"}]
    client = TestClient(build_app(hosts_dependency=lambda: rows))
    with patch("airflow_balancer.ui.standalone.get_yaml_files", side_effect=AssertionError):
        response = client.get("/live")
    assert response.status_code == 200
    assert "Never observed" in response.text
    assert "&lt;worker&gt;" in response.text
    assert '<a href="./">Configuration</a>' in response.text
    assert TestClient(build_app()).get("/live").status_code == 404


@pytest.mark.parametrize(
    ("airflow3", "expected"),
    [
        (False, "../dags/reports/grid?dag_run_id=manual%2B1&task_id=collect&tab=logs&map_index=0"),
        (True, "../dags/reports/runs/manual%2B1/tasks/collect/mapped/0"),
    ],
)
def test_mapped_task_link(airflow3, expected):
    task = SimpleNamespace(run_id="manual+1", task_id="collect", map_index=0)
    assert _task_url("reports", task, airflow3) == expected
