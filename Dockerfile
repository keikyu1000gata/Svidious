# Svidious - optional Docker image.
# The app itself is stdlib-only; yt-dlp is the only dependency.
# Rebuild (docker build --no-cache) to update yt-dlp.
FROM python:3.12-slim

RUN pip install --no-cache-dir -U yt-dlp \
 && useradd --create-home --uid 10001 svidious

WORKDIR /app
COPY app.py ./

USER svidious
ENV HOST=0.0.0.0 PORT=8080
EXPOSE 8080
CMD ["python3", "app.py"]
