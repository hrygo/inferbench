FROM python:3.12-slim AS wheel-builder

WORKDIR /build

COPY pyproject.toml README.md /build/
COPY inferbench/ /build/inferbench/
RUN python -m pip wheel --no-cache-dir --wheel-dir /wheels "/build[control,agent]"

FROM python:3.12-slim

WORKDIR /

RUN apt-get update \
    && apt-get install -y --no-install-recommends openssh-client \
    && rm -rf /var/lib/apt/lists/* \
    && mkdir -p /opt/inferbench/kits

COPY --from=wheel-builder /wheels /wheels
RUN python -m pip install --no-cache-dir --no-index --find-links=/wheels "inferbench[control,agent]" \
    && rm -rf /wheels
COPY deploy/k8s/mock_llm_server.py /app/mock_llm_server.py
COPY deploy/k8s/mock_hy_smi.py /opt/inferbench/mock-tools/hy-smi
COPY deploy/k8s/mock_npu_smi.py /opt/inferbench/mock-tools/npu-smi
RUN chmod 0555 /opt/inferbench/mock-tools/hy-smi /opt/inferbench/mock-tools/npu-smi
COPY .agents/AGENTS.md /opt/inferbench/AGENTS.md
COPY .agents/skills /opt/inferbench/skills

ENV PYTHONUNBUFFERED=1
ENV INFERBENCH_AGENT_PACKAGES_DIR=/opt/inferbench/kits
ENV INFERBENCH_SKILLS_DIR=/opt/inferbench/skills
EXPOSE 8800 8810 30000

CMD ["python3", "-B", "-m", "inferbench.interfaces.cli.main", "control", "--host", "0.0.0.0", "--port", "8800", "--state-dir", "/var/lib/inferbench"]
