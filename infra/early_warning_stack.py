"""#397 M3 OncaEarlyWarningStack: monthly scoring of the lender early-warning model.

Own stack (the main stack is near CloudFormation's 500-resource limit). Like OncaBoardStack, the
main stack's resources come in by NAME from the ``early_warning`` context in cdk.json: the
digests bucket and the alerts topic. No tokens and no exports cross stacks.

Resources: one scoring function (stdlib + requests; the same ``build/lambda`` asset), a Standard
state machine Score → Done with retries, an EventBridge schedule (the 7th and 21st at 07:00 UTC,
after the monthly financials pipeline on the 6th; a no-op unless a new quarter end, with
Basileia published, or a new model version is out) and a failure alarm on the alerts topic.

The model itself is not in this stack: ``scripts/promote_early_warning.py`` uploads it under
``models/early_warning/{version}/`` and moves the SSM pointer ``/onca/early-warning/model-version``
only when the gate passes. The pointer must exist before the first run.

Deploy (after staging ``build/lambda`` exactly as for the main stack)::

    cd infra && cdk deploy OncaEarlyWarningStack --exclusively
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from aws_cdk import CfnOutput, Duration, RemovalPolicy, Stack, Tags
from aws_cdk import aws_cloudwatch as cw
from aws_cdk import aws_cloudwatch_actions as cw_actions
from aws_cdk import aws_events as events
from aws_cdk import aws_events_targets as targets
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_logs as logs
from aws_cdk import aws_sns as sns
from aws_cdk import aws_stepfunctions as sfn
from aws_cdk import aws_stepfunctions_tasks as tasks
from constructs import Construct

CONTEXT_KEY = "early_warning"
FUNCTION_NAME = "onca-early-warning-score"
STATE_MACHINE_NAME = "onca-early-warning"
POINTER_PARAM = "/onca/early-warning/model-version"
ALARM_NAME = "Onca-EarlyWarningFailures"
TIMEOUT = Duration.minutes(10)
CONTEXT_FIELDS = ("digests_bucket", "alerts_topic_arn")
_NAME_RE = re.compile(r"[a-z0-9][a-z0-9.-]{2,62}")
_ARN_RE = re.compile(r"arn:aws:sns:[a-z0-9-]+:\d{12}:[\w-]+")


def early_warning_names(context: Any) -> dict[str, str] | None:
    """The validated ``early_warning`` context, or None when absent (the stack is then left out)."""
    if not context:
        return None
    c = dict(context)
    out = {}
    for k in CONTEXT_FIELDS:
        v = str(c.get(k) or "")
        if not (_ARN_RE.fullmatch(v) if k.endswith("_arn") else _NAME_RE.fullmatch(v)):
            raise ValueError(f"cdk context {CONTEXT_KEY}.{k} is missing or malformed: {v!r}")
        out[k] = v
    return out


class OncaEarlyWarningStack(Stack):
    def __init__(self, scope: Construct, construct_id: str, *, runtime: lambda_.Runtime,
                 asset: Path | str, digests_bucket: str, alerts_topic_arn: str, **kwargs: Any) -> None:
        super().__init__(scope, construct_id, **kwargs)

        log_group = logs.LogGroup(self, "ScoreLogs", log_group_name=f"/aws/lambda/{FUNCTION_NAME}",
                                  retention=logs.RetentionDays.THREE_MONTHS,
                                  removal_policy=RemovalPolicy.RETAIN)
        role = iam.Role(
            self, "ScoreRole", assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"),
            managed_policies=[iam.ManagedPolicy.from_aws_managed_policy_name(
                "service-role/AWSLambdaBasicExecutionRole")])
        fn = lambda_.Function(
            self, "Score", function_name=FUNCTION_NAME, runtime=runtime,
            handler="src.ml.ew_job.lambda_handler", code=lambda_.Code.from_asset(str(asset)),
            role=role, log_group=log_group, timeout=TIMEOUT, memory_size=1024,
            reserved_concurrent_executions=1,
            environment={"PYTHONPATH": "/var/task", "ONCA_DIGESTS_BUCKET": digests_bucket})

        bucket_arn = f"arn:aws:s3:::{digests_bucket}"
        # Least privilege, spelled out.
        role.add_to_policy(iam.PolicyStatement(
            sid="ReadInputs", actions=["s3:GetObject"],
            resources=[f"{bucket_arn}/balancete/index.json", f"{bucket_arn}/models/early_warning/*",
                       f"{bucket_arn}/risk/early_warning/*"]))
        role.add_to_policy(iam.PolicyStatement(
            sid="WriteScores", actions=["s3:PutObject"], resources=[f"{bucket_arn}/risk/early_warning/*"]))
        # Without ListBucket a missing key reads as AccessDenied, not NoSuchKey (the no-op check).
        role.add_to_policy(iam.PolicyStatement(
            sid="ListScores", actions=["s3:ListBucket"], resources=[bucket_arn],
            conditions={"StringLike": {"s3:prefix": ["risk/early_warning/*"]}}))
        role.add_to_policy(iam.PolicyStatement(
            sid="ModelPointer", actions=["ssm:GetParameter"],
            resources=[self.format_arn(service="ssm", resource="parameter",
                                       resource_name=POINTER_PARAM.lstrip("/"))]))

        score = tasks.LambdaInvoke(
            self, "ScoreTask", lambda_function=fn,
            # The whole execution input, wrapped: {"force": true} rescores, {} is a normal run.
            # (from_json_path_at("$") with payload_response_only renders Parameters as the literal
            # string "$": the first live run, 2026-11-30, failed on it.)
            payload=sfn.TaskInput.from_object({"input": sfn.JsonPath.entire_payload}),
            payload_response_only=True, result_path="$.result",
            task_timeout=sfn.Timeout.duration(TIMEOUT))
        # BCB endpoints fail transiently (IF.data 500s for hours, 2026-11-29): retry, then fail loudly.
        score.add_retry(errors=["States.ALL"], max_attempts=2, interval=Duration.minutes(2), backoff_rate=2.0)
        machine = sfn.StateMachine(
            self, "EarlyWarning", state_machine_name=STATE_MACHINE_NAME,
            definition_body=sfn.DefinitionBody.from_chainable(score.next(sfn.Succeed(self, "Done"))),
            state_machine_type=sfn.StateMachineType.STANDARD, timeout=Duration.minutes(40))

        self._rules = []
        for day in ("7", "21"):
            rule = events.Rule(self, f"Schedule{day}", enabled=True,
                               schedule=events.Schedule.cron(minute="0", hour="7", day=day))
            rule.add_target(targets.SfnStateMachine(
                machine, input=events.RuleTargetInput.from_object({"force": False})))
            self._rules.append(rule)

        topic = sns.Topic.from_topic_arn(self, "OncaAlerts", alerts_topic_arn)
        day_period = Duration.days(1)
        failures = cw.MathExpression(
            expression="FILL(f, 0) + FILL(t, 0) + FILL(a, 0)", period=day_period,
            using_metrics={"f": machine.metric_failed(period=day_period),
                           "t": machine.metric_timed_out(period=day_period),
                           "a": machine.metric_aborted(period=day_period)})
        alarm = cw.Alarm(
            self, "Failures", alarm_name=ALARM_NAME, metric=failures, threshold=1, evaluation_periods=1,
            comparison_operator=cw.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
            treat_missing_data=cw.TreatMissingData.NOT_BREACHING,
            alarm_description=("The early-warning scoring run failed after retries (#397). The previous "
                               "base month's scores stay in place. Look: Step Functions onca-early-warning, "
                               "/aws/lambda/onca-early-warning-score; BCB/IF.data availability; the SSM "
                               "pointer /onca/early-warning/model-version and its model.json."))
        alarm.add_alarm_action(cw_actions.SnsAction(topic))
        alarm.add_ok_action(cw_actions.SnsAction(topic))

        # The app adds the lowercase "project" key everywhere. IAM tag keys are case-insensitive, so
        # a role cannot also carry "Project"; and a STACK-level tag is propagated by CloudFormation
        # to every resource, roles included (deploys of 2026-11-30 failed twice). So "Project" goes
        # on the non-IAM resources one by one.
        for c in (fn, machine, alarm, log_group, *self._rules):
            Tags.of(c).add("Project", "onssa", exclude_resource_types=["AWS::IAM::Role"])   # a machine tags its child roles too
        self.function, self.state_machine, self.alarm = fn, machine, alarm
        CfnOutput(self, "EarlyWarningStateMachineArn", value=machine.state_machine_arn)
        CfnOutput(self, "EarlyWarningFunction", value=fn.function_name)
