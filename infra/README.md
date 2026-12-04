# infra

Cloud setup that isn't application code. The deploy pipeline itself is
[`.github/workflows/deploy.yml`](../.github/workflows/deploy.yml).

| File                             | What it is                                                                                                                                                           |
| -------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `gcp/setup.sh`                 | One-time setup of the GCP project: APIs, Artifact Registry, Cloud SQL, secrets, service accounts, Workload Identity Federation, firewall, target VM. Safe to re-run. |
| `vm/startup.sh`                | Runs on the target VM at every boot: installs Docker, lets it pull from Artifact Registry, writes the target app's secrets to `/opt/redline/.env`.                 |
| `vm/docker-compose.deploy.yml` | Override for `target-app/docker-compose.vm.yml` that runs the image from Artifact Registry instead of building it on the VM.                                       |

## How a merge to main is deployed

1. **Build:** the control-plane and target-app images are built and pushed to Artifact Registry, tagged with the commit SHA.
2. **Migrate and seed.** The `redline-migrate` Cloud Run job upgrades Cloud SQL with the new image. After it succeeds, `redline-seed-curated` imports the scenario YAML files from that same image. Either job failing stops the rollout. If seeding fails, the migration remains applied. Correct the cause and rerun the workflow. Identical specs retain their IDs. Give changed specs new slugs so existing runs keep their original answer keys. Once curated rows exist, Alembic blocks downgrading past the migration that added curated keys.
3. **Control plane:** deployed to Cloud Run with the database URL from Secret Manager, then its `/health` is checked.
4. **Target app:** the compose files are copied to the VM over IAP SSH and `docker compose up -d` starts the new image.
5. **Web app:** built with `VITE_API_BASE_URL` set to the Cloud Run URL and deployed to Firebase Hosting.

Rolling back: open an older successful Deploy run (Actions > Deploy) and choose **Re-run all jobs**. A re-run uses that run's original commit, and its images are still in Artifact Registry because every image is tagged with its commit SHA. **Run workflow** is not a rollback: it always deploys the latest commit on `main`. GitHub only allows re-runs for 30 days; for an older commit, revert it on `main` instead. If a migration was added since that run, the re-run stops at the migrate step (the older image doesn't know the newer revision), so revert on `main` in that case too.

## First-time setup

Needs a GCP project with billing enabled and Owner (or Editor + Project IAM Admin) access.

```bash
gcloud auth login
PROJECT_ID=<team project id> ./infra/gcp/setup.sh
```

The script ends by printing two manual steps: adding Firebase to the project, and the `gh variable set` commands for the GitHub repository variables the workflow reads (`GCP_PROJECT_ID`, `GCP_REGION`, `GCP_ZONE`, `GCP_WIF_PROVIDER`, `GCP_DEPLOYER_SA`, `GCP_RUNTIME_SA`, `CLOUD_SQL_CONNECTION`, `TARGET_VM_NAME`). Until `GCP_PROJECT_ID` is set, the Deploy workflow skips every job.

Costs: Cloud SQL (`db-f1-micro`) bills while the instance exists, even when idle; the VM (`e2-small`) bills while it runs. Stop the VM between sessions to save credits.

## Security notes

- GitHub Actions authenticates with Workload Identity Federation, limited to this repository's `main` branch. There are no service-account keys anywhere.
- All secrets (database URL, target tokens) live in Secret Manager. Values are random hex, so they are safe inside URLs.
- The VM accepts SSH only through Identity-Aware Proxy, and its service ports only from inside the VPC, which the control plane reaches through Cloud Run Direct VPC egress.
