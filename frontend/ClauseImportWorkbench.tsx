"use client";

import Link from "next/link";
import { useCallback, useEffect, useMemo, useState } from "react";
import {
  ArrowLeft,
  ChevronDown,
  FileUp,
  RefreshCw,
  ShieldCheck,
} from "lucide-react";
import { apiFetch } from "@/lib/api";
import MessageMarkdown from "@/components/chat/MessageMarkdown";
import type {
  ClauseImportItem,
  ClauseImportJob,
  ClauseImportMessage,
} from "@/lib/types";

const EXTENSION_BASE = "/extensions/agentd-insurance-clauses";
const POLL_MS = 3000;
const CLAUSE_CATEGORIES = ["企业财产险", "工程险", "责任险", "其他"];

type ReviewFilter = "all" | "importable" | "duplicate" | "confirm" | "fix";

export default function ClauseImportWorkbench() {
  const [jobs, setJobs] = useState<ClauseImportJob[]>([]);
  const [selectedJobId, setSelectedJobId] = useState<string | null>(null);
  const [job, setJob] = useState<ClauseImportJob | null>(null);
  const [items, setItems] = useState<ClauseImportItem[]>([]);
  const [messages, setMessages] = useState<ClauseImportMessage[]>([]);
  const [selectedIds, setSelectedIds] = useState<string[]>([]);
  const [focusedItemId, setFocusedItemId] = useState<string | null>(null);
  const [files, setFiles] = useState<FileList | null>(null);
  const [filter, setFilter] = useState<ReviewFilter>("all");
  const [showHistory, setShowHistory] = useState(false);
  const [showDebugLog, setShowDebugLog] = useState(false);
  const [bulkEditOpen, setBulkEditOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const readOnly = job?.status === "committed";
  const canRestart = !!job && ["uploaded", "waiting_user", "extraction_failed", "artifact_invalid"].includes(job.status);
  const canRetryIngest = !!job && ["artifact_invalid", "extraction_failed", "partial_artifacts_ready"].includes(job.status);
  const summary = useMemo(() => getImportSummary(items), [items]);
  const focusedItem = useMemo(
    () => items.find((item) => item.id === focusedItemId) || items[0] || null,
    [focusedItemId, items],
  );
  const visibleItems = useMemo(
    () => items.filter((item) => itemMatchesFilter(item, filter)),
    [filter, items],
  );
  const selectedItems = useMemo(
    () => items.filter((item) => selectedIds.includes(item.id)),
    [items, selectedIds],
  );
  const selectedImportableCount = selectedItems.filter(canAutoImport).length;
  const selectedSkipCount = selectedItems.length - selectedImportableCount;
  const importDisabledReason = getImportDisabledReason(selectedItems, busy, readOnly);

  const loadJobs = useCallback(async () => {
    const data = await apiFetch<{ jobs: ClauseImportJob[] }>(`${EXTENSION_BASE}/import-jobs`);
    setJobs(data.jobs);
    setSelectedJobId((current) => current || data.jobs[0]?.id || null);
  }, []);

  const loadJobDetail = useCallback(async (jobId: string) => {
    const jobData = await apiFetch<{ job: ClauseImportJob }>(`${EXTENSION_BASE}/import-jobs/${jobId}`);
    const [itemData, messageData] = await Promise.all([
      apiFetch<{ items: ClauseImportItem[] }>(`${EXTENSION_BASE}/import-jobs/${jobId}/items`),
      apiFetch<{ messages: ClauseImportMessage[] }>(`${EXTENSION_BASE}/import-jobs/${jobId}/messages`),
    ]);
    setJob(jobData.job);
    setItems(itemData.items);
    setMessages(messageData.messages);
    setFocusedItemId((current) =>
      current && itemData.items.some((item) => item.id === current)
        ? current
        : itemData.items[0]?.id || null,
    );
    setSelectedIds((current) =>
      current.filter((id) => itemData.items.some((item) => item.id === id)),
    );
  }, []);

  useEffect(() => {
    loadJobs().catch((err) => setError(errorMessage(err)));
  }, [loadJobs]);

  useEffect(() => {
    setFocusedItemId(null);
    setSelectedIds([]);
    if (!selectedJobId) {
      setJob(null);
      setItems([]);
      setMessages([]);
      return;
    }
    loadJobDetail(selectedJobId).catch((err) => setError(errorMessage(err)));
  }, [loadJobDetail, selectedJobId]);

  useEffect(() => {
    if (!selectedJobId || !job || !isActiveJob(job.status)) return;
    const timer = window.setInterval(() => {
      loadJobDetail(selectedJobId).catch(() => undefined);
    }, POLL_MS);
    return () => window.clearInterval(timer);
  }, [job, loadJobDetail, selectedJobId]);

  const runAction = async (action: () => Promise<void>) => {
    setBusy(true);
    setError(null);
    try {
      await action();
    } catch (err) {
      setError(toFriendlyError(err));
    } finally {
      setBusy(false);
    }
  };

  const createAndStartJob = async () => {
    if (!files || files.length === 0) {
      setError("请选择至少一个文件。");
      return;
    }
    await runAction(async () => {
      const form = new FormData();
      Array.from(files).forEach((file) => form.append("files", file));
      const created = await apiFetch<{ job: ClauseImportJob }>(`${EXTENSION_BASE}/import-jobs`, {
        method: "POST",
        body: form,
      });
      const started = await startJob(created.job.id);
      setSelectedJobId(started.id);
      setJob(started);
      setFiles(null);
      await loadJobs();
    });
  };

  const startExistingJob = async () => {
    if (!job) return;
    await runAction(async () => {
      const started = await startJob(job.id);
      setJob(started);
      await loadJobs();
      await loadJobDetail(started.id);
    });
  };

  const startJob = async (jobId: string) => {
    const data = await apiFetch<{ job: ClauseImportJob }>(
      `${EXTENSION_BASE}/import-jobs/${jobId}/start`,
      { method: "POST" },
    );
    return data.job;
  };

  const updateItem = async (itemId: string, updates: Partial<ClauseImportItem>) => {
    if (!job || readOnly) return;
    await runAction(async () => {
      await apiFetch<{ item: ClauseImportItem }>(
        `${EXTENSION_BASE}/import-jobs/${job.id}/items/${itemId}`,
        {
          method: "PATCH",
          body: JSON.stringify(updates),
        },
      );
      await loadJobDetail(job.id);
    });
  };

  const bulkUpdateItems = async (updates: Record<string, unknown>) => {
    if (!job || readOnly || selectedIds.length === 0) return;
    await runAction(async () => {
      await apiFetch(`${EXTENSION_BASE}/import-jobs/${job.id}/items/bulk-update`, {
        method: "POST",
        body: JSON.stringify({ item_ids: selectedIds, updates }),
      });
      setBulkEditOpen(false);
      await loadJobDetail(job.id);
    });
  };

  const retryArtifactIngest = async () => {
    if (!job) return;
    await runAction(async () => {
      await apiFetch(`${EXTENSION_BASE}/import-jobs/${job.id}/ingest`, {
        method: "POST",
        body: JSON.stringify({}),
      });
      await loadJobDetail(job.id);
      await loadJobs();
    });
  };

  const setItemReview = (item: ClauseImportItem, status: "approved" | "rejected") =>
    updateItem(item.id, { review_status: status });

  const importSelected = async () => {
    if (!job || importDisabledReason) return;
    await runAction(async () => {
      const selected = new Set(selectedIds);
      const approveIds = items
        .filter((item) => selected.has(item.id) && canAutoImport(item))
        .map((item) => item.id);
      const rejectIds = items
        .filter((item) => !approveIds.includes(item.id))
        .filter((item) => item.review_status === "pending")
        .map((item) => item.id);

      if (approveIds.length > 0) {
        await apiFetch(`${EXTENSION_BASE}/import-jobs/${job.id}/items/bulk-review`, {
          method: "POST",
          body: JSON.stringify({ item_ids: approveIds, review_status: "approved" }),
        });
      }
      if (rejectIds.length > 0) {
        await apiFetch(`${EXTENSION_BASE}/import-jobs/${job.id}/items/bulk-review`, {
          method: "POST",
          body: JSON.stringify({ item_ids: rejectIds, review_status: "rejected" }),
        });
      }

      await apiFetch(`${EXTENSION_BASE}/import-jobs/${job.id}/commit`, { method: "POST" });
      await loadJobDetail(job.id);
      await loadJobs();
    });
  };

  const toggleSelect = (itemId: string) => {
    setSelectedIds((current) =>
      current.includes(itemId)
        ? current.filter((id) => id !== itemId)
        : [...current, itemId],
    );
  };

  const toggleSelectAllVisible = () => {
    const visibleIds = visibleItems.map((item) => item.id);
    const allVisibleSelected = visibleIds.every((id) => selectedIds.includes(id));
    setSelectedIds((current) =>
      allVisibleSelected
        ? current.filter((id) => !visibleIds.includes(id))
        : Array.from(new Set([...current, ...visibleIds])),
    );
  };

  return (
    <div className="mx-auto flex h-full w-full max-w-[1480px] flex-col gap-4 px-6 py-5">
      <header className="flex shrink-0 items-center justify-between gap-4">
        <div>
          <Link
            href="/extensions/agentd-insurance-clauses"
            className="mb-2 inline-flex items-center gap-1.5 text-xs text-text-secondary transition hover:text-text-primary"
          >
            <ArrowLeft size={13} />
            返回条款库
          </Link>
          <h1 className="text-2xl font-semibold tracking-[-0.03em] text-text-primary">
            导入条款
          </h1>
          <p className="mt-1 text-sm text-text-secondary">
            上传材料 → AI 识别条款 → 人工确认 → 导入条款库
          </p>
        </div>
        {job?.status === "committed" && (
          <Link
            href="/extensions/agentd-insurance-clauses"
            className="btn-primary h-10 px-4 text-sm"
          >
            返回条款库
          </Link>
        )}
      </header>

      {error && (
        <div className="shrink-0 rounded-[18px] bg-danger/10 px-4 py-3 text-sm text-danger">
          {error}
        </div>
      )}

      <div className="grid min-h-0 flex-1 grid-cols-1 gap-4 xl:grid-cols-[22rem_minmax(0,1fr)_25rem]">
        <ImportAgentColumn
          job={job}
          jobs={jobs}
          files={files}
          messages={messages}
          busy={busy}
          canRestart={canRestart}
          canRetryIngest={canRetryIngest}
          showHistory={showHistory}
          showDebugLog={showDebugLog}
          onFiles={setFiles}
          onStart={createAndStartJob}
          onRestart={startExistingJob}
          onRetryIngest={retryArtifactIngest}
          onSelectJob={setSelectedJobId}
          onToggleHistory={() => setShowHistory((value) => !value)}
          onToggleDebugLog={() => setShowDebugLog((value) => !value)}
        />

        <ImportReviewList
          job={job}
          items={visibleItems}
          allItems={items}
          selectedIds={selectedIds}
          focusedItemId={focusedItem?.id || null}
          filter={filter}
          summary={summary}
          readOnly={readOnly}
          selectedImportableCount={selectedImportableCount}
          selectedSkipCount={selectedSkipCount}
          importDisabledReason={importDisabledReason}
          onFilter={setFilter}
          onFocus={setFocusedItemId}
          onToggleSelect={toggleSelect}
          onToggleAll={toggleSelectAllVisible}
          onBulkEdit={() => setBulkEditOpen(true)}
          onClearSelection={() => setSelectedIds([])}
          onImportSelected={importSelected}
        />

        <ImportClausePreview
          key={focusedItem?.id || "empty-clause-preview"}
          item={focusedItem}
          readOnly={readOnly}
          busy={busy}
          onUpdate={updateItem}
          onReview={setItemReview}
        />
      </div>
      {bulkEditOpen && (
        <ImportItemsBulkEditDialog
          count={selectedIds.length}
          onClose={() => setBulkEditOpen(false)}
          onSubmit={bulkUpdateItems}
        />
      )}
    </div>
  );
}

function ImportAgentColumn({
  job,
  jobs,
  files,
  messages,
  busy,
  canRestart,
  canRetryIngest,
  showHistory,
  showDebugLog,
  onFiles,
  onStart,
  onRestart,
  onRetryIngest,
  onSelectJob,
  onToggleHistory,
  onToggleDebugLog,
}: {
  job: ClauseImportJob | null;
  jobs: ClauseImportJob[];
  files: FileList | null;
  messages: ClauseImportMessage[];
  busy: boolean;
  canRestart: boolean;
  canRetryIngest: boolean;
  showHistory: boolean;
  showDebugLog: boolean;
  onFiles: (files: FileList | null) => void;
  onStart: () => void;
  onRestart: () => void;
  onRetryIngest: () => void;
  onSelectJob: (id: string) => void;
  onToggleHistory: () => void;
  onToggleDebugLog: () => void;
}) {
  return (
    <aside className="flex min-h-0 flex-col gap-4">
      <UploadCard
        files={files}
        busy={busy}
        canRestart={canRestart}
        canRetryIngest={canRetryIngest}
        onFiles={onFiles}
        onStart={onStart}
        onRestart={onRestart}
        onRetryIngest={onRetryIngest}
      />
      <ProgressPanel job={job} messages={messages} />
      <DisclosureButton
        label="查看处理过程"
        open={showDebugLog}
        onClick={onToggleDebugLog}
      />
      {showDebugLog && <DebugLog messages={messages} />}
      <DisclosureButton
        label="历史导入"
        open={showHistory}
        onClick={onToggleHistory}
      />
      {showHistory && <JobList jobs={jobs} selectedJobId={job?.id || null} onSelect={onSelectJob} />}
    </aside>
  );
}

function UploadCard({
  files,
  busy,
  canRestart,
  canRetryIngest,
  onFiles,
  onStart,
  onRestart,
  onRetryIngest,
}: {
  files: FileList | null;
  busy: boolean;
  canRestart: boolean;
  canRetryIngest: boolean;
  onFiles: (files: FileList | null) => void;
  onStart: () => void;
  onRestart: () => void;
  onRetryIngest: () => void;
}) {
  return (
    <section className="rounded-[24px] bg-white/72 p-4 shadow-[0_12px_28px_rgba(42,41,51,0.045)]">
      <div className="flex items-center gap-2 text-sm font-semibold text-text-primary">
        <FileUp size={16} className="text-accent" />
        上传材料
      </div>
      <p className="mt-2 text-xs leading-5 text-text-secondary">
        支持 Word / PDF / Excel / 图片 / ZIP。系统会自动识别条款，导入前需要人工确认。
      </p>
      <label className="mt-3 flex cursor-pointer flex-col items-center justify-center rounded-[20px] bg-bg-primary/70 px-3 py-5 text-center transition hover:bg-bg-tertiary">
        <FileUp size={22} className="text-text-secondary/60" />
        <span className="mt-2 text-xs text-text-secondary">
          {files && files.length > 0 ? `${files.length} 个文件已选择` : "选择文件"}
        </span>
        <input
          type="file"
          multiple
          className="hidden"
          onChange={(event) => onFiles(event.target.files)}
        />
      </label>
      <div className="mt-3 flex gap-2">
        <button
          type="button"
          disabled={busy || !files || files.length === 0}
          onClick={onStart}
          className="inline-flex h-10 flex-1 items-center justify-center gap-2 rounded-full bg-accent text-sm font-medium text-white shadow-[0_16px_34px_rgba(87,73,244,0.18)] transition hover:bg-accent/90 disabled:bg-bg-tertiary disabled:text-text-secondary"
        >
          <ShieldCheck size={14} />
          开始识别
        </button>
        {canRestart && (
          <button type="button" disabled={busy} onClick={onRestart} className="btn-secondary h-10 px-3 text-sm">
            重新处理
          </button>
        )}
      </div>
      {canRetryIngest && (
        <button
          type="button"
          disabled={busy}
          onClick={onRetryIngest}
          className="mt-2 w-full rounded-full bg-bg-primary px-3 py-2 text-xs font-medium text-text-secondary transition hover:bg-bg-tertiary hover:text-text-primary disabled:opacity-50"
        >
          尝试重新校验 artifact
        </button>
      )}
    </section>
  );
}

function ProgressPanel({ job, messages }: { job: ClauseImportJob | null; messages: ClauseImportMessage[] }) {
  const text = getJobNextStep(job, messages);
  const uploadedFiles = Array.isArray(job?.summary?.uploaded_files)
    ? job.summary.uploaded_files
    : null;
  const preprocessing = getPreprocessingSummary(job);
  return (
    <section className="rounded-[24px] bg-white/72 p-4 shadow-[0_12px_28px_rgba(42,41,51,0.045)]">
      <div className="flex items-center justify-between gap-3">
        <h2 className="text-sm font-semibold text-text-primary">导入助手</h2>
        {job && <StatusPill value={job.status} />}
      </div>
      <p className="mt-3 text-sm leading-6 text-text-secondary">{text}</p>
      {uploadedFiles && (
        <p className="mt-3 rounded-[16px] bg-bg-primary px-3 py-2 text-xs text-text-secondary">
          已上传 {uploadedFiles.length} 个文件
        </p>
      )}
      {preprocessing && (
        <p className="mt-2 rounded-[16px] bg-bg-primary px-3 py-2 text-xs leading-5 text-text-secondary">
          {preprocessing}
        </p>
      )}
    </section>
  );
}

function DisclosureButton({
  label,
  open,
  onClick,
}: {
  label: string;
  open: boolean;
  onClick: () => void;
}) {
  return (
    <button
      type="button"
      onClick={onClick}
      className="flex h-9 items-center justify-between rounded-full bg-white/60 px-3 text-xs text-text-secondary transition hover:bg-white hover:text-text-primary"
    >
      {label}
      <ChevronDown size={13} className={`transition ${open ? "rotate-180" : ""}`} />
    </button>
  );
}

function DebugLog({ messages }: { messages: ClauseImportMessage[] }) {
  return (
    <section className="max-h-64 overflow-y-auto rounded-[24px] bg-white/72 p-3 shadow-[0_12px_28px_rgba(42,41,51,0.045)]">
      {messages.length === 0 ? (
        <p className="py-6 text-center text-xs text-text-secondary">暂无处理日志</p>
      ) : (
        messages.map((message) => <DebugMessage key={message.id} message={message} />)
      )}
    </section>
  );
}

function DebugMessage({ message }: { message: ClauseImportMessage }) {
  const text = message.parts
    .map((part) => {
      if (part.type === "text") return part.content;
      if (part.type === "tool_call") return `工具调用：${part.tool_name}`;
      if (part.type === "tool_result") return part.is_error ? "工具执行失败" : "工具执行完成";
      if (part.type === "reasoning") return "思考过程已记录";
      return "";
    })
    .filter(Boolean)
    .join("\n\n");
  return <div className="mb-2 rounded-[16px] bg-bg-primary px-3 py-2 text-[11px] leading-5 text-text-secondary">{text}</div>;
}

function JobList({
  jobs,
  selectedJobId,
  onSelect,
}: {
  jobs: ClauseImportJob[];
  selectedJobId: string | null;
  onSelect: (id: string) => void;
}) {
  return (
    <section className="max-h-56 shrink-0 overflow-y-auto rounded-[24px] bg-white/72 p-3 shadow-[0_12px_28px_rgba(42,41,51,0.045)]">
      {jobs.length === 0 ? (
        <p className="px-1 py-6 text-center text-xs text-text-secondary">暂无导入任务</p>
      ) : (
        jobs.map((job) => (
          <button
            key={job.id}
            type="button"
            onClick={() => onSelect(job.id)}
            className={`mb-1 flex w-full items-center justify-between rounded-[16px] px-3 py-2 text-left transition ${
              selectedJobId === job.id ? "bg-accent/10 text-accent" : "hover:bg-bg-primary"
            }`}
          >
            <span className="min-w-0">
              <span className="block truncate text-xs font-medium">导入任务 {shortId(job.id)}</span>
              <span className="mt-0.5 block text-[10px] text-text-secondary">{formatTime(job.created_at)}</span>
            </span>
            <StatusPill value={job.status} />
          </button>
        ))
      )}
    </section>
  );
}

function ImportReviewList({
  job,
  items,
  allItems,
  selectedIds,
  focusedItemId,
  filter,
  summary,
  readOnly,
  selectedImportableCount,
  selectedSkipCount,
  importDisabledReason,
  onFilter,
  onFocus,
  onToggleSelect,
  onToggleAll,
  onBulkEdit,
  onClearSelection,
  onImportSelected,
}: {
  job: ClauseImportJob | null;
  items: ClauseImportItem[];
  allItems: ClauseImportItem[];
  selectedIds: string[];
  focusedItemId: string | null;
  filter: ReviewFilter;
  summary: ImportSummary;
  readOnly: boolean;
  selectedImportableCount: number;
  selectedSkipCount: number;
  importDisabledReason: string | null;
  onFilter: (filter: ReviewFilter) => void;
  onFocus: (id: string) => void;
  onToggleSelect: (id: string) => void;
  onToggleAll: () => void;
  onBulkEdit: () => void;
  onClearSelection: () => void;
  onImportSelected: () => void;
}) {
  if (!job) {
    return <MainEmptyState text="第一步：在左侧选择文件并点击“开始识别”。" />;
  }
  if (job.status === "running" || job.status === "waiting_user") {
    return <MainEmptyState text="正在识别条款，请稍等。完成后会在这里显示待确认条款。" loading />;
  }
  if (["not_importable", "extraction_failed", "artifact_invalid", "cancelled"].includes(job.status)) {
    return <MainEmptyState text={getJobFailureText(job)} />;
  }
  if (job.status === "committed") {
    return (
      <section className="flex min-h-0 flex-col rounded-[24px] bg-white/72 p-5 shadow-[0_12px_28px_rgba(42,41,51,0.045)]">
        <h2 className="text-lg font-semibold text-text-primary">导入完成</h2>
        <p className="mt-2 text-sm text-text-secondary">
          已导入 {allItems.filter((item) => item.review_status === "approved").length} 条，
          未导入 {allItems.filter((item) => item.review_status === "rejected").length} 条。
        </p>
        <div className="mt-5">
          <Link href="/extensions/agentd-insurance-clauses" className="btn-primary h-10 px-4 text-sm">
            返回条款库
          </Link>
        </div>
      </section>
    );
  }

  return (
    <section className="flex min-h-0 flex-col rounded-[24px] bg-white/72 p-4 shadow-[0_12px_28px_rgba(42,41,51,0.045)]">
      <div className="shrink-0">
        <h2 className="text-lg font-semibold text-text-primary">识别完成</h2>
        <p className="mt-1 text-sm text-text-secondary">
          共识别 {summary.total} 条：可导入 {summary.importable} 条，已存在 {summary.duplicate} 条，需要确认 {summary.confirm} 条，需要修改 {summary.fix} 条。
        </p>
        {!readOnly && (
          <div className="mt-4 flex flex-wrap items-center gap-3">
            <button
              type="button"
              disabled={!!importDisabledReason}
              onClick={onImportSelected}
              className="btn-primary h-10 px-4 text-sm disabled:bg-bg-tertiary disabled:text-text-secondary"
            >
              导入选中的可用条款
            </button>
            <span className="text-xs text-text-secondary">
              {importDisabledReason ||
                `已选 ${selectedIds.length} 条，其中 ${selectedImportableCount} 条可导入，${selectedSkipCount} 条将跳过`}
            </span>
          </div>
        )}
        <div className="mt-4 flex flex-wrap items-center gap-2">
            <button type="button" onClick={onToggleAll} className="btn-secondary h-8 px-3 text-xs">
              全选/反选
            </button>
            <button
              type="button"
              disabled={readOnly || selectedIds.length === 0}
              onClick={onBulkEdit}
              className="btn-secondary h-8 px-3 text-xs disabled:opacity-40"
            >
              批量修改字段
            </button>
            <button
              type="button"
              disabled={selectedIds.length === 0}
              onClick={onClearSelection}
              className="btn-secondary h-8 px-3 text-xs disabled:opacity-40"
            >
              清空选择
            </button>
          {[
            ["all", "全部"],
            ["importable", "可导入"],
            ["duplicate", "已存在"],
            ["confirm", "需要确认"],
            ["fix", "需要修改"],
          ].map(([value, label]) => (
            <button
              key={value}
              type="button"
              onClick={() => onFilter(value as ReviewFilter)}
              className={`h-8 rounded-full px-3 text-xs transition ${
                filter === value ? "bg-accent/10 text-accent" : "bg-bg-primary text-text-secondary hover:text-text-primary"
              }`}
            >
              {label}
            </button>
          ))}
        </div>
      </div>
      <div className="mt-3 min-h-0 flex-1 overflow-y-auto pr-1">
        {items.length === 0 ? (
          <div className="flex h-full items-center justify-center text-sm text-text-secondary">当前筛选下没有条款。</div>
        ) : (
          items.map((item) => (
            <ClauseReviewRow
              key={item.id}
              item={item}
              selected={selectedIds.includes(item.id)}
              focused={focusedItemId === item.id}
              onToggle={() => onToggleSelect(item.id)}
              onFocus={() => onFocus(item.id)}
            />
          ))
        )}
      </div>
    </section>
  );
}

function ClauseReviewRow({
  item,
  selected,
  focused,
  onToggle,
  onFocus,
}: {
  item: ClauseImportItem;
  selected: boolean;
  focused: boolean;
  onToggle: () => void;
  onFocus: () => void;
}) {
  const recommendation = getItemRecommendation(item);
  return (
    <article
      onClick={onFocus}
      className={`mb-2 cursor-pointer rounded-[20px] p-3 transition hover:bg-bg-primary ${
        focused ? "bg-accent/10" : "bg-white/40"
      }`}
    >
      <div className="flex gap-3">
        <input
          type="checkbox"
          checked={selected}
          onChange={(event) => {
            event.stopPropagation();
            onToggle();
          }}
          onClick={(event) => event.stopPropagation()}
          className="mt-1"
        />
        <div className="min-w-0 flex-1">
          <div className="flex items-center gap-2">
            <span className="truncate text-sm font-semibold text-text-primary">{item.name}</span>
            <BusinessStatusPill item={item} />
          </div>
          <p className="mt-1 text-xs text-text-secondary">
            {clauseTypeLabel(item.clause_type)} · {item.category} · {recommendation}
          </p>
          {getUserIssueMessages(item).slice(0, 1).map((message) => (
            <p key={message} className="mt-1 text-xs text-yellow-700">{message}</p>
          ))}
        </div>
      </div>
    </article>
  );
}

function ImportClausePreview({
  item,
  readOnly,
  busy,
  onUpdate,
  onReview,
}: {
  item: ClauseImportItem | null;
  readOnly: boolean;
  busy: boolean;
  onUpdate: (itemId: string, updates: Partial<ClauseImportItem>) => void;
  onReview: (item: ClauseImportItem, status: "approved" | "rejected") => void;
}) {
  const [draft, setDraft] = useState<ClauseImportItem | null>(item);
  const [showAdvanced, setShowAdvanced] = useState(false);

  if (!draft) {
    return (
      <section className="flex min-h-0 items-center justify-center rounded-[24px] bg-white/72 p-6 text-center text-sm text-text-secondary shadow-[0_12px_28px_rgba(42,41,51,0.045)]">
        点击中间列表中的条款查看详情。
      </section>
    );
  }

  const issues = getUserIssueMessages(draft);
  return (
    <section className="flex min-h-0 flex-col rounded-[24px] bg-white/72 p-4 shadow-[0_12px_28px_rgba(42,41,51,0.045)]">
      <div className="mb-3">
        <h2 className="line-clamp-2 text-sm font-semibold text-text-primary">{draft.name}</h2>
        <p className="mt-1 text-xs text-text-secondary">
          {clauseTypeLabel(draft.clause_type)} · {draft.category}
        </p>
      </div>
      <div className="min-h-0 flex-1 space-y-3 overflow-y-auto pr-1">
        <Field label="条款名称">
          <input
            value={draft.name}
            disabled={readOnly}
            onChange={(event) => setDraft({ ...draft, name: event.target.value })}
            className="field-input"
          />
        </Field>
        <Field label="类型">
          <select
            value={draft.clause_type}
            disabled={readOnly}
            onChange={(event) => setDraft({ ...draft, clause_type: event.target.value })}
            className="field-input"
          >
            <option value="main">主险</option>
            <option value="additional">附加险</option>
          </select>
        </Field>
        <Field label="险类">
          <select
            value={draft.category}
            disabled={readOnly}
            onChange={(event) => setDraft({ ...draft, category: event.target.value })}
            className="field-input"
          >
            {CLAUSE_CATEGORIES.map((item) => <option key={item} value={item}>{item}</option>)}
          </select>
        </Field>
        <Field label="适用主险">
          <input
            value={draft.applicable_main_clauses.join(", ")}
            disabled={readOnly}
            onChange={(event) =>
              setDraft({ ...draft, applicable_main_clauses: splitList(event.target.value) })
            }
            className="field-input"
          />
        </Field>
        <div>
          <div className="mb-1 text-[11px] font-medium text-text-secondary">识别提醒</div>
          {issues.length === 0 ? (
            <p className="rounded-[18px] bg-success/10 px-3 py-2 text-xs text-success">没有发现需要处理的问题。</p>
          ) : (
            <div className="space-y-1 rounded-[18px] bg-yellow-500/10 px-3 py-2 text-xs leading-5 text-yellow-700">
              {issues.map((message) => <div key={message}>{message}</div>)}
            </div>
          )}
        </div>
        <Field label="条款正文预览">
          {readOnly ? (
            <div className="chat-prose rounded-[18px] bg-bg-primary p-3">
              <MessageMarkdown>{draft.content}</MessageMarkdown>
            </div>
          ) : (
            <textarea
              value={draft.content}
              onChange={(event) => setDraft({ ...draft, content: event.target.value })}
              className="field-input min-h-44 resize-y rounded-[18px] py-3"
            />
          )}
        </Field>
        <button
          type="button"
          onClick={() => setShowAdvanced((value) => !value)}
          className="flex h-9 w-full items-center justify-between rounded-full bg-bg-primary px-3 text-xs text-text-secondary transition hover:text-text-primary"
        >
          展开高级信息
          <ChevronDown size={13} className={`transition ${showAdvanced ? "rotate-180" : ""}`} />
        </button>
        {showAdvanced && <AdvancedInfo item={draft} />}
      </div>
      {!readOnly && (
        <div className="mt-3 shrink-0 space-y-2 pt-3">
          <button
            type="button"
            disabled={busy}
            onClick={() => onUpdate(draft.id, pickItemUpdates(draft))}
            className="btn-secondary h-9 w-full px-3 text-xs"
          >
            保存修改
          </button>
          <div className="grid grid-cols-2 gap-2">
            <button
              type="button"
              disabled={busy || draft.validation_status === "error" || draft.validation_status === "duplicate_blocked"}
              onClick={() => onReview(draft, "approved")}
              className="btn-primary h-9 px-3 text-xs disabled:bg-bg-tertiary disabled:text-text-secondary"
            >
              导入
            </button>
            <button
              type="button"
              disabled={busy}
              onClick={() => onReview(draft, "rejected")}
              className="btn-secondary h-9 px-3 text-xs"
            >
              不导入
            </button>
          </div>
        </div>
      )}
    </section>
  );
}

function MainEmptyState({ text, loading }: { text: string; loading?: boolean }) {
  return (
    <section className="flex min-h-0 items-center justify-center rounded-[24px] bg-white/72 p-6 text-center text-sm leading-6 text-text-secondary shadow-[0_12px_28px_rgba(42,41,51,0.045)]">
      <div>
        {loading && <RefreshCw size={20} className="mx-auto mb-3 animate-spin text-accent" />}
        {text}
      </div>
    </section>
  );
}

function ImportItemsBulkEditDialog({
  count,
  onClose,
  onSubmit,
}: {
  count: number;
  onClose: () => void;
  onSubmit: (updates: Record<string, unknown>) => void;
}) {
  const [clauseType, setClauseType] = useState("");
  const [category, setCategory] = useState("");
  const [applicableMainClauses, setApplicableMainClauses] = useState("");
  const [isActive, setIsActive] = useState("");

  const submit = () => {
    const updates: Record<string, unknown> = {};
    if (clauseType) updates.clause_type = clauseType;
    if (category) updates.category = category;
    if (applicableMainClauses.trim()) updates.applicable_main_clauses = splitList(applicableMainClauses);
    if (isActive) updates.is_active = isActive === "true";
    if (Object.keys(updates).length === 0) return;
    onSubmit(updates);
  };

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/20 px-4">
      <section className="w-full max-w-lg rounded-[24px] bg-white p-5 shadow-[0_22px_70px_rgba(42,41,51,0.22)]">
        <div className="flex items-start justify-between gap-3">
          <div>
            <h2 className="text-lg font-semibold text-text-primary">批量修改草稿字段</h2>
            <p className="mt-1 text-sm text-text-secondary">应用到已选 {count} 条，审核状态保持不变。</p>
          </div>
          <button type="button" onClick={onClose} className="rounded-full bg-bg-primary px-3 py-2 text-text-secondary hover:text-text-primary">
            关闭
          </button>
        </div>
        <div className="mt-4 space-y-3">
          <Field label="类型">
            <select value={clauseType} onChange={(event) => setClauseType(event.target.value)} className="field-input">
              <option value="">不修改</option>
              <option value="main">主险</option>
              <option value="additional">附加险</option>
            </select>
          </Field>
          <Field label="险类">
            <select value={category} onChange={(event) => setCategory(event.target.value)} className="field-input">
              <option value="">不修改</option>
              {CLAUSE_CATEGORIES.map((item) => <option key={item} value={item}>{item}</option>)}
            </select>
          </Field>
          <Field label="适用主险">
            <textarea
              value={applicableMainClauses}
              onChange={(event) => setApplicableMainClauses(event.target.value)}
              className="field-input min-h-24 resize-y rounded-[18px] py-3"
              placeholder="不填则不修改；一行一个，或用逗号分隔"
            />
          </Field>
          <Field label="状态">
            <select value={isActive} onChange={(event) => setIsActive(event.target.value)} className="field-input">
              <option value="">不修改</option>
              <option value="true">有效</option>
              <option value="false">失效</option>
            </select>
          </Field>
        </div>
        <div className="mt-5 flex justify-end gap-2">
          <button type="button" onClick={onClose} className="btn-secondary h-10 px-4 text-sm">取消</button>
          <button type="button" onClick={submit} disabled={count === 0} className="btn-primary h-10 px-4 text-sm disabled:bg-bg-tertiary disabled:text-text-secondary">
            应用到已选 {count} 条
          </button>
        </div>
      </section>
    </div>
  );
}

function AdvancedInfo({ item }: { item: ClauseImportItem }) {
  return (
    <div className="space-y-3">
      <Field label="Tags">
        <div className="rounded-[18px] bg-bg-primary px-3 py-2 text-xs text-text-secondary">
          {item.tags.length > 0 ? item.tags.join("、") : "暂无"}
        </div>
      </Field>
      <InfoBlock title="source_ref" value={item.source_ref} />
      <InfoBlock title="metadata" value={item.metadata_json} />
      <InfoBlock
        title="技术详情"
        value={{
          duplicate_name_clause_id: item.duplicate_name_clause_id,
          duplicate_content_clause_id: item.duplicate_content_clause_id,
          warnings: item.warnings,
          errors: item.errors,
        }}
      />
    </div>
  );
}

function Field({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <label className="block">
      <span className="mb-1 block text-[11px] font-medium text-text-secondary">{label}</span>
      {children}
    </label>
  );
}

function InfoBlock({ title, value }: { title: string; value: unknown }) {
  return (
    <div>
      <div className="mb-1 text-[11px] font-medium text-text-secondary">{title}</div>
      <pre className="max-h-32 overflow-auto whitespace-pre-wrap rounded-[18px] bg-bg-primary p-3 text-[11px] leading-5 text-text-secondary">
        {JSON.stringify(value || {}, null, 2)}
      </pre>
    </div>
  );
}

function StatusPill({ value }: { value: string }) {
  return <span className="rounded-full bg-bg-primary px-2 py-1 text-[10px] text-text-secondary">{statusLabel(value)}</span>;
}

function BusinessStatusPill({ item }: { item: ClauseImportItem }) {
  const label = businessStatusLabel(item);
  const tone =
    item.validation_status === "duplicate_blocked" || item.validation_status === "error"
      ? "bg-danger/10 text-danger"
      : item.validation_status === "warning"
        ? "bg-yellow-500/10 text-yellow-700"
        : "bg-success/10 text-success";
  return <span className={`shrink-0 rounded-full px-2 py-1 text-[10px] ${tone}`}>{label}</span>;
}

interface ImportSummary {
  total: number;
  importable: number;
  duplicate: number;
  confirm: number;
  fix: number;
}

function getImportSummary(items: ClauseImportItem[]): ImportSummary {
  return {
    total: items.length,
    importable: items.filter((item) => item.validation_status === "valid").length,
    duplicate: items.filter((item) => item.validation_status === "duplicate_blocked").length,
    confirm: items.filter((item) => item.validation_status === "warning").length,
    fix: items.filter((item) => item.validation_status === "error").length,
  };
}

function itemMatchesFilter(item: ClauseImportItem, filter: ReviewFilter) {
  if (filter === "all") return true;
  if (filter === "importable") return item.validation_status === "valid";
  if (filter === "duplicate") return item.validation_status === "duplicate_blocked";
  if (filter === "confirm") return item.validation_status === "warning";
  if (filter === "fix") return item.validation_status === "error";
  return true;
}

function canAutoImport(item: ClauseImportItem) {
  if (item.review_status === "approved") {
    return item.validation_status !== "duplicate_blocked" && item.validation_status !== "error";
  }
  return item.review_status === "pending" && item.validation_status === "valid";
}

function getImportDisabledReason(
  selectedItems: ClauseImportItem[],
  busy: boolean,
  readOnly: boolean,
) {
  if (readOnly) return "当前任务已完成入库。";
  if (busy) return "正在处理，请稍等。";
  if (selectedItems.length === 0) return "请先选择要导入的条款";
  if (!selectedItems.some(canAutoImport)) return "所选条款均不可导入，请检查重复或错误提醒";
  return null;
}

function getItemRecommendation(item: ClauseImportItem) {
  if (item.validation_status === "valid") return "建议导入";
  if (item.validation_status === "duplicate_blocked") return "默认不导入";
  if (item.validation_status === "warning") return "请检查险类/适用主险/条款边界";
  if (item.validation_status === "error") return "请修改后再导入";
  return "需要确认";
}

function businessStatusLabel(item: ClauseImportItem) {
  if (item.validation_status === "valid") return "可导入";
  if (item.validation_status === "warning") return "需要确认";
  if (item.validation_status === "error") return "需要修改";
  if (item.validation_status === "duplicate_blocked") return "已存在";
  return "需要确认";
}

const issueLabels: Record<string, string> = {
  unknown_category: "险类不在当前预设范围内，请确认是否归为“其他”。",
  missing_applicable_main_clauses: "这是一条附加险，但没有识别到适用主险；可先导入，后续再补充。",
  duplicate_name: "条款库中已有同名条款，默认不导入。",
  duplicate_content: "条款库中已有相同措辞条款，默认不导入。",
  invalid_clause_type: "条款类型无法识别，请选择主险或附加险。",
  empty_name: "缺少条款名称，请补充后再导入。",
  empty_content: "缺少条款正文，请补充后再导入。",
  article_fragment_within_complete_clause: "这看起来是完整条款中的某个条文片段，不建议单独导入。",
};

function getUserIssueMessages(item: ClauseImportItem) {
  const issues = [...item.errors, ...item.warnings];
  return issues.length > 0
    ? issues.map((issue) =>
        (issue.code && issueLabels[issue.code]) ||
        "发现一项需要确认的问题，请展开技术详情查看。",
      )
    : [];
}

function getJobNextStep(job: ClauseImportJob | null, messages: ClauseImportMessage[]) {
  if (!job) return "第一步：上传条款材料并开始识别。";
  if (job.status === "running") return "预处理完成，导入助手正在读取 normalized sources 并识别完整条款。";
  if (job.status === "waiting_user") return "导入助手需要人工确认，请查看处理过程。";
  if (job.status === "artifact_invalid") return "已生成待导入文件，但校验未通过。可修正 artifact 后重新校验。";
  if (job.status === "partial_artifacts_ready") return "部分分片已完成，可先重新校验已生成 artifact，或等待系统继续剩余分片。";
  if (job.status === "extracted") return "已识别条款，等待人工确认。";
  if (job.status === "reviewing") return "请确认中间列表中的条款，完成后导入选中的可用条款。";
  if (job.status === "committed") return "导入完成，条款已进入条款库。";
  if (job.status === "not_importable") return "未识别到保险条款，请更换材料或检查文件。";
  if (job.status === "extraction_failed") return "识别失败，请重新处理或联系管理员查看日志。";
  if (messages.length > 0) return "导入助手已有处理记录，可展开查看处理过程。";
  return "上传完成后点击开始识别。";
}

function getJobFailureText(job: ClauseImportJob) {
  if (job.status === "not_importable") return "未识别到保险条款，请更换材料或检查文件。";
  if (job.status === "artifact_invalid") {
    const reason = typeof job.summary?.artifact_validation_error === "string"
      ? job.summary.artifact_validation_error
      : "artifact 校验失败。";
    return `已生成待导入文件，但校验未通过：${reason}`;
  }
  if (job.status === "extraction_failed") return "识别失败，请重新处理或联系管理员查看日志。";
  if (job.status === "partial_artifacts_ready") return "部分分片已完成，但还有未完成分片。可尝试重新校验 artifact。";
  if (job.status === "cancelled") return "本次导入已取消。";
  return "导入助手未能生成可审核条款。";
}

function getPreprocessingSummary(job: ClauseImportJob | null) {
  const preprocessing = job?.summary?.preprocessing;
  if (!preprocessing || typeof preprocessing !== "object") return null;
  const data = preprocessing as Record<string, unknown>;
  const ok = typeof data.ok_count === "number" ? data.ok_count : 0;
  const failed = typeof data.failed_count === "number" ? data.failed_count : 0;
  const skipped = typeof data.skipped_count === "number" ? data.skipped_count : 0;
  const totalChars = typeof data.total_text_chars === "number" ? data.total_text_chars : 0;
  const maxChars = typeof data.max_source_text_chars === "number" ? data.max_source_text_chars : 0;
  const status = typeof data.status === "string" ? data.status : "unknown";
  const pipeline = job?.summary?.import_pipeline;
  const chunkText = pipeline && typeof pipeline === "object"
    ? getImportPipelineSummary(pipeline as Record<string, unknown>)
    : "";
  return `预处理 ${status}：成功 ${ok} 个，失败 ${failed} 个，跳过 ${skipped} 个，文本约 ${totalChars.toLocaleString()} chars，最大单源 ${maxChars.toLocaleString()} chars。${chunkText}`;
}

function getImportPipelineSummary(pipeline: Record<string, unknown>) {
  const mode = typeof pipeline.mode === "string" ? pipeline.mode : "";
  if (mode !== "forced_chunk") return "";
  const chunkCount = typeof pipeline.chunk_count === "number" ? pipeline.chunk_count : 0;
  const completed = Array.isArray(pipeline.completed_chunks) ? pipeline.completed_chunks.length : 0;
  const failed = Array.isArray(pipeline.failed_chunks) ? pipeline.failed_chunks.length : 0;
  return ` 分片模式：已完成 ${completed}/${chunkCount} 批，失败 ${failed} 批。`;
}

function pickItemUpdates(item: ClauseImportItem) {
  return {
    clause_type: item.clause_type,
    name: item.name,
    category: item.category,
    is_active: item.is_active,
    applicable_main_clauses: item.applicable_main_clauses,
    tags: item.tags,
    content: item.content,
  } as Partial<ClauseImportItem>;
}

function splitList(value: string) {
  return value.split(/[\n,，]/).map((item) => item.trim()).filter(Boolean);
}

function isActiveJob(status: string) {
  return ["running", "waiting_user", "reviewing", "committing", "partial_artifacts_ready"].includes(status);
}

function shortId(id: string) {
  return id.slice(0, 8);
}

function formatTime(value: string | null) {
  if (!value) return "暂无时间";
  return new Intl.DateTimeFormat("zh-CN", {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  }).format(new Date(value));
}

function clauseTypeLabel(value: string) {
  if (value === "main") return "主险";
  if (value === "additional") return "附加险";
  return value || "未知";
}

function statusLabel(value: string) {
  const labels: Record<string, string> = {
    uploaded: "已上传",
    running: "运行中",
    waiting_user: "等待用户",
    artifact_invalid: "校验失败",
    not_importable: "不可导入",
    extraction_failed: "抽取失败",
    partial_artifacts_ready: "部分完成",
    extracted: "待确认",
    reviewing: "确认中",
    committing: "入库中",
    committed: "已入库",
    cancelled: "已取消",
  };
  return labels[value] || value;
}

function toFriendlyError(err: unknown) {
  if (err instanceof Error && err.message.includes("COMMIT_BLOCKED")) {
    return "部分条款无法导入，请把重复或错误条款设为“不导入”后再提交。";
  }
  return errorMessage(err);
}

function errorMessage(err: unknown) {
  return err instanceof Error ? err.message : "操作失败";
}
