#!/usr/bin/env python3
"""
DNS Exporter for Prometheus (动态探测模式)
类似 blackbox_exporter，通过 /probe 端点接收探测参数，
由 Prometheus 通过 relabeling 驱动探测目标。

端点：
  GET /probe?domain=xxx&dns_server=xxx   执行单次 DNS 探测并返回指标
  GET /metrics                            Exporter 自身指标
  GET /                                    状态页
"""

import logging
import sys
import time
from http.server import HTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs
from threading import Lock

import yaml
import dns.resolver
from prometheus_client import (
    CollectorRegistry, Gauge, Info, Counter,
    generate_latest, CONTENT_TYPE_LATEST,
)

# ---------------------------------------------------------------------------
# 日志
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
logger = logging.getLogger("dns_exporter")

# ---------------------------------------------------------------------------
# 全局配置 & Exporter 级指标
# ---------------------------------------------------------------------------
CONFIG: dict = {}

EXPORTER_REGISTRY = CollectorRegistry()
EXPORTER_PROBES_TOTAL = Counter(
    "dns_exporter_probes_total",
    "Exporter 处理的总探测请求数",
    labelnames=["result"],
    registry=EXPORTER_REGISTRY,
)
EXPORTER_PROBE_DURATION = Gauge(
    "dns_exporter_probe_duration_seconds",
    "单次 /probe 请求处理耗时（秒）",
    registry=EXPORTER_REGISTRY,
)

# ---------------------------------------------------------------------------
# 核心探测逻辑
# ---------------------------------------------------------------------------

def do_probe(domain: str, dns_server: str, record_type: str,
             dns_server_name: str, timeout: float) -> CollectorRegistry:
    """
    执行单次 DNS 探测，返回包含所有指标的独立 Registry。
    """
    registry = CollectorRegistry()
    labels = ["domain", "dns_server_addr", "dns_server_name", "record_type"]
    label_values = [domain, dns_server, dns_server_name, record_type]

    # 指标定义
    g_success = Gauge(
        "dns_probe_success",
        "DNS 解析是否成功（1=成功，0=失败）",
        labelnames=labels, registry=registry,
    )
    g_latency = Gauge(
        "dns_probe_duration_seconds",
        "DNS 解析耗时（秒）",
        labelnames=labels, registry=registry,
    )
    g_answer_count = Gauge(
        "dns_probe_answer_count",
        "DNS 解析返回的记录数量",
        labelnames=labels, registry=registry,
    )
    g_ttl = Gauge(
        "dns_probe_answer_ttl",
        "DNS 解析返回的 TTL（秒）",
        labelnames=labels, registry=registry,
    )
    i_info = Info(
        "dns_probe",
        "DNS 解析结果详情",
        labelnames=labels, registry=registry,
    )

    # 执行查询
    resolver = dns.resolver.Resolver()
    resolver.nameservers = [dns_server]
    resolver.timeout = timeout
    resolver.lifetime = timeout

    start = time.monotonic()
    try:
        answers = resolver.resolve(domain, rdtype=record_type)
        elapsed = time.monotonic() - start

        records = sorted([rdata.to_text() for rdata in answers])
        result_str = ",".join(records)

        g_success.labels(*label_values).set(1)
        g_latency.labels(*label_values).set(elapsed)
        g_answer_count.labels(*label_values).set(len(records))
        g_ttl.labels(*label_values).set(answers.rrset.ttl)
        i_info.labels(*label_values).info({
            "result": result_str,
            "nameserver": getattr(answers, "nameserver", dns_server),
            "status": "NOERROR",
        })

        logger.info(
            "[OK] %-30s | %-4s | %-16s | %8.2fms | %s",
            domain, record_type, dns_server_name or dns_server,
            elapsed * 1000, result_str,
        )

    except dns.resolver.NXDOMAIN:
        elapsed = time.monotonic() - start
        g_success.labels(*label_values).set(0)
        g_latency.labels(*label_values).set(elapsed)
        g_answer_count.labels(*label_values).set(0)
        g_ttl.labels(*label_values).set(0)
        i_info.labels(*label_values).info({
            "result": "", "nameserver": dns_server, "status": "NXDOMAIN",
        })
        logger.warning("[NXDOMAIN] %s @ %s", domain, dns_server)

    except dns.resolver.NoAnswer:
        elapsed = time.monotonic() - start
        g_success.labels(*label_values).set(0)
        g_latency.labels(*label_values).set(elapsed)
        g_answer_count.labels(*label_values).set(0)
        g_ttl.labels(*label_values).set(0)
        i_info.labels(*label_values).info({
            "result": "", "nameserver": dns_server, "status": "NOANSWER",
        })
        logger.warning("[NOANSWER] %s @ %s", domain, dns_server)

    except dns.resolver.NoNameservers:
        elapsed = time.monotonic() - start
        g_success.labels(*label_values).set(0)
        g_latency.labels(*label_values).set(elapsed)
        g_answer_count.labels(*label_values).set(0)
        g_ttl.labels(*label_values).set(0)
        i_info.labels(*label_values).info({
            "result": "", "nameserver": dns_server, "status": "SERVFAIL",
        })
        logger.warning("[SERVFAIL] %s @ %s", domain, dns_server)

    except dns.exception.Timeout:
        elapsed = time.monotonic() - start
        g_success.labels(*label_values).set(0)
        g_latency.labels(*label_values).set(elapsed)
        g_answer_count.labels(*label_values).set(0)
        g_ttl.labels(*label_values).set(0)
        i_info.labels(*label_values).info({
            "result": "", "nameserver": dns_server, "status": "TIMEOUT",
        })
        logger.warning("[TIMEOUT]  %s @ %s", domain, dns_server)

    except Exception as exc:
        elapsed = time.monotonic() - start
        g_success.labels(*label_values).set(0)
        g_latency.labels(*label_values).set(elapsed)
        g_answer_count.labels(*label_values).set(0)
        g_ttl.labels(*label_values).set(0)
        i_info.labels(*label_values).info({
            "result": "", "nameserver": dns_server,
            "status": f"ERROR:{type(exc).__name__}",
        })
        logger.error("[ERROR] %s @ %s: %s", domain, dns_server, exc)

    return registry


# ---------------------------------------------------------------------------
# HTTP Handler
# ---------------------------------------------------------------------------

class ProbeHandler(BaseHTTPRequestHandler):
    """处理 /probe 和 /metrics 请求。"""

    def log_message(self, format, *args):
        logger.debug("HTTP %s", format % args)

    def _send_text_error(self, code, message):
        """用纯文本返回错误，避免中文编码问题。"""
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(f"Error {code}: {message}\n".encode("utf-8"))

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/probe":
            self._handle_probe(parsed)
        elif path == "/metrics":
            self._handle_metrics()
        elif path == "/health":
            self._handle_health()
        else:
            self._handle_index()

    # ---- /probe ----
    def _handle_probe(self, parsed):
        params = parse_qs(parsed.query)

        # 解析参数
        domain = (params.get("domain") or params.get("target", [""]))[0]
        dns_server = (params.get("dns_server", [""]))[0]
        record_type = (params.get("record_type", ["A"]))[0].upper()
        dns_server_name = (params.get("dns_server_name", [""]))[0]
        timeout = float((params.get("timeout", [str(CONFIG.get("query_timeout", 5))]))[0])

        # 如果指定了 module，从配置中读取预设 DNS 服务器
        module = (params.get("module", [""]))[0]
        if module:
            modules = CONFIG.get("modules", {})
            mod_conf = modules.get(module)
            if not mod_conf:
                self._send_text_error(400, f"unknown module: {module}")
                EXPORTER_PROBES_TOTAL.labels(result="error").inc()
                return
            dns_server = mod_conf.get("dns_server", dns_server)
            dns_server_name = mod_conf.get("name", module)
            record_type = mod_conf.get("record_type", record_type).upper()
            timeout = float(mod_conf.get("timeout", timeout))

        # 校验必填参数（module 可能已填充 dns_server）
        if not domain:
            self._send_text_error(400, "missing required parameter: domain")
            EXPORTER_PROBES_TOTAL.labels(result="error").inc()
            return
        if not dns_server:
            self._send_text_error(400, "missing required parameter: dns_server (or use module=xxx)")
            EXPORTER_PROBES_TOTAL.labels(result="error").inc()
            return

        # dns_server_name 默认用 IP
        if not dns_server_name:
            dns_server_name = dns_server

        start = time.monotonic()
        probe_registry = do_probe(domain, dns_server, record_type, dns_server_name, timeout)
        probe_elapsed = time.monotonic() - start

        EXPORTER_PROBE_DURATION.set(probe_elapsed)
        EXPORTER_PROBES_TOTAL.labels(result="ok").inc()

        # 返回指标
        self.send_response(200)
        self.send_header("Content-Type", CONTENT_TYPE_LATEST)
        self.end_headers()
        self.wfile.write(generate_latest(probe_registry))

    # ---- /metrics ----
    def _handle_metrics(self):
        self.send_response(200)
        self.send_header("Content-Type", CONTENT_TYPE_LATEST)
        self.end_headers()
        self.wfile.write(generate_latest(EXPORTER_REGISTRY))

    # ---- /health ----
    def _handle_health(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write(b"OK\n")

    # ---- / ----
    def _handle_index(self):
        html = """<!DOCTYPE html>
<html><head><title>DNS Exporter</title></head>
<body>
<h1>DNS Exporter</h1>
<p>Prometheus DNS 探测 Exporter（动态模式）</p>
<h2>端点</h2>
<ul>
  <li><a href="/probe?domain=www.baidu.com&dns_server=8.8.8.8&record_type=A&dns_server_name=GoogleDNS">
      /probe?domain=xxx&dns_server=xxx&record_type=A&dns_server_name=xxx</a> — 执行单次 DNS 探测</li>
  <li><a href="/metrics">/metrics</a> — Exporter 自身指标</li>
  <li><a href="/health">/health</a> — 健康检查</li>
</ul>
<h2>示例请求</h2>
<pre>
/probe?domain=www.baidu.com&dns_server=223.5.5.5&record_type=A&dns_server_name=阿里DNS
/probe?domain=www.google.com&dns_server=8.8.8.8&record_type=A&dns_server_name=GoogleDNS
/probe?domain=www.qq.com&dns_server=114.114.114.114&record_type=A&dns_server_name=114DNS&timeout=3
</pre>
</body></html>"""
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(html.encode("utf-8"))


# ---------------------------------------------------------------------------
# 配置加载
# ---------------------------------------------------------------------------

def load_config(path: str) -> dict:
    """加载可选的 YAML 配置文件（module 预设等）。"""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return yaml.safe_load(fh) or {}
    except FileNotFoundError:
        logger.warning("配置文件 %s 不存在，使用默认配置", path)
        return {}
    except Exception as exc:
        logger.error("加载配置文件失败: %s", exc)
        return {}


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------

def main():
    import argparse

    parser = argparse.ArgumentParser(
        description="DNS Exporter for Prometheus（动态探测模式）",
    )
    parser.add_argument(
        "-c", "--config", default="config.yaml",
        help="配置文件路径（默认 config.yaml，可选）",
    )
    parser.add_argument(
        "-p", "--port", type=int, default=9153,
        help="监听端口（默认 9153）",
    )
    parser.add_argument(
        "--host", default="0.0.0.0",
        help="监听地址（默认 0.0.0.0）",
    )
    parser.add_argument(
        "-v", "--verbose", action="store_true",
        help="开启 DEBUG 日志",
    )
    args = parser.parse_args()

    if args.verbose:
        logging.getLogger().setLevel(logging.DEBUG)

    global CONFIG
    CONFIG = load_config(args.config)

    # 从配置读取端口/地址（命令行优先级更高）
    server_conf = CONFIG.get("server", {})
    port = args.port if args.port != 9153 else server_conf.get("port", 9153)
    host = args.host if args.host != "0.0.0.0" else server_conf.get("host", "0.0.0.0")

    logger.info("DNS Exporter 启动中... http://%s:%d", host, port)
    logger.info("探测端点: http://%s:%d/probe?domain=xxx&dns_server=xxx", host, port)

    server = HTTPServer((host, port), ProbeHandler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logger.info("收到退出信号，正在关闭...")
        server.shutdown()
        sys.exit(0)


if __name__ == "__main__":
    main()
