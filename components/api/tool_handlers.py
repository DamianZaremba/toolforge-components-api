import logging
import subprocess
from datetime import UTC, datetime
from tempfile import TemporaryDirectory
from typing import Any, TypeAlias

import requests
import yaml
from fastapi import BackgroundTasks, HTTPException, status
from pydantic import AnyHttpUrl, ValidationError

from ..deploy_task import do_deploy
from ..gen.toolforge_models import (
    BuildsBuild,
    JobsDefinedContinuousJob,
    JobsDefinedOneOffJob,
    JobsDefinedScheduledJob,
    JobsDefinedWebserviceJob,
    JobsHttpHealthCheck,
    JobsScriptHealthCheck,
)
from ..models.api_models import (
    PLACEHOLDER_DEFAULT_URL,
    AnyGitUrl,
    ComponentInfo,
    ComponentType,
    ConfigurationSourceRepo,
    ConfigurationSourceUrl,
    ConfigVersion,
    ContinuousComponentInfo,
    ContinuousRunInfo,
    Deployment,
    DeploymentState,
    DeployToken,
    PrebuiltBuildInfo,
    ScheduledComponentInfo,
    ScheduledRunInfo,
    SourceBuildInfo,
    ToolConfig,
    WebServiceComponentInfo,
    WebServiceRunInfo,
)
from ..notifier import DeploymentCreated, notify
from ..runtime.base import Runtime
from ..settings import get_settings
from ..storage import Storage
from ..storage.exceptions import NotFoundInStorage

logger = logging.getLogger(__name__)


AnyDefinedJob: TypeAlias = (
    JobsDefinedContinuousJob
    | JobsDefinedOneOffJob
    | JobsDefinedScheduledJob
    | JobsDefinedWebserviceJob
)


def get_component_type_warnings(config: ToolConfig) -> list[str]:
    warnings: list[str] = []
    for component_name, component_info in config.components.items():
        if "component_type" in component_info.model_fields_set:
            continue

        component_type = component_info.component_type.value
        warnings.append(
            f"Component {component_name} has no component_type, it will be deployed as a "
            f"{component_type} component. \n"
            f"Add 'component_type: {component_type}' to the component to remove this warning."
        )

    return warnings


def get_config_version_warnings(config: ToolConfig) -> list[str]:
    if config.config_version != ConfigVersion.V1_BETA1:
        return []

    return [
        (
            "config_version v1beta1 is deprecated.\n"
            "Change it to 'config_version: v1' to remove this warning."
        )
    ]


def get_and_refetch_config_if_needed(toolname: str, storage: Storage) -> ToolConfig:
    logger.debug("Checking if I should update the config from a source")
    config = get_tool_config(toolname=toolname, storage=storage)
    source = config.source
    # Backwards compatibility until `source_url` is removed
    # Convert `source_url: https://my.host` into `source: {url: https://my.host}`
    if config.source_url != PLACEHOLDER_DEFAULT_URL:
        source = ConfigurationSourceUrl(url=config.source_url)

    if source == ConfigurationSourceUrl(url=PLACEHOLDER_DEFAULT_URL):
        logger.debug(f"No re-fetching of the config needed: {config}")
        return config

    if isinstance(source, ConfigurationSourceUrl):
        logger.info(f"Re-fetching config from source_url: {source.url}")
        remote_config = _fetch_config_from_url(url=source.url)

    elif isinstance(source, ConfigurationSourceRepo):
        logger.info(f"Re-fetching config from source_repo: {source.repository}")
        remote_config = _fetch_config_from_git(
            url=source.repository.encoded_string(),
            ref=source.ref,
            path=source.path,
        )

    else:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Unknown source type: {source}",
        )

    if remote_config != config:
        # save the updated-config, so GET /{toolname}/config` matches the below
        update_tool_config(toolname, remote_config, storage)
    return remote_config


def get_tool_config(toolname: str, storage: Storage) -> ToolConfig:
    logger.info(f"Retrieving config for tool: {toolname}")
    try:
        config = storage.get_tool_config(toolname)
        logger.info(f"Config retrieved successfully for tool: {toolname}")
        return config
    except NotFoundInStorage as e:
        logger.warning(str(e))
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except Exception:
        logger.exception(f"Error retrieving config for tool {toolname}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Internal server error",
        )


def _fetch_config_from_url(url: AnyHttpUrl) -> ToolConfig:
    settings = get_settings()
    response = None
    try:
        response = requests.get(
            url.encoded_string(),
            headers={"User-Agent": settings.user_agent},
        )
        response.raise_for_status()
        config = ToolConfig.model_validate(yaml.safe_load(response.text))
    except Exception as error:
        logger.exception(f"Got error trying to re-fetch the config from {url}")
        if response:
            logger.debug(f"response: {response.text}")
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unable to retrive config from source url {url}: {error}",
        ) from error
    return config


def _download_file_from_git(repo_url: str, path: str, ref: str) -> str:
    logger.debug(
        f"Reading path '{path}' from ref '{ref}' in git repository '{repo_url}'"
    )
    # "--end-of-options" makes git read repo_url, ref and path as values, not options.
    # without it a ref can be used to make git run a program.
    with TemporaryDirectory(dir=get_settings().temporary_writable_directory) as tmpdir:
        # Create a bare repo
        result = subprocess.run(
            ["git", "init", "--bare"],
            cwd=tmpdir,
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            logger.error(f"Failed to create bare repository. Error: {result.stderr}")
            raise ValueError("git failed to create a bare repository")

        # Add the upstream
        result = subprocess.run(
            ["git", "remote", "add", "--end-of-options", "origin", repo_url],
            cwd=tmpdir,
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            logger.error(
                f"Failed to add a remote for '{repo_url}'. Error: {result.stderr}"
            )
            raise ValueError(f"git failed to add a remote for '{repo_url}'")

        # Fetch the ref we are looking for. "--filter=blob:none" skips the files,
        # `git show` below then downloads only the one we need.
        result = subprocess.run(
            [
                "git",
                "fetch",
                "--depth=1",
                "--filter=blob:none",
                "--end-of-options",
                "origin",
                ref,
            ],
            cwd=tmpdir,
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            logger.error(
                f"Failed to fetch ref '{ref}' from the remote '{repo_url}'. Error: {result.stderr}"
            )
            raise ValueError(
                f"git failed to fetch refs from the specified remote '{repo_url}'"
            )

        # Dump the object. FETCH_HEAD points to what was just fetched,
        # `origin/<ref>` would only exist when ref is a branch name.
        result = subprocess.run(
            ["git", "show", "--end-of-options", f"FETCH_HEAD:{path}"],
            cwd=tmpdir,
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            logger.error(
                f"Failed to show path '{path}' under ref '{ref}' for the remote '{repo_url}'. Error: {result.stderr}"
            )
            raise ValueError(
                f"git failed to show '{path}' for ref '{ref}' in remote '{repo_url}'"
            )

        raw_config = result.stdout
        logger.debug(
            f"Retrieved '{path}' @ '{ref}' from the remote '{repo_url}':\n{raw_config}"
        )
        return raw_config


def _fetch_config_from_git(url: str, ref: str, path: str) -> ToolConfig:
    try:
        raw_config = _download_file_from_git(url, path, ref)
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unable to retrieve config from source repository: {e}",
        ) from e

    # yaml.safe_load raises ValueError, not yaml.YAMLError, for an impossible
    # date like 2026-13-45
    try:
        loaded_config = yaml.safe_load(raw_config)
    except (yaml.YAMLError, ValueError) as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Could not load configuration: {e}",
        ) from e

    try:
        config = ToolConfig.model_validate(loaded_config)
    except ValidationError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Could not load configuration: {e}",
        ) from e

    logger.debug(f"parsed config from git ({url}): {config}")
    return config


def update_tool_config(
    toolname: str, config: ToolConfig, storage: Storage
) -> ToolConfig:
    logger.info(f"Modifying config for tool: {toolname}")
    logger.debug(f"passed config: {config}")
    try:
        storage.set_tool_config(tool_name=toolname, config=config)
        logger.info(f"Config updated successfully for tool: {toolname}")
        logger.debug(f"New config {config}")
        return config
    except Exception as e:
        logger.exception(f"Error updating config for tool {toolname}")
        logger.debug(f"Failed config {config}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(e)
        )


def delete_tool_config(toolname: str, storage: Storage) -> ToolConfig:
    logger.info(f"Deleting config for tool: {toolname}")
    try:
        old_config = storage.delete_tool_config(toolname)
        logger.info(f"Config deleted successfully for tool: {toolname}")
        return old_config
    except Exception as e:
        logger.exception(f"Error deleting config for tool {toolname}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(e)
        )


def _get_build_for_job(
    job: AnyDefinedJob, existing_builds: list[BuildsBuild]
) -> SourceBuildInfo | None:
    for build in existing_builds:
        if (
            not build.destination_image
            or not build.parameters
            or not build.parameters.source_url
        ):
            logger.debug(
                f"Build did not have the needed parameters for {job.name}, skipped: {build}"
            )
            continue

        if build.parameters.image_name == job.name:
            logger.debug(f"Found matching build for job {job.name}: {build}")
            return SourceBuildInfo(
                repository=AnyGitUrl(build.parameters.source_url),
                # for now we require a ref, remove once ref can be optional
                ref=build.parameters.ref or "HEAD",
            )

        logger.debug(
            f"Build did not have the needed parameters for {job.name}, skipped: {build}"
        )

    logger.debug(f"Found no suitable builds for job {job}: {existing_builds}")
    return None


def _get_run_for_job(
    job: AnyDefinedJob,
) -> ScheduledRunInfo | ContinuousRunInfo | WebServiceRunInfo:
    # we need to strip launcher because jobs adds it automatically but then does not remove it when getting the job
    params: dict[str, Any] = {}
    if job.cmd:
        command = job.cmd.split("launcher ", 1)[-1]
        params["command"] = command

    set_fields = job.model_dump(exclude_unset=True)

    if (
        isinstance(job, (JobsDefinedContinuousJob, JobsDefinedWebserviceJob))
        and job.health_check
    ):
        match job.health_check:
            case JobsHttpHealthCheck():
                params["health_check_http"] = job.health_check.path
            case JobsScriptHealthCheck():
                params["health_check_script"] = job.health_check.script

    for param_name in [
        "cpu",
        "emails",
        "filelog",
        "filelog_stderr",
        "filelog_stdout",
        "memory",
        "mount",
        "port",
        "port_protocol",
        "publish",
        "replicas",
        "schedule",
        "retry",
        "timeout",
    ]:
        if param_name in set_fields:
            params[param_name] = set_fields[param_name]

    if isinstance(job, JobsDefinedContinuousJob):
        run_info: ContinuousRunInfo | ScheduledRunInfo | WebServiceRunInfo = (
            ContinuousRunInfo.model_validate(params)
        )
    elif isinstance(job, JobsDefinedWebserviceJob):
        run_info = WebServiceRunInfo.model_validate(params)
    else:
        run_info = ScheduledRunInfo.model_validate(params)
    logger.debug(f"Generated run info {run_info} from job {job}")
    return run_info


def _get_component_for_job(
    job: AnyDefinedJob, existing_builds: list[BuildsBuild], tool_name: str
) -> tuple[ComponentInfo | None, str]:
    match job:
        case (
            JobsDefinedScheduledJob()
            | JobsDefinedContinuousJob()
            | JobsDefinedWebserviceJob()
        ):
            pass
        case _:
            logger.debug(f"unknown job type {job}")
            return (
                None,
                f"Job {job.name} is not a continuous, scheduled or webservice job, it's not supported yet, skipping",
            )

    build: SourceBuildInfo | PrebuiltBuildInfo | None = _get_build_for_job(
        job=job, existing_builds=existing_builds
    )
    if not build:
        if job.imagename.startswith(f"tool-{tool_name}/"):
            return (
                None,
                f"Job {job.name} uses this tool's image {job.imagename}, but no build of an image named {job.name} was found, skipping",
            )
        build = PrebuiltBuildInfo(use_prebuilt=job.imagename)

    run = _get_run_for_job(job=job)
    match run:
        case ScheduledRunInfo():
            return (
                ScheduledComponentInfo(
                    build=build, run=run, component_type=ComponentType.SCHEDULED
                ),
                "",
            )
        case ContinuousRunInfo():
            return (
                ContinuousComponentInfo(
                    build=build, run=run, component_type=ComponentType.CONTINUOUS
                ),
                "",
            )
        case WebServiceRunInfo():
            return (
                WebServiceComponentInfo(
                    build=build, run=run, component_type=ComponentType.WEBSERVICE
                ),
                "",
            )


def generate_tool_config(
    toolname: str, runtime: Runtime
) -> tuple[ToolConfig | None, list[str]]:
    messages: list[str] = []
    logger.info(f"Generating config for tool: {toolname}")
    jobs = runtime.get_jobs(tool_name=toolname)
    logger.debug(f"Got jobs: {jobs}")
    builds = runtime.get_builds(tool_name=toolname)
    logger.debug(f"Got builds: {builds}")
    components: dict[str, ComponentInfo] = {}
    for job in jobs:
        maybe_component, new_message = _get_component_for_job(
            job=job, existing_builds=builds, tool_name=toolname
        )
        if new_message:
            messages.append(new_message)
        if maybe_component:
            components[job.name] = maybe_component

    if not components:
        logger.debug("No components could be generated, using example.")
        return None, messages

    logger.debug(f"Got components: {components}")
    return (
        ToolConfig(
            components=components,
            config_version=ConfigVersion.V1,
        ),
        messages,
    )


def get_tool_deployment(
    tool_name: str, deployment_name: str, storage: Storage
) -> Deployment:
    logger.info(f"Retrieving deployment {deployment_name} for tool {tool_name}")
    try:
        config = storage.get_deployment(
            tool_name=tool_name, deployment_name=deployment_name
        )
        logger.info(f"Deployment retrieved successfully for tool: {tool_name}")
        return config

    except NotFoundInStorage as e:
        logger.warning(str(e))
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))

    except Exception:
        logger.exception(f"Error retrieving deployment for tool {tool_name}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Internal server error",
        )


def cancel_tool_deployment(
    tool_name: str, deployment_name: str, storage: Storage
) -> Deployment:
    logger.info(f"Cancelling deployment {deployment_name} for tool {tool_name}")
    try:
        deployment = storage.get_deployment(
            tool_name=tool_name, deployment_name=deployment_name
        )
        if deployment.status not in (DeploymentState.pending, DeploymentState.running):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Deployment can't be cancelled, it's state is {deployment.status.value}",
            )

        deployment.status = DeploymentState.cancelling
        storage.update_deployment(tool_name=tool_name, deployment=deployment)
        logger.info(
            f"Deployment {deployment_name} flagged for cancelling successfully for tool {tool_name}"
        )
        return deployment

    except NotFoundInStorage as e:
        logger.warning(str(e))
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))

    except HTTPException:
        # bubble up http exceptions for the api to return
        raise

    except Exception:
        logger.exception(f"Error cancelling deployment for tool {tool_name}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Internal server error",
        )


def get_latest_deployment(tool_name: str, storage: Storage) -> Deployment:
    deployments = list_tool_deployments(tool_name=tool_name, storage=storage)
    if not deployments:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No deployments found for tool: {tool_name}",
        )
    sorted_deployments = sorted(
        deployments,
        key=lambda d: datetime.strptime(d.creation_time, "%Y%m%d-%H%M%S").astimezone(
            tz=UTC
        ),
    )
    return sorted_deployments[-1]


def list_tool_deployments(tool_name: str, storage: Storage) -> list[Deployment]:
    logger.info(f"Listing deployments for tool: {tool_name}")
    try:
        return storage.list_deployments(tool_name)
    except NotFoundInStorage as e:
        logger.warning(str(e))
        return []
    except Exception as e:  # noqa: BLE001
        logger.error(f"Error listing deployments for tool {tool_name}: {e!s}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Internal server error",
        )


def _check_parallel_deployment_limit(storage: Storage, tool_name: str) -> None:
    settings = get_settings()
    logger.debug(f"Checking active deployment limit for {tool_name}.")
    try:
        all_deployments = storage.list_deployments(tool_name=tool_name)
        active_deployments = [
            deployment
            for deployment in all_deployments
            if deployment.status in (DeploymentState.running, DeploymentState.pending)
        ]
        if len(active_deployments) >= settings.max_parallel_deployments:
            logger.debug(
                f"Tool {tool_name} has reach it's active deployment limit {settings.max_parallel_deployments}, "
                "preventing a new deployment"
            )
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                # TODO: once we can cancel deployments, add a note here to cancel some also
                detail=(
                    f"There's already {len(active_deployments)} running, the limit is "
                    f"{settings.max_parallel_deployments}. Wait for it to finish for now."
                ),
            )
    except NotFoundInStorage:
        pass

    logger.debug(
        f"Tool {tool_name} has not reached the limit of active deployments yet, continuing..."
    )


def create_tool_deployment(
    tool_name: str,
    deployment: Deployment,
    storage: Storage,
    runtime: Runtime,
    background_tasks: BackgroundTasks,
    user_name: str = "",
) -> Deployment:
    logger.info(f"Creating deployment for tool: {tool_name}")
    _check_parallel_deployment_limit(storage=storage, tool_name=tool_name)

    tool_config = get_tool_config(toolname=tool_name, storage=storage)
    if not tool_config.components:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Nothing to deploy: the tool config has no components.",
        )

    try:
        storage.create_deployment(tool_name=tool_name, deployment=deployment)
        logger.info(f"Created deployment {deployment} for tool {tool_name}")
    except Exception as e:
        logger.exception(f"Error creating deployment {deployment} for tool {tool_name}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(e)
        )

    background_tasks.add_task(
        notify,
        tool_name=tool_name,
        event=DeploymentCreated.from_deployment(
            deployment=deployment, user_name=user_name
        ),
    )
    background_tasks.add_task(
        do_deploy,
        deployment=deployment,
        tool_config=tool_config,
        tool_name=tool_name,
        storage=storage,
        runtime=runtime,
        user_name=user_name,
    )

    return deployment


def delete_tool_deployment(
    tool_name: str, deployment_name: str, storage: Storage
) -> Deployment:
    logger.info(f"Deleting deployment {deployment_name} for tool {tool_name}")
    try:
        deployment = storage.delete_deployment(tool_name, deployment_name)
        logger.info(f"Deployment deleted successfully for tool: {tool_name}")
        return deployment
    except NotFoundInStorage as e:
        logger.warning(str(e))
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except Exception:
        logger.exception(
            f"Error deleting deployment {deployment_name} for tool {tool_name}"
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Internal server error",
        )


def _create_new_token(toolname: str, storage: Storage) -> DeployToken:
    new_token = DeployToken()
    storage.set_deploy_token(toolname, new_token)
    logger.info(f"Deploy token created for tool: {toolname}")
    return new_token


def _raise_if_deploy_token_exists(toolname: str, storage: Storage) -> None:
    try:
        storage.get_deploy_token(toolname)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Deploy token already exists. Use the 'refresh' subcommand or PUT /tool/{toolname}/deployment/token "
                "to refresh it."
            ),
        )
    except NotFoundInStorage:
        pass


def create_deploy_token(toolname: str, storage: Storage) -> DeployToken:
    logger.info(f"Creating deploy token for tool: {toolname}")
    try:
        _raise_if_deploy_token_exists(toolname, storage)
        return _create_new_token(toolname, storage)
    except HTTPException:
        raise
    # TODO: use a global exception handler for generic exceptions instead
    except Exception:
        logger.exception(f"Error creating deploy token for tool {toolname}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Internal server error",
        )


def update_deploy_token(toolname: str, storage: Storage) -> DeployToken:
    logger.info(f"Checking if deploy token exists for tool: {toolname}")
    try:
        storage.get_deploy_token(toolname)
        return _create_new_token(toolname, storage)
    except NotFoundInStorage as e:
        logger.warning(str(e))
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))


def get_deploy_token(toolname: str, storage: Storage) -> DeployToken:
    logger.info(f"Retrieving deploy token for tool: {toolname}")
    try:
        token = storage.get_deploy_token(toolname)
        logger.info(f"Deploy token retrieved for tool: {toolname}")
        return token
    except NotFoundInStorage as e:
        logger.warning(str(e))
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except Exception:
        logger.exception(f"Error retrieving deploy token for tool {toolname}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Internal server error",
        )


def delete_deploy_token(toolname: str, storage: Storage) -> DeployToken:
    logger.info(f"Deleting deploy token for tool: {toolname}")
    try:
        token = storage.delete_deploy_token(toolname)
        logger.info(f"Deploy token deleted for tool: {toolname}")
        return token
    except NotFoundInStorage as e:
        logger.warning(str(e))
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except Exception:
        logger.exception(f"Error deleting deploy token for tool {toolname}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Internal server error",
        )


def get_tools_with_config(
    matches: dict[str, Any], storage: Storage
) -> tuple[list[str], list[str]]:
    logger.info(f"Fetching all the tools with config matching '{matches}'")
    try:
        return storage.get_tools_with_config(matches=matches)
    except Exception:
        logger.exception(f"Error retrieving tools with config matching '{matches}'")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Internal server error",
        )
