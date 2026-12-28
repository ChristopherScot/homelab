# Code quality by app

Open **Code quality** in Grafana's **monitoring** folder. Select a repository, then select an app in the table. Each row shows the latest successful default-branch report for that app. The time charts show individual reports. The cards compare the two latest reports from the last 30 days when the analyzer and coverage unit match.

Select a function to open its source at the measured commit. Select the workflow to see the test summary or download the report.

## Add an app

1. Run the app's tests on pushes to the default branch.
2. Upload one Actions artifact named `quality-<service>-<run_attempt>` per app. Use a distinct service identifier for each app in a workflow.
3. Put `metrics.json` at the root of the archive. Use the same path for the app in each report.
4. Confirm the repository belongs to the personal account configured in `collector.yaml`. The GitHub App covers new public and private repositories on that account automatically.

The collector skips archived and disabled repositories. It includes personal forks when the report comes from a successful push to the fork's own default branch. Grafana lists each app after its first report.

### Report format

Use schema version 1. The workflow supplies the complete Git SHA and the numeric run ID and attempt as strings. Use the directory path from the repository root for `app_path`. Use `.` for a root app. The collector interprets older reports without a path as `services/<service>`.

```json
{
  "schema_version": 1,
  "analyzer": "lizard-1.26.2",
  "app_path": "apps/web",
  "service": "store-web",
  "revision": "1111111111111111111111111111111111111111",
  "run_id": "123456",
  "run_attempt": "1",
  "coverage": {"unit": "lines", "covered": 14, "total": 20, "percent": 70},
  "max_cyclomatic": 4,
  "max_cognitive": 3,
  "functions_over_50_code_lines": 0,
  "functions": [
    {"file": "src/page.ts", "name": "render", "line": 8, "code_lines": 20, "cyclomatic": 4, "cognitive": 3}
  ]
}
```

Paths in `functions` start at the app directory. Use `lines` or `statements` for the coverage unit. The collector calculates coverage from the counts. It checks the two peaks and the count of functions longer than 50 code lines against the function list.

## Try a private import

Use Python 3.12 or later and a signed-in GitHub CLI. Run this from the repository root. The command writes JSON files to a private directory on the current machine.

```sh
python3 -B quality-metrics/collect.py --repo OWNER/REPO \
  --archive "$HOME/Library/Application Support/Quality Metrics/archive"
```

To send measurements, add `--victoria-url` with the base URL of the trusted VictoriaMetrics instance. Use one archive per destination. Keep archives outside Git. If a send fails, run the same command again. It retries pending reports and checks the destination for existing runs.

## Homelab deployment

The collector uses `--personal-account ChristopherScot` to include public and private repositories owned by that user. It skips organization repositories. Other workloads in the cluster can query VictoriaMetrics for repository names, app paths, revisions and the five most complex functions. The full JSON stays on the collector volume.

1. Install a dedicated private GitHub App on the personal account. Select **All repositories**. Give it only [Actions read access](https://docs.github.com/en/rest/actions/artifacts#download-an-artifact) and the default metadata access.
2. Store `app_id`, `installation_id` and `private_key` in Vault at `kv/quality-metrics/github`. Use the PEM key with its original line breaks.
3. Have the Vault administrator apply the reviewed `quality-metrics` policy and Kubernetes role from `bootstrap/vault-policies.sh`.
4. Sync the `quality-metrics` Argo CD application manually. Confirm that the external secret is ready. Check the first job's saved and sent counts.

The dashboard syncs with the existing monitoring application. The collector needs a manual sync for each deployment. After deployment, the job runs at the start of each hour. It downloads reports for successful pushes from the last 30 days.

Grafana orders measurements by workflow creation time. For two runs of one app in the same second, the collector keeps both reports in the archive. It publishes the higher run ID if both arrive together. If one point already exists, it keeps that point. Grafana calculates changes from the stored points.

The volume retains completed reports for 180 days and keeps the latest delivered report for each app. Pending files stay until delivery succeeds. A local archive has no expiry unless you pass `--retain-days`. If a volume fills, increase its capacity or move older completed reports and their matching markers to private storage. Preserve pending files and the latest delivered report per app.

## Datadog in a separate environment

Use `metrics.py` and `datadog_export.py` in the repository's own trusted CI environment. Preview the [metrics payload](https://docs.datadoghq.com/api/latest/metrics/#submit-metrics) without a key.

```sh
python3 -B quality-metrics/datadog_export.py metrics.json --repo OWNER/REPO
```

To enable delivery, set `DD_SITE` and provide `DD_API_KEY` only to the export step on a trusted default-branch push. Use `--repo "$GITHUB_REPOSITORY" --send` after the tests succeed. Keep the JSON in private artifact storage. The exporter sends eight gauges tagged by repository, app path and coverage unit. Each new app can incur custom metric charges.

Import `datadog-dashboard.json` in that Datadog account. Select the repository and app. Datadog normalizes tags to lowercase, so the exporter encodes uppercase letters and certain characters as an underscore and two hex digits. The dashboard uses the encoded paths.

## Check a change

```sh
python3 -B -m unittest discover -s quality-metrics
kubectl kustomize quality-metrics
```
