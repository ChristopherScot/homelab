# Interactive Claude Code session image for in-cluster pods, driven remotely
# via /remote-control (claude.ai/code + mobile). Carries the toolset used to
# operate this homelab: git, kubectl, helm, jq, yq, gh, plus the Claude CLI.
# trixie (Debian 13, GLIBC 2.41) — bookworm's GLIBC 2.36 is too old for the
# tree-sitter CLI LazyVim/nvim-treesitter use (needs GLIBC_2.39+), which broke
# grammar builds + cascaded into LSP/parse errors.
#
# Rebuilt by .github/workflows/claude-pod-image.yml: pushing to main with
# changes under claude-pods/ builds and pushes ghcr.io/christopherscot/
# claude-pod:latest. To build a branch, `gh workflow run
# claude-pod-image.yml --ref <branch>`. argocd-image-updater sees the new
# :latest digest within its poll interval and rolls the StatefulSet and
# the dispatcher Deployment itself; the CronJobs pick the new digest up
# on their next run. There is nothing to restart by hand (see
# kustomization.yaml).
# Built from the reviewed dispatcher source; shares its typed wire contract.
FROM golang:1.27 AS kaneo-worker
ARG KANEO_WORKER_REF=274dc3bfcbd293667ae45cebb72f2f792e885382
WORKDIR /src
RUN git init -q \
    && git fetch --depth=1 https://github.com/ChristopherScot/kaneo-dispatcher.git "${KANEO_WORKER_REF}" \
    && git checkout --quiet --detach FETCH_HEAD \
    && test "$(git rev-parse HEAD)" = "${KANEO_WORKER_REF}" \
    && CGO_ENABLED=0 go build -mod=readonly -o /out/kaneo-worker ./cmd/kaneo-worker

FROM node:22-trixie-slim

ARG CLAUDE_CODE_VERSION=2.1.325
# kubectl pinned near the cluster's k3s 1.30 (avoid large version skew).
ARG KUBECTL_VERSION=v1.30.6
# helm kept on v3 (v4 is a breaking major; chart compat).
ARG HELM_VERSION=v3.16.4
ARG YQ_VERSION=v4.53.2
ARG KANEO_CLI_VERSION=cli-v0.1.1
ARG GO_VERSION=1.26.3
ARG TOFU_VERSION=1.12.0
ARG NVIM_VERSION=v0.12.2
# UTF-8 locale so multibyte glyphs (starship ❯, eza/nvim icons) render instead
# of garbling to "__". The slim base leaves LANG unset -> programs default to
# the C locale and mangle UTF-8. C.UTF-8 is built in, no locale-gen needed.
ENV LANG=C.UTF-8 \
    LC_ALL=C.UTF-8

RUN apt-get update && apt-get install -y --no-install-recommends \
      git curl ca-certificates jq openssh-client less vim ripgrep gnupg \
      tmux unzip build-essential procps util-linux \
      zsh fzf fd-find \
    && rm -rf /var/lib/apt/lists/*

# Neovim — latest from the official release tarball (Debian's apt nvim is far
# too old for modern lazy.nvim/treesitter/telescope).
RUN curl -fsSL "https://github.com/neovim/neovim/releases/download/${NVIM_VERSION}/nvim-linux-x86_64.tar.gz" \
      | tar -xz -C /opt \
    && ln -s /opt/nvim-linux-x86_64/bin/nvim /usr/local/bin/nvim

# eza (modern ls) — from the official apt repo
RUN mkdir -p /etc/apt/keyrings \
    && curl -fsSL https://raw.githubusercontent.com/eza-community/eza/main/deb.asc \
      | gpg --dearmor -o /etc/apt/keyrings/gierens.gpg \
    && echo "deb [signed-by=/etc/apt/keyrings/gierens.gpg] http://deb.gierens.de stable main" \
      > /etc/apt/sources.list.d/gierens.list \
    && apt-get update && apt-get install -y --no-install-recommends eza \
    && rm -rf /var/lib/apt/lists/*

# starship prompt + zoxide (smart cd) — official installers to /usr/local/bin
RUN curl -fsSL https://starship.rs/install.sh | sh -s -- -y \
    && curl -fsSL https://raw.githubusercontent.com/ajeetdsouza/zoxide/main/install.sh \
      | sh -s -- --bin-dir /usr/local/bin

# kubectl
RUN curl -fsSLo /usr/local/bin/kubectl \
      "https://dl.k8s.io/release/${KUBECTL_VERSION}/bin/linux/amd64/kubectl" \
    && chmod +x /usr/local/bin/kubectl

# helm
RUN curl -fsSL "https://get.helm.sh/helm-${HELM_VERSION}-linux-amd64.tar.gz" \
      | tar -xz -C /tmp && mv /tmp/linux-amd64/helm /usr/local/bin/helm \
    && rm -rf /tmp/linux-amd64

# yq
RUN curl -fsSLo /usr/local/bin/yq \
      "https://github.com/mikefarah/yq/releases/download/${YQ_VERSION}/yq_linux_amd64" \
    && chmod +x /usr/local/bin/yq

# kaneo CLI — the pods' work queue lives on the Kaneo board, and this is how
# they read and move cards. Upstream ships it alongside the server, so a
# schema change arrives as a version bump here rather than as a silently
# empty jq filter at 2am. Checksum-verified: it runs with an API key that can
# move every card on the board.
RUN curl -fsSLo /tmp/kaneo "https://github.com/usekaneo/kaneo/releases/download/${KANEO_CLI_VERSION}/kaneo-linux-x64" \
    && curl -fsSLo /tmp/kaneo.sums "https://github.com/usekaneo/kaneo/releases/download/${KANEO_CLI_VERSION}/SHA256SUMS" \
    && grep ' kaneo-linux-x64$' /tmp/kaneo.sums | awk '{print $1}' > /tmp/kaneo.want \
    && echo "$(cat /tmp/kaneo.want)  /tmp/kaneo" | sha256sum -c - \
    && install -m 0755 /tmp/kaneo /usr/local/bin/kaneo \
    && rm -f /tmp/kaneo /tmp/kaneo.sums /tmp/kaneo.want

# gh CLI
RUN curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg \
      | dd of=/usr/share/keyrings/githubcli-archive-keyring.gpg \
    && echo "deb [arch=amd64 signed-by=/usr/share/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" \
      > /etc/apt/sources.list.d/github-cli.list \
    && apt-get update && apt-get install -y --no-install-recommends gh \
    && rm -rf /var/lib/apt/lists/*

# Google Cloud SDK (gcloud) — for the GCP deployment target: Secret Manager,
# Artifact Registry, GCE. Core + gke-gcloud-auth-plugin (GKE auth) + gsutil.
# One image serves both homelab (kubectl/helm) and GCP envs.
RUN curl -fsSL https://packages.cloud.google.com/apt/doc/apt-key.gpg \
      | gpg --dearmor -o /usr/share/keyrings/cloud.google.gpg \
    && echo "deb [signed-by=/usr/share/keyrings/cloud.google.gpg] https://packages.cloud.google.com/apt cloud-sdk main" \
      > /etc/apt/sources.list.d/google-cloud-sdk.list \
    && apt-get update && apt-get install -y --no-install-recommends \
      google-cloud-cli google-cloud-cli-gke-gcloud-auth-plugin \
    && rm -rf /var/lib/apt/lists/*

# Go
RUN curl -fsSL "https://go.dev/dl/go${GO_VERSION}.linux-amd64.tar.gz" \
      | tar -xz -C /usr/local
ENV PATH=$PATH:/usr/local/go/bin:/home/node/go/bin
ENV GOPATH=/home/node/go

# Go LSP + tooling installed to /usr/local/bin so they are ALWAYS on PATH,
# independent of the (PVC-mounted) home shell config. gopls = the Go LSP that
# LazyVim attaches; gofumpt/goimports for formatting. (dlv installed below.)
RUN GOBIN=/usr/local/bin /usr/local/go/bin/go install golang.org/x/tools/gopls@latest \
    && GOBIN=/usr/local/bin /usr/local/go/bin/go install golang.org/x/tools/cmd/goimports@latest \
    && GOBIN=/usr/local/bin /usr/local/go/bin/go install mvdan.cc/gofumpt@latest \
    && /usr/local/go/bin/go clean -cache -modcache

# OpenTofu (open-source Terraform; `tofu` CLI)
RUN curl -fsSLo /tmp/tofu.zip \
      "https://github.com/opentofu/opentofu/releases/download/v${TOFU_VERSION}/tofu_${TOFU_VERSION}_linux_amd64.zip" \
    && unzip -o /tmp/tofu.zip tofu -d /usr/local/bin && rm /tmp/tofu.zip

# Dev-experience CLI tools:
#   lazygit  — git TUI (heavy git workflow in these pods)
#   delta    — syntax-highlighted git diffs/pager
#   direnv   — per-repo env via .envrc
ARG LAZYGIT_VERSION=0.44.1
ARG DELTA_VERSION=0.18.2
ARG DIRENV_VERSION=2.35.0
RUN curl -fsSL "https://github.com/jesseduffield/lazygit/releases/download/v${LAZYGIT_VERSION}/lazygit_${LAZYGIT_VERSION}_Linux_x86_64.tar.gz" \
      | tar -xz -C /usr/local/bin lazygit \
    && curl -fsSL "https://github.com/dandavison/delta/releases/download/${DELTA_VERSION}/delta-${DELTA_VERSION}-x86_64-unknown-linux-gnu.tar.gz" \
      | tar -xz -C /tmp \
    && mv "/tmp/delta-${DELTA_VERSION}-x86_64-unknown-linux-gnu/delta" /usr/local/bin/ \
    && rm -rf "/tmp/delta-${DELTA_VERSION}-x86_64-unknown-linux-gnu" \
    && curl -fsSLo /usr/local/bin/direnv \
      "https://github.com/direnv/direnv/releases/download/v${DIRENV_VERSION}/direnv.linux-amd64" \
    && chmod +x /usr/local/bin/direnv

# Go debugger (delve) for in-editor DAP debugging of Go.
RUN GOBIN=/usr/local/bin /usr/local/go/bin/go install github.com/go-delve/delve/cmd/dlv@latest \
    && /usr/local/go/bin/go clean -cache -modcache

# croc — secure relay-based file transfer between any two networks (no inbound
# connectivity needed). Used to pull files into a pod from a laptop on a
# different network: `croc send <file>` there, `croc --yes <code>` here.
# v10.4.4 was deleted upstream, which 404'd the download and broke every
# image build from 2026-09-18 on. Pins to a tag that exists.
ARG CROC_VERSION=v11.5.5
RUN curl -fsSL "https://github.com/schollz/croc/releases/download/${CROC_VERSION}/croc_${CROC_VERSION}_Linux-64bit.tar.gz" \
      | tar -xz -C /tmp croc && mv /tmp/croc /usr/local/bin/croc \
    && chmod +x /usr/local/bin/croc

# Claude Code CLI + TypeScript toolchain (node base already present).
# agent-browser = browser-automation CLI for agents. NO `agent-browser install`
# here: it would download a local Chrome, but this image ships no browser/display
# and runs rootless — the browser lives in Kernel's cloud (kernel.sh) and
# agent-browser connects out over CDP. See the `kernel` skill + `kbrowser`.
RUN npm install -g \
      @anthropic-ai/claude-code@${CLAUDE_CODE_VERSION} \
      agent-browser \
      typescript ts-node tsx

# Let the `node` user (uid 1000) own the global npm tree so Claude Code's
# auto-update can actually write. Without this it fails every launch with
# "no write permission to npm prefix" and the pod silently stays pinned to
# whatever version the image shipped — which is how these pods ended up too
# old to run newer models.
# claude-code ships its ~280MB binary twice: bin/claude.exe (what
# /usr/local/bin/claude symlinks to) and the platform package under
# node_modules. Identical content, separate inodes. Hardlink them — same
# bytes on disk once instead of twice, no behaviour change. Note the .exe
# name is cosmetic; both are ELF, and this one is the binary that runs.
#
# The chown MUST share this layer. A hardlink does not survive a later
# RUN: the overlay copies both paths up into the new layer as independent
# files, silently undoing the dedupe. Linking and chowning together was
# the difference between 3.3G and 3.0G.
#
# The chown itself lets Claude Code's auto-update write as uid 1000.
# Without it every launch fails with "no write permission to npm prefix"
# and the pod stays pinned to whatever the image shipped — which is how
# these pods ended up too old to run newer models.
RUN set -eu; \
    a=/usr/local/lib/node_modules/@anthropic-ai/claude-code/bin/claude.exe; \
    b=/usr/local/lib/node_modules/@anthropic-ai/claude-code/node_modules/@anthropic-ai/claude-code-linux-x64/claude; \
    if [ -f "$a" ] && [ -f "$b" ] && cmp -s "$a" "$b"; then ln -f "$a" "$b"; fi; \
    chown -R 1000:1000 \
      /usr/local/lib/node_modules \
      /usr/local/bin \
      /usr/local/share

# Neovim: LazyVim distribution — full IDE-grade setup (LSP, autocomplete via
# mason, treesitter, telescope, lazygit integration, formatters, DAP debugging,
# neotest) preconfigured + maintained. We enable language + tooling EXTRAS via
# lazyvim.json: Go (gopls + delve DAP + neotest-go), TypeScript (ts LSP +
# js-debug DAP + vitest), Terraform, plus the dap, neotest, and formatting
# extras. Plugins themselves install on first `nvim` launch (network needed).
COPY nvim-options.lua /tmp/nvim-options.lua
RUN git clone --depth 1 https://github.com/LazyVim/starter /home/node/.config/nvim \
    && rm -rf /home/node/.config/nvim/.git \
    && cat /tmp/nvim-options.lua >> /home/node/.config/nvim/lua/config/options.lua \
    && rm /tmp/nvim-options.lua \
    && printf '%s\n' \
      '{' \
      '  "extras": [' \
      '    "lazyvim.plugins.extras.coding.yanky",' \
      '    "lazyvim.plugins.extras.dap.core",' \
      '    "lazyvim.plugins.extras.test.core",' \
      '    "lazyvim.plugins.extras.editor.telescope",' \
      '    "lazyvim.plugins.extras.formatting.prettier",' \
      '    "lazyvim.plugins.extras.lang.go",' \
      '    "lazyvim.plugins.extras.lang.typescript",' \
      '    "lazyvim.plugins.extras.lang.terraform",' \
      '    "lazyvim.plugins.extras.lang.json",' \
      '    "lazyvim.plugins.extras.lang.docker",' \
      '    "lazyvim.plugins.extras.lang.markdown"' \
      '  ],' \
      '  "news": { "NEWS.md": "10000" },' \
      '  "version": 8' \
      '}' \
      > /home/node/.config/nvim/lazyvim.json \
    && chown -R 1000:1000 /home/node/.config
# Disable yanky's system-clipboard sync (a FocusGained OSC 52 read that popped
# the macOS "attempting to read from the clipboard" prompt). See nvim-options.lua.
COPY --chown=1000:1000 nvim-clipboard.lua /home/node/.config/nvim/lua/plugins/clipboard.lua

# Shell: oh-my-zsh + starship + zoxide + eza aliases (nexxeln-style workflow).
# PATH/exports/aliases/starship go in $ZSH_CUSTOM (sourced after oh-my-zsh.sh).
# BUT zoxide + direnv MUST init at the very END of .zshrc (they warn / mis-hook
# otherwise — $ZSH_CUSTOM runs mid-omz, not last), so those two are appended to
# the tail of .zshrc instead.
RUN su node -c 'sh -c "$(curl -fsSL https://raw.githubusercontent.com/ohmyzsh/ohmyzsh/master/tools/install.sh)" "" --unattended' \
    && printf '%s\n' \
      'export PATH=$PATH:/usr/local/go/bin:$HOME/go/bin' \
      'export GOPATH=$HOME/go' \
      'eval "$(starship init zsh)"' \
      'alias ls="eza --icons --git"' \
      'alias ll="eza -l -g --icons --git"' \
      'alias la="eza -la -g --icons --git"' \
      'alias cd="z"' \
      'alias vim="nvim"' \
      'alias fd="fdfind"' \
      'alias lg="lazygit"' \
      > /home/node/.oh-my-zsh/custom/zz-workflow.zsh \
    && printf '%s\n' \
      '' \
      '# direnv + zoxide at the END of .zshrc. Both hook precmd/chpwd; the zoxide' \
      '# doctor warns unless ITS hook is registered LAST, so zoxide MUST init' \
      '# after direnv (and everything else).' \
      'eval "$(direnv hook zsh)"' \
      'eval "$(zoxide init zsh)"' \
      >> /home/node/.zshrc \
    && chown -R 1000:1000 /home/node/.oh-my-zsh /home/node/.zshrc

# Global git config: delta as pager + diff highlighter (nice colored diffs).
RUN git config --system core.pager delta \
    && git config --system interactive.diffFilter "delta --color-only" \
    && git config --system delta.navigate true \
    && git config --system delta.line-numbers true \
    && git config --system merge.conflictStyle zdiff3

# tmux config: focus-events (Claude Code wants it), UTF-8, mouse, big
# scrollback, sane keybindings, a clean status bar, and tmux-resurrect/
# continuum for session persistence. tpm is vendored into the skel home; the
# entrypoint installs the plugins on first boot.
COPY tmux.conf /home/node/.tmux.conf
RUN git clone --depth 1 https://github.com/tmux-plugins/tpm /home/node/.tmux/plugins/tpm \
    && chown -R 1000:1000 /home/node/.tmux.conf /home/node/.tmux

# Baked base ~/.claude.json with NON-SECRET UX flags so fresh homes skip the
# interactive prompts the auto-start `claude remote-control` server can't
# answer: /workspace trust + the Remote Control enable dialog + onboarding.
# The personal login (oauthAccount / .credentials.json) is NEVER baked — it's
# added per-user by interactive `/login`, which merges into this base (seeding
# is no-clobber and only runs on an empty home, so login state wins).
RUN printf '%s\n' \
      '{' \
      '  "hasCompletedOnboarding": true,' \
      '  "remoteDialogSeen": true,' \
      '  "projects": {' \
      '    "/workspace": {' \
      '      "hasTrustDialogAccepted": true,' \
      '      "hasCompletedProjectOnboarding": true' \
      '    }' \
      '  }' \
      '}' \
      > /home/node/.claude.json \
    && chown 1000:1000 /home/node/.claude.json

# Default the node user to zsh (the configured shell above).
RUN chsh -s /usr/bin/zsh node

# Claude skills baked into the home so fresh pods discover them (seeded to $HOME
# from /opt/home-skel on first boot): the `kernel` skill routes browser work to
# a Kernel cloud browser via `kbrowser`, and the `agent-browser` stub points at
# the bundled CLI guide. Both deliberately avoid a local `agent-browser install`
# (no browser/display/root in this image).
COPY --chown=1000:1000 skills/ /home/node/.claude/skills/

# Claude Code's user settings, carrying DISABLE_UPDATES=1.
#
# These pods pin their version here, in CLAUDE_CODE_VERSION, and ship the
# ~215MB native binary in the image. Letting Claude Code update itself at
# runtime undoes that in three ways, all of which bit on 2026-11-14: the
# in-place upgrade removes bin/claude.exe and leaves the package's own
# "native binary not installed" stub in its place, so `claude` is absent
# from PATH for the minutes the download takes - a stage that starts in
# that window dies rc=127 and parks its card. It also rewrites the
# hardlinked binary the dedupe above saves 280MB with. And it leaves the
# pod on a version nobody chose.
#
# DISABLE_UPDATES, not DISABLE_AUTOUPDATER: the latter only stops the
# background check, and `claude update` still works. Upstream says as much
# for the shared-storage case, which is the same hazard - "an auto-update
# of an npm installation on one machine ... removes the binary that
# sessions on other machines are running. Setting DISABLE_AUTOUPDATER
# alone isn't enough."
#
# The trade is that version bumps are now a deliberate image rebuild. That
# matters when a new model needs a newer Claude Code than the pin.
COPY --chown=1000:1000 claude-settings.json /home/node/.claude/settings.json

# Machine-wide instructions are outside the persistent HOME, so existing
# sessions receive them on their next image without rewriting user files.
COPY pod-resources.md /etc/claude-code/CLAUDE.md

# Snapshot the baked home (oh-my-zsh, nvim config, .zshrc, etc.) to a pristine
# skeleton. At runtime /home/node is mounted on a persistent PVC, which would
# shadow these; the entrypoint seeds an empty home from /opt/home-skel on first
# boot so the dotfiles persist AND remain user-editable.
RUN cp -a /home/node /opt/home-skel && chown -R 1000:1000 /opt/home-skel

# Work-layout script for the `rclaude N` command (nvim + claude + shell).
COPY rclaude-layout.sh /usr/local/bin/rclaude-layout
# tmux-sessionizer: fzf-jump to a per-repo tmux session (<prefix>f).
COPY tmux-sessionizer.sh /usr/local/bin/tmux-sessionizer
# dp: deploy-ephemeral wrapper (deploy to webapp--$OWNER or an explicit env).
COPY dp.sh /usr/local/bin/dp
# Boot orchestration — the pod's entrypoint (was an inline command in the
# StatefulSet; baked here now that it's stable + testable).
COPY entrypoint.sh /usr/local/bin/entrypoint
# kbrowser: provision a Kernel cloud browser + wire agent-browser to it over CDP
# (this image has no local browser). Reads KERNEL_API_KEY from the env.
COPY kbrowser.sh /usr/local/bin/kbrowser

# Ticket->PR pipeline. Work starts when a card moves on the Kaneo board,
# not on a clock: the dispatcher (github.com/ChristopherScot/kaneo-dispatcher, its own
# image) receives the webhook and execs one of these three in the pod
# that owns that stage. pod 0 authors, pod 2 hunts for bugs, pod 1 gives
# an independent merge verdict.
#
# The CronJobs that used to run these on a clock were removed 2026-11-10;
# the dispatcher is the only caller now.
# Prompt instructions and task context come from immutable dispatcher commands.
# Only the local tool permission settings ship in this image.
COPY --from=kaneo-worker /out/kaneo-worker /usr/local/bin/kaneo-worker
COPY --chmod=0755 stop-worker.sh /usr/local/bin/stop-kaneo-worker
COPY --chmod=0755 stage-author.sh /usr/local/bin/stage-author
COPY --chmod=0755 stage-merge.sh /usr/local/bin/stage-merge
COPY --chmod=0755 stage-test.sh  /usr/local/bin/stage-test
# Disk maintenance and the account helper still used by desloppify.
COPY lib/ /usr/local/share/claude-pods/lib/
COPY prompts/ /usr/local/share/claude-pods/prompts/
# The scoped Bash allow-list ships inside prompts/ (copied above). It
# lives there rather than beside the manifests because Argo, in the
# directory mode this app used before kustomization.yaml, parsed every
# top-level .json in claude-pods/ as a Kubernetes manifest — a settings file
# there has no 'kind' and broke the whole Application's sync.

RUN chmod +x /usr/local/bin/rclaude-layout /usr/local/bin/tmux-sessionizer /usr/local/bin/dp /usr/local/bin/entrypoint /usr/local/bin/kbrowser

# Run as the base image's existing UID-1000 user (node). Its HOME (/home/node)
# is where Claude login/session state lives — we persist that on a PVC so the
# /remote-control login survives pod restarts.
USER node
WORKDIR /workspace

# Keepalive entrypoint: the pod stays up; you `kubectl exec -it` to attach,
# start an interactive `claude`, then run /remote-control to drive it from
# any device. (Claude isn't started here so attaching gives a clean TTY.)
CMD ["sleep", "infinity"]
