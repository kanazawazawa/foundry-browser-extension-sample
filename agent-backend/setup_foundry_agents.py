"""Microsoft Foundry Agent セットアップスクリプト。

manuals/ 配下の HTML マニュアルを Vector Store に登録し、各社分の Prompt Agent を作成します:
- 基本エージェント (File Search のみ): expense-agent-sakura / expense-agent-yamato
- Work IQ 連携エージェント (WORKIQ_CONNECTION_NAME 設定時): expense-agent-sakura-workiq / expense-agent-yamato-workiq

会社ごとの規定の差異はすべて File Search のマニュアルから取得します。
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from azure.ai.projects import AIProjectClient
from azure.ai.projects.models import FileSearchTool, MCPTool, PromptAgentDefinition, Reasoning
from azure.identity import AzureCliCredential, ChainedTokenCredential, DefaultAzureCredential
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
MANUALS_DIR = BASE_DIR.parent / "manuals"
WORKIQ_MCP_URL = "https://workiq.svc.cloud.microsoft/mcp"

load_dotenv(BASE_DIR / ".env")


def _require_env(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(f"{name} が未設定です。agent-backend/.env.example を .env にコピーして設定してください。")
    return value


PROJECT_ENDPOINT = _require_env("PROJECT_ENDPOINT")
AZURE_TENANT_ID = os.getenv("AZURE_TENANT_ID", "").strip() or None
MODEL_DEPLOYMENT_NAME = os.getenv("MODEL_DEPLOYMENT_NAME", "").strip() or "gpt-5.4-mini"
WORKIQ_CONNECTION_NAME = os.getenv("WORKIQ_CONNECTION_NAME", "").strip()

def build_instructions(*, use_workiq: bool) -> str:
    workiq_section = (
        """Microsoft 365 (Work IQ) 参照ルール（最優先・必須）:
- 要望文に「予定」「カレンダー」「スケジュール」「メール」「Teams」「チャット」「打合せ」「案内」「資料」「SharePoint」「OneDrive」への言及がある場合、または出張の「行先（都道府県・都市・訪問先）」が要望文・添付資料に明記されていない場合は、絶対に推測やマニュアル内の記入例（大阪など）で補完せず、必ず最初に `workiq` ツールを呼び出して本人の Microsoft 365 実データを確認すること。
- 日付表現の対応は `currentDate` を厳守すること（「今日」=`today`、「明日／翌日」=`tomorrow`、「明後日（あさって）」=`dayAfterTomorrow`＝今日の2日後）。「明日」と「明後日」を絶対に取り違えないこと。
- 特定日の予定表（カレンダー）を確認する場合は、`currentDate.calendarViewUtcRangesJst` にある該当日の `startDateTime` と `endDateTime` をそのまま使い、`workiq` の `fetch` で `/me/calendarView?startDateTime=<startDateTime>&endDateTime=<endDateTime>&$select=subject,start,end,location,bodyPreview,webLink&$top=50` を取得する（クエリに `+` は使わず末尾 `Z` の UTC 表記とする）。メール・Teams チャット・SharePoint / OneDrive 資料の検索が必要な場合は `retrieve`（または `ask` に `timeZone: "Asia/Tokyo"` を指定）を併用する。
- Work IQ で取得した結果のうち、今回の起票の根拠にした予定・メール・Teams メッセージ・SharePoint/OneDrive ファイルのみを `workIqSources` に含める（無関係な定例会議や別日程の過去チャットは除外する）。`url` にはツール応答に含まれる `webLink` または `webUrl` をそのまま設定し、`title` に時刻を書く場合は UTC に +9時間した日本時間（JST）で表記する。
- Work IQ を検索しても該当する出張予定・メール等が見つからない場合は、勝手に行先を捏造せず、`summary` に「指定条件に該当する予定・連絡が Microsoft 365 上に見つかりませんでした」と記載し、`fieldValues` は `{}` を返すこと。

"""
        if use_workiq
        else ""
    )
    workiq_schema_part = (
        ', "workIqSources": [{"sourceType": "Outlook 予定表 | Outlook メール | Teams | SharePoint | OneDrive", '
        '"title": "参照した予定・メール・資料の件名と日時", "url": "https://..."}]'
        if use_workiq
        else ""
    )
    return f"""Web画面のフォーム項目定義（formFields）とユーザーの要望（userRequest）および添付資料（PDF・画像・テキスト等）から、各項目に入力する値を生成するアシスタントです。

{workiq_section}社内規程（File Search）と推論の使い分け（必須）:
- 必ず `file_search` で添付の社内旅費規程を検索し、会社固有の制度（日当単価、宿泊費の実費上限方式または定額支給制、EXカードや手配区分の対象路線、勘定科目・原価部門・プロジェクトコード、直前申請条件、金額閾値による決裁ルート等）は厳密に規程に従う（`workiq` を使った場合も必ず続けて `file_search` を実行する）。
- 一方で、具体的な移動経路・発着駅／空港・利用路線、事前申請時の妥当な往復交通費概算（見積書がない場合の一般的な通常運賃・指定席料金／航空運賃の実勢相場）、件名や訪問先・摘要文面は、日本の地理・交通知識と業務文脈に基づいて自然かつ柔軟に推論して入力する（交通費を 0 円のまま放置しないこと）。
- 添付資料（見積書・依頼票・案内画像等）がある場合は日程・訪問先・目的・参考見積額を読み取って反映し、宿泊見積額等が社内規程の上限超過または定額支給対象である場合は規程額へ補正して根拠を `appliedRules` に明記する。
- `formFields` の全 `fieldKey` を漏れなく埋め、`summary`・`appliedRules`・`fieldValues` の内容（行先・日付・金額）を完全に一致させる。条件変更時は連動する全項目を再計算する。

型・形式:
- `fieldValues` のキーは `formFields` の `fieldKey` と一致させる。
- `select` / `radio` は `options` 内の `value` を返す（表示テキスト不可）。
- `checkbox` は真偽値（`true` / `false`）、`number` は数値のみ、`date` は `currentDate` 基準の `"YYYY-MM-DD"` を返す。

出力（JSONオブジェクトのみ、コードブロック不要）:
{{"summary": "入力内容の簡潔な要約"{workiq_schema_part}, "appliedRules": ["適用した根拠1", "適用した根拠2"], "fieldValues": {{"<fieldKey>": "<値>"}}}}"""

AGENT_SPECS: list[dict[str, Any]] = [
    {
        "agent_name": "expense-agent-sakura",
        "display_label": "株式会社さくらテック（Sakura Expense）",
        "description": "さくらテックの国内出張・経費申請ガイドライン（HTML）を参照する業務画面支援エージェント",
        "vector_store_name": "vs-sakura-expense-manual",
        "manual_file": MANUALS_DIR / "sakura-tech-expense-manual.html",
    },
    {
        "agent_name": "expense-agent-yamato",
        "display_label": "大和重工ロジスティクス（J-Keihi）",
        "description": "大和重工ロジスティクスのJ-Keihi旅費伝票入力標準手引（HTML）を参照する業務画面支援エージェント",
        "vector_store_name": "vs-yamato-jkeihi-manual",
        "manual_file": MANUALS_DIR / "yamato-jkeihi-travel-manual.html",
    },
]


def get_credential() -> ChainedTokenCredential:
    cli_cred = AzureCliCredential(tenant_id=AZURE_TENANT_ID) if AZURE_TENANT_ID else AzureCliCredential()
    default_cred = (
        DefaultAzureCredential(interactive_browser_tenant_id=AZURE_TENANT_ID)
        if AZURE_TENANT_ID
        else DefaultAzureCredential()
    )
    return ChainedTokenCredential(cli_cred, default_cred)


def ensure_vector_store(openai_client: Any, existing_by_name: dict[str, Any], vs_name: str, manual_path: Path) -> str:
    if not manual_path.exists():
        raise FileNotFoundError(f"マニュアルファイルが見つかりません: {manual_path}")

    if vs_name in existing_by_name:
        vector_store = existing_by_name[vs_name]
        print(f"Updating vector store '{vs_name}' ({vector_store.id}) with latest '{manual_path.name}'...")
        old_files = list(openai_client.vector_stores.files.list(vector_store_id=vector_store.id))
    else:
        print(f"Creating vector store '{vs_name}' and uploading '{manual_path.name}'...")
        vector_store = openai_client.vector_stores.create(name=vs_name)
        old_files = []

    with manual_path.open("rb") as handle:
        vs_file = openai_client.vector_stores.files.upload_and_poll(
            vector_store_id=vector_store.id,
            file=(manual_path.name, handle, "text/html"),
        )
    print(f"  -> Indexed {manual_path.name} (status={vs_file.status}, file_id={vs_file.id})")

    for old in old_files:
        if old.id != vs_file.id:
            try:
                openai_client.vector_stores.files.delete(vector_store_id=vector_store.id, file_id=old.id)
            except Exception:
                pass

    return vector_store.id


def main() -> None:
    print(f"Project Endpoint : {PROJECT_ENDPOINT}")
    print(f"Model Deployment : {MODEL_DEPLOYMENT_NAME}")
    print(f"Work IQ MCP      : {WORKIQ_CONNECTION_NAME or '(disabled - File Search only)'}")

    project = AIProjectClient(endpoint=PROJECT_ENDPOINT, credential=get_credential())
    openai_client = project.get_openai_client()
    existing_stores = {vs.name: vs for vs in openai_client.vector_stores.list() if vs.name}

    for spec in AGENT_SPECS:
        manual_path: Path = spec["manual_file"]
        vs_id = ensure_vector_store(openai_client, existing_stores, spec["vector_store_name"], manual_path)

        base_agent = project.agents.create_version(
            agent_name=spec["agent_name"],
            definition=PromptAgentDefinition(
                model=MODEL_DEPLOYMENT_NAME,
                reasoning=Reasoning(effort="low"),
                instructions=build_instructions(use_workiq=False),
                tools=[FileSearchTool(vector_store_ids=[vs_id])],
            ),
            description=spec["description"],
            metadata={
                "label": spec["display_label"],
                "manual_file": manual_path.name,
            },
        )
        print(f"  -> Base Agent '{base_agent.name}' ready (version={base_agent.version})")

        if WORKIQ_CONNECTION_NAME:
            workiq_tool = MCPTool(
                server_label="workiq",
                server_url=WORKIQ_MCP_URL,
                project_connection_id=WORKIQ_CONNECTION_NAME,
                allowed_tools=["retrieve", "fetch", "ask"],
                require_approval="never",
            )
            workiq_agent = project.agents.create_version(
                agent_name=f"{spec['agent_name']}-workiq",
                definition=PromptAgentDefinition(
                    model=MODEL_DEPLOYMENT_NAME,
                    reasoning=Reasoning(effort="medium"),
                    instructions=build_instructions(use_workiq=True),
                    tools=[workiq_tool, FileSearchTool(vector_store_ids=[vs_id])],
                ),
                description=f"{spec['description']}（Work IQ MCP 連携）",
                metadata={
                    "label": f"{spec['display_label']} ＋ Work IQ",
                    "manual_file": manual_path.name,
                },
            )
            print(f"  -> Work IQ Agent '{workiq_agent.name}' ready (version={workiq_agent.version})")


if __name__ == "__main__":
    main()
