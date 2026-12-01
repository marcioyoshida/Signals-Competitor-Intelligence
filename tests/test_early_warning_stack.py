"""#397 M3: OncaEarlyWarningStack — least privilege, both tags, schedule, alarm, wired into the app.

Synthesizes the stack on its own into a bare app (seconds, no AWS calls).
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "infra"))

cdk = pytest.importorskip("aws_cdk")
from aws_cdk import assertions  # noqa: E402
from aws_cdk import aws_lambda as lambda_  # noqa: E402

import early_warning_stack as ews  # noqa: E402
from src.ml import ew_job  # noqa: E402

NAMES = {"digests_bucket": "onca-digests-111111111111",
         "alerts_topic_arn": "arn:aws:sns:us-east-1:111111111111:Main-OncaAlertsTopic-AAAA"}
APP_SRC = (ROOT / "infra" / "app.py").read_text(encoding="utf-8")
CDK_JSON = json.loads((ROOT / "infra" / "cdk.json").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def resources(tmp_path_factory):
    asset = tmp_path_factory.mktemp("lambda")
    (asset / "placeholder.py").write_text("", encoding="utf-8")
    app = cdk.App(outdir=str(tmp_path_factory.mktemp("cdk.out")))
    cdk.Tags.of(app).add("project", "onssa")
    stack = ews.OncaEarlyWarningStack(
        app, "OncaEarlyWarningStack", runtime=lambda_.Runtime.PYTHON_3_13, asset=asset,
        env=cdk.Environment(account="111111111111", region="us-east-1"), **NAMES)
    _STACK.append(stack)
    return assertions.Template.from_stack(stack).to_json()["Resources"]


_STACK: list = []


def _of(resources, kind):
    return [r for r in resources.values() if r["Type"] == kind]


def test_function_name_handler_and_environment(resources):
    (fn,) = _of(resources, "AWS::Lambda::Function")
    p = fn["Properties"]
    assert p["FunctionName"] == ews.FUNCTION_NAME and p["Handler"] == "src.ml.ew_job.lambda_handler"
    assert p["Environment"]["Variables"]["ONCA_DIGESTS_BUCKET"] == NAMES["digests_bucket"]
    assert p["ReservedConcurrentExecutions"] == 1
    tags = {t["Key"]: t["Value"] for t in p["Tags"]}
    assert tags.get("project") == "onssa" and tags.get("Project") == "onssa"


def test_iam_roles_never_carry_case_colliding_tag_keys(resources):
    # CloudFormation propagates STACK tags to every resource, IAM roles included, and IAM tag keys
    # are case-insensitive: "Project" + "project" on a role fails the deploy (2026-11-30, twice).
    stack_tags = {k.lower() for k in _STACK[0].tags.tag_values()}
    for role in _of(resources, "AWS::IAM::Role"):
        keys = [t["Key"].lower() for t in role["Properties"].get("Tags", [])]
        keys += [k for k in stack_tags if k not in keys]
        assert len(keys) == len(set(keys)), keys
    assert "Project" not in _STACK[0].tags.tag_values()


def test_iam_is_spelled_out_and_writes_only_scores(resources):
    stmts = [s for pol in _of(resources, "AWS::IAM::Policy") for s in pol["Properties"]["PolicyDocument"]["Statement"]]
    by = {s["Sid"]: s for s in stmts if "Sid" in s}
    assert by["WriteScores"]["Action"] == "s3:PutObject"
    assert by["WriteScores"]["Resource"] == f"arn:aws:s3:::{NAMES['digests_bucket']}/{ew_job.OUT_PREFIX}*"
    assert set(by["ReadInputs"]["Resource"]) == {
        f"arn:aws:s3:::{NAMES['digests_bucket']}/{ew_job.BALANCETE_KEY}",
        f"arn:aws:s3:::{NAMES['digests_bucket']}/{ew_job.MODEL_PREFIX}*",
        f"arn:aws:s3:::{NAMES['digests_bucket']}/{ew_job.OUT_PREFIX}*"}
    assert by["ModelPointer"]["Action"] == "ssm:GetParameter"
    assert ews.POINTER_PARAM == ew_job.POINTER_PARAM
    for s in stmts:
        acts = s["Action"] if isinstance(s["Action"], list) else [s["Action"]]
        assert not any(a.endswith("*") for a in acts), s     # no wildcard actions


def test_schedule_state_machine_and_alarm(resources):
    rules = _of(resources, "AWS::Events::Rule")
    assert sorted(r["Properties"]["ScheduleExpression"] for r in rules) == [
        "cron(0 7 21 * ? *)", "cron(0 7 7 * ? *)"]
    (sm,) = _of(resources, "AWS::StepFunctions::StateMachine")
    assert sm["Properties"]["StateMachineName"] == ews.STATE_MACHINE_NAME
    (alarm,) = _of(resources, "AWS::CloudWatch::Alarm")
    assert alarm["Properties"]["AlarmName"] == ews.ALARM_NAME
    assert alarm["Properties"]["AlarmActions"] == [NAMES["alerts_topic_arn"]]
    assert not _of(resources, "AWS::Lambda::Url") and not _of(resources, "AWS::Lambda::Permission")


def test_score_task_passes_the_execution_input_as_an_object(resources):
    (sm,) = _of(resources, "AWS::StepFunctions::StateMachine")
    body = sm["Properties"]["DefinitionString"]
    text = "".join(p if isinstance(p, str) else "" for p in body["Fn::Join"][1]) if isinstance(body, dict) else body
    params = json.loads(text)["States"]["ScoreTask"]["Parameters"]
    # payload_response_only: Resource is the function ARN itself and Parameters IS the payload
    # (the broken first deploy rendered it as the bare string "$").
    assert params == {"input.$": "$"}, params


def test_handler_accepts_wrapped_bare_and_junk_events(monkeypatch):
    seen = []
    monkeypatch.setenv("ONCA_DIGESTS_BUCKET", "b")
    monkeypatch.setattr(ew_job, "run", lambda bucket, force: seen.append(force) or {})
    for ev in ({"input": {"force": True}}, {"force": True}, {"input": {}}, "$", None):
        ew_job.lambda_handler(ev, None)
    assert seen == [True, True, False, False, False]


def test_context_is_validated_and_wired():
    assert ews.early_warning_names(None) is None
    with pytest.raises(ValueError):
        ews.early_warning_names({"digests_bucket": "x", "alerts_topic_arn": "nope"})
    assert ews.early_warning_names(CDK_JSON["context"][ews.CONTEXT_KEY])["digests_bucket"].startswith("onca-digests-")
    assert 'OncaEarlyWarningStack(app, "OncaEarlyWarningStack"' in APP_SRC
