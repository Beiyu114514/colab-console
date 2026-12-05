"use client";

import React, { Suspense, useCallback, useEffect, useState } from "react";
import { useSearchParams } from "next/navigation";
import {
  ChevronRight,
  Download,
  File,
  Folder,
  FolderPlus,
  RefreshCw,
  Trash2,
  Upload,
} from "lucide-react";
import { api, formatBytes } from "@/lib/api";
import type { FileEntry, RuntimeItem } from "@/lib/types";
import { useAuth } from "@/components/AuthProvider";

function FilesContent() {
  const { hasRole } = useAuth();
  const canOperate = hasRole("operator");
  const searchParams = useSearchParams();
  const [runtimes, setRuntimes] = useState<RuntimeItem[]>([]);
  const [rtId, setRtId] = useState(searchParams.get("rt") || "");
  const [path, setPath] = useState("content");
  const [entries, setEntries] = useState<FileEntry[]>([]);
  const [uploading, setUploading] = useState(false);
  const [newDirName, setNewDirName] = useState("");
  const [showMkdir, setShowMkdir] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  useEffect(() => {
    api
      .listRuntimes()
      .then((rts) => {
        const ready = rts.filter((r) => r.status === "READY");
        setRuntimes(ready);
        setRtId((prev) => (prev && ready.some((r) => r.id === prev) ? prev : ready[0]?.id || ""));
      })
      .catch((e) => {
        setError(e instanceof Error ? e.message : "加载运行时列表失败");
      });
  }, []);

  const loadFiles = useCallback(async () => {
    if (!rtId) return;
    try {
      const list = await api.listFiles(rtId, path);
      setEntries(list);
      setError("");
    } catch (e) {
      setError(e instanceof Error ? e.message : "列举目录失败");
      setEntries([]);
    }
  }, [rtId, path]);

  useEffect(() => {
    loadFiles();
  }, [loadFiles]);

  const handleUpload = async (fileList: FileList | null) => {
    if (!fileList || fileList.length === 0 || !rtId) return;
    setUploading(true);
    setError("");
    setNotice("");
    try {
      for (const f of Array.from(fileList)) {
        const res = await api.uploadFile(rtId, path, f);
        setNotice(`已上传 ${res.path} (${formatBytes(res.size)})`);
      }
      await loadFiles();
    } catch (e) {
      setError(e instanceof Error ? e.message : "上传失败");
    } finally {
      setUploading(false);
    }
  };

  const handleMkdir = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!newDirName.trim() || !rtId) return;
    try {
      await api.mkdir(rtId, `${path}/${newDirName.trim()}`);
      setNewDirName("");
      setShowMkdir(false);
      await loadFiles();
    } catch (err) {
      setError(err instanceof Error ? err.message : "创建目录失败");
    }
  };

  const segments = path.split("/").filter(Boolean);

  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-center justify-between gap-4">
        <div>
          <h1 className="text-xl font-semibold tracking-tight text-slate-100">
            远程文件浏览器
          </h1>
          <p className="mt-1 text-sm text-slate-400">
            通过 Jupyter Contents API（大于 32MB 自动分片）上传代码/数据集，通过 Range 代理下载权重产物
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-2 text-xs">
          <select
            value={rtId}
            onChange={(e) => {
              setRtId(e.target.value);
              setPath("content");
            }}
            className="rounded-lg border border-slate-700 bg-slate-900 px-3 py-1.5 text-slate-200"
          >
            {runtimes.map((r) => (
              <option key={r.id} value={r.id}>
                {r.display_name} ({r.accelerator || "CPU"})
              </option>
            ))}
          </select>

          {canOperate && (
          <>
          <button
            onClick={() => setShowMkdir((v) => !v)}
            className="inline-flex items-center gap-1 rounded-lg border border-slate-700 bg-slate-900 px-3 py-1.5 text-slate-200 hover:bg-slate-800"
          >
            <FolderPlus className="h-3.5 w-3.5" />
            新建目录
          </button>

          <label className="inline-flex cursor-pointer items-center gap-1 rounded-lg bg-blue-600 px-3 py-1.5 font-medium text-white hover:bg-blue-500">
            <Upload className="h-3.5 w-3.5" />
            {uploading ? "分片上传中…" : "上传文件"}
            <input
              type="file"
              multiple
              className="hidden"
              onChange={(e) => {
                const input = e.currentTarget;
                void handleUpload(input.files).finally(() => {
                  input.value = "";
                });
              }}
            />
          </label>
          </>
          )}

          <button
            onClick={loadFiles}
            className="rounded-lg border border-slate-700 bg-slate-900 p-1.5 text-slate-300 hover:bg-slate-800"
          >
            <RefreshCw className="h-3.5 w-3.5" />
          </button>
        </div>
      </div>

      {notice && (
        <div className="rounded-lg border border-emerald-500/30 bg-emerald-500/10 px-4 py-2 text-xs text-emerald-300">
          {notice}
        </div>
      )}
      {error && (
        <div className="rounded-lg border border-rose-500/30 bg-rose-500/10 px-4 py-2 text-xs text-rose-300">
          {error}
        </div>
      )}

      {showMkdir && (
        <form
          onSubmit={handleMkdir}
          className="flex items-center gap-2 rounded-lg border border-slate-800 bg-[#111827] p-3 text-xs"
        >
          <span className="font-mono text-slate-400">/{path}/</span>
          <input
            value={newDirName}
            onChange={(e) => setNewDirName(e.target.value)}
            placeholder="目录名称"
            className="flex-1 rounded border border-slate-700 bg-slate-900 px-2.5 py-1 text-slate-100 focus:border-blue-500 focus:outline-none"
          />
          <button
            type="submit"
            className="rounded bg-blue-600 px-3 py-1 font-medium text-white hover:bg-blue-500"
          >
            创建
          </button>
        </form>
      )}

      {/* Breadcrumbs */}
      <div className="flex items-center gap-1 rounded-lg border border-slate-800 bg-[#111827] px-4 py-2.5 text-xs">
        <button
          onClick={() => setPath("content")}
          className="font-mono text-blue-400 hover:underline"
        >
          /content
        </button>
        {segments.slice(1).map((seg, idx) => {
          const target = ["content", ...segments.slice(1, idx + 2)].join("/");
          return (
            <React.Fragment key={target}>
              <ChevronRight className="h-3.5 w-3.5 text-slate-600" />
              <button
                onClick={() => setPath(target)}
                className="font-mono text-slate-200 hover:text-blue-400 hover:underline"
              >
                {seg}
              </button>
            </React.Fragment>
          );
        })}
      </div>

      {/* File Table */}
      <div className="overflow-hidden rounded-xl border border-slate-800 bg-[#111827]">
        <table className="w-full text-left text-xs">
          <thead className="border-b border-slate-800 bg-slate-900/50 text-slate-400">
            <tr>
              <th className="px-5 py-3 font-medium">名称</th>
              <th className="px-4 py-3 font-medium">大小</th>
              <th className="px-4 py-3 font-medium">修改时间</th>
              <th className="px-5 py-3 text-right font-medium">操作</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-slate-800/80">
            {segments.length > 1 && (
              <tr className="hover:bg-slate-800/30">
                <td colSpan={4} className="px-5 py-2.5">
                  <button
                    onClick={() => setPath(segments.slice(0, -1).join("/"))}
                    className="inline-flex items-center gap-2 font-mono text-slate-400 hover:text-slate-100"
                  >
                    <Folder className="h-4 w-4 text-amber-400" />
                    ..
                  </button>
                </td>
              </tr>
            )}
            {entries.length === 0 ? (
              <tr>
                <td colSpan={4} className="px-5 py-8 text-center text-slate-500">
                  空目录
                </td>
              </tr>
            ) : (
              entries.map((item) => (
                <tr key={item.path} className="hover:bg-slate-800/30">
                  <td className="px-5 py-3">
                    {item.type === "directory" ? (
                      <button
                        onClick={() => setPath(item.path)}
                        className="inline-flex items-center gap-2 font-medium text-slate-100 hover:text-blue-400"
                      >
                        <Folder className="h-4 w-4 text-amber-400" />
                        {item.name}
                      </button>
                    ) : (
                      <span className="inline-flex items-center gap-2 font-mono text-slate-200">
                        <File className="h-4 w-4 text-slate-500" />
                        {item.name}
                      </span>
                    )}
                  </td>
                  <td className="px-4 py-3 font-mono tabular-nums text-slate-400">
                    {item.type === "directory" ? "—" : formatBytes(item.size)}
                  </td>
                  <td className="px-4 py-3 font-mono text-slate-400">
                    {item.last_modified
                      ? new Date(item.last_modified).toLocaleString()
                      : "—"}
                  </td>
                  <td className="px-5 py-3 text-right">
                    <div className="inline-flex items-center gap-2">
                      {item.type === "file" && rtId && (
                        <a
                          href={api.downloadUrl(rtId, item.path)}
                          download={item.name}
                          rel="noopener noreferrer"
                          className="inline-flex items-center gap-1 rounded border border-slate-700 px-2 py-1 text-slate-300 hover:bg-slate-800"
                        >
                          <Download className="h-3 w-3" />
                          下载
                        </a>
                      )}
                      {canOperate && (
                      <button
                        onClick={async () => {
                          if (!confirm(`确认删除 ${item.path}？`)) return;
                          try {
                            setError("");
                            await api.deleteFile(rtId, item.path);
                            await loadFiles();
                          } catch (err) {
                            setError(err instanceof Error ? err.message : "删除文件失败");
                          }
                        }}
                        className="rounded border border-rose-500/30 p-1 text-rose-400 hover:bg-rose-500/10"
                      >
                        <Trash2 className="h-3.5 w-3.5" />
                      </button>
                      )}
                    </div>
                  </td>
                </tr>
              ))
            )}
          </tbody>
        </table>
      </div>
    </div>
  );
}

export default function FilesPage() {
  return (
    <Suspense fallback={<div className="text-sm text-slate-400">加载文件浏览器…</div>}>
      <FilesContent />
    </Suspense>
  );
}
