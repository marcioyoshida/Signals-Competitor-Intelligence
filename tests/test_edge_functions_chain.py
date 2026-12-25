"""#418: CloudFront Functions update one after another, or CloudFront throttles and the stack rolls back."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "infra"))

cdk = pytest.importorskip("aws_cdk")
from aws_cdk import assertions  # noqa: E402
from aws_cdk import aws_cloudfront as cloudfront  # noqa: E402

from edge_policy import update_one_at_a_time  # noqa: E402


def test_each_function_waits_for_the_one_before():
    stack = cdk.Stack(cdk.App(), "S")
    for n in "ABC":
        cloudfront.Function(stack, n, code=cloudfront.FunctionCode.from_inline("function handler(e){return e.request;}"))
    update_one_at_a_time([c for c in stack.node.find_all() if isinstance(c, cloudfront.CfnFunction)])
    res = assertions.Template.from_stack(stack).find_resources("AWS::CloudFront::Function")
    ids = list(res)
    assert len(ids) == 3
    assert [res[i].get("DependsOn") for i in ids] == [None, [ids[0]], [ids[1]]]


def test_the_app_chains_every_function_in_the_stack():
    src = (ROOT / "infra" / "app.py").read_text(encoding="utf-8")
    assert "update_one_at_a_time([c for c in self.node.find_all() if isinstance(c, cloudfront.CfnFunction)])" in src
