import copy
import json
import subprocess
from collections import Counter
from pathlib import Path, PosixPath
from unittest.mock import ANY, MagicMock
from uuid import UUID

import pytest
import requests
import yaml
from fastapi import BackgroundTasks, FastAPI, status
from fastapi.testclient import TestClient

from components.gen.toolforge_models import (
    BuildsBuild,
    BuildsBuildParameters,
    BuildsBuildStatus,
    JobsHttpHealthCheck,
    JobsJobResponse,
    JobsScriptHealthCheck,
)
from components.main import create_app
from components.models.api_models import (
    EXAMPLE_GENERATED_CONFIG,
    AnyGitUrl,
    ContinuousComponentInfo,
    ContinuousRunInfo,
    Deployment,
    DeploymentBuildInfo,
    DeploymentBuildState,
    DeploymentRunInfo,
    DeploymentRunState,
    DeploymentState,
    DeployTokenResponse,
    HealthState,
    HealthzResponse,
    PrebuiltBuildInfo,
    ResponseMessages,
    SourceBuildInfo,
    ToolConfig,
    ToolConfigResponse,
    ToolDeploymentResponse,
    WebServiceComponentInfo,
    WebServiceRunInfo,
)
from components.notifier import DeploymentCreated
from components.runtime.utils import get_runtime
from components.settings import Settings, get_settings
from components.storage.mock import MockStorage
from components.storage.utils import get_storage, inner_get_storage
from tests.helpers import (
    create_deploy_token,
    create_tool_config,
    create_tool_deployment,
    delete_deploy_token,
    delete_tool_config,
    get_deploy_token,
    get_fake_tool_config,
)
from tests.testlibs import get_defined_job, get_defined_webservice_job, get_tool_config


def test_healthz_endpoint_returns_ok_status(test_client: TestClient):
    expected_state = HealthState(status="OK")

    raw_response = test_client.get("/v1/healthz")

    assert raw_response.status_code == status.HTTP_200_OK
    gotten_state = HealthzResponse.model_validate(raw_response.json()).data
    assert gotten_state == expected_state


def test_openapi_operation_ids_are_unique(app: FastAPI):
    OPENAPI_HTTP_METHODS = {
        "delete",
        "get",
        "head",
        "options",
        "patch",
        "post",
        "put",
        "trace",
    }
    operation_ids = [
        operation["operationId"]
        for path in app.openapi()["paths"].values()
        for method, operation in path.items()
        if method in OPENAPI_HTTP_METHODS
    ]
    duplicate_operation_ids = [
        operation_id
        for operation_id, count in Counter(operation_ids).items()
        if count > 1
    ]

    assert duplicate_operation_ids == []


class TestUpdateToolConfig:
    def test_valid_config_gets_saved_to_storage(
        self, authenticated_client: TestClient, monkeypatch: pytest.MonkeyPatch
    ):
        storage = get_storage(settings=get_settings())
        mock_set_tool_config = MagicMock(wraps=storage.set_tool_config)
        monkeypatch.setattr(storage, "set_tool_config", mock_set_tool_config)

        expected_tool_config = get_fake_tool_config()
        raw_response = authenticated_client.post(
            "/v1/tool/test-tool-1/config",
            content=expected_tool_config.model_dump_json(exclude_unset=True),
        )

        assert raw_response.status_code == status.HTTP_200_OK
        assert mock_set_tool_config.call_args.kwargs["config"].model_dump(
            exclude_unset=True
        ) == expected_tool_config.model_dump(exclude_unset=True)

    def test_succeeds_with_valid_config(self, authenticated_client: TestClient):
        expected_tool_config = get_fake_tool_config()
        expected_messages = ResponseMessages(
            info=["Configuration for test-tool-1 updated successfully."],
        )
        raw_response = authenticated_client.post(
            "/v1/tool/test-tool-1/config",
            content=expected_tool_config.model_dump_json(exclude_unset=True),
        )

        assert raw_response.status_code == status.HTTP_200_OK
        gotten_response = ToolConfigResponse.model_validate(raw_response.json())
        assert gotten_response.data.model_dump(
            exclude_unset=True
        ) == expected_tool_config.model_dump(exclude_unset=True)
        assert gotten_response.messages == expected_messages

    def test_succeeds_without_components(self, authenticated_client: TestClient):
        raw_response = authenticated_client.post(
            "/v1/tool/test-tool-1/config",
            json={"defaults": {"alerts": {"notify": True}}},
        )

        assert raw_response.status_code == status.HTTP_200_OK
        gotten_response = ToolConfigResponse.model_validate(raw_response.json())
        assert gotten_response.data.components == {}
        assert gotten_response.data.defaults.alerts.notify is True

    def test_fails_with_invalid_config_data(
        self,
        authenticated_client: TestClient,
    ):
        raw_response = authenticated_client.post(
            "/v1/tool/test-tool-1/config", content=""
        )
        assert raw_response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY

    def test_fails_without_auth_header(self, test_client: TestClient):
        expected_tool_config = get_fake_tool_config()
        raw_response = test_client.post(
            "/v1/tool/test-tool-1/config",
            content=expected_tool_config.model_dump_json(exclude_unset=True),
        )

        assert raw_response.status_code == status.HTTP_401_UNAUTHORIZED

    def test_fails_when_auth_header_does_not_match_tool_in_path(
        self, authenticated_client: TestClient
    ):
        raw_response = authenticated_client.post(
            "/v1/tool/another-tool/config",
            content=get_fake_tool_config().model_dump_json(exclude_unset=True),
        )

        assert raw_response.status_code == status.HTTP_401_UNAUTHORIZED
        assert raw_response.json()["messages"]["error"] == [
            "The 'x-toolforge-tool' header does not match the tool in the path"
        ]

    def test_deployment_fails_when_auth_header_does_not_match_tool_in_path(
        self, authenticated_client: TestClient
    ):
        raw_response = authenticated_client.post("/v1/tool/another-tool/deployment")

        assert raw_response.status_code == status.HTTP_401_UNAUTHORIZED
        assert raw_response.json()["messages"]["error"] == [
            "The 'x-toolforge-tool' header does not match the tool in the path"
        ]

    def test_fails_with_unknown_fields(self, authenticated_client: TestClient):
        sent_config = json.loads(
            get_fake_tool_config().model_dump_json(exclude_unset=True)
        )
        sent_config["extra_field_1"] = 1234
        sent_config["components"]["component1"]["internal_extra_field"] = 1234
        raw_response = authenticated_client.post(
            "/v1/tool/test-tool-1/config", json=sent_config
        )

        assert raw_response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
        errors = "\n".join(raw_response.json()["messages"]["error"])
        assert "extra_field_1: Extra inputs are not permitted" in errors
        assert "internal_extra_field: Extra inputs are not permitted" in errors

    def test_fails_with_both_source_and_source_url(
        self, authenticated_client: TestClient
    ):
        sent_config = json.loads(
            get_fake_tool_config().model_dump_json(exclude_unset=True)
        )
        sent_config["source_url"] = "https://example.org/toolforge.yaml"
        sent_config["source"] = {
            "repository": "https://gitlab.wikimedia.org/repos/some/repo.git",
            "ref": "main",
            "path": "toolforge.yaml",
        }
        raw_response = authenticated_client.post(
            "/v1/tool/test-tool-1/config", json=sent_config
        )

        assert raw_response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
        errors = "\n".join(raw_response.json()["messages"]["error"])
        assert "Set either `source` or the deprecated `source_url`, not both" in errors

    def test_returns_warning_with_deprecated_source_url_field(
        self, authenticated_client: TestClient, monkeypatch: pytest.MonkeyPatch
    ):
        component_config = json.loads(get_fake_tool_config().model_dump_json())
        component_config["source_url"] = "http://123.abc"

        monkeypatch.setattr(
            requests,
            "get",
            MagicMock(return_value=MagicMock(text=yaml.safe_dump(component_config))),
        )

        raw_response = authenticated_client.post(
            "/v1/tool/test-tool-1/config", json=component_config
        )

        expected_tool_config = get_fake_tool_config(source_url="http://123.abc")

        expected_messages = ResponseMessages(
            warning=[
                "`source_url: 'http://123.abc/'` is deprecated, replace with `source: { url: 'http://123.abc/' }`",
                (
                    "Files fetched from a URL can be served from a web cache, so a deploy "
                    "right after a merge may use an older version. "
                    "If the file is in a git repository, prefer using "
                    "`source: { repository: <git URL>, ref: <branch, tag or commit>, "
                    "path: <file path> }` instead, to avoid this caching behaviour."
                ),
            ],
            info=["Configuration for test-tool-1 updated successfully."],
        )

        assert raw_response.status_code == status.HTTP_200_OK
        gotten_response = ToolConfigResponse.model_validate(raw_response.json())
        assert gotten_response.data == expected_tool_config
        assert gotten_response.messages == expected_messages

    def test_fetches_config_when_source_url_passed(
        self, authenticated_client: TestClient, monkeypatch: pytest.MonkeyPatch
    ):
        expected_tool_config = get_fake_tool_config(
            source={"url": "http://idontexist.local/myconfig"}
        )

        expected_messages = ResponseMessages(
            warning=[
                (
                    "Files fetched from a URL can be served from a web cache, so a deploy "
                    "right after a merge may use an older version. "
                    "If the file is in a git repository, prefer using "
                    "`source: { repository: <git URL>, ref: <branch, tag or commit>, "
                    "path: <file path> }` instead, to avoid this caching behaviour."
                ),
            ],
            info=["Configuration for test-tool-1 updated successfully."],
        )
        sent_config_json = json.loads(
            expected_tool_config.model_dump_json(exclude_unset=True)
        )

        response_mock = MagicMock()
        response_mock.text = yaml.safe_dump(
            json.loads(expected_tool_config.model_dump_json(exclude_unset=True))
        )
        get_mock = MagicMock()
        get_mock.return_value = response_mock
        monkeypatch.setattr(requests, "get", get_mock)

        raw_response = authenticated_client.post(
            "/v1/tool/test-tool-1/config", json=sent_config_json
        )

        assert raw_response.status_code == status.HTTP_200_OK
        gotten_response = ToolConfigResponse.model_validate(raw_response.json())
        assert gotten_response.data.model_dump(
            exclude_unset=True
        ) == expected_tool_config.model_dump(exclude_unset=True)
        assert gotten_response.messages == expected_messages
        get_mock.assert_called_once()

    @pytest.mark.parametrize(
        "file_content",
        [
            # tabs can't indent YAML
            '{\n\t"name": "mediawiki/core"\n}\n',
            # impossible date
            "description: 2026-13-45\n",
        ],
    )
    def test_fails_when_source_repo_file_is_not_valid_yaml(
        self,
        authenticated_client: TestClient,
        monkeypatch: pytest.MonkeyPatch,
        file_content: str,
    ):
        get_settings().temporary_writable_directory = PosixPath("/tmp")
        sent_config = json.loads(
            get_fake_tool_config(
                source={
                    "repository": "https://gitlab-example.wikimedia.org/some-repo.git",
                    "ref": "main",
                    "path": "toolforge.yaml",
                }
            ).model_dump_json(exclude_unset=True)
        )
        subprocess_mock = MagicMock()
        subprocess_mock.return_value = subprocess.CompletedProcess(
            args=[], returncode=0, stdout=file_content, stderr=""
        )
        monkeypatch.setattr(subprocess, "run", subprocess_mock)

        raw_response = authenticated_client.post(
            "/v1/tool/test-tool-1/config", json=sent_config
        )

        assert raw_response.status_code == status.HTTP_400_BAD_REQUEST
        errors = "\n".join(raw_response.json()["messages"]["error"])
        assert "Could not load configuration" in errors

    def test_fails_with_missing_referenced_component(
        self, authenticated_client: TestClient
    ):
        config_json = {
            "components": {
                "my-component": {
                    "build": {
                        "ref": "main",
                        "repository": "https://gitlab-example.wikimedia.org/my-repo.git",
                        "use_latest_versions": False,
                    },
                    "component_type": "continuous",
                    "run": {"command": "my-command"},
                },
                "child-component": {
                    "build": {"reuse_from": "very-important"},
                    "component_type": "continuous",
                    "run": {"command": "child-command"},
                },
            },
            "config_version": "v1beta1",
        }
        raw_response = authenticated_client.post(
            "/v1/tool/test-tool-1/config", json=config_json
        )
        assert raw_response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
        assert (
            "Missing components referenced from reuse_from: very-important"
            in raw_response.json()["messages"]["error"][0]
        )

    def test_fails_with_non_authoritative_referenced_component(
        self, authenticated_client: TestClient
    ):
        config_json = {
            "components": {
                "parent-component": {
                    "build": {
                        "ref": "main",
                        "repository": "https://gitlab-example.wikimedia.org/some-repo.git",
                        "use_latest_versions": False,
                    },
                    "component_type": "continuous",
                    "run": {"command": "my-command"},
                },
                "child-component": {
                    "build": {"reuse_from": "parent-component"},
                    "component_type": "continuous",
                    "run": {"command": "child-command"},
                },
                "sub-child-component": {
                    "build": {"reuse_from": "child-component"},
                    "component_type": "continuous",
                    "run": {"command": "child-command"},
                },
            },
            "config_version": "v1beta1",
        }
        raw_response = authenticated_client.post(
            "/v1/tool/test-tool-1/config", json=config_json
        )
        assert raw_response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
        assert (
            "The following components reuse builds from components that also use reuse_from. They should point to "
            "the original components instead: child-component"
        ) in raw_response.json()["messages"]["error"][0]

    def test_returns_warning_with_the_selected_type_for_components_without_component_type(
        self, authenticated_client: TestClient
    ):
        build = {
            "repository": "https://gitlab-example.wikimedia.org/my-repo.git",
            "ref": "main",
        }
        config_json = {
            "components": {
                "my-continuous": {"build": build, "run": {"command": "my-command"}},
                "my-scheduled": {
                    "build": build,
                    "run": {"command": "my-command", "schedule": "@daily"},
                },
                "my-typed": {
                    "build": build,
                    "component_type": "continuous",
                    "run": {"command": "my-command"},
                },
            },
        }
        expected_messages = ResponseMessages(
            warning=[
                (
                    "Component my-continuous has no component_type, it will be deployed as a continuous component. \n"
                    "Add 'component_type: continuous' to the component to remove this warning."
                ),
                (
                    "Component my-scheduled has no component_type, it will be deployed as a scheduled component. \n"
                    "Add 'component_type: scheduled' to the component to remove this warning."
                ),
            ],
            info=["Configuration for test-tool-1 updated successfully."],
        )

        raw_response = authenticated_client.post(
            "/v1/tool/test-tool-1/config", json=config_json
        )

        assert raw_response.status_code == status.HTTP_200_OK
        gotten_response = ToolConfigResponse.model_validate(raw_response.json())
        assert gotten_response.messages == expected_messages

    def test_returns_warning_for_components_without_component_type_from_source_url(
        self, authenticated_client: TestClient, monkeypatch: pytest.MonkeyPatch
    ):
        fetched_config_json = {
            "components": {
                "my-continuous": {
                    "build": {
                        "repository": "https://gitlab-example.wikimedia.org/my-repo.git",
                        "ref": "main",
                    },
                    "run": {"command": "my-command"},
                },
            },
        }
        response_mock = MagicMock()
        response_mock.text = yaml.safe_dump(fetched_config_json)
        get_mock = MagicMock()
        get_mock.return_value = response_mock
        monkeypatch.setattr(requests, "get", get_mock)
        expected_messages = ResponseMessages(
            warning=[
                (
                    "Component my-continuous has no component_type, it will be deployed as a continuous component. \n"
                    "Add 'component_type: continuous' to the component to remove this warning."
                ),
                (
                    "`source_url: 'http://idontexist.local/myconfig'` is deprecated, "
                    "replace with `source: { url: 'http://idontexist.local/myconfig' }`"
                ),
                (
                    "Files fetched from a URL can be served from a web cache, so a deploy "
                    "right after a merge may use an older version. "
                    "If the file is in a git repository, prefer using "
                    "`source: { repository: <git URL>, ref: <branch, tag or commit>, "
                    "path: <file path> }` instead, to avoid this caching behaviour."
                ),
            ],
            info=["Configuration for test-tool-1 updated successfully."],
        )

        raw_response = authenticated_client.post(
            "/v1/tool/test-tool-1/config",
            json={"source_url": "http://idontexist.local/myconfig"},
        )

        assert raw_response.status_code == status.HTTP_200_OK
        gotten_response = ToolConfigResponse.model_validate(raw_response.json())
        assert gotten_response.messages == expected_messages

    def test_returns_warning_for_config_version_v1beta1(
        self, authenticated_client: TestClient
    ):
        tool_config = get_fake_tool_config(config_version="v1beta1")
        expected_messages = ResponseMessages(
            warning=[
                (
                    "config_version v1beta1 is deprecated.\n"
                    "Change it to 'config_version: v1' to remove this warning."
                ),
            ],
            info=["Configuration for test-tool-1 updated successfully."],
        )

        raw_response = authenticated_client.post(
            "/v1/tool/test-tool-1/config",
            content=tool_config.model_dump_json(exclude_unset=True),
        )

        assert raw_response.status_code == status.HTTP_200_OK
        gotten_response = ToolConfigResponse.model_validate(raw_response.json())
        assert gotten_response.messages == expected_messages


class TestGetToolConfig:
    def test_returns_not_found_when_tool_does_not_exist(
        self,
        authenticated_client: TestClient,
    ):
        raw_response = authenticated_client.get(
            "/v1/tool/idontexist/config",
            headers={"x-toolforge-tool": "idontexist"},
        )

        assert raw_response.status_code == status.HTTP_404_NOT_FOUND

    def test_retrieves_the_set_config(self, authenticated_client: TestClient):
        create_tool_config(authenticated_client)
        expected_response = ToolConfigResponse(
            messages=ResponseMessages(),
            data=ToolConfig.model_validate(
                get_fake_tool_config().model_dump(exclude_unset=True)
            ),
        ).model_dump(exclude_unset=True, mode="json")

        response = authenticated_client.get("/v1/tool/test-tool-1/config")
        assert response.status_code == status.HTTP_200_OK

        gotten_response = response.json()

        assert gotten_response == expected_response

        delete_tool_config(authenticated_client)


class TestCreateDeployment:
    def test_deployments_created_before_description_support_remain_valid(self):
        deployment = Deployment.model_validate(
            {
                "deploy_id": "legacy-deployment",
                "creation_time": "20260809-120000",
                "builds": {},
                "runs": {},
            }
        )

        assert deployment.description == ""

    def test_notifies_created_with_user_name(
        self,
        authenticated_client: TestClient,
        fake_toolforge_client: MagicMock,
        notify_mock: MagicMock,
    ):
        create_tool_config(client=authenticated_client)

        response = authenticated_client.post(
            "/v1/tool/test-tool-1/deployment",
            headers={"x-toolforge-user": "some-user"},
        )

        assert response.status_code == status.HTTP_200_OK
        event = notify_mock.call_args_list[0].kwargs["event"]
        assert isinstance(event, DeploymentCreated)
        assert event.deployment_id == response.json()["data"]["deploy_id"]
        assert event.user_name == "some-user"

    def test_fails_without_auth_header(self, test_client: TestClient):
        raw_response = test_client.post("/v1/tool/test-tool-1/deployment")

        assert raw_response.status_code == status.HTTP_401_UNAUTHORIZED

    def test_fails_if_tool_has_no_config(self, authenticated_client: TestClient):
        raw_response = authenticated_client.get("/v1/tool/test-tool-1/config")
        assert raw_response.status_code == status.HTTP_404_NOT_FOUND

        raw_response = authenticated_client.post("/v1/tool/test-tool-1/deployment")

        assert raw_response.status_code == status.HTTP_404_NOT_FOUND

    def test_fails_if_config_has_no_components(self, authenticated_client: TestClient):
        raw_response = authenticated_client.post(
            "/v1/tool/test-tool-1/config",
            json={"defaults": {"alerts": {"notify": True}}},
        )
        assert raw_response.status_code == status.HTTP_200_OK

        raw_response = authenticated_client.post("/v1/tool/test-tool-1/deployment")

        assert raw_response.status_code == status.HTTP_400_BAD_REQUEST
        assert raw_response.json()["messages"]["error"] == [
            "Nothing to deploy: the tool config has no components."
        ]
        assert (
            authenticated_client.get("/v1/tool/test-tool-1/deployment").json()["data"][
                "deployments"
            ]
            == []
        )

    def test_returns_not_found_when_tool_does_not_exist(
        self,
        authenticated_client: TestClient,
    ):
        raw_response = authenticated_client.post(
            "/v1/tool/idontexist/deployment",
            headers={"x-toolforge-tool": "idontexist"},
        )

        assert raw_response.status_code == status.HTTP_404_NOT_FOUND

    def test_deployment_gets_saved_to_storage_with_valid_config(
        self,
        monkeypatch: pytest.MonkeyPatch,
        fake_toolforge_client: MagicMock,
        storage_k8s_cli: MagicMock,
    ):
        my_settings = Settings(runtime_type="toolforge", storage_type="kubernetes")
        my_app = create_app(settings=my_settings)
        my_client = TestClient(my_app)
        my_client.headers.update({"x-toolforge-tool": "test-tool-1"})
        k8s_storage = inner_get_storage(settings=my_settings, rebuild_storage=True)
        monkeypatch.setattr(k8s_storage, "k8s", storage_k8s_cli)

        expected_k8s_config = {
            "config_version": "v1",
            "components": {
                "component1": {
                    "build": {
                        "repository": "https://gitlab.wikimedia.org/toolforge-repos/sample-static-buildpack-app",
                        "ref": "main",
                    },
                    "run": {
                        "command": "some command",
                        "cpu": "0.5",
                        "filelog": False,
                        "memory": "256Mi",
                        "mount": "none",
                        "port": 8080,
                        "publish": "/",
                        "replicas": 2,
                        "health_check_http": "/health",
                    },
                    "component_type": "continuous",
                }
            },
        }

        fake_toolforge_client.post.return_value = {
            "new_build": {"name": "new-build-id"}
        }
        fake_toolforge_client.get.return_value = {
            "build": {
                "status": BuildsBuildStatus.BUILD_SUCCESS.value,
                "destination_image": "tool-test-tool-1/component1:latest@sha256:abc123",
            }
        }
        fake_toolforge_client.patch.return_value = JobsJobResponse().model_dump()
        tool_config = get_fake_tool_config()
        monkeypatch.setattr(
            k8s_storage, "get_tool_config", lambda *args, **kwargs: tool_config
        )
        monkeypatch.setattr(
            k8s_storage, "get_deploy_token", lambda *args, **kwargs: "idontmatter"
        )
        monkeypatch.setattr(
            k8s_storage,
            "update_deployment",
            MagicMock(spec=k8s_storage.update_deployment),
        )

        description = "Deploy T401993: persist deployment context"
        response = my_client.post(
            "/v1/tool/test-tool-1/deployment",
            json={"description": description},
        )
        assert response.status_code == status.HTTP_200_OK

        gotten_k8s_deployment = (
            storage_k8s_cli.create_namespaced_custom_object.call_args.kwargs["body"]
        )["spec"]

        assert gotten_k8s_deployment["description"] == description
        assert gotten_k8s_deployment["tool_config"] == expected_k8s_config

    def test_creates_and_returns_the_new_deployment_of_source_built_component_using_header_auth(
        self, authenticated_client: TestClient, fake_toolforge_client: MagicMock
    ):
        create_tool_config(authenticated_client)
        fake_toolforge_client.post.return_value = {
            "new_build": {"name": "new-build-id"}
        }
        fake_toolforge_client.get.return_value = {
            "build": {
                "status": BuildsBuildStatus.BUILD_SUCCESS.value,
                "destination_image": "tool-test-tool-1/component1:latest@sha256:abc123",
            }
        }
        fake_toolforge_client.patch.return_value = JobsJobResponse().model_dump()

        description = 'Deploy T401993: ship the "café" update'
        response = authenticated_client.post(
            "/v1/tool/test-tool-1/deployment",
            json={"description": description},
        )
        assert response.status_code == status.HTTP_200_OK

        expected_deployment = ToolDeploymentResponse.model_validate(response.json())
        assert expected_deployment.data.description == description
        expected_deployment.data.status = DeploymentState.successful
        expected_deployment.data.long_status = ANY
        expected_deployment.data.builds[
            "component1"
        ].build_status = DeploymentBuildState.successful
        expected_deployment.data.builds["component1"].build_id = "new-build-id"
        expected_deployment.data.builds[
            "component1"
        ].build_image = "tool-test-tool-1/component1:latest@sha256:abc123"
        expected_deployment.data.builds[
            "component1"
        ].build_long_status = (
            "You can see the logs with `toolforge build logs new-build-id`"
        )
        expected_deployment.data.runs[
            "component1"
        ].run_status = DeploymentRunState.successful
        expected_deployment.data.runs["component1"].run_long_status = ANY

        response = authenticated_client.get(
            f"/v1/tool/test-tool-1/deployment/{expected_deployment.data.deploy_id}"
        )

        assert response.status_code == status.HTTP_200_OK
        gotten_deployment = ToolDeploymentResponse.model_validate(response.json())
        # we kinda ignore the messages
        assert expected_deployment.data.model_dump(
            exclude_unset=True
        ) == gotten_deployment.data.model_dump(exclude_unset=True)

        fake_toolforge_client.patch.assert_called_once_with(
            "/jobs/v1/tool/test-tool-1/jobs/",
            json={
                "job_type": "continuous",
                "cmd": "some command",
                "cpu": "0.5",
                "filelog": False,
                "health_check": {"path": "/health", "type": "http"},
                "imagename": "tool-test-tool-1/component1:latest@sha256:abc123",
                "memory": "256Mi",
                "name": "component1",
                "port": 8080,
                "publish": "/",
                "replicas": 2,
                "mount": "none",
            },
            verify=True,
        )

    @pytest.mark.asyncio
    async def test_creates_and_returns_the_new_deployment_of_source_built_component_using_token(
        self,
        authenticated_client: TestClient,
        fake_toolforge_client: MagicMock,
        app: FastAPI,
    ):
        create_tool_config(authenticated_client)
        token_response = create_deploy_token(authenticated_client)
        token = str(token_response.data.token)
        fake_toolforge_client.post.return_value = {
            "new_build": {"name": "new-build-id"}
        }
        fake_toolforge_client.get.return_value = {
            "build": {
                "status": BuildsBuildStatus.BUILD_SUCCESS.value,
                "destination_image": "tool-test-tool-1/component1:latest",
            }
        }
        fake_toolforge_client.patch.return_value = JobsJobResponse().model_dump()
        unauthed_client = TestClient(app)

        description = "Deploy commit ab12de34 after T401993"
        response = unauthed_client.post(
            "/v1/tool/test-tool-1/deployment",
            params={"token": token},
            json={"description": description},
        )
        assert response.status_code == status.HTTP_200_OK

        expected_deployment = ToolDeploymentResponse.model_validate(response.json())
        assert expected_deployment.data.description == description
        expected_deployment.data.status = DeploymentState.successful
        expected_deployment.data.long_status = ANY
        expected_deployment.data.builds[
            "component1"
        ].build_status = DeploymentBuildState.successful
        expected_deployment.data.builds["component1"].build_id = "new-build-id"
        expected_deployment.data.builds[
            "component1"
        ].build_image = "tool-test-tool-1/component1:latest"
        expected_deployment.data.builds[
            "component1"
        ].build_long_status = (
            "You can see the logs with `toolforge build logs new-build-id`"
        )
        expected_deployment.data.runs[
            "component1"
        ].run_status = DeploymentRunState.successful
        expected_deployment.data.runs["component1"].run_long_status = ANY

        response = authenticated_client.get(
            f"/v1/tool/test-tool-1/deployment/{expected_deployment.data.deploy_id}"
        )

        assert response.status_code == status.HTTP_200_OK
        gotten_deployment = ToolDeploymentResponse.model_validate(response.json())
        # we kinda ignore the messages
        assert expected_deployment.data.model_dump(
            exclude_unset=True
        ) == gotten_deployment.data.model_dump(exclude_unset=True)

        fake_toolforge_client.patch.assert_called_once_with(
            "/jobs/v1/tool/test-tool-1/jobs/",
            json={
                "job_type": "continuous",
                "cmd": "some command",
                "cpu": "0.5",
                "filelog": False,
                "health_check": {"path": "/health", "type": "http"},
                "imagename": "tool-test-tool-1/component1:latest",
                "memory": "256Mi",
                "name": "component1",
                "port": 8080,
                "publish": "/",
                "replicas": 2,
                "mount": "none",
            },
            verify=True,
        )

    def test_creates_and_returns_the_new_deployment_of_source_build_job(
        self, authenticated_client: TestClient, fake_toolforge_client: MagicMock
    ):
        fake_toolforge_client.post.return_value = {
            "new_build": {"name": "new-build-id"}
        }
        fake_toolforge_client.get.return_value = {
            "build": {
                "status": BuildsBuildStatus.BUILD_SUCCESS.value,
                "destination_image": "tool-test-tool-1/component1:latest",
            }
        }
        fake_toolforge_client.patch.return_value = JobsJobResponse().model_dump()
        my_tool_config = get_fake_tool_config(
            build={
                "repository": "https://gitlab-example.wikimedia.org/some-repo.git",
                "ref": "some_ref",
            }
        )
        response = authenticated_client.post(
            "/v1/tool/test-tool-1/config",
            content=my_tool_config.model_dump_json(exclude_unset=True),
        )
        response.raise_for_status()

        response = authenticated_client.post("/v1/tool/test-tool-1/deployment")
        response.raise_for_status()

        expected_deployment = ToolDeploymentResponse.model_validate(response.json())
        expected_deployment.data.status = DeploymentState.successful
        expected_deployment.data.long_status = ANY
        expected_deployment.data.builds[
            "component1"
        ].build_status = DeploymentBuildState.successful
        expected_deployment.data.builds["component1"].build_id = "new-build-id"
        expected_deployment.data.builds[
            "component1"
        ].build_image = "tool-test-tool-1/component1:latest"
        expected_deployment.data.builds[
            "component1"
        ].build_long_status = (
            "You can see the logs with `toolforge build logs new-build-id`"
        )
        expected_deployment.data.runs[
            "component1"
        ].run_status = DeploymentRunState.successful
        expected_deployment.data.runs["component1"].run_long_status = ANY

        response = authenticated_client.get(
            f"/v1/tool/test-tool-1/deployment/{expected_deployment.data.deploy_id}"
        )

        assert response.status_code == status.HTTP_200_OK
        gotten_deployment = ToolDeploymentResponse.model_validate(response.json())
        # we kinda ignore the messages
        assert expected_deployment.data.model_dump(
            exclude_unset=True
        ) == gotten_deployment.data.model_dump(exclude_unset=True)

        fake_toolforge_client.patch.assert_called_once_with(
            "/jobs/v1/tool/test-tool-1/jobs/",
            json={
                "job_type": "continuous",
                "cmd": "some command",
                "cpu": "0.5",
                "filelog": False,
                "health_check": {"path": "/health", "type": "http"},
                "imagename": "tool-test-tool-1/component1:latest",
                "memory": "256Mi",
                "name": "component1",
                "port": 8080,
                "publish": "/",
                "replicas": 2,
                "mount": "none",
            },
            verify=True,
        )

    def test_returns_denied_for_bad_token(
        self,
        authenticated_client: TestClient,
        app: FastAPI,
    ):
        create_tool_config(authenticated_client)
        token_response = create_deploy_token(authenticated_client)
        token = str(token_response.data.token)

        unauthed_client = TestClient(app)

        response = unauthed_client.post(
            f"/v1/tool/test-tool-1/deployment?token={token}withextrastuff"
        )
        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    def test_returns_conflict_when_trying_to_run_many_deployments_in_parallel(
        self,
        authenticated_client: TestClient,
        fake_toolforge_client: MagicMock,
        monkeypatch: pytest.MonkeyPatch,
    ):
        settings = get_settings()
        fake_toolforge_client.post.return_value = {
            "new_build": {"name": "new-build-id"}
        }
        fake_toolforge_client.get.return_value = {"build": {"status": "BUILD_RUNNING"}}
        my_tool_config = get_fake_tool_config(
            build={
                "repository": "https://gitlab-example.wikimedia.org/some-repo.git",
                "ref": "some_ref",
            }
        )
        response = authenticated_client.post(
            "/v1/tool/test-tool-1/config",
            content=my_tool_config.model_dump_json(exclude_unset=True),
        )
        # as the deployment will never be ending, and during tests there's no real background tasks, we mock it so it
        # returns keeping the deployment pending
        monkeypatch.setattr(BackgroundTasks, "add_task", MagicMock())
        response.raise_for_status()
        for _ in range(settings.max_parallel_deployments):
            response = authenticated_client.post("/v1/tool/test-tool-1/deployment")
            response.raise_for_status()

        # one more should break
        response = authenticated_client.post("/v1/tool/test-tool-1/deployment")

        assert response.status_code == status.HTTP_409_CONFLICT

    def test_fetches_config_when_source_url_passed(
        self,
        authenticated_client: TestClient,
        monkeypatch: pytest.MonkeyPatch,
        fake_toolforge_client: MagicMock,
    ):
        fake_toolforge_client.post.return_value = {
            "new_build": {"name": "new-build-id"}
        }
        fake_toolforge_client.get.return_value = {
            "build": {
                "status": BuildsBuildStatus.BUILD_SUCCESS.value,
                "destination_image": "tool-test-tool-1/component1:latest",
            }
        }
        fake_toolforge_client.patch.return_value = JobsJobResponse().model_dump()
        my_tool_config = get_fake_tool_config(
            source_url="http://idontexist.local/myconfig",
            build={
                "repository": "https://gitlab-example.wikimedia.org/some-repo.git",
                "ref": "some_ref",
            },
        )
        response_mock = MagicMock()
        response_mock.text = yaml.safe_dump(
            json.loads(my_tool_config.model_dump_json(exclude_unset=True))
        )
        get_mock = MagicMock()
        get_mock.return_value = response_mock
        monkeypatch.setattr(requests, "get", get_mock)
        response = authenticated_client.post(
            "/v1/tool/test-tool-1/config",
            content=my_tool_config.model_dump_json(exclude_unset=True),
        )
        response.raise_for_status()
        get_mock.assert_called_once()
        get_mock.reset_mock()

        response = authenticated_client.post("/v1/tool/test-tool-1/deployment")
        response.raise_for_status()

        get_mock.assert_called_once()

    def test_fetches_config_when_source_repo_passed(
        self,
        authenticated_client: TestClient,
        monkeypatch: pytest.MonkeyPatch,
        fake_toolforge_client: MagicMock,
    ):
        # This is global...
        settings = get_settings()

        # Container gets a very specific path as the root fs is read only, we need that path to exist in the test env
        # Rather than start creating random things, just use the 'normal' path
        settings.temporary_writable_directory = PosixPath("/tmp")

        fake_toolforge_client.post.return_value = {
            "new_build": {"name": "new-build-id"}
        }
        fake_toolforge_client.get.return_value = {
            "build": {"status": BuildsBuildStatus.BUILD_SUCCESS.value}
        }
        fake_toolforge_client.patch.return_value = JobsJobResponse(
            job=get_defined_job(), messages=None
        ).model_dump()
        my_tool_config = get_fake_tool_config(
            source={
                "repository": "https://gitlab-example.wikimedia.org/some-repo.git",
                "ref": "main",
                "path": "toolforge.yaml",
            },
            build={
                "repository": "https://gitlab-example.wikimedia.org/some-repo.git",
                "ref": "some_ref",
            },
        )

        subprocess_mock = MagicMock()
        subprocess_mock.return_value = subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout=yaml.safe_dump(json.loads(my_tool_config.model_dump_json())),
            stderr="",
        )
        monkeypatch.setattr(subprocess, "run", subprocess_mock)

        response = authenticated_client.post(
            "/v1/tool/test-tool-1/config", content=my_tool_config.model_dump_json()
        )
        response.raise_for_status()
        subprocess_mock.assert_called()
        subprocess_mock.reset_mock()

        response = authenticated_client.post("/v1/tool/test-tool-1/deployment")
        response.raise_for_status()

        subprocess_mock.assert_called()


class TestDeleteDeployment:
    def test_returns_not_found_when_the_tool_does_not_exist(
        self, authenticated_client: TestClient
    ):
        response = authenticated_client.delete(
            "/v1/tool/idontexist/deployment/idontexist",
            headers={"x-toolforge-tool": "idontexist"},
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_returns_not_found_when_the_deployment_does_not_exist(
        self, authenticated_client: TestClient
    ):
        create_tool_config(authenticated_client)

        response = authenticated_client.delete(
            "/v1/tool/test-tool-1/deployment/idontexist"
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_deletes_the_deployment_when_it_exists(
        self, authenticated_client: TestClient, fake_toolforge_client: MagicMock
    ):
        create_tool_config(authenticated_client)
        deployment_response = create_tool_deployment(authenticated_client)

        delete_response = authenticated_client.delete(
            f"/v1/tool/test-tool-1/deployment/{deployment_response.data.deploy_id}"
        )
        assert delete_response.status_code == status.HTTP_200_OK


class TestDeleteToolConfig:
    def test_fails_when_config_does_not_exist(
        self,
        authenticated_client: TestClient,
    ):
        response = authenticated_client.delete(
            "/v1/tool/nonexistent-tool/config",
            headers={"x-toolforge-tool": "nonexistent-tool"},
        )

        assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
        json_response = response.json()
        assert "data" not in json_response
        assert (
            "No configuration found for tool: nonexistent-tool"
            in json_response["messages"]["error"]
        )

    def test_succeeds_when_config_exists(
        self,
        authenticated_client: TestClient,
    ):
        my_tool_config = create_tool_config(authenticated_client)

        response = authenticated_client.delete("/v1/tool/test-tool-1/config")

        assert response.status_code == status.HTTP_200_OK
        gotten_response = ToolConfigResponse.model_validate(response.json())
        assert gotten_response.data == my_tool_config.data
        assert gotten_response.messages != []

        response = authenticated_client.get("/v1/tool/test-tool-1/config")
        assert response.status_code == status.HTTP_404_NOT_FOUND


class TestGetDeployToken:
    def test_fails_without_auth_header(self, test_client: TestClient):
        raw_response = test_client.get("/v1/tool/test-tool-1/deployment/token")

        assert raw_response.status_code == status.HTTP_401_UNAUTHORIZED

    def test_returns_not_found_when_token_does_not_exist(
        self, authenticated_client: TestClient
    ):
        raw_response = authenticated_client.get(
            "/v1/tool/test-tool-no-token/deployment/token",
            headers={"x-toolforge-tool": "test-tool-no-token"},
        )

        assert raw_response.status_code == status.HTTP_404_NOT_FOUND

    def test_returns_the_token_when_it_exists(self, authenticated_client: TestClient):
        create_deploy_token(authenticated_client)

        get_response = authenticated_client.get("/v1/tool/test-tool-1/deployment/token")
        assert get_response.status_code == status.HTTP_200_OK

        delete_deploy_token(authenticated_client)


class TestCreateDeployToken:
    def test_fails_without_auth_header(self, test_client: TestClient):
        raw_response = test_client.post("/v1/tool/test-tool-1/deployment/token")
        assert raw_response.status_code == status.HTTP_401_UNAUTHORIZED

    def test_fails_when_token_already_exists(self, authenticated_client: TestClient):
        create_deploy_token(authenticated_client)
        second_response = authenticated_client.post(
            "/v1/tool/test-tool-1/deployment/token"
        )
        assert second_response.status_code == status.HTTP_409_CONFLICT
        delete_deploy_token(authenticated_client)

    def test_returns_500_on_any_other_exception(
        self, authenticated_client: TestClient, monkeypatch: pytest.MonkeyPatch
    ):
        def mock_get_deploy_token(self, tool_name: str):
            raise Exception("generic exception")  # noqa: TRY002

        monkeypatch.setattr(MockStorage, "get_deploy_token", mock_get_deploy_token)

        raw_response = authenticated_client.post(
            "/v1/tool/test-tool-1/deployment/token"
        )

        assert raw_response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR

    def test_creates_new_token(self, authenticated_client: TestClient):
        create_response = create_deploy_token(authenticated_client)
        get_response = get_deploy_token(authenticated_client)
        assert create_response.data.token == get_response.data.token
        assert isinstance(create_response.data.token, UUID)
        delete_deploy_token(authenticated_client)


class TestUpdateDeployToken:
    def test_fails_without_auth_header(self, test_client: TestClient):
        raw_response = test_client.put("/v1/tool/test-tool-1/deployment/token")
        assert raw_response.status_code == status.HTTP_401_UNAUTHORIZED

    def test_fails_when_no_token_exists(self, authenticated_client: TestClient):
        delete_deploy_token(authenticated_client)
        raw_response = authenticated_client.put("/v1/tool/test-tool-1/deployment/token")
        assert raw_response.status_code == status.HTTP_404_NOT_FOUND

    def test_updates_existing_token(self, authenticated_client: TestClient):
        original_token = create_deploy_token(authenticated_client)
        update_response = authenticated_client.put(
            "/v1/tool/test-tool-1/deployment/token"
        )
        assert update_response.status_code == status.HTTP_200_OK
        update_data = DeployTokenResponse.model_validate(update_response.json())

        assert isinstance(update_data.data.token, UUID)
        assert update_data.data.token != original_token.data.token

        get_data = get_deploy_token(authenticated_client)
        assert get_data.data.token == update_data.data.token

        delete_deploy_token(authenticated_client)


class TestDeleteDeployToken:
    def test_fails_without_auth_header(self, test_client: TestClient):
        raw_response = test_client.delete("/v1/tool/test-tool-1/deployment/token")

        assert raw_response.status_code == status.HTTP_401_UNAUTHORIZED

    def test_returns_not_found_when_tool_does_not_exist(
        self, authenticated_client: TestClient
    ):
        raw_response = authenticated_client.delete(
            "/v1/tool/idontexist/deployment/token",
            headers={"x-toolforge-tool": "idontexist"},
        )

        assert raw_response.status_code == status.HTTP_404_NOT_FOUND

    def test_returns_not_found_when_token_does_not_exist(
        self, authenticated_client: TestClient
    ):
        expected_tool_config = get_fake_tool_config()
        raw_response = authenticated_client.post(
            "/v1/tool/test-tool-1/config",
            content=expected_tool_config.model_dump_json(exclude_unset=True),
        )

        assert raw_response.status_code == status.HTTP_200_OK
        token_response = authenticated_client.delete(
            "/v1/tool/test-tool-1/deployment/token"
        )
        assert token_response.status_code == status.HTTP_404_NOT_FOUND

    def test_deletes_the_token_when_it_exists(self, authenticated_client: TestClient):
        create_response = create_deploy_token(authenticated_client)
        creation_data = DeployTokenResponse.model_validate(create_response)

        delete_response = authenticated_client.delete(
            "/v1/tool/test-tool-1/deployment/token"
        )
        assert delete_response.status_code == status.HTTP_200_OK
        deletion_data = DeployTokenResponse.model_validate(delete_response.json())
        assert deletion_data.data.token == creation_data.data.token

        get_response = authenticated_client.get("/v1/tool/test-tool-1/deployment/token")
        assert get_response.status_code == status.HTTP_404_NOT_FOUND


class TestListDeployments:
    def test_returns_empty_list_when_the_tool_does_not_exist(
        self, authenticated_client: TestClient
    ):
        response = authenticated_client.get(
            "/v1/tool/idontexist/deployment",
            headers={"x-toolforge-tool": "idontexist"},
        )
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["data"]["deployments"] == []

    def test_returns_empty_list_when_tool_exists_but_has_no_deployments(
        self, authenticated_client: TestClient
    ):
        create_tool_config(authenticated_client)

        response = authenticated_client.get("/v1/tool/test-tool-1/deployment")
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["data"]["deployments"] == []

    def test_returns_single_deployment_when_one_exists(
        self, authenticated_client: TestClient, fake_toolforge_client: MagicMock
    ):
        create_tool_config(authenticated_client)
        fake_toolforge_client.post.return_value = {
            "new_build": {"name": "new-build-id"}
        }
        fake_toolforge_client.get.return_value = {
            "build": {
                "status": BuildsBuildStatus.BUILD_SUCCESS.value,
                "destination_image": "tool-test-tool-1/component1:latest",
            }
        }
        fake_toolforge_client.patch.return_value = JobsJobResponse().model_dump()
        deployment_response = create_tool_deployment(authenticated_client)
        expected_deployment = deployment_response.data
        expected_deployment.status = DeploymentState.successful
        expected_deployment.long_status = ANY
        expected_deployment.builds[
            "component1"
        ].build_status = DeploymentBuildState.successful
        expected_deployment.builds["component1"].build_id = "new-build-id"
        expected_deployment.builds[
            "component1"
        ].build_image = "tool-test-tool-1/component1:latest"
        expected_deployment.builds[
            "component1"
        ].build_long_status = (
            "You can see the logs with `toolforge build logs new-build-id`"
        )
        expected_deployment.runs[
            "component1"
        ].run_status = DeploymentRunState.successful
        expected_deployment.runs["component1"].run_long_status = ANY

        response = authenticated_client.get("/v1/tool/test-tool-1/deployment")
        assert response.status_code == status.HTTP_200_OK

        gotten_deployments = response.json()
        assert "data" in gotten_deployments
        assert "deployments" in gotten_deployments["data"]
        assert len(gotten_deployments["data"]["deployments"]) == 1
        assert (
            Deployment.model_validate(gotten_deployments["data"]["deployments"][0])
            == expected_deployment
        )

    def test_returns_multiple_deployments_when_they_exist(
        self, authenticated_client: TestClient, fake_toolforge_client: MagicMock
    ):
        create_tool_config(authenticated_client)
        first_deployment = create_tool_deployment(authenticated_client)
        second_deployment = create_tool_deployment(authenticated_client)

        response = authenticated_client.get("/v1/tool/test-tool-1/deployment")
        assert response.status_code == status.HTTP_200_OK

        deployments = response.json()
        assert "data" in deployments
        assert "deployments" in deployments["data"]
        assert len(deployments["data"]["deployments"]) == 2
        deployment_ids = {
            dep["deploy_id"] for dep in deployments["data"]["deployments"]
        }
        assert deployment_ids == {
            first_deployment.data.deploy_id,
            second_deployment.data.deploy_id,
        }

    def test_returns_one_deployment_when_there_are_multiple_deployments(
        self, authenticated_client: TestClient, fake_toolforge_client: MagicMock
    ):
        create_tool_config(authenticated_client)
        first_deployment = create_tool_deployment(authenticated_client)
        response = authenticated_client.get("/v1/tool/test-tool-1/deployment/latest")
        assert response.status_code == status.HTTP_200_OK

        latest_deployment = response.json()
        assert "data" in latest_deployment
        assert latest_deployment["data"]["deploy_id"] == first_deployment.data.deploy_id

        second_deployment = create_tool_deployment(authenticated_client)

        response = authenticated_client.get("/v1/tool/test-tool-1/deployment/latest")
        assert response.status_code == status.HTTP_200_OK

        latest_deployment = response.json()
        assert "data" in latest_deployment
        assert (
            latest_deployment["data"]["deploy_id"] == second_deployment.data.deploy_id
        )


class TestBuildComponents:
    def test_builds_one_component_when_its_source_build(
        self, authenticated_client: TestClient, fake_toolforge_client: MagicMock
    ):
        fake_toolforge_client.post.return_value = {
            "new_build": {"name": "new-build-id"}
        }
        fake_toolforge_client.get.return_value = {
            "build": {
                "status": BuildsBuildStatus.BUILD_SUCCESS.value,
                "destination_image": "tool-test-tool-1/component1:latest",
            }
        }
        my_tool_config = get_fake_tool_config(
            build={
                "repository": "https://gitlab-example.wikimedia.org/some-repo.git",
                "ref": "some_ref",
            },
        )
        response = authenticated_client.post(
            "/v1/tool/test-tool-1/config",
            content=my_tool_config.model_dump_json(exclude_unset=True),
        )
        response.raise_for_status()

        fake_toolforge_client.patch.return_value = JobsJobResponse().model_dump()
        response = authenticated_client.post("/v1/tool/test-tool-1/deployment")
        response.raise_for_status()

        expected_deployment = ToolDeploymentResponse.model_validate(response.json())
        expected_deployment.data.status = DeploymentState.successful
        expected_deployment.data.long_status = ANY
        expected_deployment.data.builds[
            "component1"
        ].build_status = DeploymentBuildState.successful
        expected_deployment.data.builds["component1"].build_id = "new-build-id"
        expected_deployment.data.builds[
            "component1"
        ].build_image = "tool-test-tool-1/component1:latest"
        expected_deployment.data.builds[
            "component1"
        ].build_long_status = (
            "You can see the logs with `toolforge build logs new-build-id`"
        )
        expected_deployment.data.runs[
            "component1"
        ].run_status = DeploymentRunState.successful
        expected_deployment.data.runs["component1"].run_long_status = ANY

        response = authenticated_client.get(
            f"/v1/tool/test-tool-1/deployment/{expected_deployment.data.deploy_id}"
        )

        assert response.status_code == status.HTTP_200_OK
        gotten_deployment = ToolDeploymentResponse.model_validate(response.json())
        # we kinda ignore the messages
        assert expected_deployment.data == gotten_deployment.data

        expected_payload = {
            "job_type": "continuous",
            "cmd": "some command",
            "cpu": "0.5",
            "filelog": False,
            "health_check": {"path": "/health", "type": "http"},
            "imagename": "tool-test-tool-1/component1:latest",
            "memory": "256Mi",
            "name": "component1",
            "port": 8080,
            "publish": "/",
            "replicas": 2,
            "mount": "none",
        }
        fake_toolforge_client.patch.assert_called_once_with(
            "/jobs/v1/tool/test-tool-1/jobs/",
            json=expected_payload,
            verify=True,
        )


class TestGenerateConfig:
    def test_generates_for_two_continuous_jobs(
        self, authenticated_client: TestClient, monkeypatch: pytest.MonkeyPatch
    ):
        runtime = get_runtime(settings=get_settings())
        jobs = [
            get_defined_job(
                name="job1",
                health_check=JobsScriptHealthCheck(
                    script="test -e /tmp/everything_ok", type="script"
                ),
                image="job1-image",
            ),
            get_defined_job(
                name="job2",
                health_check=JobsHttpHealthCheck(path="/healthz", type="http"),
                port=1234,
                port_protocol="tcp",
                publish="/",
                image="job2-image",
            ),
        ]
        monkeypatch.setattr(
            target=runtime, name="get_jobs", value=lambda *args, **kwargs: jobs
        )
        builds = [
            BuildsBuild(
                destination_image=jobs[0].image,
                parameters=BuildsBuildParameters(
                    source_url="https://some.source/url",
                    ref="some-ref",
                    # this has to be the same name as the job name
                    image_name="job1",
                ),
            ),
            BuildsBuild(
                destination_image=jobs[1].image,
                parameters=BuildsBuildParameters(
                    source_url="https://some.source/url",
                    # this has to be the same name as the job name
                    image_name="job2",
                ),
            ),
        ]
        monkeypatch.setattr(
            target=runtime, name="get_builds", value=lambda *args, **kwargs: builds
        )

        expected_config = ToolConfigResponse(
            data=ToolConfig(
                components={
                    "job1": ContinuousComponentInfo(
                        build=SourceBuildInfo(
                            repository=AnyGitUrl("https://some.source/url"),
                            ref="some-ref",
                        ),
                        run=ContinuousRunInfo(
                            command=jobs[0].cmd,
                            health_check_script="test -e /tmp/everything_ok",
                        ),
                    ),
                    "job2": ContinuousComponentInfo(
                        component_type="continuous",
                        build=SourceBuildInfo(
                            repository=AnyGitUrl("https://some.source/url"), ref="HEAD"
                        ),
                        run=ContinuousRunInfo(
                            command=jobs[0].cmd,
                            health_check_http="/healthz",
                            port=1234,
                            port_protocol="tcp",
                            publish="/",
                        ),
                    ),
                }
            ),
            messages=ResponseMessages(
                info=[],
                warning=[
                    "Note that this config is an autogenerated example, please double check and validate before using it"
                ],
                error=[],
            ),
        )

        raw_response = authenticated_client.get("/v1/tool/test-tool-1/config/generate")
        parsed_response = ToolConfigResponse.model_validate(raw_response.json())

        assert parsed_response.data == expected_config.data
        assert parsed_response.messages == expected_config.messages
        assert [
            component["component_type"]
            for component in raw_response.json()["data"]["components"].values()
        ] == ["continuous", "continuous"]

    def test_generates_for_a_webservice_job(
        self, authenticated_client: TestClient, monkeypatch: pytest.MonkeyPatch
    ):
        runtime = get_runtime(settings=get_settings())
        jobs = [
            get_defined_webservice_job(
                name="my-webservice",
                image="my-webservice-image",
                imagename="my-webservice",
            ),
        ]
        monkeypatch.setattr(
            target=runtime, name="get_jobs", value=lambda *args, **kwargs: jobs
        )
        builds = [
            BuildsBuild(
                destination_image=jobs[0].image,
                parameters=BuildsBuildParameters(
                    source_url="https://some.source/url",
                    ref="some-ref",
                    # this has to be the same name as the job name
                    image_name="my-webservice",
                ),
            ),
        ]
        monkeypatch.setattr(
            target=runtime, name="get_builds", value=lambda *args, **kwargs: builds
        )

        expected_config = ToolConfigResponse(
            data=ToolConfig(
                components={
                    "my-webservice": WebServiceComponentInfo(
                        component_type="webservice",
                        build=SourceBuildInfo(
                            repository=AnyGitUrl("https://some.source/url"),
                            ref="some-ref",
                        ),
                        run=WebServiceRunInfo(),
                    ),
                }
            ),
            messages=ResponseMessages(
                info=[],
                warning=[
                    "Note that this config is an autogenerated example, please double check and validate before using it"
                ],
                error=[],
            ),
        )

        raw_response = authenticated_client.get("/v1/tool/test-tool-1/config/generate")
        parsed_response = ToolConfigResponse.model_validate(raw_response.json())

        assert parsed_response.data == expected_config.data
        assert parsed_response.messages == expected_config.messages
        assert (
            raw_response.json()["data"]["components"]["my-webservice"]["component_type"]
            == "webservice"
        )

    def test_generates_prebuilt_component_for_job_on_another_tools_image(
        self, authenticated_client: TestClient, monkeypatch: pytest.MonkeyPatch
    ):
        runtime = get_runtime(settings=get_settings())
        jobs = [
            get_defined_job(name="job1", imagename="tool-other-tool/other-image:latest")
        ]
        monkeypatch.setattr(
            target=runtime, name="get_jobs", value=lambda *args, **kwargs: jobs
        )
        monkeypatch.setattr(
            target=runtime, name="get_builds", value=lambda *args, **kwargs: []
        )

        raw_response = authenticated_client.get("/v1/tool/test-tool-1/config/generate")
        parsed_response = ToolConfigResponse.model_validate(raw_response.json())

        assert parsed_response.data == ToolConfig(
            components={
                "job1": ContinuousComponentInfo(
                    build=PrebuiltBuildInfo(
                        use_prebuilt="tool-other-tool/other-image:latest"
                    ),
                    run=ContinuousRunInfo(command=jobs[0].cmd),
                ),
            }
        )

    def test_generates_example_if_no_supported_jobs(
        self, authenticated_client: TestClient, monkeypatch: pytest.MonkeyPatch
    ):
        runtime = get_runtime(settings=get_settings())
        jobs = [
            get_defined_job(
                name="job1",
                image="i-have-no-matching-build",
                imagename="tool-test-tool-1/i-have-no-matching-build:latest",
            ),
            get_defined_job(
                name="job2",
                continuous=False,
                imagename="tool-test-tool-1/my-image:latest",
            ),
        ]
        monkeypatch.setattr(
            target=runtime, name="get_jobs", value=lambda *args, **kwargs: jobs
        )
        monkeypatch.setattr(
            target=runtime, name="get_builds", value=lambda *args, **kwargs: []
        )

        expected_config = ToolConfigResponse(
            data=EXAMPLE_GENERATED_CONFIG,
            messages=ResponseMessages(
                info=[],
                warning=[
                    "Note that this config is an autogenerated example, please double check and validate before using it",
                    "Job job1 uses this tool's image tool-test-tool-1/i-have-no-matching-build:latest, but no build of an image named job1 was found, skipping",
                    "Job job2 uses this tool's image tool-test-tool-1/my-image:latest, but no build of an image named job2 was found, skipping",
                    "No components were able to be generated from your tool, a sample set of them is returned instead",
                ],
                error=[],
            ),
        )

        raw_response = authenticated_client.get("/v1/tool/test-tool-1/config/generate")
        parsed_response = ToolConfigResponse.model_validate(raw_response.json())

        assert parsed_response.data == expected_config.data
        assert parsed_response.messages == expected_config.messages


class TestCancelDeployment:
    @pytest.mark.parametrize("deployment_id", ["some-id", "latest"])
    def test_fails_without_auth_header(
        self, test_client: TestClient, deployment_id: str
    ):
        raw_response = test_client.put(
            f"/v1/tool/test-tool-1/deployment/{deployment_id}/cancel"
        )

        assert raw_response.status_code == status.HTTP_401_UNAUTHORIZED

    @pytest.mark.parametrize("deployment_id", ["some-id", "latest"])
    def test_returns_not_found_when_deployment_does_not_exist(
        self, authenticated_client: TestClient, deployment_id: str
    ):
        create_tool_config(authenticated_client)

        raw_response = authenticated_client.put(
            f"/v1/tool/test-tool-1/deployment/{deployment_id}/cancel"
        )

        assert raw_response.status_code == status.HTTP_404_NOT_FOUND

    def test_returns_not_found_when_tool_does_not_exist(
        self,
        authenticated_client: TestClient,
    ):
        raw_response = authenticated_client.put(
            "/v1/tool/idontexist/deployment/some-id/cancel",
            headers={"x-toolforge-tool": "idontexist"},
        )

        assert raw_response.status_code == status.HTTP_404_NOT_FOUND

    @pytest.mark.parametrize(
        ("deployment_id", "deployment_status"),
        [
            ("my-deploy-id", DeploymentState.pending),
            ("my-deploy-id", DeploymentState.running),
            ("latest", DeploymentState.pending),
        ],
    )
    def test_flags_deployment_for_cancellation(
        self,
        authenticated_client: TestClient,
        deployment_id: str,
        deployment_status: DeploymentState,
    ):
        create_tool_config(authenticated_client)

        # this breaks a bit the barrier between api tests only testing through the api, but found no nicer way to
        # test this as we have to catch the deployment "on the fly"
        storage = get_storage(settings=get_settings())
        storage.create_deployment(
            tool_name="test-tool-1",
            deployment=Deployment(
                deploy_id="my-deploy-id",
                creation_time="20210602-000000",
                builds={
                    "my-component": DeploymentBuildInfo(
                        build_id="my-build",
                        build_status=DeploymentBuildState.pending,
                    )
                },
                runs={
                    "my-component": DeploymentRunInfo(
                        run_status=DeploymentRunState.pending,
                        run_long_status="",
                    )
                },
                tool_config=get_tool_config(),
                status=deployment_status,
                long_status="",
            ),
        )

        response = authenticated_client.put(
            f"/v1/tool/test-tool-1/deployment/{deployment_id}/cancel"
        )
        assert response.status_code == status.HTTP_200_OK

        gotten_deployment = ToolDeploymentResponse.model_validate(response.json())
        assert gotten_deployment.data.deploy_id == "my-deploy-id"
        assert gotten_deployment.data.status == DeploymentState.cancelling
        assert (
            storage.get_deployment(
                tool_name="test-tool-1", deployment_name="my-deploy-id"
            ).status
            == DeploymentState.cancelling
        )

    @pytest.mark.parametrize(
        "deployment_status",
        [
            DeploymentState.cancelled,
            DeploymentState.cancelling,
            DeploymentState.failed,
            DeploymentState.successful,
            DeploymentState.timed_out,
        ],
    )
    def test_returns_conflict_if_deployment_not_running(
        self, authenticated_client: TestClient, deployment_status: DeploymentState
    ):
        create_tool_config(authenticated_client)

        # this breaks a bit the barrier between api tests only testing through the api, but found no nicer way to
        # test this as we have to catch the deployment "on the fly"
        storage = get_storage(settings=get_settings())
        storage.create_deployment(
            tool_name="test-tool-1",
            deployment=Deployment(
                deploy_id="my-deploy-id",
                creation_time="2021-06-01T00:00:00",
                builds={
                    "my-component": DeploymentBuildInfo(
                        build_id="my-build",
                        build_status=DeploymentBuildState.pending,
                    )
                },
                runs={
                    "my-component": DeploymentRunInfo(
                        run_status=DeploymentRunState.pending,
                        run_long_status="",
                    )
                },
                tool_config=get_tool_config(),
                status=deployment_status,
                long_status="",
            ),
        )

        response = authenticated_client.put(
            "/v1/tool/test-tool-1/deployment/my-deploy-id/cancel"
        )
        assert response.status_code == status.HTTP_409_CONFLICT


class TestGetToolsWithConfig:
    def test_matches_some_tools_without_auth(
        self,
        authenticated_client: TestClient,
        storage_k8s_cli: MagicMock,
        monkeypatch: pytest.MonkeyPatch,
    ):
        my_settings = Settings(runtime_type="toolforge", storage_type="kubernetes")
        my_app = create_app(settings=my_settings)
        my_client = TestClient(my_app)
        k8s_storage = inner_get_storage(settings=my_settings, rebuild_storage=True)
        config_list_fixture = (
            Path(__file__).parent / "storage/fixtures/k8s_toolforge_configs_list.yaml"
        )
        k8s_response = yaml.safe_load(config_list_fixture.read_text())
        storage_k8s_cli.list_cluster_custom_object.return_value = k8s_response
        monkeypatch.setattr(k8s_storage, "k8s", storage_k8s_cli)
        expected_response = {
            "data": {
                "matching_tools": [
                    "tf-test",
                ],
            },
            "messages": {
                "info": [],
                "warning": [],
                "error": [],
            },
        }

        gotten_response = my_client.post(
            "/v1/config/search",
            json={"matches": {"components.component1.build.ref": "main"}},
        )

        assert gotten_response.status_code == status.HTTP_200_OK
        assert gotten_response.json() == expected_response
        storage_k8s_cli.list_cluster_custom_object.assert_called_with(
            group="components-api.toolforge.org", version="v1", plural="toolconfigs"
        )

    def test_returns_empty_when_no_tools_match(
        self,
        authenticated_client: TestClient,
        storage_k8s_cli: MagicMock,
        monkeypatch: pytest.MonkeyPatch,
    ):
        my_settings = Settings(runtime_type="toolforge", storage_type="kubernetes")
        my_app = create_app(settings=my_settings)
        my_client = TestClient(my_app)
        k8s_storage = inner_get_storage(settings=my_settings, rebuild_storage=True)
        config_list_fixture = (
            Path(__file__).parent / "storage/fixtures/k8s_toolforge_configs_list.yaml"
        )
        k8s_response = yaml.safe_load(config_list_fixture.read_text())
        storage_k8s_cli.list_cluster_custom_object.return_value = k8s_response
        monkeypatch.setattr(k8s_storage, "k8s", storage_k8s_cli)
        expected_response = {
            "data": {
                "matching_tools": [],
            },
            "messages": {
                "info": [],
                "warning": [],
                "error": [],
            },
        }

        gotten_response = my_client.post(
            "/v1/config/search",
            json={"matches": {"components.component1.build.ref": "idontmatchanything"}},
        )

        assert gotten_response.status_code == status.HTTP_200_OK
        assert gotten_response.json() == expected_response
        storage_k8s_cli.list_cluster_custom_object.assert_called_with(
            group="components-api.toolforge.org", version="v1", plural="toolconfigs"
        )

    def test_skips_error_on_malformed_config(
        self,
        authenticated_client: TestClient,
        storage_k8s_cli: MagicMock,
        monkeypatch: pytest.MonkeyPatch,
    ):
        my_settings = Settings(runtime_type="toolforge", storage_type="kubernetes")
        my_app = create_app(settings=my_settings)
        my_client = TestClient(my_app)
        k8s_storage = inner_get_storage(settings=my_settings, rebuild_storage=True)
        config_list_fixture = (
            Path(__file__).parent / "storage/fixtures/k8s_toolforge_configs_list.yaml"
        )
        k8s_response = yaml.safe_load(config_list_fixture.read_text())

        # 2 valid configs, 3 malformed ones
        malformed_config_1 = {
            "metadata": {"name": "malformed-config-1"},
            "spec": {"components": "malformed"},
        }
        valid_config_2 = k8s_response["items"][0]
        malformed_config_3 = {
            "metadata": {"name": "malformed-config-3"},
            "spec": {"components": "malformed"},
        }
        valid_config_4 = copy.deepcopy(valid_config_2)
        valid_config_4["metadata"]["name"] = "tf-test-2-config"
        valid_config_4["metadata"]["namespace"] = "tool-tf-test-2"
        malformed_config_5 = {
            "metadata": {"name": "malformed-config-5"},
            "spec": {"components": "malformed"},
        }
        k8s_response["items"] = [
            malformed_config_1,
            valid_config_2,
            malformed_config_3,
            valid_config_4,
            malformed_config_5,
        ]
        storage_k8s_cli.list_cluster_custom_object.return_value = k8s_response
        monkeypatch.setattr(k8s_storage, "k8s", storage_k8s_cli)

        gotten_response = my_client.post(
            "/v1/config/search",
            json={"matches": {"components.component1.build.ref": "main"}},
        )

        assert gotten_response.status_code == status.HTTP_200_OK
        gotten_response_json = gotten_response.json()
        # the two valid configs still match, the malformed ones are skipped
        assert gotten_response_json["data"]["matching_tools"] == [
            "tf-test",
            "tf-test-2",
        ]
        assert gotten_response_json["messages"]["info"] == []
        assert gotten_response_json["messages"]["warning"] == []
        gotten_errors = gotten_response_json["messages"]["error"]
        assert len(gotten_errors) == 3
        assert gotten_errors[0].startswith("Error parsing config malformed-config-1")
        assert gotten_errors[1].startswith("Error parsing config malformed-config-3")
        assert gotten_errors[2].startswith("Error parsing config malformed-config-5")
        storage_k8s_cli.list_cluster_custom_object.assert_called_with(
            group="components-api.toolforge.org", version="v1", plural="toolconfigs"
        )
