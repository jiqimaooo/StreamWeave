import { FormEvent, useState } from "react";
import { useMutation } from "@tanstack/react-query";
import { api, setToken } from "../lib/api";
import { KeyIcon } from "./icons";
import { useToast } from "./Toast";
import { Alert, Button, Field, fieldClassLg, Modal } from "./ui";

export function ChangePasswordModal({
  username,
  onClose,
}: {
  username: string;
  onClose: () => void;
}) {
  const toast = useToast();
  const [currentPassword, setCurrentPassword] = useState("");
  const [newPassword, setNewPassword] = useState("");
  const [confirmPassword, setConfirmPassword] = useState("");
  const [validation, setValidation] = useState("");

  const mutate = useMutation({
    mutationFn: () =>
      api<{ access_token: string; username: string }>("/api/v1/auth/change-password", {
        method: "POST",
        body: JSON.stringify({
          current_password: currentPassword,
          new_password: newPassword,
        }),
      }),
    onSuccess: (res) => {
      setToken(res.access_token);
      toast.success("管理员密码已更新", "当前会话已自动刷新，其他设备上的旧会话已立即失效。");
      onClose();
    },
  });

  const submit = (event: FormEvent) => {
    event.preventDefault();
    if (newPassword.length < 8) {
      setValidation("新密码长度至少 8 位（生产环境要求至少 12 位）。");
      return;
    }
    if (newPassword !== confirmPassword) {
      setValidation("两次输入的新密码不一致。");
      return;
    }
    if (newPassword === currentPassword) {
      setValidation("新密码不能与当前密码相同。");
      return;
    }
    setValidation("");
    mutate.mutate();
  };

  return (
    <Modal
      size="sm"
      eyebrow="账号安全"
      title={`修改密码 · ${username}`}
      desc="修改成功后将自动吊销其他设备已登录的旧令牌，当前页面保持在线。"
      icon={<KeyIcon className="size-[1.05rem]" />}
      onClose={() => {
        if (!mutate.isPending) onClose();
      }}
    >
      <form onSubmit={submit} className="space-y-4">
        <Field label="当前密码" htmlFor="cp-current">
          <input
            id="cp-current"
            type="password"
            autoComplete="current-password"
            className={fieldClassLg}
            value={currentPassword}
            onChange={(e) => setCurrentPassword(e.target.value)}
            required
            disabled={mutate.isPending}
          />
        </Field>
        <Field
          label="新密码"
          htmlFor="cp-new"
          hint="生产环境要求至少 12 位，请避免常见默认弱口令。"
        >
          <input
            id="cp-new"
            type="password"
            autoComplete="new-password"
            className={fieldClassLg}
            value={newPassword}
            onChange={(e) => setNewPassword(e.target.value)}
            required
            minLength={8}
            disabled={mutate.isPending}
          />
        </Field>
        <Field label="确认新密码" htmlFor="cp-confirm">
          <input
            id="cp-confirm"
            type="password"
            autoComplete="new-password"
            className={fieldClassLg}
            value={confirmPassword}
            onChange={(e) => setConfirmPassword(e.target.value)}
            required
            minLength={8}
            disabled={mutate.isPending}
          />
        </Field>

        {validation && <Alert tone="warning">{validation}</Alert>}
        {mutate.error && <Alert tone="danger">{mutate.error.message}</Alert>}

        <div className="flex justify-end gap-2 border-t border-line pt-4">
          <Button variant="secondary" disabled={mutate.isPending} onClick={onClose}>
            取消
          </Button>
          <Button type="submit" loading={mutate.isPending} disabled={mutate.isPending}>
            保存新密码
          </Button>
        </div>
      </form>
    </Modal>
  );
}
