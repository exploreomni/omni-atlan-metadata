from datetime import timedelta
from typing import Any, Callable, Dict, Sequence

from app.activities import ActivitiesClass
from application_sdk.activities import ActivitiesInterface
from application_sdk.observability.logger_adaptor import get_logger
from application_sdk.workflows import WorkflowInterface
from temporalio import workflow
from temporalio.common import RetryPolicy

logger = get_logger(__name__)
workflow.logger = logger

# Fleet-standard activity timeouts (mirrors the Cyera app's constants.py:
# FETCH_START_TO_CLOSE_TIMEOUT / FETCH_HEARTBEAT_TIMEOUT / SHORT_ACTIVITY_TIMEOUT).
# The heartbeat is what makes the ceiling enforceable — Temporal delivers the
# timeout/cancellation to the worker on a heartbeat, so without one a timed-out
# activity keeps running unobserved (one run continued ~9h44m past its deadline).
# 20h. The crawl is rate-limited to ~60 requests/min and fetches about one
# model per request, so its time grows with the org: a customer workspace with
# ~80k models (38.4k needing a detailed fetch) measured ~13h, and two 8h
# attempts both timed out at ~22.5k of 38.4k models (2026-12-04). This is a
# stopgap: v3 checkpoints finished models and resumes a retry instead of
# restarting, so the v3 release goes back to bounded per-attempt timeouts.
# The heartbeat below still covers a hung run in ~5 minutes; the ceiling only
# bounds total work. Workflow execution_timeout is 24h, so 20h leaves ~4h for
# transform and publish after the crawl.
FETCH_START_TO_CLOSE_TIMEOUT = timedelta(hours=20)
FETCH_HEARTBEAT_TIMEOUT = timedelta(minutes=5)
SHORT_ACTIVITY_TIMEOUT = timedelta(seconds=60)


@workflow.defn(name="OmniMetadataExtractionWorkflow")
class WorkflowClass(WorkflowInterface):
    @workflow.run
    async def run(self, workflow_config: Dict[str, Any]) -> None:
        activities_instance = ActivitiesClass()

        args_retry_policy = RetryPolicy(
            maximum_attempts=2,
            backoff_coefficient=2,
        )
        extract_retry_policy = RetryPolicy(
            # One attempt, not two: a retry restarts the crawl from zero, so on a
            # multi-hour extraction its value is near nil while its cost is a
            # second full window of load on the source API. Raise this again once
            # the fetch checkpoints and can resume.
            maximum_attempts=1,
            backoff_coefficient=2,
        )

        workflow_args: Dict[str, Any] = await workflow.execute_activity_method(
            activities_instance.get_workflow_args,
            workflow_config,
            retry_policy=args_retry_policy,
            start_to_close_timeout=SHORT_ACTIVITY_TIMEOUT,
        )
        extraction_result = await workflow.execute_activity_method(
            activities_instance.extract_and_transform_metadata,
            workflow_args,
            retry_policy=extract_retry_policy,
            start_to_close_timeout=FETCH_START_TO_CLOSE_TIMEOUT,
            heartbeat_timeout=FETCH_HEARTBEAT_TIMEOUT,
        )
        # f-string, not %s + arg: the SDK's logger adapter doesn't interpolate
        # the format args, so `%s` reached the pod logs as a literal and no
        # run's entity count was ever recorded.
        workflow.logger.info(f"Omni extraction completed: {extraction_result}")

    @staticmethod
    def get_activities(activities: ActivitiesInterface) -> Sequence[Callable[..., Any]]:
        if not isinstance(activities, ActivitiesClass):
            raise TypeError("Activities must be an instance of ActivitiesClass")

        return [
            activities.get_workflow_args,
            activities.extract_and_transform_metadata,
        ]
