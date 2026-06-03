# DNS Exporter - Prometheus DNS 监控 Exporter

基于 Python 的 Prometheus DNS Exporter（动态探测模式），类似 blackbox_exporter。  
通过 `/probe` 端点接收探测参数，由 **Prometheus 通过 relabeling 驱动**探测目标。

## 架构说明

```
Prometheus                    DNS Exporter                DNS Server
    │                              │                          │
    │  GET /probe?domain=xxx&      │                          │
    │      dns_server=xxx ────────►│                          │
    │                              │  DNS Query ─────────────►│
    │                              │  DNS Answer ◄────────────│
    │  Prometheus Metrics ◄───────│                          │
    │                              │                          │
```

**关键区别**：与静态配置模式不同，Exporter 本身不定时探测任何目标，而是作为**无状态的探测执行器**，每次请求都由 Prometheus 触发。

## 项目结构

```
dns_exporter/
├── dns_exporter.py       # 主程序（动态探测模式）
├── config.yaml           # 可选配置（modules 预设 + 服务参数）
├── requirements.txt      # Python 依赖
├── Dockerfile            # Docker 镜像构建
├── docker-compose.yml    # Docker Compose 编排
├── prometheus/
│   └── prometheus.yml    # Prometheus 采集配置（含 relabel 示例）
└── README.md             # 项目文档
```

## 快速开始

### 1. 安装依赖

```bash
pip install -r requirements.txt
```

### 2. 启动 Exporter

```bash
python dns_exporter.py -p 9153
```

### 3. 手动测试探测

```bash
# 直接传参方式
curl "http://localhost:9153/probe?domain=www.baidu.com&dns_server=8.8.8.8&dns_server_name=GoogleDNS"

# 使用 module 预设方式
curl "http://localhost:9153/probe?domain=www.baidu.com&module=alidns"
```

### 4. 配置 Prometheus 采集

在 `prometheus.yml` 中添加（详见 [prometheus/prometheus.yml](prometheus/prometheus.yml)）：

```yaml
scrape_configs:
  - job_name: 'dns_probe_alidns'
    metrics_path: /probe
    params:
      module: [alidns]        # 引用 config.yaml 中的 module
    static_configs:
      - targets:              # 这里只写要监控的域名
          - www.baidu.com
          - www.qq.com
          - www.aliyun.com
    relabel_configs:
      - source_labels: [__address__]
        target_label: __param_domain
      - source_labels: [__address__]
        target_label: instance
      - target_label: __address__
        replacement: "localhost:9153"   # DNS Exporter 地址
```

## 端点说明

| 端点 | 说明 |
|------|------|
| `/probe` | 执行单次 DNS 探测，返回 Prometheus 指标 |
| `/metrics` | Exporter 自身指标（探测总数等） |
| `/health` | 健康检查 |
| `/` | 使用帮助页面 |

### /probe 参数

| 参数 | 必填 | 说明 |
|------|------|------|
| `domain` | ✅ | 要解析的域名 |
| `dns_server` | ✅* | DNS 服务器 IP（使用 module 时可省略） |
| `dns_server_name` | ❌ | DNS 服务器名称（用于标签，默认为 IP） |
| `record_type` | ❌ | DNS 记录类型，默认 A |
| `timeout` | ❌ | 查询超时（秒），默认 5 |
| `module` | ❌* | 引用 config.yaml 中预设的探测模块 |

> *`dns_server` 和 `module` 二选一，至少提供一个

## Prometheus 指标

| 指标名 | 类型 | Labels | 说明 |
|--------|------|--------|------|
| `dns_probe_success` | Gauge | domain, dns_server_addr, dns_server_name, record_type | 解析是否成功（1=成功，0=失败） |
| `dns_probe_duration_seconds` | Gauge | domain, dns_server_addr, dns_server_name, record_type | DNS 解析耗时（秒） |
| `dns_probe_answer_count` | Gauge | domain, dns_server_addr, dns_server_name, record_type | 返回的记录数量 |
| `dns_probe_answer_ttl` | Gauge | domain, dns_server_addr, dns_server_name, record_type | 返回的 TTL（秒） |
| `dns_probe_info` | Info | domain, dns_server_addr, dns_server_name, record_type, result, nameserver, status | 解析结果详情 |

### 常用 PromQL 查询

```promql
# 各域名在各 DNS 服务器的解析成功率
dns_probe_success

# 解析延迟 > 100ms 的记录
dns_probe_duration_seconds > 0.1

# 按 DNS 服务器统计平均成功率
avg by (dns_server_name) (dns_probe_success)

# 查看超时失败的记录
dns_probe_info{status="TIMEOUT"}

# 解析结果变化检测（对比不同 DNS 服务器的解析 IP）
dns_probe_info{result!=""}
```

## 配置文件

`config.yaml` 为可选文件，用于定义探测模块预设：

```yaml
server:
  port: 9153
  host: "0.0.0.0"

query_timeout: 5

modules:
  alidns:
    name: "阿里DNS"
    dns_server: "223.5.5.5"
    record_type: "A"
    timeout: 5

  google_dns:
    name: "GoogleDNS"
    dns_server: "8.8.8.8"
    record_type: "A"
```

### 两种 Prometheus 配置方式

**方式 1：使用 module（推荐）**
```yaml
# prometheus.yml
scrape_configs:
  - job_name: 'dns_probe_alidns'
    metrics_path: /probe
    params:
      module: [alidns]
    static_configs:
      - targets: [www.baidu.com, www.qq.com]
    relabel_configs: [...]
```

**方式 2：直接传参**
```yaml
scrape_configs:
  - job_name: 'dns_probe_custom'
    metrics_path: /probe
    params:
      dns_server: ["223.5.5.5"]
      dns_server_name: ["阿里DNS"]
      record_type: ["A"]
    static_configs:
      - targets: [www.baidu.com, www.qq.com]
    relabel_configs: [...]
```

## Docker 部署

```bash
# 构建镜像
docker build -t dns-exporter:latest .

# 启动容器
docker run -d --name dns-exporter \
  -p 9153:9153 \
  -v $(pwd)/config.yaml:/app/config.yaml:ro \
  dns-exporter:latest

# 或使用 docker-compose 一键启动 Exporter + Prometheus
docker-compose up -d
```

> Docker Compose 部署时，需将 `prometheus.yml` 中的 `localhost:9153` 改为 `dns-exporter:9153`

## 支持的 DNS 记录类型

| 类型 | 说明 |
|------|------|
| A | IPv4 地址 |
| AAAA | IPv6 地址 |
| CNAME | 别名记录 |
| MX | 邮件交换记录 |
| NS | 名称服务器记录 |
| TXT | 文本记录 |
| SOA | 授权起始记录 |

## 注意事项

1. **运营商 DNS 可达性**：电信、联通、移动的 DNS 仅在对应网络内可达，非对应网络会超时
2. **公共 DNS 推荐**：优先使用 114DNS、阿里DNS、腾讯DNS 等公共 DNS
3. **scrape_interval 建议**：设为 120s 以上，避免探测过于频繁
4. **每个 DNS 服务器单独一个 job**：便于在 Grafana 中按 job 过滤和告警
