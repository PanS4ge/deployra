# Deployra-WG — budować z katalogu głównego repo:
#   docker build -f gateway/Dockerfile -t deployra-wg .
# nginx działa obok, w oficjalnym obrazie nginx:stable-alpine (zob. deploy/gateway.compose.yml).
FROM python:3.13-alpine

ARG TARGETARCH
ARG CLOUDFLARED_VERSION=latest

RUN apk add --no-cache bash iproute2 iptables ip6tables ipset wireguard-tools wireguard-go ca-certificates wget

# lego przypięte do v4: od v5 zmieniła się składnia poleceń (np. nie ma --accept-tos), a `apk add lego` bierze
# najnowsze — tak padały wszystkie nowe certyfikaty. Binarka z wydań go-acme/lego, sprawdzana sumą SHA-256.
ARG LEGO_VERSION=4.35.2
RUN arch="${TARGETARCH:-amd64}"; file="lego_v${LEGO_VERSION}_linux_${arch}.tar.gz";     base="https://github.com/go-acme/lego/releases/download/v${LEGO_VERSION}";     cd /tmp && wget -q "${base}/${file}" "${base}/lego_${LEGO_VERSION}_checksums.txt"     && grep " ${file}$" "lego_${LEGO_VERSION}_checksums.txt" | sha256sum -c -     && tar -xzf "${file}" lego && install -m 755 lego /usr/local/bin/lego     && rm -f /tmp/lego*     && lego --version

# cloudflared (opcjonalne wejście ruchu przez Cloudflare Tunnel) — statyczna binarka z wydań Cloudflare
RUN arch="${TARGETARCH:-amd64}"; \
    if [ "$CLOUDFLARED_VERSION" = "latest" ]; then base="https://github.com/cloudflare/cloudflared/releases/latest/download"; \
    else base="https://github.com/cloudflare/cloudflared/releases/download/${CLOUDFLARED_VERSION}"; fi; \
    wget -q -O /usr/local/bin/cloudflared "${base}/cloudflared-linux-${arch}" \
    && chmod +x /usr/local/bin/cloudflared \
    && cloudflared --version

WORKDIR /app

COPY shared /opt/deployra/shared
COPY gateway/requirements.txt /tmp/requirements.txt
RUN apk add --no-cache --virtual .build build-base libffi-dev \
    && pip install --no-cache-dir /opt/deployra/shared -r /tmp/requirements.txt \
    && apk del .build

COPY gateway/deployra_gateway ./deployra_gateway
# nginx.conf i skrypt przeładowania — bramka kopiuje je przy starcie do wolumenu, z którego czyta kontener nginx
COPY gateway/nginx /opt/deployra/nginx
RUN python -m compileall -q /app/deployra_gateway

LABEL deployra.component=gateway

ENV PYTHONUNBUFFERED=1 \
    DEPLOYRA_DATA=/var/lib/deployra-wg

EXPOSE 51820/udp 51821
CMD ["python", "-m", "deployra_gateway"]
