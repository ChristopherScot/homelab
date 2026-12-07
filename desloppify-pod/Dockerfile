# The desloppify pod's image. Independent of claude-pods/ — that image is
# for interactive sessions and the nightly ticket pipeline, and nothing
# here belongs in it.
#
# Rebuilt by .github/workflows/desloppify-image.yml: pushing to main with
# changes under desloppify-pod/ builds and pushes
# ghcr.io/christopherscot/desloppify-pod:latest. To build a branch,
# `gh workflow run desloppify-image.yml --ref <branch>`.
#
# Built from the repo root, not desloppify-pod/, so it can take
# claude-pods/lib/claude-account.sh - one copy of the account
# failover serving both images rather than two to keep in step.
#
# node, not python, as the base: desloppify's TypeScript detectors shell
# out to npx, tsc, eslint, knip and vitest, and the agent runs `yarn lint`
# against the code it just changed. Python is the easier of the two to add.
FROM node:22-trixie-slim

ARG CLAUDE_CODE_VERSION=2.1.310
ARG FALLOW_VERSION=3.50.0
ARG ZIZMOR_VERSION=1.33.1
ARG QLTY_VERSION=0.674.0
ARG QLTY_SHA256=dab85546a700ed5e7529ac9e1e87e4dde11c1f92cb8d3b7c7c16585dc69b9664

# git and gh for the clone and the pull requests; python for desloppify;
# build-essential because several of its analysers build native extensions.
RUN apt-get update && apt-get install -y --no-install-recommends \
      git curl ca-certificates jq less openssl \
      python3 python3-venv python3-dev build-essential \
    && mkdir -p /etc/apt/keyrings \
    && curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg \
         -o /etc/apt/keyrings/githubcli-archive-keyring.gpg \
    && chmod go+r /etc/apt/keyrings/githubcli-archive-keyring.gpg \
    && echo "deb [arch=amd64 signed-by=/etc/apt/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" \
         > /etc/apt/sources.list.d/github-cli.list \
    && apt-get update && apt-get install -y --no-install-recommends gh \
    && rm -rf /var/lib/apt/lists/*

# gh stack: nightly PRs build on the previous night's unmerged work
# rather than each cutting from the integration branch and conflicting.
ARG GH_STACK_VERSION=v0.2.0
ARG GH_STACK_SHA256=577065033b49d4505730ea0ad43ab1b0374b0d9b1308e9765647a6aa8eba3cb7
RUN curl -fsSL -o /tmp/gh-stack \
      "https://github.com/github/gh-stack/releases/download/${GH_STACK_VERSION}/linux-amd64" \
    && echo "${GH_STACK_SHA256}  /tmp/gh-stack" | sha256sum -c - \
    && install -D -m 755 /tmp/gh-stack /opt/gh-data/gh/extensions/gh-stack/gh-stack \
    && rm /tmp/gh-stack \
    && printf '#!/bin/sh\nXDG_DATA_HOME=/opt/gh-data exec /usr/bin/gh "$@"\n' > /usr/local/bin/gh \
    && chmod 755 /usr/local/bin/gh

# yarn 4 via corepack: the repo pins its own release in .yarn/, and
# corepack honours the packageManager field rather than overriding it.
RUN corepack enable

# The venv keeps pip clear of the site-packages Debian manages.
ENV DESLOPPIFY_VENV=/opt/desloppify-venv
RUN python3 -m venv "$DESLOPPIFY_VENV" \
    && "$DESLOPPIFY_VENV/bin/pip" install --no-cache-dir --upgrade pip \
    && "$DESLOPPIFY_VENV/bin/pip" install --no-cache-dir \
         "desloppify[full]" claude-agent-sdk jsonschema "zizmor==${ZIZMOR_VERSION}"
ENV PATH="/opt/desloppify-venv/bin:${PATH}"


# The Agent SDK spawns this binary, which is what authenticates the run
# against the subscription rather than the API.
RUN npm install -g "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}" \
         "fallow@${FALLOW_VERSION}" \
    && npm cache clean --force

ARG PLAYWRIGHT_VERSION=1.55.0
ARG PIXELMATCH_VERSION=5.3.0
ARG PNGJS_VERSION=7.0.0
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright
RUN npm install -g "playwright@${PLAYWRIGHT_VERSION}" "pixelmatch@${PIXELMATCH_VERSION}" "pngjs@${PNGJS_VERSION}" \
    && playwright install --with-deps chromium \
    && chmod -R a+rX /opt/ms-playwright \
    && npm cache clean --force && rm -rf /var/lib/apt/lists/*

# qlty ships as a release tarball, verified against the checksum pinned above.
RUN curl -fsSL -o /tmp/qlty.tar.xz \
      "https://github.com/qltysh/qlty/releases/download/v${QLTY_VERSION}/qlty-x86_64-unknown-linux-gnu.tar.xz" \
    && echo "${QLTY_SHA256}  /tmp/qlty.tar.xz" | sha256sum -c - \
    && tar -xJf /tmp/qlty.tar.xz -C /tmp \
    && install -m 755 /tmp/qlty-x86_64-unknown-linux-gnu/qlty /usr/local/bin/qlty \
    && rm -rf /tmp/qlty.tar.xz /tmp/qlty-x86_64-unknown-linux-gnu \
    && qlty --version

# Go for the quality source's Go repos: the toolchain to build and test
# them, and the detectors. golangci-lint ships a release tarball checked
# against the checksum pinned here; deadcode and govulncheck build from
# pinned module versions, which the Go checksum database verifies.
ARG GO_VERSION=1.27.4
ARG GO_SHA256=7226736c2339719cda28fbf3a54d71aa63bcefe376e98cef00034268dab24840
ARG GOLANGCI_LINT_VERSION=2.15.0
ARG GOLANGCI_LINT_SHA256=9b7fe6a6bf6334b98decf8d86b11415ea7889afdabdd1959fdce23af2a9ebcea
ARG X_TOOLS_VERSION=v0.53.0
ARG X_VULN_VERSION=v1.10.0
RUN curl -fsSL -o /tmp/go.tar.gz "https://go.dev/dl/go${GO_VERSION}.linux-amd64.tar.gz" \
    && echo "${GO_SHA256}  /tmp/go.tar.gz" | sha256sum -c - \
    && tar -xzf /tmp/go.tar.gz -C /usr/local \
    && rm /tmp/go.tar.gz \
    && curl -fsSL -o /tmp/golangci.tar.gz \
      "https://github.com/golangci/golangci-lint/releases/download/v${GOLANGCI_LINT_VERSION}/golangci-lint-${GOLANGCI_LINT_VERSION}-linux-amd64.tar.gz" \
    && echo "${GOLANGCI_LINT_SHA256}  /tmp/golangci.tar.gz" | sha256sum -c - \
    && tar -xzf /tmp/golangci.tar.gz -C /tmp \
    && install -m 755 "/tmp/golangci-lint-${GOLANGCI_LINT_VERSION}-linux-amd64/golangci-lint" /usr/local/bin/ \
    && rm -rf /tmp/golangci.tar.gz "/tmp/golangci-lint-${GOLANGCI_LINT_VERSION}-linux-amd64" \
    && export GOBIN=/usr/local/bin GOPATH=/tmp/gopath GOCACHE=/tmp/gocache \
    && /usr/local/go/bin/go install "golang.org/x/tools/cmd/deadcode@${X_TOOLS_VERSION}" \
    && /usr/local/go/bin/go install "golang.org/x/vuln/cmd/govulncheck@${X_VULN_VERSION}" \
    && rm -rf /tmp/gopath /tmp/gocache \
    && golangci-lint --version && deadcode -h 2>&1 | head -1 && govulncheck -version
ENV PATH="${PATH}:/usr/local/go/bin"

COPY --chmod=755 desloppify-pod/nightly-desloppify.sh desloppify-pod/quality-repos.sh desloppify-pod/github-app-token \
     desloppify-pod/quality-evidence-preview \
     desloppify-pod/quality-ci-checks \
     desloppify-pod/github-token-broker.py \
     desloppify-pod/verify-token-scope.sh /usr/local/bin/
COPY desloppify-pod/policy.py desloppify-pod/report.py desloppify-pod/run.py desloppify-pod/pr_scorecard.py /usr/local/share/desloppify-pod/
COPY desloppify-pod/quality.py desloppify-pod/findings.py desloppify-pod/ledger.py desloppify-pod/scorecard.py \
     desloppify-pod/planner.py desloppify-pod/gate.py desloppify-pod/repo_profile.py \
     desloppify-pod/evidence.py desloppify-pod/procs.py desloppify-pod/proofs.py desloppify-pod/untrusted.py desloppify-pod/prompts.py \
     desloppify-pod/conventions.py \
     desloppify-pod/quality-steps.sh \
     desloppify-pod/fallowrc.json desloppify-pod/qlty.toml desloppify-pod/golangci.toml \
     /usr/local/share/desloppify-pod/
# Account selection is shared with the session pods. Only this file, not
# the rest of claude-pods/lib - the kubectl and Kaneo helpers there have
# no use here.
COPY claude-pods/lib/claude-account.sh /usr/local/share/claude-pods/lib/claude-account.sh
COPY desloppify-pod/evidence/ /usr/local/share/desloppify-pod/evidence/
COPY desloppify-pod/prompts/ /usr/local/share/desloppify-pod/prompts/
COPY --chmod=755 desloppify-pod/git-hooks/ /usr/local/share/desloppify-pod/git-hooks/

# Runs as the base image's node user. $HOME holds the Claude CLI's state
# and is persisted on a PVC.
USER node
ENV HOME=/home/node
RUN gh stack --help >/dev/null
WORKDIR /workspace

CMD ["sleep", "infinity"]
