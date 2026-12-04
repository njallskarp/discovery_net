FROM node:22-bookworm-slim AS frontend

WORKDIR /ui
COPY research-team-ui/package.json research-team-ui/package-lock.json ./
RUN npm ci
COPY research-team-ui ./
RUN npm run build

FROM node:22-bookworm-slim AS gemini-cli

ARG GEMINI_CLI_VERSION=0.56.0
RUN npm install --prefix /opt/gemini "@google/gemini-cli@${GEMINI_CLI_VERSION}"

FROM python:3.12.11-slim-bookworm@sha256:519591d6871b7bc437060736b9f7456b8731f1499a57e22e6c285135ae657bf7

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DISCOVERY_RESEARCH_TEAM_ROOT=/var/lib/research-team

RUN apt-get update \
    && apt-get install --yes --no-install-recommends git openssh-client libstdc++6 \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 research-team \
    && useradd --uid 10001 --gid research-team --create-home research-team

WORKDIR /opt/discovery-net

COPY pyproject.toml LICENSE ./
COPY src ./src
COPY --from=frontend /ui/dist ./src/discovery_net/research_team/static
COPY --from=gemini-cli /usr/local/bin/node /usr/local/bin/node
COPY --from=gemini-cli /opt/gemini /opt/gemini
RUN ln -s /opt/gemini/node_modules/.bin/gemini /usr/local/bin/gemini \
    && gemini --version \
    && python -m pip install --no-cache-dir . \
    && mkdir -p /var/lib/research-team \
    && chown research-team:research-team /var/lib/research-team

USER research-team

EXPOSE 8787

CMD ["research-team-dashboard", "--host", "0.0.0.0", "--port", "8787"]
