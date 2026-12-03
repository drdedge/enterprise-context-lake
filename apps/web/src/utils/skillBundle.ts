import type {
  SkillBundleDTO,
  SkillDetailDTO,
  SkillSummaryDTO,
  WallSide,
} from "../types/api";

const ZERO_CREDENTIALS_SKILL_IDS = new Set<string>([
  "knowledge-harvester",
  "curator-companion",
]);

// Strip ASCII C0 (U+0000-U+001F), DEL (U+007F), C1 controls (U+0080-U+009F,
// including YAML 1.1 NEL U+0085), and Unicode LS/PS (U+2028, U+2029).
const CONTROL_AND_LINE_BREAK_CHARS_RE =
  /[\u0000-\u001f\u007f-\u009f\u2028\u2029]/g;

function normalizeLf(text: string): string {
  return text.replace(/\r\n?/g, "\n");
}

function stripControlChars(text: string): string {
  return (typeof text === "string" ? text : "").replace(
    CONTROL_AND_LINE_BREAK_CHARS_RE,
    "",
  );
}

function sanitizeYamlLineText(text: string): string {
  return stripControlChars(text).trim();
}

function normalizeWallSide(wallSide: unknown): WallSide {
  if (
    wallSide === "public_side" ||
    wallSide === "private_side" ||
    wallSide === "above_the_wall"
  ) {
    return wallSide;
  }
  return "public_side";
}

function escapeShellDoubleQuoted(value: string): string {
  return value.replace(/[\\"$`]/g, "\\$&");
}

function utf8ByteLength(text: string): number {
  return new TextEncoder().encode(text).length;
}

export function isZeroCredentialsSkill(
  skill:
    | Pick<SkillSummaryDTO, "skill_id" | "zero_credentials" | "metadata">
    | Pick<SkillDetailDTO, "skill_id" | "zero_credentials" | "metadata">
    | Pick<SkillBundleDTO, "skill_id" | "zero_credentials">,
): boolean {
  const slug = (skill.skill_id || "").trim().toLowerCase();
  if (ZERO_CREDENTIALS_SKILL_IDS.has(slug)) {
    return true;
  }
  if ("zero_credentials" in skill && skill.zero_credentials === true) {
    return true;
  }
  if ("metadata" in skill && skill.metadata && typeof skill.metadata === "object") {
    if (
      skill.metadata.zero_credentials === true ||
      skill.metadata.harness_bundle === true
    ) {
      return true;
    }
  }
  return false;
}

export function sanitizeSkillSlug(skillId: string): string {
  const clean = stripControlChars(skillId)
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9-]+/g, "-")
    .replace(/-+/g, "-")
    .replace(/^-+|-+$/g, "");
  return clean || "skill";
}

export function sanitizeDownloadFilename(skillId: string, ext: string): string {
  const stem = sanitizeSkillSlug(skillId);

  const rawExt = stripControlChars(ext)
    .trim()
    .toLowerCase()
    .replace(/^\.+/, "")
    .replace(/[^a-z0-9]+/g, "");
  const cleanExt = rawExt || "txt";

  return `${stem}.${cleanExt}`;
}

export function buildFastMcpUriSnippet(
  skillUri: string,
  mcpUrl?: string,
): string {
  const uri =
    stripControlChars(skillUri).trim() ||
    "skill://knowledge-harvester/SKILL.md";
  const endpoint =
    stripControlChars(mcpUrl || "")
      .trim()
      .replace(/\/+$/, "") || "http://127.0.0.1:8000/mcp";

  return normalizeLf(
    [
      "# FastMCP 4.2.6 Native Skill URI (SEP-2640)",
      `# Resource URI: ${uri}`,
      "import asyncio",
      "from fastmcp import Client",
      "from fastmcp.client.skills import SkillsClientExtension",
      "",
      "async def load_skill() -> None:",
      "    async with Client(",
      `        ${JSON.stringify(endpoint)},`,
      "        extensions=[SkillsClientExtension()],",
      "    ) as client:",
      `        skill = await client.read_skill(${JSON.stringify(uri)})`,
      "        print(skill.skill_md)",
      "",
      "asyncio.run(load_skill())",
      "",
    ].join("\n"),
  );
}

export function buildFallbackSkillBundle(
  detail: SkillDetailDTO,
  origin?: string,
): SkillBundleDTO {
  const trimmedOrigin = stripControlChars(origin || "")
    .trim()
    .replace(/\/+$/, "");
  const baseOrigin =
    trimmedOrigin ||
    (typeof window !== "undefined" && window.location?.origin
      ? stripControlChars(window.location.origin).trim().replace(/\/+$/, "")
      : "http://127.0.0.1:8000");

  const rawSkillId = detail.skill_id;
  const safeSlug = sanitizeSkillSlug(rawSkillId);
  const cleanedResourceUri = stripControlChars(
    detail.resource_uris?.skill_md || "",
  ).trim();
  const skillUri = cleanedResourceUri || `skill://${safeSlug}/SKILL.md`;
  const mcpUrl = `${baseOrigin}/mcp`;
  const bundleZipUrl = `${baseOrigin}/api/v1/skills/${encodeURIComponent(rawSkillId)}/bundle?format=zip`;
  const shellBundleZipUrl = escapeShellDoubleQuoted(bundleZipUrl);
  const shellMcpUrl = escapeShellDoubleQuoted(mcpUrl);
  const zipFilename = sanitizeDownloadFilename(`${safeSlug}-skill`, "zip");
  const zeroCreds = isZeroCredentialsSkill(detail);
  const safeWallSide: WallSide = normalizeWallSide(detail.wall_side);

  const normalizedBody = normalizeLf(detail.body_markdown || "").trimEnd();
  let skillMd: string;
  if (normalizedBody.startsWith("---\n")) {
    skillMd = `${normalizedBody}\n`;
  } else {
    const toolsList = (Array.isArray(detail.include_tools) ? detail.include_tools : [])
      .filter((item): item is string => typeof item === "string")
      .map((item) => sanitizeYamlLineText(item))
      .filter((item) => item.length > 0)
      .map((item) => JSON.stringify(item))
      .join(", ");
    const rawDescription =
      typeof detail.description === "string" && detail.description.length > 0
        ? detail.description
        : typeof detail.display_name === "string"
          ? detail.display_name
          : "";
    const safeDescription = sanitizeYamlLineText(rawDescription);
    const bodyText =
      normalizedBody || `# ${detail.display_name}\n\n${detail.description}`;
    skillMd = normalizeLf(
      [
        "---",
        `name: ${safeSlug}`,
        `description: ${JSON.stringify(safeDescription)}`,
        `wall_side: ${safeWallSide}`,
        `zero_credentials: ${zeroCreds}`,
        `include_tools: [${toolsList}]`,
        "---",
        "",
        bodyText,
        "",
      ].join("\n"),
    );
  }

  return {
    skill_id: rawSkillId,
    display_name: detail.display_name,
    description: detail.description,
    wall_side: safeWallSide,
    zero_credentials: zeroCreds,
    skill_uri: skillUri,
    skill_md: skillMd,
    files: [
      {
        path: "SKILL.md",
        content: skillMd,
        sha256: "client-fallback",
        bytes: utf8ByteLength(skillMd),
      },
    ],
    install_guides: {
      claude_code: {
        title: "Claude Code",
        target_path: `.claude/skills/${safeSlug}/`,
        commands: [
          normalizeLf(`mkdir -p ".claude/skills/${safeSlug}"`),
          normalizeLf(
            `curl -fsSL "${shellBundleZipUrl}" -o "${zipFilename}" && unzip -o "${zipFilename}" -d .claude/skills/`,
          ),
          normalizeLf(`claude mcp add --transport http context-lake "${shellMcpUrl}"`),
        ],
        config_snippet: normalizeLf(
          JSON.stringify(
            {
              mcpServers: {
                "context-lake": {
                  type: "http",
                  url: mcpUrl,
                },
              },
            },
            null,
            2,
          ) + "\n",
        ),
      },
      cursor: {
        title: "Cursor",
        target_path: `.cursor/skills/${safeSlug}/`,
        commands: [
          normalizeLf(`mkdir -p ".cursor/skills/${safeSlug}"`),
          normalizeLf(
            `curl -fsSL "${shellBundleZipUrl}" -o "${zipFilename}" && unzip -o "${zipFilename}" -d .cursor/skills/`,
          ),
        ],
        config_snippet: normalizeLf(
          JSON.stringify(
            {
              mcpServers: {
                "context-lake": {
                  url: mcpUrl,
                },
              },
            },
            null,
            2,
          ) + "\n",
        ),
      },
      deepagents: {
        title: "DeepAgents",
        target_path: `/skills/${safeSlug}/SKILL.md`,
        commands: [
          normalizeLf(`mkdir -p "skills/${safeSlug}"`),
          normalizeLf(
            `curl -fsSL "${shellBundleZipUrl}" -o "${zipFilename}" && unzip -o "${zipFilename}" -d skills/`,
          ),
        ],
        config_snippet: normalizeLf(
          [
            "# DeepAgents local skills mount + Context Lake MCP",
            `SKILL_URI = ${JSON.stringify(skillUri)}`,
            `MCP_URL = ${JSON.stringify(mcpUrl)}`,
            "",
            "agent_config = {",
            '    "skills": ["/skills/"],',
            '    "mcp_servers": {"context-lake": {"url": MCP_URL}},',
            "}",
            "",
          ].join("\n"),
        ),
      },
      codex: {
        title: "Codex / Generic MCP",
        target_path: `.codex/skills/${safeSlug}/`,
        commands: [
          normalizeLf(`mkdir -p ".codex/skills/${safeSlug}"`),
          normalizeLf(
            `curl -fsSL "${shellBundleZipUrl}" -o "${zipFilename}" && unzip -o "${zipFilename}" -d .codex/skills/`,
          ),
        ],
        config_snippet: normalizeLf(
          [
            `# Skill URI: ${skillUri}`,
            "[mcp_servers.context_lake]",
            `url = ${JSON.stringify(mcpUrl)}`,
            "",
          ].join("\n"),
        ),
      },
    },
  };
}

export function triggerBlobDownload(
  content: Blob | string,
  filename: string,
  mimeType = "text/markdown;charset=utf-8",
): void {
  if (
    typeof document === "undefined" ||
    typeof URL === "undefined" ||
    typeof URL.createObjectURL !== "function"
  ) {
    return;
  }
  const blob =
    content instanceof Blob ? content : new Blob([content], { type: mimeType });
  const objectUrl = URL.createObjectURL(blob);
  const anchor = document.createElement("a");
  anchor.href = objectUrl;
  anchor.download = filename;
  anchor.style.display = "none";
  document.body.appendChild(anchor);
  try {
    anchor.click();
  } finally {
    anchor.remove();
    setTimeout(() => {
      if (typeof URL.revokeObjectURL === "function") {
        URL.revokeObjectURL(objectUrl);
      }
    }, 0);
  }
}
