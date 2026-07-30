FROM python:3.11-slim

RUN sed -i 's/^Components: main$/Components: main contrib/' \
        /etc/apt/sources.list.d/debian.sources \
    && apt-get update \
    && echo ttf-mscorefonts-installer \
        msttcorefonts/accepted-mscorefonts-eula select true \
        | debconf-set-selections \
    && apt-get install -y --no-install-recommends osmium-tool build-essential \
        ttf-mscorefonts-installer \
    && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir pillow shapely pyrosm

WORKDIR /app
COPY python/ python/
COPY cartopolis/ cartopolis/
COPY docker/entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

ENTRYPOINT ["/entrypoint.sh"]
