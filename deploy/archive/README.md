# Hosting the model portfolio archive (API + website)

This is how the public archive at <https://portfolio.orbitcashflow.com> runs. Two containers sit behind nginx on one
host:

```
            https://archive.example.com
                        │ nginx (TLS)
          ┌─────────────┴──────────────┐
          │ /api                       │ /
   portfolio-api :8770          portfolio-web :3010
   portfolio-models api         React site (Lovable, TanStack Start, Node)
   volume pm-archive:/data      built from its own repository
```

| File | Purpose |
|---|---|
| `run-portfolio-api.sh` | (Re)starts the API container with a working health check. Pass an image, default `portfolio-models:local` (or use `ghcr.io/ozanbayhan/portfolio-models:<version>`). |
| `nginx.conf.example` | HTTP → HTTPS redirect, `/api` → API, `/` → website, ACME webroot for certbot. |
| `web/Dockerfile` | Builds the website with bun and runs it on Node (`NITRO_PRESET=node-server`). Kept outside the website repository so the site builder does not touch it. |
| `web/deploy-portfolio-web.sh` | Receives the website source as a tar.gz on stdin, builds it, smoke-tests it on port 3011 and only then replaces the live container; keeps the previous image for rollback. |
| `web/github-deploy.yml.example` | GitHub Actions workflow for the website repository: on every push, pipe `git archive` over SSH to the deploy script. |

## API

```bash
docker volume create pm-archive
./run-portfolio-api.sh ghcr.io/ozanbayhan/portfolio-models:latest
```

Model portfolios live in the archive user's database inside the volume. Add or update them through the
[MCP server](../../docs/ai-assistants.md) (`save_model_portfolio`) or a short script run with
`docker exec -e PM_DATA_DIR=/data portfolio-api python script.py`. The API reloads within five minutes of a change and
refreshes prices after the BIST and US closes. See [docs/api.md](../../docs/api.md).

## Website

1. Put `web/Dockerfile` in `~/portfolio-web-deploy/` and `web/deploy-portfolio-web.sh` in `~/bin/` on the server.
2. Create a dedicated SSH key pair for deployments. Add the public key to `~/.ssh/authorized_keys` **restricted to the
   deploy script**:

   ```
   command="/home/<user>/bin/deploy-portfolio-web.sh",no-port-forwarding,no-agent-forwarding,no-X11-forwarding,no-pty ssh-ed25519 AAAA… deploy
   ```

   The key can then only start a deployment; it gives no shell.
3. In the website repository, add the secrets `DEPLOY_SSH_KEY` (private key), `DEPLOY_KNOWN_HOSTS`
   (`ssh-keyscan -t ed25519 <host>`) and `DEPLOY_TARGET` (`<user>@<host>`), and copy `web/github-deploy.yml.example` to
   `.github/workflows/deploy.yml`.

Every push to `main` — including the commits the site builder makes — is live about a minute later. A failed build or
smoke test leaves the live site unchanged.

## nginx and TLS

Copy `nginx.conf.example`, replace `archive.example.com`, create the webroot, and get a certificate with
`certbot certonly --webroot -w /var/www/archive.example.com -d archive.example.com`. Reload nginx after renewals
(e.g. a certbot `--deploy-hook`).
