# Terraform

| Directory | What it is |
| --------- | ---------- |
| `aws/` | The deployment: Lambda, REST API Gateway, WAF association, access logs, alarms, and the optional custom domain. One configuration, two workspaces (`anchorage-parcels-staging`, `anchorage-parcels-prod`), each with its own `.tfvars`. |
| `bootstrap/` | Creates an S3 state bucket and lock table. For a fork that needs its own state; see [bootstrap/README.md](bootstrap/README.md). |

Deploy with the script, not with Terraform directly:

```bash
bash ./scripts/deploy.sh --environment staging --yes
```

It packages the code and config before planning. A `terraform plan`
run by hand reads whatever `aws/config.yaml` and
`aws/lambda-deployment.zip` the last deploy left behind, so it can
hide a config change. Both files are build output; do not edit them.

State is in the S3 bucket named in `aws/backend.tf`, which this
deployment shares with the Anchorage GIS server's workspaces. Check
`terraform workspace show` before running anything by hand: the deploy
script leaves the workspace on the environment it last deployed.

Everything else is in [docs/DEPLOYMENT.md](../docs/DEPLOYMENT.md).
