# Colab Console · Google Colab API WebGUI 控制面板

基于 **FastAPI + Next.js** 构建的 Google Colab API（`colaboratory.googleapis.com`）算力管理、实时监控与多项目部署控制台，内置**多用户登录认证、RBAC 角色权限与公网防爆破保护**。

## 核心能力

- **多用户认证与三级 RBAC 权限（面向公网部署）**：
  - 密码采用 `scrypt` 随机加盐哈希，会话令牌经 SHA-256 落库并支持 `HttpOnly` Cookie + Bearer Token，全端覆盖 REST、SSE、文件下载与 WebSocket 终端。
  - **首次启动安全引导**：可通过 `.env` 预置初始管理员，或首次打开 WebGUI 完成管理员初始化（完成后引导接口永久锁定 `403`）。
  - **三级权限模型**：
    - `admin`：用户增删改、角色切换、强制下线、重置密码、切换 Sandbox/Live 模式、Google OAuth 绑定与告警规则管理。
    - `operator`：算力池申请/续签/销毁/Kill Kernel、项目创建与部署、Checkpoint 备份、文件上传删除与在线终端。
    - `viewer`：只读监控仪表盘、实时 GPU/显存曲线、项目部署与日志查看、远程文件浏览与下载。
  - 内置登录暴力爆破限流（同一 IP + 账号连续失败 5 次自动锁定 60 秒）；修改密码或禁用账号即时吊销所有旧会话。
- **算力池管理**：对接 Google Colab API（`getSubscription`、`runtimespecs.list`、`runtimes.*`、`operations.wait`），支持 1 小时 `X-Colab-Runtime-Proxy-Token` 自动续签及活跃 Jupyter Kernel 显存清理。
- **计算点数用量监测**：支持对接 Colab CCU 端点（`/tun/m/ccu-info?authuser=0`，自动补齐 `authuser=0`、剥离 XSSI 前缀并在不可用时无缝降级至本地硬件规格速率估算）与 Sandbox 模拟计费；提供 `/usage` 专属看板展示剩余点数、实时消耗速率、预计可用续航、24h/7d/30d 趋势与分时段柱状图、按算力节点分摊明细、预算进度、自定义硬件速率与低余额/高速率/日用量 Webhook 告警。
- **多项目算力调度与双模部署**：支持训练/微调（`JOB`）与推理 Web API（`SERVICE`），自动复用同规格空闲节点，脱离 Kernel 托管，支持 SSE 流式日志、Cloudflare Tunnel 公网地址回填与 Checkpoint 一键重建恢复。
- **一键启动配方库（Isi-dev/Google-Colab_Notebooks）**：内置 72 个开源 Colab 配方（涵盖 MiniMax H3 / LTX-2.3 / Wan 2.1 & 2.2 / HunyuanVideo 1.5 / Qwen-Image 2.1 / Flux / ACE-Step / Dots.TTS 等），支持**手动点击与后台自动定时同步上游仓库目录**，稀疏拉取 Notebook、自动预装官方 ComfyUI Workflow JSON、加密注入 `HF_TOKEN`/`CIVITAI_TOKEN` 与表单参数覆写，一键拉起至 Colab GPU 运行。
- **文件管理与双模终端**：Jupyter Contents API（>32MB 自动 chunk 分片上传）+ Range 断点下载；`xterm.js` 双模在线终端（Live 优先 `/colab/tty` 并无缝降级至 Jupyter Kernel Shell）。

## 快速启动（本地开发）

### 1. 启动后端控制面（FastAPI）

```bash
cd backend
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
```

### 2. 启动前端 WebGUI（Next.js）

```bash
cd frontend
npm install
npm run dev
```

打开浏览器访问 `http://localhost:3000`，首次访问会进入**管理员初始化页面**，创建管理员后即可进入控制台（也可提前在 `.env` 中配置 `INITIAL_ADMIN_USERNAME` 与 `INITIAL_ADMIN_PASSWORD` 跳过网页初始化）。

## 公网服务器安全部署建议（HTTPS 反向代理）

1. 复制 `.env.example` 为 `.env`，并设置强随机 `MASTER_KEY`、`COOKIE_SECURE=true`、`FRONTEND_URL=https://colab.example.com` 及 `NEXT_PUBLIC_API_BASE_URL=https://colab.example.com`。
2. 建议通过 **Caddy** 或 **Nginx** 统一反代前后端（同域 HTTPS，既自动管理 TLS 证书又消除跨域 Cookie 问题），示例 Caddyfile：

```caddyfile
colab.example.com {
    handle /api/* {
        reverse_proxy 127.0.0.1:8000 {
            flush_interval -1
        }
    }
    handle /healthz {
        reverse_proxy 127.0.0.1:8000
    }
    handle {
        reverse_proxy 127.0.0.1:3000
    }
}
```

3. 使用 Docker Compose 启动：

```bash
docker compose up -d --build
```
