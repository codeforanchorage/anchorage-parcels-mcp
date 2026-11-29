# Terraform backend bootstrap

Creates an S3 bucket and a DynamoDB table for Terraform remote state.

**This deployment does not need it.** Its state is already in the
bucket named in `terraform/aws/backend.tf`. Use this only for a fork
that must keep its own state, and run it once.

```bash
cd terraform/bootstrap
terraform init
terraform apply -var="state_bucket_name=<your-bucket>" -var="aws_region=<your-region>"
```

Then put the same bucket and region in `terraform/aws/backend.tf` and
run `terraform init` in `terraform/aws`. Until `backend.tf` is changed,
a fork plans against this deployment's state.

| Variable | Default | Meaning |
| -------- | ------- | ------- |
| `aws_region` | `us-east-1` | Region for the bucket and table |
| `state_bucket_name` | `opencontext-terraform-state` | S3 bucket; bucket names are global, so choose your own |
| `lock_table_name` | `terraform-state-lock` | DynamoDB lock table |

The bucket is created with versioning and encryption. After that,
deploy with `scripts/deploy.sh`; see
[docs/DEPLOYMENT.md](../../docs/DEPLOYMENT.md).
