# The poller and the dashboard; compose.yaml runs one container of each.
FROM ghcr.io/astral-sh/uv:python3.13-bookworm-slim

# git clones the services; gh reviews pull requests. gh comes from GitHub's
# apt repository: Debian's is too old for `gh search prs --json`.
RUN apt-get update \
    && apt-get install --yes --no-install-recommends ca-certificates curl git \
    && curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg \
        -o /usr/share/keyrings/githubcli-archive-keyring.gpg \
    && echo "deb [signed-by=/usr/share/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" \
        > /etc/apt/sources.list.d/github-cli.list \
    && apt-get update \
    && apt-get install --yes --no-install-recommends gh \
    && rm -rf /var/lib/apt/lists/*

# The agents' language servers (Step 13), pinned; Go also runs the services'
# Go suites, and golangci-lint their lint_command. GO_VERSION is at least the
# newest `go` line in the services (gopls and golangci-lint are built with it
# and cannot load a module needing a newer Go) and the one gopls requires.
ARG GO_VERSION=1.27.4
ARG GOPLS_VERSION=v0.24.0
ARG GOLANGCI_LINT_VERSION=v2.14.0
# The version ps-analytics-backend's go.mod pins; swag versions generate
# different API docs.
ARG SWAG_VERSION=v1.16.6
RUN apt-get update \
    && apt-get install --yes --no-install-recommends nodejs npm \
    && rm -rf /var/lib/apt/lists/* \
    && npm install --global pyright@1.1.402 \
        typescript-language-server@4.3.4 typescript@5.8.3 \
    && curl -fsSL "https://go.dev/dl/go${GO_VERSION}.linux-$(dpkg --print-architecture).tar.gz" \
        | tar -xz -C /usr/local \
    && GOBIN=/usr/local/bin /usr/local/go/bin/go install \
        "golang.org/x/tools/gopls@${GOPLS_VERSION}" \
    && GOBIN=/usr/local/bin /usr/local/go/bin/go install \
        "github.com/golangci/golangci-lint/v2/cmd/golangci-lint@${GOLANGCI_LINT_VERSION}" \
    && GOBIN=/usr/local/bin /usr/local/go/bin/go install \
        "github.com/swaggo/swag/cmd/swag@${SWAG_VERSION}" \
    && rm -rf /root/go /root/.cache /root/.npm
ENV PATH="/usr/local/go/bin:$PATH"

# One credential for GitHub: GH_TOKEN, through gh, also for repo-map.yaml's
# SSH URLs.
RUN git config --system url."https://github.com/".insteadOf "git@github.com:" \
    && git config --system credential."https://github.com".helper "!gh auth git-credential"

# Claude Code refuses some modes as root, and nothing here needs it.
RUN useradd --create-home sdlc
WORKDIR /app
RUN mkdir -p /app/.sdlc /home/sdlc/.claude && chown sdlc /app /app/.sdlc /home/sdlc/.claude
USER sdlc

COPY --chown=sdlc pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY --chown=sdlc . .
ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1

CMD ["python", "-m", "src.main"]
