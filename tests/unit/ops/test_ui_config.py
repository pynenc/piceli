from pathlib import Path

import pytest
from pydantic import ValidationError

from piceli.k8s.ui_config import UiConfig, load_access_profile


def test_a_file_with_the_removed_dashboards_keys_still_loads(tmp_path: Path) -> None:
    path = tmp_path / "ui.toml"
    path.write_text(
        """
[[shortcuts]]
id = "web"
label = "Web"
target = "service/web"
local_port = 3000
remote_port = 8080
path = "/login"

[[tiers]]
name = "App Tier"
components = ["worker", { name = "web", shortcut = "web" }]
"""
    )
    config = load_access_profile(path)
    assert config.shortcut("web").url == "http://127.0.0.1:3000/login"
    (tier,) = config.tiers
    assert tier.id == "app-tier"
    assert [c.name for c in tier.components] == ["worker", "web"]


@pytest.mark.parametrize(
    "data",
    [
        {
            "shortcuts": [
                {
                    "id": "x",
                    "label": "x",
                    "target": "statefulset/x",
                    "local_port": 1,
                    "remote_port": 1,
                }
            ]
        },
        {
            "shortcuts": [
                {
                    "id": "x",
                    "label": "x",
                    "target": "service/x",
                    "local_port": 0,
                    "remote_port": 1,
                }
            ]
        },
        {
            "shortcuts": [
                {
                    "id": "x",
                    "label": "x",
                    "target": "service/x",
                    "local_port": 1,
                    "remote_port": 1,
                    "path": "javascript:x",
                }
            ]
        },
        {
            "tiers": [
                {"name": "t", "components": [{"name": "a", "shortcut": "missing"}]}
            ]
        },
        {"unknown_field": True},
    ],
)
def test_invalid_config_is_rejected(data: dict) -> None:
    with pytest.raises(ValidationError):
        UiConfig.model_validate(data)


def test_example_profile_is_valid() -> None:
    config = load_access_profile(
        Path(__file__).parents[3] / "examples" / "access-profile.toml"
    )
    assert [s.id for s in config.shortcuts] == ["web", "api"]
    assert config.shortcut("web").url == "http://127.0.0.1:3000/login"
