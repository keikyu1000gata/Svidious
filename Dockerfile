# Svidious all-in-one image for Railway / Render (Docker) / self-hosting.
#
# It bundles the bgutil PO-token provider as a loopback-only sidecar
# process in the same container, because datacenter IPs (Railway,
# Render) are exactly where YouTube bot-checks plain yt-dlp. The
# provider port is never exposed: entrypoint.sh binds it to
# 127.0.0.1:4416 and only yt-dlp talks to it.
#
# For a smaller image without the provider, use Dockerfile.lite.
# Rebuild with --no-cache to update yt-dlp.
FROM brainicism/bgutil-ytdlp-pot-provider:2.0.2-node AS pot-provider

FROM python:3.12-slim

# yt-dlp[default] adds the yt-dlp-ejs JS-challenge solver scripts and
# [deno] adds the Deno runtime yt-dlp enables by default. The bgutil
# plugin version must match the provider image above.
RUN pip install --no-cache-dir -U \
      "yt-dlp[default,deno]" \
      "bgutil-ytdlp-pot-provider==2.0.2" \
 && useradd --create-home --uid 10001 svidious

# Node + the prebuilt provider server from its official image.
COPY --from=pot-provider /usr/local/bin/node /usr/local/bin/node
COPY --from=pot-provider /app/build /opt/bgutil-pot-provider/build
COPY --from=pot-provider /app/node_modules /opt/bgutil-pot-provider/node_modules
COPY --from=pot-provider /app/package.json /opt/bgutil-pot-provider/package.json

WORKDIR /app
COPY app.py entrypoint.sh ./
RUN chmod +x entrypoint.sh \
 && chown -R svidious:svidious /app /opt/bgutil-pot-provider

USER svidious
ENV HOST=0.0.0.0 \
    PORT=8080 \
    POT_PROVIDER_URL=http://127.0.0.1:4416 \
    DIRECT_THUMBNAILS=1 \
    MAX_CONCURRENT_YTDLP=1
EXPOSE 8080
CMD ["./entrypoint.sh"]
