import re
from typing import Any

import pytest
from pydantic import ValidationError

from components.models.api_models import (
    AnyGitUrl,
    ComponentInfo,
    ContinuousComponentInfo,
    ContinuousRunInfo,
    Deployment,
    PrebuiltBuildInfo,
    ScheduledComponentInfo,
    ScheduledRunInfo,
    SourceBuildInfo,
    ToolConfig,
    WebServiceComponentInfo,
    WebServiceRunInfo,
)
from tests.testlibs import get_tool_config
from tests.utils import cases

BUILD_JSON = {
    "repository": "https://gitlab-example.wikimedia.org/my-repo.git",
    "ref": "main",
}
BUILD = SourceBuildInfo(repository=AnyGitUrl(BUILD_JSON["repository"]), ref="main")


class TestComponentInfo:
    @cases(
        "component_json,expected_model_object",
        [
            "no component_type, command only -> continuous",
            [
                {"run": {"command": "my-command"}},
                ContinuousComponentInfo(
                    build=BUILD, run=ContinuousRunInfo(command="my-command")
                ),
            ],
        ],
        [
            "no component_type, command and schedule -> scheduled",
            [
                {"run": {"command": "my-command", "schedule": "@daily"}},
                ScheduledComponentInfo(
                    build=BUILD,
                    run=ScheduledRunInfo(command="my-command", schedule="@daily"),
                ),
            ],
        ],
        [
            "component_type continuous, command -> continuous",
            [
                {"component_type": "continuous", "run": {"command": "my-command"}},
                ContinuousComponentInfo(
                    build=BUILD, run=ContinuousRunInfo(command="my-command")
                ),
            ],
        ],
        [
            "component_type scheduled, command and schedule -> scheduled",
            [
                {
                    "component_type": "scheduled",
                    "run": {"command": "my-command", "schedule": "@daily"},
                },
                ScheduledComponentInfo(
                    build=BUILD,
                    run=ScheduledRunInfo(command="my-command", schedule="@daily"),
                ),
            ],
        ],
        [
            "component_type webservice, no run fields -> webservice",
            [
                {"component_type": "webservice", "run": {}},
                WebServiceComponentInfo(
                    component_type="webservice", build=BUILD, run=WebServiceRunInfo()
                ),
            ],
        ],
        [
            "component_type webservice, command -> webservice with command",
            [
                {"component_type": "webservice", "run": {"command": "my-command"}},
                WebServiceComponentInfo(
                    component_type="webservice",
                    build=BUILD,
                    run=WebServiceRunInfo(command="my-command"),
                ),
            ],
        ],
        [
            "component_type webservice, no run -> webservice",
            [
                {"component_type": "webservice"},
                WebServiceComponentInfo(
                    component_type="webservice", build=BUILD, run=WebServiceRunInfo()
                ),
            ],
        ],
        [
            "build use_prebuilt -> component with prebuilt image",
            [
                {
                    "build": {"use_prebuilt": "python3.11"},
                    "run": {"command": "my-command"},
                },
                ContinuousComponentInfo(
                    build=PrebuiltBuildInfo(use_prebuilt="python3.11"),
                    run=ContinuousRunInfo(command="my-command"),
                ),
            ],
        ],
    )
    def test_component_parsing_succeeds(
        self,
        component_json: dict[str, Any],
        expected_model_object: ComponentInfo,
    ):
        tool_config_json = {
            "components": {"my-component": {"build": BUILD_JSON, **component_json}}
        }

        tool_config = ToolConfig.model_validate(tool_config_json)

        assert tool_config.components["my-component"] == expected_model_object

    @cases(
        "component_json,expected_error",
        [
            "no component_type, command, schedule and port -> error: schedule not allowed with port",
            [
                {
                    "run": {
                        "command": "my-command",
                        "schedule": "@daily",
                        "port": 8000,
                    }
                },
                "ContinuousComponentInfo.run.schedule",
            ],
        ],
        [
            "no component_type, command, schedule, timeout and port -> error: port not allowed with schedule",
            [
                {
                    "run": {
                        "command": "my-command",
                        "schedule": "@daily",
                        "timeout": 60,
                        "port": 8000,
                    }
                },
                "ScheduledComponentInfo.run.port",
            ],
        ],
        [
            "no component_type, no run fields -> error: webservice needs component_type",
            [{"run": {}}, "WebServiceComponentInfo.component_type"],
        ],
        [
            "no component_type, no run -> error: run required",
            [{}, "ContinuousComponentInfo.run"],
        ],
        [
            "component_type continuous, command and schedule -> error: schedule not allowed",
            [
                {
                    "component_type": "continuous",
                    "run": {"command": "my-command", "schedule": "@daily"},
                },
                "ContinuousComponentInfo.run.schedule",
            ],
        ],
        [
            "component_type scheduled, command, schedule and port -> error: port not allowed",
            [
                {
                    "component_type": "scheduled",
                    "run": {
                        "command": "my-command",
                        "schedule": "@daily",
                        "port": 8000,
                    },
                },
                "ScheduledComponentInfo.run.port",
            ],
        ],
        [
            "component_type scheduled, command without schedule -> error: schedule required",
            [
                {"component_type": "scheduled", "run": {"command": "my-command"}},
                "ScheduledComponentInfo.run.schedule",
            ],
        ],
        [
            "component_type webservice, filelog -> error: filelog not allowed",
            [
                {"component_type": "webservice", "run": {"filelog": True}},
                "WebServiceComponentInfo.run.filelog",
            ],
        ],
        [
            "component_type webservice, run set to null -> error: run must be a dictionary",
            [
                {"component_type": "webservice", "run": None},
                "WebServiceComponentInfo.run",
            ],
        ],
        [
            "unknown component_type -> error: component_type not allowed",
            [
                {"component_type": "webservce", "run": {"command": "my-command"}},
                "ContinuousComponentInfo.component_type",
            ],
        ],
        [
            "empty component_type -> error: component_type not allowed",
            [
                {"component_type": None, "run": {"command": "my-command"}},
                "ContinuousComponentInfo.component_type",
            ],
        ],
    )
    def test_component_parsing_fails(
        self, component_json: dict[str, Any], expected_error: str
    ):
        tool_config_json = {
            "components": {"my-component": {"build": BUILD_JSON, **component_json}}
        }

        with pytest.raises(ValidationError, match=f"{re.escape(expected_error)}\n"):
            ToolConfig.model_validate(tool_config_json)


class TestDeployment:
    def test_new_deployment_keeps_its_pending_status_when_unset_fields_are_excluded(
        self,
    ):
        deployment = Deployment.get_new_deployment(
            builds={}, runs={}, tool_config=get_tool_config()
        )

        assert deployment.model_dump(mode="json", exclude_unset=True)["status"] == (
            "pending"
        )
