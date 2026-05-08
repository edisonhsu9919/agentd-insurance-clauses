"use client";

import Link from "next/link";
import { useCallback, useEffect, useState } from "react";
import { FilePlus2, Search, X } from "lucide-react";
import { apiFetch, apiFetchRaw } from "@/lib/api";
import MessageMarkdown from "@/components/chat/MessageMarkdown";
import { useAuthStore } from "@/store/auth";
import type { ApiListResponse, ClauseRecord } from "@/lib/types";

const EXTENSION_BASE = "/extensions/agentd-insurance-clauses";
const CLAUSE_CATEGORIES = ["企业财产险", "工程险", "责任险", "其他"];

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
  const [selectedClauseIds, setSelectedClauseIds] = useState<string[]>([]);
  const [bulkEditOpen, setBulkEditOpen] = useState(false);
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
      setSelectedClauseIds((current) =>
        current.filter((id) => nextClauses.some((clause) => clause.id === id)),
      );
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

  const saveClauseFields = async (clause: ClauseRecord, updates: Partial<ClauseRecord>) => {
    setMutatingClauseId(clause.id);
    setError(null);
    try {
      const data = await apiFetch<{ clause: ClauseRecord }>(
        `${EXTENSION_BASE}/clauses/${clause.id}`,
        {
          method: "PATCH",
          body: JSON.stringify(updates),
        },
      );
      setSelectedClause(data.clause);
      await searchClauses();
      await refreshClauseDetail(clause.id);
    } catch (err) {
      setError(err instanceof Error ? err.message : "条款字段保存失败");
    } finally {
      setMutatingClauseId(null);
    }
  };

  const deleteClause = async (clause: ClauseRecord) => {
    if (!window.confirm("确认删除该条款？删除后不会出现在召回结果中，且不可从界面恢复。")) return;
    setMutatingClauseId(clause.id);
    setError(null);
    try {
      await apiFetch(`${EXTENSION_BASE}/clauses/${clause.id}`, { method: "DELETE" });
      setSelectedClause(null);
      setSelectedClauseIds((current) => current.filter((id) => id !== clause.id));
      await searchClauses();
    } catch (err) {
      setError(err instanceof Error ? err.message : "条款删除失败");
    } finally {
      setMutatingClauseId(null);
    }
  };

  const bulkDeleteClauses = async () => {
    if (selectedClauseIds.length === 0) return;
    if (!window.confirm(`确认删除已选 ${selectedClauseIds.length} 条条款？该操作不可从界面恢复。`)) return;
    setError(null);
    try {
      await apiFetch(`${EXTENSION_BASE}/clauses/bulk-delete`, {
        method: "POST",
        body: JSON.stringify({ clause_ids: selectedClauseIds }),
      });
      if (selectedClause && selectedClauseIds.includes(selectedClause.id)) {
        setSelectedClause(null);
      }
      setSelectedClauseIds([]);
      await searchClauses();
    } catch (err) {
      setError(err instanceof Error ? err.message : "批量删除失败");
    }
  };

  const bulkUpdateClauses = async (updates: Record<string, unknown>) => {
    if (selectedClauseIds.length === 0) return;
    setError(null);
    try {
      await apiFetch(`${EXTENSION_BASE}/clauses/bulk-update`, {
        method: "POST",
        body: JSON.stringify({ clause_ids: selectedClauseIds, updates }),
      });
      setBulkEditOpen(false);
      const selectedId = selectedClause?.id;
      setSelectedClauseIds([]);
      await searchClauses();
      if (selectedId) {
        await refreshClauseDetail(selectedId).catch(() => setSelectedClause(null));
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : "批量修改失败");
    }
  };

  const toggleClauseSelection = (clauseId: string) => {
    setSelectedClauseIds((current) =>
      current.includes(clauseId)
        ? current.filter((id) => id !== clauseId)
        : [...current, clauseId],
    );
  };

  const toggleSelectCurrentPage = () => {
    const pageIds = clauses.map((clause) => clause.id);
    const allSelected = pageIds.length > 0 && pageIds.every((id) => selectedClauseIds.includes(id));
    setSelectedClauseIds((current) =>
      allSelected
        ? current.filter((id) => !pageIds.includes(id))
        : Array.from(new Set([...current, ...pageIds])),
    );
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
  const selectedCount = selectedClauseIds.length;
  const currentPageAllSelected = clauses.length > 0 && clauses.every((clause) => selectedClauseIds.includes(clause.id));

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
          {isAdmin && (
            <div className="mb-3 flex flex-wrap items-center gap-2 rounded-[18px] bg-bg-primary/70 px-3 py-2 text-xs text-text-secondary">
              <span>已选 {selectedCount} 条</span>
              <button type="button" onClick={toggleSelectCurrentPage} className="btn-secondary h-8 px-3 text-xs">
                {currentPageAllSelected ? "取消当前页" : "当前页全选"}
              </button>
              <button
                type="button"
                disabled={selectedCount === 0}
                onClick={() => setBulkEditOpen(true)}
                className="btn-secondary h-8 px-3 text-xs disabled:opacity-40"
              >
                批量修改
              </button>
              <button
                type="button"
                disabled={selectedCount === 0}
                onClick={bulkDeleteClauses}
                className="rounded-full bg-danger/10 px-3 py-2 text-xs font-medium text-danger transition hover:bg-danger/15 disabled:cursor-not-allowed disabled:opacity-40"
              >
                批量删除
              </button>
              <button
                type="button"
                disabled={selectedCount === 0}
                onClick={() => setSelectedClauseIds([])}
                className="btn-secondary h-8 px-3 text-xs disabled:opacity-40"
              >
                清空选择
              </button>
            </div>
          )}
          <div className="min-h-0 flex-1 overflow-auto pb-3">
            {clauses.length === 0 ? (
              <div className="flex h-64 items-center justify-center text-sm text-text-secondary">
                {loading ? "正在加载条款..." : "暂无条款，或没有匹配结果。"}
              </div>
            ) : (
              <table className="min-w-full table-fixed border-separate border-spacing-y-1 text-left text-[13px]">
                <colgroup>
                  {isAdmin && <col className="w-12" />}
                  <col className="w-20" />
                  <col />
                  <col className="w-28" />
                  <col className="w-20" />
                  <col className="w-44" />
                  <col className="w-40" />
                </colgroup>
                <thead className="sticky top-0 z-10 bg-white/95 text-[11px] uppercase tracking-[0.12em] text-text-secondary/60">
                  <tr>
                    {isAdmin && <th className="px-3 py-2.5">选</th>}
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
                      {isAdmin && (
                        <td className="px-3 py-2">
                          <input
                            type="checkbox"
                            checked={selectedClauseIds.includes(clause.id)}
                            onChange={(event) => {
                              event.stopPropagation();
                              toggleClauseSelection(clause.id);
                            }}
                            onClick={(event) => event.stopPropagation()}
                          />
                        </td>
                      )}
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
          onSaveFields={saveClauseFields}
          onDelete={deleteClause}
        />
      </div>
      {bulkEditOpen && (
        <ClauseBulkEditDialog
          count={selectedCount}
          onClose={() => setBulkEditOpen(false)}
          onSubmit={bulkUpdateClauses}
        />
      )}
    </div>
  );
}

function ClauseDetailPanel({
  clause,
  isAdmin,
  isMutating,
  onClose,
  onToggleActive,
  onSaveFields,
  onDelete,
}: {
  clause: ClauseRecord | null;
  isAdmin: boolean;
  isMutating: boolean;
  onClose: () => void;
  onToggleActive: (clause: ClauseRecord) => void;
  onSaveFields: (clause: ClauseRecord, updates: Partial<ClauseRecord>) => void;
  onDelete: (clause: ClauseRecord) => void;
}) {
  const [showTechnical, setShowTechnical] = useState(false);
  const [draft, setDraft] = useState<ClauseRecord | null>(clause);

  useEffect(() => {
    setDraft(clause);
  }, [clause]);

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
            {isAdmin && draft && (
              <section className="mt-4 rounded-[20px] bg-bg-primary/70 p-3">
                <h3 className="mb-3 text-xs font-semibold text-text-primary">字段编辑</h3>
                <Field label="类型">
                  <select
                    value={draft.clause_type}
                    onChange={(event) => setDraft({ ...draft, clause_type: event.target.value })}
                    className="field-input"
                  >
                    <option value="main">主险</option>
                    <option value="additional">附加险</option>
                  </select>
                </Field>
                <Field label="险类">
                  <select
                    value={draft.category || "其他"}
                    onChange={(event) => setDraft({ ...draft, category: event.target.value })}
                    className="field-input"
                  >
                    {CLAUSE_CATEGORIES.map((item) => <option key={item} value={item}>{item}</option>)}
                  </select>
                </Field>
                <Field label="适用主险">
                  <textarea
                    value={draft.applicable_main_clauses.join("\n")}
                    onChange={(event) =>
                      setDraft({ ...draft, applicable_main_clauses: splitList(event.target.value) })
                    }
                    className="field-input min-h-20 resize-y rounded-[18px] py-3"
                    placeholder="一行一个，或用逗号分隔"
                  />
                </Field>
                <Field label="Tags">
                  <input
                    value={draft.tags.join(", ")}
                    onChange={(event) => setDraft({ ...draft, tags: splitList(event.target.value) })}
                    className="field-input"
                    placeholder="逗号或换行分隔"
                  />
                </Field>
                <div className="mt-3 grid grid-cols-2 gap-2">
                  <button
                    type="button"
                    disabled={isMutating}
                    onClick={() => onSaveFields(clause, {
                      clause_type: draft.clause_type,
                      category: draft.category,
                      applicable_main_clauses: draft.applicable_main_clauses,
                      tags: draft.tags,
                    })}
                    className="btn-primary h-9 px-3 text-xs disabled:bg-bg-tertiary disabled:text-text-secondary"
                  >
                    保存字段
                  </button>
                  <button
                    type="button"
                    disabled={isMutating}
                    onClick={() => onDelete(clause)}
                    className="rounded-full bg-danger/10 px-3 py-2 text-xs font-medium text-danger transition hover:bg-danger/15 disabled:cursor-not-allowed disabled:opacity-40"
                  >
                    删除条款
                  </button>
                </div>
              </section>
            )}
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

function ClauseBulkEditDialog({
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
            <h2 className="text-lg font-semibold text-text-primary">批量修改字段</h2>
            <p className="mt-1 text-sm text-text-secondary">应用到已选 {count} 条</p>
          </div>
          <button type="button" onClick={onClose} className="rounded-full bg-bg-primary p-2 text-text-secondary hover:text-text-primary">
            <X size={14} />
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

function Field({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <label className="mb-3 block">
      <span className="mb-1 block text-[11px] font-medium text-text-secondary">{label}</span>
      {children}
    </label>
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

function splitList(value: string) {
  return value
    .split(/[\n,，]/)
    .map((item) => item.trim())
    .filter(Boolean);
}
