FROM python:3.11-slim@sha256:db3ff2e1800a8581e2c48a27c3995339d47bdf046da21c7627accd3d51053a93

WORKDIR /app

COPY mcp_knowledge/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
 && python -c "from mcp.server.fastmcp import FastMCP" \
 && python -m pip check

COPY config.py .
COPY graph_rag/ ./graph_rag/
COPY episodic_memory.py .
COPY mcp_knowledge/ ./mcp_knowledge/

EXPOSE 8004

CMD ["python", "-m", "mcp_knowledge.server"]
