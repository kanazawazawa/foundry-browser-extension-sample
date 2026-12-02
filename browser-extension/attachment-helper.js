(() => {
  const MAX_ATTACHMENTS = 5;
  const MAX_SINGLE_FILE_BYTES = 8 * 1024 * 1024;
  const MAX_TOTAL_FILE_BYTES = 15 * 1024 * 1024;

  const ALLOWED_EXTENSIONS = new Set([
    ".pdf",
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".gif",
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
  ]);

  const ALLOWED_MIME_PREFIXES = ["image/png", "image/jpeg", "image/webp", "image/gif", "text/"];
  const ALLOWED_EXACT_MIMES = new Set([
    "application/pdf",
    "application/json",
    "application/xml",
    "application/csv",
    "application/x-yaml",
    "message/rfc822",
  ]);

  function getExtension(filename) {
    const idx = String(filename || "").lastIndexOf(".");
    return idx >= 0 ? String(filename).slice(idx).toLowerCase() : "";
  }

  function isSupportedFile(filename, contentType) {
    const ext = getExtension(filename);
    const mime = String(contentType || "").split(";")[0].trim().toLowerCase();
    if (ALLOWED_EXTENSIONS.has(ext)) return true;
    if (ALLOWED_EXACT_MIMES.has(mime)) return true;
    return ALLOWED_MIME_PREFIXES.some((prefix) => mime.startsWith(prefix));
  }

  function formatFileSize(bytes) {
    const num = Number(bytes) || 0;
    if (num < 1024) return `${num} B`;
    if (num < 1024 * 1024) return `${Math.max(1, Math.round(num / 1024))} KB`;
    return `${(num / (1024 * 1024)).toFixed(1)} MB`;
  }

  function getAttachmentIcon(filename, contentType) {
    const ext = getExtension(filename);
    const mime = String(contentType || "").toLowerCase();
    if (mime === "application/pdf" || ext === ".pdf") return "📕";
    if (mime.startsWith("image/") || [".png", ".jpg", ".jpeg", ".webp", ".gif"].includes(ext)) {
      return "🖼️";
    }
    return "📄";
  }

  function validateAttachmentCandidate(file, existingList = []) {
    if (!file) {
      return { ok: false, error: "ファイルが選択されていません。" };
    }
    if (existingList.length >= MAX_ATTACHMENTS) {
      return { ok: false, error: `一度に添付できるファイルは最大 ${MAX_ATTACHMENTS} 件までです。` };
    }
    const name = file.name || "attachment";
    if (!isSupportedFile(name, file.type)) {
      return {
        ok: false,
        error: `未対応のファイル形式です (${name})。PDF、画像 (PNG/JPEG/WebP/GIF)、またはテキスト系ファイル (TXT/CSV/MD/JSON/HTML) を選択してください。`,
      };
    }
    if (file.size === 0) {
      return { ok: false, error: `空のファイルは添付できません (${name})。` };
    }
    if (file.size > MAX_SINGLE_FILE_BYTES) {
      return {
        ok: false,
        error: `ファイルサイズが大きすぎます (${name}: ${formatFileSize(file.size)})。1ファイルあたり 8MB 以下にしてください。`,
      };
    }
    const currentTotal = existingList.reduce((sum, item) => sum + (item.size || 0), 0);
    if (currentTotal + file.size > MAX_TOTAL_FILE_BYTES) {
      return {
        ok: false,
        error: "添付ファイルの合計サイズが上限 (15MB) を超えています。",
      };
    }
    return { ok: true };
  }

  function readFileAsAttachment(file) {
    return new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onerror = () => reject(new Error(`ファイルの読み込みに失敗しました (${file.name})。`));
      reader.onload = () => {
        const result = String(reader.result || "");
        const commaIdx = result.indexOf(",");
        if (commaIdx < 0) {
          reject(new Error(`ファイルのエンコードに失敗しました (${file.name})。`));
          return;
        }
        let filename = file.name || "";
        if (!filename || filename === "image.png") {
          const ext = getExtension(filename) || ".png";
          const stamp = new Date().toISOString().replace(/[-:T]/g, "").slice(0, 14);
          filename = `clipboard-${stamp}${ext}`;
        }
        resolve({
          id: `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`,
          filename,
          contentType: file.type || "application/octet-stream",
          size: file.size,
          dataBase64: result.slice(commaIdx + 1),
        });
      };
      reader.readAsDataURL(file);
    });
  }

  globalThis.FoundryAttachmentHelper = {
    MAX_ATTACHMENTS,
    MAX_SINGLE_FILE_BYTES,
    MAX_TOTAL_FILE_BYTES,
    isSupportedFile,
    formatFileSize,
    getAttachmentIcon,
    validateAttachmentCandidate,
    readFileAsAttachment,
  };
})();
