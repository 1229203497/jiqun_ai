FROM python:3.12-slim

WORKDIR /app

# 系统依赖
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    && rm -rf /var/lib/apt/lists/*

# Python 依赖
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# 项目代码
COPY . .

# 数据目录（挂载点）
RUN mkdir -p data runs repairs drafts events swarm_sessions prompt_versions

# 初始化 runtime_prompts（如果不存在）
RUN python3 -c "\
import src.prompts, src.prompts_haolong, src.prompts_product, \
       src.prompts_quotation, src.prompts_ai_ops, src.prompts_qa_v2; \
from src.prompt_composer import init_runtime_prompts_from_code; \
init_runtime_prompts_from_code()"

# 初始化默认管理员
RUN python3 -c "from src.tenant import ensure_admin; ensure_admin()"

EXPOSE 8080

# 健康检查
HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
    CMD curl -f http://localhost:8080/api/health || exit 1

CMD ["gunicorn", "web.app:app", "--bind", "0.0.0.0:8080", "--workers", "1", "--threads", "8", "--timeout", "300", "--access-logfile", "-"]
