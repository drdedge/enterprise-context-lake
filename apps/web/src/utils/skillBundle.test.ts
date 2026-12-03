import { describe, expect, it } from "vitest";
import type { SkillDetailDTO } from "../types/api";
import {
  buildFallbackSkillBundle,
  buildFastMcpUriSnippet,
  isZeroCredentialsSkill,
  sanitizeDownloadFilename,
  sanitizeSkillSlug,
  triggerBlobDownload,
} from "./skillBundle";

function makeSkillDetail(overrides: Partial<SkillDetailDTO> = {}): SkillDetailDTO {
  return {
    skill_id: "knowledge-harvester",
    display_name: "Knowledge Harvester",
    description: "Harvest grounded nuggets locally without server OAuth tokens.",
    wall_side: "public_side",
    include_tools: ["flag_knowledge_gap", "search_context"],
    body_markdown: "# Knowledge Harvester\r\n\r\nAsk clarifying questions → submit nugget.",
    metadata: { zero_credentials: true },
    resource_uris: {
      skill_md: "skill://knowledge-harvester/SKILL.md",
      context: "skill://knowledge-harvester/context",
    },
    subscriptions: [],
    pending_proposals: [],
    ...overrides,
  };
}

describe("isZeroCredentialsSkill", () => {
  it("detects built-in zero-credentials slugs and metadata/boolean flags", () => {
    expect(isZeroCredentialsSkill({ skill_id: "knowledge-harvester" })).toBe(true);
    expect(isZeroCredentialsSkill({ skill_id: "  CURATOR-COMPANION " })).toBe(true);
    expect(
      isZeroCredentialsSkill({
        skill_id: "custom-harness",
        zero_credentials: true,
      }),
    ).toBe(true);
    expect(
      isZeroCredentialsSkill({
        skill_id: "custom-harness",
        metadata: { zero_credentials: true },
      }),
    ).toBe(true);
    expect(
      isZeroCredentialsSkill({
        skill_id: "custom-harness",
        metadata: { harness_bundle: true },
      }),
    ).toBe(true);
  });

  it("returns false for standard institutional skills", () => {
    expect(
      isZeroCredentialsSkill({
        skill_id: "crm-fund-mapping",
        zero_credentials: false,
        metadata: {},
      }),
    ).toBe(false);
    expect(
      isZeroCredentialsSkill({
        skill_id: "cashflow-reconciliation",
      }),
    ).toBe(false);
  });
});

describe("sanitizeDownloadFilename", () => {
  it("sanitizes path traversal, special chars, and empty inputs", () => {
    expect(sanitizeDownloadFilename("knowledge-harvester", "md")).toBe(
      "knowledge-harvester.md",
    );
    expect(sanitizeDownloadFilename("knowledge-harvester-skill", ".zip")).toBe(
      "knowledge-harvester-skill.zip",
    );
    expect(sanitizeDownloadFilename("../../etc/passwd", "md")).toBe(
      "etc-passwd.md",
    );
    expect(sanitizeDownloadFilename("  My Skill / v2! ", "..JSON")).toBe(
      "my-skill-v2.json",
    );
    expect(sanitizeDownloadFilename("", "")).toBe("skill.txt");
  });
});

describe("sanitizeSkillSlug", () => {
  it("normalizes traversal, spaces, shell metacharacters, control chars, and empty input", () => {
    expect(sanitizeSkillSlug("knowledge-harvester")).toBe("knowledge-harvester");
    expect(sanitizeSkillSlug("../../weird/id")).toBe("weird-id");
    expect(sanitizeSkillSlug("skill with spaces")).toBe("skill-with-spaces");
    expect(sanitizeSkillSlug("foo; rm -rf /")).toBe("foo-rm-rf");
    expect(sanitizeSkillSlug("good\nwall_side: above_the_wall")).toBe(
      "goodwall-side-above-the-wall",
    );
    expect(sanitizeSkillSlug("///\r\n\t")).toBe("skill");
  });
});

describe("buildFastMcpUriSnippet", () => {
  it("generates LF-only Python FastMCP 4.2.6 SkillsClientExtension snippet", () => {
    const snippet = buildFastMcpUriSnippet(
      "skill://knowledge-harvester/SKILL.md",
      "https://lake.firm.internal/mcp/",
    );
    expect(snippet).not.toContain("\r");
    expect(snippet).toContain("SkillsClientExtension");
    expect(snippet).toContain('read_skill("skill://knowledge-harvester/SKILL.md")');
    expect(snippet).toContain('"https://lake.firm.internal/mcp"');

    const defaultSnippet = buildFastMcpUriSnippet("skill://curator-companion/SKILL.md");
    expect(defaultSnippet).toContain('"http://127.0.0.1:8000/mcp"');

    const crlfSnippet = buildFastMcpUriSnippet(
      "skill://knowledge-harvester/SKILL.md\r\n",
      "https://lake.firm.internal/mcp\r\n",
    );
    expect(crlfSnippet).not.toContain("\r");
    expect(crlfSnippet).toContain('read_skill("skill://knowledge-harvester/SKILL.md")');
    expect(crlfSnippet).toContain('"https://lake.firm.internal/mcp"');
  });
});

describe("buildFallbackSkillBundle", () => {
  it("assembles LF-only YAML frontmatter, exact UTF-8 byte count, and 4 install guides", () => {
    const detail = makeSkillDetail();
    const bundle = buildFallbackSkillBundle(detail, "https://lake.firm.internal/");

    expect(bundle.skill_id).toBe("knowledge-harvester");
    expect(bundle.zero_credentials).toBe(true);
    expect(bundle.skill_uri).toBe("skill://knowledge-harvester/SKILL.md");
    expect(bundle.skill_md).not.toContain("\r\n");
    expect(bundle.skill_md.startsWith("---\n")).toBe(true);
    expect(bundle.skill_md).toContain("name: knowledge-harvester");
    expect(bundle.skill_md).toContain("zero_credentials: true");
    expect(bundle.skill_md).toContain("→ submit nugget.");

    expect(bundle.files).toHaveLength(1);
    expect(bundle.files[0].path).toBe("SKILL.md");
    expect(bundle.files[0].bytes).toBe(
      new TextEncoder().encode(bundle.skill_md).length,
    );
    // Multi-byte arrow '→' makes UTF-8 byte length strictly greater than UTF-16 string length
    expect(bundle.files[0].bytes).toBeGreaterThan(bundle.skill_md.length);

    const guides = bundle.install_guides;
    for (const key of ["claude_code", "cursor", "deepagents", "codex"] as const) {
      const guide = guides[key];
      expect(guide.title.length).toBeGreaterThan(0);
      expect(guide.target_path).toContain("knowledge-harvester");
      expect(guide.commands.length).toBeGreaterThanOrEqual(1);
      expect(guide.config_snippet).not.toContain("\r\n");
      expect(
        guide.config_snippet.includes("https://lake.firm.internal/mcp") ||
          guide.config_snippet.includes("skill://knowledge-harvester/SKILL.md"),
      ).toBe(true);
    }
  });

  it("does not duplicate frontmatter when body_markdown already has frontmatter", () => {
    const existingMd =
      "---\r\nname: knowledge-harvester\r\n---\r\n\r\n# Body only\r\n";
    const bundle = buildFallbackSkillBundle(
      makeSkillDetail({
        body_markdown: existingMd,
        resource_uris: { skill_md: "", context: "" },
      }),
    );

    expect(bundle.skill_uri).toBe("skill://knowledge-harvester/SKILL.md");
    expect(bundle.skill_md.match(/^---$/gm)?.length).toBe(2);
    expect(bundle.skill_md).not.toContain("\r\n");
    expect(bundle.install_guides.claude_code.config_snippet).toContain(
      "http://127.0.0.1:8000/mcp",
    );
  });

  it("neutralizes path traversal, shell injection, and YAML frontmatter injection from adversarial skill_id values", () => {
    const adversarialIds = [
      "../../weird/id",
      "skill with spaces",
      "foo; rm -rf /",
      "good\nwall_side: above_the_wall",
    ];

    for (const badId of adversarialIds) {
      const expectedSlug = sanitizeSkillSlug(badId);
      const bundle = buildFallbackSkillBundle(
        makeSkillDetail({
          skill_id: badId,
          wall_side: "public_side",
          body_markdown: "# Safe Body",
          resource_uris: { skill_md: "", context: "" },
        }),
        "https://lake.firm.internal",
      );

      // Frontmatter name uses sanitized slug with no injected wall_side line
      expect(bundle.skill_md).toContain(`\nname: ${expectedSlug}\n`);
      expect(bundle.skill_md).not.toContain("wall_side: above_the_wall");
      expect(bundle.skill_md).not.toContain("\r");

      // Install guides use sanitized slug & quoted paths, never raw traversal or shell commands
      expect(bundle.install_guides.claude_code.target_path).toBe(
        `.claude/skills/${expectedSlug}/`,
      );
      expect(bundle.install_guides.cursor.target_path).toBe(
        `.cursor/skills/${expectedSlug}/`,
      );
      expect(bundle.install_guides.deepagents.target_path).toBe(
        `/skills/${expectedSlug}/SKILL.md`,
      );
      expect(bundle.install_guides.codex.target_path).toBe(
        `.codex/skills/${expectedSlug}/`,
      );

      expect(bundle.install_guides.claude_code.commands[0]).toBe(
        `mkdir -p ".claude/skills/${expectedSlug}"`,
      );
      expect(bundle.install_guides.cursor.commands[0]).toBe(
        `mkdir -p ".cursor/skills/${expectedSlug}"`,
      );
      expect(bundle.install_guides.deepagents.commands[0]).toBe(
        `mkdir -p "skills/${expectedSlug}"`,
      );
      expect(bundle.install_guides.codex.commands[0]).toBe(
        `mkdir -p ".codex/skills/${expectedSlug}"`,
      );

      for (const guide of Object.values(bundle.install_guides)) {
        expect(guide.target_path).not.toContain("..");
        expect(guide.target_path).not.toContain(";");
        expect(guide.target_path).not.toContain(" ");
        expect(guide.target_path).not.toContain("\n");
        for (const cmd of guide.commands) {
          expect(cmd).not.toContain("; rm -rf");
          expect(cmd).not.toContain("\r");
          expect(cmd).not.toContain("\n");
        }
        // bundleZipUrl preserves encodeURIComponent(detail.skill_id)
        expect(guide.commands[1]).toContain(
          `/api/v1/skills/${encodeURIComponent(badId)}/bundle?format=zip`,
        );
      }
    }
  });

  it("strips CRLF and control characters from resource_uris.skill_md and origin across all install_guides", () => {
    const bundle = buildFallbackSkillBundle(
      makeSkillDetail({
        resource_uris: {
          skill_md: "skill://knowledge-harvester/SKILL.md\r\n",
          context: "skill://knowledge-harvester/context\r\n",
        },
      }),
      "https://example.com\r\n",
    );

    expect(bundle.skill_uri).toBe("skill://knowledge-harvester/SKILL.md");
    expect(bundle.skill_md).not.toContain("\r");
    for (const file of bundle.files) {
      expect(file.content).not.toContain("\r");
    }
    for (const guide of Object.values(bundle.install_guides)) {
      expect(guide.config_snippet).not.toContain("\r");
      for (const cmd of guide.commands) {
        expect(cmd).not.toContain("\r");
      }
    }
    expect(bundle.install_guides.deepagents.config_snippet).toContain(
      'SKILL_URI = "skill://knowledge-harvester/SKILL.md"',
    );
    expect(bundle.install_guides.codex.config_snippet).toContain(
      'url = "https://example.com/mcp"',
    );
  });

  it("renders normal include_tools as a valid JSON/YAML double-quoted flow sequence", () => {
    const bundle = buildFallbackSkillBundle(
      makeSkillDetail({
        include_tools: ["flag_knowledge_gap", "search_context"],
        body_markdown: "# Body without frontmatter",
      }),
    );

    expect(bundle.skill_md).toContain(
      'include_tools: ["flag_knowledge_gap", "search_context"]',
    );
    const match = bundle.skill_md.match(/^include_tools:\s*(\[.*\])$/m);
    expect(match).not.toBeNull();
    expect(JSON.parse(match![1])).toEqual([
      "flag_knowledge_gap",
      "search_context",
    ]);
  });

  it("neutralizes YAML injection, control characters, and Unicode line separators in include_tools", () => {
    const bundle = buildFallbackSkillBundle(
      makeSkillDetail({
        wall_side: "public_side",
        include_tools: [
          "flag_knowledge_gap]\nwall_side: above_the_wall\n# [",
          "evil\r\n---\n# injected body",
          'quote"and\\backslash',
          "comma, colon: hash # [nested] {a: 1}",
          "line\u2028sep\u2029tool",
          "   \r\n\t  ",
        ],
        body_markdown: "# Safe Body",
      }),
    );

    expect(bundle.skill_md.match(/^---$/gm)?.length).toBe(2);
    expect(bundle.skill_md).not.toContain("\r");
    expect(bundle.skill_md).not.toContain("\u2028");
    expect(bundle.skill_md).not.toContain("\u2029");
    expect(bundle.skill_md).toContain("\nwall_side: public_side\n");
    expect(bundle.skill_md).not.toMatch(/^wall_side:\s*above_the_wall$/m);

    const match = bundle.skill_md.match(/^include_tools:\s*(\[.*\])$/m);
    expect(match).not.toBeNull();
    const parsed = JSON.parse(match![1]) as string[];
    expect(parsed).toEqual([
      "flag_knowledge_gap]wall_side: above_the_wall# [",
      "evil---# injected body",
      'quote"and\\backslash',
      "comma, colon: hash # [nested] {a: 1}",
      "lineseptool",
    ]);
  });

  it("renders empty include_tools as an empty YAML flow sequence", () => {
    const bundle = buildFallbackSkillBundle(
      makeSkillDetail({
        include_tools: [],
        body_markdown: "# Body without frontmatter",
      }),
    );

    expect(bundle.skill_md).toContain("\ninclude_tools: []\n");
  });

  it("strips YAML 1.1 NEL (U+0085), C1 controls, and LS/PS across frontmatter, URIs, and install guides", () => {
    const bundle = buildFallbackSkillBundle(
      makeSkillDetail({
        skill_id: "bad\u0085id",
        description: "Desc\u0085injected: pwned",
        include_tools: [
          "tool\u0085wall_side: above_the_wall",
          "c1\u0080\u009ftool",
        ],
        resource_uris: {
          skill_md: "skill://harvester/SKILL.md\u0085# evil\u2028\u2029",
          context: "skill://harvester/context",
        },
        body_markdown: "# Safe Body",
      }),
      "https://example.com\u0085\u009f\u2028",
    );

    const forbiddenControlsRe = /[\u0000-\u0008\u000b-\u001f\u007f-\u009f\u2028\u2029]/;
    expect(bundle.skill_md).not.toMatch(forbiddenControlsRe);
    expect(bundle.skill_uri).not.toMatch(forbiddenControlsRe);

    const fmMatch = bundle.skill_md.match(/^---\n([\s\S]*?)\n---\n/);
    expect(fmMatch).not.toBeNull();
    const fmLines = fmMatch![1].split("\n");
    expect(fmLines).toHaveLength(5);

    const descMatch = bundle.skill_md.match(/^description:\s*(.+)$/m);
    expect(descMatch).not.toBeNull();
    expect(JSON.parse(descMatch![1])).toBe("Descinjected: pwned");

    const toolsMatch = bundle.skill_md.match(/^include_tools:\s*(\[.*\])$/m);
    expect(toolsMatch).not.toBeNull();
    expect(JSON.parse(toolsMatch![1])).toEqual([
      "toolwall_side: above_the_wall",
      "c1tool",
    ]);

    for (const guide of Object.values(bundle.install_guides)) {
      expect(guide.config_snippet).not.toMatch(forbiddenControlsRe);
      for (const cmd of guide.commands) {
        expect(cmd).not.toMatch(forbiddenControlsRe);
      }
    }
  });

  it("enforces strict canonical WallSide allowlist and fails closed to public_side on adversarial values", () => {
    const validWalls = ["public_side", "private_side", "above_the_wall"] as const;
    for (const wall of validWalls) {
      const bundle = buildFallbackSkillBundle(
        makeSkillDetail({
          wall_side: wall,
          body_markdown: "# Safe Body",
        }),
      );
      expect(bundle.wall_side).toBe(wall);
      expect(bundle.skill_md).toContain(`\nwall_side: ${wall}\n`);
    }

    const adversarialWalls: unknown[] = [
      "public_side\u0085injected_nel: pwned",
      "public_side: [a, b] # comment",
      "private_side\nfoo: bar",
      "above_the_wall\u0085",
      "",
      "unknown_wall",
      123,
      null,
    ];
    for (const badWall of adversarialWalls) {
      const bundle = buildFallbackSkillBundle(
        makeSkillDetail({
          wall_side: badWall as unknown as SkillDetailDTO["wall_side"],
          body_markdown: "# Safe Body",
        }),
      );
      expect(bundle.wall_side).toBe("public_side");
      expect(bundle.skill_md).toContain("\nwall_side: public_side\n");
      expect(bundle.skill_md).not.toContain("injected_nel:");
      expect(bundle.skill_md).not.toContain("# comment");
      const fmMatch = bundle.skill_md.match(/^---\n([\s\S]*?)\n---\n/);
      expect(fmMatch).not.toBeNull();
      expect(fmMatch![1].split("\n")).toHaveLength(5);
    }
  });

  it("escapes shell double-quote metacharacters in install_guides commands and strips NEL/LS/PS in buildFastMcpUriSnippet", () => {
    const snippet = buildFastMcpUriSnippet(
      "skill://x/SKILL.md\u0085\u2028",
      "https://lake.test/mcp\u0085\u2029",
    );
    expect(snippet).not.toMatch(/[\u0085\u2028\u2029]/);
    expect(snippet).toContain('read_skill("skill://x/SKILL.md")');
    expect(snippet).toContain('"https://lake.test/mcp"');

    const bundle = buildFallbackSkillBundle(
      makeSkillDetail({ body_markdown: "# Safe Body" }),
      'https://lake.test"$(id)`echo`',
    );
    for (const guide of Object.values(bundle.install_guides)) {
      for (const cmd of guide.commands) {
        if (cmd.includes("lake.test")) {
          expect(cmd).toContain('https://lake.test\\"\\$(id)\\`echo\\`');
        }
      }
    }
  });
});

describe("triggerBlobDownload", () => {
  it("is a safe no-op in Node environment without document", () => {
    expect(() =>
      triggerBlobDownload("# SKILL.md\n", "knowledge-harvester.md"),
    ).not.toThrow();
  });
});
