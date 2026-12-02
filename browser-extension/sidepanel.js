const DEFAULT_BRIDGE_URL = "http://127.0.0.1:8765";
const { DEFAULT_ALLOWED_TARGET_ORIGINS, normalizeAllowedOrigins, isAllowedTargetUrl } =
  globalThis.FoundryTargetGuard;
const {
  formatFileSize,
  getAttachmentIcon,
  validateAttachmentCandidate,
  readFileAsAttachment,
} = globalThis.FoundryAttachmentHelper;

let bridgeUrl = DEFAULT_BRIDGE_URL;
let demoKey = "";
let allowedTargetOrigins = [...DEFAULT_ALLOWED_TARGET_ORIGINS];
let agentsList = [];
let pendingAttachments = [];
let isSubmitting = false;
let currentScan = { pageContext: null, formFields: [], tabId: null, allowed: false, url: "" };
const conversationMap = new Map();

const projectStatusText = document.getElementById("projectStatusText");
const toggleSettingsBtn = document.getElementById("toggleSettingsBtn");
const settingsPanel = document.getElementById("settingsPanel");
const demoKeyInput = document.getElementById("demoKeyInput");
const bridgeUrlInput = document.getElementById("bridgeUrlInput");
const saveBridgeBtn = document.getElementById("saveBridgeBtn");
const agentSelect = document.getElementById("agentSelect");
const refreshAgentsBtn = document.getElementById("refreshAgentsBtn");
const agentMetaText = document.getElementById("agentMetaText");
const tabScanDot = document.getElementById("tabScanDot");
const tabSummaryText = document.getElementById("tabSummaryText");
const rescanBtn = document.getElementById("rescanBtn");
const fieldsPreviewList = document.getElementById("fieldsPreviewList");
const chatContainer = document.getElementById("chatContainer");
const composerFooter = document.getElementById("composerFooter");
const convBadge = document.getElementById("convBadge");
const attachFileBtn = document.getElementById("attachFileBtn");
const fileInput = document.getElementById("fileInput");
const attachmentList = document.getElementById("attachmentList");
const resetConvBtn = document.getElementById("resetConvBtn");
const chatForm = document.getElementById("chatForm");
const promptInput = document.getElementById("promptInput");
const sendBtn = document.getElementById("sendBtn");

const DEFAULT_PROMPT_PLACEHOLDER = promptInput.placeholder;
const ATTACHED_PROMPT_PLACEHOLDER =
  "補足指示があれば入力（空欄のまま送信すると添付内容から自動入力します）";
const SCAN_ERROR_PROMPT_PLACEHOLDER =
  "⚠️ 業務アプリのタブを再読み込み（F5）して「再スキャン」を押してください";
const BLOCKED_PROMPT_PLACEHOLDER = "🔒 許可された業務アプリのタブを開くと入力できます";

function updateComposerAvailability() {
  const blocked = !currentScan.allowed;
  const scanFailed = Boolean(currentScan.scanError);
  const unavailable = blocked || scanFailed;
  promptInput.disabled = unavailable;
  attachFileBtn.disabled = unavailable || isSubmitting;
  if (blocked) {
    promptInput.placeholder = BLOCKED_PROMPT_PLACEHOLDER;
  } else if (scanFailed) {
    promptInput.placeholder = SCAN_ERROR_PROMPT_PLACEHOLDER;
  } else if (pendingAttachments.length > 0) {
    promptInput.placeholder = ATTACHED_PROMPT_PLACEHOLDER;
  } else {
    promptInput.placeholder = DEFAULT_PROMPT_PLACEHOLDER;
  }
  sendBtn.disabled = unavailable || isSubmitting;
  document.querySelectorAll(".chip").forEach((chip) => {
    chip.disabled = unavailable;
  });
}

function renderAttachmentList() {
  attachmentList.replaceChildren();
  if (pendingAttachments.length === 0) {
    attachmentList.classList.add("hidden");
    updateComposerAvailability();
    return;
  }
  attachmentList.classList.remove("hidden");
  for (const att of pendingAttachments) {
    const chip = document.createElement("div");
    chip.className = "attachment-chip";

    const icon = document.createElement("span");
    icon.textContent = getAttachmentIcon(att.filename, att.contentType);

    const name = document.createElement("span");
    name.className = "attachment-chip-name";
    name.title = att.filename;
    name.textContent = att.filename;

    const size = document.createElement("span");
    size.className = "attachment-chip-size";
    size.textContent = `(${formatFileSize(att.size)})`;

    const removeBtn = document.createElement("button");
    removeBtn.type = "button";
    removeBtn.className = "attachment-remove";
    removeBtn.title = "添付を解除";
    removeBtn.textContent = "✕";
    removeBtn.addEventListener("click", () => {
      pendingAttachments = pendingAttachments.filter((item) => item.id !== att.id);
      renderAttachmentList();
    });

    chip.append(icon, name, size, removeBtn);
    attachmentList.appendChild(chip);
  }
  updateComposerAvailability();
}

async function addAttachmentFiles(fileList) {
  const files = Array.from(fileList || []);
  for (const file of files) {
    const check = validateAttachmentCandidate(file, pendingAttachments);
    if (!check.ok) {
      appendErrorCard(check.error);
      continue;
    }
    try {
      const encoded = await readFileAsAttachment(file);
      pendingAttachments.push(encoded);
    } catch (err) {
      appendErrorCard(err.message || String(err));
    }
  }
  renderAttachmentList();
}

function getLocalDatePayload() {
  const now = new Date();
  const y = now.getFullYear();
  const m = String(now.getMonth() + 1).padStart(2, "0");
  const d = String(now.getDate()).padStart(2, "0");
  return { today: `${y}-${m}-${d}` };
}

function getConvKey() {
  const tabPart = currentScan.tabId || "no-tab";
  const agentPart = agentSelect.value || "no-agent";
  return `${tabPart}::${agentPart}`;
}

function updateConvBadge() {
  const cid = conversationMap.get(getConvKey());
  if (cid) {
    convBadge.textContent = `会話継続中 (${cid.slice(-8)})`;
    convBadge.style.background = "#dbeafe";
    convBadge.style.color = "#1e40af";
  } else {
    convBadge.textContent = "新規会話";
    convBadge.style.background = "#f1f5f9";
    convBadge.style.color = "#64748b";
  }
}

function updateAgentMetaDisplay() {
  const selected = agentsList.find((a) => a.agentName === agentSelect.value);
  if (!selected) {
    agentMetaText.textContent = "エージェントを選択してください";
    return;
  }
  const manualInfo = selected.manualFile
    ? `📄 File Search マニュアル: ${selected.manualFile}`
    : "📄 Foundry ポータル登録エージェント";
  agentMetaText.textContent = manualInfo;
  updateConvBadge();
}

function buildApiHeaders(includeJson = false) {
  const headers = {};
  if (includeJson) {
    headers["Content-Type"] = "application/json";
  }
  if (demoKey) {
    headers["X-Demo-Key"] = demoKey;
  }
  return headers;
}

function setSingleOption(selectEl, text) {
  const opt = document.createElement("option");
  opt.value = "";
  opt.textContent = text;
  selectEl.replaceChildren(opt);
}

function setPreviewMessage(text) {
  const li = document.createElement("li");
  li.textContent = text;
  fieldsPreviewList.replaceChildren(li);
}

async function loadOptionalLocalConfig() {
  try {
    const res = await fetch("./config.local.json");
    if (res.ok) {
      return await res.json();
    }
  } catch {
    // config.local.json は任意（未作成時は既定値を使用）
  }
  return {};
}

async function loadSettings() {
  const [localCfg, stored] = await Promise.all([
    loadOptionalLocalConfig(),
    chrome.storage.local.get(["bridgeUrl", "demoKey", "selectedAgent"]),
  ]);
  const fallbackUrl = (localCfg.bridgeUrl || DEFAULT_BRIDGE_URL).replace(/\/+$/, "");
  bridgeUrl = (stored.bridgeUrl || fallbackUrl).replace(/\/+$/, "");
  demoKey = (stored.demoKey || "").trim();
  allowedTargetOrigins = normalizeAllowedOrigins(localCfg.allowedOrigins);
  bridgeUrlInput.value = bridgeUrl;
  demoKeyInput.value = demoKey;
  return stored.selectedAgent || "";
}

async function fetchHealthAndAgents(preferredAgent = "") {
  try {
    projectStatusText.textContent = "Foundry 接続確認中...";
    const healthRes = await fetch(`${bridgeUrl}/api/health`);
    if (!healthRes.ok) {
      throw new Error(`HTTP ${healthRes.status}`);
    }
    const health = await healthRes.json();

    if (health.authRequired && !demoKey) {
      projectStatusText.textContent = "🔒 合言葉の入力が必要です";
      setSingleOption(agentSelect, "🔒 合言葉を設定してください");
      agentMetaText.textContent =
        "上の「🔑 デモ用合言葉」を入力して「保存して接続」を押してください。";
      settingsPanel.classList.remove("hidden");
      demoKeyInput.focus();
      return;
    }

    const agentsRes = await fetch(`${bridgeUrl}/api/agents`, {
      headers: buildApiHeaders(false),
    });

    if (agentsRes.status === 401) {
      projectStatusText.textContent = "🔒 合言葉が一致しません";
      setSingleOption(agentSelect, "🔒 合言葉を確認してください");
      agentMetaText.textContent =
        "合言葉（アクセスキー）が正しくありません。再入力して「保存して接続」を押してください。";
      settingsPanel.classList.remove("hidden");
      demoKeyInput.focus();
      return;
    }

    if (!agentsRes.ok) {
      throw new Error(`HTTP ${agentsRes.status}`);
    }

    const agentsData = await agentsRes.json();
    agentsList = agentsData.agents || [];

    const projLabel = agentsData.projectName || health.projectName || "Foundry";
    const modelLabel = agentsData.modelDeploymentName || health.modelDeploymentName || "";
    projectStatusText.textContent = modelLabel
      ? `🟢 ${projLabel} (${modelLabel})`
      : `🟢 ${projLabel}`;

    const prevSelected = preferredAgent || agentSelect.value;
    agentSelect.replaceChildren();
    for (const ag of agentsList) {
      const opt = document.createElement("option");
      opt.value = ag.agentName;
      opt.textContent = `${ag.agentName} — ${ag.label}`;
      agentSelect.appendChild(opt);
    }

    if (prevSelected && agentsList.some((a) => a.agentName === prevSelected)) {
      agentSelect.value = prevSelected;
    } else if (agentsList.length > 0) {
      agentSelect.value = agentsList[0].agentName;
    }

    updateAgentMetaDisplay();
  } catch (err) {
    projectStatusText.textContent = "🔴 ブリッジ接続エラー";
    agentMetaText.textContent =
      `ブリッジAPI (${bridgeUrl}) への接続に失敗しました。右上⚙️からURLを確認してください。`;
    console.error("Bridge connection error:", err);
  }
}

async function sendMessageToActiveTab(tabId, payload) {
  await chrome.scripting.executeScript({
    target: { tabId },
    files: ["content.js"],
  });
  const [execRes] = await chrome.scripting.executeScript({
    target: { tabId },
    func: (msg) => {
      const api = window.__foundryFormCopilotApi;
      if (!api) {
        return { ok: false, error: "フォーム解析スクリプトの初期化に失敗しました" };
      }
      if (msg?.type === "SCAN_FORM") {
        try {
          return { ok: true, ...api.scanPageForm() };
        } catch (err) {
          return { ok: false, error: String(err) };
        }
      }
      if (msg?.type === "APPLY_VALUES") {
        return api
          .applyFieldValues(msg.fieldValues)
          .then((res) => ({ ok: true, ...res }))
          .catch((err) => ({ ok: false, error: String(err) }));
      }
      return { ok: false, error: "Unsupported message type" };
    },
    args: [payload],
  });
  return execRes?.result;
}

async function getCurrentWindowActiveTab() {
  const currentTabs = await chrome.tabs.query({ active: true, currentWindow: true });
  if (currentTabs.length > 0) return currentTabs[0];
  const fallbackTabs = await chrome.tabs.query({ active: true, lastFocusedWindow: true });
  return fallbackTabs[0] || null;
}

async function scanActiveTab() {
  let allowedTab = false;
  let activeTabId = null;
  let activeTabUrl = "";
  try {
    const tab = await getCurrentWindowActiveTab();
    activeTabId = tab?.id || null;
    activeTabUrl = tab?.url || "";
    allowedTab = Boolean(
      tab && tab.id && isAllowedTargetUrl(tab.url, allowedTargetOrigins, bridgeUrl)
    );
    if (!allowedTab) {
      currentScan = {
        pageContext: null,
        formFields: [],
        tabId: activeTabId,
        allowed: false,
        scanError: false,
        url: activeTabUrl,
      };
      tabScanDot.className = "dot blocked";
      tabSummaryText.textContent = "🔒 許可対象外のサイト（操作ブロック中）";
      setPreviewMessage(
        "誤送信防止のため、許可された業務アプリ以外のタブでは画面スキャン・AI送信を無効にしています。"
      );
      updateComposerAvailability();
      updateConvBadge();
      return currentScan;
    }

    if (tab.status === "loading") {
      tabScanDot.className = "dot warn";
      tabSummaryText.textContent = "ページの読み込み完了を待機中...";
      return currentScan;
    }

    const res = await sendMessageToActiveTab(tab.id, { type: "SCAN_FORM" });
    if (!res || !res.ok) {
      throw new Error(res?.error || "フォーム解析失敗");
    }

    currentScan = {
      tabId: tab.id,
      pageContext: res.pageContext,
      formFields: res.formFields || [],
      allowed: true,
      scanError: false,
      url: tab.url || "",
    };

    const count = currentScan.formFields.length;
    tabScanDot.className = count > 0 ? "dot ok" : "dot warn";
    tabSummaryText.textContent = `検出項目: ${count}件 ｜ ${res.pageContext?.title || ""}`;

    fieldsPreviewList.replaceChildren();
    for (const f of currentScan.formFields) {
      const li = document.createElement("li");
      li.textContent = `${f.label} (${f.fieldKey} / ${f.type})`;
      fieldsPreviewList.appendChild(li);
    }
    updateComposerAvailability();
    updateConvBadge();
    return currentScan;
  } catch (err) {
    const errText = String(err?.message || err);
    currentScan = {
      pageContext: null,
      formFields: [],
      tabId: activeTabId,
      allowed: allowedTab,
      scanError: true,
      url: activeTabUrl,
    };
    tabScanDot.className = "dot warn";
    const isPermissionWithheld =
      allowedTab && /Cannot access contents of url|must request permission/i.test(errText);
    if (isPermissionWithheld && activeTabUrl) {
      tabSummaryText.textContent = "🔒 Edge側でサイトアクセスが保留されています";
      const li = document.createElement("li");
      li.textContent =
        "Edgeの拡張機能設定でこのサイトへのアクセスがオフ（「クリックされたとき」等）になっています。 ";
      const grantBtn = document.createElement("button");
      grantBtn.type = "button";
      grantBtn.className = "small-btn perm-grant-btn";
      grantBtn.textContent = "🔓 このサイトでのアクセスを許可する";
      grantBtn.addEventListener("click", async () => {
        try {
          const originPattern = `${new URL(activeTabUrl).origin}/*`;
          const granted = await chrome.permissions.request({ origins: [originPattern] });
          if (granted) {
            await scanActiveTab();
          }
        } catch (permErr) {
          setPreviewMessage(String(permErr));
        }
      });
      li.appendChild(document.createElement("br"));
      li.appendChild(grantBtn);
      fieldsPreviewList.replaceChildren(li);
      document.getElementById("fieldsPreviewBox").open = true;
    } else {
      tabSummaryText.textContent = `フォーム解析エラー: ${errText.slice(0, 40)}`;
      setPreviewMessage(errText);
      document.getElementById("fieldsPreviewBox").open = true;
    }
    updateComposerAvailability();
    return currentScan;
  }
}

function appendUserBubble(text, attachments = []) {
  const div = document.createElement("div");
  div.className = "msg-user";

  if (attachments.length > 0) {
    const attWrap = document.createElement("div");
    attWrap.className = "user-attachments";
    for (const att of attachments) {
      const pill = document.createElement("span");
      pill.className = "user-attachment-pill";
      pill.textContent = `${getAttachmentIcon(att.filename, att.contentType)} ${att.filename}`;
      attWrap.appendChild(pill);
    }
    div.appendChild(attWrap);
  }

  const textEl = document.createElement("div");
  textEl.textContent = text || "添付ファイルから自動入力を依頼";
  div.appendChild(textEl);

  chatContainer.appendChild(div);
  chatContainer.scrollTop = chatContainer.scrollHeight;
}

function appendLoadingCard(agentName) {
  const div = document.createElement("div");
  div.className = "loading-card";
  const spinner = document.createElement("div");
  spinner.className = "spinner";
  const textSpan = document.createElement("span");
  const strong = document.createElement("strong");
  strong.textContent = agentName;
  textSpan.append(strong, " が社内規定を検索し、入力値を生成しています...");
  div.append(spinner, textSpan);
  chatContainer.appendChild(div);
  chatContainer.scrollTop = chatContainer.scrollHeight;
  return div;
}

function appendErrorCard(message) {
  const div = document.createElement("div");
  div.className = "error-card";
  div.textContent = `⚠️ エラー: ${message}`;
  chatContainer.appendChild(div);
  chatContainer.scrollTop = chatContainer.scrollHeight;
}

function isSafeHttpsUrl(rawUrl) {
  if (typeof rawUrl !== "string") return false;
  try {
    return new URL(rawUrl).protocol === "https:";
  } catch {
    return false;
  }
}

function getWorkIqSourceIcon(sourceType) {
  const s = String(sourceType || "");
  if (s.includes("予定")) return "📅";
  if (s.includes("メール") || s === "Outlook") return "📧";
  if (s.includes("Teams")) return "💬";
  if (s.includes("SharePoint")) return "📘";
  if (s.includes("OneDrive")) return "📁";
  return "🔗";
}

function appendAgentResponseCard(apiRes, fillRes) {
  const card = document.createElement("div");
  card.className = "msg-agent";

  // バッジ行
  const badgeRow = document.createElement("div");
  badgeRow.className = "agent-badge-row";

  const agentPill = document.createElement("span");
  agentPill.className = "pill agent";
  agentPill.textContent = `🤖 ${apiRes.agentName}`;
  badgeRow.appendChild(agentPill);

  if (apiRes.usedWorkIq) {
    const wiqPill = document.createElement("span");
    wiqPill.className = "pill attachment";
    wiqPill.textContent = "🧠 Work IQ (M365) 参照済";
    badgeRow.appendChild(wiqPill);
  }

  if (Array.isArray(apiRes.attachedFiles) && apiRes.attachedFiles.length > 0) {
    const attPill = document.createElement("span");
    attPill.className = "pill attachment";
    attPill.textContent = `📎 添付読取: ${apiRes.attachedFiles.join(", ")}`;
    badgeRow.appendChild(attPill);
  }

  if (apiRes.usedFileSearch) {
    const fsPill = document.createElement("span");
    fsPill.className = "pill filesearch";
    const citeTxt =
      apiRes.citations && apiRes.citations.length > 0
        ? `: ${apiRes.citations.join(", ")}`
        : "";
    fsPill.textContent = `📄 File Search 参照済${citeTxt}`;
    badgeRow.appendChild(fsPill);
  }

  if (fillRes && fillRes.ok) {
    const fillPill = document.createElement("span");
    fillPill.className = "pill filled";
    fillPill.textContent = `✏️ ${fillRes.appliedCount}項目を自動入力済`;
    badgeRow.appendChild(fillPill);
  }
  card.appendChild(badgeRow);

  // 要約テキスト
  const summaryEl = document.createElement("div");
  summaryEl.className = "agent-summary";
  summaryEl.textContent = apiRes.summary;
  card.appendChild(summaryEl);

  // Work IQ 参照リンク（ローカル開発モードで利用時）
  if (Array.isArray(apiRes.workIqSources) && apiRes.workIqSources.length > 0) {
    const wiqBox = document.createElement("div");
    wiqBox.className = "workiq-sources-box";

    const wiqTitle = document.createElement("div");
    wiqTitle.className = "workiq-sources-title";
    wiqTitle.textContent = "🔗 Work IQ で参照した Microsoft 365 情報源";
    wiqBox.appendChild(wiqTitle);

    const wiqList = document.createElement("ul");
    wiqList.className = "workiq-sources-list";
    for (const src of apiRes.workIqSources) {
      const li = document.createElement("li");
      li.className = "workiq-source-item";

      const tag = document.createElement("span");
      tag.className = "workiq-source-tag";
      const typeLabel = src.sourceType || "Microsoft 365";
      tag.textContent = `${getWorkIqSourceIcon(typeLabel)} ${typeLabel}`;
      li.appendChild(tag);

      if (isSafeHttpsUrl(src.url)) {
        const link = document.createElement("a");
        link.className = "workiq-source-link";
        link.href = src.url;
        link.target = "_blank";
        link.rel = "noopener noreferrer";
        link.textContent = `${src.title || src.url} ↗`;
        li.appendChild(link);
      } else {
        const span = document.createElement("span");
        span.textContent = src.title || "";
        li.appendChild(span);
      }
      wiqList.appendChild(li);
    }
    wiqBox.appendChild(wiqList);
    card.appendChild(wiqBox);
  }

  // 適用された規定ルール
  if (Array.isArray(apiRes.appliedRules) && apiRes.appliedRules.length > 0) {
    const rulesBox = document.createElement("div");
    rulesBox.className = "rules-box";
    const title = document.createElement("div");
    title.className = "rules-box-title";
    title.textContent = "📚 マニュアルから適用した規定・根拠";
    rulesBox.appendChild(title);

    const ul = document.createElement("ul");
    for (const rule of apiRes.appliedRules) {
      const li = document.createElement("li");
      li.textContent = rule;
      ul.appendChild(li);
    }
    rulesBox.appendChild(ul);
    card.appendChild(rulesBox);
  }

  // 自動入力された項目の詳細テーブル
  if (fillRes?.appliedDetails?.length > 0) {
    const details = document.createElement("details");
    details.className = "applied-details";
    details.open = true;
    const sum = document.createElement("summary");
    sum.textContent = `入力された項目を確認 (${fillRes.appliedDetails.length}件)`;
    details.appendChild(sum);

    const tbl = document.createElement("table");
    tbl.className = "applied-table";
    for (const item of fillRes.appliedDetails) {
      const tr = document.createElement("tr");
      const td1 = document.createElement("td");
      td1.textContent = item.label;
      const td2 = document.createElement("td");
      td2.textContent = item.displayValue;
      tr.appendChild(td1);
      tr.appendChild(td2);
      tbl.appendChild(tr);
    }
    details.appendChild(tbl);
    card.appendChild(details);
  }

  // 再反映ボタン
  if (apiRes.fieldValues && Object.keys(apiRes.fieldValues).length > 0) {
    const reapplyBtn = document.createElement("button");
    reapplyBtn.className = "reapply-btn";
    reapplyBtn.textContent = "⚡ 現在の画面にもう一度反映する";
    reapplyBtn.addEventListener("click", async () => {
      try {
        const latest = await scanActiveTab();
        if (!latest.allowed || latest.scanError || !latest.tabId) {
          appendErrorCard("現在のタブには反映できません。許可対象の業務アプリ画面を確認してください。");
          return;
        }
        await sendMessageToActiveTab(latest.tabId, {
          type: "APPLY_VALUES",
          fieldValues: apiRes.fieldValues,
        });
        await scanActiveTab();
      } catch (err) {
        appendErrorCard(err.message || String(err));
      }
    });
    card.appendChild(reapplyBtn);
  }

  chatContainer.appendChild(card);
  chatContainer.scrollTop = chatContainer.scrollHeight;
}

async function handleSubmitPrompt(userText) {
  const trimmed = userText.trim();
  if (!trimmed && pendingAttachments.length === 0) return;

  const selectedAgent = agentSelect.value;
  if (!selectedAgent) {
    appendErrorCard("接続先の Foundry Agent を選択してください。");
    return;
  }

  // 送信直前に必ず最新タブの許可判定とフォーム構造をスキャン
  const scan = await scanActiveTab();
  if (!scan.allowed) {
    appendErrorCard(
      "許可対象外のサイトのため送信をブロックしました。許可された業務アプリのタブを開いてください。"
    );
    return;
  }
  if (!scan.tabId || scan.formFields.length === 0) {
    appendErrorCard("現在のタブに入力可能なフォーム項目が見つかりませんでした。経費申請Webアプリのタブを開いてください。");
    return;
  }

  const bubbleAttachments = [...pendingAttachments];
  const attachmentsPayload = pendingAttachments.map(({ filename, contentType, dataBase64 }) => ({
    filename,
    contentType,
    dataBase64,
  }));

  appendUserBubble(trimmed, bubbleAttachments);
  promptInput.value = "";
  pendingAttachments = [];
  isSubmitting = true;
  renderAttachmentList();

  const loadingEl = appendLoadingCard(selectedAgent);
  const convKey = getConvKey();
  const existingConvId = conversationMap.get(convKey) || null;

  try {
    const res = await fetch(`${bridgeUrl}/api/autofill`, {
      method: "POST",
      headers: buildApiHeaders(true),
      body: JSON.stringify({
        agentName: selectedAgent,
        userMessage: trimmed,
        conversationId: existingConvId,
        currentDate: getLocalDatePayload(),
        pageContext: scan.pageContext,
        formFields: scan.formFields,
        attachments: attachmentsPayload,
      }),
    });

    if (res.status === 401) {
      settingsPanel.classList.remove("hidden");
      demoKeyInput.focus();
      throw new Error("合言葉（アクセスキー）が未入力または一致しません。右上の⚙️設定から合言葉を入力してください。");
    }

    if (!res.ok) {
      const errBody = await res.text();
      throw new Error(`HTTP ${res.status}: ${errBody}`);
    }

    const data = await res.json();
    if (data.conversationId) {
      conversationMap.set(convKey, data.conversationId);
      updateConvBadge();
    }

    let fillRes = null;
    if (data.fieldValues && Object.keys(data.fieldValues).length > 0) {
      const targetTab = await chrome.tabs.get(scan.tabId).catch(() => null);
      if (targetTab && isAllowedTargetUrl(targetTab.url, allowedTargetOrigins, bridgeUrl)) {
        fillRes = await sendMessageToActiveTab(scan.tabId, {
          type: "APPLY_VALUES",
          fieldValues: data.fieldValues,
        });
        // 反映後の現在値を再スキャンして保持
        await scanActiveTab();
      }
    }

    loadingEl.remove();
    appendAgentResponseCard(data, fillRes);
  } catch (err) {
    loadingEl.remove();
    appendErrorCard(err.message || String(err));
  } finally {
    isSubmitting = false;
    updateComposerAvailability();
    if (!promptInput.disabled) {
      promptInput.focus();
    }
  }
}

// イベント登録
toggleSettingsBtn.addEventListener("click", () => {
  settingsPanel.classList.toggle("hidden");
});

async function saveSettingsAndConnect() {
  bridgeUrl = bridgeUrlInput.value.trim().replace(/\/+$/, "") || DEFAULT_BRIDGE_URL;
  demoKey = demoKeyInput.value.trim();
  await chrome.storage.local.set({ bridgeUrl, demoKey });
  settingsPanel.classList.add("hidden");
  await Promise.all([fetchHealthAndAgents(), scanActiveTab()]);
}

saveBridgeBtn.addEventListener("click", saveSettingsAndConnect);

demoKeyInput.addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.isComposing) {
    e.preventDefault();
    saveSettingsAndConnect();
  }
});

agentSelect.addEventListener("change", async () => {
  await chrome.storage.local.set({ selectedAgent: agentSelect.value });
  updateAgentMetaDisplay();
});

refreshAgentsBtn.addEventListener("click", () => fetchHealthAndAgents());
rescanBtn.addEventListener("click", () => scanActiveTab());

resetConvBtn.addEventListener("click", () => {
  conversationMap.clear();
  pendingAttachments = [];
  renderAttachmentList();
  chatContainer
    .querySelectorAll(".msg-user, .msg-agent, .error-card, .loading-card")
    .forEach((el) => el.remove());
  updateConvBadge();
});

attachFileBtn.addEventListener("click", () => {
  if (!currentScan.allowed || isSubmitting) return;
  fileInput.click();
});

fileInput.addEventListener("change", async () => {
  if (fileInput.files?.length) {
    await addAttachmentFiles(fileInput.files);
  }
  fileInput.value = "";
});

window.addEventListener("dragover", (e) => {
  if (e.dataTransfer?.types?.includes("Files")) {
    e.preventDefault();
    if (currentScan.allowed && !isSubmitting) {
      composerFooter.classList.add("drag-over");
    }
  }
});

window.addEventListener("dragleave", (e) => {
  if (!e.relatedTarget) {
    composerFooter.classList.remove("drag-over");
  }
});

window.addEventListener("drop", async (e) => {
  if (!e.dataTransfer?.files?.length) return;
  e.preventDefault();
  composerFooter.classList.remove("drag-over");
  if (!currentScan.allowed) {
    appendErrorCard(
      "許可対象外のサイトではファイルを添付できません。許可された業務アプリのタブを開いてください。"
    );
    return;
  }
  if (isSubmitting) return;
  await addAttachmentFiles(e.dataTransfer.files);
});

promptInput.addEventListener("paste", async (e) => {
  const fileItems = Array.from(e.clipboardData?.items || []).filter((it) => it.kind === "file");
  if (fileItems.length === 0) return;
  e.preventDefault();
  if (!currentScan.allowed || isSubmitting) return;
  const files = fileItems.map((it) => it.getAsFile()).filter(Boolean);
  await addAttachmentFiles(files);
});

chatForm.addEventListener("submit", (e) => {
  e.preventDefault();
  handleSubmitPrompt(promptInput.value);
});

promptInput.addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
    e.preventDefault();
    handleSubmitPrompt(promptInput.value);
  }
});

document.querySelectorAll(".chip").forEach((chip) => {
  chip.addEventListener("click", () => {
    promptInput.value = chip.getAttribute("data-prompt") || "";
    promptInput.focus();
  });
});

// タブ切り替え・ページ遷移時に自動再スキャン
chrome.tabs.onActivated.addListener(() => {
  setTimeout(scanActiveTab, 120);
});

chrome.tabs.onUpdated.addListener((_tabId, changeInfo, tab) => {
  if (tab?.active && changeInfo.status === "complete") {
    setTimeout(scanActiveTab, 120);
  }
});

// 初期化
(async () => {
  const preferredAgent = await loadSettings();
  await Promise.all([fetchHealthAndAgents(preferredAgent), scanActiveTab()]);
})();
