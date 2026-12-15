"""ADR 030 stack split: OncaFinancialsStack — the monthly financials pipeline and the CPO radar.

Moved out of OncaPrototypeStack on 2026-12-06. The main stack was at 485 of CloudFormation's 500
resources, and these are its most self-contained clusters: nothing in the main stack calls them, and
they talk to the daily pipeline only through S3 (``soundness/``, ``balancete/``, ``financials/``,
``financial_tone/``, ``product_radar/``). Like OncaBoardStack and OncaEarlyWarningStack, the main
stack's resources come in by NAME from the ``financials`` context in cdk.json (buckets, the
entities table, the knowledge base, the alerts topic and the Bedrock application profiles). No
tokens and no exports cross stacks.

Resources:
- the monthly state machine ``onca-financials`` (the 6th at 06:00 UTC, before the early-warning
  scoring on the 7th): four branches in parallel, soundness → FinBERT tone, balancete, CVM
  statements, issuer KPIs, each catching its own failure so one source never stales the others;
- the CPO Product Radar (``onca-cpo-radar``): daily at 06:15 UTC, App Store refills at
  08/12/16/20:15 UTC;
- the monthly BCB bank-fee snapshot (``onca-board-tarifas``, #395): the 16th at 07:30 UTC. Olinda
  serves only today's fees, so a month not snapshotted is lost; the ADR 030 canary fails its
  ``tarifas`` check when the latest snapshot is older than 35 days;
- a failure alarm on the alerts topic.

Every function has a fixed name and the same code asset as the main stack. The IAM grants are the
ones these functions had in the main stack, unchanged.

Deploy (after staging ``build/lambda`` exactly as for the main stack)::

    cd infra && cdk deploy OncaFinancialsStack --exclusively
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

from aws_cdk import CfnOutput, Duration, Stack, Tags
from aws_cdk import aws_cloudwatch as cw
from aws_cdk import aws_cloudwatch_actions as cw_actions
from aws_cdk import aws_dynamodb as dynamodb
from aws_cdk import aws_events as events
from aws_cdk import aws_events_targets as targets
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_s3 as s3
from aws_cdk import aws_sns as sns
from aws_cdk import aws_stepfunctions as sfn
from aws_cdk import aws_stepfunctions_tasks as tasks
from constructs import Construct

CONTEXT_KEY = "financials"
STATE_MACHINE_NAME = "onca-financials"
CPO_RADAR_FUNCTION = "onca-cpo-radar"
TARIFAS_FUNCTION = "onca-board-tarifas"
FUNCTIONS = {
    "soundness": "onca-financials-soundness",
    "balancete": "onca-financials-balancete",
    "cvm": "onca-financials-cvm-statements",
    "issuer_kpis": "onca-financials-issuer-kpis",
    "tone": "onca-financials-tone",
}
# Not "Onca-FinancialsPipeline": that name belongs to the main stack's alarm until it is removed,
# and alarm names are unique per account, so this stack can deploy first.
ALARM_NAME = "Onca-FinancialsFailures"
# The shared api-key JSON (YOUTUBE_API_KEY for the radar), an SSM SecureString (#292).
API_KEY_PARAM = "onca/api-key"
FIELDS = {
    "digests_bucket": re.compile(r"[a-z0-9][a-z0-9.-]{2,62}"),
    "raw_bucket": re.compile(r"[a-z0-9][a-z0-9.-]{2,62}"),
    "entities_table": re.compile(r"[A-Za-z0-9_.-]{3,255}"),
    "kb_id": re.compile(r"[A-Z0-9]{10}"),
    "kb_data_source_id": re.compile(r"[A-Z0-9]{10}"),
    "alerts_topic_arn": re.compile(r"arn:aws:sns:[a-z0-9-]+:\d{12}:[\w-]+"),
}
_PROFILE_RE = re.compile(r"arn:aws:bedrock:[a-z0-9-]+:\d{12}:application-inference-profile/[a-z0-9]+")


def financials_names(context: Any) -> dict[str, Any] | None:
    """The validated ``financials`` context, or None when absent (the stack is then left out)."""
    if not context:
        return None
    c = dict(context)
    out: dict[str, Any] = {}
    for k, rx in FIELDS.items():
        v = str(c.get(k) or "")
        if not rx.fullmatch(v):
            raise ValueError(f"cdk context {CONTEXT_KEY}.{k} is missing or malformed: {v!r}")
        out[k] = v
    profiles = c.get("model_profiles")
    if not isinstance(profiles, dict) or not profiles or not all(
            isinstance(v, str) and _PROFILE_RE.fullmatch(v) for v in profiles.values()):
        raise ValueError(f"cdk context {CONTEXT_KEY}.model_profiles is missing or malformed")
    out["model_profiles"] = dict(profiles)
    return out


class OncaFinancialsStack(Stack):
    def __init__(self, scope: Construct, construct_id: str, *, runtime: lambda_.Runtime, asset: Path | str,
                 digests_bucket: str, raw_bucket: str, entities_table: str, kb_id: str,
                 kb_data_source_id: str, alerts_topic_arn: str, model_profiles: dict[str, str],
                 **kwargs: Any) -> None:
        super().__init__(scope, construct_id, **kwargs)
        digests = s3.Bucket.from_bucket_name(self, "Digests", digests_bucket)
        raw = s3.Bucket.from_bucket_name(self, "Raw", raw_bucket)
        entities = dynamodb.Table.from_table_name(self, "Entities", entities_table)
        kb_arn = self.format_arn(service="bedrock", resource="knowledge-base", resource_name=kb_id)

        def fn(cid: str, name: str, handler: str, *, timeout: Duration, memory: int,
               env: dict[str, str] | None = None) -> lambda_.Function:
            f = lambda_.Function(
                self, cid, function_name=name, runtime=runtime, handler=handler,
                code=lambda_.Code.from_asset(str(asset)), timeout=timeout, memory_size=memory,
                environment={"PYTHONPATH": "/var/task", "ONCA_DIGESTS_BUCKET": digests_bucket, **(env or {})})
            digests.grant_read_write(f)
            return f

        ent = {"ONCA_ENTITIES_TABLE": entities_table}
        # #150: five sequential ingests (solvency, fundamentals, inadimplência, resultados, KM1);
        # 1769 MB is the full-vCPU tier, the resolver is CPU-bound.
        soundness = fn("Soundness", FUNCTIONS["soundness"], "src.ingest.bcb_soundness.lambda_handler",
                       timeout=Duration.minutes(12), memory=1769,
                       env={**ent, "ONCA_PILAR3_KB": "true", "ONCA_RAW_BUCKET": raw_bucket,
                            "ONCA_KB_ID": kb_id, "ONCA_KB_DATA_SOURCE_ID": kb_data_source_id})
        # #299: Pilar 3 prose -> pilar3/<entity>/<date>.txt in the KB bucket, then one ingestion job.
        raw.grant_read(soundness, "pilar3/*")
        raw.grant_put(soundness, "pilar3/*")
        soundness.add_to_role_policy(iam.PolicyStatement(actions=["bedrock:StartIngestionJob"],
                                                         resources=[kb_arn]))
        balancete = fn("Balancete", FUNCTIONS["balancete"], "src.ingest.bcb_balancete.lambda_handler",
                       timeout=Duration.minutes(10), memory=1024, env=ent)
        # #145 / ADR 028: CVM DFP + ITR (~13 MB + ~20 MB packages).
        cvm = fn("CvmStatements", FUNCTIONS["cvm"], "src.ingest.cvm_financials.lambda_handler",
                 timeout=Duration.minutes(10), memory=2048, env=ent)
        # #152: issuer IR workbooks (MZiQ) for NIM, efficiency, ROE/ROA, Basileia, IFRS-9 stages.
        issuer_kpis = fn("IssuerKpis", FUNCTIONS["issuer_kpis"], "src.ingest.mziq_workbooks.lambda_handler",
                         timeout=Duration.minutes(5), memory=512, env=ent)
        for f in (soundness, balancete, cvm, issuer_kpis):
            entities.grant_read_data(f)
        # ADR 022 Phase 5: FinBERT-PT-BR tone (SHADOW); no endpoint = no-op.
        tone = fn("FinancialTone", FUNCTIONS["tone"], "src.synth.financial_tone.lambda_handler",
                  timeout=Duration.minutes(10), memory=512,
                  env={"ONCA_FINBERT_ENDPOINT": os.environ.get("ONCA_FINBERT_ENDPOINT", "onca-finbert-ptbr")})
        tone.add_to_role_policy(iam.PolicyStatement(actions=["sagemaker:InvokeEndpoint"], resources=["*"]))

        # #159 CPO Product Radar: Apple reviews RSS + optional YouTube + Nova Lite classification.
        radar = fn("CpoRadar", CPO_RADAR_FUNCTION, "src.ingest.cpo_radar.lambda_handler",
                   timeout=Duration.minutes(15), memory=512,
                   env={**ent, "ONCA_CPO_YT_QUOTA": "2000", "ONCA_CPO_YT_SEARCH_PAGES": "1",
                        "ONCA_CPO_YT_LOOKBACK_DAYS": "2",
                        # #291: invoke through the tagged application profiles
                        "MODEL_PROFILES": json.dumps(model_profiles, sort_keys=True)})
        entities.grant_read_data(radar)
        radar.add_to_role_policy(iam.PolicyStatement(
            actions=["bedrock:InvokeModel"],             # Converse is authorized by InvokeModel
            resources=["arn:aws:bedrock:*::foundation-model/amazon.nova-lite-v1:0",
                       self.format_arn(service="bedrock", resource="inference-profile",
                                       resource_name="us.amazon.nova-lite-v1:0")]))
        radar.add_to_role_policy(iam.PolicyStatement(
            actions=["bedrock:InvokeModel", "bedrock:Converse"], resources=sorted(model_profiles.values())))
        radar.add_to_role_policy(iam.PolicyStatement(
            actions=["ssm:GetParameter"],
            resources=[self.format_arn(service="ssm", resource="parameter", resource_name=API_KEY_PARAM)]))
        # Own schedule, not the 3×/day pipeline (that would triple YouTube quota and Nova spend).
        # 06:15 UTC lands before the 09:45 pipeline; never 08:30 (Apple's RSS empties, #159).
        rules = [events.Rule(self, "CpoRadarDaily", schedule=events.Schedule.cron(minute="15", hour="6"))]
        rules[0].add_target(targets.LambdaFunction(radar, retry_attempts=1))
        # Same-day passes re-ask only the apps today's run left empty (App Store only, no YouTube).
        rules.append(events.Rule(self, "CpoRadarAppstoreRefill",
                                 schedule=events.Schedule.cron(minute="15", hour="8,12,16,20")))
        rules[1].add_target(targets.LambdaFunction(
            radar, retry_attempts=0, event=events.RuleTargetInput.from_object({"appstore_refill": True})))

        # #395: monthly BCB fee snapshot (~1,200 Olinda calls, 3 workers). Own schedule: it shares
        # nothing with the financials branches. The 16th keeps the month-to-month spacing of the
        # first snapshot (2026-11-16). No async retry: a retry re-runs all ~1,200 calls, and one
        # institution failing is absorbed per call (the canary flags a high failed share).
        tarifas = fn("BoardTarifas", TARIFAS_FUNCTION, "src.ingest.tarifas_history.lambda_handler",
                     timeout=Duration.minutes(15), memory=512, env={"ONCA_TARIFAS_WORKERS": "3"})
        tarifas.configure_async_invoke(retry_attempts=0)
        rules.append(events.Rule(self, "BoardTarifasMonthly",
                                 schedule=events.Schedule.cron(minute="30", hour="7", day="16")))
        rules[-1].add_target(targets.LambdaFunction(tarifas, retry_attempts=1))

        def task(cid: str, f: lambda_.IFunction, result: str, interval: int = 30) -> tasks.LambdaInvoke:
            t = tasks.LambdaInvoke(self, cid, lambda_function=f, payload=sfn.TaskInput.from_object({}),
                                   result_path=f"$.{result}")
            t.add_retry(errors=["States.ALL"], max_attempts=2, interval=Duration.seconds(interval),
                        backoff_rate=2.0)
            return t

        # #150: the branches share no data except tone, which reads what soundness writes. Each
        # branch catches its own failure into a Pass so the others' results stand.
        def resilient(t: tasks.LambdaInvoke, name: str) -> tasks.LambdaInvoke:
            t.add_catch(sfn.Pass(self, f"{name}Failed", result=sfn.Result.from_object(
                {"status": "failed", "task": name})), errors=["States.ALL"], result_path="$.error")
            return t

        branches = sfn.Parallel(self, "FinancialsBranches", result_path="$.branches")
        branches.branch(resilient(task("SoundnessTask", soundness, "soundness"), "Soundness")
                        .next(resilient(task("ToneTask", tone, "tone", 20), "Tone")))
        branches.branch(resilient(task("BalanceteTask", balancete, "balancete"), "Balancete"))
        branches.branch(resilient(task("CvmStatementsTask", cvm, "cvm_statements"), "CvmStatements"))
        branches.branch(resilient(task("IssuerKpisTask", issuer_kpis, "issuer_kpis"), "IssuerKpis"))
        machine = sfn.StateMachine(self, "FinancialsPipeline", state_machine_name=STATE_MACHINE_NAME,
                                   definition_body=sfn.DefinitionBody.from_chainable(branches),
                                   timeout=Duration.minutes(45))
        # The 6th at 06:00 UTC, a few days after month end; the early-warning scoring (7th) reads it.
        rules.append(events.Rule(self, "FinancialsMonthly", enabled=True,
                                 schedule=events.Schedule.cron(minute="0", hour="6", day="6")))
        rules[-1].add_target(targets.SfnStateMachine(machine))

        topic = sns.Topic.from_topic_arn(self, "OncaAlerts", alerts_topic_arn)
        day = Duration.days(1)
        alarm = cw.Alarm(
            self, "Failures", alarm_name=ALARM_NAME,
            alarm_description=("ADR 030: the monthly financials pipeline (Basileia, balancete, CVM, FinBERT "
                               "tone) failed or timed out, or the monthly BCB fee snapshot errored. Look: "
                               "Step Functions onca-financials, Lambda onca-board-tarifas."),
            metric=cw.MathExpression(expression="FILL(f,0) + FILL(t,0) + FILL(e,0)", period=day, using_metrics={
                "f": machine.metric_failed(period=day, statistic="Sum"),
                "t": machine.metric_timed_out(period=day, statistic="Sum"),
                "e": tarifas.metric_errors(period=day, statistic="Sum")}),
            threshold=1, evaluation_periods=1,
            comparison_operator=cw.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
            treat_missing_data=cw.TreatMissingData.NOT_BREACHING)
        alarm.add_alarm_action(cw_actions.SnsAction(topic))
        alarm.add_ok_action(cw_actions.SnsAction(topic))

        # IAM tag keys are case-insensitive and the app tags "project" everywhere: "Project" goes on
        # the non-IAM resources one by one (see early_warning_stack.py).
        for c in (soundness, balancete, cvm, issuer_kpis, tone, radar, tarifas, machine, alarm, *rules):
            Tags.of(c).add("Project", "onssa", exclude_resource_types=["AWS::IAM::Role"])
        self.functions = {"soundness": soundness, "balancete": balancete, "cvm": cvm,
                          "issuer_kpis": issuer_kpis, "tone": tone, "cpo_radar": radar,
                          "tarifas": tarifas}
        self.state_machine, self.alarm, self.rules = machine, alarm, rules
        CfnOutput(self, "FinancialsStateMachineArn", value=machine.state_machine_arn)
        CfnOutput(self, "CpoRadarFunction", value=radar.function_name)
        CfnOutput(self, "BoardTarifasFunction", value=tarifas.function_name)
