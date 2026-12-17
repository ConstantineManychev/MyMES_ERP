# Backup And Restore

## What Is In The Backup

One file, `D:\Odoo_Abellio\backup\Abellio_backup.tar`, replaced every day at 05:45.

| Path in the archive | Content |
| --- | --- |
| `backup/restore/odoo.dump` | Odoo database `Abellio_Odoo` (`pg_dump -Fc`) |
| `backup/restore/telemetry.dump` | TimescaleDB telemetry database (`pg_dump -Fc`) |
| `backup/restore/info.txt` | Date, filestore path, installed MES module versions, TimescaleDB extension version, images |
| `filestore/.../filestore/Abellio_Odoo` | Odoo attachments. The exact path is the one Odoo reports at backup time; it is written to `backup.log` and `info.txt` |
| project files | `docker-compose.yml`, `Dockerfile`, `.env`, `config`, `nginx` (with certificates), `custom_addons` (with `queue`), `externals`, `db_migrations`, `init_db`, backup scripts |

The archive contains passwords (`.env`, `config/odoo.conf`). Protect it like the server.

A new archive is written as `Abellio_backup.tar.partial`. It replaces the old one only after every dump
passed `pg_restore -l` and the archive passed `tar -t`. A failed run keeps the previous backup. Every run
writes its result to `backup\backup.log`.

The dumps are consistent snapshots taken while Odoo runs. Odoo, the kiosk and the loggers keep working
during the backup.

## Daily Schedule

Run once, as the Windows user that runs Docker Desktop (no administrator rights needed):

```powershell
schtasks /Create /TN "Abellio Odoo Backup" /SC DAILY /ST 05:45 /TR "powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File D:\Odoo_Abellio\backup\backup.ps1" /F
```

The task runs only while this user is signed in, which Docker Desktop needs anyway. The computer must not
sleep at 05:45.

Test it now and read the result:

```powershell
schtasks /Run /TN "Abellio Odoo Backup"
Get-Content D:\Odoo_Abellio\backup\backup.log -Tail 6
```

A good run ends with `Backup done: ... (N MB)`. Show the task settings:

```powershell
schtasks /Query /TN "Abellio Odoo Backup" /V /FO LIST
```

## Restore On The Same Server

Use this when the data is damaged but Docker and the project are fine. Only the dumps and the filestore
are extracted, the current code stays.

```powershell
cd D:\Odoo_Abellio
tar -xf backup\Abellio_backup.tar -C D:\Odoo_Abellio backup/restore filestore
powershell -ExecutionPolicy Bypass -File .\backup\restore.ps1
Remove-Item .\backup\restore -Recurse -Force
```

`restore.ps1` stops Odoo and nginx, drops and recreates both databases from the dumps, and starts all
services again. It asks you to type `RESTORE` first.

## Restore On A New Machine From Scratch

### 1. Install Docker (needs a Windows administrator once)

In PowerShell started as administrator:

```powershell
wsl --install
```

Restart the computer, then again as administrator:

```powershell
winget install -e --id Docker.DockerDesktop
net localgroup docker-users "DOMAIN\user" /add
```

Replace `DOMAIN\user` with the account that will run the system. Sign out and in with that account and
start Docker Desktop. In Docker Desktop settings, turn on "Start Docker Desktop when you sign in" and
"Use the WSL 2 based engine". Check:

```powershell
docker version
docker compose version
```

### 2. Unpack the backup

The folder must be named `Odoo_Abellio`: Docker Compose derives image and container names from it.

```powershell
New-Item -ItemType Directory D:\Odoo_Abellio
tar -xf E:\Abellio_backup.tar -C D:\Odoo_Abellio
cd D:\Odoo_Abellio
```

Replace `E:\Abellio_backup.tar` with the path to the copy.

### 3. Get the images

If a saved image file exists (see Recommendations):

```powershell
docker load -i D:\Odoo_Abellio\backup\images.tar
```

Otherwise build and download them. This needs internet access to Docker Hub, GitHub, the Microsoft
package repository and PyPI:

```powershell
docker compose build
docker compose pull odoo_db timescale_db nginx flyway
```

### 4. Restore the data

```powershell
powershell -ExecutionPolicy Bypass -File .\backup\restore.ps1
```

The script checks that the TimescaleDB image has the extension version written in `info.txt`. TimescaleDB
can only restore a dump into the same extension version. If the version is missing, the script stops and
names the image tag to put into `docker-compose.yml` (`timescale/timescaledb:<version>-pg15`).

### 5. Check

```powershell
docker compose ps
docker compose logs --tail 100 odoo
```

All services must be `Up`, except `mes_flyway`, which exits with code 0. Open Odoo, sign in, open a kiosk.
Compare module versions with `backup\restore\info.txt`:

```powershell
docker compose exec odoo_db sh -c 'psql -U "$POSTGRES_USER" -d Abellio_Odoo'
```

```sql
SELECT name, state, latest_version FROM ir_module_module WHERE name LIKE 'mes%' ORDER BY name;
```

### 6. After the restore

- If the new machine has another IP address or name, point the line PC loggers (`externals/config.json`
  on each line PC) and the kiosk browsers to it, and check that the nginx certificates match the name.
- Create the daily backup task on the new machine (see Daily Schedule).
- Delete `D:\Odoo_Abellio\backup\restore`: it holds the dumps.

## Recommendations

- Pin the TimescaleDB image to the version in `info.txt`. With `timescale/timescaledb:latest-pg15`, a
  `docker compose pull` can move to a newer version, and older dumps then need that exact old image to
  restore.
- After every `docker compose build` or `pull`, save the images so a restore does not depend on the
  internet or on what the repositories publish that day:

  ```powershell
  docker save -o D:\Odoo_Abellio\backup\images.tar odoo_abellio-odoo postgres:15 timescale/timescaledb:latest-pg15 nginx:alpine flyway/flyway:latest-alpine
  ```

- Copy `Abellio_backup.tar` off this machine every day (network share, OneDrive, external disk). A copy on
  the same disk does not survive a disk failure, theft or ransomware.
- Keep several days. With one file replaced daily, damage noticed two days late is already in the backup.
- Test a restore on another machine once a month. A backup that was never restored is not proven.
