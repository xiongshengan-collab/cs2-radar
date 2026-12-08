FROM python:3.11-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    STREAMLIT_BROWSER_GATHER_USAGE_STATS=false \
    RADAR_DB=/data/radar.sqlite3

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && python -c "from zoneinfo import ZoneInfo; ZoneInfo('Asia/Shanghai')" \
    && groupadd --gid 10001 radar \
    && useradd --uid 10001 --gid radar --create-home radar \
    && install -d -o radar -g radar /data /app/.streamlit

COPY *.py radar.ico ./
COPY data/cs2_item_graph.json data/CSGO-API-LICENSE ./data/
COPY .streamlit/config.toml .streamlit/config.toml
USER radar
CMD ["python", "-m", "streamlit", "run", "app.py", "--server.address=0.0.0.0", "--server.port=8501", "--server.headless=true"]
