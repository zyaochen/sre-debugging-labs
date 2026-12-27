FROM debian:bookworm-slim
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
       python3 conntrack iproute2 iptables procps curl \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY server.py client.py netns_repro.sh ./
RUN chmod +x /app/netns_repro.sh
CMD ["/app/netns_repro.sh"]
