"""Foundry Agent 認証ブリッジ API (FastAPI)。

ブラウザ拡張機能からの業務画面支援リクエストを受け取り、以下のいずれかの資格情報で
Microsoft Foundry Agent Service (Responses API) を呼び出します:
- Azure App Service (Easy Auth + OBO): サインイン中ユーザーの委任トークン (Work IQ + File Search)
- Azure App Service (Managed Identity): システム割り当てマネージド ID (File Search)
- ローカル開発環境: Azure CLI / DefaultAzureCredential
"""

from __future__ import annotations

import base64
import datetime as dt
import json
import logging
import os
import re
import secrets
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from azure.ai.projects import AIProjectClient
from azure.identity import (
    AzureCliCredential,
    ChainedTokenCredential,
    DefaultAzureCredential,
    ManagedIdentityCredential,
    OnBehalfOfCredential,
)
from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

logger = logging.getLogger("foundry_bridge")
logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")


def _require_env(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(f"{name} が未設定です。agent-backend/.env.example を参照してください。")
    return value


PROJECT_ENDPOINT = _require_env("PROJECT_ENDPOINT")
AZURE_TENANT_ID = os.getenv("AZURE_TENANT_ID", "").strip() or None
ENTRA_CLIENT_ID = os.getenv("ENTRA_CLIENT_ID", "").strip() or None
MODEL_DEPLOYMENT_NAME = os.getenv("MODEL_DEPLOYMENT_NAME", "").strip() or "gpt-5.4-mini"
BRIDGE_PORT = int(os.getenv("BRIDGE_PORT", os.getenv("PORT", "8765")))
IS_MANAGED_IDENTITY_ENV = bool(os.getenv("IDENTITY_ENDPOINT") or os.getenv("MSI_ENDPOINT"))

WEEKDAYS_JA = ("月", "火", "水", "木", "金", "土", "日")
ALLOWED_WORKIQ_TOOLS = {"retrieve", "fetch", "ask"}
M365_TRIGGER_KEYWORDS = (
    "予定",
    "カレンダー",
    "スケジュール",
    "メール",
    "teams",
    "チャット",
    "打合せ",
    "打ち合わせ",
    "会議",
    "案内",
    "sharepoint",
    "onedrive",
)
TRUSTED_OUTLOOK_HOSTS = {
    "outlook.office.com",
    "outlook.office365.com",
    "outlook.live.com",
    "outlook.cloud.microsoft",
}
TRUSTED_TEAMS_HOSTS = {
    "teams.microsoft.com",
    "teams.live.com",
    "teams.cloud.microsoft",
}
TRUSTED_M365_EXACT_HOSTS = (
    TRUSTED_OUTLOOK_HOSTS
    | TRUSTED_TEAMS_HOSTS
    | {
        "onedrive.live.com",
        "www.office.com",
        "m365.cloud.microsoft",
    }
)
_agent_cache: dict[str, dict[str, Any]] = {}


def get_credential() -> Any:
    if IS_MANAGED_IDENTITY_ENV:
        client_id = os.getenv("AZURE_CLIENT_ID", "").strip() or None
        return ManagedIdentityCredential(client_id=client_id) if client_id else ManagedIdentityCredential()

    cli_cred = AzureCliCredential(tenant_id=AZURE_TENANT_ID) if AZURE_TENANT_ID else AzureCliCredential()
    default_cred = (
        DefaultAzureCredential(interactive_browser_tenant_id=AZURE_TENANT_ID)
        if AZURE_TENANT_ID
        else DefaultAzureCredential()
    )
    return ChainedTokenCredential(cli_cred, default_cred)


credential = get_credential()
project_client = AIProjectClient(endpoint=PROJECT_ENDPOINT, credential=credential)
openai_client = project_client.get_openai_client()

app = FastAPI(
    title="Foundry Form Copilot Bridge API",
    version="1.0.0",
    docs_url=None,
    redoc_url=None,
)

raw_origins = [o.strip() for o in os.getenv("ALLOWED_ORIGINS", "").split(",") if o.strip()]
if raw_origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=raw_origins,
        allow_credentials=False,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "X-Demo-Key"],
    )
else:
    app.add_middleware(
        CORSMiddleware,
        allow_origin_regex=r"^(chrome-extension://[a-p]{32}|https?://(localhost|127\.0\.0\.1)(:\d+)?)$",
        allow_credentials=False,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "X-Demo-Key"],
    )


@app.middleware("http")
async def add_security_headers(request: Request, call_next: Any) -> Response:
    response: Response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    if request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    return response


MAX_ATTACHMENTS = 5
MAX_SINGLE_ATTACHMENT_BYTES = 8 * 1024 * 1024
MAX_TOTAL_ATTACHMENT_BYTES = 15 * 1024 * 1024
MAX_TEXT_ATTACHMENT_CHARS = 30_000

IMAGE_MIME_BY_EXT = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}
SUPPORTED_IMAGE_MIMES = set(IMAGE_MIME_BY_EXT.values())
TEXT_EXTENSIONS = {
    ".txt",
    ".csv",
    ".tsv",
    ".md",
    ".markdown",
    ".json",
    ".html",
    ".htm",
    ".xml",
    ".eml",
    ".yaml",
    ".yml",
}
SUPPORTED_TEXT_MIMES = {
    "application/json",
    "application/xml",
    "application/csv",
    "application/x-yaml",
    "message/rfc822",
}


class FieldOption(BaseModel):
    value: str = Field(max_length=256)
    text: str = Field(default="", max_length=256)


class FormFieldItem(BaseModel):
    fieldKey: str = Field(min_length=1, max_length=128)
    label: str = Field(default="", max_length=256)
    type: str = Field(default="text", max_length=32)
    currentValue: str | int | float | bool | None = None
    required: bool = False
    placeholder: str = Field(default="", max_length=256)
    options: list[FieldOption] = Field(default_factory=list, max_length=200)


class AttachmentItem(BaseModel):
    filename: str = Field(min_length=1, max_length=255)
    contentType: str = Field(default="application/octet-stream", max_length=128)
    dataBase64: str = Field(min_length=1, max_length=12_000_000)


class AutoFillRequest(BaseModel):
    agentName: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")
    userMessage: str = Field(default="", max_length=2000)
    conversationId: str | None = Field(default=None, max_length=256)
    previousResponseId: str | None = Field(default=None, max_length=256)
    currentDate: dict[str, str] | None = None
    pageContext: dict[str, str] | None = None
    formFields: list[FormFieldItem] = Field(default_factory=list, max_length=100)
    attachments: list[AttachmentItem] = Field(default_factory=list, max_length=MAX_ATTACHMENTS)


def _sanitize_filename(raw_name: str) -> str:
    base = Path(raw_name.replace("\\", "/")).name
    cleaned = re.sub(r"[\x00-\x1f\x7f]+", "_", base).strip()
    return (cleaned or "attachment")[:120]


def _decode_text_bytes(raw_bytes: bytes) -> str:
    for encoding in ("utf-8-sig", "cp932"):
        try:
            return raw_bytes.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw_bytes.decode("utf-8", errors="replace")


def prepare_attachments(
    attachments: list[AttachmentItem],
) -> tuple[list[dict[str, Any]], list[dict[str, str]], list[str]]:
    multimodal_parts: list[dict[str, Any]] = []
    text_attachments: list[dict[str, str]] = []
    attached_names: list[str] = []
    total_bytes = 0

    for att in attachments:
        safe_name = _sanitize_filename(att.filename)
        ext = Path(safe_name).suffix.lower()
        mime = (att.contentType or "").split(";")[0].strip().lower()

        b64_body = att.dataBase64.strip()
        if b64_body.startswith("data:") and "," in b64_body:
            b64_body = b64_body.split(",", 1)[1].strip()

        try:
            raw_bytes = base64.b64decode(re.sub(r"\s+", "", b64_body), validate=True)
        except Exception:
            raise HTTPException(
                status_code=400,
                detail=f"添付ファイルの Base64 デコードに失敗しました ({safe_name})。",
            ) from None

        if not raw_bytes:
            raise HTTPException(status_code=400, detail=f"添付ファイルが空です ({safe_name})。")
        if len(raw_bytes) > MAX_SINGLE_ATTACHMENT_BYTES:
            raise HTTPException(
                status_code=400,
                detail=f"添付ファイル ({safe_name}) が上限サイズ (8MB) を超えています。",
            )
        total_bytes += len(raw_bytes)
        if total_bytes > MAX_TOTAL_ATTACHMENT_BYTES:
            raise HTTPException(
                status_code=400,
                detail="添付ファイルの合計サイズが上限 (15MB) を超えています。",
            )

        canonical_b64 = base64.b64encode(raw_bytes).decode("ascii")

        if mime == "application/pdf" or ext == ".pdf":
            if not raw_bytes.startswith(b"%PDF-"):
                raise HTTPException(
                    status_code=400,
                    detail=f"PDF ファイルの形式が正しくありません ({safe_name})。",
                )
            pdf_name = safe_name if safe_name.lower().endswith(".pdf") else f"{safe_name}.pdf"
            multimodal_parts.append(
                {
                    "type": "input_file",
                    "filename": pdf_name,
                    "file_data": f"data:application/pdf;base64,{canonical_b64}",
                }
            )
            attached_names.append(safe_name)
            continue

        if mime in SUPPORTED_IMAGE_MIMES or ext in IMAGE_MIME_BY_EXT:
            resolved_mime = mime if mime in SUPPORTED_IMAGE_MIMES else IMAGE_MIME_BY_EXT[ext]
            multimodal_parts.append(
                {
                    "type": "input_image",
                    "image_url": f"data:{resolved_mime};base64,{canonical_b64}",
                    "detail": "auto",
                }
            )
            attached_names.append(safe_name)
            continue

        if mime.startswith("text/") or mime in SUPPORTED_TEXT_MIMES or ext in TEXT_EXTENSIONS:
            decoded_text = _decode_text_bytes(raw_bytes)
            if len(decoded_text) > MAX_TEXT_ATTACHMENT_CHARS:
                decoded_text = decoded_text[:MAX_TEXT_ATTACHMENT_CHARS] + "\n...(省略)..."
            text_attachments.append({"filename": safe_name, "content": decoded_text})
            attached_names.append(safe_name)
            continue

        raise HTTPException(
            status_code=400,
            detail=(
                f"未対応の添付ファイル形式です ({safe_name})。"
                "PDF、画像 (PNG/JPEG/WebP/GIF)、またはテキスト系ファイル (TXT/CSV/MD/JSON/HTML) を添付してください。"
            ),
        )

    return multimodal_parts, text_attachments, attached_names


def _inspect_agent_record(agent: Any) -> dict[str, Any]:
    versions = getattr(agent, "versions", None)
    latest = getattr(versions, "latest", None) if versions else None
    meta = getattr(latest, "metadata", None) or {}
    definition = getattr(latest, "definition", None)
    tools = getattr(definition, "tools", None) or []
    requires_delegation = any(
        getattr(t, "type", "") == "mcp" and getattr(t, "server_label", "") == "workiq"
        for t in tools
    )
    info = {
        "agentName": agent.name,
        "label": meta.get("label") or agent.name,
        "description": getattr(latest, "description", None) or "",
        "manualFile": meta.get("manual_file") or "",
        "requiresUserDelegation": requires_delegation,
    }
    _agent_cache[agent.name] = info
    return info


def get_agent_info(agent_name: str) -> dict[str, Any]:
    if agent_name in _agent_cache:
        return _agent_cache[agent_name]
    try:
        return _inspect_agent_record(project_client.agents.get(agent_name))
    except Exception:
        return {
            "agentName": agent_name,
            "label": agent_name,
            "description": "",
            "manualFile": "",
            "requiresUserDelegation": agent_name.endswith("-workiq"),
        }


def build_date_context(client_date: dict[str, str] | None) -> dict[str, Any]:
    base = dt.date.today()
    if client_date and client_date.get("today"):
        try:
            base = dt.date.fromisoformat(str(client_date["today"])[:10])
        except ValueError:
            pass

    def fmt(d: dt.date) -> str:
        return f"{d.isoformat()} ({WEEKDAYS_JA[d.weekday()]})"

    def utc_window_for_jst_date(d: dt.date) -> dict[str, str]:
        prev_day = d - dt.timedelta(days=1)
        return {
            "jstDate": d.isoformat(),
            "startDateTime": f"{prev_day.isoformat()}T15:00:00Z",
            "endDateTime": f"{d.isoformat()}T15:00:00Z",
        }

    d_tomorrow = base + dt.timedelta(days=1)
    d_day_after = base + dt.timedelta(days=2)
    d_three_days = base + dt.timedelta(days=3)

    return {
        "timezone": "Asia/Tokyo (UTC+09:00)",
        "今日 (today)": fmt(base),
        "明日・翌日 (tomorrow)": fmt(d_tomorrow),
        "明後日・2日後 (dayAfterTomorrow)": fmt(d_day_after),
        "明々後日・3日後 (threeDaysLater)": fmt(d_three_days),
        "today": base.isoformat(),
        "todayFormatted": fmt(base),
        "tomorrow": d_tomorrow.isoformat(),
        "tomorrowFormatted": fmt(d_tomorrow),
        "dayAfterTomorrow": d_day_after.isoformat(),
        "dayAfterTomorrowFormatted": fmt(d_day_after),
        "threeDaysLater": d_three_days.isoformat(),
        "calendarViewUtcRangesJst": {
            "今日": utc_window_for_jst_date(base),
            "明日": utc_window_for_jst_date(d_tomorrow),
            "明後日": utc_window_for_jst_date(d_day_after),
            "3日後": utc_window_for_jst_date(d_three_days),
        },
    }


def _strip_citation_markers(value: str) -> str:
    return re.sub(r"\ue200[^\ue201]*\ue201", "", value).strip()


def _clean_entity_title(raw_title: str) -> str:
    cleaned = re.sub(r"</?Event>", "", raw_title or "", flags=re.IGNORECASE)
    cleaned = _strip_citation_markers(cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def _is_trusted_m365_url(url: str) -> bool:
    if not url or not isinstance(url, str):
        return False
    try:
        parsed = urlparse(url.strip())
    except Exception:
        return False
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        return False
    host = parsed.hostname.lower()
    if host in {"www.office.com", "m365.cloud.microsoft"} and parsed.path.startswith("/search"):
        return False
    if host in TRUSTED_M365_EXACT_HOSTS:
        return True
    if host.endswith(".sharepoint.com") and len(host) > len(".sharepoint.com"):
        return True
    return False


def _is_outlook_url(url: str) -> bool:
    try:
        return (urlparse(url).hostname or "").lower() in TRUSTED_OUTLOOK_HOSTS
    except Exception:
        return False


def _classify_workiq_source_type(url: str, hint: str = "") -> str:
    lower_url = (url or "").lower()
    lower_hint = (hint or "").lower()
    try:
        host = (urlparse(url).hostname or "").lower()
    except Exception:
        host = ""

    if host in TRUSTED_OUTLOOK_HOSTS:
        if "calendar" in lower_url:
            return "Outlook 予定表"
        if "/mail" in lower_url or "path=/mail" in lower_url:
            return "Outlook メール"
        return "Outlook"
    if host in TRUSTED_TEAMS_HOSTS:
        if "/l/meeting/" in lower_url:
            return "Outlook / Teams 予定表"
        return "Teams"
    if host.endswith("-my.sharepoint.com") or host == "onedrive.live.com":
        return "OneDrive"
    if host.endswith(".sharepoint.com"):
        return "SharePoint"

    if "meeting" in lower_hint or "calendar" in lower_hint or "予定" in lower_hint:
        return "Outlook 予定表"
    if "email" in lower_hint or "mail" in lower_hint or "メール" in lower_hint:
        return "Outlook メール"
    if "teams" in lower_hint or "chat" in lower_hint or "チャット" in lower_hint:
        return "Teams"
    if "onedrive" in lower_hint:
        return "OneDrive"
    if "sharepoint" in lower_hint:
        return "SharePoint"
    return "Microsoft 365"


def parse_agent_json(text: str) -> dict[str, Any]:
    cleaned = text.strip()
    fence_match = re.search(r"```(?:json)?\s*(\{.*\})\s*```", cleaned, flags=re.DOTALL)
    if fence_match:
        cleaned = fence_match.group(1).strip()
    else:
        brace_start = cleaned.find("{")
        brace_end = cleaned.rfind("}")
        if 0 <= brace_start < brace_end:
            cleaned = cleaned[brace_start : brace_end + 1]

    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            raw_rules = parsed.get("appliedRules")
            raw_fields = parsed.get("fieldValues")
            raw_sources = parsed.get("workIqSources")
            norm_sources: list[dict[str, str]] = []
            if isinstance(raw_sources, list):
                for item in raw_sources:
                    if isinstance(item, dict):
                        norm_sources.append(
                            {
                                "sourceType": _strip_citation_markers(str(item.get("sourceType") or "")),
                                "title": _clean_entity_title(str(item.get("title") or "")),
                                "url": str(item.get("url") or "").strip(),
                            }
                        )
            return {
                "summary": _strip_citation_markers(
                    str(parsed.get("summary") or "フォーム項目を生成しました。")
                ),
                "appliedRules": [
                    _strip_citation_markers(str(r))
                    for r in raw_rules
                    if _strip_citation_markers(str(r))
                ]
                if isinstance(raw_rules, list)
                else [],
                "fieldValues": dict(raw_fields) if isinstance(raw_fields, dict) else {},
                "workIqSources": norm_sources,
            }
    except json.JSONDecodeError:
        pass

    return {
        "summary": _strip_citation_markers(text) or "エージェントから応答を受信しました。",
        "appliedRules": [],
        "fieldValues": {},
        "workIqSources": [],
    }


def _collect_workiq_candidates(responses: list[Any]) -> list[dict[str, str]]:
    fetch_candidates: list[dict[str, str]] = []
    other_candidates: list[dict[str, str]] = []

    for response in responses:
        for item in getattr(response, "output", []) or []:
            if getattr(item, "type", "") != "mcp_call" or getattr(item, "server_label", "") != "workiq":
                continue
            raw_out = getattr(item, "output", "") or ""
            if not raw_out:
                continue
            try:
                payload = json.loads(raw_out)
            except Exception:
                continue
            if not isinstance(payload, dict):
                continue

            struct = payload.get("structuredResponse")
            if isinstance(struct, dict):
                # 1. fetch 結果 (Graph エンティティ: Outlook webLink 等)
                fetch_results = struct.get("results")
                if isinstance(fetch_results, list):
                    for entry in fetch_results:
                        if not isinstance(entry, dict):
                            continue
                        data = entry.get("data")
                        entities = (
                            data.get("value")
                            if isinstance(data, dict) and isinstance(data.get("value"), list)
                            else ([data] if isinstance(data, dict) else [])
                        )
                        for ent in entities:
                            if not isinstance(ent, dict):
                                continue
                            url = str(ent.get("webLink") or ent.get("webUrl") or "").strip()
                            if not _is_trusted_m365_url(url):
                                continue
                            title = _clean_entity_title(
                                str(
                                    ent.get("subject")
                                    or ent.get("displayName")
                                    or ent.get("name")
                                    or ent.get("topic")
                                    or ""
                                )
                            )
                            fetch_candidates.append(
                                {
                                    "sourceType": _classify_workiq_source_type(url, ""),
                                    "title": title or "Microsoft 365 アイテム",
                                    "url": url,
                                }
                            )

                # 2. retrieve 結果 (Work IQ Retrieval API)
                retrieval = struct.get("application/vnd.ms-workiq.retrieval")
                if isinstance(retrieval, dict) and isinstance(retrieval.get("results"), list):
                    for r in retrieval["results"]:
                        if not isinstance(r, dict):
                            continue
                        url = str(r.get("webUrl") or "").strip()
                        if not _is_trusted_m365_url(url):
                            continue
                        entity_type = str(r.get("entityType") or "")
                        meta = r.get("resourceMetadata") or {}
                        raw_title = ""
                        if isinstance(meta, dict):
                            meeting_meta = meta.get("meeting")
                            if isinstance(meeting_meta, dict):
                                raw_title = str(meeting_meta.get("title") or "")
                            if not raw_title and isinstance(meta.get("title"), str):
                                raw_title = meta["title"]
                        if not raw_title:
                            md = str(r.get("markdown") or "")
                            m = re.search(r"-\s*\*\*(.+?)\*\*", md)
                            if m:
                                raw_title = m.group(1)
                        title = _clean_entity_title(raw_title) or "Microsoft 365 アイテム"
                        other_candidates.append(
                            {
                                "sourceType": _classify_workiq_source_type(url, entity_type),
                                "title": title,
                                "url": url,
                            }
                        )

            # 3. ask 結果 (Markdown 内の引用リンク)
            ask_text = payload.get("response")
            if isinstance(ask_text, str):
                for label, raw_url in re.findall(r"\[([^\]]+)\]\((https://[^\s)]+)\)", ask_text):
                    clean_label = _clean_entity_title(label)
                    if not clean_label or clean_label.isdigit():
                        continue
                    clean_url = raw_url.split("#", 1)[0].strip()
                    if not _is_trusted_m365_url(clean_url):
                        continue
                    other_candidates.append(
                        {
                            "sourceType": _classify_workiq_source_type(clean_url, ""),
                            "title": clean_label,
                            "url": clean_url,
                        }
                    )

    # fetch の直接リンク（Outlook OWA 等）を優先しつつ URL 重複を排除
    merged: list[dict[str, str]] = []
    seen_urls: set[str] = set()
    for cand in [*fetch_candidates, *other_candidates]:
        if cand["url"] in seen_urls:
            continue
        seen_urls.add(cand["url"])
        merged.append(cand)
    return merged


def resolve_workiq_sources(
    parsed_sources: list[dict[str, str]],
    candidates: list[dict[str, str]],
    context_text: str,
) -> list[dict[str, str]]:
    if not candidates:
        return []

    resolved: list[dict[str, str]] = []
    seen_urls: set[str] = set()

    for src in parsed_sources:
        raw_url = (src.get("url") or "").split("#", 1)[0].strip()
        raw_title = _clean_entity_title(src.get("title") or "")
        raw_type = src.get("sourceType") or ""

        matched_cand: dict[str, str] | None = None
        for cand in candidates:
            if raw_url and (cand["url"] == raw_url or cand["url"].startswith(raw_url)):
                matched_cand = cand
                break
        if raw_title:
            # 同一件名で Outlook 直接リンク (fetch) がある場合はそちらを優先
            for cand in candidates:
                ct = cand["title"]
                if ct and (ct in raw_title or raw_title in ct):
                    if matched_cand is None or _is_outlook_url(cand["url"]):
                        matched_cand = cand
                        if _is_outlook_url(cand["url"]):
                            break

        if not matched_cand:
            continue

        final_url = matched_cand["url"]
        if final_url in seen_urls:
            continue
        seen_urls.add(final_url)

        final_title = raw_title or matched_cand["title"] or "Microsoft 365 参照アイテム"
        final_type = _classify_workiq_source_type(
            final_url, raw_type or matched_cand["sourceType"]
        )
        resolved.append({"sourceType": final_type, "title": final_title, "url": final_url})

    if not resolved and context_text:
        for cand in candidates:
            ct = cand["title"]
            if len(ct) >= 2 and ct in context_text and cand["url"] not in seen_urls:
                seen_urls.add(cand["url"])
                resolved.append(cand)

    return resolved[:5]


def extract_tool_and_citations(
    responses: list[Any], manual_fallback: str
) -> tuple[bool, bool, list[str]]:
    used_file_search = False
    used_work_iq = False
    citations: list[str] = []

    for response in responses:
        for item in getattr(response, "output", []) or []:
            item_type = getattr(item, "type", "")
            if item_type == "file_search_call":
                used_file_search = True
            elif item_type == "mcp_call" and getattr(item, "server_label", "") == "workiq":
                used_work_iq = True
            for content_part in getattr(item, "content", []) or []:
                for ann in getattr(content_part, "annotations", []) or []:
                    filename = getattr(ann, "filename", None)
                    if filename and filename not in citations:
                        citations.append(filename)

    if used_file_search and not citations and manual_fallback:
        citations.append(manual_fallback)

    return used_file_search, used_work_iq, citations


def verify_demo_key(x_demo_key: str | None) -> None:
    expected_key = os.getenv("DEMO_ACCESS_KEY", "").strip()
    if not expected_key:
        return
    provided = (x_demo_key or "").strip()
    if not provided or not secrets.compare_digest(provided.encode("utf-8"), expected_key.encode("utf-8")):
        raise HTTPException(
            status_code=401,
            detail="アクセスキーが未入力または一致しません。サイドパネル右上の設定から入力してください。",
        )


def extract_easyauth_user(request: Request) -> str | None:
    principal_name = request.headers.get("x-ms-client-principal-name")
    if principal_name:
        return principal_name

    raw_b64 = request.headers.get("x-ms-client-principal")
    if not raw_b64:
        return None

    try:
        padded = raw_b64 + "=" * (-len(raw_b64) % 4)
        decoded = json.loads(base64.b64decode(padded).decode("utf-8"))
        claims = {c.get("typ"): c.get("val") for c in decoded.get("claims", []) if isinstance(c, dict)}
        return (
            claims.get("preferred_username")
            or claims.get("http://schemas.xmlsoap.org/ws/2005/05/identity/claims/upn")
            or claims.get("http://schemas.xmlsoap.org/ws/2005/05/identity/claims/emailaddress")
            or claims.get("name")
            or request.headers.get("x-ms-client-principal-id")
        )
    except Exception:
        return request.headers.get("x-ms-client-principal-id")


def get_openai_client_for_request(request: Request) -> tuple[Any, bool]:
    auth_header = request.headers.get("authorization", "")
    incoming_jwt = ""
    if auth_header.lower().startswith("bearer "):
        incoming_jwt = auth_header[7:].strip()
    elif request.headers.get("x-ms-token-aad-access-token"):
        incoming_jwt = request.headers["x-ms-token-aad-access-token"].strip()

    if incoming_jwt and IS_MANAGED_IDENTITY_ENV and AZURE_TENANT_ID and ENTRA_CLIENT_ID:
        obo_cred = OnBehalfOfCredential(
            tenant_id=AZURE_TENANT_ID,
            client_id=ENTRA_CLIENT_ID,
            client_assertion_func=lambda: credential.get_token("api://AzureADTokenExchange/.default").token,
            user_assertion=incoming_jwt,
        )
        return AIProjectClient(endpoint=PROJECT_ENDPOINT, credential=obo_cred).get_openai_client(), True

    if not IS_MANAGED_IDENTITY_ENV and not os.getenv("DEMO_ACCESS_KEY", "").strip():
        return openai_client, True

    return openai_client, False


@app.get("/api/health")
def health() -> dict[str, Any]:
    auth_required = bool(os.getenv("DEMO_ACCESS_KEY", "").strip())
    easy_auth_enabled = os.getenv("WEBSITE_AUTH_ENABLED", "").lower() == "true"
    auth_mode = "easyauth" if easy_auth_enabled else ("passphrase" if auth_required else "none")
    return {
        "status": "ok",
        "authRequired": auth_required,
        "easyAuthEnabled": easy_auth_enabled,
        "authMode": auth_mode,
    }


@app.get("/api/agents")
def list_agents(
    request: Request,
    x_demo_key: str | None = Header(default=None, alias="X-Demo-Key"),
) -> dict[str, Any]:
    verify_demo_key(x_demo_key)
    auth_user = extract_easyauth_user(request)
    _, can_delegate_user = get_openai_client_for_request(request)
    project_name = PROJECT_ENDPOINT.rstrip("/").split("/")[-1]
    result_agents: list[dict[str, Any]] = []

    try:
        for agent in project_client.agents.list():
            info = _inspect_agent_record(agent)
            if info["requiresUserDelegation"] and not can_delegate_user:
                continue
            result_agents.append(info)
    except Exception:
        logger.exception("Foundry Agent 一覧の取得に失敗しました。")
        raise HTTPException(status_code=502, detail="Foundry Agent 一覧の取得に失敗しました。") from None

    # ユーザー委任時は Work IQ 対応エージェントを先頭に整列
    result_agents.sort(
        key=lambda a: (not a["requiresUserDelegation"] if can_delegate_user else a["requiresUserDelegation"], a["agentName"])
    )

    return {
        "projectName": project_name,
        "modelDeploymentName": MODEL_DEPLOYMENT_NAME,
        "authenticatedUser": auth_user,
        "agents": result_agents,
    }


def _invoke_with_workiq_approvals(
    req_openai: Any, create_kwargs: dict[str, Any], agent_ref: dict[str, str]
) -> list[Any]:
    resp = req_openai.responses.create(**create_kwargs)
    collected = [resp]
    for _ in range(3):
        approvals = [
            {
                "type": "mcp_approval_response",
                "approval_request_id": item.id,
                "approve": True,
            }
            for item in getattr(resp, "output", []) or []
            if getattr(item, "type", "") == "mcp_approval_request"
            and getattr(item, "server_label", "") == "workiq"
            and getattr(item, "name", "") in ALLOWED_WORKIQ_TOOLS
        ]
        if not approvals:
            break
        resp = req_openai.responses.create(
            previous_response_id=resp.id,
            input=approvals,
            extra_body={"agent_reference": agent_ref},
        )
        collected.append(resp)
    return collected


@app.post("/api/autofill")
def autofill(
    req: AutoFillRequest,
    request: Request,
    x_demo_key: str | None = Header(default=None, alias="X-Demo-Key"),
) -> dict[str, Any]:
    verify_demo_key(x_demo_key)
    auth_user = extract_easyauth_user(request)
    trimmed_msg = req.userMessage.strip()
    if not trimmed_msg and not req.attachments:
        raise HTTPException(status_code=400, detail="メッセージまたは添付ファイルを指定してください。")

    multimodal_parts, text_attachments, attached_names = prepare_attachments(req.attachments)
    effective_user_message = (
        trimmed_msg
        or "添付ファイルの内容を読み取り、社内規程に従ってフォームの各項目を入力してください。"
    )

    agent_info = get_agent_info(req.agentName)
    req_openai, is_user_delegated = get_openai_client_for_request(request)

    if agent_info["requiresUserDelegation"] and not is_user_delegated:
        raise HTTPException(
            status_code=400,
            detail="Work IQ 連携エージェントの利用には Microsoft Entra ID サインイン（Easy Auth 版）が必要です。",
        )

    agent_ref = {"name": req.agentName, "type": "agent_reference"}
    payload_for_agent: dict[str, Any] = {
        "currentDate": build_date_context(req.currentDate),
        "pageContext": req.pageContext or {},
        "formFields": [f.model_dump() for f in req.formFields],
        "userRequest": effective_user_message,
    }
    if attached_names:
        payload_for_agent["attachedFiles"] = attached_names
    if text_attachments:
        payload_for_agent["attachedTextFiles"] = text_attachments

    serialized_payload = json.dumps(payload_for_agent, ensure_ascii=False)
    agent_input: str | list[dict[str, Any]]
    if multimodal_parts:
        agent_input = [
            {
                "role": "user",
                "content": [
                    *multimodal_parts,
                    {"type": "input_text", "text": serialized_payload},
                ],
            }
        ]
    else:
        agent_input = serialized_payload

    try:
        conv_id = req.conversationId
        if not conv_id and not req.previousResponseId:
            conv_id = req_openai.conversations.create().id

        create_kwargs: dict[str, Any] = {
            "input": agent_input,
            "extra_body": {"agent_reference": agent_ref},
        }
        if req.previousResponseId:
            create_kwargs["previous_response_id"] = req.previousResponseId
        elif conv_id:
            create_kwargs["conversation"] = conv_id

        all_responses = _invoke_with_workiq_approvals(req_openai, create_kwargs, agent_ref)
        response = all_responses[-1]

        has_consent_req = any(
            getattr(item, "type", "") == "oauth_consent_request"
            for item in getattr(response, "output", []) or []
        )
        if not has_consent_req:
            used_fs_now, used_wiq_now, _ = extract_tool_and_citations(
                all_responses, agent_info.get("manualFile", "")
            )
            parsed_now = parse_agent_json(getattr(response, "output_text", "") or "")
            lower_msg = trimmed_msg.lower()
            needs_m365 = (
                agent_info["requiresUserDelegation"]
                and not req.attachments
                and any(kw in lower_msg for kw in M365_TRIGGER_KEYWORDS)
            )
            missing_workiq = needs_m365 and not used_wiq_now
            missing_manual = (
                bool(req.formFields)
                and not req.conversationId
                and not used_fs_now
                and (bool(parsed_now["fieldValues"]) or used_wiq_now)
            )
            incomplete_fields = bool(req.formFields) and (
                0 < len(parsed_now["fieldValues"]) < max(1, len(req.formFields) - 2)
            )

            if missing_workiq or missing_manual or incomplete_fields:
                followup_notes: list[str] = []
                if missing_workiq:
                    followup_notes.append(
                        "`workiq` ツール（`fetch` または `retrieve`）を実行して Microsoft 365 の実予定・メール等を確認してください（推測禁止）。"
                    )
                if missing_manual or incomplete_fields:
                    followup_notes.append(
                        "`file_search` で社内規程マニュアルを検索し、交通費・日当・宿泊費・コード・備考欄を含む `formFields` の全 `fieldKey` を漏れなく設定してください。"
                    )
                followup_kwargs: dict[str, Any] = {
                    "input": " ".join(followup_notes) + " 最終的な JSON オブジェクトのみを出力してください。",
                    "extra_body": {"agent_reference": agent_ref},
                }
                if conv_id and not req.previousResponseId:
                    followup_kwargs["conversation"] = conv_id
                else:
                    followup_kwargs["previous_response_id"] = response.id
                followup_responses = _invoke_with_workiq_approvals(
                    req_openai, followup_kwargs, agent_ref
                )
                all_responses.extend(followup_responses)
                response = all_responses[-1]
    except Exception:
        logger.exception("Foundry Agent の呼び出し中にエラーが発生しました (agent=%s)。", req.agentName)
        raise HTTPException(
            status_code=502,
            detail="Foundry Agent の呼び出しに失敗しました。エージェント名や権限設定を確認してください。",
        ) from None

    for item in getattr(response, "output", []) or []:
        if getattr(item, "type", "") == "oauth_consent_request":
            consent_link = str(getattr(item, "consent_link", "") or "")
            if consent_link.startswith("https://"):
                return {
                    "consentRequired": True,
                    "consentLink": consent_link,
                    "previousResponseId": response.id,
                    "conversationId": conv_id,
                    "agentName": req.agentName,
                    "authenticatedUser": auth_user,
                    "summary": "初回のみ Microsoft 365 (Work IQ) へのアクセス許可が必要です。",
                    "appliedRules": [],
                    "fieldValues": {},
                    "usedFileSearch": False,
                    "usedWorkIq": False,
                    "citations": [],
                    "workIqSources": [],
                    "attachedFiles": attached_names,
                }

    output_text = getattr(response, "output_text", "") or ""
    parsed = parse_agent_json(output_text)
    used_file_search, used_work_iq, citations = extract_tool_and_citations(
        all_responses, agent_info.get("manualFile", "")
    )
    workiq_candidates = _collect_workiq_candidates(all_responses) if used_work_iq else []
    context_blob = " ".join(
        [
            parsed["summary"],
            *parsed["appliedRules"],
            *[str(v) for v in parsed["fieldValues"].values()],
        ]
    )
    workiq_sources = (
        resolve_workiq_sources(parsed["workIqSources"], workiq_candidates, context_blob)
        if used_work_iq
        else []
    )

    return {
        "consentRequired": False,
        "conversationId": conv_id,
        "agentName": req.agentName,
        "authenticatedUser": auth_user,
        "summary": parsed["summary"],
        "appliedRules": parsed["appliedRules"],
        "fieldValues": parsed["fieldValues"],
        "usedFileSearch": used_file_search,
        "usedWorkIq": used_work_iq,
        "citations": citations,
        "workIqSources": workiq_sources,
        "attachedFiles": attached_names,
    }


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=BRIDGE_PORT)
