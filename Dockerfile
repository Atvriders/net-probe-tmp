# Site pulse reporter: the same speed and ping check as the cloud runs, from a Docker host's own internet connection.
FROM python:3.13-alpine
RUN apk add --no-cache git openssh-client tzdata \
 && adduser -D -u 10001 -h /home/pulse pulse \
 && mkdir -p /data && chown pulse:pulse /data
WORKDIR /app
COPY pulse.py reporter.py github_known_hosts /app/
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 DATA_DIR=/data TZ=America/Chicago
USER pulse
VOLUME /data
ENTRYPOINT ["python3", "/app/reporter.py"]
LABEL org.opencontainers.image.source="https://github.com/Atvriders/net-probe-tmp" \
      org.opencontainers.image.description="Site pulse reporter: speed and ping check that adds its results to a shared dashboard"
