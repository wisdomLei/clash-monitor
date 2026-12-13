# clash-monitor

按设备 / 按域名的 Clash（mihomo）流量监控。

- 数据来源：mihomo 外部控制接口的 `/connections`（地址由 `MIHOMO_API` 指定，Bearer secret 在 `.env`，权限 600）
- 采样：每 30 秒对连接表做差（`upload`/`download` 为累计值），首轮只建基线，避免重启后重复计数
- 域名：取 `metadata.host`，为空时用 `metadata.destinationIP` 兜底（页面标 IP）
- 存储：`data/monitor.db`（SQLite WAL）
  - `samples` 原始样本，保留 30 天
  - 每天 03:00 之后把完整的天聚合进 `daily`，再删除 30 天前的原始样本
  - `devices` 设备别名（页面可直接编辑）
- 页面：`/` 设备总览、`/device/<ip>` 设备域名 Top50、`/domains` 全局域名 Top100、`/host/<domain>` 单域名趋势
- API：`/api/summary?range=today|yesterday|7d|30d`、`/api/health`

## 运维

```bash
cd <部署目录>
docker compose ps
docker compose logs -f --tail 50
docker compose restart            # 重启服务
docker compose up -d --build      # 改代码后重建
sqlite3 data/monitor.db 'select count(*) from samples;'
```

端口 8080。改 mihomo secret 时只改 `.env` 再 `docker compose up -d`。

## Docker 构建与运行

本仓库可从源码直接构建镜像（Dokploy 平台即按此方式从 Git 仓构建，`docker-compose.yml` 为旧的本机构建用参考）。

构建镜像：

```bash
docker build -t clash-monitor:latest .
```

运行容器：

```bash
docker run -d --name clash-monitor --restart always \
  -p 8080:8080 \
  -e MIHOMO_SECRET=<your-mihomo-secret> \
  -v <data目录>:/data \
  clash-monitor:latest
```

环境变量：

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `MIHOMO_SECRET` | （无，必填） | mihomo 外部控制器的 Bearer token，见 `.env.example` |
| `MIHOMO_API` | `http://127.0.0.1:9090` | mihomo 外部控制器地址 |
| `DB_PATH` | `/data/monitor.db` | SQLite 数据库路径（挂载卷持久化） |
| `POLL_INTERVAL` | `30` | 采样间隔（秒） |
| `RAW_RETENTION_DAYS` | `30` | 原始样本保留天数 |
| `TZ` | `Asia/Shanghai` | 时区 |

端口：容器内 `8080`，对外暴露 `8080`。基础镜像：`python:3.12-slim`。
