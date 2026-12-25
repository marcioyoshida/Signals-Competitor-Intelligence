"""Weekly CSO brief PUSH delivery — the pilot-persona loop's habit-forming lever.

`executive.build_cso_weekly` (feed.executive.cso.weekly) already synthesizes the delta-framed
weekly brief and renders it in `/exec`. A dashboard you have to visit doesn't create a habit; a
brief that arrives does. This module formats that same data for three channels (Teams, Slack,
email/SES) and sends it — best-effort per channel, fail-closed when a channel's config is
absent, and NEVER fabricated content (every number/priority comes straight from
`feed.executive.cso.weekly`, nothing invented here).

Config: each channel reads from its env var, falling back to the shared
``/onca/api-key`` SSM parameter (JSON) — the same env→secret pattern as
`search_expansion.token()` / `gov_dados.token()`.
  Teams   ONCA_TEAMS_WEBHOOK_URL   — an Incoming Webhook / Power Automate "when a Teams webhook
                                     request is received" URL, created in the target Teams
                                     channel by its owner (this code cannot create one).
  Slack   ONCA_SLACK_WEBHOOK_URL   — a Slack Incoming Webhook URL (Slack app → Incoming Webhooks).
  Email   ONCA_ALERT_EMAIL_FROM / ONCA_ALERT_EMAIL_TO — both must be SES-verified identities
                                     (the account is in the SES sandbox as of 2026-09-08: sender
                                     AND recipient need verification, or a production-access
                                     request). Sent via SES `send_email` (boto3), region from
                                     AWS_REGION/us-east-1.

HONESTY NOTE / DECISION (2026-09-13, #111) on the Teams payload shape: Microsoft has been
retiring the classic Office 365 Connector (legacy `MessageCard` JSON) in favor of Workflows
(Power Automate) webhooks that expect an Adaptive Card wrapped in a `message` attachment. This
module targets that CURRENT shape, but no real Teams webhook has ever been available to test
against — unlike SES (verified live, #111) and the Tavily REST contract (verified live
elsewhere). Rather than leave this an open question indefinitely: **Teams is explicitly marked
UNSUPPORTED until a real webhook is supplied and a live send is confirmed against it.**
`send_teams`/`format_teams` stay in the codebase (fail-closed: no configured webhook URL = a
silent no-op, same as any other unconfigured channel) so wiring one up later is a config change,
not new code — but do not represent the Teams channel as working in any customer-facing
material. **Slack (Block Kit) is the supported chat fallback** — its contract is stable and
well-documented, and this module's `format_slack` follows it exactly, but it likewise has not
been verified against a real webhook and should be smoke-tested before being offered to a
design partner.
"""
from __future__ import annotations

import json
import os
from typing import Any, Callable

from src.synth import card_brief

_SECRET_ID = "/onca/api-key"  # SSM SecureString (#292); was Secrets Manager
_TOKEN_CACHE: dict[str, str | None] = {}


def _config(env_key: str) -> str | None:
    """env_key from os.environ, else the /onca/api-key parameter (JSON). Cached; None if absent."""
    if env_key in _TOKEN_CACHE:
        return _TOKEN_CACHE[env_key]
    val = os.environ.get(env_key)
    if not val:
        try:
            from src import secretvalue
            raw = secretvalue.read(_SECRET_ID)
            val = (json.loads(raw) or {}).get(env_key)
        except Exception as exc:  # pragma: no cover - secret unavailable locally
            print(f"Warning: {env_key} unavailable: {exc}")
            val = None
    _TOKEN_CACHE[env_key] = val
    return val


_METRIC_LABEL = {"moves": "Movimentos", "entrants": "Entrantes",
                 "regulatory": "Regulatório", "alerts": "Alertas"}


def _metric_line(m: dict[str, Any]) -> str:
    parts = []
    for key, label in _METRIC_LABEL.items():
        d = (m.get(key) or {})
        now, delta = d.get("now", 0), d.get("delta", 0)
        arrow = "▲" if delta > 0 else ("▼" if delta < 0 else "■")
        parts.append(f"{label}: {now} ({arrow}{abs(delta)})" if delta else f"{label}: {now}")
    return " · ".join(parts)


def _priority_lines(top: list[dict[str, Any]]) -> list[str]:
    out: list[str] = []
    for p in top[:3]:
        dec = p.get("decision") or {}
        if p.get("brief"):
            out.append(f"[{p.get('so_what') or '—'}] {p.get('entity_label') or '—'} — {card_brief.as_text(p['brief'])}")
            continue
        out.append(f"[{p.get('so_what') or '—'}] {p.get('entity_label') or '—'} — "
                    f"{dec.get('text') or (p.get('title') or '')[:100]}")
    return out


def _title(w: dict[str, Any]) -> str:
    return str(w.get("title") or "Briefing semanal · Estratégia")


def _lines(w: dict[str, Any]) -> list[str]:
    """A digest may carry ready-made ``lines`` (the CPO radar digest); otherwise the CSO
    brief's top-3 priorities."""
    if "lines" in w:
        return [str(x) for x in (w.get("lines") or [])]
    return _priority_lines(w.get("top_priorities") or [])


def _lines_heading(w: dict[str, Any]) -> str:
    return str(w.get("lines_heading") or "Top prioridades")


def _sections(w: dict[str, Any]) -> list[tuple[str, list[str]]]:
    """Extra (heading, lines) blocks rendered after the main lines — e.g. #177 sector events."""
    return [(str(h), [str(x) for x in (ls or [])]) for h, ls in (w.get("sections") or []) if ls]


_SEV_PT = {"critical": "crítico", "high": "alto", "medium": "médio", "low": "baixo"}


def sector_event_lines(feed: dict[str, Any], *, as_of: str | None = None, days: int = 7,
                       sector: str = "__all__") -> list[str]:
    """#177: one line per industry-level regulatory event with evidence in the last ``days`` —
    restated from ``feed.sector_events`` (title + its first source), never embellished."""
    import datetime as _dt

    try:
        end = _dt.date.fromisoformat(str(as_of)[:10]) if as_of else _dt.date.today()
    except ValueError:
        end = _dt.date.today()
    start = (end - _dt.timedelta(days=days)).isoformat()
    labels = {o.get("slug"): o.get("display_name") or o.get("slug")
              for o in (feed.get("industry_options") or [])}
    rank = {"critical": 0, "high": 1, "medium": 2, "low": 3}
    evs = [e for e in (feed.get("sector_events") or [])
           if (e.get("last_evidence") or e.get("date") or "") >= start
           and (sector == "__all__" or e.get("industry") == sector)]
    out = []
    for e in sorted(evs, key=lambda e: (rank.get(e.get("severity") or "", 9), str(e.get("date") or ""))):
        src = (e.get("sources") or [{}])[0]
        where = src.get("organ") or src.get("publisher") or src.get("source") or ""
        extra = f" (+{len(e.get('sources') or []) - 1} fonte(s))" if len(e.get("sources") or []) > 1 else ""
        out.append(f"[{_SEV_PT.get(e.get('severity'), e.get('severity') or '—')}] "
                   f"{labels.get(e.get('industry')) or e.get('industry')} — {e.get('change_label') or 'mudança regulatória'}: "
                   f"{str(e.get('title') or '')[:140]} · {where}, {e.get('date')}{extra}")
    return out[:6]


def with_sector_events(w: dict[str, Any], feed: dict[str, Any], *, sector: str = "__all__",
                       as_of: str | None = None) -> dict[str, Any]:
    """The weekly brief plus a "Eventos setoriais" block (#177) when the week had any."""
    lines = sector_event_lines(feed, as_of=as_of, sector=sector)
    if not lines:
        return w
    return {**w, "sections": list(w.get("sections") or []) + [("Eventos setoriais", lines)]}


def weekly_scope(feed: dict[str, Any], sector: str = "__all__") -> dict[str, Any] | None:
    """Pull the CSO weekly scope from an already-built feed. None if absent (e.g. build failed)."""
    wk = (((feed.get("executive") or {}).get("cso") or {}).get("weekly") or {}).get("by_industry") or {}
    return wk.get(sector) or wk.get("__all__")


# --- Teams (Adaptive Card via Workflows webhook) --------------------------------------
def format_teams(w: dict[str, Any], *, dashboard_url: str | None = None) -> dict[str, Any]:
    facts = [{"title": label, "value": str((w.get("metrics") or {}).get(key, {}).get("now", "—"))}
             for key, label in _METRIC_LABEL.items()]
    items: list[dict[str, Any]] = [
        {"type": "TextBlock", "text": _title(w), "weight": "Bolder", "size": "Medium"},
        {"type": "TextBlock", "text": w.get("headline") or "", "wrap": True},
    ]
    if "lines" not in w:
        items.append({"type": "FactSet", "facts": facts})
    lines = _lines(w)
    if lines:
        items.append({"type": "TextBlock", "text": _lines_heading(w), "weight": "Bolder", "spacing": "Medium"})
        items.append({"type": "TextBlock", "text": "\n".join(f"• {l}" for l in lines), "wrap": True})
    for heading, extra in _sections(w):
        items.append({"type": "TextBlock", "text": heading, "weight": "Bolder", "spacing": "Medium"})
        items.append({"type": "TextBlock", "text": "\n".join(f"• {l}" for l in extra), "wrap": True})
    card: dict[str, Any] = {
        "type": "AdaptiveCard", "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
        "version": "1.4", "body": items,
    }
    if dashboard_url:
        card["actions"] = [{"type": "Action.OpenUrl", "title": "Abrir painel", "url": dashboard_url}]
    return {"type": "message", "attachments": [
        {"contentType": "application/vnd.microsoft.card.adaptive", "content": card}]}


# --- Slack (Block Kit) -----------------------------------------------------------------
def format_slack(w: dict[str, Any], *, dashboard_url: str | None = None) -> dict[str, Any]:
    blocks: list[dict[str, Any]] = [
        {"type": "header", "text": {"type": "plain_text", "text": _title(w)}},
        {"type": "section", "text": {"type": "mrkdwn", "text": w.get("headline") or ""}},
    ]
    if "lines" not in w:
        blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": _metric_line(w.get("metrics") or {})}]})
    lines = _lines(w)
    if lines:
        blocks.append({"type": "divider"})
        blocks.append({"type": "section", "text": {"type": "mrkdwn",
                       "text": f"*{_lines_heading(w)}*\n" + "\n".join(f"• {l}" for l in lines)}})
    for heading, extra in _sections(w):
        blocks.append({"type": "section", "text": {"type": "mrkdwn",
                       "text": f"*{heading}*\n" + "\n".join(f"• {l}" for l in extra)}})
    if dashboard_url:
        blocks.append({"type": "actions", "elements": [{"type": "button",
                       "text": {"type": "plain_text", "text": "Abrir painel"}, "url": dashboard_url}]})
    return {"blocks": blocks}


# --- Email (plain + a lightly-styled HTML body) -----------------------------------------
def format_email(w: dict[str, Any], *, dashboard_url: str | None = None) -> tuple[str, str, str]:
    """Returns (subject, text_body, html_body)."""
    subject = f"{_title(w)} — Onça"
    lines = _lines(w)
    metric = "" if "lines" in w else _metric_line(w.get("metrics") or {})
    text = (w.get("headline") or "") + ("\n\n" + metric if metric else "")
    if lines:
        text += f"\n\n{_lines_heading(w)}:\n" + "\n".join(f"- {l}" for l in lines)
    for heading, extra in _sections(w):
        text += f"\n\n{heading}:\n" + "\n".join(f"- {l}" for l in extra)
    if dashboard_url:
        text += f"\n\nAbrir painel: {dashboard_url}"
    html_lines = "".join(f"<li>{_esc(l)}</li>" for l in lines)
    html_sections = "".join(f"<h3>{_esc(h)}</h3><ul>" + "".join(f"<li>{_esc(l)}</li>" for l in extra) + "</ul>"
                            for h, extra in _sections(w))
    html = (f"<h2>{_esc(_title(w))}</h2><p>{_esc(w.get('headline') or '')}</p>"
            + (f"<p style='color:#666'>{_esc(metric)}</p>" if metric else "")
            + (f"<h3>{_esc(_lines_heading(w))}</h3><ul>{html_lines}</ul>" if lines else "")
            + html_sections
            + (f"<p><a href='{_esc(dashboard_url)}'>Abrir painel</a></p>" if dashboard_url else ""))
    return subject, text, html


def format_sector_email(parts: list[tuple[str, dict[str, Any]]], *, unsub_url: str,
                        manage_url: str) -> tuple[str, str, str]:
    """Per-user sector digest: ONE email, one section per opted sector — ``parts`` is
    [(sector label, weekly scope)]. Carries a visible unsubscribe link + a manage link (the
    List-Unsubscribe headers are added by the MIME builder). Returns (subject, text, html)."""
    labels = [label for label, _ in parts]
    subject = "Resumo semanal Onça — " + ", ".join(labels)
    text, html = "", ""
    for label, w in parts:
        lines, metric = _lines(w), ("" if "lines" in w else _metric_line(w.get("metrics") or {}))
        text += f"== {label} ==\n{w.get('headline') or ''}" + (f"\n{metric}" if metric else "")
        if lines:
            text += f"\n\n{_lines_heading(w)}:\n" + "\n".join(f"- {l}" for l in lines)
        for heading, extra in _sections(w):
            text += f"\n\n{heading}:\n" + "\n".join(f"- {l}" for l in extra)
        text += "\n\n"
        html += (f"<h2>{_esc(label)}</h2><p>{_esc(w.get('headline') or '')}</p>"
                 + (f"<p style='color:#666'>{_esc(metric)}</p>" if metric else "")
                 + (f"<h3>{_esc(_lines_heading(w))}</h3><ul>"
                    + "".join(f"<li>{_esc(l)}</li>" for l in lines) + "</ul>" if lines else "")
                 + "".join(f"<h3>{_esc(h)}</h3><ul>" + "".join(f"<li>{_esc(l)}</li>" for l in extra)
                           + "</ul>" for h, extra in _sections(w)))
    foot = ("Você recebe este resumo porque ativou o resumo semanal por setor no painel Onça.")
    text += f"{foot}\nGerenciar preferências: {manage_url}\nCancelar inscrição: {unsub_url}\n"
    html += (f"<hr><p style='color:#666;font-size:13px'>{_esc(foot)}<br>"
             f"<a href='{_esc(manage_url)}'>Gerenciar preferências</a> · "
             f"<a href='{_esc(unsub_url)}'>Cancelar inscrição</a></p>")
    return subject, text, html


def _esc(s: str) -> str:
    return (str(s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


# --- senders (best-effort; each returns True/False/None — None means "not configured") ------
Poster = Callable[[str, dict[str, Any]], Any]


def _default_post(url: str, payload: dict[str, Any]) -> Any:
    import requests
    resp = requests.post(url, json=payload, timeout=15)
    resp.raise_for_status()
    return resp


def send_teams(w: dict[str, Any], *, webhook_url: str | None = None,
              dashboard_url: str | None = None, poster: Poster | None = None) -> bool | None:
    url = webhook_url or _config("ONCA_TEAMS_WEBHOOK_URL")
    if not url:
        return None
    try:
        (poster or _default_post)(url, format_teams(w, dashboard_url=dashboard_url))
        return True
    except Exception as exc:  # pragma: no cover - network best-effort
        print(f"Warning: Teams digest send failed: {exc}")
        return False


def send_slack(w: dict[str, Any], *, webhook_url: str | None = None,
              dashboard_url: str | None = None, poster: Poster | None = None) -> bool | None:
    url = webhook_url or _config("ONCA_SLACK_WEBHOOK_URL")
    if not url:
        return None
    try:
        (poster or _default_post)(url, format_slack(w, dashboard_url=dashboard_url))
        return True
    except Exception as exc:  # pragma: no cover - network best-effort
        print(f"Warning: Slack digest send failed: {exc}")
        return False


EmailSender = Callable[[str, str, str, str, str], Any]


def _default_send_email(sender: str, to: str, subject: str, text: str, html: str) -> Any:
    import boto3
    client = boto3.client("ses", region_name=os.environ.get("AWS_REGION", "us-east-1"))
    return client.send_email(
        Source=sender, Destination={"ToAddresses": [to]},
        Message={"Subject": {"Data": subject, "Charset": "UTF-8"},
                 "Body": {"Text": {"Data": text, "Charset": "UTF-8"},
                          "Html": {"Data": html, "Charset": "UTF-8"}}})


def send_email(w: dict[str, Any], *, sender: str | None = None, to: str | None = None,
              dashboard_url: str | None = None, sender_fn: EmailSender | None = None) -> bool | None:
    sender = sender or _config("ONCA_ALERT_EMAIL_FROM")
    to = to or _config("ONCA_ALERT_EMAIL_TO")
    if not sender or not to:
        return None
    subject, text, html = format_email(w, dashboard_url=dashboard_url)
    try:
        (sender_fn or _default_send_email)(sender, to, subject, text, html)
        return True
    except Exception as exc:  # pragma: no cover - network/SES best-effort
        print(f"Warning: email digest send failed: {exc}")
        return False


def send_weekly_digest(feed: dict[str, Any], *, sector: str = "__all__",
                       dashboard_url: str | None = None,
                       teams_poster: Poster | None = None, slack_poster: Poster | None = None,
                       email_sender: EmailSender | None = None) -> dict[str, bool | None]:
    """Send the weekly CSO brief to every CONFIGURED channel. Each channel is independent —
    one failing/missing never blocks another. Returns {channel: True|False|None} (None =
    not configured). Fabricates nothing: if `feed.executive.cso.weekly` is absent, sends nothing."""
    w = weekly_scope(feed, sector)
    if not w or not w.get("headline"):
        return {"teams": None, "slack": None, "email": None}
    w = with_sector_events(w, feed, sector=sector)
    return {
        "teams": send_teams(w, dashboard_url=dashboard_url, poster=teams_poster),
        "slack": send_slack(w, dashboard_url=dashboard_url, poster=slack_poster),
        "email": send_email(w, dashboard_url=dashboard_url, sender_fn=email_sender),
    }


SENT_KEY = "weekly_digest/last_sent.json"
#: #159 — the CPO radar digest keeps its OWN marker, so a CSO retry never re-sends it and a
#: failed CPO send is retried by the day's later runs independently of the CSO brief.
CPO_SENT_KEY = "weekly_digest/cpo_last_sent.json"


def _s3_client(s3: Any | None = None) -> Any:
    if s3 is not None:
        return s3
    import boto3

    return boto3.client("s3")


def already_sent(bucket: str, day: str, *, s3: Any | None = None, key: str = SENT_KEY) -> bool:
    """Has the brief for `day` (ISO date) already gone out?

    The weekday gate alone is NOT enough: `OncaPipeline` runs three times a day
    (09:45 / 15:30 / 20:30 UTC) and every run rebuilds the feed, so a Monday-only
    gate sends the same brief THREE times — to every recipient, every week. Sends
    are therefore recorded by date, and the second and third runs of the day no-op.

    Absent/unreadable marker ⇒ False (send). Failing open is correct here: a
    duplicate brief is an annoyance, a silently-skipped one is a missed delivery
    the recipient has no way to notice.
    """
    try:
        body = _s3_client(s3).get_object(Bucket=bucket, Key=key)["Body"].read()
        return str(json.loads(body).get("date") or "") == day
    except Exception:
        return False


def mark_sent(bucket: str, day: str, report: dict[str, Any] | None = None,
              *, s3: Any | None = None, key: str = SENT_KEY) -> None:
    """Record that `day`'s brief was delivered. Only call when a channel actually
    returned True — if every channel was unconfigured (None) or errored (False),
    leaving the marker alone lets the SAME DAY's later pipeline runs retry, instead
    of burning the week's only send on a broken config."""
    payload = {"date": day, "report": dict(report or {})}
    try:
        _s3_client(s3).put_object(
            Bucket=bucket, Key=key,
            Body=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            ContentType="application/json")
    except Exception as exc:  # pragma: no cover - best-effort
        print(f"Warning: could not record weekly digest send: {exc}")


def should_send(as_of: str, *, weekday: int = 0, bucket: str | None = None,
                s3: Any | None = None, key: str = SENT_KEY) -> bool:
    """Is the brief due for `as_of` (ISO date)? Two conditions, both required:
    it is the configured weekday, AND it has not already gone out today."""
    import datetime as _dt

    try:
        day = _dt.date.fromisoformat(str(as_of)[:10])
    except Exception:
        return False
    if day.weekday() != weekday:
        return False
    if bucket and already_sent(bucket, day.isoformat(), s3=s3, key=key):
        return False
    return True


def delivered(report: dict[str, Any] | None) -> bool:
    """Did any channel actually deliver? Governs whether the day is marked done —
    an all-None (unconfigured) or all-False (errored) report must leave the day
    open so a later run the same day can retry."""
    return any(v is True for v in (report or {}).values())


def send_alert(headline: str, *, title: str | None = None, dashboard_url: str | None = None,
              teams_poster: Poster | None = None, slack_poster: Poster | None = None,
              email_sender: EmailSender | None = None) -> dict[str, bool | None]:
    """Push a one-line OPERATIONAL alert (pipeline failure, stale feed) to the same three
    channels as the weekly digest. Deliberately reuses `format_teams`/`format_slack`/
    `format_email` with a bare `{"headline": ...}` — those already render gracefully with
    empty metrics/priorities, so this needed no new formatting code, just a new caller."""
    # An alert has its own title (never the weekly briefing's "Briefing semanal · Estratégia") and
    # an empty ``lines`` list, which also drops the digest's metric line ("Movimentos: 0 · …").
    w = {"title": title or "Alerta operacional", "headline": headline, "lines": []}
    return {
        "teams": send_teams(w, dashboard_url=dashboard_url, poster=teams_poster),
        "slack": send_slack(w, dashboard_url=dashboard_url, poster=slack_poster),
        "email": send_email(w, dashboard_url=dashboard_url, sender_fn=email_sender),
    }


def send_cpo_digest(feed: dict[str, Any], *, dashboard_url: str | None = None,
                    teams_poster: Poster | None = None, slack_poster: Poster | None = None,
                    email_sender: EmailSender | None = None,
                    as_of: str | None = None) -> dict[str, bool | None]:
    """#159 weekly CPO Product Radar digest — the last 7 days of ``feed.product_radar`` events,
    rendered by ``cpo_radar.render_weekly_digest`` and sent on the SAME configured channels as
    the CSO brief. Sends nothing when the radar is absent (no store yet ≠ "quiet week")."""
    radar = feed.get("product_radar") or {}
    if not radar:
        return {"teams": None, "slack": None, "email": None}
    from src.ingest import cpo_radar

    d = cpo_radar.render_weekly_digest(radar, as_of=as_of)
    w = {"title": d["title"], "headline": d["headline"], "lines": d["lines"],
         "lines_heading": "Eventos da semana"}
    return {
        "teams": send_teams(w, dashboard_url=dashboard_url, poster=teams_poster),
        "slack": send_slack(w, dashboard_url=dashboard_url, poster=slack_poster),
        "email": send_email(w, dashboard_url=dashboard_url, sender_fn=email_sender),
    }
