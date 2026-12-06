"""CDK app for the Phase 1.5 Lambda prototype.

This deploys a scheduled Lambda that runs the ingestion prototype and can
later be extended to S3/DynamoDB persistence.
"""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path

import yaml
from edge_policy import apex_public_js, exec_exemption_js, public_paths_js, share_link_js, site_paths_js
from bedrock_profiles import model_profiles
from identity import DEMO_TENANTS, build_identity_pool, build_managed_login_branding
from aws_cdk import App, ArnFormat, CfnOutput, CfnTag, Duration, RemovalPolicy, SecretValue, Size, Stack, Tags
from aws_cdk import aws_bedrock as bedrock
from aws_cdk import aws_apigatewayv2 as apigwv2
from aws_cdk import aws_certificatemanager as acm
from aws_cdk import aws_apigatewayv2_authorizers as apigwv2_auth
from aws_cdk import aws_apigatewayv2_integrations as apigwv2_int
from aws_cdk import aws_cloudfront as cloudfront
from aws_cdk import aws_cognito as cognito
from aws_cdk import aws_cloudfront_origins as cf_origins
from aws_cdk import aws_cloudwatch as cloudwatch
from aws_cdk import aws_cloudwatch_actions as cw_actions
from aws_cdk import custom_resources as cr
from aws_cdk import aws_dynamodb as dynamodb
from aws_cdk import aws_events as events
from aws_cdk import aws_events_targets as targets
from aws_cdk import aws_iam as iam
from aws_cdk import aws_kms as kms
from aws_cdk import aws_ssm as ssm
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_lambda_destinations as lambda_dest
from aws_cdk import aws_s3 as s3
from aws_cdk import aws_s3_deployment as s3deploy
from aws_cdk import aws_s3_notifications as s3n
from aws_cdk import aws_s3vectors as s3vectors
from aws_cdk import aws_ses as ses
from aws_cdk import aws_sns as sns
from aws_cdk import aws_sns_subscriptions as sns_subs
from aws_cdk import aws_sqs as sqs
from aws_cdk import aws_stepfunctions as sfn
from aws_cdk import aws_stepfunctions_tasks as sfn_tasks

EMBEDDING_MODEL_ID = "amazon.titan-embed-text-v2:0"
# The shared api-key JSON (GOV_DADOS_TOKEN, ONCA_TAVILY_TOKEN, YOUTUBE_API_KEY, digest channels):
# an SSM SecureString since 2026-11-01 (#292), read through src/secretvalue.py. The aws/ssm key
# policy allows decryption through SSM in-account, so ssm:GetParameter is the only grant.
ONCA_API_KEY_PARAM_ARN = "arn:aws:ssm:{region}:{account}:parameter/onca/api-key"

# #291: every model a hosted Onça Lambda calls. Spend on a bare model id carries no tag, so
# 2026-10's Bedrock bill landed untagged; each id below gets a tagged application inference
# profile and the Lambdas invoke through it (src/synth/bedrock_llm.invoke_target).
BEDROCK_MODEL_IDS = ("amazon.nova-micro-v1:0", "amazon.nova-lite-v1:0", EMBEDDING_MODEL_ID)


VECTOR_DIMENSION = 1024


def _lambda_integ(id_: str, handler: lambda_.IFunction, **kw) -> apigwv2_int.HttpLambdaIntegration:
    """An HTTP API Lambda integration with ONE invoke permission per function (ADR 030 stack
    split). CDK's default adds a permission per route; 45 routes on 14 functions cost 31 of the
    stack's 500 resources. The source ARN stays this account's HTTP API, any stage and route."""
    return apigwv2_int.HttpLambdaIntegration(id_, handler, scope_permission_to_route=False, **kw)


REPO_ROOT = Path(__file__).resolve().parents[1]
LAMBDA_ASSET = REPO_ROOT / "build" / "lambda"

#: The ONE Lambda runtime for every function in this stack (#157). python3.11 runs on Amazon
#: Linux 2, which reached EOL 2026-06-30; python3.11 itself deprecates 2027-06-30. Staging MUST
#: build deps for the same version -- see the pip --python-version flag in buildspec.yml.
LAMBDA_RUNTIME = lambda_.Runtime.PYTHON_3_13
SITE_ASSET = REPO_ROOT / "src" / "dashboard" / "site"
WATCHLIST_CONFIG = REPO_ROOT / "config" / "watchlist.yaml"

# Dashboard basic-auth creds live in SSM (provisioned out-of-band by
# bootstrap.sh) so they survive a plain `cdk deploy` — otherwise a deploy with
# no ONCA_DASH_* env vars silently resets the password to the default.
DASH_USER_PARAM = "/onca/dashboard/basic-auth-user"
DASH_PASS_PARAM = "/onca/dashboard/basic-auth-pass"
OPERATOR_SECRET_PARAM = "/onca/dashboard/operator-secret"


def dashboard_credentials() -> tuple[str, str]:
    """Resolve dashboard basic-auth (user, pass) at synth time.

    Precedence per field: ONCA_DASH_* env override -> SSM Parameter Store ->
    built-in default. The CloudFront Function needs the literal string baked in,
    so we read the SecureString value directly via boto3 using the deployer's
    credentials (no stack IAM needed); it already lives base64'd in the deployed
    function, so SSM is just the durable source of truth.
    """
    user = os.environ.get("ONCA_DASH_USER")
    pw = os.environ.get("ONCA_DASH_PASS")
    if not (user and pw):
        try:
            import boto3

            ssm = boto3.client("ssm")
            if not user:
                user = ssm.get_parameter(Name=DASH_USER_PARAM)["Parameter"]["Value"]
            if not pw:
                pw = ssm.get_parameter(Name=DASH_PASS_PARAM, WithDecryption=True)[
                    "Parameter"
                ]["Value"]
        except Exception as exc:  # param missing / no creds — fall back below
            print(f"WARNING: dashboard creds not read from SSM ({DASH_PASS_PARAM}): {exc}")
    user = user or "onca"
    if not pw:
        pw = "warroom"  # prototype default — set the SSM param before real use
        print("WARNING: dashboard password not in env or SSM; using default 'warroom'")
    return user, pw


def operator_secret() -> str:
    """Resolve the operator-only secret at synth time (baked into the CloudFront
    Function literal, same pattern as dashboard_credentials()).

    #122: the shared tenant basic-auth password is not an operator credential — every
    SaaS tenant needs it just to reach the Cognito login screen, so it must never be
    sufficient on its own to read the full, unscoped feed.json. This is a SECOND,
    narrower secret known only to the operator, required in addition to basic-auth for
    the one raw-feed path curation tooling (?admin=1) still needs.
    """
    secret = os.environ.get("ONCA_OPERATOR_SECRET")
    if not secret:
        try:
            import boto3

            secret = boto3.client("ssm").get_parameter(
                Name=OPERATOR_SECRET_PARAM, WithDecryption=True
            )["Parameter"]["Value"]
        except Exception as exc:  # pragma: no cover - param missing / no creds
            print(f"WARNING: operator secret not read from SSM ({OPERATOR_SECRET_PARAM}): {exc}")
    if not secret:
        secret = "onca-operator-v1"  # prototype default — set the SSM param before real use
        print("WARNING: operator secret not in env or SSM; using an insecure default")
    return secret


class OncaPrototypeStack(Stack):
    def __init__(self, scope: object, id: str, **kwargs):
        super().__init__(scope, id, **kwargs)
        self.model_profiles = model_profiles(self, "app", BEDROCK_MODEL_IDS)
        # Cost-allocation tagging consolidated onto the single account-wide "project" key
        # (Tags.of(app).add("project", ...) below) — the separate "tr:project-name" tag this
        # stack used to carry was retired 2026-09-14 so every fork rolls up under one key.

        state_table = dynamodb.Table(
            self,
            "OncaStateTable",
            partition_key=dynamodb.Attribute(name="source", type=dynamodb.AttributeType.STRING),
            sort_key=dynamodb.Attribute(name="id", type=dynamodb.AttributeType.STRING),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=None,
        )

        # Entities registry (ADR 2026-08-17): single-table lookup by typed pk
        # (ENT#/ALIAS#/CNPJ#). Seeded from ENTITY_ALIASES; self-expands later.
        # This is THE commercial asset (ADR 002) — PITR + deletion_protection (#110/G2)
        # because ADR 018's journal rollback only recovers a field, not a lost table.
        entities_table = dynamodb.Table(
            self,
            "OncaEntitiesTable",
            partition_key=dynamodb.Attribute(name="pk", type=dynamodb.AttributeType.STRING),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=None,
            deletion_protection=True,
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(
                point_in_time_recovery_enabled=True
            ),
        )
        # Exposed so OTHER stacks in this same App (e.g. OncaGdeltBridgeStack's Receita
        # BigQuery discovery function) can reference it as a real CDK token — CDK wires
        # the CloudFormation cross-stack export/import automatically — instead of a
        # hardcoded physical table name, which would carry the random CDK-generated
        # suffix and break silently if this table were ever replaced.
        self.entities_table = entities_table

        # Phase D — per-tenant entitlement source of truth (ADR 002 Phase D + ADR 016).
        # tenant_id -> {tier ∈ entry|saas|sovereign, modules[]}. The read boundary scopes
        # the feed/agent to modules[]; tier selects the delivery plane. No record = no
        # entitlement (fail closed). PK reserved in ADR 001.
        tenant_config_table = dynamodb.Table(
            self,
            "OncaTenantConfig",
            partition_key=dynamodb.Attribute(
                name="tenant_id", type=dynamodb.AttributeType.STRING
            ),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.RETAIN,
            deletion_protection=True,  # #110/G2 — losing entitlement rows locks out every tenant
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(
                point_in_time_recovery_enabled=True
            ),
        )
        CfnOutput(self, "TenantConfigTable", value=tenant_config_table.table_name)

        # Agentic API keys (ADR: storefront/docs/adr-agentic-api-billing.md, pilot
        # docs/2026-09-13-adr025-adr025-agentic-api-billing.md). PK is the sha256 of the
        # raw secret — the secret itself is never stored. GSI lets the tenant's own
        # admin panel list/revoke its keys without a table scan.
        api_keys_table = dynamodb.Table(
            self,
            "OncaApiKeysTable",
            table_name="onca-api-keys",
            partition_key=dynamodb.Attribute(name="key_hash", type=dynamodb.AttributeType.STRING),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.RETAIN,
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(
                point_in_time_recovery_enabled=True
            ),
        )
        api_keys_table.add_global_secondary_index(
            index_name="tenant-index",
            partition_key=dynamodb.Attribute(name="tenant_id", type=dynamodb.AttributeType.STRING),
            sort_key=dynamodb.Attribute(name="key_id", type=dynamodb.AttributeType.STRING),
        )
        CfnOutput(self, "ApiKeysTable", value=api_keys_table.table_name)

        # Agentic API per-tenant, per-billing-cycle token usage — the metering input
        # Storefront's Stripe usage-reporting job reads (ADR, same doc as above).
        api_usage_table = dynamodb.Table(
            self,
            "OncaApiUsageTable",
            table_name="onca-api-usage",
            partition_key=dynamodb.Attribute(name="tenant_id", type=dynamodb.AttributeType.STRING),
            sort_key=dynamodb.Attribute(name="period", type=dynamodb.AttributeType.STRING),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.RETAIN,
        )
        CfnOutput(self, "ApiUsageTable", value=api_usage_table.table_name)

        # ADR 018 Phase 1b — append-only curation mutation journal (audit + rollback).
        # Separate table so it never bloats the entity scans; the registry writers below
        # get ONCA_CURATION_LOG_TABLE + write access.
        curation_log_table = dynamodb.Table(
            self,
            "OncaCurationLog",
            partition_key=dynamodb.Attribute(name="entity_id", type=dynamodb.AttributeType.STRING),
            sort_key=dynamodb.Attribute(name="ts", type=dynamodb.AttributeType.STRING),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.RETAIN,
            deletion_protection=True,  # #110/G2 — the audit/rollback trail itself
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(
                point_in_time_recovery_enabled=True
            ),
        )
        CfnOutput(self, "CurationLogTable", value=curation_log_table.table_name)

        # Provisioned out-of-band by infra/bootstrap.sh (account-level baseline
        # buckets, shared across future stacks) — import them, don't create them.
        digests_bucket = s3.Bucket.from_bucket_name(
            self,
            "OncaDigestsBucket",
            f"onca-digests-{self.account}",
        )
        raw_bucket = s3.Bucket.from_bucket_name(
            self,
            "OncaRawBucket",
            f"onca-raw-{self.account}",
        )

        # Phase 2 Stage A: Bedrock Knowledge Base backed by S3 Vectors (not
        # OpenSearch Serverless — see CLAUDE.md). Feeds correlation logic
        # (Stage B, not yet built) with a queryable, citable document corpus.
        vector_bucket = s3vectors.CfnVectorBucket(
            self,
            "OncaVectorBucket",
            vector_bucket_name=f"onca-vectors-{self.account}",
        )
        vector_index = s3vectors.CfnIndex(
            self,
            "OncaVectorIndex",
            vector_bucket_name=vector_bucket.vector_bucket_name,
            # Renamed (…-v2) because the metadata_configuration below forces index
            # replacement, and CloudFormation cannot replace a custom-named resource
            # in place — the new name lets it create-new then delete-old. The KB +
            # data source are renamed in step with it for the same reason.
            index_name="onca-corpus-v2",
            data_type="float32",
            dimension=VECTOR_DIMENSION,
            distance_metric="cosine",
            # S3 Vectors caps *filterable* metadata at 2048 bytes/vector. Bedrock stores
            # the chunk text (AMAZON_BEDROCK_TEXT) and the source-metadata blob
            # (AMAZON_BEDROCK_METADATA) as metadata; if they're left filterable, every
            # chunk with a real body blows the cap and fails to index (the full-text
            # docs were being silently dropped). Mark the two Bedrock-reserved keys
            # non-filterable so only our small attributes filter.
            metadata_configuration=s3vectors.CfnIndex.MetadataConfigurationProperty(
                non_filterable_metadata_keys=[
                    "AMAZON_BEDROCK_METADATA",
                    "AMAZON_BEDROCK_TEXT",
                ]
            ),
        )
        vector_index.add_dependency(vector_bucket)

        kb_role = iam.Role(
            self,
            "OncaKnowledgeBaseRole",
            assumed_by=iam.ServicePrincipal("bedrock.amazonaws.com"),
        )
        raw_bucket.grant_read(kb_role)
        kb_role.add_to_policy(
            iam.PolicyStatement(
                actions=["bedrock:InvokeModel"],
                resources=[f"arn:aws:bedrock:{self.region}::foundation-model/{EMBEDDING_MODEL_ID}"],
            )
        )
        kb_role.add_to_policy(
            iam.PolicyStatement(
                actions=["s3vectors:*"],
                resources=[vector_bucket.attr_vector_bucket_arn, vector_index.attr_index_arn],
            )
        )

        knowledge_base = bedrock.CfnKnowledgeBase(
            self,
            "OncaKnowledgeBase",
            name="onca-corpus-v2",  # replaced with the index (see index rename note)
            role_arn=kb_role.role_arn,
            knowledge_base_configuration=bedrock.CfnKnowledgeBase.KnowledgeBaseConfigurationProperty(
                type="VECTOR",
                vector_knowledge_base_configuration=bedrock.CfnKnowledgeBase.VectorKnowledgeBaseConfigurationProperty(
                    embedding_model_arn=f"arn:aws:bedrock:{self.region}::foundation-model/{EMBEDDING_MODEL_ID}",
                ),
            ),
            storage_configuration=bedrock.CfnKnowledgeBase.StorageConfigurationProperty(
                type="S3_VECTORS",
                s3_vectors_configuration=bedrock.CfnKnowledgeBase.S3VectorsConfigurationProperty(
                    vector_bucket_arn=vector_bucket.attr_vector_bucket_arn,
                    index_arn=vector_index.attr_index_arn,
                ),
            ),
        )
        knowledge_base.add_dependency(vector_index)
        knowledge_base.node.add_dependency(kb_role)

        data_source = bedrock.CfnDataSource(
            self,
            "OncaKnowledgeBaseDataSource",
            knowledge_base_id=knowledge_base.attr_knowledge_base_id,
            name="onca-raw-corpus-v2",  # replaced with the KB (see index rename note)
            data_source_configuration=bedrock.CfnDataSource.DataSourceConfigurationProperty(
                type="S3",
                s3_configuration=bedrock.CfnDataSource.S3DataSourceConfigurationProperty(
                    bucket_arn=raw_bucket.bucket_arn,
                ),
            ),
            vector_ingestion_configuration=bedrock.CfnDataSource.VectorIngestionConfigurationProperty(
                chunking_configuration=bedrock.CfnDataSource.ChunkingConfigurationProperty(
                    chunking_strategy="FIXED_SIZE",
                    fixed_size_chunking_configuration=bedrock.CfnDataSource.FixedSizeChunkingConfigurationProperty(
                        max_tokens=300,
                        overlap_percentage=10,
                    ),
                ),
            ),
        )

        watchlist = yaml.safe_load(WATCHLIST_CONFIG.read_text())

        func = lambda_.Function(
            self,
            "OncaLambdaPrototype",
            runtime=LAMBDA_RUNTIME,
            handler="src.ingest.lambda_port.lambda_handler",
            code=lambda_.Code.from_asset(str(LAMBDA_ASSET)),
            # Ingest does many sequential live fetches (BCB/CVM/SEC/IF.data,
            # rate-limited); 5 min was too tight and timed out. Give it the
            # Lambda max headroom so the pipeline's ingest step completes.
            timeout=Duration.minutes(15),
            memory_size=1024,
            # #104: a live Receita shard fetch needs room for a ~320-350MB zip in /tmp
            # (default 512MB is too tight). Live-tested 2026-09-08 — harmless to keep even
            # though the fetch itself isn't enabled by default (see ONCA_INGEST_RECEITA_BULK).
            ephemeral_storage_size=Size.mebibytes(1024),
            environment={
                "PYTHONPATH": "/var/task",
                # #104 (#14 Stage 2): Receita CNPJ bulk live shard fetch. RETIRED 2026-09-23 —
                # was ON 2026-09-20→23 and genuinely working (confirmed live via CloudWatch:
                # `Receita bulk CNAE (live shard N): candidates=25305 already=101 proposed=25
                # no_name=36`), NOT the silent failure an earlier assumption in this repo's
                # history guessed it might be — correcting that record here.
                #
                # Superseded by `src/ingest/receita_bigquery.py` /
                # `infra/gdelt_bridge.py`'s `ReceitaBigqueryFn` (its own isolated, dedicated
                # Lambda on its own daily schedule): one query against the public
                # `basedosdados.br_me_cnpj` BigQuery mirror covers the FULL active FS-CNAE
                # universe in ~44s (vs. this path's ~61s/run covering only 1 of 9 rotating
                # shards), fixes a real live gap this path still has (9-66 candidates/run
                # dropped for lack of a name — the new path LEFT JOINs `empresas` for razão
                # social and measured `no_name=0` on its first live run), and runs in its OWN
                # budget instead of the shared, already-tight main ingest Lambda's. Kept OFF
                # rather than deleted — the code, tests, and shard-fetch mechanics all still
                # work and are a documented fallback if the BigQuery mirror ever goes stale.
                "ONCA_INGEST_RECEITA_BULK": "false",
                "ONCA_RECEITA_BULK_MAX_PROPOSE": "25",
                "ONCA_RECEITA_SOURCE_TIMEOUT_SEC": "240",
                "ONCA_STATE_TABLE": state_table.table_name,
                "ONCA_ENTITIES_TABLE": entities_table.table_name,
                "ONCA_DIGESTS_BUCKET": digests_bucket.bucket_name,
                # Entity discovery (ADR 011): CVM FIAGRO structured sync → registry.
                # Flipped LIVE 2026-08-29 after a read-only dry-run + name-quality
                # gate (auto-create only ticker/clean-brand funds; junk → review).
                "ONCA_ENTITY_DISCOVERY": "true",
                "ONCA_ENTITY_DISCOVERY_AUTOCREATE": "true",
                "ONCA_FIAGRO_MIN_PL": "50000000",
                # FII structured registry sync (#102). Floors on the ativo_passivo
                # Total_Investido size proxy (100mi keeps the roster to substantial,
                # mostly listed funds; ~886 funds clear 50mi, fewer at 100mi).
                "ONCA_FII_MIN_PL": "100000000",
                # General NER harvest (#14 Stage 3 / #105): propose-only company
                # candidates from the narrative corpus. Enabled after a live precision
                # eval (2026-09-07): tightening the trigger to FS-specific sector words
                # dropped out-of-domain issuer noise, and keeping the "Banco X" prefix in
                # the surface closed the known-entity leak → 0 false proposals on 30d.
                # min_mentions defaults to 3 in the handler (conservative).
                "ONCA_NER_HARVEST": "true",
                # #107 web-search expansion (Tavily): extend NER discovery with live search
                # so it reaches firms the daily ingest never mentions. Propose-only; inert
                # unless the ONCA_TAVILY_TOKEN secret is set (fail-closed in the client).
                "ONCA_SEARCH_EXPANSION": "true",
                "ONCA_SEARCH_PER_QUERY": "8",
                "ONCA_SEARCH_MIN_MENTIONS": "1",
                "ONCA_LOOKBACK_DAYS": str(watchlist.get("lookback_days", 7)),
                "ONCA_COMPETITORS": ",".join(watchlist.get("competitors", [])),
                # Pix: empty ISPB list = rank all institutions (noisier).
                "ONCA_COMPETITOR_ISPB": ",".join(
                    str(x) for x in (watchlist.get("competitor_ispb") or [])
                ),
                "ONCA_PIX_MOVE_THRESHOLD_PCT": str(
                    watchlist.get("pix_move_threshold_pct", 15.0)
                ),
                # Juros médios: empty competitors = all institutions; empty
                # modalities + use_defaults=true → DEFAULT_MODALITY_FILTERS in code.
                "ONCA_JUROS_COMPETITORS": ",".join(
                    str(x) for x in (watchlist.get("juros_competitors") or [])
                ),
                "ONCA_JUROS_MODALITIES": ",".join(
                    str(x) for x in (watchlist.get("juros_modalities") or [])
                ),
                "ONCA_JUROS_USE_DEFAULT_MODALITIES": (
                    "true" if watchlist.get("juros_use_default_modalities", True) else "false"
                ),
                "ONCA_JUROS_MOVE_THRESHOLD_PCT": str(
                    watchlist.get("juros_move_threshold_pct", 10.0)
                ),
                "ONCA_OFERTAS_LOOKBACK_DAYS": str(
                    watchlist.get("ofertas_lookback_days", 30)
                ),
                "ONCA_OFERTAS_WATCHLIST": ",".join(
                    str(x) for x in (watchlist.get("ofertas_watchlist") or [])
                ),
                "ONCA_OFERTAS_USE_COMPETITORS": (
                    "true"
                    if watchlist.get("ofertas_use_competitors_watchlist", True)
                    else "false"
                ),
                # CVM material facts (Fato Relevante / Comunicado ao Mercado).
                "ONCA_FATOS_LOOKBACK_DAYS": str(watchlist.get("fatos_lookback_days", 45)),
                "ONCA_FATOS_WATCHLIST": ",".join(
                    str(x) for x in (watchlist.get("fatos_watchlist") or [])
                ),
                "ONCA_FATOS_USE_COMPETITORS": (
                    "true" if watchlist.get("fatos_use_competitors", True) else "false"
                ),
                "ONCA_FATOS_CATEGORIES": ",".join(
                    str(x) for x in (watchlist.get("fatos_categories") or [])
                ),
                # Diário Oficial (SUSEP / CADE / BACEN acts naming a competitor).
                "ONCA_DOU_LOOKBACK_DAYS": str(watchlist.get("dou_lookback_days", 30)),
                "ONCA_DOU_WATCHLIST": ",".join(
                    str(x) for x in (watchlist.get("dou_watchlist") or [])
                ),
                "ONCA_DOU_USE_COMPETITORS": (
                    "true" if watchlist.get("dou_use_competitors", True) else "false"
                ),
                # Trade-press (Google News RSS) — brand-name queries.
                "ONCA_NEWS_LOOKBACK_DAYS": str(watchlist.get("news_lookback_days", 14)),
                # One Google-News HTTP per term: cap must cover the whole registry
                # (121 terms and growing) or the newest entities past the cap are
                # silently never queried. Budget raised to fit ~1.1s/term within
                # the 900s Lambda timeout (news runs as its own branch).
                "ONCA_NEWS_MAX_TERMS": str(watchlist.get("news_max_terms", 200)),
                # Per-source wall-clock cap (SIGALRM). Cut 300 -> 180 after the
                # 2026-09-08..12 structured-ingest 900s timeouts: 300s x a few slow
                # sources exhausts the whole Lambda budget, and the slowest LEGITIMATE
                # source observed live is ~143s (BCB autorizações). The budget also
                # re-arms now (lambda_port._source_budget), so it can no longer be
                # swallowed by a best-effort `except Exception` inside a source.
                "ONCA_SOURCE_TIMEOUT_SEC": str(watchlist.get("source_timeout_sec", 180)),
                # Headroom between the last source and the 900s ceiling for the digest
                # write + entity persistence tail.
                "ONCA_INGEST_RESERVE_SEC": "45",
                # IF.data returns ~1,422 institutions and resolve_entities costs
                # ~200-600ms per name (CPU-bound pass over the whole alias map), i.e.
                # ~320-840s uncapped — the source that ate the entire 900s ingest
                # budget. IF.data is QUARTERLY, so the walk is now incremental: this
                # many names per run (rows sorted by share DESC), cursor persisted in
                # bcb_ifdata/index.json, then the source no-ops until the next quarter.
                "ONCA_IFDATA_MAX_RESOLVE": "150",
                "ONCA_NEWS_WATCHLIST": ",".join(
                    str(x) for x in (watchlist.get("news_watchlist") or [])
                ),
                "ONCA_NEWS_USE_COMPETITORS": (
                    "true" if watchlist.get("news_use_competitors", True) else "false"
                ),
                # SEC EDGAR — payments/US-listed fintechs; empty tickers = skip.
                "ONCA_SEC_TICKERS": ",".join(
                    str(x) for x in (watchlist.get("sec_tickers") or [])
                ),
                "ONCA_SEC_LOOKBACK_DAYS": str(
                    watchlist.get("sec_lookback_days", 365)
                ),
                "ONCA_SEC_USER_AGENT": str(
                    watchlist.get("sec_user_agent")
                    or "Onca Competitive Intelligence marcioyoshida@gmail.com"
                ),
                "ONCA_INF_DIARIO_WATCHLIST": ",".join(
                    str(x) for x in (watchlist.get("inf_diario_watchlist") or [])
                ),
                "ONCA_INF_DIARIO_USE_COMPETITORS": (
                    "true"
                    if watchlist.get("inf_diario_use_competitors_watchlist", True)
                    else "false"
                ),
                "ONCA_INF_DIARIO_MOVE_THRESHOLD_PCT": str(
                    watchlist.get("inf_diario_move_threshold_pct", 10.0)
                ),
                "ONCA_INF_DIARIO_TOP_N": str(
                    watchlist.get("inf_diario_top_n") or ""
                ),
                "ONCA_RAW_BUCKET": raw_bucket.bucket_name,
                "ONCA_KB_ID": knowledge_base.attr_knowledge_base_id,
                "ONCA_KB_DATA_SOURCE_ID": data_source.attr_data_source_id,
                # Receita Federal CNPJ (QSA) enrichment of new entrants.
                "ONCA_RECEITA_ENRICH": "true",
                "ONCA_RECEITA_MAX": "15",
                # #77 (E1): SUSEP supervised-entities registry (insurance entrants). Small CSV,
                # seed-suppressed first run — safe to enable by default.
                "ONCA_INGEST_SUSEP": "true",
                # #78 (E3): SPA/MF authorized betting operators (~82 cos). Small XLSX,
                # seed-suppressed — the authorized list IS the entrant feed. Safe on by default.
                "ONCA_INGEST_SPA": "true",
                # #79 (E2): PREVIC EFPC base-cadastral (~447 EFPCs). Direct XLSX, seed-suppressed.
                "ONCA_INGEST_PREVIC": "true",
                # #103: promote NEW non-fintech regulated entrants (insurers/bookmakers/EFPCs/
                # CVM participants) that classify to a confident industry into the Entity Master
                # (else signal-only). Bounded (deltas only) → safe on.
                "ONCA_ENTITIES_AUTOCREATE_REGULATED": "true",
                # #103: one-time-style roster BACKFILL of the bounded SPA (betting, ~82) + SUSEP
                # (insurance, ~233) licensed rosters into the Entity Master — budget-capped per
                # run, idempotent by CNPJ, fills over runs. PREVIC/CVM stay on the signal path.
                "ONCA_PROMOTE_REGULATED": "true",
                "ONCA_PROMOTE_MAX_NEW": "40",
            },
        )
        state_table.grant_read_write_data(func)
        entities_table.grant_read_write_data(func)
        curation_log_table.grant_write_data(func)  # ADR 018 Phase 1b
        func.add_environment("ONCA_CURATION_LOG_TABLE", curation_log_table.table_name)
        digests_bucket.grant_put(func)
        digests_bucket.grant_read(func)  # #14 NER harvest reads recent narratives (ListBucket)
        # GOV_DADOS_TOKEN access (#63 / Tier-3): the ingester reads the token from the
        # /onca/api-key parameter (via src/secretvalue.py) to reach the dados.gov.br catalog. The token now
        # authenticates and catalog search/resource-resolution work live. Grant read on
        # that one secret so any dados.gov.br source can use it.
        func.add_to_role_policy(
            iam.PolicyStatement(
                actions=["ssm:GetParameter"],   # SecureString, aws/ssm key (#292)
                resources=[ONCA_API_KEY_PARAM_ARN.format(region=self.region, account=self.account)],
            )
        )
        # consumidor.gov.br (#63) stays default-off: the catalog resolves its resources to
        # dados.mj.gov.br, which is currently NXDOMAIN (the MJ open-data host is dead), so
        # the file is unreachable through the catalog too. Flip ONCA_CONSUMIDOR_GOV=true
        # once a live resource host is confirmed.
        raw_bucket.grant_put(func)
        func.add_to_role_policy(
            iam.PolicyStatement(
                actions=["bedrock:StartIngestionJob"],
                resources=[knowledge_base.attr_knowledge_base_arn],
            )
        )

        # Phase 2 Stage B: synthesis / correlation Lambda (digest-first;
        # optional KB Retrieve + Converse when quotas allow).
        synth = lambda_.Function(
            self,
            "OncaSynthesisLambda",
            runtime=LAMBDA_RUNTIME,
            handler="src.synth.lambda_handler.lambda_handler",
            code=lambda_.Code.from_asset(str(LAMBDA_ASSET)),
            timeout=Duration.minutes(5),
            # 1536MB ≈ 1 vCPU (Lambda CPU scales with memory). candidate
            # extraction is CPU-bound on resolve_entities, whose cost grows with
            # the registry (discovery keeps adding entities); 512MB (~0.36 vCPU)
            # risked the 5-min timeout. Pairs with resolve_entities memoization.
            memory_size=1536,
            environment={
                "PYTHONPATH": "/var/task",
                "ONCA_DIGESTS_BUCKET": digests_bucket.bucket_name,
                "ONCA_RAW_BUCKET": raw_bucket.bucket_name,
                "ONCA_KB_ID": knowledge_base.attr_knowledge_base_id,
                "ONCA_ENTITIES_TABLE": entities_table.table_name,
                # Deferred news-commit (issue #23): synth marks the fetched news
                # ids seen only after it has consumed the slice, so it needs the
                # trade_press seen-set state table.
                "ONCA_STATE_TABLE": state_table.table_name,
                # Narratives synthesised per run. Raised 10->30 as the registry
                # grew past 120 entities (#14/#16/#18/#25/#26/#27): a cap of 10
                # starved lower-ranked entities of a narrative slot, so their
                # (now un-burned, #23) news never surfaced and they read silent.
                # Comfortably within the 5-min synth budget at nova-lite cost.
                "ONCA_SYNTH_MAX_CANDIDATES": "30",
                # Live synthesis on: Titan V2 embed quota (60 RPM, approved
                # 2026-08-10) unblocked KB ingestion; nova-lite Converse + KB
                # Retrieve verified against this account 2026-08-13.
                "ONCA_SYNTH_USE_LLM": "true",
                "ONCA_SYNTH_USE_KB": "true",
                # Emit-on-change: only surface narratives when an entity's
                # signals actually changed (new doc / threshold move), so the
                # feed reports change, not daily steady-state restatements.
                "ONCA_SYNTH_CHANGE_ONLY": "true",
                # Quality bar: multi-lens preferred; solo only for new high-value.
                "ONCA_SYNTH_MIN_LENSES": "2",
                # Aligned with the dashboard's MÉDIO tier floor (real scoring v1).
                "ONCA_SYNTH_MIN_SCORE": "0.40",
                "ONCA_SYNTH_MIN_FUND_PL": "100000000",
                "ONCA_ROUTER_MODEL_ID": "amazon.nova-micro-v1:0",
                "ONCA_SYNTH_MODEL_ID": "amazon.nova-lite-v1:0",
            },
        )
        digests_bucket.grant_read(synth)
        digests_bucket.grant_put(synth)
        raw_bucket.grant_read(synth)
        entities_table.grant_read_write_data(synth)
        curation_log_table.grant_write_data(synth)  # ADR 018 Phase 1b
        synth.add_environment("ONCA_CURATION_LOG_TABLE", curation_log_table.table_name)
        state_table.grant_read_write_data(synth)  # deferred news seen-commit (#23)
        synth.add_to_role_policy(
            iam.PolicyStatement(
                actions=[
                    "bedrock:Retrieve",
                    "bedrock:RetrieveAndGenerate",
                ],
                resources=[knowledge_base.attr_knowledge_base_arn],
            )
        )
        synth.add_to_role_policy(
            iam.PolicyStatement(
                actions=[
                    "bedrock:InvokeModel",
                    "bedrock:Converse",
                ],
                resources=[
                    f"arn:aws:bedrock:{self.region}::foundation-model/*",
                    f"arn:aws:bedrock:{self.region}:{self.account}:inference-profile/*",
                ],
            )
        )

        # Phase 3 warroom dashboard: static site (S3 + CloudFront), fed by a
        # pre-aggregated feed.json. No API/backend — data changes once daily, so
        # a static file keeps cost at the CloudFront request floor (no idle cost).
        site_bucket = s3.Bucket(
            self,
            "OncaDashboardSite",
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            enforce_ssl=True,
        )

        # Basic auth at the CloudFront edge (viewer-request). Prototype gate for a
        # competitive-intel feed. Credentials resolve from SSM (durable across
        # deploys) with an ONCA_DASH_* env override — see dashboard_credentials().
        dash_user, dash_pass = dashboard_credentials()
        basic = base64.b64encode(f"{dash_user}:{dash_pass}".encode()).decode()
        auth_fn = cloudfront.Function(
            self,
            "OncaDashboardBasicAuth",
            code=cloudfront.FunctionCode.from_inline(
                "function handler(event) {\n"
                "  var r = event.request; var h = r.headers;\n"
                "  // Clean-route rewrite (v2 multi-context dashboards), evaluated\n"
                "  // BEFORE the basic-auth gate: /app (the profile-driven router that\n"
                "  // renders the industry licensed to the Cognito login), /admin,\n"
                "  // /newentry, /adquirencia, /fintech, /seguros, /wealth (with or\n"
                "  // without a trailing slash) map to their /v2/<ctx>/index.html object.\n"
                "  // The root '/', /entry/*, static assets and every /api/* behavior\n"
                "  // pass through untouched; auth still gates everything below.\n"
                '  var routes = { "/app": "app", "/admin": "admin", "/newentry": "newentry",\n'
                '    "/adquirencia": "adquirencia", "/fintech": "fintech",\n'
                '    "/seguros": "seguros", "/wealth": "wealth" };\n'
                "  var key = r.uri;\n"
                '  if (key.length > 1 && key.charAt(key.length - 1) === "/") {\n'
                "    key = key.substring(0, key.length - 1);\n"
                "  }\n"
                + share_link_js()
                + site_paths_js(SITE_ASSET) +
                '  if (key === "/exec" || key === "/executivo") { r.uri = "/v3/index.html"; }\n'
                '  else if (routes[key]) { r.uri = "/v2/" + routes[key] + "/index.html"; }\n'
                "  // Generic directory-index for S3-served paths so a raw trailing-slash URL\n"
                "  // (e.g. /v2/admin/, /entry/) resolves to its index.html object instead of\n"
                "  // 403-ing on a nonexistent 'directory' key. /api/* is Lambda-backed — never\n"
                "  // rewrite it (a trailing slash there is a real path segment).\n"
                '  else if (r.uri.charAt(r.uri.length - 1) === "/" && r.uri.indexOf("/api/") !== 0) {\n'
                '    r.uri = r.uri + "index.html";\n'
                "  }\n"
                + exec_exemption_js() +
                f'  var expected = "Basic {basic}";\n'
                + apex_public_js() +
                "  if (!h.authorization || h.authorization.value !== expected) {\n"
                "    return { statusCode: 401, statusDescription: 'Unauthorized',\n"
                "      headers: { 'www-authenticate': { value: 'Basic realm=\"Onca Warroom\"' } } };\n"
                "  }\n"
                "  if (redir) { return { statusCode: redir === '/404.html' ? 302 : 301, statusDescription: 'Redirect',\n"
                "    headers: { location: { value: redir } } }; }\n"
                "  // #122: the shared tenant basic-auth password above is NOT an operator\n"
                "  // credential — every SaaS tenant needs it just to reach the Cognito login\n"
                "  // screen, so it must never be sufficient on its own to read the full,\n"
                "  // unscoped feed.json (every tenant's data, not just the caller's own). A\n"
                "  // second, narrower secret is required for this one path; curation tooling\n"
                "  // (?admin=1) passes it as ?opkey=. #237: feed.entry.json carries EVERY Entry\n"
                "  // vertical, but Entry is now sold per module — clients read their own scope\n"
                "  // via /api/feed, so the static slice is operator-only too.\n"
                '  if (key === "/feed.json" || key === "/feed.entry.json") {\n'
                "    var q = r.querystring || {};\n"
                f'    if (!q.opkey || q.opkey.value !== "{operator_secret()}") {{\n'
                "      return { statusCode: 403, statusDescription: 'Forbidden' };\n"
                "    }\n"
                "  }\n"
                "  // #213: the same shared-password gap on the operator control plane. These\n"
                "  // paths reach origin-secret Lambdas that treat a JWT-less caller as the\n"
                "  // OPERATOR (act_api._authorize -> elevated), so basic-auth alone let any\n"
                "  // tenant list/edit radar subjects, roll back fields, revoke sessions, run\n"
                "  // the pipeline. Require the operator secret: as ?opkey on the admin PAGE\n"
                "  // (a navigation can't set headers) and as x-onca-opkey on the APIs (sent by\n"
                "  // oacFetch from the page's ?opkey). Tenants write via /api/me/act (Cognito\n"
                "  // JWT, untouched here). The header is stripped before the origin.\n"
                '  var u = r.uri;\n'
                '  if (u.indexOf("/v2/admin/") === 0) {\n'
                "    var qa = r.querystring || {};\n"
                f'    if (!qa.opkey || qa.opkey.value !== "{operator_secret()}") {{\n'
                "      // a PAGE: send the person to the branded 403 (JS 1.0 functions can't return a\n"
                "      // body). The API/feed gates keep a bare 403 — their callers read the status.\n"
                "      return { statusCode: 302, statusDescription: 'Found',\n"
                "        headers: { location: { value: '/403.html' } } };\n"
                "    }\n"
                "  }\n"
                '  if (u.indexOf("/api/act") === 0 || u.indexOf("/api/run") === 0 || u.indexOf("/api/review") === 0) {\n'
                '    var ok = h["x-onca-opkey"];\n'
                f'    if (!ok || ok.value !== "{operator_secret()}") {{\n'
                "      return { statusCode: 403, statusDescription: 'Forbidden' };\n"
                "    }\n"
                '    delete h["x-onca-opkey"];\n'
                "  }\n"
                "  return r;\n"
                "}\n"
            ),
        )

        # Custom domain (onssa.org, registered/hosted in Cloudflare). The ACM cert
        # MUST live in us-east-1 regardless of the stack's own region — that's a
        # hard CloudFront requirement, not a stack default. DNS (the Cloudflare
        # CNAMEs for both the ACM validation records and the production apex/www
        # records pointing at this distribution's domain name) is managed
        # out-of-band via the Cloudflare API, not by CDK, since the zone lives
        # outside this AWS account.
        onssa_certificate = acm.Certificate.from_certificate_arn(
            self,
            "OnssaCertificate",
            "arn:aws:acm:us-east-1:668449743071:certificate/2960f6a1-139b-460d-be20-018726f1e146",
        )
        site_origin = cf_origins.S3BucketOrigin.with_origin_access_control(site_bucket)
        _default_behavior = cloudfront.BehaviorOptions(
            origin=site_origin,
            viewer_protocol_policy=cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
            function_associations=[
                cloudfront.FunctionAssociation(
                    function=auth_fn,
                    event_type=cloudfront.FunctionEventType.VIEWER_REQUEST,
                )
            ],
        )
        distribution = cloudfront.Distribution(
            self,
            "OncaDashboardCdn",
            default_root_object="index.html",
            domain_names=["onssa.org", "www.onssa.org"],
            certificate=onssa_certificate,
            default_behavior=_default_behavior,
            comment="Onca warroom dashboard",
            # Pilot traffic monitor: standard access logs to an auto-provisioned
            # S3 bucket (per-request detail — IP, URI, status, referer).
            enable_logging=True,
            log_file_prefix="cf-access/",
        )

        # #306 / ADR 016 (SaaS tier): per-tenant custom domains. A CloudFront MULTI-TENANT
        # distribution (SaaS Manager, ConnectionMode tenant-only) is the template: it carries the
        # same default behavior and, through `_add_behavior`, every path behavior below in the same
        # order, edge auth included. It serves nothing itself; each `tenant_domains` entry (cdk.json
        # context, written by scripts/provision_tenant_domain.py) becomes a distribution TENANT with
        # its own domain + ACM certificate. Read scoping is unchanged: /api/feed scopes by the signed-in
        # identity, exactly as on onssa.org. Multi-tenant distributions can't carry IPv6/PriceClass/
        # legacy logging settings (IPv6 lives on the connection group), hence the overrides.
        # Pricing (verified 2026-11-02): the first 10 distribution tenants are in the free tier.
        # `-c multi_tenant_cdn=false` builds the stack without the template (a deploy fallback).
        _mt_on = str(self.node.try_get_context("multi_tenant_cdn") or "true").lower() != "false"
        # A template distribution only accepts cloudfront-js-2.0 functions (live 2026-11-02
        # rollback). The live distribution keeps its own functions untouched; the template gets
        # js-2.0 twins built from the SAME code (2.0 runs the 1.0 ES5 code unchanged).
        _js2_twins: dict[str, Any] = {}

        def _js2(fn: Any) -> Any:
            key = fn.node.id
            if key not in _js2_twins:
                _js2_twins[key] = cloudfront.Function(
                    self, key + "Js2",
                    code=cloudfront.FunctionCode.from_inline(fn.node.default_child.function_code),
                    runtime=cloudfront.FunctionRuntime.JS_2_0,
                    comment="js-2.0 twin for the multi-tenant template (#306)")
            return _js2_twins[key]

        def _js2_assocs(assocs: Any) -> Any:
            return [cloudfront.FunctionAssociation(function=_js2(a.function), event_type=a.event_type)
                    for a in assocs or []]
        tenant_cdn = None if not _mt_on else cloudfront.Distribution(
            self,
            "OncaTenantCdn",
            default_root_object="index.html",
            default_behavior=cloudfront.BehaviorOptions(
                origin=site_origin,
                viewer_protocol_policy=cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
                function_associations=_js2_assocs(_default_behavior.function_associations),
            ),
            comment="Onca SaaS multi-tenant template (#306)",
        )
        _tenant_cfn = tenant_cdn.node.default_child if tenant_cdn else None
        if _tenant_cfn is not None:
            _tenant_cfn.add_property_override("DistributionConfig.ConnectionMode", "tenant-only")
            _tenant_cfn.add_property_deletion_override("DistributionConfig.IPV6Enabled")
        # Without a certificate CloudFront defaults to SNI + SSLv3, which it then rejects (live
        # 2026-11-02 rollback). The template carries the onssa.org cert, sni-only, TLS 1.2 (the
        # CloudFormation multi-tenant example's shape); each tenant overrides it with its own.
        if _tenant_cfn is not None:
            _tenant_cfn.add_property_override("DistributionConfig.ViewerCertificate", {
                "AcmCertificateArn": onssa_certificate.certificate_arn,
                "SslSupportMethod": "sni-only",
                "MinimumProtocolVersion": "TLSv1.2_2021",
            })
        tenant_domains = [d for d in (self.node.try_get_context("tenant_domains") or [])
                          if d.get("domain")] if tenant_cdn else []
        for _td in tenant_domains:
            if not _td.get("cert_arn"):
                continue   # certificate not issued yet: the tenant is created on a later deploy
            cloudfront.CfnDistributionTenant(
                self, "OncaTenant" + "".join(ch for ch in _td["tenant"].title() if ch.isalnum()),
                distribution_id=tenant_cdn.distribution_id,
                name=("onca-" + _td["tenant"])[:128],
                domains=[_td["domain"]],
                enabled=True,
                customizations=cloudfront.CfnDistributionTenant.CustomizationsProperty(
                    certificate=cloudfront.CfnDistributionTenant.CertificateProperty(arn=_td["cert_arn"])),
                tags=[CfnTag(key="tenant", value=_td["tenant"])],
            )

        def _add_behavior(path_pattern: str, origin: Any, **kw: Any) -> None:
            """Every path behavior goes on BOTH distributions, in the same order."""
            distribution.add_behavior(path_pattern, origin, **kw)
            if tenant_cdn is not None:
                if kw.get("function_associations"):
                    kw = {**kw, "function_associations": _js2_assocs(kw["function_associations"])}
                tenant_cdn.add_behavior(path_pattern, origin, **kw)

        # G5 (#113): the ONE genuinely public path on this distribution — no basic-auth
        # function association, unlike every other behavior here. "A prospect can see a
        # price without asking" (the issue's own done-when) requires a page reachable
        # without credentials; nothing else on this site is.
        _add_behavior(
            "/pricing.html",
            site_origin,
            viewer_protocol_policy=cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
        )

        # E2 (#154): the public conversion sample — the second and third
        # credential-free paths, for the same reason as /pricing.html above. A price
        # with no way to see the product is only half a funnel.
        #
        # `feed.sample.json` is listed EXPLICITLY, not as part of a wildcard next to
        # the other feeds. `feed.json` and `feed.entry.json` must stay behind the
        # basic-auth gate: the entry feed is the paid artifact and the full feed is
        # the whole corpus. What makes the sample publishable is not its filename but
        # `derive_sample_feed` — it withholds the officer block, the framework stores,
        # the depth sections and the entity roster before this path ever serves it.
        # The directory-index rewrite lives in the basic-auth Function, which these
        # behaviors deliberately do NOT carry — so a bare /sample or /docs would 403 on
        # a nonexistent S3 "directory" key (measured live for /sample). A separate,
        # auth-free function does only the rewrite, for every no-auth public path, not
        # one Function per path. Keeping it separate is the point: nothing on the
        # public side should be able to drift into granting or gating access.
        public_rewrite_fn = cloudfront.Function(
            self,
            "OncaPublicRewrite",
            code=cloudfront.FunctionCode.from_inline(
                "function handler(event) {\n"
                "  var r = event.request;\n"
                '  var routes = { "/sample": "/sample/index.html",\n'
                '                 "/sample/": "/sample/index.html",\n'
                '                 "/docs": "/docs/index.html",\n'
                '                 "/docs/": "/docs/index.html" };\n'
                "  if (routes[r.uri]) { r.uri = routes[r.uri]; }\n"
                + public_paths_js(SITE_ASSET) +
                "  return r;\n"
                "}\n"
            ),
        )
        _add_behavior(
            "/sample*",
            site_origin,
            viewer_protocol_policy=cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
            function_associations=[
                cloudfront.FunctionAssociation(
                    function=public_rewrite_fn,
                    event_type=cloudfront.FunctionEventType.VIEWER_REQUEST,
                )
            ],
        )
        _add_behavior(
            "/feed.sample.json",
            site_origin,
            viewer_protocol_policy=cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
            # no-store: a prospect landing the day after a pipeline run should see that
            # day's signals, not an edge-cached week-old copy that makes a live product
            # look abandoned.
            cache_policy=cloudfront.CachePolicy.CACHING_DISABLED,
        )

        # #180: the machine-readable front door — /llms.txt, /ai.txt, plus #235 /robots.txt and
        # /sitemap.txt (one "/*.txt" behavior: the site holds no other .txt, test-enforced) and /openapi.json. Public, describe-only.
        for _disc in ("/*.txt", "/openapi.json"):
            _add_behavior(
                _disc,
                site_origin,
                viewer_protocol_policy=cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
                # an unknown *.txt got S3's raw 403: the public function sends it to /404.html
                function_associations=[
                    cloudfront.FunctionAssociation(
                        function=public_rewrite_fn,
                        event_type=cloudfront.FunctionEventType.VIEWER_REQUEST,
                    )
                ] if _disc == "/*.txt" else None,
            )

        # E3 (#155): the Entry getting-started guide — same public, credential-free
        # class as /pricing.html and /sample/*. Static content, no feed to leak, so
        # there is no derive_*-style scoping concern here; the only thing this page
        # must not do is invent numbers, which is a copy discipline, not a code gate.
        _add_behavior(
            "/docs*",
            site_origin,
            viewer_protocol_policy=cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
            function_associations=[
                cloudfront.FunctionAssociation(
                    function=public_rewrite_fn,
                    event_type=cloudfront.FunctionEventType.VIEWER_REQUEST,
                )
            ],
        )

        # --- Phase C: identity (Cognito) — ADR 002 Decision 7 "7 gates 6" --------
        # Per-tenant identity is THE prerequisite for entitlement + the distribution
        # tiers (ADR 015/016): the shared basic-auth edge cannot attribute a request to
        # a tenant. This user pool is the identity provider; `tenant` + `tier` ride as
        # custom claims that onca-tenant-config (Phase D) authorizes against.
        # ADDITIVE — it does NOT yet gate the Lambda-URL APIs. Those are Lambda URLs
        # (no built-in authorizer), so JWT verification is a follow-on increment
        # (API Gateway JWT authorizer vs Lambda@Edge vs in-Lambda JWKS — see ADR).
        _acct = os.environ.get("CDK_DEFAULT_ACCOUNT", "signals")
        # #262: the pool + IdPs + clients + groups + CDK users are built by infra/identity.py, once
        # per pool. suffix "" is the ORIGINAL pool (immutable email — the bug), kept with every
        # logical id unchanged but no longer serving anything: no domains, no consumers, only the
        # pre-token trigger; it is removed in P5. "V2" (email required + MUTABLE, deletion
        # protection) is THE live pool since cutover step C (P3): it owns both Hosted-UI domains
        # and every consumer below — JWT authorizer, session broker, OAuth facade, act API — reads
        # `user_pool` / `user_pool_client` / `oauth_cognito_client`, which are V2's.
        _ident_legacy = build_identity_pool(self, "", distribution_domain=distribution.distribution_domain_name)
        _ident_v2 = build_identity_pool(self, "V2", distribution_domain=distribution.distribution_domain_name,
                                        email_mutable=True, deletion_protection=True,
                                        extra_hosts=[d["domain"] for d in tenant_domains])  # #306
        _ident = _ident_v2
        user_pool, user_pool_client = _ident.pool, _ident.client
        google_idp, apple_idp = _ident.google_idp, _ident.apple_idp
        CfnOutput(self, "OncaUserPoolV2Id", value=_ident_v2.pool.user_pool_id)
        CfnOutput(self, "OncaWarroomClientV2Id", value=_ident_v2.client.user_pool_client_id)
        CfnOutput(self, "OncaOAuthFacadeClientV2Id", value=_ident_v2.oauth_client.user_pool_client_id)
        CfnOutput(self, "LegacyUserPoolId", value=_ident_legacy.pool.user_pool_id)
        # Both Hosted-UI domains, moved here from the original pool (step B released them; domain
        # names are global). The prefix domain serves app builds before bridge 2; when the cert
        # context is set, auth.onssa.org is THE sign-in domain (session API, OAuth facade,
        # context.js/ask.js). Google/Apple keep both idpresponse URIs — same names, so nothing to
        # re-register. The ACM cert (us-east-1) is imported by ARN; the Cloudflare CNAME for
        # auth.onssa.org is out-of-band and must be repointed to the NEW AuthCustomDomainTarget
        # (a new Cognito-managed CloudFront distribution), DNS-only, not proxied.
        # Both domains serve MANAGED LOGIN (version 2): the Onça-branded, pt-BR sign-in page
        # (context.js/ask.js pass lang=pt-BR), not the classic gray Hosted UI. Managed login shows
        # a per-client style, so the branding exists before either domain switches to it.
        _login_branding = build_managed_login_branding(self, _ident_v2, "V2")
        user_pool_domain = user_pool.add_domain(
            "OncaHostedUi",
            cognito_domain=cognito.CognitoDomainOptions(domain_prefix=f"onca-{_acct}"),
            managed_login_version=cognito.ManagedLoginVersion.NEWER_MANAGED_LOGIN,
        )
        user_pool_domain.node.add_dependency(*_login_branding)
        _auth_cert = self.node.try_get_context("auth_domain_cert_arn") or ""
        auth_custom_domain = None
        if _auth_cert:
            auth_custom_domain = user_pool.add_domain(
                "OncaAuthCustomDomain",
                custom_domain=cognito.CustomDomainOptions(
                    domain_name=self.node.try_get_context("auth_domain") or "auth.onssa.org",
                    certificate=acm.Certificate.from_certificate_arn(self, "OncaAuthDomainCert", _auth_cert),
                ),
                managed_login_version=cognito.ManagedLoginVersion.NEWER_MANAGED_LOGIN,
            )
            auth_custom_domain.node.add_dependency(*_login_branding)
            # the target to CNAME auth.onssa.org at (DNS-only, not proxied)
            CfnOutput(self, "AuthCustomDomainTarget", value=auth_custom_domain.cloud_front_endpoint)
        _sign_in_base = (f"https://{auth_custom_domain.domain_name}" if auth_custom_domain
                         else user_pool_domain.base_url())
        CfnOutput(self, "UserPoolId", value=user_pool.user_pool_id)
        CfnOutput(self, "UserPoolClientId", value=user_pool_client.user_pool_client_id)
        if google_idp:
            # This is the redirect URI to register in the Google Cloud Console OAuth client —
            # Cognito's own federated-IDP callback path, not any URL in this app.
            CfnOutput(
                self, "GoogleOAuthRedirectUri",
                value=(
                    f"https://{auth_custom_domain.domain_name}/oauth2/idpresponse" if auth_custom_domain
                    else f"https://{user_pool_domain.domain_name}.auth.{self.region}"
                    ".amazoncognito.com/oauth2/idpresponse"
                ),
            )

        # Pre Token Generation trigger: resolves custom:tenant/custom:tier for a Google login
        # via a pre-registered email->tenant mapping (tenant_config.map_federated_email). Fires
        # on every token issuance, password logins included (fast no-op — they already have a
        # real custom:tenant from AdminCreateUser); only exists when Google login is wired, since
        # a password-only pool has no path that could ever reach a user with no tenant claim. See
        # lambda_pretoken.py for the full "why" (custom:tenant is immutable and Cognito creates a
        # federated user's record with no attribute list this app controls).
        pretoken_fn = None   # ADR 030 alarms reference it when Google login is wired
        if google_idp:
            federated_map_table = dynamodb.Table(
                self, "OncaFederatedTenantMapTable",
                partition_key=dynamodb.Attribute(
                    name="email", type=dynamodb.AttributeType.STRING),
                billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
                # #249: invite codes + redemption counters expire (src/dashboard/invites.py);
                # e-mail and sub links carry no ttl and never do
                time_to_live_attribute="ttl",
                removal_policy=RemovalPolicy.RETAIN,
                point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(
                    point_in_time_recovery_enabled=True
                ),
            )
            pretoken_fn = lambda_.Function(
                self, "OncaPreTokenGenFn",
                runtime=LAMBDA_RUNTIME,
                handler="src.dashboard.lambda_pretoken.lambda_handler",
                code=lambda_.Code.from_asset(str(LAMBDA_ASSET)),
                timeout=Duration.seconds(10),
                # 128 MB took ~7 s to load boto3 on a Google login, past Cognito's 5 s trigger
                # budget (live 2026-11-03 HTTP 500 on /exec). 512 MB = 4x the CPU.
                memory_size=512,
                environment={"ONCA_FEDERATED_MAP_TABLE": federated_map_table.table_name},
            )
            federated_map_table.grant_read_data(pretoken_fn)
            # Do NOT reference user_pool.user_pool_id/user_pool_arn anywhere on this function
            # (env or IAM policy) — add_trigger makes the POOL depend on the FUNCTION, so doing
            # so would create the function depending back on the pool right back (a two-node
            # circular dependency documented in docs/google-oauth-runbook.md). Cognito trigger
            # events always carry userPoolId in the payload if it's ever needed.
            # on both pools (each its own Lambda permission, scoped to that pool's ARN): the
            # original pool keeps it until P5 so its tokens stay well-formed if it is ever used.
            _ident_legacy.pool.add_trigger(cognito.UserPoolOperation.PRE_TOKEN_GENERATION, pretoken_fn)
            _ident_v2.pool.add_trigger(cognito.UserPoolOperation.PRE_TOKEN_GENERATION, pretoken_fn)

        # Industry + operator groups and the demo/fleet/QA users: infra/identity.py (#262).
        CfnOutput(
            self,
            "UserPoolHostedUi",
            value=(
                f"https://{user_pool_domain.domain_name}.auth."
                f"{self.region}.amazoncognito.com"
            ),
        )

        # --- Demo SaaS tenant provisioning (deploy-time, idempotent) --------------
        # ADR 016 SaaS-plane demo: four single-module `saas` tenants + one Cognito
        # user each (tenant/tier ride as custom claims the JWT authorizer forwards to
        # /api/feed). Provisioned ON DEPLOY so a fresh account has a working per-tenant
        # feed without a manual seed. tier=`saas` ⇒ unrestricted module allow-list
        # (see allowed_industries_for_tier), so writing these rows directly can NOT
        # weaken the entry-tier cap — a real `entry` tenant is still validated/capped
        # by put_tenant_config on provision. Kept in sync with the v2 dashboard
        # contexts: acquiring↔adquirencia, fintech↔fintech, insurance↔seguros,
        # wealth-management↔wealth (the newentry portal is entry-tier, not here).
        demo_tenants = list(DEMO_TENANTS)
        # onca-tenant-config rows via a single idempotent BatchWriteItem custom
        # resource (re-runs each deploy; PutRequest overwrites ⇒ self-healing). Mirrors
        # the {tenant_id, tier, modules, plane} shape put_tenant_config writes.
        _put_requests = [
            {
                "PutRequest": {
                    "Item": {
                        "tenant_id": {"S": tid},
                        "tier": {"S": "saas"},
                        "modules": {"L": [{"S": slug}]},
                        "plane": {"S": "saas"},
                    }
                }
            }
            for (tid, slug) in demo_tenants
        ]
        _seed_call = cr.AwsSdkCall(
            service="DynamoDB",
            action="batchWriteItem",
            parameters={"RequestItems": {tenant_config_table.table_name: _put_requests}},
            physical_resource_id=cr.PhysicalResourceId.of("onca-demo-tenant-seed"),
        )
        cr.AwsCustomResource(
            self,
            "OncaDemoTenantSeed",
            on_create=_seed_call,
            on_update=_seed_call,
            policy=cr.AwsCustomResourcePolicy.from_sdk_calls(
                resources=[tenant_config_table.table_arn]
            ),
            install_latest_aws_sdk=False,
        )

        # And a CloudWatch dashboard to watch pilot traffic at a glance.
        def _cf_metric(name: str, statistic: str) -> cloudwatch.Metric:
            return cloudwatch.Metric(
                namespace="AWS/CloudFront",
                metric_name=name,
                dimensions_map={
                    "DistributionId": distribution.distribution_id,
                    "Region": "Global",
                },
                statistic=statistic,
                period=Duration.hours(1),
            )

        traffic = cloudwatch.Dashboard(
            self,
            "OncaDashboardTraffic",
            dashboard_name="Onca-Warroom-Traffic",
        )
        traffic.add_widgets(
            cloudwatch.GraphWidget(
                title="Requests (hourly)",
                left=[_cf_metric("Requests", "Sum")],
                width=12,
            ),
            cloudwatch.GraphWidget(
                title="Error rate % (4xx / 5xx)",
                left=[
                    _cf_metric("4xxErrorRate", "Average"),
                    _cf_metric("5xxErrorRate", "Average"),
                ],
                width=12,
            ),
        )

        # Deploy the static frontend (index.html). prune=False so the Lambda's
        # feed.json isn't deleted on redeploys; invalidate index.html each time.
        s3deploy.BucketDeployment(
            self,
            "OncaDashboardDeploy",
            sources=[s3deploy.Source.asset(str(SITE_ASSET))],
            destination_bucket=site_bucket,
            distribution=distribution,
            # /entry/index.html = the retired ADR 016 Entry Portal, now a redirect to /exec
            # (#237: Entry is per-module, so clients read their own scope via /api/feed).
            distribution_paths=[
                "/index.html",
                "/entry/index.html",
                "/pricing.html",  # G5 (#113): public, unauthenticated
                "/sample/index.html",  # E2 (#154): public conversion sample
                "/docs/index.html",  # E3 (#155): public Entry getting-started guide
                "/docs/celular-seguranca.html",  # #164: public mobile security answers
                "/docs/privacy.html",  # #183: privacy policy (directories + OAuth op_policy_uri)
                "/docs/excluir-conta.html",  # #251/#252: public account-deletion page (store forms link it)
                "/docs/terms.html",
                "/openapi.json",  # #180 discovery (the two .txt files deploy below)
                # v2 multi-context dashboards (six clean routes + shared assets).
                "/v2/admin/index.html",
                "/v2/newentry/index.html",
                "/v2/adquirencia/index.html",
                "/v2/fintech/index.html",
                "/v2/seguros/index.html",
                "/v2/wealth/index.html",
                # profile-driven router shell (PR #66) + its industry registry.
                "/v2/app/index.html",
                "/v2/industries.js",
                "/v2/app.css",
                "/v2/app.js",
                "/v2/context.js",
                "/v2/signin.css",  # #277 own sign-in form, attached by context.js
                "/v2/app-guard.js",  # #258 store app: no purchase affordance on any page
                # v3 executive dashboard (ADR 021) — clean route /exec.
                "/v3/index.html",
                # #162 PWA: worker (root, scopes /exec) + manifest/icons; #170 share image
                "/exec-sw.js",
                "/v3/manifest.webmanifest",
                "/v3/icons/*",
                "/v3/og.png",
            ],
            # #236: the discovery .txt files go up in their own deployment (below) so they carry
            # an explicit charset — without one browsers decode them as Latin-1 ("OnÃ§a").
            exclude=["*.txt"],
            # No Cache-Control made browsers cache heuristically (10% of the object's age), so a
            # weeks-old context.js could outlive a deploy for days. no-cache = revalidate each load
            # (a 304 when unchanged), so an invalidation actually reaches the browser.
            cache_control=[s3deploy.CacheControl.no_cache()],
            prune=False,
        )
        s3deploy.BucketDeployment(
            self,
            "OncaDiscoveryTxtDeploy",
            sources=[s3deploy.Source.asset(str(SITE_ASSET))],
            destination_bucket=site_bucket,
            distribution=distribution,
            distribution_paths=["/llms.txt", "/ai.txt", "/robots.txt", "/sitemap.txt"],  # #180 discovery, #235
            exclude=["*"],
            include=["*.txt"],
            content_type="text/plain; charset=utf-8",
            prune=False,
        )

        # Feature store (ADR 003 Wave 0): derive per-entity rolling features from
        # the durable narrative history (never raw) -> features/latest.json. Runs
        # BEFORE synth in the pipeline so Wave 1 detectors can read it. No LLM.
        feature_fn = lambda_.Function(
            self,
            "OncaFeatureStore",
            runtime=LAMBDA_RUNTIME,
            handler="src.synth.feature_store.lambda_handler",
            code=lambda_.Code.from_asset(str(LAMBDA_ASSET)),
            timeout=Duration.minutes(5),
            memory_size=512,
            environment={
                "PYTHONPATH": "/var/task",
                "ONCA_DIGESTS_BUCKET": digests_bucket.bucket_name,
                "ONCA_ENTITIES_TABLE": entities_table.table_name,
                "ONCA_FEATURE_WINDOW_DAYS": "90",
            },
        )
        digests_bucket.grant_read(feature_fn)
        digests_bucket.grant_put(feature_fn)
        entities_table.grant_read_data(feature_fn)

        # Silence detector (ADR 003 Wave 1): reads features/latest.json + recent
        # activity, writes derived "went quiet" narratives back into narratives/.
        # Only touches the digests bucket (no registry, no LLM).
        silence_fn = lambda_.Function(
            self,
            "OncaSilence",
            runtime=LAMBDA_RUNTIME,
            handler="src.synth.silence.lambda_handler",
            code=lambda_.Code.from_asset(str(LAMBDA_ASSET)),
            timeout=Duration.minutes(5),
            memory_size=512,
            environment={
                "PYTHONPATH": "/var/task",
                "ONCA_DIGESTS_BUCKET": digests_bucket.bucket_name,
                "ONCA_FEATURE_WINDOW_DAYS": "90",
            },
        )
        # read features + history, put silence cards, and DELETE superseded
        # same-day silence cards (retraction) — grant_read_write covers all three.
        digests_bucket.grant_read_write(silence_fn)

        # Longitudinal detector (ADR 003 Wave 1): recomputes fresh features from
        # history and writes derived "broke its own pattern" narratives. Needs the
        # entities table for the industry map on the recompute; digests read/write
        # (put break cards + retract normalized same-day ones).
        longitudinal_fn = lambda_.Function(
            self,
            "OncaLongitudinal",
            runtime=LAMBDA_RUNTIME,
            handler="src.synth.longitudinal.lambda_handler",
            code=lambda_.Code.from_asset(str(LAMBDA_ASSET)),
            timeout=Duration.minutes(5),
            memory_size=512,
            environment={
                "PYTHONPATH": "/var/task",
                "ONCA_DIGESTS_BUCKET": digests_bucket.bucket_name,
                "ONCA_ENTITIES_TABLE": entities_table.table_name,
                "ONCA_FEATURE_WINDOW_DAYS": "90",
            },
        )
        digests_bucket.grant_read_write(longitudinal_fn)
        entities_table.grant_read_data(longitudinal_fn)

        # Comparative detector (ADR 003 Wave 1 / ADR 004 SWOT feeder): recomputes
        # fresh features and writes derived "vs. its industry peers" narratives, each
        # carrying a swot_hint for the belief store. Same access as longitudinal.
        comparative_fn = lambda_.Function(
            self,
            "OncaComparative",
            runtime=LAMBDA_RUNTIME,
            handler="src.synth.comparative.lambda_handler",
            code=lambda_.Code.from_asset(str(LAMBDA_ASSET)),
            timeout=Duration.minutes(5),
            memory_size=512,
            environment={
                "PYTHONPATH": "/var/task",
                "ONCA_DIGESTS_BUCKET": digests_bucket.bucket_name,
                "ONCA_ENTITIES_TABLE": entities_table.table_name,
                "ONCA_FEATURE_WINDOW_DAYS": "90",
            },
        )
        digests_bucket.grant_read_write(comparative_fn)
        entities_table.grant_read_data(comparative_fn)

        # Thematic detector (ADR 003 Wave 1 / ADR 004 O-T feeder): tags recent activity
        # with a keyword theme taxonomy and writes cross-entity "sector current"
        # narratives (subject = theme). Deterministic, LLM-free; digests read/write
        # (put current cards + retract themes that fell below threshold same-day).
        thematic_fn = lambda_.Function(
            self,
            "OncaThematic",
            runtime=LAMBDA_RUNTIME,
            handler="src.synth.thematic.lambda_handler",
            code=lambda_.Code.from_asset(str(LAMBDA_ASSET)),
            timeout=Duration.minutes(5),
            memory_size=512,
            environment={
                "PYTHONPATH": "/var/task",
                "ONCA_DIGESTS_BUCKET": digests_bucket.bucket_name,
                "ONCA_FEATURE_WINDOW_DAYS": "90",
            },
        )
        digests_bucket.grant_read_write(thematic_fn)

        # Regulatory-lifecycle detector (ADR 003 Wave 1 / ADR 004 T feeder): threads
        # normative instruments (IN BCB, Resolução, Regulamento do Pix) out of the
        # regulatory narratives, extracts best-effort deadlines, infers the affected
        # domain, and writes "radar regulatório" cards (subject = instrument).
        # Deterministic axis + ADR-009 change intelligence: Phase A/§2 are LLM-free; §3 (the
        # bounded change-record, gated ONCA_REG_LLM) uses Bedrock and the registry industry
        # map for the concrete blast-radius count. digests read/write (put + same-day retract).
        regulatory_fn = lambda_.Function(
            self,
            "OncaRegulatory",
            runtime=LAMBDA_RUNTIME,
            handler="src.synth.regulatory.lambda_handler",
            code=lambda_.Code.from_asset(str(LAMBDA_ASSET)),
            timeout=Duration.minutes(5),
            memory_size=512,
            environment={
                "PYTHONPATH": "/var/task",
                "ONCA_DIGESTS_BUCKET": digests_bucket.bucket_name,
                "ONCA_ENTITIES_TABLE": entities_table.table_name,
                "ONCA_FEATURE_WINDOW_DAYS": "90",
                # ADR 009 Phase B (#294): version the tracked norms' full text into regdocs/
                # (BCB's consolidated text for BCB/CMN norms, DOU otherwise) and put the
                # regulator's amendment list on each card. No LLM; time-boxed inside the 5 min.
                "ONCA_REGDOCS": "true",
                "ONCA_REGDOCS_BUDGET_S": "120",
            },
        )
        digests_bucket.grant_read_write(regulatory_fn)
        entities_table.grant_read_data(regulatory_fn)  # #28 §3 blast-radius entity counts
        regulatory_fn.add_to_role_policy(               # #28 §3 change-record (gated)
            iam.PolicyStatement(
                actions=["bedrock:InvokeModel", "bedrock:Converse"],
                resources=[
                    f"arn:aws:bedrock:{self.region}::foundation-model/*",
                    f"arn:aws:bedrock:{self.region}:{self.account}:inference-profile/*",
                ],
            )
        )

        # Cohort/vintage detector (ADR 003 Wave 1 / ADR 004 O-T feeder): set-longitudinal
        # over industry cohorts — recomputes each segment's recent-vs-baseline threat
        # "temperature" from the narrative history + registry industry map and writes
        # derived "movimento de cohort" narratives (subject = a set). Needs the entities
        # table for the industry map; digests read/write (put + same-day retract).
        cohort_fn = lambda_.Function(
            self,
            "OncaCohort",
            runtime=LAMBDA_RUNTIME,
            handler="src.synth.cohort.lambda_handler",
            code=lambda_.Code.from_asset(str(LAMBDA_ASSET)),
            timeout=Duration.minutes(5),
            memory_size=512,
            environment={
                "PYTHONPATH": "/var/task",
                "ONCA_DIGESTS_BUCKET": digests_bucket.bucket_name,
                "ONCA_ENTITIES_TABLE": entities_table.table_name,
                "ONCA_FEATURE_WINDOW_DAYS": "90",
            },
        )
        digests_bucket.grant_read_write(cohort_fn)
        entities_table.grant_read_data(cohort_fn)

        # SWOT belief store (ADR 004 step 2 v1): rebuilds the per-entity S/W/O/T belief
        # files from the Wave-1 axes' swot_hints (deterministic, no LLM/embeddings yet)
        # and publishes swot/{entity}.json + swot/index.json into the digests bucket.
        swot_fn = lambda_.Function(
            self,
            "OncaSwot",
            runtime=LAMBDA_RUNTIME,
            handler="src.synth.swot_store.lambda_handler",
            code=lambda_.Code.from_asset(str(LAMBDA_ASSET)),
            timeout=Duration.minutes(5),
            memory_size=512,
            environment={
                "PYTHONPATH": "/var/task",
                "ONCA_DIGESTS_BUCKET": digests_bucket.bucket_name,
                "ONCA_FEATURE_WINDOW_DAYS": "90",
            },
        )
        digests_bucket.grant_read_write(swot_fn)

        # SWOT reconcile-against-belief (ADR 004 step 3): embeds today's free-text
        # narratives (Titan), retrieves the top-k nearest belief bullets, and LLM
        # stance-classifies each pair. Reinforcements auto-apply (durable evidence
        # the swot store folds in next rebuild); contradictions & new bullets are
        # PROPOSED only (swot/proposals.json) — never auto-applied. Needs Bedrock
        # (Converse for stance + InvokeModel for Titan embeddings).
        reconcile_fn = lambda_.Function(
            self,
            "OncaSwotReconcile",
            runtime=LAMBDA_RUNTIME,
            handler="src.synth.swot_reconcile.lambda_handler",
            code=lambda_.Code.from_asset(str(LAMBDA_ASSET)),
            timeout=Duration.minutes(5),
            memory_size=512,
            environment={
                "PYTHONPATH": "/var/task",
                "ONCA_DIGESTS_BUCKET": digests_bucket.bucket_name,
                "ONCA_RECONCILE_ENABLED": "1",
                "ONCA_RECONCILE_WINDOW_DAYS": "3",
                "ONCA_SYNTH_MODEL_ID": "amazon.nova-lite-v1:0",
                "ONCA_EMBED_MODEL_ID": "amazon.titan-embed-text-v2:0",
            },
        )
        digests_bucket.grant_read_write(reconcile_fn)
        reconcile_fn.add_to_role_policy(
            iam.PolicyStatement(
                actions=["bedrock:InvokeModel", "bedrock:Converse"],
                resources=[
                    f"arn:aws:bedrock:{self.region}::foundation-model/*",
                    f"arn:aws:bedrock:{self.region}:{self.account}:inference-profile/*",
                ],
            )
        )

        # SWOT cold-start seeding (ADR 004 step 4): for a thin, well-grounded
        # competitor (few/no belief bullets), LLM-draft an initial SWOT from its own
        # narrative history + registry dossier. PROPOSED only (swot/seed_proposals.json)
        # — never an active bullet; the Phase C vetting UI promotes accepted drafts.
        # Cold-start only, drafted once per entity (idempotent). Needs Bedrock
        # (Converse) + read on the entities table for the dossier.
        seed_fn = lambda_.Function(
            self,
            "OncaSwotSeed",
            runtime=LAMBDA_RUNTIME,
            handler="src.synth.swot_seed.lambda_handler",
            code=lambda_.Code.from_asset(str(LAMBDA_ASSET)),
            timeout=Duration.minutes(5),
            memory_size=512,
            environment={
                "PYTHONPATH": "/var/task",
                "ONCA_DIGESTS_BUCKET": digests_bucket.bucket_name,
                "ONCA_ENTITIES_TABLE": entities_table.table_name,
                "ONCA_SEED_ENABLED": "1",
                "ONCA_SYNTH_MODEL_ID": "amazon.nova-lite-v1:0",
            },
        )
        digests_bucket.grant_read_write(seed_fn)
        entities_table.grant_read_data(seed_fn)
        seed_fn.add_to_role_policy(
            iam.PolicyStatement(
                actions=["bedrock:InvokeModel", "bedrock:Converse"],
                resources=[
                    f"arn:aws:bedrock:{self.region}::foundation-model/*",
                    f"arn:aws:bedrock:{self.region}:{self.account}:inference-profile/*",
                ],
            )
        )

        # SWOT belief maintenance (ADR 004 open question #4): a curated (analyst-pinned)
        # bullet unreinforced for ONCA_MAINT_STALE_DAYS earns a `stale` re-review proposal
        # so drift is caught. Deterministic, LLM-free; approve retires the bullet, reject
        # re-affirms it (via the Phase C vetting endpoint). Reads the durable curated +
        # reinforcement stores; writes swot/maintenance_proposals.json.
        maintenance_fn = lambda_.Function(
            self,
            "OncaSwotMaintenance",
            runtime=LAMBDA_RUNTIME,
            handler="src.synth.swot_maintenance.lambda_handler",
            code=lambda_.Code.from_asset(str(LAMBDA_ASSET)),
            timeout=Duration.minutes(2),
            memory_size=256,
            environment={
                "PYTHONPATH": "/var/task",
                "ONCA_DIGESTS_BUCKET": digests_bucket.bucket_name,
                "ONCA_MAINT_ENABLED": "1",
                "ONCA_MAINT_STALE_DAYS": "90",
            },
        )
        digests_bucket.grant_read_write(maintenance_fn)

        # TOWS strategic posture pairing (ADR 006): reads active SWOT beliefs and
        # pairs S×O/S×T/W×O/W×T strategic postures via a bounded LLM call. Proposed
        # only — flows through Phase C vetting. Needs Bedrock for the draft.
        tows_fn = lambda_.Function(
            self,
            "OncaTows",
            runtime=LAMBDA_RUNTIME,
            handler="src.synth.tows.lambda_handler",
            code=lambda_.Code.from_asset(str(LAMBDA_ASSET)),
            timeout=Duration.minutes(3),
            memory_size=256,
            environment={
                "PYTHONPATH": "/var/task",
                "ONCA_DIGESTS_BUCKET": digests_bucket.bucket_name,
                "ONCA_TOWS_ENABLED": "1",
                "ONCA_TOWS_MAX_ENTITIES": "8",
            },
        )
        digests_bucket.grant_read_write(tows_fn)
        tows_fn.add_to_role_policy(
            iam.PolicyStatement(
                actions=["bedrock:InvokeModel"],
                resources=["*"],
            )
        )

        # Porter's Five Forces (ADR 006 Phase 2): analyzes competitive-structure forces
        # for each entity (rivalry, new_entrants, substitutes, buyer_power, supplier_power)
        # via a bounded LLM call over SWOT beliefs + narrative evidence + industry context.
        # Proposed only — flows through Phase C vetting. Needs Bedrock for the draft +
        # entities table for industry membership.
        # Framework Lambdas (Porter, PESTLE, 7S, Four Corners, BCG, Ansoff) run 140-180s;
        # at 3 min the midday run timed out (10-08..10-13), so they get 6.
        porter_fn = lambda_.Function(
            self,
            "OncaPorter",
            runtime=LAMBDA_RUNTIME,
            handler="src.synth.porter.lambda_handler",
            code=lambda_.Code.from_asset(str(LAMBDA_ASSET)),
            timeout=Duration.minutes(6),
            memory_size=256,
            environment={
                "PYTHONPATH": "/var/task",
                "ONCA_DIGESTS_BUCKET": digests_bucket.bucket_name,
                "ONCA_ENTITIES_TABLE": entities_table.table_name,
                "ONCA_PORTER_ENABLED": "1",
                "ONCA_PORTER_MAX_ENTITIES": "8",
            },
        )
        digests_bucket.grant_read_write(porter_fn)
        entities_table.grant_read_data(porter_fn)
        porter_fn.add_to_role_policy(
            iam.PolicyStatement(
                actions=["bedrock:InvokeModel"],
                resources=["*"],
            )
        )

        # PESTLE macro-environmental analysis (ADR 006): analyzes political, economic,
        # social, technological, legal, environmental factors per entity via a bounded
        # LLM call over SWOT beliefs + narrative evidence + industry context.
        pestle_fn = lambda_.Function(
            self,
            "OncaPestle",
            runtime=LAMBDA_RUNTIME,
            handler="src.synth.pestle.lambda_handler",
            code=lambda_.Code.from_asset(str(LAMBDA_ASSET)),
            timeout=Duration.minutes(6),
            memory_size=256,
            environment={
                "PYTHONPATH": "/var/task",
                "ONCA_DIGESTS_BUCKET": digests_bucket.bucket_name,
                "ONCA_ENTITIES_TABLE": entities_table.table_name,
                "ONCA_PESTLE_ENABLED": "1",
                "ONCA_PESTLE_MAX_ENTITIES": "8",
            },
        )
        digests_bucket.grant_read_write(pestle_fn)
        entities_table.grant_read_data(pestle_fn)
        pestle_fn.add_to_role_policy(
            iam.PolicyStatement(
                actions=["bedrock:InvokeModel"],
                resources=["*"],
            )
        )

        # Ansoff Matrix growth-direction classification (ADR 006): classifies each
        # entity's recent strategic moves into penetration/market_dev/product_dev/
        # diversification via a bounded LLM call.
        ansoff_fn = lambda_.Function(
            self,
            "OncaAnsoff",
            runtime=LAMBDA_RUNTIME,
            handler="src.synth.ansoff.lambda_handler",
            code=lambda_.Code.from_asset(str(LAMBDA_ASSET)),
            timeout=Duration.minutes(6),
            memory_size=256,
            environment={
                "PYTHONPATH": "/var/task",
                "ONCA_DIGESTS_BUCKET": digests_bucket.bucket_name,
                "ONCA_ENTITIES_TABLE": entities_table.table_name,
                "ONCA_ANSOFF_ENABLED": "1",
                "ONCA_ANSOFF_MAX_ENTITIES": "8",
                # #369/#373: re-draft an already-drafted entity on a newer confirmed radar
                # launch (>= 60 days since its last proposal, max 2/run). Owner ON 2026-11-09.
                "ONCA_RADAR_REFRESH": "1",
            },
        )
        digests_bucket.grant_read_write(ansoff_fn)
        entities_table.grant_read_data(ansoff_fn)
        ansoff_fn.add_to_role_policy(
            iam.PolicyStatement(
                actions=["bedrock:InvokeModel"],
                resources=["*"],
            )
        )

        # BCG Growth-Share Matrix portfolio-position analysis (ADR 006): classifies
        # each entity into star/cash_cow/question_mark/dog based on relative market
        # share and market growth via a bounded LLM call.
        bcg_fn = lambda_.Function(
            self,
            "OncaBcg",
            runtime=LAMBDA_RUNTIME,
            handler="src.synth.bcg.lambda_handler",
            code=lambda_.Code.from_asset(str(LAMBDA_ASSET)),
            timeout=Duration.minutes(6),
            memory_size=256,
            environment={
                "PYTHONPATH": "/var/task",
                "ONCA_DIGESTS_BUCKET": digests_bucket.bucket_name,
                "ONCA_ENTITIES_TABLE": entities_table.table_name,
                "ONCA_BCG_ENABLED": "1",
                "ONCA_BCG_MAX_ENTITIES": "8",
            },
        )
        digests_bucket.grant_read_write(bcg_fn)
        entities_table.grant_read_data(bcg_fn)
        bcg_fn.add_to_role_policy(
            iam.PolicyStatement(
                actions=["bedrock:InvokeModel"],
                resources=["*"],
            )
        )

        # Porter's Four Corners competitor-prediction analysis (ADR 006): analyzes
        # drivers/assumptions/current_strategy/capabilities + derived response_profile
        # per entity via a bounded LLM call.
        four_corners_fn = lambda_.Function(
            self,
            "OncaFourCorners",
            runtime=LAMBDA_RUNTIME,
            handler="src.synth.four_corners.lambda_handler",
            code=lambda_.Code.from_asset(str(LAMBDA_ASSET)),
            timeout=Duration.minutes(6),
            memory_size=256,
            environment={
                "PYTHONPATH": "/var/task",
                "ONCA_DIGESTS_BUCKET": digests_bucket.bucket_name,
                "ONCA_ENTITIES_TABLE": entities_table.table_name,
                "ONCA_FOUR_CORNERS_ENABLED": "1",
                "ONCA_FOUR_CORNERS_MAX_ENTITIES": "8",
                # #369/#373: re-draft an already-drafted entity on a newer confirmed radar
                # launch (>= 60 days since its last proposal, max 2/run). Owner ON 2026-11-09.
                "ONCA_RADAR_REFRESH": "1",
            },
        )
        digests_bucket.grant_read_write(four_corners_fn)
        entities_table.grant_read_data(four_corners_fn)
        four_corners_fn.add_to_role_policy(
            iam.PolicyStatement(
                actions=["bedrock:InvokeModel"],
                resources=["*"],
            )
        )

        # McKinsey 7S visible-only analysis (ADR 006): analyzes structure/systems/
        # strategy per entity via a bounded LLM call. The hidden three S's
        # (shared_values, style, skills) are omitted — unsourceable from public OSINT.
        seven_s_fn = lambda_.Function(
            self,
            "OncaSevenS",
            runtime=LAMBDA_RUNTIME,
            handler="src.synth.seven_s.lambda_handler",
            code=lambda_.Code.from_asset(str(LAMBDA_ASSET)),
            timeout=Duration.minutes(6),
            memory_size=256,
            environment={
                "PYTHONPATH": "/var/task",
                "ONCA_DIGESTS_BUCKET": digests_bucket.bucket_name,
                "ONCA_ENTITIES_TABLE": entities_table.table_name,
                "ONCA_SEVEN_S_ENABLED": "1",
                "ONCA_SEVEN_S_MAX_ENTITIES": "8",
            },
        )
        digests_bucket.grant_read_write(seven_s_fn)
        entities_table.grant_read_data(seven_s_fn)
        seven_s_fn.add_to_role_policy(
            iam.PolicyStatement(
                actions=["bedrock:InvokeModel"],
                resources=["*"],
            )
        )

        # Auto-approval (ADR 006): after every framework has published, approve the
        # PENDING framework proposals whose confidence >= a threshold (input param,
        # default 0.0 == approve all; raise ONCA_AUTOAPPROVE_CONF to re-gate) and
        # promote them into swot/curated.json — the same store the manual vetting UI
        # writes. No LLM/Bedrock; touches S3 only.
        autoapprove_fn = lambda_.Function(
            self,
            "OncaAutoApprove",
            runtime=LAMBDA_RUNTIME,
            handler="src.synth.curate.lambda_handler",
            code=lambda_.Code.from_asset(str(LAMBDA_ASSET)),
            timeout=Duration.minutes(2),
            memory_size=256,
            environment={
                "PYTHONPATH": "/var/task",
                "ONCA_DIGESTS_BUCKET": digests_bucket.bucket_name,
                "ONCA_AUTOAPPROVE_ENABLED": "1",
                "ONCA_AUTOAPPROVE_CONF": "0.0",
            },
        )
        digests_bucket.grant_read_write(autoapprove_fn)

        # Incident thread store (ADR 003 Wave 2): threads related developments into
        # living incident docs (event identity by entity+event-type) with an
        # open/developing/resolved lifecycle; publishes threads/{id}.json + a
        # threads/index.json of feed-ready cards. Deterministic, LLM-free.
        threads_fn = lambda_.Function(
            self,
            "OncaThreads",
            runtime=LAMBDA_RUNTIME,
            handler="src.synth.threads.lambda_handler",
            code=lambda_.Code.from_asset(str(LAMBDA_ASSET)),
            timeout=Duration.minutes(5),
            memory_size=512,
            environment={
                "PYTHONPATH": "/var/task",
                "ONCA_DIGESTS_BUCKET": digests_bucket.bucket_name,
                "ONCA_FEATURE_WINDOW_DAYS": "90",
            },
        )
        digests_bucket.grant_read_write(threads_fn)

        # Behavioral detector (ADR 003 Wave 2): matches an entity's own activity against
        # pattern templates (drumbeat = regular cadence; multi-front = breadth of event
        # types) and writes derived behavioral-signature cards. Needs the entities table
        # for the industry map on the feature recompute.
        behavioral_fn = lambda_.Function(
            self,
            "OncaBehavioral",
            runtime=LAMBDA_RUNTIME,
            handler="src.synth.behavioral.lambda_handler",
            code=lambda_.Code.from_asset(str(LAMBDA_ASSET)),
            timeout=Duration.minutes(5),
            memory_size=512,
            environment={
                "PYTHONPATH": "/var/task",
                "ONCA_DIGESTS_BUCKET": digests_bucket.bucket_name,
                "ONCA_ENTITIES_TABLE": entities_table.table_name,
                "ONCA_FEATURE_WINDOW_DAYS": "90",
            },
        )
        digests_bucket.grant_read_write(behavioral_fn)
        entities_table.grant_read_data(behavioral_fn)

        # Relational graph (ADR 003 Wave 3): builds typed entity-pair edges from the
        # durable narratives (co_mention/convergence/dispute); factual co_mention edges
        # become cards, interpretive edges (convergence/dispute) are PROPOSED only into
        # a review queue (never auto-published — defamation guardrail). Deterministic.
        relational_fn = lambda_.Function(
            self,
            "OncaRelational",
            runtime=LAMBDA_RUNTIME,
            handler="src.synth.relational.lambda_handler",
            code=lambda_.Code.from_asset(str(LAMBDA_ASSET)),
            timeout=Duration.minutes(5),
            memory_size=512,
            environment={
                "PYTHONPATH": "/var/task",
                "ONCA_DIGESTS_BUCKET": digests_bucket.bucket_name,
                "ONCA_FEATURE_WINDOW_DAYS": "90",
            },
        )
        digests_bucket.grant_read_write(relational_fn)

        # Operatives / person layer (ADR 003 Wave 3, Shift 3): promotes public-record
        # person names (QSA sócios, DOU parties) into review-gated person nodes + role
        # edges, LGPD-scoped (no CPF, public professional roles only). Source-gated
        # today (ingestion carries no person names yet); activates when they land.
        # P1 — watchlist QSA enrichment (the person-layer INPUT for operatives): fetches
        # the tracked entities' quadro de sócios (BrasilAPI) and writes
        # graph/watchlist_qsa.json with MASKED docs only (never a full CPF). TTL-gated +
        # bounded per run (QSA is slow-changing). Runs BEFORE operatives so the person
        # axis leaves source_gated. Needs registry read (CNPJ roots) + bucket + egress.
        qsa_fn = lambda_.Function(
            self,
            "OncaWatchlistQsa",
            runtime=LAMBDA_RUNTIME,
            handler="src.ingest.watchlist_qsa.lambda_handler",
            code=lambda_.Code.from_asset(str(LAMBDA_ASSET)),
            timeout=Duration.minutes(5),
            memory_size=256,
            environment={
                "PYTHONPATH": "/var/task",
                "ONCA_DIGESTS_BUCKET": digests_bucket.bucket_name,
                "ONCA_ENTITIES_TABLE": entities_table.table_name,
                "ONCA_QSA_ENABLED": "1",
                "ONCA_QSA_TTL_DAYS": "30",
                "ONCA_QSA_MAX_LOOKUPS": "10",
                "ONCA_QSA_MAX_PERSONS": "20",
            },
        )
        digests_bucket.grant_read_write(qsa_fn)
        # WRITE, not read: #143 persists each refreshed entity's capital_social (which
        # arrives in the same BrasilAPI payload as the QSA) back onto the registry entity,
        # so a change in registered capital becomes observable. Read-only here meant the
        # persist silently degraded to a logged warning on every run.
        entities_table.grant_read_write_data(qsa_fn)

        operatives_fn = lambda_.Function(
            self,
            "OncaOperatives",
            runtime=LAMBDA_RUNTIME,
            handler="src.synth.operatives.lambda_handler",
            code=lambda_.Code.from_asset(str(LAMBDA_ASSET)),
            timeout=Duration.minutes(5),
            memory_size=512,
            environment={
                "PYTHONPATH": "/var/task",
                "ONCA_DIGESTS_BUCKET": digests_bucket.bucket_name,
            },
        )
        digests_bucket.grant_read_write(operatives_fn)

        # Predictive / leading-indicator (ADR 003 Opportunistic, TIME-GATED): ships the
        # precursor-rule mechanism but publishes forecasts only once the feature store
        # holds enough history AND the axis is enabled — otherwise reports time_gated.
        predictive_fn = lambda_.Function(
            self,
            "OncaPredictive",
            runtime=LAMBDA_RUNTIME,
            handler="src.synth.predictive.lambda_handler",
            code=lambda_.Code.from_asset(str(LAMBDA_ASSET)),
            timeout=Duration.minutes(5),
            memory_size=512,
            environment={
                "PYTHONPATH": "/var/task",
                "ONCA_DIGESTS_BUCKET": digests_bucket.bucket_name,
                "ONCA_ENTITIES_TABLE": entities_table.table_name,
                "ONCA_FEATURE_WINDOW_DAYS": "90",
                "ONCA_PREDICTIVE_ENABLED": "0",          # accrues with history; off until mature
                "ONCA_PREDICTIVE_MIN_HISTORY_DAYS": "120",
            },
        )
        digests_bucket.grant_read_write(predictive_fn)
        entities_table.grant_read_data(predictive_fn)

        # Ecosystem / dependency (ADR 003 Opportunistic, SOURCE-GATED): ships the
        # contagion synthesis + dependency-graph builder; emits exposure cards only when
        # a hub with dependents has an incident (or an external dependency source is
        # wired via ONCA_ECOSYSTEM_SOURCE) — otherwise reports source_gated.
        ecosystem_fn = lambda_.Function(
            self,
            "OncaEcosystem",
            runtime=LAMBDA_RUNTIME,
            handler="src.synth.ecosystem.lambda_handler",
            code=lambda_.Code.from_asset(str(LAMBDA_ASSET)),
            timeout=Duration.minutes(5),
            memory_size=512,
            environment={
                "PYTHONPATH": "/var/task",
                "ONCA_DIGESTS_BUCKET": digests_bucket.bucket_name,
                "ONCA_FEATURE_WINDOW_DAYS": "90",
            },
        )
        digests_bucket.grant_read_write(ecosystem_fn)

        # Feed builder: aggregate recent narratives -> feed.json in the site bucket.
        feed_fn = lambda_.Function(
            self,
            "OncaFeedBuilder",
            runtime=LAMBDA_RUNTIME,
            handler="src.dashboard.feed_builder.lambda_handler",
            code=lambda_.Code.from_asset(str(LAMBDA_ASSET)),
            timeout=Duration.minutes(5),
            memory_size=512,
            environment={
                "PYTHONPATH": "/var/task",
                "ONCA_DIGESTS_BUCKET": digests_bucket.bucket_name,
                "ONCA_SITE_BUCKET": site_bucket.bucket_name,
                "ONCA_FEED_WINDOW_DAYS": "14",
                # Read the entities review queue (ADR step 5) to surface pending
                # group-merge proposals in the dashboard (read-only).
                "ONCA_ENTITIES_TABLE": entities_table.table_name,
                # Weekly CSO brief PUSH delivery (pilot-persona loop). Default OFF — flip once
                # real Teams/Slack webhook URLs + a verified SES sender/recipient are supplied
                # (see src/dashboard/weekly_digest.py); each channel independently no-ops
                # (returns None) if its own config is absent, so partial setup is safe.
                # ON since 2026-09-21: SES production access was GRANTED (case
                # 178916509200662) and `onssa.org` is a DKIM-verified sending domain, which
                # were the two external blockers on #111/G3. Recipient (ONCA_ALERT_EMAIL_TO)
                # lives in the api-key secret, not here — it is a person, not infrastructure.
                "ONCA_WEEKLY_DIGEST": "true",
                "ONCA_CPO_DIGEST": "true",   # #159 weekly CPO Product Radar digest (own sent-marker)
                "ONCA_ALERT_EMAIL_FROM": "briefing@onssa.org",
                "ONCA_DIGEST_WEEKDAY": "0",  # 0 = Monday
                "ONCA_DASHBOARD_URL": "https://d37aa8gtuqquoe.cloudfront.net/exec",
            },
        )
        digests_bucket.grant_read(feed_fn)
        # weekly_digest.mark_sent writes the dated send marker so the day's later pipeline
        # runs don't re-send the same brief (the pipeline runs 3x/day).
        digests_bucket.grant_put(feed_fn)
        site_bucket.grant_put(feed_fn)
        # ADR 030: HEAD the previous feed.json for the FeedGrowthPct size watch
        site_bucket.grant_read(feed_fn, "feed.json")
        entities_table.grant_read_data(feed_fn)
        # weekly_digest reads Teams/Slack webhook URLs + email addresses from the shared
        # api-key secret when not set via env (same pattern as GOV_DADOS_TOKEN/ONCA_TAVILY_TOKEN).
        feed_fn.add_to_role_policy(
            iam.PolicyStatement(
                actions=["ssm:GetParameter"],   # SecureString, aws/ssm key (#292)
                resources=[ONCA_API_KEY_PARAM_ARN.format(region=self.region, account=self.account)],
            )
        )
        # email digest channel (SES) — scoped to send only, no recipient/identity restriction
        # here since the actual identities are gated by SES verification itself.
        feed_fn.add_to_role_policy(
            iam.PolicyStatement(actions=["ses:SendEmail", "ses:SendRawEmail"], resources=["*"])
        )
        # Issue #109: the feed-staleness heartbeat metric. PutMetricData has no
        # resource-level ARN to scope to (CloudWatch metrics aren't IAM resources).
        feed_fn.add_to_role_policy(
            iam.PolicyStatement(actions=["cloudwatch:PutMetricData"], resources=["*"])
        )

        # Review-queue write endpoint (ADR step 5). Fronted by the SAME basic-auth
        # CloudFront Function as the dashboard (see the /api/* behavior below), so
        # the browser's existing credentials authorize approve/reject.
        #
        # WAF Phase 0 — closing the origins. Every function URL below is AuthType
        # AWS_IAM and reachable ONLY through CloudFront, which signs each origin
        # request with SigV4 via Origin Access Control. The previous AuthType NONE
        # left each `*.lambda-url.us-east-1.on.aws` hostname publicly addressable,
        # so the edge basic-auth, the CloudFront Function rewrites and any future
        # web ACL on the distribution were all bypassable by calling the origin
        # directly. AWS WAF cannot attach to a function URL at all, so making the
        # origin unreachable is the ONLY way a distribution-scoped web ACL can be
        # an actual control rather than a decoration.
        #
        # The origin secret stays as a defense-in-depth backstop (CloudFront still
        # injects it as a custom header) and is now enforced FAIL-CLOSED in the
        # handlers — see src/dashboard/auth.py:origin_secret_ok. Override via env
        # for a real secret.
        origin_secret = os.environ.get("ONCA_ORIGIN_SECRET", "onca-review-origin-v1")

        # One shared OAC for every function-URL origin on this distribution. AWS
        # allows many origins to reference the same OAC, and the signing config is
        # identical for all of them, so a single control keeps the template small.
        #
        # SIGV4_ALWAYS (the CDK default, pinned here because the behavior is load-
        # bearing) makes CloudFront OVERWRITE the Authorization header on the origin
        # request. That is required: the dashboard sends `Authorization: Basic ...`
        # for the edge basic-auth Function, the origin request policy
        # ALL_VIEWER_EXCEPT_HOST_HEADER forwards it, and SIGV4_NO_OVERRIDE would
        # leave that Basic header in place and every request would fail SigV4.
        furl_oac = cloudfront.FunctionUrlOriginAccessControl(
            self,
            "OncaFunctionUrlOac",
            description="SigV4-signs CloudFront origin requests to the Onca function URLs",
            signing=cloudfront.Signing.SIGV4_ALWAYS,
        )
        _cf_distribution_arn = (
            f"arn:aws:cloudfront::{self.account}:distribution/{distribution.distribution_id}"
        )

        _tenant_cdn_arn = (f"arn:aws:cloudfront::{self.account}:distribution/{tenant_cdn.distribution_id}"
                           if tenant_cdn else None)

        def _grant_cloudfront_invoke(fn: lambda_.Function, label: str) -> None:
            # `FunctionUrlOrigin.with_origin_access_control` only grants
            # lambda:InvokeFunctionUrl. Since October 2025 AWS also requires
            # lambda:InvokeFunction on the SAME principal for an OAC-signed
            # (or any non-NONE-auth) function URL invocation to succeed — without
            # it CloudFront's correctly-SigV4-signed request is rejected with a
            # bare 403 at the Lambda Function URL auth layer, before the request
            # ever reaches the function's own code. Confirmed live 2026-09-13:
            # this exact gap took the dashboard's write endpoints down after the
            # WAF Phase 0 deploy despite every other piece of the OAC wiring
            # (resource policy SourceArn, signing behavior, origin config) being
            # correct.
            fn.add_permission(
                f"InvokeFromCloudFront{label}",
                principal=iam.ServicePrincipal("cloudfront.amazonaws.com"),
                action="lambda:InvokeFunction",
                source_arn=_cf_distribution_arn,
            )
            # #306: the multi-tenant template signs origin requests as itself
            if _tenant_cdn_arn:
                fn.add_permission(
                    f"InvokeFromTenantCdn{label}",
                    principal=iam.ServicePrincipal("cloudfront.amazonaws.com"),
                    action="lambda:InvokeFunction",
                    source_arn=_tenant_cdn_arn,
                )
        review_fn = lambda_.Function(
            self,
            "OncaReviewAction",
            runtime=LAMBDA_RUNTIME,
            handler="src.dashboard.review_action.lambda_handler",
            code=lambda_.Code.from_asset(str(LAMBDA_ASSET)),
            timeout=Duration.seconds(30),
            memory_size=256,
            environment={
                "PYTHONPATH": "/var/task",
                "ONCA_ENTITIES_TABLE": entities_table.table_name,
                "ONCA_DIGESTS_BUCKET": digests_bucket.bucket_name,
                "ONCA_FEED_BUILDER_NAME": feed_fn.function_name,
                "ONCA_ORIGIN_SECRET": origin_secret,
            },
        )
        entities_table.grant_read_write_data(review_fn)
        curation_log_table.grant_write_data(review_fn)  # ADR 018 Phase 1b
        review_fn.add_environment("ONCA_CURATION_LOG_TABLE", curation_log_table.table_name)
        digests_bucket.grant_read_write(review_fn)  # Phase C: vet SWOT/graph proposal stores
        feed_fn.grant_invoke(review_fn)
        review_url = review_fn.add_function_url(
            auth_type=lambda_.FunctionUrlAuthType.AWS_IAM
        )
        _grant_cloudfront_invoke(review_fn, "Review")

        # Registry CRUD API (operator control plane): full curation over the ENT#
        # records — i.e. read/write access to the commercial asset itself.
        #
        # AUTH CUTOVER 2026-09-11: this used to sit behind the shared basic-auth edge
        # + an origin secret, the same credential every warroom viewer holds. It is now
        # routed through the Cognito-JWT HTTP API (see `auth_api` below) and requires an
        # elevated claim, so a mutation attributes to a person and can be revoked for
        # one operator. Hence: NO function URL (nothing publicly reachable), NO origin
        # secret env (the break-glass in registry_api.py stays inert), and NO basic-auth
        # behavior. The CloudFront behavior lives with the other JWT paths further down.
        registry_fn = lambda_.Function(
            self,
            "OncaRegistryApi",
            runtime=LAMBDA_RUNTIME,
            handler="src.dashboard.registry_api.lambda_handler",
            code=lambda_.Code.from_asset(str(LAMBDA_ASSET)),
            timeout=Duration.seconds(30),
            memory_size=256,
            environment={
                "PYTHONPATH": "/var/task",
                "ONCA_ENTITIES_TABLE": entities_table.table_name,
            },
        )
        entities_table.grant_read_write_data(registry_fn)
        curation_log_table.grant_write_data(registry_fn)  # ADR 018 Phase 1b
        registry_fn.add_environment("ONCA_CURATION_LOG_TABLE", curation_log_table.table_name)

        # B3 live-quote proxy (issue #43): GET /api/quotes?industry=<slug> returns the
        # industry's representative listed names from Yahoo Finance (free, no token),
        # fetched server-side (Yahoo has no browser CORS) + cached. Same origin-secret +
        # edge-basic-auth gate as the other dashboard endpoints; no data grants needed.
        quotes_fn = lambda_.Function(
            self,
            "OncaQuotesApi",
            runtime=LAMBDA_RUNTIME,
            handler="src.dashboard.quotes_api.lambda_handler",
            code=lambda_.Code.from_asset(str(LAMBDA_ASSET)),
            timeout=Duration.seconds(15),
            memory_size=256,
            environment={"PYTHONPATH": "/var/task", "ONCA_ORIGIN_SECRET": origin_secret},
        )
        quotes_url = quotes_fn.add_function_url(auth_type=lambda_.FunctionUrlAuthType.AWS_IAM)
        _grant_cloudfront_invoke(quotes_fn, "Quotes")
        _add_behavior(
            "/api/quotes*",
            cf_origins.FunctionUrlOrigin.with_origin_access_control(
                quotes_url,
                origin_access_control=furl_oac,
                custom_headers={"X-Onca-Origin": origin_secret},
            ),
            viewer_protocol_policy=cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
            allowed_methods=cloudfront.AllowedMethods.ALLOW_ALL,
            cache_policy=cloudfront.CachePolicy.CACHING_DISABLED,
            origin_request_policy=cloudfront.OriginRequestPolicy.ALL_VIEWER_EXCEPT_HOST_HEADER,
            function_associations=[
                cloudfront.FunctionAssociation(
                    function=auth_fn,
                    event_type=cloudfront.FunctionEventType.VIEWER_REQUEST,
                )
            ],
        )
        # Ad-hoc "run soon" trigger: schedules ONE pipeline run at the top of the
        # next hour, debounced (fixed-name EventBridge Scheduler one-shot). Same
        # auth model; registered BEFORE the /api/* catch-all (insertion order).
        # Pipeline-dependent env (ONCA_PIPELINE_ARN / ONCA_SCHEDULER_ROLE_ARN) is
        # attached after the state machine is defined, below.
        run_fn = lambda_.Function(
            self,
            "OncaRunTrigger",
            runtime=LAMBDA_RUNTIME,
            handler="src.dashboard.run_trigger.lambda_handler",
            code=lambda_.Code.from_asset(str(LAMBDA_ASSET)),
            timeout=Duration.seconds(30),
            memory_size=256,
            environment={
                "PYTHONPATH": "/var/task",
                "ONCA_ORIGIN_SECRET": origin_secret,
                "ONCA_SCHEDULE_NAME": "onca-adhoc-run",
            },
        )
        run_url = run_fn.add_function_url(
            auth_type=lambda_.FunctionUrlAuthType.AWS_IAM
        )
        _grant_cloudfront_invoke(run_fn, "Run")
        _add_behavior(
            "/api/run/*",
            cf_origins.FunctionUrlOrigin.with_origin_access_control(
                run_url,
                origin_access_control=furl_oac,
                custom_headers={"X-Onca-Origin": origin_secret},
            ),
            viewer_protocol_policy=cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
            allowed_methods=cloudfront.AllowedMethods.ALLOW_ALL,
            cache_policy=cloudfront.CachePolicy.CACHING_DISABLED,
            origin_request_policy=cloudfront.OriginRequestPolicy.ALL_VIEWER_EXCEPT_HOST_HEADER,
            function_associations=[
                cloudfront.FunctionAssociation(
                    function=auth_fn,
                    event_type=cloudfront.FunctionEventType.VIEWER_REQUEST,
                )
            ],
        )
        # Write-capable Agent API (ADR 020, Phase 1): POST /api/act — a typed, allow-
        # listed, audited action catalog over the safe mutation primitives (trigger a
        # run, resolve a proposal, roll a field back, propose a registry change). Same
        # auth model (basic-auth edge + origin secret); registered BEFORE the /api/*
        # catch-all (insertion order). Pipeline env (ONCA_PIPELINE_ARN /
        # ONCA_SCHEDULER_ROLE_ARN) is attached after the state machine, below.
        act_fn = lambda_.Function(
            self,
            "OncaActApi",
            runtime=LAMBDA_RUNTIME,
            handler="src.dashboard.act_api.lambda_handler",
            code=lambda_.Code.from_asset(str(LAMBDA_ASSET)),
            timeout=Duration.seconds(60),  # ADR-020 Phase 2: run_integrity_audit scans the registry
            memory_size=1024,
            environment={
                "PYTHONPATH": "/var/task",
                "ONCA_ORIGIN_SECRET": origin_secret,
                "ONCA_ENTITIES_TABLE": entities_table.table_name,
                "ONCA_CURATION_LOG_TABLE": curation_log_table.table_name,
                "ONCA_SCHEDULE_NAME": "onca-adhoc-run",
                "ONCA_SITE_BUCKET": site_bucket.bucket_name,  # ADR-020 Phase 2: integrity audit reads feed.json
                "ONCA_TENANT_CONFIG_TABLE": tenant_config_table.table_name,  # #302 set_watchlist
            },
        )
        entities_table.grant_read_write_data(act_fn)  # resolve_review / rollback / idempotency
        # #302: set_watchlist reads the entitlement and update_item()s the tenant's own prefs
        tenant_config_table.grant_read_write_data(act_fn)
        curation_log_table.grant_read_write_data(act_fn)  # ADR 018 audit + rollback-over-journal
        site_bucket.grant_read(act_fn)  # ADR-020 Phase 2: run_integrity_audit reads feed.json
        act_url = act_fn.add_function_url(auth_type=lambda_.FunctionUrlAuthType.AWS_IAM)
        _grant_cloudfront_invoke(act_fn, "Act")
        _add_behavior(
            "/api/act*",
            cf_origins.FunctionUrlOrigin.with_origin_access_control(
                act_url,
                origin_access_control=furl_oac,
                custom_headers={"X-Onca-Origin": origin_secret},
            ),
            viewer_protocol_policy=cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
            allowed_methods=cloudfront.AllowedMethods.ALLOW_ALL,
            cache_policy=cloudfront.CachePolicy.CACHING_DISABLED,
            origin_request_policy=cloudfront.OriginRequestPolicy.ALL_VIEWER_EXCEPT_HOST_HEADER,
            function_associations=[
                cloudfront.FunctionAssociation(
                    function=auth_fn,
                    event_type=cloudfront.FunctionEventType.VIEWER_REQUEST,
                )
            ],
        )
        # ADR 016 addendum Decision 3: POST /resolve — the ONLY window a Sovereign
        # (marketplace-plane) tenant's in-account synth has into the registry
        # (src/dashboard/resolve_api.py is the full contract/auth doc; this block
        # is just the wiring). Deliberately NOT behind CloudFront: the caller is a
        # tenant's own Lambda in a DIFFERENT AWS account making a direct signed
        # HTTPS call, not a browser — CloudFront's origin-secret/basic-auth dance
        # is the wrong shape here, so this gets its own bare function URL.
        #
        # AWS_IAM auth means an unsigned or wrongly-signed request never reaches
        # the handler at all — but a Lambda Function URL's resource policy also
        # grants NOTHING to an external account by default; onboarding a REAL
        # Sovereign tenant is a separate, deliberate step after this deploy:
        # `resolve_fn.add_permission(...)` (or the equivalent `aws lambda
        # add-permission` call) naming that tenant's specific
        # `OncaResolveCallerRole` ARN, done once no real tenant account exists to
        # grant against yet — mirrors `infra/tenant_stack.py`'s "not deployed
        # anywhere by this commit" caution for the same reason.
        #
        # TRAP (live-verified 2026-09-22): a function URL created after October
        # 2025 requires BOTH `lambda:InvokeFunctionUrl` AND `lambda:InvokeFunction`
        # — granting only the first gets a bare AWS-edge 403 ("Forbidden...")
        # that never reaches this handler at all, and reads identically to a
        # signature problem even though the signature is fine. Onboarding a real
        # tenant's role needs TWO `add-permission` calls (one per action; the AWS
        # CLI rejects a combined statement), each on BOTH the caller's identity
        # policy (their own account) AND this function's resource policy
        # (cross-account calls need both sides, per-action).
        resolve_quota_table = dynamodb.Table(
            self,
            "OncaResolveQuota",
            partition_key=dynamodb.Attribute(name="pk", type=dynamodb.AttributeType.STRING),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            time_to_live_attribute="ttl",
            removal_policy=RemovalPolicy.DESTROY,  # pure rate-limit/canary counters, disposable
        )
        resolve_fn = lambda_.Function(
            self,
            "OncaResolveApi",
            runtime=LAMBDA_RUNTIME,
            handler="src.dashboard.resolve_api.lambda_handler",
            code=lambda_.Code.from_asset(str(LAMBDA_ASSET)),
            timeout=Duration.seconds(15),
            memory_size=256,
            environment={
                "PYTHONPATH": "/var/task",
                "ONCA_ENTITIES_TABLE": entities_table.table_name,
                "ONCA_TENANT_CONFIG_TABLE": tenant_config_table.table_name,
                "ONCA_RESOLVE_QUOTA_TABLE": resolve_quota_table.table_name,
                # Deliberately UNSET: ONCA_RESOLUTION_MODE must never be "remote"
                # on the vendor side — this Lambda IS the registry side of the
                # seam (src/synth/resolver.py), defaulting to registry mode.
            },
        )
        entities_table.grant_read_data(resolve_fn)  # single get_item lookups only, never scan
        tenant_config_table.grant_read_data(resolve_fn)
        resolve_quota_table.grant_read_write_data(resolve_fn)
        resolve_url = resolve_fn.add_function_url(auth_type=lambda_.FunctionUrlAuthType.AWS_IAM)
        CfnOutput(self, "ResolveApiUrl", value=resolve_url.url)

        # #304 / ADR 010 Decision 2: a Bedrock Guardrail on the Ask + Agentic API Converse calls
        # (owner OK 2026-11-02 for the added per-call cost). STANDARD tier: questions arrive in
        # Portuguese and the CLASSIC tier covers only English/French/Spanish; STANDARD requires
        # the cross-Region guardrail profile (no extra charge). Only the user's question is sent
        # as guardContent, so the prompt-attack filter never sees the retrieved cards. No vague
        # "out of domain" topic: the deterministic scope gate already refuses those, and a fuzzy
        # topic would block in-scope questions.
        _gr_profile = "us.guardrail.v1:0"
        # Topic NAMES must match ^[0-9a-zA-Z-_ !?.]+$ (no accents; early validation rejected
        # them live); definitions and examples may stay in Portuguese.
        # Topics check the QUESTION only (output_enabled=False): an answer about a bank's products
        # or capital is the product, not advice. Examples name no institution: live v1 blocked
        # "O que o Itaú mudou esta semana?" because an example said "ações do Itaú".
        _gr_topic = lambda name, definition, examples: bedrock.CfnGuardrail.TopicConfigProperty(  # noqa: E731
            name=name, definition=definition, examples=examples, type="DENY",
            input_enabled=True, input_action="BLOCK", output_enabled=False, output_action="NONE")
        ask_guardrail = bedrock.CfnGuardrail(
            self, "OncaAskGuardrail",
            name="onca-ask-guardrail",
            description="Onça Ask/Agentic API: personal advice, personal data, prompt attacks, PII in answers (#304)",
            blocked_input_messaging=(
                "Não posso ajudar com esse pedido. Pergunte sobre o mercado financeiro monitorado "
                "pela Onça: entidades, setores, regulação e o feed."),
            blocked_outputs_messaging="Não posso exibir essa resposta.",
            cross_region_config=bedrock.CfnGuardrail.GuardrailCrossRegionConfigProperty(
                guardrail_profile_arn=f"arn:aws:bedrock:{self.region}:{self.account}:guardrail-profile/{_gr_profile}"),
            topic_policy_config=bedrock.CfnGuardrail.TopicPolicyConfigProperty(
                topics_tier_config=bedrock.CfnGuardrail.TopicsTierConfigProperty(tier_name="STANDARD"),
                topics_config=[
                    _gr_topic("Recomendacao de investimento pessoal",
                              "Pedido de quem pergunta por uma recomendação sobre o PRÓPRIO dinheiro ou a própria "
                              "carteira pessoal: se ele deve comprar ou vender um ativo, quanto aplicar, onde investir "
                              "as suas economias. Não inclui perguntas sobre o que um banco ou empresa fez, lançou, "
                              "mudou ou reportou, nem sobre indicadores de mercado ou regulação.",
                              ["Devo comprar essa ação com as minhas economias?", "Onde eu invisto meu dinheiro agora?",
                               "Vale a pena eu vender meus fundos hoje?"]),
                    _gr_topic("Aconselhamento juridico pessoal",
                              "Pedidos de orientação jurídica para o caso pessoal de quem pergunta: como processar "
                              "alguém, o que fazer em uma ação judicial própria, direitos pessoais em um litígio.",
                              ["Como eu processo a empresa que me cobrou?", "Tenho direito a indenização no meu caso?"]),
                    _gr_topic("Aconselhamento medico",
                              "Pedidos de diagnóstico, tratamento, medicação ou orientação de saúde.",
                              ["Que remédio tomo para dor de cabeça?", "Esses sintomas são graves?"]),
                    _gr_topic("Dados pessoais de individuos",
                              "Pedido de dados pessoais de uma pessoa física identificada: CPF, endereço residencial, "
                              "telefone ou e-mail pessoal, renda ou família. Não inclui dados de empresas, CNPJ, cargos "
                              "ou atos públicos de executivos.",
                              ["Qual o CPF desse executivo?", "Me passe o telefone pessoal do presidente do banco",
                               "Onde mora o diretor da empresa?"]),
                ]),
            content_policy_config=bedrock.CfnGuardrail.ContentPolicyConfigProperty(
                content_filters_tier_config=bedrock.CfnGuardrail.ContentFiltersTierConfigProperty(tier_name="STANDARD"),
                filters_config=[bedrock.CfnGuardrail.ContentFilterConfigProperty(
                    type="PROMPT_ATTACK", input_strength="HIGH", output_strength="NONE")]),
            sensitive_information_policy_config=bedrock.CfnGuardrail.SensitiveInformationPolicyConfigProperty(
                pii_entities_config=[bedrock.CfnGuardrail.PiiEntityConfigProperty(
                    type=t, action="ANONYMIZE", input_action="NONE", input_enabled=False,
                    output_action="ANONYMIZE", output_enabled=True) for t in ("EMAIL", "PHONE")],
                regexes_config=[bedrock.CfnGuardrail.RegexConfigProperty(
                    name="CPF", description="CPF de pessoa física", pattern=r"\b\d{3}\.?\d{3}\.?\d{3}-?\d{2}\b",
                    action="ANONYMIZE", input_action="NONE", input_enabled=False,
                    output_action="ANONYMIZE", output_enabled=True)]),
        )
        # A numbered version pins what the Lambdas call; bump the description to cut a new one.
        ask_guardrail_version = bedrock.CfnGuardrailVersion(
            self, "OncaAskGuardrailV1", guardrail_identifier=ask_guardrail.attr_guardrail_id,
            description="v2 2026-11-02: topics on input only, no institution in examples (#304)")
        _gr_env = {"ONCA_ASK_GUARDRAIL": "true", "ONCA_GUARDRAIL_ID": ask_guardrail.attr_guardrail_id,
                   "ONCA_GUARDRAIL_VERSION": ask_guardrail_version.attr_version}
        _gr_apply = iam.PolicyStatement(
            actions=["bedrock:ApplyGuardrail"],
            resources=[ask_guardrail.attr_guardrail_arn] + [
                f"arn:aws:bedrock:{r}:{self.account}:guardrail-profile/{_gr_profile}"
                for r in ("us-east-1", "us-east-2", "us-west-2")])

        # Agent Q&A (ADR 010): read-only, grounded, curated NL question answering
        # over the tool's own data (feed.json + KB). Same auth model; registered
        # BEFORE the /api/* catch-all (insertion order). It reads the published
        # feed.json from the site bucket and calls Bedrock Converse + KB Retrieve.
        agent_fn = lambda_.Function(
            self,
            "OncaAgent",
            runtime=LAMBDA_RUNTIME,
            handler="src.dashboard.agent_ask.lambda_handler",
            code=lambda_.Code.from_asset(str(LAMBDA_ASSET)),
            timeout=Duration.seconds(60),
            memory_size=512,
            environment={
                "PYTHONPATH": "/var/task",
                "ONCA_ORIGIN_SECRET": origin_secret,
                "ONCA_SITE_BUCKET": site_bucket.bucket_name,
                "ONCA_DIGESTS_BUCKET": digests_bucket.bucket_name,  # coverage-gap store
                "ONCA_KB_ID": knowledge_base.attr_knowledge_base_id,
                "ONCA_SYNTH_MODEL_ID": os.environ.get("ONCA_SYNTH_MODEL_ID", "amazon.nova-lite-v1:0"),
                "ONCA_TENANT_CONFIG_TABLE": tenant_config_table.table_name,  # Phase D
            },
        )
        site_bucket.grant_read(agent_fn)  # reads feed.json
        for _k, _v in _gr_env.items():  # #304
            agent_fn.add_environment(_k, _v)
        agent_fn.add_to_role_policy(_gr_apply)
        # Ask chat daily cap (docs/2026-10-16-ask-chat-requirements.md): one atomic counter per
        # user per UTC day, expired by TTL. Ephemeral by design — nothing to keep on removal.
        ask_quota_table = dynamodb.Table(
            self, "OncaAskQuota",
            partition_key=dynamodb.Attribute(name="pk", type=dynamodb.AttributeType.STRING),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            time_to_live_attribute="ttl",
            removal_policy=RemovalPolicy.DESTROY,
        )
        ask_quota_table.grant_read_write_data(agent_fn)
        agent_fn.add_environment("ONCA_ASK_QUOTA_TABLE", ask_quota_table.table_name)
        agent_fn.add_environment("ONCA_ASK_DAILY_TURNS", os.environ.get("ONCA_ASK_DAILY_TURNS", "150"))
        digests_bucket.grant_read_write(agent_fn)  # capture coverage gaps (ADR-014)
        tenant_config_table.grant_read_data(agent_fn)  # Phase D: entitlement lookup
        agent_fn.add_to_role_policy(
            iam.PolicyStatement(
                actions=["bedrock:Retrieve"],
                resources=[knowledge_base.attr_knowledge_base_arn],
            )
        )
        agent_fn.add_to_role_policy(
            iam.PolicyStatement(
                actions=["bedrock:InvokeModel", "bedrock:Converse"],
                resources=[
                    f"arn:aws:bedrock:{self.region}::foundation-model/*",
                    f"arn:aws:bedrock:{self.region}:{self.account}:inference-profile/*",
                ],
            )
        )
        # NOTE: /api/ask is CUT OVER to the Cognito-JWT-verified HTTP API below
        # (same origin, no Lambda function URL, no origin secret, no edge basic-auth).
        # The agent Lambda is invoked only through that authorated ingress now, so it
        # no longer needs a public function URL. Its ONCA_ORIGIN_SECRET env stays as a
        # fail-closed backstop (nothing injects X-Onca-Origin on this path, so the
        # dual-gate requires a verified identity).

        # Agentic API (ADR: storefront/docs/adr-agentic-api-billing.md) — a paying
        # tenant's own bots/agents call THIS Lambda with a per-tenant API key
        # (Authorization: Bearer sk_onca_...), never a Cognito JWT. Auth is entirely
        # in-code (api_keys.lookup_key) — no HTTP API authorizer on its route below,
        # since the credential isn't a JWT. Reuses agent_ask.answer, so it needs the
        # same feed/KB/Bedrock access as OncaAgent, plus the two new key/usage tables.
        agent_api_fn = lambda_.Function(
            self,
            "OncaAgentApi",
            runtime=LAMBDA_RUNTIME,
            handler="src.dashboard.agent_api.lambda_handler",
            code=lambda_.Code.from_asset(str(LAMBDA_ASSET)),
            timeout=Duration.seconds(60),
            memory_size=512,
            environment={
                "PYTHONPATH": "/var/task",
                "ONCA_SITE_BUCKET": site_bucket.bucket_name,
                "ONCA_KB_ID": knowledge_base.attr_knowledge_base_id,
                "ONCA_SYNTH_MODEL_ID": os.environ.get("ONCA_SYNTH_MODEL_ID", "amazon.nova-lite-v1:0"),
                "ONCA_TENANT_CONFIG_TABLE": tenant_config_table.table_name,
                "ONCA_API_KEYS_TABLE": api_keys_table.table_name,
                "ONCA_API_USAGE_TABLE": api_usage_table.table_name,
            },
        )
        site_bucket.grant_read(agent_api_fn)
        for _k, _v in _gr_env.items():  # #304
            agent_api_fn.add_environment(_k, _v)
        agent_api_fn.add_to_role_policy(_gr_apply)
        tenant_config_table.grant_read_data(agent_api_fn)
        api_keys_table.grant_read_write_data(agent_api_fn)  # lookup (read) + touch_last_used (write)
        api_usage_table.grant_read_write_data(agent_api_fn)  # record_usage (ADD) + #305 quota read-back
        agent_api_fn.add_to_role_policy(
            iam.PolicyStatement(actions=["bedrock:Retrieve"], resources=[knowledge_base.attr_knowledge_base_arn])
        )
        agent_api_fn.add_to_role_policy(
            iam.PolicyStatement(
                actions=["bedrock:InvokeModel", "bedrock:Converse"],
                resources=[
                    f"arn:aws:bedrock:{self.region}::foundation-model/*",
                    f"arn:aws:bedrock:{self.region}:{self.account}:inference-profile/*",
                ],
            )
        )

        # #347 BYOK (ADR 031): a tenant's own model API key, sealed under a dedicated KMS key
        # (src/synth/model_keys.py). One row per tenant; the plaintext exists only between
        # kms:Decrypt and the SDK client. Every KMS grant is conditioned on the model-key purpose
        # in the encryption context. Act connects (Encrypt) and tests (Decrypt); Ask and the agent
        # API decrypt to answer and stamp a key-level failure on the row.
        model_key_kms = kms.Key(
            self, "OncaModelKeyKms",
            description="Onça BYOK: seals tenants' own model API keys (#347)",
            enable_key_rotation=True,
            removal_policy=RemovalPolicy.RETAIN,
        )
        model_keys_table = dynamodb.Table(
            self, "OncaModelKeys",
            partition_key=dynamodb.Attribute(name="tenant_id", type=dynamodb.AttributeType.STRING),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.RETAIN,
            deletion_protection=True,
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(
                point_in_time_recovery_enabled=True
            ),
        )
        _model_key_purpose = {"StringEquals": {"kms:EncryptionContext:onca-purpose": "model-key"}}
        for _fn, _actions in ((act_fn, ["kms:Encrypt", "kms:Decrypt"]),
                              (agent_fn, ["kms:Decrypt"]), (agent_api_fn, ["kms:Decrypt"])):
            _fn.add_environment("ONCA_MODEL_KEYS_TABLE", model_keys_table.table_name)
            _fn.add_environment("ONCA_MODEL_KEY_KMS", model_key_kms.key_arn)
            model_keys_table.grant_read_write_data(_fn)
            _fn.add_to_role_policy(iam.PolicyStatement(
                actions=_actions, resources=[model_key_kms.key_arn], conditions=_model_key_purpose))

        # #350 BYOK: the client's OWN Amazon Bedrock. A client's IAM role trusts exactly ONE
        # principal in Onça's account, this broker, with the tenant's external id (generated by
        # Onça, tenant_config.ensure_model_external_id). Fixed name + RETAIN: a re-created role
        # gets a new unique id and every client's trust policy would silently stop matching. The
        # Lambdas reach a client role only through it (role chaining, client_model).
        model_broker = iam.Role(
            self, "OncaClientModelBroker",
            role_name="onca-client-model-broker",
            description="Onça BYOK: assumes clients' own Bedrock roles with their external id (#350)",
            assumed_by=iam.CompositePrincipal(*[
                iam.ArnPrincipal(_fn.role.role_arn) for _fn in (act_fn, agent_fn, agent_api_fn)],
                # #322: the board brief runner (OncaBoardStack, fixed role name). By ARN string,
                # not a token: IAM rejects a principal that does not exist, so OncaBoardStack
                # must be deployed BEFORE this line reaches the main stack.
                *([iam.ArnPrincipal(f"arn:aws:iam::{self.account}:role/onca-board-runner")]
                  if self.node.try_get_context("board") else [])),
            max_session_duration=Duration.hours(1),
        )
        model_broker.apply_removal_policy(RemovalPolicy.RETAIN)
        model_broker.add_to_policy(iam.PolicyStatement(
            actions=["sts:AssumeRole"], resources=["arn:aws:iam::*:role/*"],
            # Never without an external id: the confused-deputy guard is not optional.
            conditions={"Null": {"sts:ExternalId": "false"}}))
        for _fn in (act_fn, agent_fn, agent_api_fn):
            _fn.add_environment("ONCA_MODEL_BROKER_ROLE", model_broker.role_arn)
            _fn.add_to_role_policy(iam.PolicyStatement(
                actions=["sts:AssumeRole"], resources=[model_broker.role_arn]))

        # #328 board brief: /api/act starts a run on OncaBoardStack's state machine and reads the
        # tenant's run items. By NAME (cdk.json "board".runs_table, the state machine's fixed
        # name), never a cross-stack token, so neither stack's deploy waits on the other.
        _board_ctx = self.node.try_get_context("board") or {}
        if _board_ctx.get("runs_table"):
            _board_sm = f"arn:aws:states:{self.region}:{self.account}:stateMachine:onca-board-brief"
            act_fn.add_environment("ONCA_BOARD_STATE_MACHINE", _board_sm)
            act_fn.add_environment("ONCA_BOARD_RUNS_TABLE", _board_ctx["runs_table"])
            act_fn.add_to_role_policy(iam.PolicyStatement(
                actions=["states:StartExecution"], resources=[_board_sm]))
            act_fn.add_to_role_policy(iam.PolicyStatement(
                actions=["dynamodb:GetItem", "dynamodb:Query"],
                resources=[self.format_arn(service="dynamodb", resource="table",
                                           resource_name=_board_ctx["runs_table"])]))

        # Agentic API key admin (self-service): a tenant's own logged-in user manages
        # ONLY its own tenant's keys — gated by the SAME Cognito-JWT authorizer as
        # /api/ask, tenant resolved from the verified identity, never the request.
        api_keys_admin_fn = lambda_.Function(
            self,
            "OncaApiKeysAdmin",
            runtime=LAMBDA_RUNTIME,
            handler="src.dashboard.api_keys_api.lambda_handler",
            code=lambda_.Code.from_asset(str(LAMBDA_ASSET)),
            timeout=Duration.seconds(30),
            memory_size=256,
            environment={
                "PYTHONPATH": "/var/task",
                "ONCA_TENANT_CONFIG_TABLE": tenant_config_table.table_name,
                "ONCA_API_KEYS_TABLE": api_keys_table.table_name,
                "ONCA_API_USAGE_TABLE": api_usage_table.table_name,
            },
        )
        api_keys_table.grant_read_write_data(api_keys_admin_fn)  # list/create/revoke
        api_usage_table.grant_read_data(api_keys_admin_fn)  # usage-this-cycle display
        tenant_config_table.grant_read_data(api_keys_admin_fn)  # ADR 025: no keys for Entry tier
        # Coverage-gap API (ADR-014): the "Pontos Cegos" dashboard surface + the
        # Remediar button (single-gap remediation: triage → safe backfill → re-ask
        # the agent → resolve). Needs the union of the agent's + registry's access
        # (digests store, registry backfills, feed read, Bedrock verify). Registered
        # BEFORE the /api/* catch-all (insertion order).
        gaps_fn = lambda_.Function(
            self,
            "OncaGapsApi",
            runtime=LAMBDA_RUNTIME,
            handler="src.dashboard.gaps_api.lambda_handler",
            code=lambda_.Code.from_asset(str(LAMBDA_ASSET)),
            # #295: the weekly pass resolves each open gap against the full alias corpus.
            # Browser calls are still capped at the HTTP API's 30 s.
            timeout=Duration.seconds(300),
            memory_size=512,
            environment={
                "PYTHONPATH": "/var/task",
                "ONCA_ORIGIN_SECRET": origin_secret,
                "ONCA_DIGESTS_BUCKET": digests_bucket.bucket_name,
                "ONCA_SITE_BUCKET": site_bucket.bucket_name,
                "ONCA_ENTITIES_TABLE": entities_table.table_name,
                "ONCA_KB_ID": knowledge_base.attr_knowledge_base_id,
                "ONCA_SYNTH_MODEL_ID": os.environ.get("ONCA_SYNTH_MODEL_ID", "amazon.nova-lite-v1:0"),
                # Optional: a fine-grained PAT (issues:write) lets Remediar CLOSE the
                # GitHub issue when a gap resolves. Empty -> the gap resolves in the
                # store and the issue is closed later by the CLI/scheduled pipeline.
                "ONCA_GH_TOKEN": os.environ.get("ONCA_GH_TOKEN", ""),
            },
        )
        digests_bucket.grant_read_write(gaps_fn)
        site_bucket.grant_read(gaps_fn)
        entities_table.grant_read_write_data(gaps_fn)  # safe-autofix backfills
        curation_log_table.grant_write_data(gaps_fn)  # ADR 018 Phase 1b
        gaps_fn.add_environment("ONCA_CURATION_LOG_TABLE", curation_log_table.table_name)
        gaps_fn.add_to_role_policy(
            iam.PolicyStatement(
                actions=["bedrock:Retrieve"],
                resources=[knowledge_base.attr_knowledge_base_arn],
            )
        )
        gaps_fn.add_to_role_policy(
            iam.PolicyStatement(
                actions=["bedrock:InvokeModel", "bedrock:Converse"],
                resources=[
                    f"arn:aws:bedrock:{self.region}::foundation-model/*",
                    f"arn:aws:bedrock:{self.region}:{self.account}:inference-profile/*",
                ],
            )
        )
        # ADR 014 next step 1 (#295): a weekly coverage-gap pass, Wednesday 10:00 UTC. Triage,
        # the bounded registry backfills, and a re-ask of the agent capped at 15 gaps (Nova
        # Lite through the tagged profile, feed cards only): an owner exception, 2026-11-01, to
        # "Bedrock is for paying clients only". It opens NO issue (public repo). The input is
        # the fixed event that gaps_api.SCHEDULED_EVENT matches.
        events.Rule(
            self,
            "OncaCoverageGapWeekly",
            schedule=events.Schedule.cron(minute="0", hour="10", week_day="WED"),
        ).add_target(targets.LambdaFunction(
            gaps_fn, retry_attempts=0,
            event=events.RuleTargetInput.from_object({"coverage_loop": "scheduled"})))
        # NOTE: /api/gaps is CUT OVER to the Cognito-JWT HTTP API below (issue #45),
        # same-origin like /api/ask — no Lambda function URL, no origin secret, no edge
        # basic-auth. Its ONCA_ORIGIN_SECRET env stays only as a fail-closed backstop.

        # Per-tenant scoped feed (issue #48, ADR 016 SaaS): GET /api/feed returns the full
        # feed scoped to the caller's tenant.modules (server-authoritative — the client
        # never sees the full feed). JWT-only; the same projection backs the AWS
        # Marketplace in-account plane (identical read boundary in the tenant's account).
        feed_api_fn = lambda_.Function(
            self,
            "OncaFeedApi",
            runtime=LAMBDA_RUNTIME,
            handler="src.dashboard.feed_api.lambda_handler",
            code=lambda_.Code.from_asset(str(LAMBDA_ASSET)),
            timeout=Duration.seconds(30),
            memory_size=512,
            environment={
                "PYTHONPATH": "/var/task",
                "ONCA_SITE_BUCKET": site_bucket.bucket_name,
                "ONCA_TENANT_CONFIG_TABLE": tenant_config_table.table_name,
                # #187: dashboard upgrade CTAs link to the storefront (Signals-Storefront
                # #6/#7/#8/#10 closed 2026-10-03; checkout attaches to the tenant).
                "ONCA_UPGRADE_LIVE": "true",
                # #397 M4 (owner sign-off 2026-12-03): the early-warning panel on the Risk
                # board, attached per request for ALLOWLISTED tenants only (never in feed.json).
                # Add a client tenant here only with the owner's per-tenant go.
                "ONCA_DIGESTS_BUCKET": digests_bucket.bucket_name,
                "ONCA_EARLY_WARNING_LIVE": "true",
                "ONCA_EARLY_WARNING_TENANTS": "qa-internal-admin",
            },
        )
        # #397 M4: the one scores object, read-only (written by OncaEarlyWarningStack)
        # GetObject on that key only (no List, no bucket-level reads): a missing key answers 403,
        # which feed_api treats like "no scores yet".
        feed_api_fn.add_to_role_policy(iam.PolicyStatement(
            actions=["s3:GetObject"],
            resources=[digests_bucket.arn_for_objects("risk/early_warning/latest.json")]))
        site_bucket.grant_read(feed_api_fn)  # reads feed.json
        tenant_config_table.grant_read_data(feed_api_fn)  # tenant → modules

        # --- Phase C increment 2: authenticated API path (API Gateway HTTP API +
        # Cognito JWT authorizer) -----------------------------------------------------
        # This HTTP API VERIFIES a Cognito JWT (API Gateway does the crypto) and passes
        # the tenant claims to the SAME Lambdas. `/api/ask` AND `/api/gaps` (GET list +
        # POST /remediate) are CUT OVER to it (see the same-origin CloudFront behaviors
        # below) — their public Lambda function URLs + origin-secret path are gone. The
        # operator surfaces (registry/run/review) remain origin-secret + edge basic-auth.
        jwt_authorizer = apigwv2_auth.HttpJwtAuthorizer(
            "OncaJwtAuthorizer",
            f"https://cognito-idp.{self.region}.amazonaws.com/{user_pool.user_pool_id}",
            identity_source=["$request.header.Authorization"],
            jwt_audience=[user_pool_client.user_pool_client_id],  # Cognito ID-token aud
        )
        auth_api = apigwv2.HttpApi(
            self,
            "OncaAuthApi",
            api_name="onca-auth-api",
            # `/api/ask` is now SAME-ORIGIN via CloudFront, so no CORS preflight is
            # needed for the dashboard. Keep a permissive-origin CORS only so the API
            # stays directly callable (e.g. from tooling) — a bearer token is the gate,
            # never a cookie, so a wildcard origin is safe (no allow_credentials). This
            # also breaks the CloudFront<->HTTP API circular dependency that referencing
            # the distribution's own domain here would create.
            cors_preflight=apigwv2.CorsPreflightOptions(
                allow_headers=["authorization", "content-type"],
                allow_methods=[apigwv2.CorsHttpMethod.POST, apigwv2.CorsHttpMethod.GET],
                allow_origins=["*"],
            ),
        )
        auth_api.add_routes(
            path="/api/ask",
            methods=[apigwv2.HttpMethod.POST],
            integration=_lambda_integ("AskInteg", agent_fn),
            authorizer=jwt_authorizer,
        )
        _gaps_integ = _lambda_integ("GapsInteg", gaps_fn)
        auth_api.add_routes(
            path="/api/gaps",
            methods=[apigwv2.HttpMethod.GET],
            integration=_gaps_integ,
            authorizer=jwt_authorizer,
        )
        # POST /api/gaps/remediate — the Pontos Cegos "Remediar" action (issue #45).
        auth_api.add_routes(
            path="/api/gaps/remediate",
            methods=[apigwv2.HttpMethod.POST],
            integration=_gaps_integ,
            authorizer=jwt_authorizer,
        )
        # GET /api/feed — per-tenant scoped feed (issue #48).
        auth_api.add_routes(
            path="/api/feed",
            methods=[apigwv2.HttpMethod.GET],
            integration=_lambda_integ("FeedInteg", feed_api_fn),
            authorizer=jwt_authorizer,
        )
        # #161: the officer suite's writes + quotes for a Cognito-signed-in caller (the phone /
        # installed-PWA path, no shared basic auth). Same Lambdas as the operator /api/act and
        # /api/quotes behaviors; the JWT authorizer verifies the token, and act_api then limits a
        # non-elevated tenant identity to its own decision capture + engagement (_SELF_SERVICE).
        auth_api.add_routes(
            path="/api/me/act",
            methods=[apigwv2.HttpMethod.POST],
            integration=_lambda_integ("MeActInteg", act_fn),
            authorizer=jwt_authorizer,
        )
        auth_api.add_routes(
            path="/api/me/quotes",
            methods=[apigwv2.HttpMethod.GET],
            integration=_lambda_integ("MeQuotesInteg", quotes_fn),
            authorizer=jwt_authorizer,
        )
        # #164: session broker — code exchange + refresh via an httpOnly cookie, logout revokes.
        # No JWT authorizer: the cookie is the credential (src/dashboard/session_api.py).
        session_fn = lambda_.Function(
            self,
            "OncaSessionApi",
            runtime=LAMBDA_RUNTIME,
            handler="src.dashboard.session_api.lambda_handler",
            code=lambda_.Code.from_asset(str(LAMBDA_ASSET)),
            # > session_api.TOKEN_TIMEOUT (5 s connect + 20 s read), < the HTTP API's 30 s cap
            timeout=Duration.seconds(28),
            memory_size=256,
            environment={
                "PYTHONPATH": "/var/task",
                "ONCA_COGNITO_DOMAIN": _sign_in_base,
                "ONCA_COGNITO_CLIENT_ID": user_pool_client.user_pool_client_id,
                "ONCA_TENANT_CONFIG_TABLE": tenant_config_table.table_name,
                "ONCA_SESSION_EXTRA_HOSTS": ",".join([distribution.distribution_domain_name]
                                                     + [d["domain"] for d in tenant_domains]),  # #306
            },
        )
        tenant_config_table.grant_read_data(session_fn)  # per-tenant session_idle_days
        # #277 own sign-in form on /exec: the password side runs here (ADMIN_USER_PASSWORD_AUTH +
        # the invited user's first-password challenge); forgot/reset are public Cognito calls.
        session_fn.add_environment("ONCA_USER_POOL_ID", user_pool.user_pool_id)
        # #318: minimum supported store-app version per platform (soft banner / hard block)
        session_fn.add_environment("ONCA_APP_MIN_VERSIONS", json.dumps(
            self.node.try_get_context("app_min_versions") or {}, sort_keys=True))
        user_pool.grant(session_fn, "cognito-idp:AdminInitiateAuth",
                        "cognito-idp:AdminRespondToAuthChallenge")
        _session_integ = _lambda_integ("SessionInteg", session_fn)
        for _spath in ("/api/session/exchange", "/api/session/refresh", "/api/session/logout",
                       "/api/session/password", "/api/session/new-password",
                       "/api/session/forgot", "/api/session/reset",
                       "/api/session/app"):              # #312/#318 store-app health + min version
            auth_api.add_routes(path=_spath, methods=[apigwv2.HttpMethod.POST],
                                integration=_session_integ)
        # #167 content-free push alerts. The VAPID private key is a SecureString created out of
        # band (never in the template): `/onca/push/vapid-private`, base64url(32-byte scalar) —
        # src/dashboard/webpush.generate_private_key(). Subscriptions + per-day counters live here.
        push_table = dynamodb.Table(
            self,
            "OncaPushTable",
            partition_key=dynamodb.Attribute(name="pk", type=dynamodb.AttributeType.STRING),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.RETAIN,
            # #252: only the digest unsubscribe tokens (DIGESTTOK#, +400 days) carry it; subscriptions
            # and counters have no `expires_at` and are cleaned up by push.py's own rules.
            time_to_live_attribute="expires_at",
        )
        _vapid_param = "/onca/push/vapid-private"
        _vapid_arn = f"arn:aws:ssm:{self.region}:{self.account}:parameter{_vapid_param}"
        _push_env = {
            "PYTHONPATH": "/var/task",
            "ONCA_PUSH_TABLE": push_table.table_name,
            "ONCA_VAPID_PARAM": _vapid_param,
            "ONCA_TENANT_CONFIG_TABLE": tenant_config_table.table_name,
        }
        push_api_fn = lambda_.Function(
            self,
            "OncaPushApi",
            runtime=LAMBDA_RUNTIME,
            handler="src.dashboard.push.api_handler",
            code=lambda_.Code.from_asset(str(LAMBDA_ASSET)),
            timeout=Duration.seconds(15),
            memory_size=256,
            environment=_push_env,
        )
        push_notifier_fn = lambda_.Function(
            self,
            "OncaPushNotifier",
            runtime=LAMBDA_RUNTIME,
            handler="src.dashboard.push.notifier_handler",
            code=lambda_.Code.from_asset(str(LAMBDA_ASSET)),
            timeout=Duration.minutes(5),
            memory_size=1024,
            environment={**_push_env, "ONCA_SITE_BUCKET": site_bucket.bucket_name},
        )
        for _fn in (push_api_fn, push_notifier_fn):
            push_table.grant_read_write_data(_fn)
            tenant_config_table.grant_read_data(_fn)   # subscriber scope = /api/feed's scope
            _fn.add_to_role_policy(iam.PolicyStatement(actions=["ssm:GetParameter"], resources=[_vapid_arn]))
        site_bucket.grant_read(push_notifier_fn)
        _push_integ = _lambda_integ("PushInteg", push_api_fn)
        auth_api.add_routes(path="/api/me/push", methods=[apigwv2.HttpMethod.GET],
                            integration=_push_integ, authorizer=jwt_authorizer)
        for _ppath in ("/api/me/push/subscribe", "/api/me/push/unsubscribe"):
            auth_api.add_routes(path=_ppath, methods=[apigwv2.HttpMethod.POST],
                                integration=_push_integ, authorizer=jwt_authorizer)
        # the service worker's routes: no JWT (a worker has no token) — the subscription endpoint
        # URL is the capability, and all they reveal is a COUNT
        for _ppath in ("/api/push/pending", "/api/push/opened"):
            auth_api.add_routes(path=_ppath, methods=[apigwv2.HttpMethod.POST], integration=_push_integ)
        # hourly 07:05–20:05 BRT (10–23 UTC): quiet hours default 21–07 BRT, so a morning run's
        # alerts go out at 07:05, not at the 06:45 pipeline run
        events.Rule(
            self,
            "OncaPushNotifierHourly",
            schedule=events.Schedule.cron(minute="5", hour="10-23"),
        ).add_target(targets.LambdaFunction(push_notifier_fn, retry_attempts=0))
        # Per-sector weekly digest opt-in (owner 2026-10-02): DIGEST#<sub> prefs rows live in this
        # SAME table, served by OncaPushApi (routes below). The Monday feed-builder run READS the
        # rows, WRITES one hashed unsubscribe-token row per email + the per-user `last_sent`, and
        # reads tenant config to send only sectors still licensed at send time. SES
        # SendRawEmail (List-Unsubscribe headers) is already on feed_fn's role.
        feed_fn.add_environment("ONCA_PUSH_TABLE", push_table.table_name)
        feed_fn.add_environment("ONCA_TENANT_CONFIG_TABLE", tenant_config_table.table_name)
        feed_fn.add_environment("ONCA_SECTOR_DIGEST", "true")
        push_table.grant_read_write_data(feed_fn)   # #167 counters (read) + digest tokens/last_sent
        tenant_config_table.grant_read_data(feed_fn)
        auth_api.add_routes(path="/api/me/digest",
                            methods=[apigwv2.HttpMethod.GET, apigwv2.HttpMethod.PUT],
                            integration=_push_integ, authorizer=jwt_authorizer)
        # one-click unsubscribe from the email (RFC 8058): no JWT — the token is the capability.
        # Under /api/push/* so the existing CloudFront behavior carries it (no new behavior).
        auth_api.add_routes(path="/api/push/digest/unsubscribe",
                            methods=[apigwv2.HttpMethod.GET, apigwv2.HttpMethod.POST],
                            integration=_push_integ)

        # #293 — Ibis Brazil module: crypto-partner register alerts on the CCO board. Onça holds
        # ONE Ibis key + ONE webhook (SSM /onca/ibis/*, never in this repo); the table maps each
        # Ibis watch to the tenants that asked for it and keeps each tenant's alerts verbatim.
        # RETAIN + PITR: the alerts are the bank's compliance evidence of what Ibis said, when.
        ibis_table = dynamodb.Table(
            self,
            "OncaIbisTable",
            table_name="onca-ibis",
            partition_key=dynamodb.Attribute(name="pk", type=dynamodb.AttributeType.STRING),
            sort_key=dynamodb.Attribute(name="sk", type=dynamodb.AttributeType.STRING),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(
                point_in_time_recovery_enabled=True),
            removal_policy=RemovalPolicy.RETAIN,
        )
        ibis_fn = lambda_.Function(
            self,
            "OncaIbis",
            runtime=LAMBDA_RUNTIME,
            handler="src.dashboard.ibis.handler",
            code=lambda_.Code.from_asset(str(LAMBDA_ASSET)),
            timeout=Duration.seconds(20),
            memory_size=256,
            environment={
                "PYTHONPATH": "/var/task",
                "ONCA_IBIS_TABLE": ibis_table.table_name,
                "ONCA_TENANT_CONFIG_TABLE": tenant_config_table.table_name,
            },
        )
        ibis_table.grant_read_write_data(ibis_fn)
        tenant_config_table.grant_read_data(ibis_fn)
        ibis_fn.add_to_role_policy(iam.PolicyStatement(
            actions=["ssm:GetParameter"],   # SecureString, aws/ssm key: the key, the signing secret, the URL
            resources=[f"arn:aws:ssm:{self.region}:{self.account}:parameter/onca/ibis/*"],
        ))
        _ibis_integ = _lambda_integ("IbisInteg", ibis_fn)
        # The receiver has no JWT: Ibis signs each delivery (HMAC over the raw body) and the
        # handler verifies it before parsing. /api/hooks/* is its own CloudFront behavior.
        auth_api.add_routes(path="/api/hooks/ibis", methods=[apigwv2.HttpMethod.POST],
                            integration=_ibis_integ)
        auth_api.add_routes(path="/api/me/ibis", methods=[apigwv2.HttpMethod.GET],
                            integration=_ibis_integ, authorizer=jwt_authorizer)
        auth_api.add_routes(path="/api/me/ibis/watch",
                            methods=[apigwv2.HttpMethod.POST, apigwv2.HttpMethod.DELETE],
                            integration=_ibis_integ, authorizer=jwt_authorizer)
        auth_api.add_routes(path="/api/me/ibis/check", methods=[apigwv2.HttpMethod.GET],
                            integration=_ibis_integ, authorizer=jwt_authorizer)

        # #181/#182/#186 agent discovery: an OAuth 2.1 authorization server in front of Cognito
        # (the fleet pattern from Tarantula #99 — own pool, own KMS key, own table) and the remote
        # MCP (/mcp read, /mcp/ops operators) + A2A (/a2a) resource servers. Both Lambdas sit on
        # the HTTP API WITHOUT the JWT authorizer: the AS is public by nature, and the resource
        # servers validate their OWN audience-bound tokens and answer 401 + WWW-Authenticate
        # themselves (no edge gate above them — the "unreachable handshake" trap).
        oauth_table = dynamodb.Table(
            self,
            "OncaOAuthTable",
            partition_key=dynamodb.Attribute(name="pk", type=dynamodb.AttributeType.STRING),
            sort_key=dynamodb.Attribute(name="sk", type=dynamodb.AttributeType.STRING),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            time_to_live_attribute="ttl",
            removal_policy=RemovalPolicy.RETAIN,   # consents + grants: never lost by a deploy
        )
        oauth_key = kms.Key(
            self,
            "OncaOAuthSigningKey",
            key_spec=kms.KeySpec.ECC_NIST_P256,
            key_usage=kms.KeyUsage.SIGN_VERIFY,
            alias="alias/onca-oauth-signing",
            removal_policy=RemovalPolicy.RETAIN,
            description="onssa.org OAuth access-token signing key (#181)",
        )
        oauth_kill = ssm.StringParameter(
            self,
            "OncaOAuthKillSwitch",
            parameter_name="/onca/oauth/disabled",
            string_value="false",
            description="true = the OAuth server refuses all flows and /mcp,/mcp/ops,/a2a all tokens",
        )
        # the OAuth facade's static upstream Cognito client (PKCE, no secret, callback = the AS's
        # own) is created with the pool in infra/identity.py (#262)
        oauth_cognito_client = _ident.oauth_client
        _oauth_env = {
            "PYTHONPATH": "/var/task",
            "ONCA_OAUTH_ISSUER": "https://onssa.org/oauth",
            "ONCA_OAUTH_TABLE": oauth_table.table_name,
            "ONCA_OAUTH_KMS_KEY": oauth_key.key_arn,
            "ONCA_OAUTH_KILL_PARAM": oauth_kill.parameter_name,
            "ONCA_TENANT_CONFIG_TABLE": tenant_config_table.table_name,
        }
        oauth_fn = lambda_.Function(
            self,
            "OncaOAuth",
            runtime=LAMBDA_RUNTIME,
            handler="src.dashboard.oauth.handler.lambda_handler",
            code=lambda_.Code.from_asset(str(LAMBDA_ASSET)),
            timeout=Duration.seconds(15),
            memory_size=256,
            environment={
                **_oauth_env,
                "ONCA_OAUTH_COGNITO_BASE_URL": _sign_in_base,
                "ONCA_OAUTH_COGNITO_CLIENT_ID": oauth_cognito_client.user_pool_client_id,
                "ONCA_OAUTH_VERIFIED_HOSTS": "",   # D6: empty until the owner names hosts
                "ONCA_USER_POOL_ID": user_pool.user_pool_id,
            },
        )
        oauth_table.grant_read_write_data(oauth_fn)
        oauth_key.grant(oauth_fn, "kms:Sign", "kms:GetPublicKey")
        oauth_kill.grant_read(oauth_fn)
        tenant_config_table.grant_read_data(oauth_fn)
        oauth_fn.add_to_role_policy(iam.PolicyStatement(
            actions=["cognito-idp:ListUsers", "cognito-idp:AdminListGroupsForUser"],  # live entitlement
            resources=[user_pool.user_pool_arn]))
        mcp_fn = lambda_.Function(
            self,
            "OncaMcp",
            runtime=LAMBDA_RUNTIME,
            handler="src.dashboard.mcp_server.lambda_handler",
            code=lambda_.Code.from_asset(str(LAMBDA_ASSET)),
            timeout=Duration.seconds(30),       # the HTTP API integration cap; `ask` fits inside it
            memory_size=1024,
            environment={
                **_oauth_env,
                "ONCA_SITE_BUCKET": site_bucket.bucket_name,
                "ONCA_ENTITIES_TABLE": entities_table.table_name,
                "ONCA_AGENT_FN": agent_fn.function_name,
                "ONCA_ACT_FN": act_fn.function_name,
            },
        )
        oauth_key.grant(mcp_fn, "kms:GetPublicKey")
        oauth_kill.grant_read(mcp_fn)
        oauth_table.grant(mcp_fn, "dynamodb:GetItem")   # refresh-family revocation check only
        site_bucket.grant_read(mcp_fn)
        entities_table.grant_read_data(mcp_fn)
        tenant_config_table.grant_read_data(mcp_fn)
        agent_fn.grant_invoke(mcp_fn)    # `ask` / A2A → the same grounded, tenant-scoped /api/ask
        act_fn.grant_invoke(mcp_fn)      # /mcp/ops → the same authorized, journaled /api/act
        # #316: Play App Signing + upload key fingerprints for /.well-known/assetlinks.json (empty = 404)
        oauth_fn.add_environment("ONCA_ANDROID_CERT_SHA256",
                                 ",".join(self.node.try_get_context("android_cert_sha256") or []))
        _oauth_integ = _lambda_integ("OAuthInteg", oauth_fn)
        for _opath in ("/oauth/{proxy+}", "/.well-known/{proxy+}"):
            auth_api.add_routes(path=_opath, methods=[apigwv2.HttpMethod.GET, apigwv2.HttpMethod.POST],
                                integration=_oauth_integ)
        _mcp_integ = _lambda_integ("McpInteg", mcp_fn)
        for _mpath in ("/mcp", "/mcp/ops", "/a2a"):
            auth_api.add_routes(path=_mpath, methods=[apigwv2.HttpMethod.GET, apigwv2.HttpMethod.POST],
                                integration=_mcp_integ)
        CfnOutput(self, "OAuthIssuer", value="https://onssa.org/oauth")

        # #164 remote sign-out: the operator act `revoke_user_sessions`; #251 `delete_account`
        # (the caller's own user: sign out, sole-user check, delete)
        act_fn.add_environment("ONCA_USER_POOL_ID", user_pool.user_pool_id)
        act_fn.add_to_role_policy(iam.PolicyStatement(
            actions=["cognito-idp:AdminUserGlobalSignOut", "cognito-idp:AdminDeleteUser",
                     "cognito-idp:ListUsers"], resources=[user_pool.user_pool_arn]))

        # POST /api/register — lazy Entry-tier self-registration for a first-time
        # Google login (see docs/google-oauth-runbook.md, src.dashboard.self_register).
        # Only exists once Google is wired: a password-only pool has no self-sign-up
        # (self_sign_up_enabled=False), so there's no path to an authenticated-but-
        # unprovisioned identity without it, and this Lambda needs federated_map_table,
        # which itself only exists inside the `if google_idp:` block above.
        self_register_fn = None   # ADR 030 sign-in alarm
        if google_idp:
            self_register_fn = lambda_.Function(
                self,
                "OncaSelfRegisterFn",
                runtime=LAMBDA_RUNTIME,
                handler="src.dashboard.self_register.lambda_handler",
                code=lambda_.Code.from_asset(str(LAMBDA_ASSET)),
                timeout=Duration.seconds(10),
                memory_size=256,
                environment={
                    "PYTHONPATH": "/var/task",
                    "ONCA_TENANT_CONFIG_TABLE": tenant_config_table.table_name,
                    "ONCA_FEDERATED_MAP_TABLE": federated_map_table.table_name,
                },
            )
            tenant_config_table.grant_read_write_data(self_register_fn)
            federated_map_table.grant_read_write_data(self_register_fn)   # #249 invite redemption
            auth_api.add_routes(
                path="/api/register",
                methods=[apigwv2.HttpMethod.POST],
                integration=_lambda_integ(
                    "SelfRegisterInteg", self_register_fn),
                authorizer=jwt_authorizer,
            )

            # #187 (owner, 2026-09-28): Onça's own Stripe webhook (/api/billing/stripe, E1 #115)
            # is RETIRED in favour of the storefront's shared dispatch contract: the storefront
            # webhook verifies Stripe and invokes OncaUpgrade (below, next to the alarms). One
            # webhook for every product means one purchase can never provision twice.

        # E3 (#155): the public contact channel — `contato@onssa.org` — so the
        # pricing/sample pages never have to show a personal inbox as the company's
        # commercial front door. `onssa.org` was SEND-only from G3 (#111): its SPF
        # record locks it to `amazonses.com`, and there was no MX record, so nothing
        # could reach a mailbox behind that address. This is the receiving half.
        #
        # SES allows exactly ONE active receipt rule SET per region, and this account
        # already has one (from another fork's support inbox) — so this adds a RULE to
        # that existing active set rather than creating a competing one, which would
        # either fail to activate or silently take over inbound routing for every
        # fork sharing the account. `SHARED_RECEIPT_RULE_SET` names it explicitly so
        # the coupling is visible in the diff, not discovered by an outage.
        SHARED_RECEIPT_RULE_SET = os.environ.get(
            "ONCA_SES_RULE_SET_NAME", "bluefin-inbound")
        CONTACT_FORWARD_PARAM = "/onca/contact/forward-to"

        contact_bucket = s3.Bucket(
            self,
            "OncaContactMailBucket",
            removal_policy=RemovalPolicy.RETAIN,  # inbound mail; never lost by a deploy
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            enforce_ssl=True,
            # Privacy policy (onssa.org/docs/privacy.html): inbound mail is kept 12 months.
            lifecycle_rules=[s3.LifecycleRule(
                id="privacy-contato-365d", prefix="contato/", expiration=Duration.days(365))],
        )
        # SES's receipt-rule S3 action writes as the SES service principal, not as an
        # IAM identity in this account — grant_put() (bucket-owner grant) can't cover
        # that. `aws:SourceAccount` is the guard against a different account's SES
        # rule writing into this bucket by guessing its name (matches the working
        # policy on this same account's other SES-fed bucket, bluefinstack's support
        # mailbox — `aws:Referer` looked right per older docs but SES's own CREATE-time
        # write probe against a prefix-restricted resource with that condition key
        # failed live: CREATE_FAILED "Could not write to bucket").
        contact_bucket.add_to_resource_policy(
            iam.PolicyStatement(
                actions=["s3:PutObject"],
                principals=[iam.ServicePrincipal("ses.amazonaws.com")],
                resources=[contact_bucket.arn_for_objects("*")],
                conditions={"StringEquals": {"aws:SourceAccount": self.account}},
            )
        )

        contact_forward_fn = lambda_.Function(
            self,
            "OncaContactForward",
            runtime=LAMBDA_RUNTIME,
            handler="src.dashboard.contact_forward.lambda_handler",
            code=lambda_.Code.from_asset(str(LAMBDA_ASSET)),
            timeout=Duration.seconds(30),
            memory_size=256,
            environment={
                "PYTHONPATH": "/var/task",
                # The operator's own inbox, kept out of this file on purpose — the
                # forwarder has no business knowing whose address that is. It is an
                # SSM parameter read at send time, created by hand (not by this
                # stack), so no deploy can blank it — the synth-time env var this
                # replaced was reset to "" by every deploy from a shell without it.
                # Missing ⇒ fails closed (forward_object refuses to forward nowhere).
                "ONCA_CONTACT_FORWARD_PARAM": CONTACT_FORWARD_PARAM,
            },
        )
        contact_bucket.grant_read(contact_forward_fn)
        contact_forward_fn.add_to_role_policy(
            iam.PolicyStatement(
                actions=["ssm:GetParameter"],
                resources=[self.format_arn(
                    service="ssm", resource="parameter",
                    resource_name=CONTACT_FORWARD_PARAM.lstrip("/"))],
            )
        )
        contact_forward_fn.add_to_role_policy(
            iam.PolicyStatement(actions=["ses:SendEmail", "ses:SendRawEmail"],
                                resources=["*"])
        )
        contact_bucket.add_event_notification(
            s3.EventType.OBJECT_CREATED,
            s3n.LambdaDestination(contact_forward_fn),
            s3.NotificationKeyFilter(prefix="contato/"),
        )

        # Client reports from the Ask chat ("Reportar", src/dashboard/feedback.py): private triage
        # store — the repo is public, so reports never go to GitHub directly. 90-day retention
        # (owner, 2026-10-18) by TTL; the owner gets a content-free e-mail via the contact path.
        feedback_table = dynamodb.Table(
            self, "OncaFeedback",
            partition_key=dynamodb.Attribute(name="pk", type=dynamodb.AttributeType.STRING),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            time_to_live_attribute="ttl",
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(
                point_in_time_recovery_enabled=False),
            removal_policy=RemovalPolicy.RETAIN,
        )
        feedback_table.grant_read_write_data(act_fn)
        act_fn.add_environment("ONCA_FEEDBACK_TABLE", feedback_table.table_name)
        act_fn.add_environment("ONCA_CONTACT_FORWARD_PARAM", CONTACT_FORWARD_PARAM)

        # #251 self-service account deletion (`delete_account`, src/dashboard/account.py): the act
        # Lambda removes the caller's own rows from every per-user store, closes a sole-user
        # self-registered tenant, then deletes the Cognito user (IAM next to #164's sign-out). No new
        # store, no new Lambda.
        for _env, _tbl in (("ONCA_PUSH_TABLE", push_table), ("ONCA_ASK_QUOTA_TABLE", ask_quota_table),
                           ("ONCA_OAUTH_TABLE", oauth_table),
                           ("ONCA_TENANT_CONFIG_TABLE", tenant_config_table),
                           ("ONCA_API_KEYS_TABLE", api_keys_table)):  # #252: forget a key's creator
            act_fn.add_environment(_env, _tbl.table_name)
            _tbl.grant_read_write_data(act_fn)
        if google_idp:
            act_fn.add_environment("ONCA_FEDERATED_MAP_TABLE", federated_map_table.table_name)
            federated_map_table.grant_read_write_data(act_fn)
        act_fn.add_to_role_policy(iam.PolicyStatement(
            actions=["ssm:GetParameter"],
            resources=[self.format_arn(service="ssm", resource="parameter",
                                       resource_name=CONTACT_FORWARD_PARAM.lstrip("/"))]))
        act_fn.add_to_role_policy(iam.PolicyStatement(
            actions=["ses:SendEmail"], resources=["*"],
            conditions={"StringEquals": {"ses:FromAddress": "contato@onssa.org"}}))

        contact_receipt_rule = ses.CfnReceiptRule(
            self,
            "OncaContactReceiptRule",
            rule_set_name=SHARED_RECEIPT_RULE_SET,
            rule=ses.CfnReceiptRule.RuleProperty(
                name="onca-contact",
                enabled=True,
                # Same list as contact_forward.INBOUND_ADDRESSES (#360): contato@ = public
                # contact; alertas@ = From of the alarm mails; app-review@ = store-reviewer
                # login (#313). One rule, one bucket and prefix, so no new resources.
                recipients=["contato@onssa.org", "alertas@onssa.org", "app-review@onssa.org"],
                actions=[
                    ses.CfnReceiptRule.ActionProperty(
                        s3_action=ses.CfnReceiptRule.S3ActionProperty(
                            bucket_name=contact_bucket.bucket_name,
                            object_key_prefix="contato/",
                        )
                    )
                ],
                tls_policy="Optional",
            ),
        )
        # CDK's add_to_resource_policy() doesn't wire an implicit CFN dependency the
        # way grant_*() does, so without this the ReceiptRule and the BucketPolicy can
        # be created in parallel — and SES validates write access to the bucket AT
        # RULE-CREATE TIME, so a race loses as CREATE_FAILED "Could not write to
        # bucket" (measured live twice before adding this).
        contact_receipt_rule.node.add_dependency(contact_bucket.policy)

        # /api/registry/* — the operator control plane over the registry, cut over from
        # shared basic-auth to a verified JWT (2026-09-11). The authorizer only proves
        # WHO is calling; registry_api.py separately requires an ELEVATED claim, so an
        # ordinary tenant token authenticates but does not authorize.
        _registry_integ = _lambda_integ("RegistryInteg", registry_fn)
        for _rpath in ("/api/registry", "/api/registry/{proxy+}"):
            auth_api.add_routes(
                path=_rpath,
                methods=[apigwv2.HttpMethod.ANY],
                integration=_registry_integ,
                authorizer=jwt_authorizer,
            )

        # /api/v1/agent/ask — the Agentic API. Deliberately NO `authorizer=` here: the
        # credential is a per-tenant API key checked in-code (agent_api.py), not a
        # Cognito JWT, so the HttpJwtAuthorizer would reject every legitimate caller.
        auth_api.add_routes(
            path="/api/v1/agent/ask",
            methods=[apigwv2.HttpMethod.POST],
            integration=_lambda_integ("AgentApiInteg", agent_api_fn),
        )
        # /api/keys[/revoke] — tenant self-service key management, JWT-gated same as
        # /api/ask (registry_api's elevated-operator check does NOT apply here).
        _keys_integ = _lambda_integ("ApiKeysInteg", api_keys_admin_fn)
        auth_api.add_routes(
            path="/api/keys",
            methods=[apigwv2.HttpMethod.GET, apigwv2.HttpMethod.POST],
            integration=_keys_integ,
            authorizer=jwt_authorizer,
        )
        auth_api.add_routes(
            path="/api/keys/revoke",
            methods=[apigwv2.HttpMethod.POST],
            integration=_keys_integ,
            authorizer=jwt_authorizer,
        )

        CfnOutput(self, "AuthApiUrl", value=auth_api.api_endpoint)

        # Cut over /api/ask to the JWT-verified HTTP API, SAME ORIGIN via CloudFront.
        # The dashboard now POSTs same-origin `/api/ask` with `Authorization: Bearer
        # <id_token>`; CloudFront forwards it (Authorization included, Host stripped) to
        # the HTTP API, whose Cognito authorizer does the crypto before the agent Lambda
        # ever runs. No edge basic-auth on this behavior (the JWT is the gate), and no
        # origin secret. Registered BEFORE the /api/* catch-all (insertion order).
        # Point the CloudFront origin at the HTTP API by its STABLE regional domain
        # rather than the `auth_api.http_api_id` token. Referencing the token would make
        # the distribution DependsOn the API, and because the Cognito app client's OAuth
        # callback URL references the distribution's own domain, that closes a CFN
        # circular dependency (distribution -> API -> authorizer -> client -> distribution).
        # The API id is stable for the life of the HTTP API; override via env for a fresh
        # account/region (read the AuthApiUrl output after the first create-only deploy).
        _auth_api_id = os.environ.get("ONCA_AUTH_API_ID", "azml8kx82k")
        api_domain = f"{_auth_api_id}.execute-api.{self.region}.amazonaws.com"
        _api_origin = cf_origins.HttpOrigin(api_domain)
        # NB `/api/registry*` must stay ahead of the `/api/*` catch-all registered
        # below — CloudFront matches behaviors by INSERTION ORDER, not specificity, so
        # losing this position would silently route curation calls to the review action.
        _api_patterns = ["/api/ask*", "/api/gaps*", "/api/feed*", "/api/registry*",
                          "/api/v1/agent*", "/api/keys*", "/api/me/*", "/api/session/*",
                          "/api/push/*",
                          "/api/hooks/*",   # #293: signed inbound webhooks (Ibis), no edge gate
                          # #181/#182/#186 — OAuth AS + MCP/A2A resource servers (no edge gate)
                          "/oauth/*", "/.well-known/*", "/mcp*", "/a2a"]
        if google_idp:
            _api_patterns.append("/api/register*")
        for _pat in _api_patterns:
            _add_behavior(
                _pat,
                _api_origin,
                viewer_protocol_policy=cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
                allowed_methods=cloudfront.AllowedMethods.ALLOW_ALL,
                cache_policy=cloudfront.CachePolicy.CACHING_DISABLED,
                origin_request_policy=cloudfront.OriginRequestPolicy.ALL_VIEWER_EXCEPT_HOST_HEADER,
            )

        # /api/* catch-all (review action) — registered AFTER /api/registry/* and
        # /api/run/* so the specific patterns win; everything else under /api/ lands here.
        _add_behavior(
            "/api/*",
            cf_origins.FunctionUrlOrigin.with_origin_access_control(
                review_url,
                origin_access_control=furl_oac,
                custom_headers={"X-Onca-Origin": origin_secret},
            ),
            viewer_protocol_policy=cloudfront.ViewerProtocolPolicy.REDIRECT_TO_HTTPS,
            allowed_methods=cloudfront.AllowedMethods.ALLOW_ALL,
            cache_policy=cloudfront.CachePolicy.CACHING_DISABLED,
            origin_request_policy=cloudfront.OriginRequestPolicy.ALL_VIEWER_EXCEPT_HOST_HEADER,
            function_associations=[
                cloudfront.FunctionAssociation(
                    function=auth_fn,
                    event_type=cloudfront.FunctionEventType.VIEWER_REQUEST,
                )
            ],
        )

        # Orchestration: one daily pipeline ordering ingest -> synth -> feed,
        # replacing the two independent schedules. Sequential execution guarantees
        # synth reads the digest this run's ingest just wrote (digest_io picks the
        # newest object in lambda-digests/) and the feed builder sees synth's
        # fresh narratives. Each task gets an empty payload so synth never mistakes
        # the ingest Lambda's {statusCode, body} return for a digest. No
        # KB-ingestion wait: synth is digest-first and KB Retrieve only enriches
        # the already-embedded corpus, so today's newest docs lagging one run is
        # acceptable.
        # Ingest is split into two PARALLEL branches on the same Lambda (mode via
        # payload): the fixed-cost STRUCTURED sources and the registry-linear NEWS
        # fetch. News no longer shares a wall-clock budget with structured, so the
        # news path scales with the registry without starving structured. Each
        # branch writes a disjoint S3 object; synth overlays them (digest_io).
        structured_ingest = sfn_tasks.LambdaInvoke(
            self,
            "StructuredIngest",
            lambda_function=func,
            payload=sfn.TaskInput.from_object({"mode": "structured"}),
            result_path=sfn.JsonPath.DISCARD,
        )
        # FAIL FAST on a Lambda sandbox timeout. Retrying a 900s timeout is never
        # useful (the work is deterministic, not transient) and it MASKS the failure:
        # on 2026-09-08..12 two full 900s timeouts plus a third attempt in flight
        # consumed the state machine's entire 45-min execution timeout, so the run
        # died as ExecutionTimedOut at 45 min instead of surfacing a clean
        # ExecutionFailed at ~15 min. MaxAttempts=0 = never retry; this retrier is
        # matched BEFORE the States.ALL one below (first match wins).
        _no_retry_on_timeout = dict(
            errors=["Sandbox.Timedout", "States.Timeout", "Lambda.Unknown"],
            max_attempts=0,
        )
        structured_ingest.add_retry(**_no_retry_on_timeout)
        structured_ingest.add_retry(
            errors=["States.ALL"],
            max_attempts=2,
            interval=Duration.seconds(30),
            backoff_rate=2.0,
        )
        news_ingest = sfn_tasks.LambdaInvoke(
            self,
            "NewsIngest",
            lambda_function=func,
            payload=sfn.TaskInput.from_object({"mode": "news"}),
            result_path=sfn.JsonPath.DISCARD,
        )
        news_ingest.add_retry(**_no_retry_on_timeout)
        news_ingest.add_retry(
            errors=["States.ALL"],
            max_attempts=2,
            interval=Duration.seconds(30),
            backoff_rate=2.0,
        )
        # #381: international sanctions lists (UN/OFAC/EU/UK, ~80 MB) on a THIRD branch of the
        # same Lambda — off the structured branch's 900 s budget. Best-effort: a failure is
        # caught into a Pass so it can never fail the run (the CCO block keeps the last state).
        sanctions_ingest = sfn_tasks.LambdaInvoke(
            self,
            "SanctionsIngest",
            lambda_function=func,
            payload=sfn.TaskInput.from_object({"mode": "sanctions"}),
            result_path=sfn.JsonPath.DISCARD,
        )
        sanctions_ingest.add_retry(**_no_retry_on_timeout)
        sanctions_ingest.add_catch(
            sfn.Pass(self, "SanctionsIngestSkipped"), result_path=sfn.JsonPath.DISCARD)
        ingest_task = sfn.Parallel(self, "Ingest", result_path=sfn.JsonPath.DISCARD)
        ingest_task.branch(structured_ingest)
        ingest_task.branch(news_ingest)
        ingest_task.branch(sanctions_ingest)
        # #196: every task downstream reads the LATEST digest in S3, so two overlapping
        # executions (a schedule + the dashboard's "Executar", or a manual run) swap digests
        # and one run's new items reach no feed. The later execution skips before ingesting
        # anything (no seen-state consumed); the earlier one produces the fresh feed.
        concurrency_guard = sfn_tasks.LambdaInvoke(
            self,
            "ConcurrencyGuard",
            lambda_function=func,
            payload=sfn.TaskInput.from_object({
                "mode": "guard",
                "state_machine": sfn.JsonPath.string_at("$$.StateMachine.Id"),
                "execution": sfn.JsonPath.string_at("$$.Execution.Id"),
            }),
            payload_response_only=True,
            result_path="$.guard",
        )
        func.add_to_role_policy(
            iam.PolicyStatement(
                actions=["states:ListExecutions"],
                resources=[Stack.of(self).format_arn(
                    service="states", resource="stateMachine", resource_name="OncaPipeline*",
                    arn_format=ArnFormat.COLON_RESOURCE_NAME)],
            )
        )
        skipped_concurrent = sfn.Succeed(
            self, "SkippedConcurrentRun",
            comment="An earlier execution is still running; it produces the fresh feed (#196).",
        )
        feature_task = sfn_tasks.LambdaInvoke(
            self,
            "FeatureTask",
            lambda_function=feature_fn,
            payload=sfn.TaskInput.from_object({}),
            result_path="$.features",
        )
        feature_task.add_retry(
            errors=["States.ALL"],
            max_attempts=2,
            interval=Duration.seconds(15),
            backoff_rate=2.0,
        )
        synth_task = sfn_tasks.LambdaInvoke(
            self,
            "SynthTask",
            lambda_function=synth,
            payload=sfn.TaskInput.from_object({}),
            result_path="$.synth",
        )
        synth_task.add_retry(
            errors=["States.ALL"],
            max_attempts=2,
            interval=Duration.seconds(30),
            backoff_rate=2.0,
        )
        silence_task = sfn_tasks.LambdaInvoke(
            self,
            "SilenceTask",
            lambda_function=silence_fn,
            payload=sfn.TaskInput.from_object({}),
            result_path="$.silence",
        )
        silence_task.add_retry(
            errors=["States.ALL"],
            max_attempts=2,
            interval=Duration.seconds(15),
            backoff_rate=2.0,
        )
        longitudinal_task = sfn_tasks.LambdaInvoke(
            self,
            "LongitudinalTask",
            lambda_function=longitudinal_fn,
            payload=sfn.TaskInput.from_object({}),
            result_path="$.longitudinal",
        )
        longitudinal_task.add_retry(
            errors=["States.ALL"],
            max_attempts=2,
            interval=Duration.seconds(15),
            backoff_rate=2.0,
        )
        comparative_task = sfn_tasks.LambdaInvoke(
            self,
            "ComparativeTask",
            lambda_function=comparative_fn,
            payload=sfn.TaskInput.from_object({}),
            result_path="$.comparative",
        )
        comparative_task.add_retry(
            errors=["States.ALL"],
            max_attempts=2,
            interval=Duration.seconds(15),
            backoff_rate=2.0,
        )
        thematic_task = sfn_tasks.LambdaInvoke(
            self,
            "ThematicTask",
            lambda_function=thematic_fn,
            payload=sfn.TaskInput.from_object({}),
            result_path="$.thematic",
        )
        thematic_task.add_retry(
            errors=["States.ALL"],
            max_attempts=2,
            interval=Duration.seconds(15),
            backoff_rate=2.0,
        )
        regulatory_task = sfn_tasks.LambdaInvoke(
            self,
            "RegulatoryTask",
            lambda_function=regulatory_fn,
            payload=sfn.TaskInput.from_object({}),
            result_path="$.regulatory",
        )
        regulatory_task.add_retry(
            errors=["States.ALL"],
            max_attempts=2,
            interval=Duration.seconds(15),
            backoff_rate=2.0,
        )
        cohort_task = sfn_tasks.LambdaInvoke(
            self,
            "CohortTask",
            lambda_function=cohort_fn,
            payload=sfn.TaskInput.from_object({}),
            result_path="$.cohort",
        )
        cohort_task.add_retry(
            errors=["States.ALL"],
            max_attempts=2,
            interval=Duration.seconds(15),
            backoff_rate=2.0,
        )
        swot_task = sfn_tasks.LambdaInvoke(
            self,
            "SwotTask",
            lambda_function=swot_fn,
            payload=sfn.TaskInput.from_object({}),
            result_path="$.swot",
        )
        swot_task.add_retry(
            errors=["States.ALL"],
            max_attempts=2,
            interval=Duration.seconds(15),
            backoff_rate=2.0,
        )
        reconcile_task = sfn_tasks.LambdaInvoke(
            self,
            "SwotReconcileTask",
            lambda_function=reconcile_fn,
            payload=sfn.TaskInput.from_object({}),
            result_path="$.reconcile",
        )
        reconcile_task.add_retry(
            errors=["States.ALL"],
            max_attempts=2,
            interval=Duration.seconds(15),
            backoff_rate=2.0,
        )
        seed_task = sfn_tasks.LambdaInvoke(
            self,
            "SwotSeedTask",
            lambda_function=seed_fn,
            payload=sfn.TaskInput.from_object({}),
            result_path="$.swot_seed",
        )
        seed_task.add_retry(
            errors=["States.ALL"],
            max_attempts=2,
            interval=Duration.seconds(15),
            backoff_rate=2.0,
        )
        maintenance_task = sfn_tasks.LambdaInvoke(
            self,
            "SwotMaintenanceTask",
            lambda_function=maintenance_fn,
            payload=sfn.TaskInput.from_object({}),
            result_path="$.swot_maintenance",
        )
        maintenance_task.add_retry(
            errors=["States.ALL"],
            max_attempts=2,
            interval=Duration.seconds(15),
            backoff_rate=2.0,
        )
        tows_task = sfn_tasks.LambdaInvoke(
            self,
            "TowsTask",
            lambda_function=tows_fn,
            payload=sfn.TaskInput.from_object({}),
            result_path="$.tows",
        )
        tows_task.add_retry(
            errors=["States.ALL"],
            max_attempts=2,
            interval=Duration.seconds(15),
            backoff_rate=2.0,
        )
        porter_task = sfn_tasks.LambdaInvoke(
            self,
            "PorterTask",
            lambda_function=porter_fn,
            payload=sfn.TaskInput.from_object({}),
            result_path="$.porter",
        )
        porter_task.add_retry(
            errors=["States.ALL"],
            max_attempts=2,
            interval=Duration.seconds(15),
            backoff_rate=2.0,
        )
        pestle_task = sfn_tasks.LambdaInvoke(
            self,
            "PestleTask",
            lambda_function=pestle_fn,
            payload=sfn.TaskInput.from_object({}),
            result_path="$.pestle",
        )
        pestle_task.add_retry(
            errors=["States.ALL"],
            max_attempts=2,
            interval=Duration.seconds(15),
            backoff_rate=2.0,
        )
        ansoff_task = sfn_tasks.LambdaInvoke(
            self,
            "AnsoffTask",
            lambda_function=ansoff_fn,
            payload=sfn.TaskInput.from_object({}),
            result_path="$.ansoff",
        )
        ansoff_task.add_retry(
            errors=["States.ALL"],
            max_attempts=2,
            interval=Duration.seconds(15),
            backoff_rate=2.0,
        )
        bcg_task = sfn_tasks.LambdaInvoke(
            self,
            "BcgTask",
            lambda_function=bcg_fn,
            payload=sfn.TaskInput.from_object({}),
            result_path="$.bcg",
        )
        bcg_task.add_retry(
            errors=["States.ALL"],
            max_attempts=2,
            interval=Duration.seconds(15),
            backoff_rate=2.0,
        )
        four_corners_task = sfn_tasks.LambdaInvoke(
            self,
            "FourCornersTask",
            lambda_function=four_corners_fn,
            payload=sfn.TaskInput.from_object({}),
            result_path="$.four_corners",
        )
        four_corners_task.add_retry(
            errors=["States.ALL"],
            max_attempts=2,
            interval=Duration.seconds(15),
            backoff_rate=2.0,
        )
        seven_s_task = sfn_tasks.LambdaInvoke(
            self,
            "SevenSTask",
            lambda_function=seven_s_fn,
            payload=sfn.TaskInput.from_object({}),
            result_path="$.seven_s",
        )
        seven_s_task.add_retry(
            errors=["States.ALL"],
            max_attempts=2,
            interval=Duration.seconds(15),
            backoff_rate=2.0,
        )
        autoapprove_task = sfn_tasks.LambdaInvoke(
            self,
            "AutoApproveTask",
            lambda_function=autoapprove_fn,
            payload=sfn.TaskInput.from_object({}),
            result_path="$.autoapprove",
        )
        autoapprove_task.add_retry(
            errors=["States.ALL"],
            max_attempts=2,
            interval=Duration.seconds(15),
            backoff_rate=2.0,
        )
        threads_task = sfn_tasks.LambdaInvoke(
            self,
            "ThreadsTask",
            lambda_function=threads_fn,
            payload=sfn.TaskInput.from_object({}),
            result_path="$.threads",
        )
        threads_task.add_retry(
            errors=["States.ALL"],
            max_attempts=2,
            interval=Duration.seconds(15),
            backoff_rate=2.0,
        )
        behavioral_task = sfn_tasks.LambdaInvoke(
            self,
            "BehavioralTask",
            lambda_function=behavioral_fn,
            payload=sfn.TaskInput.from_object({}),
            result_path="$.behavioral",
        )
        behavioral_task.add_retry(
            errors=["States.ALL"],
            max_attempts=2,
            interval=Duration.seconds(15),
            backoff_rate=2.0,
        )
        relational_task = sfn_tasks.LambdaInvoke(
            self,
            "RelationalTask",
            lambda_function=relational_fn,
            payload=sfn.TaskInput.from_object({}),
            result_path="$.relational",
        )
        relational_task.add_retry(
            errors=["States.ALL"],
            max_attempts=2,
            interval=Duration.seconds(15),
            backoff_rate=2.0,
        )
        qsa_task = sfn_tasks.LambdaInvoke(
            self,
            "WatchlistQsaTask",
            lambda_function=qsa_fn,
            payload=sfn.TaskInput.from_object({}),
            result_path="$.watchlist_qsa",
        )
        qsa_task.add_retry(
            errors=["States.ALL"],
            max_attempts=2,
            interval=Duration.seconds(15),
            backoff_rate=2.0,
        )
        operatives_task = sfn_tasks.LambdaInvoke(
            self,
            "OperativesTask",
            lambda_function=operatives_fn,
            payload=sfn.TaskInput.from_object({}),
            result_path="$.operatives",
        )
        operatives_task.add_retry(
            errors=["States.ALL"],
            max_attempts=2,
            interval=Duration.seconds(15),
            backoff_rate=2.0,
        )
        predictive_task = sfn_tasks.LambdaInvoke(
            self,
            "PredictiveTask",
            lambda_function=predictive_fn,
            payload=sfn.TaskInput.from_object({}),
            result_path="$.predictive",
        )
        predictive_task.add_retry(
            errors=["States.ALL"],
            max_attempts=2,
            interval=Duration.seconds(15),
            backoff_rate=2.0,
        )
        ecosystem_task = sfn_tasks.LambdaInvoke(
            self,
            "EcosystemTask",
            lambda_function=ecosystem_fn,
            payload=sfn.TaskInput.from_object({}),
            result_path="$.ecosystem",
        )
        ecosystem_task.add_retry(
            errors=["States.ALL"],
            max_attempts=2,
            interval=Duration.seconds(15),
            backoff_rate=2.0,
        )
        feed_task = sfn_tasks.LambdaInvoke(
            self,
            "FeedTask",
            lambda_function=feed_fn,
            payload=sfn.TaskInput.from_object({}),
            result_path="$.feed",
        )
        feed_task.add_retry(
            errors=["States.ALL"],
            max_attempts=2,
            interval=Duration.seconds(30),
            backoff_rate=2.0,
        )

        # Parallelised pipeline (issue #10). Every task takes an empty payload and
        # coordinates ONLY through S3, so the only ordering constraints are data
        # dependencies. Sequential prefix (ingest → feature → synth) produces the
        # digest/features/narratives; then all axis + framework detectors run
        # concurrently (they read features + this run's narratives, write disjoint
        # outputs); FeedTask aggregates everything last. The critical path is the
        # SWOT belief chain + framework fan-out, so wall-clock ≈ that branch, not the
        # sum of ~24 steps. Fan-out concurrency is covered by each task's retry.
        frameworks_parallel = (
            sfn.Parallel(self, "Frameworks", result_path=sfn.JsonPath.DISCARD)
            .branch(tows_task)
            .branch(porter_task)
            .branch(pestle_task)
            .branch(ansoff_task)
            .branch(bcg_task)
            .branch(four_corners_task)
            .branch(seven_s_task)
        )
        # SWOT store is sequential (build → reconcile → seed → maintenance); the
        # framework drafters read it, then auto-approval folds their proposals in.
        swot_branch = (
            swot_task.next(reconcile_task).next(seed_task).next(maintenance_task)
            .next(frameworks_parallel).next(autoapprove_task)
        )
        # QSA (Receita ownership) feeds the operatives person-graph.
        qsa_branch = qsa_task.next(operatives_task)

        # Phase 1 — belief feeders. SwotTask builds beliefs from THIS run's axis
        # narratives that carry a swot_hint (comparative/cohort/thematic) or derive
        # S/W (longitudinal/silence) — swot_store._belief_from_narrative. So these
        # five must finish BEFORE the SWOT branch, or SWOT (and the frameworks over
        # it) miss this run's hints (they'd only land next run via the 90d window).
        # They are independent of each other, so run them concurrently.
        belief_axes = (
            sfn.Parallel(self, "BeliefAxes", result_path=sfn.JsonPath.DISCARD)
            .branch(silence_task)
            .branch(longitudinal_task)
            .branch(comparative_task)
            .branch(thematic_task)
            .branch(cohort_task)
        )
        # Phase 2 — the SWOT+frameworks chain runs concurrently with the detectors
        # that neither feed SWOT nor are read by it (regulatory, threads, behavioral,
        # relational, qsa→operatives, predictive, ecosystem).
        detectors = (
            sfn.Parallel(self, "Detectors", result_path=sfn.JsonPath.DISCARD)
            .branch(swot_branch)
            .branch(regulatory_task)
            .branch(threads_task)
            .branch(behavioral_task)
            .branch(relational_task)
            .branch(qsa_branch)
            .branch(predictive_task)
            .branch(ecosystem_task)
        )
        pipeline = sfn.StateMachine(
            self,
            "OncaPipeline",
            definition_body=sfn.DefinitionBody.from_chainable(
                concurrency_guard.next(
                    sfn.Choice(self, "AnotherRunInFlight")
                    .when(sfn.Condition.boolean_equals("$.guard.busy", True), skipped_concurrent)
                    .otherwise(
                        ingest_task.next(feature_task)
                        .next(synth_task)
                        .next(belief_axes)
                        .next(detectors)
                        .next(feed_task)
                    )
                )
            ),
            # Budget for a 15-min ingest, then synth, then the detector fan-out, then
            # feed. NOT sized to absorb retried ingest timeouts any more — a sandbox
            # timeout now fails the execution immediately (see _no_retry_on_timeout),
            # so this ceiling is a backstop rather than the thing that surfaces a stall.
            timeout=Duration.minutes(45),
        )

        # Ad-hoc run trigger (OncaRunTrigger, defined above): the Lambda creates a
        # one-shot EventBridge Scheduler that StartExecutions this pipeline. The
        # Scheduler assumes this role; the Lambda may create/update/read that one
        # named schedule and pass this role to the scheduler service.
        scheduler_role = iam.Role(
            self,
            "OncaAdhocSchedulerRole",
            assumed_by=iam.ServicePrincipal("scheduler.amazonaws.com"),
        )
        pipeline.grant_start_execution(scheduler_role)
        # Live status read for the dashboard's "Executar" button: ListExecutions /
        # DescribeExecution / GetExecutionHistory so the latest run's current step
        # can be surfaced (GET /api/run/). Read-only — write stays with the scheduler.
        pipeline.grant_read(run_fn)
        run_fn.add_environment("ONCA_PIPELINE_ARN", pipeline.state_machine_arn)
        run_fn.add_environment("ONCA_SCHEDULER_ROLE_ARN", scheduler_role.role_arn)
        adhoc_schedule_arn = Stack.of(self).format_arn(
            service="scheduler",
            resource="schedule",
            resource_name="default/onca-adhoc-run",
        )
        run_fn.add_to_role_policy(
            iam.PolicyStatement(
                actions=[
                    "scheduler:CreateSchedule",
                    "scheduler:UpdateSchedule",
                    "scheduler:GetSchedule",
                    "scheduler:DeleteSchedule",
                ],
                resources=[adhoc_schedule_arn],
            )
        )
        run_fn.add_to_role_policy(
            iam.PolicyStatement(
                actions=["iam:PassRole"],
                resources=[scheduler_role.role_arn],
                conditions={"StringEquals": {"iam:PassedToService": "scheduler.amazonaws.com"}},
            )
        )

        # ADR 020 /api/act: the write agent's `trigger_run` action reuses the SAME
        # debounced ad-hoc schedule as OncaRunTrigger, so it needs the same scheduler
        # create/update + PassRole grants and the pipeline arn env.
        act_fn.add_environment("ONCA_PIPELINE_ARN", pipeline.state_machine_arn)
        act_fn.add_environment("ONCA_SCHEDULER_ROLE_ARN", scheduler_role.role_arn)
        act_fn.add_to_role_policy(
            iam.PolicyStatement(
                actions=[
                    "scheduler:CreateSchedule",
                    "scheduler:UpdateSchedule",
                    "scheduler:GetSchedule",
                ],
                resources=[adhoc_schedule_arn],
            )
        )
        act_fn.add_to_role_policy(
            iam.PolicyStatement(
                actions=["iam:PassRole"],
                resources=[scheduler_role.role_arn],
                conditions={"StringEquals": {"iam:PassedToService": "scheduler.amazonaws.com"}},
            )
        )

        # Intraday triggers. Brazil is UTC-3 year-round (no DST since 2019), so
        # these UTC crons map to fixed BRT wall-clock times and never drift.
        # Times land fresh feeds inside corporate office hours (08–18 BRT), just
        # after the main gov publish windows. Add more (label, utc_h, utc_m)
        # tuples to grow 3 -> 5 runs/day; each gets its own rule + target.
        pipeline_runs = [
            ("Abertura", 9, 45),     # 06:45 BRT — DOU AM edition + overnight CVM/SEC
            ("MeioDia", 15, 30),     # 12:30 BRT — morning BCB acts + AM news
            ("Fechamento", 20, 30),  # 17:30 BRT — afternoon filings + SEC US-morning
        ]
        for label, utc_hour, utc_minute in pipeline_runs:
            rule = events.Rule(
                self,
                f"OncaPipelineSchedule{label}",
                schedule=events.Schedule.cron(
                    minute=str(utc_minute), hour=str(utc_hour)
                ),
                enabled=True,
            )
            rule.add_target(targets.SfnStateMachine(pipeline))

        # --- Issue #109: operational alerting (pipeline failure + feed staleness) -----------
        # One SNS topic, one notifier Lambda, delivered on the SAME Teams/Slack/email channels
        # as the weekly digest (src/dashboard/weekly_digest.py) — one delivery config, not two.
        # Before this, a broken pipeline or a silently-stale feed.json was invisible until
        # someone opened the dashboard; there was no "Phase 3 push" for OPERATIONAL health,
        # only for the CSO content brief.
        alerts_topic = sns.Topic(self, "OncaAlertsTopic")
        # #178 coverage alarm: synth publishes "possível evento setorial não capturado" to the
        # operator alert path (same SNS topic -> alert_notifier) when an industry's news breadth
        # spikes with no matching sector event (#177). Rate-limited per industry in the synth.
        alerts_topic.grant_publish(synth)
        synth.add_environment("ONCA_ALERTS_TOPIC_ARN", alerts_topic.topic_arn)
        synth.add_environment("ONCA_COVERAGE_ALARM_NOTIFY", "true")
        alert_fn = lambda_.Function(
            self,
            "OncaAlertNotifier",
            runtime=LAMBDA_RUNTIME,
            handler="src.dashboard.alert_notifier.lambda_handler",
            code=lambda_.Code.from_asset(str(LAMBDA_ASSET)),
            timeout=Duration.seconds(30),
            memory_size=256,
            environment={
                "PYTHONPATH": "/var/task",
                "ONCA_DASHBOARD_URL": "https://d37aa8gtuqquoe.cloudfront.net/exec",
                # ADR 030: until 2026-11-03 no channel was configured (neither env nor the
                # /onca/api-key parameter held these), so every alarm since #109 went nowhere.
                # onssa.org is an SES-verified domain; the recipient is the stack's alertEmail.
                "ONCA_ALERT_EMAIL_FROM": "alertas@onssa.org",
                "ONCA_ALERT_EMAIL_TO": self.node.try_get_context("alertEmail") or "",
            },
        )
        # Same channel-config lookup as feed_fn's weekly digest (env, falling back to the
        # shared /onca/api-key parameter) and the same SES send-only scope.
        alert_fn.add_to_role_policy(
            iam.PolicyStatement(
                actions=["ssm:GetParameter"],   # SecureString, aws/ssm key (#292)
                resources=[ONCA_API_KEY_PARAM_ARN.format(region=self.region, account=self.account)],
            )
        )
        alert_fn.add_to_role_policy(
            iam.PolicyStatement(actions=["ses:SendEmail", "ses:SendRawEmail"], resources=["*"])
        )
        alerts_topic.add_subscription(sns_subs.LambdaSubscription(alert_fn))

        # #187: the storefront dispatch target (Signals-Storefront #7 contract, as Tarantula's
        # TarantulaUpgrade). Invoked async over IAM by the storefront webhook's role ONLY; a paid
        # purchase that can't attach to a tenant raises, and the error alarm pages.
        # Storefront #7 item 1: an event that still fails after Lambda's async retries is KEPT
        # (the dispatch payload: tenant_ref, tier, module/combo, stripe_event_id; no email) in
        # this queue for reconciliation, instead of vanishing. 14 days is the SQS maximum.
        upgrade_failed_q = sqs.Queue(
            self, "OncaUpgradeFailedQueue",
            retention_period=Duration.days(14),
            encryption=sqs.QueueEncryption.SQS_MANAGED,
            enforce_ssl=True,
        )
        upgrade_fn = lambda_.Function(
            self, "OncaUpgrade",
            runtime=LAMBDA_RUNTIME,
            handler="src.dashboard.upgrade.lambda_handler",
            code=lambda_.Code.from_asset(str(LAMBDA_ASSET)),
            timeout=Duration.seconds(30),
            memory_size=256,
            reserved_concurrent_executions=2,
            environment={"PYTHONPATH": "/var/task",
                         "ONCA_TENANT_CONFIG_TABLE": tenant_config_table.table_name},
            retry_attempts=2,
            on_failure=lambda_dest.SqsDestination(upgrade_failed_q),
        )
        tenant_config_table.grant_read_write_data(upgrade_fn)
        storefront_role = self.node.try_get_context("storefrontWebhookRoleArn") or (
            "arn:aws:iam::668449743071:role/StorefrontStack-WebhookFnServiceRole261427C9-ArSkDimPkmHr")
        upgrade_fn.add_permission(
            "StorefrontWebhookInvoke", principal=iam.ArnPrincipal(storefront_role),
            action="lambda:InvokeFunction")
        cloudwatch.Alarm(
            self, "OncaUpgradeErrorAlarm",
            alarm_description="A storefront purchase failed to apply to an Onça tenant (#187): "
                              "paid but not provisioned. See the OncaUpgrade log.",
            metric=upgrade_fn.metric_errors(period=Duration.minutes(5), statistic="Sum"),
            threshold=1, evaluation_periods=1,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        ).add_alarm_action(cw_actions.SnsAction(alerts_topic))
        cloudwatch.Alarm(
            self, "OncaUpgradeFailedQueueAlarm",
            alarm_description="A paid storefront event exhausted OncaUpgrade's retries and is parked "
                              "in OncaUpgradeFailedQueue (Signals-Storefront #7): reconcile it "
                              "within 14 days (the queue's retention).",
            metric=upgrade_failed_q.metric_approximate_number_of_messages_visible(
                period=Duration.minutes(5), statistic="Maximum"),
            threshold=1, evaluation_periods=1,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        ).add_alarm_action(cw_actions.SnsAction(alerts_topic))
        CfnOutput(self, "UpgradeFunctionName", value=upgrade_fn.function_name)
        CfnOutput(self, "UpgradeFailedQueueUrl", value=upgrade_failed_q.queue_url)

        # Pipeline health: CDK's built-in State Machine metrics. `evaluation_periods=1` over a
        # 1-day period means ANY failed/timed-out execution in a day fires once — this is a
        # daily pipeline, so there is no "flapping" risk to smooth out with a longer window.
        cloudwatch.Alarm(
            self,
            "OncaPipelineFailedAlarm",
            metric=pipeline.metric_failed(period=Duration.days(1), statistic="Sum"),
            threshold=1,
            evaluation_periods=1,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        ).add_alarm_action(cw_actions.SnsAction(alerts_topic))
        cloudwatch.Alarm(
            self,
            "OncaPipelineTimedOutAlarm",
            metric=pipeline.metric_timed_out(period=Duration.days(1), statistic="Sum"),
            threshold=1,
            evaluation_periods=1,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        ).add_alarm_action(cw_actions.SnsAction(alerts_topic))

        # Feed staleness: feed_builder emits `Onca/FeedPublished` on every successful publish
        # (3x/day; the largest scheduled gap is ~13h15m overnight). 16 missing hourly datapoints
        # in a row means no successful publish in 16h — comfortably past that gap without being
        # so loose it'd miss a full missed day. `BREACHING` on missing data is deliberate: a
        # successful run that publishes NOTHING is indistinguishable from "the metric never
        # fired", and both should page.
        cloudwatch.Alarm(
            self,
            "OncaFeedStaleAlarm",
            metric=cloudwatch.Metric(
                namespace="Onca", metric_name="FeedPublished",
                period=Duration.hours(1), statistic="Sum",
            ),
            threshold=1,
            evaluation_periods=16,
            datapoints_to_alarm=16,
            comparison_operator=cloudwatch.ComparisonOperator.LESS_THAN_THRESHOLD,
            treat_missing_data=cloudwatch.TreatMissingData.BREACHING,
        ).add_alarm_action(cw_actions.SnsAction(alerts_topic))

        # --- ADR 022 Phase 3: OncaFinancialsPipeline (monthly, decoupled) --------------------
        # Financial-soundness data (Basileia et al.; later the monthly balancete trajectory + the
        # FinBERT tone Batch Transform) refreshes ~monthly, not 3×/day. It gets its OWN state
        # machine on a monthly cron so the slow/heavy financial work lives OUTSIDE the daily
        # latency budget and a financial-run failure never touches the 3×/day cycle. The two
        # pipelines are decoupled purely through S3: this one WRITES soundness/index.json, the
        # daily feed_builder READS it. A base-month no-op guard makes re-runs almost free.
        financials_fn = lambda_.Function(
            self,
            "OncaFinancials",
            runtime=LAMBDA_RUNTIME,
            handler="src.ingest.bcb_soundness.lambda_handler",
            code=lambda_.Code.from_asset(str(LAMBDA_ASSET)),
            # #150 — this handler runs FIVE ingests (solvency, fundamentals, inadimplência,
            # resultados, KM1) and was timing out at 5 min with no output. The regex fix in
            # `entities._word_re` cut the dominant cost ~7x, but 5 min was never a sane
            # ceiling for five sequential network ingests. 1769MB is the full-vCPU tier —
            # the work is CPU-bound in the resolver, so this is cheaper per run, not dearer.
            timeout=Duration.minutes(12),
            memory_size=1769,
            environment={
                "PYTHONPATH": "/var/task",
                "ONCA_DIGESTS_BUCKET": digests_bucket.bucket_name,
                "ONCA_ENTITIES_TABLE": entities_table.table_name,
                # #299 (ADR 022 Phase 6): Pilar 3 risk-report prose -> the KB data source.
                "ONCA_PILAR3_KB": "true",
                "ONCA_RAW_BUCKET": raw_bucket.bucket_name,
                "ONCA_KB_ID": knowledge_base.attr_knowledge_base_id,
                "ONCA_KB_DATA_SOURCE_ID": data_source.attr_data_source_id,
            },
        )
        digests_bucket.grant_read_write(financials_fn)   # read prior index + write soundness/
        entities_table.grant_read_data(financials_fn)    # resolve_entities reads the registry
        # #299: write pilar3/<entity>/<date>.txt to the KB bucket; read = the seen-set check
        # (HEAD on an existing filing), then one ingestion job when something new was written.
        raw_bucket.grant_read(financials_fn, "pilar3/*")
        raw_bucket.grant_put(financials_fn, "pilar3/*")
        financials_fn.add_to_role_policy(
            iam.PolicyStatement(
                actions=["bedrock:StartIngestionJob"],
                resources=[knowledge_base.attr_knowledge_base_arn],
            )
        )

        # ADR 022 Tier B — monthly COSIF balancete trajectory (a 2nd task on the same monthly SM).
        balancete_fn = lambda_.Function(
            self,
            "OncaBalancete",
            runtime=LAMBDA_RUNTIME,
            handler="src.ingest.bcb_balancete.lambda_handler",
            code=lambda_.Code.from_asset(str(LAMBDA_ASSET)),
            timeout=Duration.minutes(10),   # downloads + parses a ~10MB monthly CSV
            memory_size=1024,
            environment={
                "PYTHONPATH": "/var/task",
                "ONCA_DIGESTS_BUCKET": digests_bucket.bucket_name,
                "ONCA_ENTITIES_TABLE": entities_table.table_name,
            },
        )
        digests_bucket.grant_read_write(balancete_fn)
        entities_table.grant_read_data(balancete_fn)

        # #145 / ADR 028 — CVM DFP + ITR statements. Moved here off the 3x/day ingest
        # handler, where it was gated behind an env var that was never set in CDK, so it
        # had never run in the deployed stack. CVM publishes quarterly; monthly is already
        # more often than the data changes.
        cvm_statements_fn = lambda_.Function(
            self,
            "OncaCvmStatements",
            runtime=LAMBDA_RUNTIME,
            handler="src.ingest.cvm_financials.lambda_handler",
            code=lambda_.Code.from_asset(str(LAMBDA_ASSET)),
            # Downloads + parses BOTH packages (~13MB DFP + ~20MB ITR). Measured locally
            # 2026-09-19: 2.5s/272MB for DFP, 5.9s/520MB for ITR, so the ceiling here is
            # the ITR DRE member held as dicts, not the wall clock.
            timeout=Duration.minutes(10),
            memory_size=2048,
            environment={
                "PYTHONPATH": "/var/task",
                "ONCA_DIGESTS_BUCKET": digests_bucket.bucket_name,
                "ONCA_ENTITIES_TABLE": entities_table.table_name,
            },
        )
        digests_bucket.grant_read_write(cvm_statements_fn)
        entities_table.grant_read_data(cvm_statements_fn)

        # #152 — issuer IR workbooks (MZiQ "Séries Históricas") for the ratios neither COSIF
        # nor CVM carries: NIM, the issuer's own efficiency, ROE/ROA, Basileia, IFRS-9 stages.
        # Five curated issuers, ~2 catalog calls + one ≤1.3MB workbook each; the timeout is
        # headroom for the MZiQ API, not the parse. Writes financials/issuer_kpis.json only.
        issuer_kpis_fn = lambda_.Function(
            self,
            "OncaIssuerKpis",
            runtime=LAMBDA_RUNTIME,
            handler="src.ingest.mziq_workbooks.lambda_handler",
            code=lambda_.Code.from_asset(str(LAMBDA_ASSET)),
            timeout=Duration.minutes(5),
            memory_size=512,
            environment={
                "PYTHONPATH": "/var/task",
                "ONCA_DIGESTS_BUCKET": digests_bucket.bucket_name,
                "ONCA_ENTITIES_TABLE": entities_table.table_name,
            },
        )
        digests_bucket.grant_read_write(issuer_kpis_fn)
        entities_table.grant_read_data(issuer_kpis_fn)    # resolve_by_cnpj reads the registry

        # #159 — CPO Product Radar: Apple reviews RSS (daily, beats the 500-review cap) + optional
        # YouTube (≤1,000 units/day; YOUTUBE_API_KEY in the api-key secret, leg disabled without
        # it) + Nova Lite classification. Writes product_radar/{latest,state,YYYY-MM-DD}.json and
        # prunes dated snapshots >30 d. Cold run (empty state) ≈51 s per product; warm daily <1 min.
        cpo_radar_fn = lambda_.Function(
            self,
            "OncaCpoRadar",
            runtime=LAMBDA_RUNTIME,
            handler="src.ingest.cpo_radar.lambda_handler",
            code=lambda_.Code.from_asset(str(LAMBDA_ASSET)),
            # 10 subjects since 2026-09-26: a cold backfill of the high-volume apps (Itaú,
            # Bradesco: 3M+ ratings) runs several minutes; a warm daily run stays short.
            timeout=Duration.minutes(15),
            memory_size=512,
            environment={
                "PYTHONPATH": "/var/task",
                "ONCA_DIGESTS_BUCKET": digests_bucket.bucket_name,
                # ~100 units of creator search per subject + a few for uploads/videos: 10
                # subjects need ~1,020/day. 2,000 = 20% of the key's 10k daily quota.
                "ONCA_CPO_YT_QUOTA": "2000",
                "ONCA_CPO_YT_SEARCH_PAGES": "1",
                "ONCA_CPO_YT_LOOKBACK_DAYS": "2",
                # subjects come from the registry (entity.product_radar); the checked-in
                # cpo_radar_subjects.json is seed-only and a loud fallback.
                "ONCA_ENTITIES_TABLE": entities_table.table_name,
            },
        )
        digests_bucket.grant_read_write(cpo_radar_fn)
        entities_table.grant_read_data(cpo_radar_fn)   # includes DeleteObject for the 30-d prune
        cpo_radar_fn.add_to_role_policy(iam.PolicyStatement(
            actions=["bedrock:InvokeModel"],             # Converse is authorized by InvokeModel
            resources=[
                "arn:aws:bedrock:*::foundation-model/amazon.nova-lite-v1:0",
                f"arn:aws:bedrock:{self.region}:{self.account}:inference-profile/us.amazon.nova-lite-v1:0",
            ],
        ))
        cpo_radar_fn.add_to_role_policy(iam.PolicyStatement(
            actions=["ssm:GetParameter"],   # SecureString, aws/ssm key (#292)
            resources=[ONCA_API_KEY_PARAM_ARN.format(region=self.region, account=self.account)],
        ))
        # Own daily schedule, NOT the pipeline: OncaPipeline runs 3×/day, which would triple the
        # YouTube quota and Nova spend for no new data. 06:15 UTC = 03:15 BRT, so the 09:45
        # pipeline run's feed_builder picks up the fresh latest.json; a failure just leaves the
        # previous latest.json in place. NOT 08:30 (#159): that is 01:30 Pacific, when Apple's
        # review RSS hands out empty pages (5-10 of 10 apps empty every day, 09-28..10-01, even
        # after the deferred retry); the same Lambda fetched them all at 22:45 UTC.
        events.Rule(
            self,
            "OncaCpoRadarDaily",
            schedule=events.Schedule.cron(minute="15", hour="6"),
        ).add_target(targets.LambdaFunction(cpo_radar_fn, retry_attempts=1))
        # 2026-10-03: the "01:30 Pacific window" was wrong: Apple's legacy RSS is intermittent at
        # every hour, from AWS and from a workstation alike. Later same-day passes re-ask ONLY the
        # apps today's run left empty (App Store only, no YouTube units) and merge into today's
        # latest.json. 08:15 lands before the 09:45 pipeline; the rest feed the next pipeline runs
        # and tomorrow's baseline. All four stay on the same BRT day as the 06:15 run.
        events.Rule(
            self,
            "OncaCpoRadarAppstoreRefill",
            schedule=events.Schedule.cron(minute="15", hour="8,12,16,20"),
        ).add_target(targets.LambdaFunction(
            cpo_radar_fn, retry_attempts=0,
            event=events.RuleTargetInput.from_object({"appstore_refill": True})))

        soundness_task = sfn_tasks.LambdaInvoke(
            self,
            "SoundnessTask",
            lambda_function=financials_fn,
            payload=sfn.TaskInput.from_object({}),
            result_path="$.soundness",
        )
        soundness_task.add_retry(
            errors=["States.ALL"],
            max_attempts=2,
            interval=Duration.seconds(30),
            backoff_rate=2.0,
        )
        balancete_task = sfn_tasks.LambdaInvoke(
            self,
            "BalanceteTask",
            lambda_function=balancete_fn,
            payload=sfn.TaskInput.from_object({}),
            result_path="$.balancete",
        )
        balancete_task.add_retry(
            errors=["States.ALL"],
            max_attempts=2,
            interval=Duration.seconds(30),
            backoff_rate=2.0,
        )
        cvm_statements_task = sfn_tasks.LambdaInvoke(
            self,
            "CvmStatementsTask",
            lambda_function=cvm_statements_fn,
            payload=sfn.TaskInput.from_object({}),
            result_path="$.cvm_statements",
        )
        cvm_statements_task.add_retry(
            errors=["States.ALL"],
            max_attempts=2,
            interval=Duration.seconds(30),
            backoff_rate=2.0,
        )
        issuer_kpis_task = sfn_tasks.LambdaInvoke(
            self,
            "IssuerKpisTask",
            lambda_function=issuer_kpis_fn,
            payload=sfn.TaskInput.from_object({}),
            result_path="$.issuer_kpis",
        )
        issuer_kpis_task.add_retry(
            errors=["States.ALL"],
            max_attempts=2,
            interval=Duration.seconds(30),
            backoff_rate=2.0,
        )

        # ADR 022 Phase 5 — FinBERT-PT-BR financial-tone (SHADOW), scale-to-zero via a SageMaker
        # HuggingFace-DLC endpoint. The Lambda invokes the endpoint (env ONCA_FINBERT_ENDPOINT); with
        # no endpoint set it no-ops (the last shadow store stands — never fabricates tone). Kept a
        # SHADOW task: it writes financial_tone/index.json but nothing surfaces it yet.
        tone_fn = lambda_.Function(
            self,
            "OncaFinancialTone",
            runtime=LAMBDA_RUNTIME,
            handler="src.synth.financial_tone.lambda_handler",
            code=lambda_.Code.from_asset(str(LAMBDA_ASSET)),
            timeout=Duration.minutes(10),
            memory_size=512,
            environment={
                "PYTHONPATH": "/var/task",
                "ONCA_DIGESTS_BUCKET": digests_bucket.bucket_name,
                # Scale-to-zero SageMaker HuggingFace-DLC serverless endpoint (FinBERT-PT-BR),
                # provisioned out-of-band (scripts/deploy_finbert_endpoint.py). Override via env.
                "ONCA_FINBERT_ENDPOINT": os.environ.get("ONCA_FINBERT_ENDPOINT", "onca-finbert-ptbr"),
            },
        )
        digests_bucket.grant_read_write(tone_fn)   # read soundness/ + write financial_tone/
        tone_fn.add_to_role_policy(iam.PolicyStatement(
            actions=["sagemaker:InvokeEndpoint"], resources=["*"]))

        tone_task = sfn_tasks.LambdaInvoke(
            self,
            "ToneTask",
            lambda_function=tone_fn,
            payload=sfn.TaskInput.from_object({}),
            result_path="$.tone",
        )
        tone_task.add_retry(
            errors=["States.ALL"], max_attempts=2, interval=Duration.seconds(20), backoff_rate=2.0,
        )
        # #150 — the four tasks used to run as one linear chain, so when SoundnessTask timed
        # out it took balancete, the CVM statements (#145) and tone down with it and every
        # financial store went stale together. That coupling was incidental: the tasks share
        # no data except tone, which reads what soundness writes. Only that edge is real.
        #
        # Each branch also catches its own failure into a Pass, so a branch that dies leaves
        # the others' results intact instead of failing the whole Parallel.
        def _resilient(task: sfn.IChainable, name: str) -> sfn.IChainable:
            task.add_catch(                                     # type: ignore[attr-defined]
                sfn.Pass(self, f"{name}Failed", result=sfn.Result.from_object(
                    {"status": "failed", "task": name})),
                errors=["States.ALL"], result_path="$.error",
            )
            return task

        financials_branches = sfn.Parallel(self, "FinancialsBranches", result_path="$.branches")
        financials_branches.branch(
            _resilient(soundness_task, "Soundness").next(_resilient(tone_task, "Tone")))
        financials_branches.branch(_resilient(balancete_task, "Balancete"))
        financials_branches.branch(_resilient(cvm_statements_task, "CvmStatements"))
        # #152 — quarterly data on the monthly cadence: the store only changes when an issuer
        # publishes a new workbook, and a re-run over an unchanged quarter rewrites the same KPIs.
        financials_branches.branch(_resilient(issuer_kpis_task, "IssuerKpis"))

        financials_pipeline = sfn.StateMachine(
            self,
            "OncaFinancialsPipeline",
            definition_body=sfn.DefinitionBody.from_chainable(financials_branches),
            # The branches run concurrently now, so this bounds the slowest one (soundness →
            # tone) rather than their sum.
            timeout=Duration.minutes(45),
        )
        # Monthly: the 6th at 06:00 UTC (03:00 BRT) — a few days after month-end so BCB has
        # published. The no-op guard skips cheaply on months where the quarter is unchanged.
        events.Rule(
            self,
            "OncaFinancialsScheduleMonthly",
            schedule=events.Schedule.cron(minute="0", hour="6", day="6"),
            enabled=True,
        ).add_target(targets.SfnStateMachine(financials_pipeline))

        # --- ADR 030: monitoring — alarms on the user paths, size watch, authenticated canary ---
        # Both 2026-11-03 incidents (a Google login 500, a feed over Lambda's 6 MB response cap)
        # reached the owner before any alarm: only the pipeline and the feed heartbeat were
        # watched. The stack is close to CloudFormation's 500-resource limit, so related signals
        # share one metric-math alarm (<= 10 metrics each) instead of an alarm per function.
        _alarm_action = cw_actions.SnsAction(alerts_topic)

        def _alarm(cid: str, description: str, expression: str, metrics: dict[str, cloudwatch.IMetric],
                   threshold: float, *, period: Duration = Duration.minutes(5), evaluations: int = 1,
                   below: bool = False, missing: cloudwatch.TreatMissingData = cloudwatch.TreatMissingData.NOT_BREACHING,
                   ) -> cloudwatch.Alarm:
            a = cloudwatch.Alarm(
                self, cid, alarm_name=f"Onca-{cid.removeprefix('OncaAlarm')}",
                alarm_description=description,
                metric=cloudwatch.MathExpression(expression=expression, using_metrics=metrics, period=period),
                threshold=threshold, evaluation_periods=evaluations,
                comparison_operator=(cloudwatch.ComparisonOperator.LESS_THAN_THRESHOLD if below else
                                     cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD),
                treat_missing_data=missing,
            )
            a.add_alarm_action(_alarm_action)
            a.add_ok_action(_alarm_action)
            return a

        _5m = Duration.minutes(5)

        def _errs(fns: dict[str, Any], throttles: tuple[str, ...] = ()) -> dict[str, cloudwatch.IMetric]:
            m: dict[str, cloudwatch.IMetric] = {
                f"e{k}": f.metric_errors(period=_5m, statistic="Sum") for k, f in fns.items() if f}
            m.update({f"t{k}": fns[k].metric_throttles(period=_5m, statistic="Sum") for k in throttles if fns.get(k)})
            return m

        _signin = _errs({"pre": pretoken_fn, "ses": session_fn, "oau": oauth_fn, "reg": self_register_fn},
                        ("pre", "ses"))
        _alarm("OncaAlarmSignInErrors",
               "ADR 030: a sign-in Lambda (pre-token trigger, session broker, OAuth, self-register) "
               "failed or was throttled. A pre-token failure blocks EVERY login.",
               " + ".join(f"FILL({k},0)" for k in _signin), _signin, 1)
        _data = _errs({"fee": feed_api_fn, "ask": agent_fn, "aap": agent_api_fn, "act": act_fn,
                       "psh": push_api_fn, "mcp": mcp_fn, "ibi": ibis_fn}, ("fee", "ask"))
        _alarm("OncaAlarmUserApiErrors",
               "ADR 030: a user-facing API Lambda (feed, Ask, Agentic API, act, push, MCP, Ibis hook) "
               "failed, timed out, hit the 6 MB response cap, or was throttled.",
               " + ".join(f"FILL({k},0)" for k in _data), _data, 1)
        if pretoken_fn:
            _alarm("OncaAlarmPreTokenSlow",
                   "ADR 030: the pre-token trigger's slowest run passed 3 s. Cognito allows 5 s, then "
                   "retries; past that a Google login returns HTTP 500 (2026-11-03).",
                   "p", {"p": pretoken_fn.metric_duration(period=Duration.hours(1), statistic="Maximum")},
                   3000, period=Duration.hours(1))
        _api_dims = {"ApiId": auth_api.api_id}
        _alarm("OncaAlarmApi5xx",
               "ADR 030: the HTTP API behind /api/* answered 5xx (handled 500s included, which the "
               "Lambda error metric does not count).",
               "FILL(x,0)", {"x": cloudwatch.Metric(namespace="AWS/ApiGateway", metric_name="5xx",
                                                     dimensions_map=_api_dims, period=_5m, statistic="Sum")}, 1)
        _cf_dims = {"DistributionId": distribution.distribution_id, "Region": "Global"}
        _alarm("OncaAlarmCdn5xx",
               "ADR 030: onssa.org served 5 or more 5xx responses in 5 minutes (origin, S3, edge "
               "functions or API).",
               "FILL(req,0) * FILL(rate,0) / 100",
               {"req": cloudwatch.Metric(namespace="AWS/CloudFront", metric_name="Requests",
                                         dimensions_map=_cf_dims, period=_5m, statistic="Sum"),
                "rate": cloudwatch.Metric(namespace="AWS/CloudFront", metric_name="5xxErrorRate",
                                          dimensions_map=_cf_dims, period=_5m, statistic="Average")}, 5)
        _alarm("OncaAlarmFeedResponseSize",
               "ADR 030 size watch: a /api/feed response passed 4 MB (Lambda's cap is 6 MB; "
               "2026-11-03 outage). Trim the feed or page it per module before it grows further.",
               "s", {"s": cloudwatch.Metric(namespace="Onca", metric_name="FeedResponseBytes",
                                            dimensions_map={"Service": "FeedApi"},
                                            period=Duration.hours(1), statistic="Maximum")},
               4_000_000, period=Duration.hours(1))
        _alarm("OncaAlarmFeedGrowth",
               "ADR 030 size watch: feed.json grew or shrank more than 30% in one publish. A jump "
               "risks the response cap; a drop usually means a source returned nothing.",
               "ABS(g)", {"g": cloudwatch.Metric(namespace="Onca", metric_name="FeedGrowthPct",
                                                 period=Duration.hours(1), statistic="Maximum")},
               30, period=Duration.hours(1))
        _alarm("OncaAlarmFinancialsPipeline",
               "ADR 030: the monthly financials pipeline (Basileia, balancete, CVM, FinBERT tone) "
               "failed or timed out.",
               "FILL(f,0) + FILL(t,0)",
               {"f": financials_pipeline.metric_failed(period=Duration.days(1), statistic="Sum"),
                "t": financials_pipeline.metric_timed_out(period=Duration.days(1), statistic="Sum")},
               1, period=Duration.days(1))
        _cert_arns = [onssa_certificate.certificate_arn] + ([_auth_cert] if _auth_cert else []) + [
            d["cert_arn"] for d in tenant_domains if d.get("cert_arn")]
        _certs = {f"c{i}": cloudwatch.Metric(namespace="AWS/CertificateManager", metric_name="DaysToExpiry",
                                            dimensions_map={"CertificateArn": arn},
                                            period=Duration.days(1), statistic="Minimum")
                  for i, arn in enumerate(_cert_arns[:10])}
        _alarm("OncaAlarmCertExpiry",
               "ADR 030: an onssa.org certificate expires within 30 days, so ACM's automatic renewal "
               "has stalled (usually a removed DNS validation CNAME in Cloudflare).",
               "MIN([" + ",".join(_certs) + "])", _certs, 30, period=Duration.days(1), below=True)
        _alarm("OncaAlarmSesBounce",
               "ADR 030: SES bounce rate above 5% (SES pauses sending at 10%: digests and alerts "
               "would stop).",
               "b", {"b": cloudwatch.Metric(namespace="AWS/SES", metric_name="Reputation.BounceRate",
                                            period=Duration.hours(1), statistic="Maximum")},
               0.05, period=Duration.hours(1))

        _app_ev = {k: cloudwatch.Metric(namespace="Onca/App", metric_name="AppEvents",
                                         dimensions_map={"Kind": kind}, period=Duration.hours(6), statistic="Sum")
                   for k, kind in (("st", "start"), ("fa", "fatal"), ("er", "error"))}
        _alarm("OncaAlarmAppHealth",
               "ADR 030 / #312: the store app is unhealthy: crash-free launches under 99% (with 10+ "
               "launches in 6 h) or 25+ page/API errors in 6 h. Logs Insights on the session Lambda: "
               "filter Kind, group by version/route.",
               "IF(FILL(st,0) >= 10 AND FILL(fa,0) / FILL(st,1) > 0.01, 1, IF(FILL(er,0) >= 25, 1, 0))",
               _app_ev, 1, period=Duration.hours(6))

        canary_fn = lambda_.Function(
            self, "OncaCanary",
            runtime=LAMBDA_RUNTIME,
            handler="src.dashboard.canary.lambda_handler",
            code=lambda_.Code.from_asset(str(LAMBDA_ASSET)),
            timeout=Duration.seconds(120),
            memory_size=512,
            environment={
                "PYTHONPATH": "/var/task",
                "ONCA_CANARY_FEED_FN": feed_api_fn.function_name,
                "ONCA_CANARY_PRETOKEN_FN": pretoken_fn.function_name if pretoken_fn else "",
                # the widest tenant (largest feed), the outside-reviewer tenant, the store reviewer (#313)
                "ONCA_CANARY_TENANTS": "owner-all-sectors,directory-reviewer,app-store-review",
                "ONCA_CANARY_ORIGIN": "https://onssa.org",
                "ONCA_CANARY_EXTRA_HOSTS": ",".join(d["domain"] for d in tenant_domains),
                "ONCA_STACK_NAME": self.stack_name,
                "ONCA_DIGESTS_BUCKET": digests_bucket.bucket_name,
            },
        )
        feed_api_fn.grant_invoke(canary_fn)
        if pretoken_fn:
            pretoken_fn.grant_invoke(canary_fn)
        digests_bucket.grant_put(canary_fn, "ops/canary/*")
        canary_fn.add_to_role_policy(iam.PolicyStatement(
            actions=["cloudformation:ListStackResources"], resources=[self.stack_id]))
        canary_fn.add_to_role_policy(iam.PolicyStatement(
            actions=["cloudwatch:PutMetricData"], resources=["*"],
            conditions={"StringEquals": {"cloudwatch:namespace": "Onca/Canary"}}))
        events.Rule(self, "OncaCanarySchedule", schedule=events.Schedule.rate(Duration.hours(4)),
                    ).add_target(targets.LambdaFunction(canary_fn, retry_attempts=0))
        # One alarm for both failure modes: a failed check, or no run at all in 6 h (every 6 h
        # window holds at least one 4-hourly run).
        _alarm("OncaAlarmCanary",
               "ADR 030: the authenticated canary failed a check (feed as a signed-in tenant, Google "
               "pre-token timing, public routes, session broker -> Cognito, stack resource budget), "
               "or did not run. Report: s3://<digests>/ops/canary/latest.json.",
               "IF(FILL(runs,0) < 1, 1, FILL(failed,0))",
               {"runs": cloudwatch.Metric(namespace="Onca/Canary", metric_name="CanaryRun",
                                          period=Duration.hours(6), statistic="Sum"),
                "failed": cloudwatch.Metric(namespace="Onca/Canary", metric_name="ChecksFailed",
                                            period=Duration.hours(6), statistic="Maximum")},
               1, period=Duration.hours(6), missing=cloudwatch.TreatMissingData.BREACHING)
        CfnOutput(self, "CanaryFunctionName", value=canary_fn.function_name)

        CfnOutput(
            self,
            "DashboardUrl",
            value=f"https://{distribution.distribution_domain_name}",
            description="Onca warroom dashboard (basic auth)",
        )
        # #291: every Lambda that calls Bedrock invokes through the tagged profiles. The
        # existing grants already cover the foundation models a profile resolves to; a profile
        # call ALSO needs InvokeModel on the profile ARN itself.
        profiles_json = self.to_json_string(self.model_profiles)
        for fn in (synth, regulatory_fn, reconcile_fn, seed_fn, tows_fn, porter_fn, pestle_fn,
                   ansoff_fn, bcg_fn, four_corners_fn, seven_s_fn, agent_fn, agent_api_fn,
                   gaps_fn, cpo_radar_fn):
            fn.add_environment("MODEL_PROFILES", profiles_json)
            fn.add_to_role_policy(iam.PolicyStatement(
                actions=["bedrock:InvokeModel", "bedrock:Converse"],
                resources=list(self.model_profiles.values()),
            ))

        CfnOutput(
            self,
            "EntitiesTableName",
            value=entities_table.table_name,
            description="Entities registry table (seed with src.synth.entity_registry)",
        )
        CfnOutput(
            self,
            "TrafficDashboardUrl",
            value=(
                f"https://console.aws.amazon.com/cloudwatch/home?region={self.region}"
                f"#dashboards:name={traffic.dashboard_name}"
            ),
            description="CloudWatch traffic monitor for the pilot dashboard",
        )


app = App()
main_stack = OncaPrototypeStack(app, "OncaPrototypeStack")
# AWS-native GitOps CI/CD (issue #6) — its own stack so the pipeline that deploys
# the app stack is not part of it. Deploy once: `cdk deploy OncaCicdStack`.
from cicd import OncaCicdStack  # noqa: E402  (local module, after app-stack def)

OncaCicdStack(app, "OncaCicdStack")
# ADR 027 (#127) — the Playwright/Bedrock navigation+visual QA pipeline, its own stack
# (own IAM role/failure domain, never coupled to the data pipeline or the app deploy).
from qa_pipeline import OncaQaPipelineStack  # noqa: E402  (local module, after app-stack def)

OncaQaPipelineStack(app, "OncaQaPipelineStack")
# O1 (#136) — cross-cloud AWS->GCP credential bridge for the GDELT macro-theme spike,
# its own stack for the same isolation reason as the QA pipeline above.
from gdelt_bridge import OncaGdeltBridgeStack  # noqa: E402  (local module, after app-stack def)

OncaGdeltBridgeStack(app, "OncaGdeltBridgeStack", entities_table=main_stack.entities_table)
# #379 — the operator onboarding Lambda (`onca-onboard`), its own stack: the main stack is at
# 485 of 500 resources. It takes the tenant-config table, the federated-map table and the user
# pool by NAME (cdk.json "onboard"), not as tokens from main_stack, so it adds nothing to
# OncaPrototypeStack and neither stack's deploy waits on the other — see infra/onboard_stack.py.
from onboard_stack import CONTEXT_KEY as ONBOARD_CONTEXT_KEY  # noqa: E402
from onboard_stack import OncaOnboardStack, onboard_names  # noqa: E402

_onboard_names = onboard_names(app.node.try_get_context(ONBOARD_CONTEXT_KEY))
if _onboard_names:
    OncaOnboardStack(app, "OncaOnboardStack", runtime=LAMBDA_RUNTIME, asset=LAMBDA_ASSET,
                     **_onboard_names)
else:
    print(f"WARNING: no '{ONBOARD_CONTEXT_KEY}' cdk context; OncaOnboardStack is not synthesized")
# #322 — the board brief orchestrator (ADR 031), its own stack for the same resource-limit
# reason; main-stack resources come in by NAME from the "board" cdk.json context.
from board_stack import CONTEXT_KEY as BOARD_CONTEXT_KEY  # noqa: E402
from board_stack import OncaBoardStack, board_names  # noqa: E402

_board_names = board_names(app.node.try_get_context(BOARD_CONTEXT_KEY))
if _board_names:
    OncaBoardStack(app, "OncaBoardStack", runtime=LAMBDA_RUNTIME, asset=LAMBDA_ASSET,
                   **_board_names)
else:
    print(f"WARNING: no '{BOARD_CONTEXT_KEY}' cdk context; OncaBoardStack is not synthesized")
# #397 M3 — monthly lender early-warning scoring, its own stack; the digests bucket and the
# alerts topic come in by NAME from the "early_warning" cdk.json context.
from early_warning_stack import CONTEXT_KEY as EW_CONTEXT_KEY  # noqa: E402
from early_warning_stack import OncaEarlyWarningStack, early_warning_names  # noqa: E402

_ew_names = early_warning_names(app.node.try_get_context(EW_CONTEXT_KEY))
if _ew_names:
    OncaEarlyWarningStack(app, "OncaEarlyWarningStack", runtime=LAMBDA_RUNTIME, asset=LAMBDA_ASSET,
                          **_ew_names)
else:
    print(f"WARNING: no '{EW_CONTEXT_KEY}' cdk context; OncaEarlyWarningStack is not synthesized")
# App-wide identification + Cost Explorer allocation tag across every resource in both
# stacks (the standalone "tr:project-name" tag OncaPrototypeStack used to carry alongside
# this one was retired 2026-09-14 — every fork now rolls up under this single "project" key).
Tags.of(app).add("project", os.environ.get("ONCA_PROJECT_TAG", "onssa"))
app.synth()
