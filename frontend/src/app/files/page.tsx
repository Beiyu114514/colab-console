"use client";

import React, { Suspense, useCallback, useEffect, useRef, useState } from "react";
import Link from "next/link";
import { useSearchParams } from "next/navigation";
import {
  AlertCircle,
  ChevronRight,
  Cpu,
  Download,
  File,
  Folder,
  FolderOpen,
  FolderPlus,
  RefreshCw,
  Trash2,
  Upload,
} from "lucide-react";
import { toast } from "sonner";
import { api, formatBytes } from "@/lib/api";
import type { FileEntry, RuntimeItem } from "@/lib/types";
import { cn } from "@/lib/utils";
import { useAuth } from "@/components/AuthProvider";
import { ConfirmDialog } from "@/components/ConfirmDialog";
import { EmptyState } from "@/components/EmptyState";
import { PageHeader } from "@/components/PageHeader";
import { Alert, AlertDescription } from "@/components/ui/alert";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Skeleton } from "@/components/ui/skeleton";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";

function FilesContent() {
  const { hasRole } = useAuth();
  const canOperate = hasRole("operator");
  const searchParams = useSearchParams();
  const fileInputRef = useRef<HTMLInputElement>(null);

  const [runtimes, setRuntimes] = useState<RuntimeItem[]>([]);
  const [rtId, setRtId] = useState(searchParams.get("rt") || "");
  const [path, setPath] = useState("content");
  const [entries, setEntries] = useState<FileEntry[]>([]);
  const [loadingRts, setLoadingRts] = useState(true);
  const [loadingFiles, setLoadingFiles] = useState(false);
  const [uploading, setUploading] = useState(false);

  const [showMkdir, setShowMkdir] = useState(false);
  const [newDirName, setNewDirName] = useState("");
  const [mkdirBusy, setMkdirBusy] = useState(false);
  const [modalError, setModalError] = useState("");

  const [deleteTarget, setDeleteTarget] = useState<FileEntry | null>(null);
  const [deleting, setDeleting] = useState(false);
  const [error, setError] = useState("");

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
      })
      .finally(() => setLoadingRts(false));
  }, []);

  const loadFiles = useCallback(async () => {
    if (!rtId) {
      setEntries([]);
      return;
    }
    setLoadingFiles(true);
    try {
      const list = await api.listFiles(rtId, path);
      setEntries(list);
      setError("");
    } catch (e) {
      setError(e instanceof Error ? e.message : "列举目录失败");
      setEntries([]);
    } finally {
      setLoadingFiles(false);
    }
  }, [rtId, path]);

  useEffect(() => {
    loadFiles();
  }, [loadFiles]);

  const handleUpload = async (fileList: FileList | null) => {
    if (!fileList || fileList.length === 0 || !rtId) return;
    setUploading(true);
    setError("");
    try {
      for (const f of Array.from(fileList)) {
        const res = await api.uploadFile(rtId, path, f);
        toast.success(`已上传 ${res.path} (${formatBytes(res.size)})`);
      }
      await loadFiles();
    } catch (e) {
      const msg = e instanceof Error ? e.message : "上传失败";
      setError(msg);
      toast.error(msg);
    } finally {
      setUploading(false);
    }
  };

  const handleMkdir = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!newDirName.trim() || !rtId) return;
    setMkdirBusy(true);
    setModalError("");
    try {
      await api.mkdir(rtId, `${path}/${newDirName.trim()}`);
      toast.success(`已创建目录 ${newDirName.trim()}`);
      setNewDirName("");
      setShowMkdir(false);
      await loadFiles();
    } catch (err) {
      setModalError(err instanceof Error ? err.message : "创建目录失败");
    } finally {
      setMkdirBusy(false);
    }
  };

  const handleConfirmDelete = async () => {
    if (!deleteTarget || !rtId) return;
    setDeleting(true);
    try {
      await api.deleteFile(rtId, deleteTarget.path);
      toast.success(`已删除 ${deleteTarget.name}`);
      setDeleteTarget(null);
      await loadFiles();
    } catch (err) {
      const msg = err instanceof Error ? err.message : "删除文件失败";
      setError(msg);
      toast.error(msg);
    } finally {
      setDeleting(false);
    }
  };

  const segments = path.split("/").filter(Boolean);

  return (
    <div className="space-y-6">
      <PageHeader
        title="远程文件浏览器"
        description="通过 Jupyter Contents API（大于 32MB 自动分片）上传代码或数据集，支持 Range 代理下载权重产物"
        actions={
          <>
            {runtimes.length > 0 && (
              <Select
                value={rtId}
                onValueChange={(val) => {
                  setRtId(val);
                  setPath("content");
                }}
              >
                <SelectTrigger
                  aria-label="选择目标运行时节点"
                  className="h-8 w-[220px] text-xs"
                >
                  <SelectValue placeholder="选择运行时" />
                </SelectTrigger>
                <SelectContent>
                  {runtimes.map((r) => (
                    <SelectItem key={r.id} value={r.id}>
                      {r.display_name} ({r.accelerator || "CPU"})
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            )}

            <Button
              variant="outline"
              size="icon-sm"
              aria-label="刷新当前目录"
              onClick={loadFiles}
              disabled={!rtId || loadingFiles}
            >
              <RefreshCw
                className={cn(
                  "size-3.5",
                  loadingFiles && "animate-spin motion-reduce:animate-none"
                )}
              />
            </Button>

            {canOperate && (
              <>
                <Button
                  variant="outline"
                  size="sm"
                  disabled={!rtId}
                  onClick={() => {
                    setModalError("");
                    setNewDirName("");
                    setShowMkdir(true);
                  }}
                >
                  <FolderPlus className="size-3.5" />
                  新建目录
                </Button>

                <Button
                  size="sm"
                  disabled={!rtId || uploading}
                  onClick={() => fileInputRef.current?.click()}
                >
                  <Upload className="size-3.5" />
                  {uploading ? "上传中…" : "上传文件"}
                </Button>
                <input
                  ref={fileInputRef}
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
              </>
            )}
          </>
        }
      />

      {error && (
        <Alert variant="destructive">
          <AlertCircle className="size-4" />
          <AlertDescription>{error}</AlertDescription>
        </Alert>
      )}

      {loadingRts ? (
        <div className="space-y-4">
          <Skeleton className="h-11 w-full" />
          <Skeleton className="h-64 w-full" />
        </div>
      ) : !rtId ? (
        <EmptyState
          icon={<Cpu className="size-5" />}
          title="暂无可用的 READY 运行时"
          description="请先前往「算力池」申请并等待至少一个运行节点就绪后，再浏览远程文件。"
          action={
            <Button size="sm" asChild>
              <Link href="/runtimes">前往算力池</Link>
            </Button>
          }
        />
      ) : (
        <>
          {/* Path Breadcrumbs */}
          <Card>
            <CardContent className="flex flex-wrap items-center justify-between gap-2 px-4 py-2.5 text-xs">
              <nav aria-label="远程目录路径" className="flex flex-wrap items-center gap-1">
                <Button
                  variant="ghost"
                  size="sm"
                  className="h-7 px-2 font-mono text-xs"
                  onClick={() => setPath("content")}
                >
                  /content
                </Button>
                {segments.slice(1).map((seg, idx) => {
                  const target = ["content", ...segments.slice(1, idx + 2)].join("/");
                  return (
                    <React.Fragment key={target}>
                      <ChevronRight className="size-3.5 text-muted-foreground" />
                      <Button
                        variant="ghost"
                        size="sm"
                        className="h-7 px-2 font-mono text-xs"
                        onClick={() => setPath(target)}
                      >
                        {seg}
                      </Button>
                    </React.Fragment>
                  );
                })}
              </nav>
              <Badge variant="secondary" className="font-mono text-[11px] tabular-nums">
                {entries.length} 项
              </Badge>
            </CardContent>
          </Card>

          {/* File Table */}
          <Card>
            <CardContent className="p-0">
              {loadingFiles ? (
                <div className="space-y-3 p-5">
                  {Array.from({ length: 4 }).map((_, i) => (
                    <Skeleton key={i} className="h-9 w-full" />
                  ))}
                </div>
              ) : (
                <Table>
                  <TableHeader>
                    <TableRow className="hover:bg-transparent">
                      <TableHead className="pl-5">名称</TableHead>
                      <TableHead>大小</TableHead>
                      <TableHead>修改时间</TableHead>
                      <TableHead className="pr-5 text-right">操作</TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {segments.length > 1 && (
                      <TableRow>
                        <TableCell colSpan={4} className="pl-5">
                          <button
                            type="button"
                            onClick={() => setPath(segments.slice(0, -1).join("/"))}
                            className="inline-flex items-center gap-2 font-mono text-muted-foreground transition-colors duration-150 hover:text-foreground"
                          >
                            <Folder className="size-4 text-amber-400" />
                            ..
                          </button>
                        </TableCell>
                      </TableRow>
                    )}

                    {entries.length === 0 ? (
                      <TableRow className="hover:bg-transparent">
                        <TableCell colSpan={4} className="p-5">
                          <EmptyState
                            compact
                            icon={<FolderOpen className="size-4" />}
                            title="当前目录为空"
                            description="可以上传本地文件或在此目录下创建子文件夹。"
                          />
                        </TableCell>
                      </TableRow>
                    ) : (
                      entries.map((item) => (
                        <TableRow key={item.path}>
                          <TableCell className="pl-5">
                            {item.type === "directory" ? (
                              <button
                                type="button"
                                onClick={() => setPath(item.path)}
                                className="inline-flex items-center gap-2 font-medium text-foreground transition-colors duration-150 hover:underline"
                              >
                                <Folder className="size-4 shrink-0 text-amber-400" />
                                <span className="truncate">{item.name}</span>
                              </button>
                            ) : (
                              <span className="inline-flex items-center gap-2 font-mono text-foreground">
                                <File className="size-4 shrink-0 text-muted-foreground" />
                                <span className="truncate">{item.name}</span>
                              </span>
                            )}
                          </TableCell>
                          <TableCell className="font-mono tabular-nums text-muted-foreground">
                            {item.type === "directory" ? "—" : formatBytes(item.size)}
                          </TableCell>
                          <TableCell className="font-mono tabular-nums text-muted-foreground">
                            {item.last_modified
                              ? new Date(item.last_modified).toLocaleString()
                              : "—"}
                          </TableCell>
                          <TableCell className="pr-5 text-right">
                            <div className="inline-flex items-center gap-1.5">
                              {item.type === "file" && rtId && (
                                <Button
                                  variant="outline"
                                  size="sm"
                                  asChild
                                  className="h-7 px-2.5"
                                >
                                  <a
                                    href={api.downloadUrl(rtId, item.path)}
                                    download={item.name}
                                    rel="noopener noreferrer"
                                  >
                                    <Download className="size-3" />
                                    下载
                                  </a>
                                </Button>
                              )}
                              {canOperate && (
                                <Button
                                  variant="outline"
                                  size="icon-sm"
                                  className="size-7 text-red-400 hover:border-destructive/40 hover:bg-destructive/10 hover:text-red-300"
                                  aria-label={`删除 ${item.name}`}
                                  onClick={() => setDeleteTarget(item)}
                                >
                                  <Trash2 className="size-3.5" />
                                </Button>
                              )}
                            </div>
                          </TableCell>
                        </TableRow>
                      ))
                    )}
                  </TableBody>
                </Table>
              )}
            </CardContent>
          </Card>
        </>
      )}

      {/* Create Folder Dialog */}
      <Dialog
        open={showMkdir}
        onOpenChange={(open) => {
          if (mkdirBusy && !open) return;
          setShowMkdir(open);
          if (!open) setModalError("");
        }}
      >
        <DialogContent className="max-w-md" preventClose={mkdirBusy}>
          <DialogHeader>
            <DialogTitle>新建远程目录</DialogTitle>
            <DialogDescription>
              将在 <span className="font-mono text-foreground">/{path}/</span> 下创建新子目录。
            </DialogDescription>
          </DialogHeader>

          {modalError && (
            <Alert variant="destructive">
              <AlertCircle className="size-4" />
              <AlertDescription>{modalError}</AlertDescription>
            </Alert>
          )}

          <form onSubmit={handleMkdir} className="space-y-4">
            <div className="space-y-1.5">
              <Label htmlFor="mkdir-name">目录名称 *</Label>
              <Input
                id="mkdir-name"
                required
                autoFocus
                value={newDirName}
                onChange={(e) => setNewDirName(e.target.value)}
                placeholder="例如：datasets 或 checkpoints"
                className="font-mono text-xs"
              />
            </div>

            <DialogFooter>
              <Button
                type="button"
                variant="outline"
                size="sm"
                onClick={() => setShowMkdir(false)}
                disabled={mkdirBusy}
              >
                取消
              </Button>
              <Button type="submit" size="sm" disabled={mkdirBusy || !newDirName.trim()}>
                {mkdirBusy ? "创建中…" : "确认创建"}
              </Button>
            </DialogFooter>
          </form>
        </DialogContent>
      </Dialog>

      {/* Confirm Delete File/Directory */}
      <ConfirmDialog
        open={!!deleteTarget}
        onOpenChange={(open) => {
          if (!open) setDeleteTarget(null);
        }}
        title={deleteTarget?.type === "directory" ? "永久删除目录？" : "永久删除文件？"}
        description={
          deleteTarget
            ? `确认从远端运行时永久删除「/${deleteTarget.path}」？此操作不可撤销。`
            : ""
        }
        confirmLabel="确认删除"
        busy={deleting}
        onConfirm={handleConfirmDelete}
      />
    </div>
  );
}

export default function FilesPage() {
  return (
    <Suspense
      fallback={
        <div className="space-y-6">
          <Skeleton className="h-14 w-full" />
          <Skeleton className="h-64 w-full" />
        </div>
      }
    >
      <FilesContent />
    </Suspense>
  );
}
