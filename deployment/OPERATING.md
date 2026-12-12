# Finlytics release verification

From the project root, install the release tools and create the local release settings.

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-release.txt
.\.venv\Scripts\python.exe -m deployment.local_env
docker compose --env-file .local/release.env -p finlytics-release -f compose.release.yaml -f compose.load.yaml up -d --build --wait
```

Compose creates a separate test database and loads the reviewed synthetic dataset and evidence. It starts Keycloak, the API, the worker, and the gateway. The API is served at http://127.0.0.1:18000. The three local accounts are `finance`, `payments`, and `product`. Their demo password is in `.local/release.env`. This setup uses Keycloak development mode on a loopback address.

Use the installed Chrome browser for automated verification on Windows.

```powershell
$env:BROWSER_CHANNEL = "chrome"
.\.venv\Scripts\python.exe -m deployment.smoke
.\.venv\Scripts\python.exe -m deployment.rehearse
.\.venv\Scripts\python.exe -m deployment.benchmark
```

The smoke test signs in as each department, compares the returned data with the matching report, checks saved results and permissions, and refreshes a Payments result with a later cutoff. The recovery test forcibly stops the isolated worker while it holds a job lease, then checks that a second claim produces one final result. The benchmark uses Locust with controlled model latency and writes CSVs, queue samples, metrics, and a PostgreSQL query plan under `.local/sprint8-load`. Expected admission backpressure and provider errors are recorded so the latency and error rates remain interpretable.

To test Groq against the same image, start with the release Compose file and run the browser smoke in live mode.

```powershell
docker compose --env-file .local/release.env -p finlytics-release -f compose.release.yaml up -d --wait --no-build --remove-orphans
.\.venv\Scripts\python.exe -m deployment.smoke --mode live
```

With a previous verified image available locally, run `python -m deployment.rehearse --previous-image <image-id>` from the project root. It tests rollback with the controlled model on the current database, restores the candidate image, and checks the candidate with Groq. Add `--rollback-only` if the candidate has already passed the Groq smoke test. The outcome is recorded in `.local/sprint8-load/release-checks.txt`.

The image workflow tests the release on an isolated GitHub runner. Store the Groq key as the staging environment secret `GROQ_API_KEY`. After the first verified release, set `PREVIOUS_RELEASE_RUN_ID` to the earlier successful workflow run for the rollback rehearsal. Keep schema changes backward compatible across one release. Take and verify a PostgreSQL backup before a destructive migration.

After the release smoke test creates an audited answer, run `python -m deployment.restore`. The drill takes a logical backup and restores it into a temporary database on the local release server. It checks the migration revision and a saved answer with its audit entry, prints the backup start and restore duration, and removes the temporary database and archive. Cluster roles already exist on that server. Restoring onto a new server also requires provisioning those roles and verifying access through the API.
