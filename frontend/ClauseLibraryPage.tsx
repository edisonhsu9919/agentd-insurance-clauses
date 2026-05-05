"use client";

import Link from "next/link";
import { useCallback, useEffect, useState } from "react";
import { FilePlus2, Search, X } from "lucide-react";
import { apiFetch, apiFetchRaw } from "@/lib/api";
import MessageMarkdown from "@/components/chat/MessageMarkdown";
import { useAuthStore } from "@/store/auth";
import type { ApiListResponse, ClauseRecord } from "@/lib/types";

const EXTENSION_BASE = "/extensions/agentd-insurance-clauses";

export default function ClauseLibraryPage() {
  const user = useAuthStore((state) => state.user);
  const isAdmin = user?.role === "admin";
  const [clauses, setClauses] = useState<ClauseRecord[]>([]);
  const [selectedClause, setSelectedClause] = useState<ClauseRecord | null>(null);
  const [query, setQuery] = useState("");
  const [clauseType, setClauseType] = useState("");
  const [category, setCategory] = useState("");
  const [active, setActive] = useState("true");
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(50);
  const [total, setTotal] = useState(0);
  const [loading, setLoading] = useState(false);
  const [mutatingClauseId, setMutatingClauseId] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const searchClauses = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const params = new URLSearchParams();
      if (query.trim()) params.set("q", query.trim());
      if (clauseType) params.set("clause_type", clauseType);
      if (category.trim()) params.set("category", category.trim());
      if (active) params.set("active", active);
      params.set("limit", String(pageSize));
      params.set("offset", String((page - 1) * pageSize));
      const response = await apiFetchRaw(`${EXTENSION_BASE}/clauses/search?${params}`);
      const json = (await response.json()) as ApiListResponse<ClauseRecord>;
      const nextClauses = json.data || [];
      const nextTotal = json.meta?.total ?? nextClauses.length;
      const nextTotalPages = Math.max(1, Math.ceil(nextTotal / pageSize));
      if (page > nextTotalPages) {
        setPage(nextTotalPages);
      }
      setClauses(nextClauses);
      setTotal(nextTotal);
    } catch (err) {
      setError(err instanceof Error ? err.message : "条款列表加载失败");
      setClauses([]);
      setTotal(0);
    } finally {
      setLoading(false);
    }
  }, [active, category, clauseType, page, pageSize, query]);

  useEffect(() => {
    searchClauses();
  }, [searchClauses]);

  const openClause = async (clause: ClauseRecord) => {
    setSelectedClause(clause);
    try {
      const data = await apiFetch<{ clause: ClauseRecord }>(
        `${EXTENSION_BASE}/clauses/${clause.id}`,
      );
      setSelectedClause(data.clause);
    } catch {
      // Keep list preview visible if detail request fails.
    }
  };

  const refreshClauseDetail = async (clauseId: string) => {
    const data = await apiFetch<{ clause: ClauseRecord }>(
      `${EXTENSION_BASE}/clauses/${clauseId}`,
    );
    setSelectedClause(data.clause);
    return data.clause;
  };

  const toggleClauseActive = async (clause: ClauseRecord) => {
    setMutatingClauseId(clause.id);
    setError(null);
    try {
      const nextActive = !clause.is_active;
      const data = await apiFetch<{ clause: ClauseRecord }>(
        `${EXTENSION_BASE}/clauses/${clause.id}`,
        {
          method: "PATCH",
          body: JSON.stringify({ is_active: nextActive }),
        },
      );
      setSelectedClause(data.clause);
      await searchClauses();
      await refreshClauseDetail(clause.id);
    } catch (err) {
      setError(err instanceof Error ? err.message : "条款状态更新失败");
    } finally {
      setMutatingClauseId(null);
    }
  };

  const updateQuery = (value: string) => {
    setQuery(value);
    setPage(1);
  };

  const updateClauseType = (value: string) => {
    setClauseType(value);
    setPage(1);
  };

  const updateCategory = (value: string) => {
    setCategory(value);
    setPage(1);
  };

  const updateActive = (value: string) => {
    setActive(value);
    setPage(1);
  };

  const updatePageSize = (value: string) => {
    setPageSize(Number(value));
    setPage(1);
  };

  const searchFromFirstPage = () => {
    if (page === 1) {
      searchClauses();
      return;
    }
    setPage(1);
  };

  const totalPages = Math.max(1, Math.ceil(total / pageSize));
  const rangeStart = total === 0 ? 0 : (page - 1) * pageSize + 1;
  const rangeEnd = Math.min(total, page * pageSize);

  return (
    <div className="mx-auto flex h-full w-full max-w-[1480px] flex-col gap-4 px-6 py-5">
      <header className="flex shrink-0 items-center justify-between gap-4">
        <div>
          <p className="text-[11px] font-medium uppercase tracking-[0.18em] text-text-secondary/60">
            Private Domain Library
          </p>
          <h1 className="mt-1 text-2xl font-semibold tracking-[-0.03em] text-text-primary">
            保险条款库
          </h1>
          <p className="mt-1 text-sm text-text-secondary">
            企业财产险 / 工程险 / 责任险条款检索与召回
          </p>
        </div>
        {isAdmin && (
          <Link
            href="/extensions/agentd-insurance-clauses/import"
            className="inline-flex h-10 items-center gap-2 rounded-full bg-accent px-4 text-sm font-medium text-white shadow-[0_16px_34px_rgba(87,73,244,0.18)] transition hover:bg-accent/90"
          >
            <FilePlus2 size={15} />
            导入条款
          </Link>
        )}
      </header>

      <section className="shrink-0 rounded-[24px] bg-white/72 p-4 shadow-[0_12px_28px_rgba(42,41,51,0.045)]">
        <div className="flex flex-col gap-3 lg:flex-row">
          <div className="flex min-w-0 flex-1 items-center gap-2 rounded-full bg-bg-primary/70 px-4 py-2.5">
            <Search size={15} className="text-text-secondary" />
            <input
              value={query}
              onChange={(event) => updateQuery(event.target.value)}
              onKeyDown={(event) => {
                if (event.key === "Enter") {
                  searchFromFirstPage();
                }
              }}
              placeholder="查找条款名称、正文或关键词..."
              className="min-w-0 flex-1 bg-transparent text-sm text-text-primary outline-none placeholder:text-text-secondary/45"
            />
          </div>
          <div className="flex flex-wrap gap-2">
            <select value={clauseType} onChange={(event) => updateClauseType(event.target.value)} className="filter-select">
              <option value="">全部类型</option>
              <option value="main">主险</option>
              <option value="additional">附加险</option>
            </select>
            <input
              value={category}
              onChange={(event) => updateCategory(event.target.value)}
              placeholder="险类"
              className="filter-select w-36"
            />
            <select value={active} onChange={(event) => updateActive(event.target.value)} className="filter-select">
              <option value="true">有效</option>
              <option value="false">无效</option>
              <option value="">全部状态</option>
            </select>
            <button type="button" onClick={searchFromFirstPage} className="btn-secondary h-10 px-4 text-sm">
              搜索
            </button>
          </div>
        </div>
      </section>

      {error && (
        <div className="shrink-0 rounded-[18px] bg-danger/10 px-4 py-3 text-sm text-danger">
          {error}
        </div>
      )}

      <div className="grid min-h-0 flex-1 grid-cols-1 gap-4 xl:grid-cols-[minmax(0,1fr)_28rem]">
        <section className="flex min-h-0 flex-col rounded-[24px] bg-white/72 p-4 shadow-[0_12px_28px_rgba(42,41,51,0.045)]">
          <div className="mb-3 flex items-center justify-between gap-3">
            <h2 className="text-sm font-semibold text-text-primary">条款列表</h2>
            <span className="text-xs text-text-secondary">
              {loading ? "加载中..." : `${rangeStart}-${rangeEnd} / ${total} 条`}
            </span>
          </div>
          <div className="min-h-0 flex-1 overflow-auto pb-3">
            {clauses.length === 0 ? (
              <div className="flex h-64 items-center justify-center text-sm text-text-secondary">
                {loading ? "正在加载条款..." : "暂无条款，或没有匹配结果。"}
              </div>
            ) : (
              <table className="min-w-full table-fixed border-separate border-spacing-y-1 text-left text-[13px]">
                <colgroup>
                  <col className="w-20" />
                  <col />
                  <col className="w-28" />
                  <col className="w-20" />
                  <col className="w-44" />
                  <col className="w-40" />
                </colgroup>
                <thead className="sticky top-0 z-10 bg-white/95 text-[11px] uppercase tracking-[0.12em] text-text-secondary/60">
                  <tr>
                    <th className="px-3 py-2.5">类型</th>
                    <th className="px-3 py-3">名称</th>
                    <th className="px-3 py-2.5">险类</th>
                    <th className="px-3 py-2.5">状态</th>
                    <th className="px-3 py-2.5">适用主险</th>
                    <th className="px-3 py-2.5">Tags</th>
                  </tr>
                </thead>
                <tbody>
                  {clauses.map((clause) => (
                    <tr
                      key={clause.id}
                      onClick={() => openClause(clause)}
                      className={`h-12 cursor-pointer transition hover:bg-bg-primary ${
                        selectedClause?.id === clause.id ? "bg-accent/10" : ""
                      }`}
                    >
                      <td className="whitespace-nowrap px-3 py-2"><ClauseTypePill value={clause.clause_type} /></td>
                      <td className="truncate px-3 py-2 font-medium text-text-primary">{clause.name}</td>
                      <td className="truncate px-3 py-2 text-text-secondary">{clause.category || "—"}</td>
                      <td className="whitespace-nowrap px-3 py-2 text-text-secondary">{clause.is_active ? "有效" : "无效"}</td>
                      <td className="truncate px-3 py-2 text-text-secondary">
                        {clause.applicable_main_clauses.join("、") || "—"}
                      </td>
                      <td className="px-3 py-2">
                        <TagSummary tags={clause.tags} />
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </div>
          <div className="flex shrink-0 flex-wrap items-center justify-between gap-3 pt-3 text-xs text-text-secondary">
            <div className="flex items-center gap-2">
              <span>每页</span>
              <select
                value={pageSize}
                onChange={(event) => updatePageSize(event.target.value)}
                className="h-8 rounded-full bg-bg-primary px-3 text-xs text-text-primary outline-none"
              >
                <option value={25}>25</option>
                <option value={50}>50</option>
                <option value={100}>100</option>
              </select>
              <span>条</span>
            </div>
            <div className="flex items-center gap-2">
              <button
                type="button"
                disabled={page <= 1 || loading}
                onClick={() => setPage((current) => Math.max(1, current - 1))}
                className="rounded-full bg-bg-primary px-3 py-2 text-text-primary transition hover:bg-accent/10 disabled:cursor-not-allowed disabled:opacity-40"
              >
                上一页
              </button>
              <span className="min-w-20 text-center">第 {Math.min(page, totalPages)} / {totalPages} 页</span>
              <button
                type="button"
                disabled={page >= totalPages || loading}
                onClick={() => setPage((current) => current + 1)}
                className="rounded-full bg-bg-primary px-3 py-2 text-text-primary transition hover:bg-accent/10 disabled:cursor-not-allowed disabled:opacity-40"
              >
                下一页
              </button>
            </div>
          </div>
        </section>

        <ClauseDetailPanel
          key={selectedClause?.id || "empty"}
          clause={selectedClause}
          isAdmin={isAdmin}
          isMutating={mutatingClauseId === selectedClause?.id}
          onClose={() => setSelectedClause(null)}
          onToggleActive={toggleClauseActive}
        />
      </div>
    </div>
  );
}

function ClauseDetailPanel({
  clause,
  isAdmin,
  isMutating,
  onClose,
  onToggleActive,
}: {
  clause: ClauseRecord | null;
  isAdmin: boolean;
  isMutating: boolean;
  onClose: () => void;
  onToggleActive: (clause: ClauseRecord) => void;
}) {
  const [showTechnical, setShowTechnical] = useState(false);

  return (
    <aside className="flex min-h-0 flex-col rounded-[24px] bg-white/72 p-4 shadow-[0_12px_28px_rgba(42,41,51,0.045)]">
      {!clause ? (
        <div className="flex h-full items-center justify-center text-center text-sm leading-6 text-text-secondary">
          点击左侧条款查看完整措辞、来源和元数据。
        </div>
      ) : (
        <>
          <div className="mb-3 flex items-start justify-between gap-3">
            <div className="min-w-0">
              <h2 className="line-clamp-2 text-sm font-semibold text-text-primary">{clause.name}</h2>
              <p className="mt-1 text-xs text-text-secondary">
                {clauseTypeLabel(clause.clause_type)} · {clause.category || "未分类"}
              </p>
            </div>
            <button type="button" onClick={onClose} className="rounded-full bg-bg-primary p-2 text-text-secondary hover:text-text-primary">
              <X size={14} />
            </button>
          </div>
          <div className="min-h-0 flex-1 overflow-y-auto">
            <section className="rounded-[20px] bg-bg-primary/70 p-3">
              <div className="mb-3 flex items-center justify-between gap-3">
                <span className={`rounded-full px-3 py-1 text-xs ${clause.is_active ? "bg-success/10 text-success" : "bg-text-secondary/10 text-text-secondary"}`}>
                  {clause.is_active ? "有效" : "已失效"}
                </span>
                {isAdmin && (
                  <button
                    type="button"
                    disabled={isMutating}
                    onClick={() => onToggleActive(clause)}
                    className={`rounded-full px-3 py-1.5 text-xs font-medium transition disabled:cursor-not-allowed disabled:opacity-50 ${
                      clause.is_active
                        ? "bg-danger/10 text-danger hover:bg-danger/15"
                        : "bg-accent/10 text-accent hover:bg-accent/15"
                    }`}
                  >
                    {isMutating ? "处理中..." : clause.is_active ? "设为失效" : "恢复有效"}
                  </button>
                )}
              </div>
              <InfoLine label="类型" value={clauseTypeLabel(clause.clause_type)} />
              <InfoLine label="险类" value={clause.category || "—"} />
              {clause.applicable_main_clauses.length > 0 && (
                <InfoLine label="适用主险" value={clause.applicable_main_clauses.join("、")} />
              )}
              {clause.tags.length > 0 && <InfoLine label="Tags" value={clause.tags.join("、")} />}
            </section>
            <section className="mt-4">
              <h3 className="mb-2 text-xs font-semibold text-text-primary">条款原文</h3>
              <div className="chat-prose">
                <MessageMarkdown>{clause.content || "暂无完整正文"}</MessageMarkdown>
              </div>
            </section>
            <section className="mt-4">
              <button
                type="button"
                onClick={() => setShowTechnical((value) => !value)}
                className="rounded-full bg-bg-primary px-3 py-2 text-xs text-text-secondary transition hover:text-text-primary"
              >
                {showTechnical ? "收起技术元数据" : "展开技术元数据"}
              </button>
              {showTechnical && (
                <div className="mt-3 space-y-3">
                  <MetadataBlock title="source_ref" value={clause.source_ref} />
                  <MetadataBlock title="metadata" value={clause.metadata_json} />
                </div>
              )}
            </section>
          </div>
        </>
      )}
    </aside>
  );
}

function TagSummary({ tags }: { tags: string[] }) {
  if (tags.length === 0) {
    return <span className="text-xs text-text-secondary/50">—</span>;
  }
  return (
    <div className="flex min-w-0 items-center gap-1 whitespace-nowrap">
      {tags.slice(0, 2).map((tag) => (
        <span key={tag} className="max-w-[4.5rem] truncate rounded-full bg-bg-primary px-2 py-1 text-[10px] text-text-secondary">
          {tag}
        </span>
      ))}
      {tags.length > 2 && (
        <span className="rounded-full bg-bg-primary px-2 py-1 text-[10px] text-text-secondary">
          +{tags.length - 2}
        </span>
      )}
    </div>
  );
}

function InfoLine({ label, value }: { label: string; value: string }) {
  return (
    <div className="mb-2 text-xs leading-5">
      <span className="text-text-secondary">{label}：</span>
      <span className="text-text-primary">{value}</span>
    </div>
  );
}

function MetadataBlock({ title, value }: { title: string; value: Record<string, unknown> }) {
  return (
    <div>
      <div className="mb-1 text-[11px] font-medium text-text-secondary">{title}</div>
      <pre className="max-h-32 overflow-auto whitespace-pre-wrap rounded-[18px] bg-bg-primary p-3 text-[11px] leading-5 text-text-secondary">
        {JSON.stringify(value || {}, null, 2)}
      </pre>
    </div>
  );
}

function ClauseTypePill({ value }: { value: string }) {
  return (
    <span className="rounded-full bg-accent/10 px-2.5 py-1 text-[11px] text-accent">
      {clauseTypeLabel(value)}
    </span>
  );
}

function clauseTypeLabel(value: string) {
  if (value === "main") return "主险";
  if (value === "additional") return "附加险";
  return value || "未知";
}
