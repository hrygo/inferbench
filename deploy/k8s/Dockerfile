FROM python:3.12-slim AS wheel-builder

WORKDIR /build

COPY pyproject.toml README.md /build/
COPY inferbench/ /build/inferbench/
RUN python -m pip wheel --no-cache-dir --wheel-dir /wheels "/build[control,agent]"

FROM python:3.12-slim

WORKDIR /

COPY --from=wheel-builder /wheels /wheels
RUN python -m pip install --no-cache-dir --no-index --find-links=/wheels "inferbench[control,agent]" \
    && rm -rf /wheels
COPY deploy/k8s/mock_llm_server.py /app/mock_llm_server.py

ENV PYTHONUNBUFFERED=1
EXPOSE 8800 8810 30000

CMD ["python3", "-B", "-m", "inferbench.interfaces.cli.main", "control", "--host", "0.0.0.0", "--port", "8800", "--state-dir", "/var/lib/inferbench"]
