"""ADR 030 stack split: OncaFinancialsStack carries the monthly financials pipeline and the CPO radar,
with the grants they had in the main stack, and the main stack no longer defines them.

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

import financials_stack as fs  # noqa: E402

PROFILE = "arn:aws:bedrock:us-east-1:111111111111:application-inference-profile/abc123"
NAMES = {"digests_bucket": "onca-digests-111111111111", "raw_bucket": "onca-raw-111111111111",
         "entities_table": "Main-OncaEntitiesTable-AAAA", "kb_id": "KBID000001",
         "kb_data_source_id": "DSID000001",
         "alerts_topic_arn": "arn:aws:sns:us-east-1:111111111111:Main-OncaAlertsTopic-AAAA",
         "model_profiles": {"amazon.nova-lite-v1:0": PROFILE}}
APP_SRC = (ROOT / "infra" / "app.py").read_text(encoding="utf-8")
CDK_JSON = json.loads((ROOT / "infra" / "cdk.json").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def resources(tmp_path_factory):
    asset = tmp_path_factory.mktemp("lambda")
    (asset / "placeholder.py").write_text("", encoding="utf-8")
    app = cdk.App(outdir=str(tmp_path_factory.mktemp("cdk.out")))
    cdk.Tags.of(app).add("project", "onssa")
    stack = fs.OncaFinancialsStack(
        app, "OncaFinancialsStack", runtime=lambda_.Runtime.PYTHON_3_13, asset=asset,
        env=cdk.Environment(account="111111111111", region="us-east-1"), **NAMES)
    return assertions.Template.from_stack(stack).to_json()["Resources"]


def _of(resources, kind):
    return {k: v for k, v in resources.items() if v["Type"] == kind}


def _fn(resources, name):
    return next(v for v in _of(resources, "AWS::Lambda::Function").values()
                if v["Properties"]["FunctionName"] == name)


def _policy_of(resources, name):
    role = _fn(resources, name)["Properties"]["Role"]["Fn::GetAtt"][0]
    return json.dumps([v for v in _of(resources, "AWS::IAM::Policy").values()
                       if {"Ref": role} in v["Properties"]["Roles"]])


def test_seven_named_functions_one_state_machine_four_schedules(resources):
    names = sorted(v["Properties"]["FunctionName"] for v in _of(resources, "AWS::Lambda::Function").values())
    assert names == sorted([*fs.FUNCTIONS.values(), fs.CPO_RADAR_FUNCTION, fs.TARIFAS_FUNCTION])
    sm = _of(resources, "AWS::StepFunctions::StateMachine")
    assert [v["Properties"]["StateMachineName"] for v in sm.values()] == [fs.STATE_MACHINE_NAME]
    crons = sorted(v["Properties"]["ScheduleExpression"] for v in _of(resources, "AWS::Events::Rule").values())
    assert crons == ["cron(0 6 6 * ? *)", "cron(15 6 * * ? *)", "cron(15 8,12,16,20 * * ? *)",
                     "cron(30 7 16 * ? *)"]
    assert len(resources) < 60


def test_grants_match_what_the_main_stack_gave(resources):
    s = _policy_of(resources, fs.FUNCTIONS["soundness"])
    assert "bedrock:StartIngestionJob" in s and "knowledge-base/KBID000001" in s and "pilar3/*" in s
    r = _policy_of(resources, fs.CPO_RADAR_FUNCTION)
    assert PROFILE in r and "parameter/onca/api-key" in r and "nova-lite" in r
    t = _policy_of(resources, fs.FUNCTIONS["tone"])
    assert "sagemaker:InvokeEndpoint" in t and "dynamodb:" not in t
    for key in ("balancete", "cvm", "issuer_kpis"):
        p = _policy_of(resources, fs.FUNCTIONS[key])
        assert "Main-OncaEntitiesTable-AAAA" in p and "bedrock" not in p and "ssm:" not in p


def test_radar_env_and_pilar3_env(resources):
    env = _fn(resources, fs.CPO_RADAR_FUNCTION)["Properties"]["Environment"]["Variables"]
    assert json.loads(env["MODEL_PROFILES"]) == NAMES["model_profiles"] and env["ONCA_CPO_YT_QUOTA"] == "2000"
    env = _fn(resources, fs.FUNCTIONS["soundness"])["Properties"]["Environment"]["Variables"]
    assert env["ONCA_PILAR3_KB"] == "true" and env["ONCA_KB_DATA_SOURCE_ID"] == "DSID000001"


def test_failure_alarm_on_the_alerts_topic_with_its_own_name(resources):
    (alarm,) = _of(resources, "AWS::CloudWatch::Alarm").values()
    p = alarm["Properties"]
    assert p["AlarmName"] == fs.ALARM_NAME != "Onca-FinancialsPipeline"
    assert p["AlarmActions"] == [NAMES["alerts_topic_arn"]] and p["OKActions"] == [NAMES["alerts_topic_arn"]]
    # #395: the fee snapshot's errors page through the same alarm
    assert "onca-board-tarifas" in p["AlarmDescription"]
    assert any(m.get("Id") == "e" and m["MetricStat"]["Metric"]["MetricName"] == "Errors" for m in p["Metrics"])


def test_tarifas_snapshot_function(resources):
    f = _fn(resources, fs.TARIFAS_FUNCTION)["Properties"]
    assert f["Handler"] == "src.ingest.tarifas_history.lambda_handler" and f["Timeout"] == 900
    assert f["Environment"]["Variables"]["ONCA_TARIFAS_WORKERS"] == "3"
    p = _policy_of(resources, fs.TARIFAS_FUNCTION)
    assert "bedrock" not in p and "ssm:" not in p and "s3:PutObject" in p
    (cfg,) = _of(resources, "AWS::Lambda::EventInvokeConfig").values()
    assert cfg["Properties"]["MaximumRetryAttempts"] == 0


def test_context_is_validated():
    assert fs.financials_names(None) is None
    assert fs.financials_names(NAMES)["kb_id"] == "KBID000001"
    with pytest.raises(ValueError):
        fs.financials_names({**NAMES, "kb_id": "bad id"})
    with pytest.raises(ValueError):
        fs.financials_names({**NAMES, "model_profiles": {"x": "arn:aws:bedrock:us-east-1::foundation-model/x"}})


def test_wired_into_the_app_and_gone_from_the_main_stack():
    assert fs.financials_names(CDK_JSON["context"][fs.CONTEXT_KEY])
    assert "OncaFinancialsStack(" in APP_SRC
    for gone in ('"OncaFinancials",', '"OncaCpoRadar"', '"OncaFinancialsPipeline"', "OncaAlarmFinancialsPipeline"):
        assert gone not in APP_SRC, gone
