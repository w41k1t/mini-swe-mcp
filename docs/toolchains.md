# Custom Toolchains & Podman Support

The default `mini-swe-sandbox:local` image stays intentionally lean (`python3`, `git`, `rg`, `fd`, `jq`, `curl`, `build-essential`, `procps`, `util-linux`). You can layer language toolchains cleanly without weakening sandbox hardening.

---

## 1. Extra Debian Packages (Go, Rust, Java, CMake, SQLite, …)

Set `EXTRA_APT_PACKAGES` in `.env` (space-separated) and rebuild:

```dotenv
EXTRA_APT_PACKAGES="golang-go cargo openjdk-17-jdk cmake"
```

```bash
docker compose up -d --build --force-recreate
```

---

## 2. Node.js 24 Toolchain Overlay

Use the built-in multi-stage `sandbox-node` target via `docker-compose.node.yml`:

```bash
docker compose -f docker-compose.yml -f docker-compose.node.yml up -d --build --force-recreate
docker exec mini-swe-mcp-sandbox node --version
```

You can stack overlays freely (for example Node 24 + read-only review):

```bash
docker compose -f docker-compose.yml -f docker-compose.node.yml -f docker-compose.review.yml up -d --force-recreate
```

Or use the Node image directly in `stdio` mode:

```bash
mini-swe-mcp stdio --workspace ~/mcp-workspace --image mini-swe-sandbox-node:local
```

---

## 3. Temporary Outbound Network for Package Installs

Because the container rootfs is read-only and offline by default, install dependencies into `/workspace/<repo>/.venv` or `node_modules` (caches already point to `/tmp/.cache`):

```bash
# Enable bridge networking temporarily
docker compose -f docker-compose.yml -f docker-compose.net.yml up -d --force-recreate

# Return to strict offline isolation
docker compose up -d --force-recreate
```

In `stdio` mode, simply toggle `--net`.

---

## 4. Using Podman Instead of Docker

`mini-swe-mcp` supports rootless Podman via `DOCKER_BIN=podman` or `--docker-bin podman`:

```bash
podman build -t mini-swe-sandbox:local .
mini-swe-mcp doctor --docker-bin podman
mini-swe-mcp stdio --docker-bin podman --workspace ~/mcp-workspace
```

---

## 5. Custom Multi-Stage Targets

To maintain a team-specific toolchain, extend `FROM base AS sandbox-custom` in `Dockerfile` (keeping `USER dev` and `CMD ["sleep", "infinity"]`) and pass `--image mini-swe-sandbox-custom:local` or create a tiny `docker-compose.custom.yml` override.
