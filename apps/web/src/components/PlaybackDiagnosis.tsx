import { FormEvent, useEffect, useRef, useState } from "react";
import { useMutation } from "@tanstack/react-query";
import { api } from "../lib/api";
import { Alert, Badge, Button, Field, Modal } from "./ui";

type Diagnosis = {
  status?: string;
  summary?: string;
  reasons?: string[];
  requested_range?: { start_seconds: number; end_seconds: number };
  coverage?: { first_video_pts?: number | null; last_video_pts?: number | null; complete?: boolean };
  decoded_frames?: number;
  sampled_bytes?: number;
  timestamp_gap_count?: number;
  largest_timestamp_gap_seconds?: number;
};

function parseTime(value: string): number | null {
  if (!/^\d+(?::[0-5]\d){0,2}(?:\.\d+)?$/.test(value.trim())) return null;
  return value.trim().split(":").reduce((seconds, part) => seconds * 60 + Number(part), 0);
}

export default function PlaybackDiagnosis({ fileId, filename, onClose, onComplete }: {
  fileId: string;
  filename: string;
  onClose: () => void;
  onComplete: () => void;
}) {
  const [start, setStart] = useState("06:00");
  const [end, setEnd] = useState("08:00");
  const [validation, setValidation] = useState("");
  const abortRef = useRef<AbortController | null>(null);
  useEffect(() => () => {
    abortRef.current?.abort();
  }, []);
  const check = useMutation({
    mutationFn: ({ startSeconds, endSeconds }: { startSeconds: number; endSeconds: number }) => {
      abortRef.current?.abort();
      const controller = new AbortController();
      abortRef.current = controller;
      return api<Diagnosis>(
        `/api/v1/catalog/files/${encodeURIComponent(fileId)}/health-check?mode=range&start_seconds=${startSeconds}&end_seconds=${endSeconds}`,
        { method: "POST", signal: controller.signal, timeoutMs: 300_000 },
      );
    },
    onSuccess: onComplete,
    onSettled: () => {
      abortRef.current = null;
    },
  });
  const handleClose = () => {
    abortRef.current?.abort();
    abortRef.current = null;
    onClose();
  };
  const submit = (event: FormEvent) => {
    event.preventDefault();
    const startSeconds = parseTime(start), endSeconds = parseTime(end);
    if (startSeconds === null || endSeconds === null || endSeconds <= startSeconds) {
      setValidation("请输入有效的起止时间，结束时间必须晚于开始时间。");
      return;
    }
    if (endSeconds - startSeconds > 120) {
      setValidation("每次最多诊断 2 分钟，请缩短区间后再试。");
      return;
    }
    setValidation("");
    check.mutate({ startSeconds, endSeconds });
  };
  return (
    <Modal title="指定时间段诊断" desc={filename} size="md" onClose={handleClose}>
      <form onSubmit={submit} className="space-y-4">
        <p className="text-xs leading-5 text-ink-soft">填写出现卡顿、跳帧或音画异常的时间段，每次最多 2 分钟。检测需要可用的已转存文件；结果仅代表实际检查的区间。</p>
        <div className="grid grid-cols-2 gap-3">
          <Field label="开始时间" htmlFor="diagnosis-start" hint="分:秒、时:分:秒或秒数">
            <input id="diagnosis-start" className="sw-field sw-num" value={start} onChange={(event) => setStart(event.target.value)} placeholder="06:00" required disabled={check.isPending} />
          </Field>
          <Field label="结束时间" htmlFor="diagnosis-end" hint="例如 08:00 表示第 8 分钟">
            <input id="diagnosis-end" className="sw-field sw-num" value={end} onChange={(event) => setEnd(event.target.value)} placeholder="08:00" required disabled={check.isPending} />
          </Field>
        </div>
        {validation && <Alert tone="warning">{validation}</Alert>}
        {check.error && check.error.name !== "AbortError" && <Alert tone="danger">{check.error.message}</Alert>}
        {check.isPending && <p role="status" className="text-xs text-ink-faint">正在读取指定区间的视频数据并检查时间戳和解码，可能需要几分钟…</p>}
        {check.data && <div className="space-y-3 rounded-card border border-line bg-fill/50 p-4" aria-live="polite">
          <div className="flex items-center justify-between gap-2">
            <span className="text-xs font-medium text-ink">本次诊断结果</span>
            <Badge tone={check.data.status === "healthy" ? "success" : check.data.status === "warning" ? "warning" : "default"}>{check.data.status === "healthy" ? "区间未见异常" : check.data.status === "warning" ? "发现异常" : "未能完整判断"}</Badge>
          </div>
          <p className="text-sm leading-6 text-ink-soft">{check.data.summary}</p>
          <p className="sw-num text-xs text-ink-faint">请求区间：{check.variables?.startSeconds}–{check.variables?.endSeconds} 秒{check.data.sampled_bytes !== undefined ? ` · 已读取 ${(check.data.sampled_bytes / 1024 ** 2).toFixed(1)} MB` : ""}</p>
          {check.data.coverage && <p className="sw-num text-xs text-ink-soft">实际视频覆盖：{check.data.coverage.first_video_pts?.toFixed(2) ?? "—"}–{check.data.coverage.last_video_pts?.toFixed(2) ?? "—"} 秒 · {check.data.coverage.complete ? "覆盖完整" : "覆盖不完整"}{check.data.decoded_frames !== undefined ? ` · 解码 ${check.data.decoded_frames} 帧` : ""}</p>}
          {check.data.timestamp_gap_count !== undefined && <p className="text-xs text-ink-soft">时间戳跳跃 {check.data.timestamp_gap_count} 次{check.data.largest_timestamp_gap_seconds ? `，最大 ${check.data.largest_timestamp_gap_seconds.toFixed(3)} 秒` : ""}</p>}
        </div>}
        <div className="flex justify-end gap-2 border-t border-line pt-4">
          <Button variant="secondary" onClick={handleClose}>{check.isPending ? "取消诊断" : "关闭"}</Button>
          <Button type="submit" loading={check.isPending} disabled={check.isPending}>诊断这个区间</Button>
        </div>
      </form>
    </Modal>
  );
}
