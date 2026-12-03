import { describe, expect, it } from "vitest";
import type {
  CuratorOtlpConfigDTO,
  NuggetKind,
  NuggetStatus,
  PrincipalMeDTO,
  TraceSourcePlatform,
} from "../types/api";
import {
  classifyChangeSetTargetKind,
  deriveOtelWallPolicy,
  filterAllowedWalls,
  filterChangeSetsByTargetKind,
  formatShortTraceId,
  getAllowedCuratorWalls,
  getChangeSetWallSide,
  getNuggetKindMeta,
  getNuggetStatusMeta,
  getSourcePlatformLabel,
  getTargetKindLabel,
  isWallAllowedForCaller,
  sanitizeTraceUrl,
  validateOtlpEndpoint,
} from "./curatorHelpers";
import { isStewardPrincipal, wallDotClass } from "./platform";

function makePrincipal(overrides: Partial<PrincipalMeDTO> = {}): PrincipalMeDTO {
  return {
    user_id: "user:public-analyst",
    display_name: "Elena Rostova",
    email: "elena@firm.example",
    roles: ["analyst"],
    groups: ["firm-all"],
    wall_side: "public_side",
    actor_mode: "obo",
    channel_mode: "direct",
    auth_mode: "mock",
    groups_overage_resolved: false,
    memory_enabled: true,
    ...overrides,
  };
}

describe("isStewardPrincipal & wallDotClass (platform.ts)", () => {
  it("returns false for null/undefined and non-steward personas", () => {
    expect(isStewardPrincipal(null)).toBe(false);
    expect(isStewardPrincipal(undefined)).toBe(false);
    expect(isStewardPrincipal(makePrincipal())).toBe(false);
    expect(
      isStewardPrincipal(
        makePrincipal({
          user_id: "user:private-deal-team",
          wall_side: "private_side",
          roles: ["deal_team"],
          groups: ["private-credit-deal-team"],
        }),
      ),
    ).toBe(false);
  });

  it("matches steward groups and roles including managing_director", () => {
    expect(isStewardPrincipal(makePrincipal({ groups: ["fund-stewards"] }))).toBe(true);
    expect(isStewardPrincipal(makePrincipal({ groups: ["compliance-oversight"] }))).toBe(true);
    expect(isStewardPrincipal(makePrincipal({ roles: ["fund_steward"] }))).toBe(true);
    expect(isStewardPrincipal(makePrincipal({ roles: ["compliance_reviewer"] }))).toBe(true);
    expect(isStewardPrincipal(makePrincipal({ roles: ["managing_director"] }))).toBe(true);
  });

  it("excludes actor_mode === 'service' even when steward groups and roles are present (CHAL-B-07)", () => {
    expect(
      isStewardPrincipal(
        makePrincipal({
          user_id: "user:fund-steward",
          actor_mode: "service",
          groups: ["firm-all", "fund-stewards", "compliance-oversight"],
          roles: ["fund_steward", "compliance_reviewer", "managing_director"],
          wall_side: "above_the_wall",
        }),
      ),
    ).toBe(false);
    expect(
      isStewardPrincipal(
        makePrincipal({
          user_id: "user:fund-steward",
          actor_mode: "obo",
          groups: ["firm-all", "fund-stewards"],
          roles: ["fund_steward"],
          wall_side: "above_the_wall",
        }),
      ),
    ).toBe(true);
  });

  it("maps wall sides to expected indicator dot classes", () => {
    expect(wallDotClass("above_the_wall")).toBe("bg-[#38BDF8]");
    expect(wallDotClass("private_side")).toBe("bg-[#F59E0B]");
    expect(wallDotClass("public_side")).toBe("bg-[#34D399]");
    expect(wallDotClass(null)).toBe("bg-[#34D399]");
  });
});

describe("sanitizeTraceUrl", () => {
  it("accepts valid http and https trace URLs", () => {
    expect(sanitizeTraceUrl("https://smith.langchain.com/r/123?tab=run")).toBe(
      "https://smith.langchain.com/r/123?tab=run",
    );
    expect(sanitizeTraceUrl("http://localhost:6006/traces/abc")).toBe(
      "http://localhost:6006/traces/abc",
    );
    expect(sanitizeTraceUrl("  https://cloud.langfuse.com/trace/1  ")).toBe(
      "https://cloud.langfuse.com/trace/1",
    );
  });

  it("rejects XSS schemes, control chars, credentials, protocol-relative, and invalid URLs", () => {
    const blocked = [
      "javascript:alert(1)",
      "JavaScript:void(0)",
      "  javascript:alert(1)",
      "java\tscript:alert(1)",
      "https://smith.langchain.com/\r\nfoo",
      "data:text/html,<script>alert(1)</script>",
      "vbscript:msgbox(1)",
      "file:///etc/passwd",
      "ftp://traces.example.com/1",
      "//evil.example.com/trace",
      "https://user:pass@smith.langchain.com/r/1",
      "",
      "   ",
      "not-a-url",
      null,
      undefined,
    ];
    for (const candidate of blocked) {
      expect(sanitizeTraceUrl(candidate)).toBeNull();
    }
  });
});

describe("validateOtlpEndpoint", () => {
  it("handles empty values according to required flag", () => {
    expect(validateOtlpEndpoint("")).toEqual({ valid: true, normalized: "" });
    expect(validateOtlpEndpoint(null)).toEqual({ valid: true, normalized: "" });
    expect(validateOtlpEndpoint(undefined)).toEqual({ valid: true, normalized: "" });
    expect(validateOtlpEndpoint("", { required: true }).valid).toBe(false);
  });

  it("accepts valid external HTTPS and local OTel collector endpoints", () => {
    expect(
      validateOtlpEndpoint("https://otel.corp.example.com/v1/traces"),
    ).toEqual({
      valid: true,
      normalized: "https://otel.corp.example.com/v1/traces",
    });
    expect(validateOtlpEndpoint("http://localhost:4318/v1/traces")).toEqual({
      valid: true,
      normalized: "http://localhost:4318/v1/traces",
    });
  });

  it("blocks non-http(s) schemes, embedded creds, whitespace, and cloud metadata / link-local hosts", () => {
    const rejected = [
      "javascript:alert(1)",
      "file:///tmp/traces",
      "grpc://otel:4317",
      "ftp://host/traces",
      "//otel.example.com/v1/traces",
      "https://user:secret@otel.example.com/v1/traces",
      "https://otel.example.com/v1/traces with spaces",
      "https://otel.example.com/\nfoo",
      "http://169.254.169.254/latest/meta-data/",
      "https://169.254.169.254/v1/traces",
      "http://169.254.170.2/v2/credentials",
      "http://metadata.google.internal/computeMetadata/v1/",
      "http://metadata.goog/",
      "http://metadata/computeMetadata/v1/",
      "http://100.100.100.200/latest/meta-data/",
      "http://[fd00:ec2::254]/latest/meta-data/",
      "http://[fe80::1]:4318/v1/traces",
      "http://[::ffff:169.254.169.254]/latest/meta-data/",
      "not a url",
    ];
    for (const url of rejected) {
      const res = validateOtlpEndpoint(url);
      expect(res.valid, `expected ${url} to be rejected`).toBe(false);
      expect(res.reason).toBeTruthy();
    }
  });

  it("blocks trailing-dot metadata FQDNs and IPv4-mapped / SIIT IPv4-translated IPv6 metadata hosts", () => {
    const bypassCandidates = [
      "http://METADATA.GOOGLE.INTERNAL./",
      "http://metadata.google.internal./computeMetadata/v1/",
      "http://metadata.google.internal../",
      "http://metadata.goog./",
      "http://metadata./computeMetadata/v1/",
      "http://[::ffff:100.100.100.200]/latest/meta-data/",
      "http://[::ffff:6464:64c8]/latest/meta-data/",
      "http://[0:0:0:0:0:ffff:100.100.100.200]/latest/meta-data/",
      "http://[::ffff:0:100.100.100.200]/latest/meta-data/",
      "http://[::ffff:0:6464:64c8]/latest/meta-data/",
      "http://[::ffff:0:169.254.169.254]/latest/meta-data/",
      "http://[::ffff:0:a9fe:aa02]/latest/meta-data/",
    ];
    for (const url of bypassCandidates) {
      const res = validateOtlpEndpoint(url);
      expect(res.valid, `expected SSRF bypass candidate ${url} to be rejected`).toBe(
        false,
      );
      expect(res.reason).toBeTruthy();
    }
  });

  it("maintains full SSRF parity with backend tracing.py across metadata, unspecified, multicast, NAT64, 6to4, and AWS IPv6 IMDS hosts (CHAL-B-10)", () => {
    const parityBlocked = [
      "http://192.0.0.192/opc/v2/instance/",
      "http://metadata.azure.internal/metadata/instance",
      "http://metadata.aws.internal/latest/meta-data/",
      "http://instance-data/latest/meta-data/",
      "http://instance-data.ec2.internal/latest/meta-data/",
      "http://sub.metadata.google.internal/computeMetadata/v1/",
      "http://sub.metadata.goog/computeMetadata/v1/",
      "http://sub.instance-data.ec2.internal/latest/meta-data/",
      "http://sub.metadata.azure.internal/metadata/instance",
      "http://sub.metadata.aws.internal/latest/meta-data/",
      "http://0.0.0.0:4318/v1/traces",
      "http://[::]:4318/v1/traces",
      "http://[64:ff9b::169.254.169.254]/latest/meta-data/",
      "http://[64:ff9b:1::169.254.169.254]/latest/meta-data/",
      "http://[2002:a9fe:a9fe::1]/latest/meta-data/",
      "http://[2002:6464:64c8::1]/latest/meta-data/",
      "http://[fd00:ec2::1]/latest/meta-data/",
      "http://224.0.0.1:4318/v1/traces",
      "http://[ff02::1]:4318/v1/traces",
    ];
    for (const url of parityBlocked) {
      const res = validateOtlpEndpoint(url);
      expect(res.valid, `expected SSRF parity host ${url} to be rejected`).toBe(false);
      expect(res.reason).toBeTruthy();
    }
  });

  it("blocks compressed 6to4 (2002::) and Teredo (2001::/32) IPv6 SSRF hosts and strips URL fragments (R2-CHAL-B-05)", () => {
    const r2Blocked = [
      "http://[2002::]/",
      "http://[2002::1]/",
      "http://[2001::]/",
      "http://[2001::1]/",
      "http://[2001:0:4136:e378:8000:63bf:5601:5601]/",
      "http://[2001:0000:4136:e378:8000:63bf:5601:5601]/v1/traces",
    ];
    for (const url of r2Blocked) {
      const res = validateOtlpEndpoint(url);
      expect(res.valid, `expected R2 SSRF host ${url} to be rejected`).toBe(false);
      expect(res.reason).toBeTruthy();
    }

    const withFrag = validateOtlpEndpoint(
      "https://otel.example.com/v1/traces?env=prod#api_key=SECRET_FRAG_999",
    );
    expect(withFrag.valid).toBe(true);
    expect(withFrag.normalized).toBe("https://otel.example.com/v1/traces?env=prod");
    expect(withFrag.normalized).not.toContain("#");
    expect(withFrag.normalized).not.toContain("SECRET_FRAG_999");

    // Non-Teredo global IPv6 collector remains allowed
    const globalV6 = validateOtlpEndpoint("https://[2001:4860:4860::8888]/v1/traces#tok=ABC");
    expect(globalV6.valid).toBe(true);
    expect(globalV6.normalized).toBe("https://[2001:4860:4860::8888]/v1/traces");
  });

  it("blocks SIIT unspecified IPv6 ::ffff:0:0:0 variants (R3-CHAL-B-02) and C1 control chars U+0080-U+009F (R3-CHAL-B-03)", () => {
    const siitUnspecified = [
      "http://[::ffff:0:0.0.0.0]/",
      "http://[::ffff:0:0:0]/",
      "http://[0000::ffff:0:0:0]/",
      "https://[::ffff:0:0:0]:4318/v1/traces",
    ];
    for (const url of siitUnspecified) {
      const res = validateOtlpEndpoint(url);
      expect(res.valid, `expected SIIT unspecified IPv6 ${url} to be rejected`).toBe(false);
      expect(res.reason).toBeTruthy();
    }

    const c1ControlUrls = [
      "https://otel.example.com/v1/traces\u0085",
      "\u0085https://otel.example.com/v1/traces",
      "https://otel.example.com/v1/\u0085traces",
      "https://otel.example.com/v1/traces\u0090",
      "https://otel.example.com/v1/traces\u009f",
      "https://otel.example.com/v1/traces\u0080",
    ];
    for (const url of c1ControlUrls) {
      const res = validateOtlpEndpoint(url);
      expect(res.valid, `expected C1 control URL ${JSON.stringify(url)} to be rejected`).toBe(
        false,
      );
      expect(res.reason).toBeTruthy();
      expect(sanitizeTraceUrl(url)).toBeNull();
    }
  });
});

describe("deriveOtelWallPolicy fail-closed invariant", () => {
  const cases: Array<{
    name: string;
    otlp: CuratorOtlpConfigDTO | null;
    expectedPublicDecision: string;
    expectedPublicExported: boolean;
  }> = [
    {
      name: "null config",
      otlp: null,
      expectedPublicDecision: "disabled",
      expectedPublicExported: false,
    },
    {
      name: "disabled with endpoint",
      otlp: {
        enabled: false,
        otlp_endpoint: "https://otel.example.com/v1/traces",
        service_name: "enterprise-context-lake-curator",
        allow_content: false,
        headers: {},
      },
      expectedPublicDecision: "disabled",
      expectedPublicExported: false,
    },
    {
      name: "enabled without endpoint",
      otlp: {
        enabled: true,
        otlp_endpoint: null,
        service_name: "enterprise-context-lake-curator",
        allow_content: true,
        headers: {},
      },
      expectedPublicDecision: "disabled",
      expectedPublicExported: false,
    },
    {
      name: "enabled metadata only",
      otlp: {
        enabled: true,
        otlp_endpoint: "https://otel.example.com/v1/traces",
        service_name: "enterprise-context-lake-curator",
        allow_content: false,
        headers: {},
      },
      expectedPublicDecision: "exported_metadata_only",
      expectedPublicExported: true,
    },
    {
      name: "enabled with content",
      otlp: {
        enabled: true,
        otlp_endpoint: "https://otel.example.com/v1/traces",
        service_name: "enterprise-context-lake-curator",
        allow_content: true,
        headers: {},
      },
      expectedPublicDecision: "exported_with_content",
      expectedPublicExported: true,
    },
  ];

  for (const tc of cases) {
    it(`enforces fail-closed drop on rows 2-5 (${tc.name})`, () => {
      const rows = deriveOtelWallPolicy(tc.otlp);
      expect(rows).toHaveLength(5);

      expect(rows[0].classification).toBe("public_side");
      expect(rows[0].decision).toBe(tc.expectedPublicDecision);
      expect(rows[0].exported).toBe(tc.expectedPublicExported);

      for (const restricted of rows.slice(1)) {
        expect(restricted.exported).toBe(false);
        expect(restricted.decision).toBe("dropped");
      }
      expect(rows.slice(1).map((r) => r.classification)).toEqual([
        "private_side",
        "above_the_wall",
        "unmarked",
        "revoked",
      ]);
    });
  }
});

describe("wall clearance helpers", () => {
  it("computes allowed curator walls per caller clearance", () => {
    expect(getAllowedCuratorWalls(null)).toEqual(["public_side"]);
    expect(getAllowedCuratorWalls(makePrincipal({ wall_side: "public_side" }))).toEqual([
      "public_side",
    ]);
    expect(getAllowedCuratorWalls(makePrincipal({ wall_side: "private_side" }))).toEqual([
      "public_side",
      "private_side",
    ]);
    expect(getAllowedCuratorWalls(makePrincipal({ wall_side: "above_the_wall" }))).toEqual([
      "public_side",
      "private_side",
      "above_the_wall",
    ]);
  });

  it("checks and filters walls deterministically without escalating clearance", () => {
    const pub = makePrincipal({ wall_side: "public_side" });
    expect(isWallAllowedForCaller(pub, "public_side")).toBe(true);
    expect(isWallAllowedForCaller(pub, "private_side")).toBe(false);
    expect(filterAllowedWalls(pub, ["private_side", "public_side", "public_side"])).toEqual([
      "public_side",
    ]);

    const above = makePrincipal({ wall_side: "above_the_wall" });
    expect(filterAllowedWalls(above, ["above_the_wall", "public_side", "private_side"])).toEqual([
      "public_side",
      "private_side",
      "above_the_wall",
    ]);
  });
});

describe("ChangeSet target classification & wall derivation", () => {
  it("classifies hydrated knowledge_item, claim, and subscription ChangeSets", () => {
    expect(
      classifyChangeSetTargetKind({
        items: [
          {
            seq: 1,
            record_type: "knowledge_item",
            op: "update",
            record_id: "kf:skill-crm",
            label: "SKILL.md",
            before_version: 1,
            applied_version: 2,
            rule_id: null,
            after: { knowledge_kind: "skill_procedure" },
          },
        ],
      }),
    ).toBe("skill_procedure");

    expect(
      classifyChangeSetTargetKind({
        items: [
          {
            seq: 1,
            record_type: "knowledge_item",
            op: "update",
            record_id: "kf:dag-snowflake",
            label: "Data Access",
            before_version: 1,
            applied_version: 2,
            rule_id: null,
          },
        ],
      }),
    ).toBe("data_access_guidance");

    expect(
      classifyChangeSetTargetKind({
        items: [
          {
            seq: 1,
            record_type: "knowledge_item",
            op: "update",
            record_id: "kf:dk-credit",
            label: "Credit domain note",
            before_version: 1,
            applied_version: 2,
            rule_id: null,
          },
        ],
      }),
    ).toBe("domain_knowledge");

    expect(
      classifyChangeSetTargetKind({
        items: [
          {
            seq: 1,
            record_type: "claim",
            op: "create",
            record_id: "clm-1",
            label: "Fee claim",
            before_version: null,
            applied_version: 1,
            rule_id: null,
          },
        ],
      }),
    ).toBe("claim");
  });

  it("falls back to title/kind classification when items are omitted", () => {
    expect(
      classifyChangeSetTargetKind({ title: "Patch SKILL.md procedure", kind: "nugget" }),
    ).toBe("skill_procedure");
    expect(
      classifyChangeSetTargetKind({ title: "Update data_access_guidance SQL", kind: "curator" }),
    ).toBe("data_access_guidance");
    expect(
      classifyChangeSetTargetKind({ title: "Refine domain knowledge note", kind: "curator" }),
    ).toBe("domain_knowledge");
    expect(classifyChangeSetTargetKind({ title: "Misc update", kind: "edit" })).toBe("other");
  });

  it("filters ChangeSets by target filter and computes highest wall side", () => {
    const list = [
      { title: "Update SKILL.md", kind: "nugget", items: [] },
      { title: "Update claim fee", kind: "edit", items: [] },
      { title: "Misc", kind: "edit", items: [] },
    ];
    expect(filterChangeSetsByTargetKind(list, "all")).toHaveLength(3);
    expect(filterChangeSetsByTargetKind(list, "skill_procedure")).toHaveLength(1);
    expect(filterChangeSetsByTargetKind(list, "claim")).toHaveLength(1);
    expect(filterChangeSetsByTargetKind(list, "other")).toHaveLength(1);

    expect(
      getChangeSetWallSide({
        items: [
          {
            seq: 1,
            record_type: "claim",
            op: "update",
            record_id: "c1",
            label: "c1",
            before_version: 1,
            applied_version: 2,
            rule_id: null,
            wall_side_after: "public_side",
          },
          {
            seq: 2,
            record_type: "claim",
            op: "update",
            record_id: "c2",
            label: "c2",
            before_version: 1,
            applied_version: 2,
            rule_id: null,
            wall_side_after: "private_side",
          },
        ],
      }),
    ).toBe("private_side");
    expect(getChangeSetWallSide({ items: [] })).toBeNull();
  });
});

describe("formatShortTraceId & badge/label mappers", () => {
  it("formats short and long trace IDs deterministically", () => {
    expect(formatShortTraceId(null)).toBe("");
    expect(formatShortTraceId("  tr_12345  ")).toBe("tr_12345");
    expect(formatShortTraceId("trace_0123456789abcdef9999")).toBe(
      "trace_012345…9999",
    );
  });

  it("returns WCAG AA safe styles and non-empty labels for all enums", () => {
    const kinds: NuggetKind[] = [
      "correction",
      "schema_drift",
      "nuance",
      "conflict",
      "workflow_pattern",
    ];
    for (const k of kinds) {
      const meta = getNuggetKindMeta(k);
      expect(meta.label.length).toBeGreaterThan(0);
      expect(meta.className).not.toContain("#71717A");
    }

    const statuses: NuggetStatus[] = [
      "ingested",
      "proposed",
      "ratified",
      "rejected",
      "archived",
    ];
    for (const s of statuses) {
      const meta = getNuggetStatusMeta(s);
      expect(meta.label.length).toBeGreaterThan(0);
      expect(meta.className).not.toContain("#71717A");
    }

    const platforms: TraceSourcePlatform[] = [
      "langsmith",
      "langfuse",
      "phoenix",
      "braintrust",
      "datadog",
      "otel",
      "local_harness",
      "manual",
      "other",
    ];
    for (const p of platforms) {
      expect(getSourcePlatformLabel(p).length).toBeGreaterThan(0);
    }

    expect(getTargetKindLabel("skill_procedure")).toBe("SKILL.md");
    expect(getTargetKindLabel("data_access_guidance")).toBe("Data Access Guidance");
  });
});
