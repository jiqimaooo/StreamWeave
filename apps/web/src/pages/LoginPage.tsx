import { FormEvent, useState } from "react";
import { useNavigate } from "react-router-dom";
import { api, setToken } from "../lib/api";
import { Button, Card } from "../components/ui";

export default function LoginPage() {
  const nav = useNavigate();
  const [username, setUsername] = useState("admin");
  const [password, setPassword] = useState("admin123");
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);

  async function onSubmit(e: FormEvent) {
    e.preventDefault();
    setLoading(true);
    setError("");
    try {
      const res = await api<{ access_token: string }>("/api/v1/auth/login", {
        method: "POST",
        body: JSON.stringify({ username, password }),
      });
      setToken(res.access_token);
      nav("/");
    } catch (err) {
      setError(err instanceof Error ? err.message : "登录失败");
    } finally {
      setLoading(false);
    }
  }

  return (
    <div className="min-h-screen flex items-center justify-center bg-page px-4">
      <div className="w-full max-w-sm">
        <div className="text-center mb-6">
          <div className="text-lg font-semibold text-slate-900">StreamWeave</div>
          <div className="text-sm text-slate-500 mt-1">管理后台</div>
        </div>
        <Card>
          <form onSubmit={onSubmit} className="space-y-3">
            <div>
              <label className="block text-2xs text-slate-500 mb-1">用户名</label>
              <input
                className="w-full border border-border rounded-md px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-blue-100"
                value={username}
                onChange={(e) => setUsername(e.target.value)}
                autoComplete="username"
              />
            </div>
            <div>
              <label className="block text-2xs text-slate-500 mb-1">密码</label>
              <input
                type="password"
                className="w-full border border-border rounded-md px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-blue-100"
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                autoComplete="current-password"
              />
            </div>
            {error && <div className="text-sm text-danger">{error}</div>}
            <Button type="submit" disabled={loading} className="w-full">
              {loading ? "登录中…" : "登录"}
            </Button>
          </form>
        </Card>
        <p className="text-2xs text-slate-400 text-center mt-4">
          默认账号见 .env · 仅处理你有权访问的资源
        </p>
      </div>
    </div>
  );
}
