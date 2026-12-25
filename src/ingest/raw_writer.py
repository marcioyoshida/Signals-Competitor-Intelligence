"""Write diffed regulatory/competitor documents to the raw corpus bucket.

Feeds the Bedrock Knowledge Base's S3 data source: one text object per
document plus a `.metadata.json` sidecar (Bedrock's documented convention —
same key + `.metadata.json`, same folder) carrying the fields needed for
citations (source, url, date, doc_type). Market share is aggregate numeric
data, not a citable document, so it's never written here.
"""
from __future__ import annotations

import json
from typing import Any

import boto3


def _document_text(doc: dict[str, Any]) -> str:
    if doc.get("kind") == "tenant_private":
        # ADR 005 §3 private-S3 lens (src/ingest/tenant_s3.py) — the document's
        # own text, already extracted; nothing to reshape.
        return doc.get("text") or ""
    if doc.get("kind") == "regulatory" and doc.get("source") in ("DOU", "CVM", "CGIBS"):
        # #173/#174: DOU acts carry title/organ/section and (for sector-wide normative acts)
        # the FULL act text — the old number/subject template wrote "Despacho N° None" + the
        # title, so the KB could never quote an act's content. #194: CVM legislação/notícias
        # (cvm_normas.py) records carry the same shape (title/organ/doc_type/date + full text),
        # so they get the same quotable treatment instead of the BCB-style stub below.
        head = [doc.get("title") or doc.get("subject") or "", doc.get("organ") or "",
                " · ".join(x for x in (doc.get("doc_type"), doc.get("section"), doc.get("date"))
                           if x)]
        if doc.get("industries"):
            head.append("Setores: " + ", ".join(doc["industries"]))
        body = (doc.get("text") or "").strip()
        return "\n".join(h for h in head if h) + (f"\n\n{body}" if body else "")
    if doc.get("kind") == "regulatory":
        return f"{doc.get('doc_type')} N° {doc.get('number')}\n\n{doc.get('subject') or ''}"
    if doc.get("kind") == "competitor":
        # CVM fund filing
        if doc.get("fund_name") or doc.get("admin"):
            lines = [doc.get("fund_name") or "", f"Administrator: {doc.get('admin') or ''}"]
            if doc.get("manager"):
                lines.append(f"Manager: {doc['manager']}")
            if doc.get("fund_class"):
                lines.append(f"Class: {doc['fund_class']}")
            return "\n".join(line for line in lines if line)
        # CVM ofertas de distribuição
        if doc.get("source") == "CVM-Ofertas" or doc.get("security") or doc.get("issuer"):
            if doc.get("security") or doc.get("issuer"):
                lines = [
                    doc.get("security") or "Securities offering",
                    f"Issuer: {doc.get('issuer') or ''}",
                    f"Lead: {doc.get('leader') or ''}",
                    f"Type: {doc.get('offer_type') or ''}",
                    f"Date: {doc.get('event_date') or doc.get('registered') or ''}",
                ]
                if doc.get("amount") is not None:
                    lines.append(f"Amount: {doc['amount']}")
                if doc.get("status"):
                    lines.append(f"Status: {doc['status']}")
                if doc.get("rito"):
                    lines.append(f"Rito: {doc['rito']}")
                return "\n".join(line for line in lines if line and not line.endswith(": "))
        # SEC EDGAR filing — prefer primary-document text when present
        if doc.get("source") == "SEC-EDGAR" or (
            doc.get("ticker") and doc.get("form")
        ):
            if doc.get("form") or doc.get("ticker"):
                header = [
                    f"{doc.get('ticker') or ''} {doc.get('form') or ''}".strip(),
                    doc.get("company") or "",
                    f"Filed: {doc.get('filed') or ''}",
                    f"Accession: {doc.get('accession') or ''}",
                ]
                if doc.get("subject"):
                    header.append(f"Subject: {doc['subject']}")
                if doc.get("url"):
                    header.append(doc["url"])
                head = "\n".join(line for line in header if line)
                body = (doc.get("text") or "").strip()
                if body:
                    return f"{head}\n\n{body}"
                # Fallback when body fetch failed — still leave a citable stub.
                if doc.get("content_error"):
                    return f"{head}\n\n[content unavailable: {doc['content_error']}]"
                return head
        # BCB autorizações / new-entrant entity
        if doc.get("name") or doc.get("cnpj"):
            lines = [
                doc.get("name") or "Unknown entity",
                f"CNPJ: {doc.get('cnpj') or ''}",
                f"Entity type: {doc.get('entity_type') or ''}",
            ]
            if doc.get("legal_nature"):
                lines.append(f"Legal nature: {doc['legal_nature']}")
            if doc.get("situation"):
                lines.append(f"Situation: {doc['situation']}")
            return "\n".join(lines)
        return json.dumps(
            {k: v for k, v in doc.items() if k != "raw"}, ensure_ascii=False
        )
    return json.dumps(doc, ensure_ascii=False)


def _metadata_attributes(doc: dict[str, Any]) -> dict[str, str]:
    attrs = {
        "source": doc.get("source"),
        "kind": doc.get("kind"),
        "doc_type": doc.get("doc_type")
        or doc.get("fund_class")
        or doc.get("entity_type")
        or doc.get("security")
        or doc.get("form"),
        "date": doc.get("date")
        or doc.get("registered")
        or doc.get("event_date")
        or doc.get("filed"),
        "url": doc.get("url"),
        "cnpj": doc.get("cnpj") or doc.get("issuer_cnpj"),
        "industries": ",".join(doc.get("industries") or []) or None,
        "name": doc.get("name")
        or doc.get("fund_name")
        or doc.get("admin")
        or doc.get("issuer")
        or doc.get("leader")
        or doc.get("company")
        or doc.get("ticker")
        or doc.get("title"),
    }
    return {k: v for k, v in attrs.items() if v}


def write_raw_documents(bucket: str, docs: list[dict[str, Any]]) -> list[str]:
    """Write each doc as a text object + Bedrock KB metadata sidecar.

    docs are expected to already be diffed (only genuinely new items) —
    this function doesn't re-filter. Returns the S3 keys written.
    """
    s3 = boto3.client("s3")
    written: list[str] = []
    for doc in docs:
        source = doc.get("source", "unknown")
        key = f"{source}/{doc['id']}.txt"
        s3.put_object(Bucket=bucket, Key=key, Body=_document_text(doc).encode("utf-8"))
        s3.put_object(
            Bucket=bucket,
            Key=f"{key}.metadata.json",
            Body=json.dumps({"metadataAttributes": _metadata_attributes(doc)}, ensure_ascii=False).encode("utf-8"),
        )
        written.append(key)
    return written
