# k8s-query-mcp 镜像
# 构建：docker build -t k8s-mcp:0.1.0 .
# stdio 运行（给 Trae / Claude Desktop）：
#   docker run -i --rm -v ~/.kube/config:/kubeconfig:ro \
#     -e K8S_KUBECONFIG=/kubeconfig k8s-mcp:0.1.0
# HTTP 运行（常驻服务）：docker compose up -d --build
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# 依赖单独一层，改代码不会触发重装
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY k8s_mcp ./k8s_mcp

# 非 root + 只读文件系统兼容（可写目录只有 /tmp）
RUN useradd -u 65532 -M -s /usr/sbin/nologin appuser \
 && chown -R 65532:65532 /app
USER 65532

EXPOSE 8080 9110

# 自身指标就绪 = 进程健康
HEALTHCHECK --interval=20s --timeout=3s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:9110/metrics',timeout=3)" || exit 1

ENTRYPOINT ["python", "-m", "k8s_mcp.server"]
CMD ["--transport=stdio"]
