# Deployment: Docker, servers, cron

A sock-puppet audit usually runs for days or weeks. This page shows how to keep SOAP running
unattended. In all variants your configuration (`.env`, `puppets.yaml`, `personas/`) and the
collected data (`data/`) live in one project folder – back that folder up, and nothing is lost.

## 1. Docker on one machine

```bash
docker compose build                 # once, and again after updating SOAP
docker compose run --rm soap init    # creates .env and puppets.yaml in this folder
# ... edit .env and puppets.yaml ...
docker compose run --rm soap check
docker compose up -d                 # start in the background
docker compose logs -f               # watch
docker compose down                  # stop
```

`docker compose up -d` runs `soap run --every 60`: all puppets, one after the other, then again
60 minutes after the previous round started. Change the interval in `docker-compose.yml`
(`command:`). The container restarts automatically after a reboot or crash.

On Linux, start it as your own user so the files in `data/` belong to you:

```bash
SOAP_UID=$(id -u) SOAP_GID=$(id -g) docker compose up -d
```

Inspect results at any time (also while the puppets are running):

```bash
docker compose run --rm soap status
docker compose run --rm soap export
```

## 2. One container per puppet

Useful when puppets should run in parallel, on different schedules, or through different proxies.

```bash
docker compose run -d --name puppet-aviation soap run --puppet aviation-fan --every 45
docker compose run -d --name puppet-kittens  soap run --puppet kitten-fan  --every 60
docker logs -f puppet-aviation
docker stop puppet-aviation && docker rm puppet-aviation
```

All containers share the same `data/soap.db`; SQLite handles the concurrent writes. Never run the
*same* puppet in two containers or processes at the same time. Give each
puppet its own account and, if you use proxies, its own proxy in `.env`
(`INSTAGRAM_2_PROXY=http://user:password@host:port`), so that puppets do not share an IP address.

## 3. Without Docker: cron

Install SOAP once (`pip install -r requirements.txt` in a virtual environment), then let cron start
a run. Example: every hour at minute 7.

```cron
7 * * * * cd /home/you/SOAP && .venv/bin/soap run >> data/logs/cron.log 2>&1
```

Do not combine cron with `--every` – cron already does the repeating. If a run can take longer
than the interval, prevent overlapping runs of the same account with `flock`:

```cron
7 * * * * cd /home/you/SOAP && flock -n data/soap.lock .venv/bin/soap run >> data/logs/cron.log 2>&1
```

SOAP also writes its own log to `data/logs/soap.log`.

## 4. A cloud server

Any small Linux virtual machine works (the heavy lifting is done by the LLM service): 1–2 vCPUs,
2 GB RAM, and enough disk for the videos (plan roughly 5–10 MB per video post).

1. Create the VM (e.g. Google Compute Engine, AWS EC2, Hetzner, your university's cloud) and
   install Docker.
2. Copy the SOAP folder to the VM, including your `.env`, `puppets.yaml` and `personas/`.
   Use `scp`/`rsync` over SSH; never put `.env` into a git repository.
3. Start it as in section 1.
4. Fetch results with `rsync` (copy `data/soap.db` only while no run is active, or use
   `soap export` and copy the CSV files).

Things to consider:

- **IP addresses.** Platforms treat traffic from data-centre IP ranges with suspicion; accounts
  running from a cloud VM get challenged or blocked more often. A residential or mobile proxy per
  account (`<ACCOUNT>_PROXY`) reduces this. The location of the IP address also influences what
  the platform recommends – keep it constant during a study and report it.
- **Secrets.** Restrict access to the VM, keep `.env` readable only by your user (`chmod 600 .env`),
  and use a service account with minimal rights for Google Cloud.
- **Time.** All timestamps are stored in UTC, independent of the server's time zone.
- **Monitoring.** `soap status` shows failed iterations; `data/logs/soap.log` has the details.
  A puppet whose login fails is not started again until you restart SOAP – repeated login attempts
  make things worse. Accounts sometimes need a manual check in the platform's app.

## Pacing

Be conservative. The defaults (10 posts per iteration, 3 iterations per run, pauses between
requests) are deliberately slow. Faster schedules do not produce better data and raise the risk
that the platform restricts the account.
