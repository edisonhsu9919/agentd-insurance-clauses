"use client";

import Link from "next/link";
import { useParams } from "next/navigation";
import { ArrowLeft } from "lucide-react";
import ClauseImportWorkbench from "@/components/extensions/ClauseImportWorkbench";
import { useAuthStore } from "@/store/auth";

export default function ExtensionImportPage() {
  const params = useParams<{ name: string }>();
  const name = decodeURIComponent(params.name);
  const user = useAuthStore((state) => state.user);

  if (name !== "agentd-insurance-clauses") {
    return (
      <div className="flex h-full items-center justify-center px-6 py-10">
        <section className="rounded-[28px] bg-white/72 p-6 text-center shadow-[0_18px_48px_rgba(42,41,51,0.055)]">
          <h1 className="text-lg font-semibold text-text-primary">扩展未提供导入界面</h1>
          <Link
            href={`/extensions/${encodeURIComponent(name)}`}
            className="mt-4 inline-flex h-10 items-center gap-2 rounded-full bg-bg-primary px-4 text-sm text-text-secondary transition hover:bg-bg-tertiary hover:text-text-primary"
          >
            <ArrowLeft size={14} />
            返回扩展页
          </Link>
        </section>
      </div>
    );
  }

  if (user?.role !== "admin") {
    return (
      <div className="flex h-full items-center justify-center px-6 py-10">
        <section className="rounded-[28px] bg-white/72 p-6 text-center shadow-[0_18px_48px_rgba(42,41,51,0.055)]">
          <h1 className="text-lg font-semibold text-text-primary">仅管理员可导入条款</h1>
          <p className="mt-2 text-sm text-text-secondary">
            普通用户可以检索条款库，并在会话中使用 clause_search 召回条款。
          </p>
          <Link
            href="/extensions/agentd-insurance-clauses"
            className="mt-4 inline-flex h-10 items-center gap-2 rounded-full bg-bg-primary px-4 text-sm text-text-secondary transition hover:bg-bg-tertiary hover:text-text-primary"
          >
            <ArrowLeft size={14} />
            返回条款库
          </Link>
        </section>
      </div>
    );
  }

  return (
    <div className="flex h-full min-h-0 overflow-hidden">
      <div className="min-h-0 min-w-0 flex-1 overflow-auto">
        <ClauseImportWorkbench />
      </div>
    </div>
  );
}
