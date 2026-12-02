# Job hunt

A small Flask + SQLite app for finding jobs and tracking applications. Anyone can make an account
with a handle and a 6-digit PIN. Each account's jobs, companies, filters and resumes are its own.

- **Inbox**: new jobs from the companies you watch, filtered to the Netherlands or remote (Europe/EMEA/worldwide).
- **Tracker**: saved → applied → interviewing → offer / rejected / archived, with notes, salary and the date you applied.
- **Add job**: paste a URL from Ashby, Greenhouse, Lever, LinkedIn or most career pages and the fields fill in automatically. There's also a bookmarklet that saves the page you're on in one click.
- **Companies**: every company you add a job for, plus a watchlist of Ashby, Greenhouse and Lever job boards. "Check all boards" pulls their open roles.
- **Resumes**: write resumes in Markdown with a live preview and export to PDF with the browser's "Save as PDF".
  From a job, "Tailor a resume for this job" copies a resume, links it as the resume sent and shows the job
  description next to the editor. The format, template and CSS are ported from
  [junian/markdown-resume](https://github.com/junian/markdown-resume) (MIT).
- **Filters**: words that hide jobs (industries like adtech, fintech, crypto; roles like sales) and locations to keep. Hidden jobs aren't deleted; you can still see them.

## Run locally

    python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
    .venv/bin/flask --app app run --port 8000   # http://127.0.0.1:8000 (macOS uses 5000 for AirPlay)
    .venv/bin/python app.py refresh        # check all boards from the command line

## Deploy

jobber runs on the Netcup server, at https://v2202611457345558215.supersrv.de,
next to other apps. The server and its edge Caddy, which holds ports 80 and
443 for every app, are in the RuiLoureiro/server repository.

Every push to `main` checks that the app imports, builds the image, pushes it
to ghcr.io and has the server pull it (`.github/workflows/deploy.yml`). The
image is tagged with its commit. On the server, `compose.prod.yml` in
`/opt/jobber` runs two containers from it: `web`, the app, and `refresh`,
which checks every watched board each morning at 07:00. The database lives in
the `data` volume and survives deploys. `just deploy` does the same deploy
from your Mac.

The app reaches the edge Caddy on a network of its own, and it only fetches
pages on the public internet, so the addresses people paste cannot lead it to
the server or another app on it. `SECRET_KEY` signs the login cookie. Without
it, each restart would log everyone out, so `just release` refuses to go live
without one.

An account locks for 15 minutes after 5 wrong PINs, and one address can try
20 logins per 15 minutes and make 5 accounts per hour. A PIN is stored only
as a hash. There is no way to recover a forgotten PIN.

A database from before accounts is converted at start, its rows kept without
an owner. Give them to an account with
`docker compose -f compose.prod.yml exec web python app.py adopt <handle>`
on the server (or `python app.py adopt <handle>` locally).

Setting it up, once:

1. Make the production settings, with a new key:

   ```
   cp .env.prod.example .env.prod
   sed -i '' "s|^SECRET_KEY=.*|SECRET_KEY=$(openssl rand -hex 32)|" .env.prod
   ```

2. Add the repository secrets that the workflow reads. The deploy key is the
   server's, the same one the other apps deploy with:

   ```
   gh secret set DEPLOY_SSH_KEY < ~/.ssh/hanana_deploy
   ssh-keyscan v2202611457345558215.supersrv.de | gh secret set DEPLOY_KNOWN_HOSTS
   just env-prod
   ```

If you change `.env.prod`, run `just env-prod` again, or the next push deploys
the old settings. To go back to an earlier commit, check it out and run
`just release`, which builds nothing.

`just backup` copies the database to `backups/`, named by the date. `just logs`
follows the app's log, and `just logs refresh` the morning check's.
