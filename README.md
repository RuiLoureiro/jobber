# Job hunt

A small Flask + SQLite app for finding jobs and tracking applications.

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

## Deploy on the Hetzner server (Debian/Ubuntu)

    # on your laptop
    rsync -av --exclude .venv --exclude jobs.db --exclude .env ./ root@SERVER:/opt/jobhunt/

    # on the server
    apt install -y python3-venv caddy
    useradd --system --home /opt/jobhunt jobhunt
    cd /opt/jobhunt
    python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
    printf 'APP_USER=me\nAPP_PASSWORD=%s\n' "$(openssl rand -base64 18)" > .env && cat .env   # save this password
    chown -R jobhunt:jobhunt /opt/jobhunt && chmod 600 .env
    cp deploy/jobhunt.service /etc/systemd/system/ && systemctl enable --now jobhunt
    # edit deploy/Caddyfile with your domain, then:
    cp deploy/Caddyfile /etc/caddy/Caddyfile && systemctl reload caddy

    # check the boards every morning at 07:00
    echo '0 7 * * * jobhunt cd /opt/jobhunt && .venv/bin/python app.py refresh' > /etc/cron.d/jobhunt

Caddy sets up HTTPS on its own. Ports 80 and 443 have to be open in the Hetzner firewall. The app uses HTTP basic auth
(`APP_USER` / `APP_PASSWORD`). **If `APP_PASSWORD` is unset there is no login**, which is only OK locally.

To update later: rsync again, then `systemctl restart jobhunt`. Back up `/opt/jobhunt/jobs.db`, which holds all your data.
