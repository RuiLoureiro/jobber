# Deploying jobber to the Netcup server. See the README's "Deploy".

host := "v2202611457345558215.supersrv.de"

# The image's tag: the commit being deployed.
tag := `git rev-parse --short HEAD`

# Show the recipes.
[private]
default:
    @just --list

# The server is x86, so on a Mac the image builds under emulation, which is
# slower. Needs a `docker login ghcr.io` first. Refuses uncommitted changes,
# so that a tag is always its commit. GitHub Actions runs this in its build
# job.
# Build this commit's image and push it to ghcr.io.
build-push:
    @git diff --quiet HEAD || { echo "Commit your changes first: the image is tagged with the commit."; exit 1; }
    DOCKER_DEFAULT_PLATFORM=linux/amd64 IMAGE_TAG={{tag}} docker compose -f compose.prod.yml --env-file .env.prod build web
    IMAGE_TAG={{tag}} docker compose -f compose.prod.yml --env-file .env.prod push web

# Build and push the image, then release it: what a push to main does.
deploy: build-push release

# The server never builds: it pulls the image `build-push` pushed, with
# .env.prod as its .env and IMAGE_TAG added. Then jobber's site goes to the
# server's edge Caddy (the RuiLoureiro/server repository). GitHub Actions
# runs this in its deploy job. Also the way back to an earlier commit.
# Copy the files to the server and restart jobber with this commit's image.
release:
    #!/usr/bin/env bash
    set -euo pipefail
    # Without a password the app has no login, so it never goes live without.
    grep -q '^APP_PASSWORD=..' .env.prod || { echo "Set APP_PASSWORD in .env.prod first (see .env.prod.example)."; exit 1; }
    rsync -az --delete --exclude .git --exclude .venv --exclude __pycache__ \
        --exclude jobs.db --exclude backups --exclude '.env*' ./ deploy@{{host}}:/opt/jobber/
    { cat .env.prod; printf '\n# The commit whose image runs here (see compose.prod.yml).\nIMAGE_TAG=%s\n' "{{tag}}"; } \
        | ssh deploy@{{host}} 'cat > /opt/jobber/.env && chmod 600 /opt/jobber/.env'
    # The server logs in to ghcr.io only for the pull, with GHCR_TOKEN (CI
    # sets it to the deploy job's read-only token) or else your gh login.
    token="${GHCR_TOKEN:-$(gh auth token)}"
    printf '%s' "$token" | ssh deploy@{{host}} '
        set -e
        cd /opt/jobber
        docker login ghcr.io -u ruiloureiro --password-stdin >/dev/null
        trap "docker logout ghcr.io >/dev/null" EXIT
        docker compose -f compose.prod.yml pull
        docker compose -f compose.prod.yml up -d --no-build --remove-orphans
        docker image prune -f >/dev/null'
    site=$(sed -n 's/^SITE_ADDRESS=//p' .env.prod)
    sed "s|{\$SITE_ADDRESS}|$site|" deploy/Caddyfile \
        | ssh deploy@{{host}} 'mkdir -p /opt/edge/caddy/sites && cat > /opt/edge/caddy/sites/jobber.caddy && /opt/edge/up.sh'

# Copy the database from the server to backups/, named by the date.
backup:
    #!/usr/bin/env bash
    set -euo pipefail
    mkdir -p backups
    file="backups/jobs-$(date +%F).db"
    ssh deploy@{{host}} 'cd /opt/jobber && docker compose -f compose.prod.yml exec -T web python backup.py' > "$file"
    echo "saved $file ($(du -h "$file" | cut -f1))"

# Follow the app's log, or one service's: just logs refresh
logs service="":
    ssh -t deploy@{{host}} 'cd /opt/jobber && docker compose -f compose.prod.yml logs -f --tail 200 {{service}}'

# Send .env.prod to GitHub as the ENV_PROD secret, which CI deploys with.
env-prod:
    gh secret set ENV_PROD < .env.prod
