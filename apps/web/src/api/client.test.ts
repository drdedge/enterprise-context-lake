import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  ApiError,
  api,
  curatorApi,
  isPendingApproval,
  nuggetsApi,
  skillsApi,
  versionsApi,
} from "./client";
import type { AuthContextState } from "../types/api";

const originalFetch = globalThis.fetch;
let fetchMock: ReturnType<typeof vi.fn>;

const STEWARD_AUTH: AuthContextState = {
  userId: "user:fund-steward",
  actorMode: "obo",
  channelMode: "direct",
  groupsOverage: false,
};

const OVERAGE_AUTH: AuthContextState = {
  userId: "user:overage-director",
  actorMode: "service",
  channelMode: "shared",
  groupsOverage: true,
};

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

describe("api/client", () => {
  beforeEach(() => {
    fetchMock = vi.fn();
    globalThis.fetch = fetchMock as unknown as typeof fetch;
  });

  afterEach(() => {
    globalThis.fetch = originalFetch;
    vi.restoreAllMocks();
  });

  describe("auth headers and X-Change-Source propagation", () => {
    it("sends X-Mock-* headers and Content-Type on JSON requests", async () => {
      fetchMock.mockResolvedValueOnce(jsonResponse({ user_id: "user:overage-director" }));
      await api.getMe(OVERAGE_AUTH);

      expect(fetchMock).toHaveBeenCalledTimes(1);
      const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
      expect(url).toBe("/api/v1/me");
      expect(init.headers).toEqual({
        "X-Mock-User": "user:overage-director",
        "X-Mock-Actor-Mode": "service",
        "X-Mock-Channel-Mode": "shared",
        "X-Mock-Groups-Overage": "true",
        "Content-Type": "application/json",
      });
    });

    it("attaches X-Change-Source: ui on versionsApi.approve/reject/revert", async () => {
      fetchMock
        .mockResolvedValueOnce(jsonResponse({ change_set: { change_id: "chg-1" } }))
        .mockResolvedValueOnce(jsonResponse({ change_set: { change_id: "chg-2" } }))
        .mockResolvedValueOnce(jsonResponse({ change_set: { change_id: "chg-3" } }));

      await versionsApi.approve(STEWARD_AUTH, "chg-1", "Verified");
      await versionsApi.reject(STEWARD_AUTH, "chg-2", "Out of scope");
      await versionsApi.revert(STEWARD_AUTH, "chg-3", "Rollback");

      expect(fetchMock).toHaveBeenCalledTimes(3);
      for (let i = 0; i < 3; i++) {
        const [, init] = fetchMock.mock.calls[i] as [string, RequestInit];
        expect((init.headers as Record<string, string>)["X-Change-Source"]).toBe("ui");
      }
      expect(fetchMock.mock.calls[0][0]).toBe("/api/v1/change-sets/chg-1/approve");
      expect(fetchMock.mock.calls[1][0]).toBe("/api/v1/change-sets/chg-2/reject");
      expect(fetchMock.mock.calls[2][0]).toBe("/api/v1/change-sets/chg-3/revert");
    });

    it("propagates X-Change-Source: skill on skillsApi.subscribe", async () => {
      fetchMock.mockResolvedValueOnce(
        jsonResponse({ status: "proposed", pending_approval: true, change_id: "chg-10" }, 202),
      );
      const res = await skillsApi.subscribe(
        STEWARD_AUTH,
        "crm-fund-mapping",
        {
          target_type: "entity",
          target_id: "ent-1",
          rationale: "Need fund mapping",
        },
        "skill",
      );

      expect(res.pending_approval).toBe(true);
      expect(res.change_id).toBe("chg-10");
      const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
      expect(url).toBe("/api/v1/skills/crm-fund-mapping/subscriptions");
      expect((init.headers as Record<string, string>)["X-Change-Source"]).toBe("skill");
    });
  });

  describe("versionsApi.listChangeSets", () => {
    it("serializes query params and omits undefined/empty params", async () => {
      fetchMock
        .mockResolvedValueOnce(jsonResponse({ change_sets: [] }))
        .mockResolvedValueOnce(jsonResponse({ change_sets: [] }));

      await versionsApi.listChangeSets(STEWARD_AUTH, {
        status: ["proposed", "merged"],
        include_direct: false,
        limit: 50,
      });
      await versionsApi.listChangeSets(STEWARD_AUTH, {});

      expect(fetchMock.mock.calls[0][0]).toBe(
        "/api/v1/change-sets?status=proposed%2Cmerged&include_direct=false&limit=50",
      );
      expect(fetchMock.mock.calls[1][0]).toBe("/api/v1/change-sets");
    });
  });

  describe("nuggetsApi", () => {
    it("covers listNuggets, ingestNugget, getNugget, proposeNugget, and triageNugget", async () => {
      fetchMock
        .mockResolvedValueOnce(jsonResponse({ nuggets: [], total: 0, counts_by_status: {} }))
        .mockResolvedValueOnce(jsonResponse({ nugget: { nugget_id: "nug-1" }, change_set: null, change_id: null, receipt_id: "rcpt-1", data_epoch: 2 }, 201))
        .mockResolvedValueOnce(jsonResponse({ nugget: { nugget_id: "nug:1/2" }, change_set: null }))
        .mockResolvedValueOnce(jsonResponse({ nugget: { nugget_id: "nug-1" }, change_set: { change_id: "chg-1" }, change_id: "chg-1", data_epoch: 3 }, 201))
        .mockResolvedValueOnce(jsonResponse({ nugget: { nugget_id: "nug-1" }, change_set: null, data_epoch: 4 }));

      await nuggetsApi.listNuggets(STEWARD_AUTH, {
        status: "proposed",
        kind: "correction",
        skill_id: "crm-fund-mapping",
        source_platform: "langsmith",
        wall_side: "public_side",
        limit: 50,
      });
      expect(fetchMock.mock.calls[0][0]).toBe(
        "/api/v1/knowledge/nuggets?status=proposed&kind=correction&skill_id=crm-fund-mapping&source_platform=langsmith&wall_side=public_side&limit=50",
      );

      await nuggetsApi.ingestNugget(STEWARD_AUTH, {
        kind: "correction",
        snippet_excerpt: "Fee schedule updated",
        suggested_fix: "Update fee tier to 1.5%",
        auto_propose: true,
      });
      const [ingestUrl, ingestInit] = fetchMock.mock.calls[1] as [string, RequestInit];
      expect(ingestUrl).toBe("/api/v1/knowledge/nuggets");
      expect(ingestInit.method).toBe("POST");
      expect((ingestInit.headers as Record<string, string>)["X-Change-Source"]).toBe("ui");
      expect(JSON.parse(String(ingestInit.body))).toMatchObject({
        kind: "correction",
        auto_propose: true,
      });

      await nuggetsApi.getNugget(STEWARD_AUTH, "nug:1/2");
      expect(fetchMock.mock.calls[2][0]).toBe("/api/v1/knowledge/nuggets/nug%3A1%2F2");

      await nuggetsApi.proposeNugget(STEWARD_AUTH, "nug-1");
      const [propUrl, propInit] = fetchMock.mock.calls[3] as [string, RequestInit];
      expect(propUrl).toBe("/api/v1/knowledge/nuggets/nug-1/propose");
      expect(propInit.method).toBe("POST");
      expect((propInit.headers as Record<string, string>)["X-Change-Source"]).toBe("ui");

      await nuggetsApi.triageNugget(STEWARD_AUTH, "nug-1", {
        action: "approve",
        comment: "LGTM",
      });
      const [triageUrl, triageInit] = fetchMock.mock.calls[4] as [string, RequestInit];
      expect(triageUrl).toBe("/api/v1/knowledge/nuggets/nug-1/triage");
      expect(triageInit.method).toBe("POST");
      expect((triageInit.headers as Record<string, string>)["X-Change-Source"]).toBe("ui");
      expect(JSON.parse(String(triageInit.body))).toEqual({
        action: "approve",
        comment: "LGTM",
      });
    });
  });

  describe("curatorApi", () => {
    it("covers getConfig, updateConfig, getStatus, runCurator, and listPatches", async () => {
      fetchMock
        .mockResolvedValueOnce(jsonResponse({ config: {}, scheduler: {}, otel_sink: {} }))
        .mockResolvedValueOnce(jsonResponse({ config: {}, scheduler: {}, otel_sink: {} }))
        .mockResolvedValueOnce(jsonResponse({ scheduler: {}, otel_sink: {}, enabled: false }))
        .mockResolvedValueOnce(jsonResponse({ staleness_report: {}, created_patches: [], created_change_sets: [], processed_nugget_ids: [], passes: [] }))
        .mockResolvedValueOnce(jsonResponse({ patches: [] }))
        .mockResolvedValueOnce(jsonResponse({ patches: [] }));

      await curatorApi.getConfig(STEWARD_AUTH);
      expect(fetchMock.mock.calls[0][0]).toBe("/api/v1/curator/config");

      await curatorApi.updateConfig(STEWARD_AUTH, {
        enabled: true,
        interval_minutes: 30,
      });
      const [putUrl, putInit] = fetchMock.mock.calls[1] as [string, RequestInit];
      expect(putUrl).toBe("/api/v1/curator/config");
      expect(putInit.method).toBe("PUT");
      expect(JSON.parse(String(putInit.body))).toEqual({
        enabled: true,
        interval_minutes: 30,
      });

      await curatorApi.getStatus(STEWARD_AUTH);
      expect(fetchMock.mock.calls[2][0]).toBe("/api/v1/curator/status");

      await curatorApi.runCurator(STEWARD_AUTH, {
        wall_side: "public_side",
        create_change_sets: true,
      });
      const [runUrl, runInit] = fetchMock.mock.calls[3] as [string, RequestInit];
      expect(runUrl).toBe("/api/v1/curator/run");
      expect(runInit.method).toBe("POST");
      expect(JSON.parse(String(runInit.body))).toEqual({
        wall_side: "public_side",
        create_change_sets: true,
      });

      await curatorApi.listPatches(STEWARD_AUTH, "pending_steward_review");
      expect(fetchMock.mock.calls[4][0]).toBe(
        "/api/v1/curator/patches?status=pending_steward_review",
      );

      await curatorApi.listPatches(STEWARD_AUTH);
      expect(fetchMock.mock.calls[5][0]).toBe("/api/v1/curator/patches");
    });
  });

  describe("skillsApi bundle & ZIP download", () => {
    it("fetches JSON bundle and ZIP URL with auth headers", async () => {
      fetchMock.mockResolvedValueOnce(
        jsonResponse({ skill_id: "knowledge-harvester", zero_credentials: true }),
      );
      const bundle = await skillsApi.getBundle(STEWARD_AUTH, "knowledge-harvester");
      expect(bundle.skill_id).toBe("knowledge-harvester");
      expect(fetchMock.mock.calls[0][0]).toBe(
        "/api/v1/skills/knowledge-harvester/bundle?format=json",
      );
      expect(skillsApi.getBundleZipUrl("knowledge-harvester")).toBe(
        "/api/v1/skills/knowledge-harvester/bundle?format=zip",
      );
    });

    it("downloads ZIP blob with auth + Accept header and sanitizes Content-Disposition filename", async () => {
      const zipBytes = new Uint8Array([0x50, 0x4b, 0x03, 0x04, 0x14, 0x00]);
      fetchMock.mockResolvedValueOnce(
        new Response(zipBytes, {
          status: 200,
          headers: {
            "Content-Type": "application/zip",
            "Content-Disposition": 'attachment; filename="../../evil/knowledge-harvester-skill.zip"',
          },
        }),
      );

      const { blob, filename } = await skillsApi.downloadBundleZip(
        STEWARD_AUTH,
        "knowledge-harvester",
      );

      const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
      expect(url).toBe("/api/v1/skills/knowledge-harvester/bundle?format=zip");
      expect((init.headers as Record<string, string>)["Accept"]).toBe("application/zip");
      expect((init.headers as Record<string, string>)["X-Mock-User"]).toBe("user:fund-steward");
      expect(filename).toBe("knowledge-harvester-skill.zip");
      expect(filename).not.toContain("..");
      expect(filename).not.toContain("/");

      const buf = new Uint8Array(await blob.arrayBuffer());
      expect(Array.from(buf)).toEqual([0x50, 0x4b, 0x03, 0x04, 0x14, 0x00]);
    });

    it("always forces .zip extension against non-ZIP Content-Disposition spoofing", async () => {
      const cases = [
        { header: 'attachment; filename="payload.html"', expected: "payload-html.zip" },
        { header: 'attachment; filename="evil.exe"', expected: "evil-exe.zip" },
        {
          header: 'attachment; filename="knowledge-harvester-skill.zip"',
          expected: "knowledge-harvester-skill.zip",
        },
        {
          header: 'attachment; filename=".zip"',
          expected: "knowledge-harvester-skill.zip",
        },
      ];

      for (const tc of cases) {
        fetchMock.mockResolvedValueOnce(
          new Response(new Uint8Array([0x50, 0x4b]), {
            status: 200,
            headers: {
              "Content-Type": "application/zip",
              "Content-Disposition": tc.header,
            },
          }),
        );
        const { filename } = await skillsApi.downloadBundleZip(
          STEWARD_AUTH,
          "knowledge-harvester",
        );
        expect(filename).toBe(tc.expected);
        expect(filename.endsWith(".zip")).toBe(true);
      }
    });

    it("throws ApiError when downloadBundleZip receives 404 JSON error", async () => {
      fetchMock.mockResolvedValueOnce(
        jsonResponse(
          { error: { code: "not_found", message: "Skill not found" } },
          404,
        ),
      );

      await expect(
        skillsApi.downloadBundleZip(STEWARD_AUTH, "private-skill"),
      ).rejects.toMatchObject({
        name: "ApiError",
        status: 404,
        code: "not_found",
        message: "Skill not found",
      });
    });
  });

  describe("202 pending_approval and HTTP error propagation", () => {
    it("throws pending_approval ApiError on 202 when allow202 is not set", async () => {
      fetchMock.mockResolvedValueOnce(
        jsonResponse(
          {
            pending_approval: {
              change_id: "chg-9",
              message: "Queued for steward review",
            },
          },
          202,
        ),
      );

      let caught: unknown;
      try {
        await api.createClaim(STEWARD_AUTH, {
          subject_canonical_key: "fund:apex-ii",
          predicate: "fee_rate",
          object_value: "1.5%",
          scope_type: "fund",
          scope_id: "fund:apex-ii",
          epistemic_status: "approved",
          source_system: "ui",
        });
      } catch (err) {
        caught = err;
      }

      expect(isPendingApproval(caught)).toBe(true);
      expect(caught).toBeInstanceOf(ApiError);
      expect((caught as ApiError).status).toBe(202);
      expect((caught as ApiError).message).toBe("Queued for steward review");
    });

    it("propagates structured 403, FastAPI detail 404, and non-JSON 502 errors", async () => {
      fetchMock
        .mockResolvedValueOnce(
          jsonResponse(
            { error: { code: "forbidden", message: "Steward role required" } },
            403,
          ),
        )
        .mockResolvedValueOnce(jsonResponse({ detail: "Skill not found" }, 404))
        .mockResolvedValueOnce(new Response("Bad Gateway", { status: 502 }));

      await expect(curatorApi.updateConfig(STEWARD_AUTH, {})).rejects.toMatchObject({
        status: 403,
        code: "forbidden",
        message: "Steward role required",
      });

      await expect(skillsApi.getSkill(STEWARD_AUTH, "missing")).rejects.toMatchObject({
        status: 404,
        code: "http_error",
        message: "Skill not found",
      });

      await expect(curatorApi.getStatus(STEWARD_AUTH)).rejects.toMatchObject({
        status: 502,
        code: "http_error",
        message: "HTTP 502",
      });
    });

    it("formats FastAPI 422 array detail payloads cleanly without [object Object]", async () => {
      fetchMock
        .mockResolvedValueOnce(
          jsonResponse(
            {
              detail: [
                { loc: ["body", "kind"], msg: "field required" },
                { loc: ["body", "suggested_fix"], msg: "Input should be a valid string" },
              ],
            },
            422,
          ),
        )
        .mockResolvedValueOnce(
          jsonResponse(
            {
              detail: [{ loc: ["path", "skill_id"], msg: "invalid skill id" }],
            },
            422,
          ),
        );

      await expect(
        nuggetsApi.ingestNugget(STEWARD_AUTH, {
          kind: "correction",
          snippet_excerpt: "bad",
          suggested_fix: "fix",
        }),
      ).rejects.toMatchObject({
        name: "ApiError",
        status: 422,
        message: "body.kind: field required; body.suggested_fix: Input should be a valid string",
      });

      await expect(
        skillsApi.downloadBundleZip(STEWARD_AUTH, "bad-id"),
      ).rejects.toMatchObject({
        name: "ApiError",
        status: 422,
        message: "path.skill_id: invalid skill id",
      });
    });

    it("guards non-string error.code, non-string error.message, and non-object JSON error bodies cleanly", async () => {
      fetchMock
        .mockResolvedValueOnce(
          jsonResponse(
            { error: { code: "bad_payload", message: { nested: "obj" } } },
            400,
          ),
        )
        .mockResolvedValueOnce(
          jsonResponse(
            {
              error: { code: 123, message: ["not-a-string"] },
              detail: "Readable fallback",
            },
            422,
          ),
        )
        .mockResolvedValueOnce(
          jsonResponse(
            { error: { code: "zip_fail", message: { reason: "boom" } } },
            500,
          ),
        )
        .mockResolvedValueOnce(
          jsonResponse(
            { error: { code: "  ", message: "   " }, detail: "Bad bundle request" },
            400,
          ),
        )
        .mockResolvedValueOnce(jsonResponse(null, 500))
        .mockResolvedValueOnce(jsonResponse([], 500));

      await expect(curatorApi.updateConfig(STEWARD_AUTH, {})).rejects.toMatchObject({
        name: "ApiError",
        status: 400,
        code: "bad_payload",
        message: "HTTP 400",
      });

      await expect(curatorApi.updateConfig(STEWARD_AUTH, {})).rejects.toMatchObject({
        name: "ApiError",
        status: 422,
        code: "http_error",
        message: "Readable fallback",
      });

      await expect(
        skillsApi.downloadBundleZip(STEWARD_AUTH, "knowledge-harvester"),
      ).rejects.toMatchObject({
        name: "ApiError",
        status: 500,
        code: "zip_fail",
        message: "HTTP 500",
      });

      await expect(
        skillsApi.downloadBundleZip(STEWARD_AUTH, "knowledge-harvester"),
      ).rejects.toMatchObject({
        name: "ApiError",
        status: 400,
        code: "http_error",
        message: "Bad bundle request",
      });

      await expect(curatorApi.getStatus(STEWARD_AUTH)).rejects.toMatchObject({
        name: "ApiError",
        status: 500,
        code: "http_error",
        message: "HTTP 500",
      });

      await expect(curatorApi.getStatus(STEWARD_AUTH)).rejects.toMatchObject({
        name: "ApiError",
        status: 500,
        code: "http_error",
        message: "HTTP 500",
      });
    });
  });
});
