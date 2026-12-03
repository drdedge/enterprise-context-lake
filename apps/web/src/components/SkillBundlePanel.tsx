import { useEffect, useMemo, useRef, useState } from "react";
import {
  ArrowRight,
  Check,
  Copy,
  Download,
  FileCode2,
  FileText,
  FolderArchive,
  ShieldCheck,
  Terminal,
} from "lucide-react";
import { ApiError, skillsApi } from "../api/client";
import type {
  AuthContextState,
  SkillBundleDTO,
  SkillDetailDTO,
  ViewKey,
} from "../types/api";
import {
  buildFallbackSkillBundle,
  buildFastMcpUriSnippet,
  isZeroCredentialsSkill,
  sanitizeDownloadFilename,
  triggerBlobDownload,
} from "../utils/skillBundle";

export interface SkillBundlePanelProps {
  auth: AuthContextState;
  detail: SkillDetailDTO;
  onNavigateView?: (view: ViewKey) => void;
}

type PlatformTabKey =
  | "claude_code"
  | "cursor"
  | "deepagents"
  | "codex"
  | "fastmcp";

const PLATFORM_TABS: Array<{ key: PlatformTabKey; label: string }> = [
  { key: "claude_code", label: "Claude Code" },
  { key: "cursor", label: "Cursor" },
  { key: "deepagents", label: "DeepAgents" },
  { key: "codex", label: "Codex" },
  { key: "fastmcp", label: "FastMCP URI" },
];

function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  return `${(bytes / 1024).toFixed(1)} KB`;
}

export function SkillBundlePanel({
  auth,
  detail,
  onNavigateView,
}: SkillBundlePanelProps) {
  const [liveBundle, setLiveBundle] = useState<SkillBundleDTO | null>(null);
  const [loadingBundle, setLoadingBundle] = useState(false);
  const [platformTab, setPlatformTab] = useState<PlatformTabKey>("claude_code");
  const [selectedFileIdx, setSelectedFileIdx] = useState(0);
  const [copiedKey, setCopiedKey] = useState<string | null>(null);
  const [downloadingZip, setDownloadingZip] = useState(false);
  const [downloadError, setDownloadError] = useState<string | null>(null);
  const copyTimerRef = useRef<number | null>(null);
  const downloadSeqRef = useRef(0);

  useEffect(() => {
    return () => {
      if (copyTimerRef.current !== null) {
        window.clearTimeout(copyTimerRef.current);
      }
    };
  }, []);

  useEffect(() => {
    let cancelled = false;
    downloadSeqRef.current += 1;
    setLoadingBundle(true);
    setLiveBundle(null);
    setSelectedFileIdx(0);
    setDownloadingZip(false);
    setDownloadError(null);

    skillsApi
      .getBundle(auth, detail.skill_id)
      .then((res) => {
        if (!cancelled) {
          setLiveBundle(res);
          setSelectedFileIdx(0);
        }
      })
      .catch(() => {
        // Silently fall back to deterministic client-side bundle
        if (!cancelled) {
          setLiveBundle(null);
        }
      })
      .finally(() => {
        if (!cancelled) setLoadingBundle(false);
      });

    return () => {
      cancelled = true;
      downloadSeqRef.current += 1;
    };
  }, [
    auth,
    auth.userId,
    auth.actorMode,
    auth.channelMode,
    auth.groupsOverage,
    detail.skill_id,
  ]);

  const fallbackBundle = useMemo(
    () => buildFallbackSkillBundle(detail),
    [detail],
  );
  const bundle = liveBundle ?? fallbackBundle;
  const isLive = liveBundle !== null;
  const zeroCreds = isZeroCredentialsSkill(bundle) || isZeroCredentialsSkill(detail);

  const files = bundle.files.length > 0 ? bundle.files : fallbackBundle.files;
  const activeFile = files[selectedFileIdx] ?? files[0];

  const mcpUrl = useMemo(() => {
    if (typeof window !== "undefined" && window.location?.origin) {
      return `${window.location.origin.replace(/\/+$/, "")}/mcp`;
    }
    return "http://127.0.0.1:8000/mcp";
  }, []);

  const fastMcpSnippet = useMemo(
    () => buildFastMcpUriSnippet(bundle.skill_uri, mcpUrl),
    [bundle.skill_uri, mcpUrl],
  );

  const copyText = async (key: string, text: string) => {
    try {
      if (navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(text);
      }
    } catch {
      // Clipboard unavailable in restricted browser context
    }
    setCopiedKey(key);
    if (copyTimerRef.current !== null) {
      window.clearTimeout(copyTimerRef.current);
    }
    copyTimerRef.current = window.setTimeout(() => {
      setCopiedKey((cur) => (cur === key ? null : cur));
    }, 2000);
  };

  const handleDownloadSkillMd = () => {
    setDownloadError(null);
    triggerBlobDownload(
      bundle.skill_md,
      sanitizeDownloadFilename(bundle.skill_id, "md"),
      "text/markdown;charset=utf-8",
    );
  };

  const handleDownloadZip = async () => {
    const seq = ++downloadSeqRef.current;
    setDownloadingZip(true);
    setDownloadError(null);
    try {
      const { blob, filename } = await skillsApi.downloadBundleZip(
        auth,
        bundle.skill_id,
      );
      if (seq !== downloadSeqRef.current) return;
      triggerBlobDownload(blob, filename, "application/zip");
    } catch (err: unknown) {
      if (seq !== downloadSeqRef.current) return;
      setDownloadError(
        err instanceof ApiError
          ? err.message
          : err instanceof Error
            ? err.message
            : "Failed to download skill ZIP bundle.",
      );
    } finally {
      if (seq === downloadSeqRef.current) {
        setDownloadingZip(false);
      }
    }
  };

  const activeGuide =
    platformTab !== "fastmcp"
      ? bundle.install_guides[platformTab] ??
        fallbackBundle.install_guides[platformTab]
      : null;

  return (
    <div
      data-testid="skill-bundle-panel"
      className="mx-auto max-w-5xl space-y-5"
    >
      {/* 1. Zero-Credentials Trust Callout */}
      <div
        data-testid="zero-creds-callout"
        className="flex flex-wrap items-start justify-between gap-4 rounded-lg border border-[#38BDF8]/25 bg-[#0C2233]/60 p-4"
      >
        <div className="flex min-w-0 flex-1 items-start gap-3">
          <ShieldCheck
            className="mt-0.5 h-5 w-5 shrink-0 text-[#38BDF8]"
            aria-hidden="true"
          />
          <div className="min-w-0 space-y-1">
            <div className="flex flex-wrap items-center gap-2">
              <h3 className="text-sm font-medium text-[#FAFAFA]">
                Zero-Credentials Local Harness Architecture
              </h3>
              {zeroCreds && (
                <span className="rounded border border-[#38BDF8]/35 bg-[#0C2233] px-1.5 py-0.5 font-mono text-[10px] text-[#7DD3FC]">
                  zero_credentials: true
                </span>
              )}
            </div>
            <p className="text-xs leading-relaxed text-[#D4D4D8]">
              Run this skill locally in your own agent harness (Claude Code,
              Cursor, DeepAgents, or Codex) under your existing local
              permissions. Context Lake{" "}
              <strong className="font-medium text-[#FAFAFA]">never</strong>{" "}
              stores or requires Slack, Notion, Snowflake, or GitHub OAuth app
              tokens. Harvested nuggets go through interactive clarification
              before posting to{" "}
              <code className="font-mono text-[#7DD3FC]">
                /api/v1/knowledge/nuggets
              </code>{" "}
              or MCP{" "}
              <code className="font-mono text-[#7DD3FC]">
                flag_knowledge_gap
              </code>
              .
            </p>
          </div>
        </div>

        {onNavigateView && (
          <button
            type="button"
            data-testid="open-nugget-triage-btn"
            onClick={() => onNavigateView("curator")}
            className="inline-flex min-h-8 shrink-0 items-center gap-1.5 rounded-md border border-[#38BDF8]/35 bg-[#111113] px-3 py-1.5 text-xs font-medium text-[#7DD3FC] transition-colors hover:border-[#38BDF8]/60 hover:bg-[#18181B]"
          >
            <span>Open Nugget Triage Queue</span>
            <ArrowRight className="h-3.5 w-3.5" aria-hidden="true" />
          </button>
        )}
      </div>

      {/* 2. Bundle Actions & Metadata Bar */}
      <div
        data-testid="skill-bundle-actions"
        className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-white/[0.08] bg-[#111113] p-4"
      >
        <div className="flex min-w-0 flex-wrap items-center gap-2.5 text-xs">
          <span className="inline-flex items-center gap-1.5 rounded border border-white/[0.08] bg-[#0A0A0B] px-2 py-1 font-mono text-[11px] text-[#E4E4E7]">
            <FileCode2 className="h-3.5 w-3.5 text-[#A1A1AA]" aria-hidden="true" />
            <span className="truncate">{bundle.skill_uri}</span>
          </span>
          <span className="font-mono text-[11px] text-[#94949E] tabular-nums">
            {files.length} {files.length === 1 ? "file" : "files"}
          </span>
          <span
            className={`rounded border px-2 py-0.5 font-mono text-[10px] ${
              isLive
                ? "border-[#34D399]/35 bg-[#0A221A] text-[#6EE7B7]"
                : "border-white/[0.1] bg-[#18181B] text-[#94949E]"
            }`}
          >
            {loadingBundle
              ? "Loading Bundle…"
              : isLive
                ? "Live Bundle"
                : "Offline Fallback"}
          </span>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            data-testid="copy-skill-md-btn"
            onClick={() => void copyText("skill-md", bundle.skill_md)}
            className="inline-flex min-h-8 items-center gap-1.5 rounded-md border border-white/[0.12] bg-[#18181B] px-3 py-1.5 text-xs font-medium text-[#FAFAFA] transition-colors hover:bg-[#202024]"
          >
            {copiedKey === "skill-md" ? (
              <Check className="h-3.5 w-3.5 text-[#34D399]" aria-hidden="true" />
            ) : (
              <Copy className="h-3.5 w-3.5 text-[#A1A1AA]" aria-hidden="true" />
            )}
            <span>{copiedKey === "skill-md" ? "Copied" : "Copy SKILL.md"}</span>
          </button>

          <button
            type="button"
            data-testid="download-skill-md-btn"
            onClick={handleDownloadSkillMd}
            className="inline-flex min-h-8 items-center gap-1.5 rounded-md border border-white/[0.12] bg-[#18181B] px-3 py-1.5 text-xs font-medium text-[#FAFAFA] transition-colors hover:bg-[#202024]"
          >
            <Download className="h-3.5 w-3.5 text-[#A1A1AA]" aria-hidden="true" />
            <span>Download SKILL.md</span>
          </button>

          <button
            type="button"
            data-testid="download-skill-zip-btn"
            disabled={downloadingZip}
            onClick={() => void handleDownloadZip()}
            className="inline-flex min-h-8 items-center gap-1.5 rounded-md bg-[#FAFAFA] px-3 py-1.5 text-xs font-medium text-[#0A0A0B] transition-colors hover:bg-[#E4E4E7] disabled:opacity-50"
          >
            <FolderArchive className="h-3.5 w-3.5" aria-hidden="true" />
            <span>
              {downloadingZip ? "Downloading…" : "Download ZIP Bundle"}
            </span>
          </button>
        </div>
      </div>

      {downloadError && (
        <div
          role="alert"
          className="rounded-lg border border-[#F43F5E]/40 bg-[#2A1219] px-4 py-2.5 text-xs text-[#FDA4AF]"
        >
          {downloadError}
        </div>
      )}

      {/* 3. Platform Install Tabs */}
      <div
        data-testid="harness-install-tabs"
        className="overflow-hidden rounded-lg border border-white/[0.08] bg-[#111113]"
      >
        <div
          role="tablist"
          aria-label="Harness installation platforms"
          className="flex items-center gap-1 overflow-x-auto border-b border-white/[0.08] bg-[#0C0C0E] px-3 pt-2"
        >
          {PLATFORM_TABS.map((tab) => {
            const active = platformTab === tab.key;
            return (
              <button
                key={tab.key}
                type="button"
                role="tab"
                id={`install-tab-${tab.key}`}
                aria-selected={active}
                aria-controls={`install-panel-${tab.key}`}
                data-testid={`install-platform-${tab.key}`}
                onClick={() => setPlatformTab(tab.key)}
                className={`relative shrink-0 whitespace-nowrap rounded-t px-3 py-2 text-xs font-medium transition-colors ${
                  active
                    ? "bg-[#111113] text-[#FAFAFA]"
                    : "text-[#94949E] hover:text-[#E4E4E7]"
                }`}
              >
                {tab.label}
                {active && (
                  <span
                    className="absolute inset-x-0 bottom-0 h-[1.5px] bg-[#FAFAFA]"
                    aria-hidden="true"
                  />
                )}
              </button>
            );
          })}
        </div>

        <div
          role="tabpanel"
          id={`install-panel-${platformTab}`}
          aria-labelledby={`install-tab-${platformTab}`}
          className="space-y-4 p-4"
        >
          {platformTab === "fastmcp" ? (
            <>
              <div className="flex flex-wrap items-center justify-between gap-2 rounded border border-white/[0.08] bg-[#0A0A0B] px-3 py-2">
                <div className="min-w-0 text-xs">
                  <span className="text-[#94949E]">Native Skill URI: </span>
                  <code className="font-mono text-[#7DD3FC] break-all">
                    {bundle.skill_uri}
                  </code>
                </div>
                <button
                  type="button"
                  data-testid="copy-fastmcp-uri-btn"
                  onClick={() => void copyText("fastmcp-uri", bundle.skill_uri)}
                  className="inline-flex min-h-7 shrink-0 items-center gap-1 rounded border border-white/[0.12] bg-[#18181B] px-2.5 py-1 text-[11px] font-medium text-[#FAFAFA] hover:bg-[#202024]"
                >
                  {copiedKey === "fastmcp-uri" ? (
                    <Check className="h-3 w-3 text-[#34D399]" aria-hidden="true" />
                  ) : (
                    <Copy className="h-3 w-3 text-[#A1A1AA]" aria-hidden="true" />
                  )}
                  <span>
                    {copiedKey === "fastmcp-uri" ? "Copied" : "Copy URI"}
                  </span>
                </button>
              </div>

              <div className="space-y-1.5">
                <div className="flex items-center justify-between gap-2">
                  <span className="inline-flex items-center gap-1.5 text-xs font-medium text-[#A1A1AA]">
                    <Terminal className="h-3.5 w-3.5" aria-hidden="true" />
                    FastMCP 4.2.6 Client (`SkillsClientExtension`)
                  </span>
                  <button
                    type="button"
                    data-testid="copy-fastmcp-snippet-btn"
                    onClick={() =>
                      void copyText("fastmcp-snippet", fastMcpSnippet)
                    }
                    className="inline-flex min-h-7 items-center gap-1 rounded border border-white/[0.12] bg-[#18181B] px-2.5 py-1 text-[11px] font-medium text-[#FAFAFA] hover:bg-[#202024]"
                  >
                    {copiedKey === "fastmcp-snippet" ? (
                      <Check
                        className="h-3 w-3 text-[#34D399]"
                        aria-hidden="true"
                      />
                    ) : (
                      <Copy
                        className="h-3 w-3 text-[#A1A1AA]"
                        aria-hidden="true"
                      />
                    )}
                    <span>
                      {copiedKey === "fastmcp-snippet"
                        ? "Copied"
                        : "Copy Snippet"}
                    </span>
                  </button>
                </div>
                <pre className="overflow-x-auto rounded border border-white/[0.08] bg-[#0A0A0B] p-3 font-mono text-xs leading-relaxed text-[#E4E4E7]">
                  {fastMcpSnippet}
                </pre>
              </div>
            </>
          ) : (
            activeGuide && (
              <>
                <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
                  <div>
                    <span className="text-[#94949E]">Target Path: </span>
                    <code className="rounded bg-[#0A0A0B] px-1.5 py-0.5 font-mono text-[#E4E4E7]">
                      {activeGuide.target_path}
                    </code>
                  </div>
                  <span className="font-mono text-[11px] text-[#94949E]">
                    {activeGuide.title}
                  </span>
                </div>

                {/* Install Commands */}
                <div className="space-y-1.5">
                  <div className="flex items-center justify-between gap-2">
                    <span className="inline-flex items-center gap-1.5 text-xs font-medium text-[#A1A1AA]">
                      <Terminal className="h-3.5 w-3.5" aria-hidden="true" />
                      Install Commands
                    </span>
                    <button
                      type="button"
                      data-testid="copy-install-commands-btn"
                      onClick={() =>
                        void copyText(
                          `cmd-${platformTab}`,
                          activeGuide.commands.join("\n"),
                        )
                      }
                      className="inline-flex min-h-7 items-center gap-1 rounded border border-white/[0.12] bg-[#18181B] px-2.5 py-1 text-[11px] font-medium text-[#FAFAFA] hover:bg-[#202024]"
                    >
                      {copiedKey === `cmd-${platformTab}` ? (
                        <Check
                          className="h-3 w-3 text-[#34D399]"
                          aria-hidden="true"
                        />
                      ) : (
                        <Copy
                          className="h-3 w-3 text-[#A1A1AA]"
                          aria-hidden="true"
                        />
                      )}
                      <span>
                        {copiedKey === `cmd-${platformTab}`
                          ? "Copied"
                          : "Copy Commands"}
                      </span>
                    </button>
                  </div>
                  <pre className="overflow-x-auto rounded border border-white/[0.08] bg-[#0A0A0B] p-3 font-mono text-xs leading-relaxed text-[#E4E4E7]">
                    {activeGuide.commands.join("\n")}
                  </pre>
                </div>

                {/* MCP / Harness Config Snippet */}
                <div className="space-y-1.5">
                  <div className="flex items-center justify-between gap-2">
                    <span className="inline-flex items-center gap-1.5 text-xs font-medium text-[#A1A1AA]">
                      <FileCode2 className="h-3.5 w-3.5" aria-hidden="true" />
                      MCP / Harness Config Snippet
                    </span>
                    <button
                      type="button"
                      data-testid="copy-install-config-btn"
                      onClick={() =>
                        void copyText(
                          `cfg-${platformTab}`,
                          activeGuide.config_snippet,
                        )
                      }
                      className="inline-flex min-h-7 items-center gap-1 rounded border border-white/[0.12] bg-[#18181B] px-2.5 py-1 text-[11px] font-medium text-[#FAFAFA] hover:bg-[#202024]"
                    >
                      {copiedKey === `cfg-${platformTab}` ? (
                        <Check
                          className="h-3 w-3 text-[#34D399]"
                          aria-hidden="true"
                        />
                      ) : (
                        <Copy
                          className="h-3 w-3 text-[#A1A1AA]"
                          aria-hidden="true"
                        />
                      )}
                      <span>
                        {copiedKey === `cfg-${platformTab}`
                          ? "Copied"
                          : "Copy Config"}
                      </span>
                    </button>
                  </div>
                  <pre className="overflow-x-auto rounded border border-white/[0.08] bg-[#0A0A0B] p-3 font-mono text-xs leading-relaxed text-[#E4E4E7]">
                    {activeGuide.config_snippet}
                  </pre>
                </div>
              </>
            )
          )}
        </div>
      </div>

      {/* 4. Companion Files Preview Switcher */}
      <div
        data-testid="bundle-files-preview"
        className="overflow-hidden rounded-lg border border-white/[0.08] bg-[#111113]"
      >
        <div className="flex items-center justify-between border-b border-white/[0.08] bg-[#0C0C0E] px-4 py-2.5">
          <span className="inline-flex items-center gap-1.5 text-xs font-medium text-[#FAFAFA]">
            <FileText className="h-3.5 w-3.5 text-[#A1A1AA]" aria-hidden="true" />
            Bundle Manifest &amp; Companion Files
          </span>
          <span className="font-mono text-[11px] text-[#94949E] tabular-nums">
            LF-normalized · {files.length}{" "}
            {files.length === 1 ? "file" : "files"}
          </span>
        </div>

        <div className="grid grid-cols-1 lg:grid-cols-[260px_minmax(0,1fr)]">
          {/* File list */}
          <div className="border-b border-white/[0.08] p-2 lg:border-b-0 lg:border-r">
            <div className="space-y-1">
              {files.map((file, idx) => {
                const selected = idx === selectedFileIdx;
                return (
                  <button
                    key={file.path}
                    type="button"
                    data-testid={`bundle-file-${idx}`}
                    onClick={() => setSelectedFileIdx(idx)}
                    className={`w-full rounded-md px-2.5 py-2 text-left transition-colors ${
                      selected
                        ? "bg-white/[0.08] text-[#FAFAFA]"
                        : "text-[#A1A1AA] hover:bg-white/[0.04] hover:text-[#F4F4F5]"
                    }`}
                  >
                    <div className="truncate font-mono text-xs font-medium">
                      {file.path}
                    </div>
                    <div className="mt-0.5 flex items-center justify-between gap-2 font-mono text-[10px] text-[#94949E] tabular-nums">
                      <span>{formatBytes(file.bytes)}</span>
                      <span className="truncate">
                        sha:{file.sha256.slice(0, 10)}
                      </span>
                    </div>
                  </button>
                );
              })}
            </div>
          </div>

          {/* Active File Preview */}
          <div className="flex min-w-0 flex-col">
            {activeFile && (
              <>
                <div className="flex flex-wrap items-center justify-between gap-2 border-b border-white/[0.06] px-4 py-2">
                  <div className="flex min-w-0 items-center gap-2 font-mono text-[11px]">
                    <span className="truncate text-[#FAFAFA]">
                      {activeFile.path}
                    </span>
                    <span className="shrink-0 text-[#94949E] tabular-nums">
                      {formatBytes(activeFile.bytes)}
                    </span>
                    <span className="shrink-0 text-[#94949E]">
                      sha256:{activeFile.sha256.slice(0, 12)}
                    </span>
                  </div>
                  <button
                    type="button"
                    data-testid="copy-active-file-btn"
                    onClick={() =>
                      void copyText(`file-${activeFile.path}`, activeFile.content)
                    }
                    className="inline-flex min-h-7 shrink-0 items-center gap-1 rounded border border-white/[0.12] bg-[#18181B] px-2.5 py-1 text-[11px] font-medium text-[#FAFAFA] hover:bg-[#202024]"
                  >
                    {copiedKey === `file-${activeFile.path}` ? (
                      <Check
                        className="h-3 w-3 text-[#34D399]"
                        aria-hidden="true"
                      />
                    ) : (
                      <Copy
                        className="h-3 w-3 text-[#A1A1AA]"
                        aria-hidden="true"
                      />
                    )}
                    <span>
                      {copiedKey === `file-${activeFile.path}`
                        ? "Copied"
                        : "Copy File"}
                    </span>
                  </button>
                </div>
                <pre className="max-h-[28rem] overflow-auto p-4 font-mono text-xs leading-relaxed text-[#E4E4E7] whitespace-pre-wrap break-words">
                  {activeFile.content}
                </pre>
              </>
            )}
          </div>
        </div>
      </div>
    </div>
  );
}
