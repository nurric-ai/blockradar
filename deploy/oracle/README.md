# Oracle Cloud and Ubuntu deployment

BlockRadar uses one non-root Python 3.12 container. The Dockerfile selects the base image for ARM64 or x86-64 automatically. Use a 64-bit Raspberry Pi OS if deploying on a Pi. A small Ubuntu instance with one core and around 1 GB of available RAM is the target. Oracle Always Free shapes are capacity-dependent in the home region. Oracle may reclaim idle Always Free compute. Keep recoverable backups and review the current eligibility and idle criteria. [Oracle Always Free resources](https://docs.oracle.com/en-us/iaas/Content/FreeTier/freetier_topic-Always_Free_Resources.htm)

## Install and start

1. Create an Ubuntu VM in your tenancy and configure your network security group or security list to allow SSH from your administrative IP. Keep app port 7860 private. Install Docker Engine and the Compose plugin from the official Ubuntu instructions. [Docker Engine on Ubuntu](https://docs.docker.com/engine/install/ubuntu/)
2. Copy the source into `/opt/blockradar` and change into that directory. Build the image and generate credentials. Docker requires access to its package repositories during the build.

   ```sh
   cd /opt/blockradar
   docker build -t blockradar:setup .
   docker run --rm -it blockradar:setup python -m blockradar credentials --generate
   cp .env.example .env
   chmod 600 .env
   ```

3. Edit `.env`. Enter the generated `APP_SECRET_KEY` and `ADMIN_PASSWORD_HASH`. Keep the generated password in a password manager. For a loopback-only dashboard over SSH, use `APP_ENV=development` and `SECURE_COOKIES=false`. For a dashboard behind an HTTPS proxy use `APP_ENV=production`, `SECURE_COOKIES=true`, and TLS termination on the proxy. Leave the Compose bind on `127.0.0.1`.
4. Start and check the service.

   ```sh
   docker compose up --build -d
   docker compose ps
   curl --fail http://127.0.0.1:7860/health
   curl http://127.0.0.1:7860/ready
   docker compose logs --tail 100 blockradar
   ```

5. From the operator computer, forward the dashboard and open [the local dashboard](http://127.0.0.1:7860/).

   ```sh
   ssh -N -L 7860:127.0.0.1:7860 ubuntu@SERVER_IP
   ```

If using Ubuntu UFW, allow your administrative SSH source before enabling it. Keep cloud and host ingress aligned, with 443 open only for an intentional HTTPS reverse proxy. Allow outbound HTTPS to the approved Reddit, Discord, and optional search API domains, plus DNS for their resolution. The Compose host bind and cloud ingress are important because Docker-published ports can bypass some UFW rules. [Docker firewall guidance](https://docs.docker.com/engine/network/packet-filtering-firewalls/)

The Compose restart policy starts the container after a daemon or host restart. For hosts where service ownership is managed by systemd, optionally install `deploy/oracle/blockradar.service` to `/etc/systemd/system/blockradar.service` and run `sudo systemctl enable --now blockradar`. The unit expects `/opt/blockradar`.

## Backup and restore

Use the application snapshot command for a consistent copy while WAL is active. Files that contain Reddit records require explicit backup rights and `REDDIT_BACKUP_AUTHORIZED=true`. Limit access and expiry, and delete affected backup copies when the data agreement requires it. Snapshots exclude signed-in sessions. Keep the database volume and the secrets in separately secured storage.

```sh
docker compose exec blockradar python -m blockradar backup /app/data/radar.snapshot.db
docker compose cp blockradar:/app/data/radar.snapshot.db ./radar.snapshot.db
chmod 600 ./radar.snapshot.db
```

Use unique snapshot filenames for scheduled runs. Schedule copies only if your retention and authorization allow them.

Restore into a clean database path while the worker is stopped. Keep the previous data in its original volume so it is available for rollback. On the same Compose project, a simple way is to restore to a parallel data volume by specifying a new project name and copying the snapshot into that volume using a read-only bind mount. Avoid deleting volumes with `docker compose down -v`.

```sh
docker compose stop blockradar
docker compose -p blockradar-restore run --rm --no-deps -v "$PWD:/snapshot:ro" \
  blockradar python -m blockradar restore /snapshot/radar.snapshot.db
docker compose -p blockradar-restore up -d
curl --fail http://127.0.0.1:7860/health
```

A restore cancels any send in the snapshot without a confirmed receipt. Discord may have delivered a newer send between snapshot creation and recovery. Inspect recent Discord messages before enabling replay of previous leads. Preserve the old volume until the new instance is verified.

## Update and rollback

Save a snapshot and record the currently running image ID before updating. Deploy the new release and verify both `/health` and `/ready`. Read recent logs and confirm a current provider scan. If a rollback crosses a database migration, use the pre-upgrade snapshot with the older release and a fresh data volume. If the schema is compatible, roll back the source release and rerun Compose with the earlier application image or build. Keep the stopped prior volume until restoration is verified.
