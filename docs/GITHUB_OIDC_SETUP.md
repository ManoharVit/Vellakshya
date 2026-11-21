# GitHub OIDC / Workload Identity Federation setup

Target: `vellakshya-gcp` (project number `489012899784`), region `us-central1`.
Repository: `ManoharVit/Vellakshya`, immutable repository ID `1434137580`, owner ID `50493896`.
Existing deployer: `vellakshya-deployer@vellakshya-gcp.iam.gserviceaccount.com`.
Existing runtime identity: `489012899784-compute@developer.gserviceaccount.com`.

This is a configuration procedure, not evidence that IAM or GitHub variables have been changed.
No service-account keys, personal GitHub tokens, or Firebase login tokens are required by the workflow.
Perform the administrator steps in authenticated Cloud Shell under `girivemula.v@gmail.com`.
Review and approve these IAM grants before running them. They let the trusted main-branch deployment
workflow act as the existing deployer and update Cloud Run/Firebase Hosting in this project.

## 1. Keep deployment on hold

In GitHub repository Settings > Secrets and variables > Actions > Variables, set
`GCP_DEPLOY_ENABLED` to `false` before configuring the trust relationship. Missing or any value
other than exact lowercase `true` also prevents deployment in the updated workflow.
Do not enable release until the PostgreSQL and browser checks pass.

## 2. Inspect current permissions

These commands are read-only. Use their results to confirm the existing roles and build identity
before granting roles. Existing broader permissions are not removed by this procedure.

```bash
gcloud projects get-iam-policy vellakshya-gcp \
  --flatten='bindings[].members' \
  --filter='bindings.members:serviceAccount:vellakshya-deployer@vellakshya-gcp.iam.gserviceaccount.com' \
  --format='table(bindings.role)'
gcloud builds get-default-service-account --project=vellakshya-gcp --region=us-central1
```

## 3. Create the restricted trust relationship (administrator)

The following block creates a dedicated pool and provider. It stops on errors, including a name
collision; inspect an existing resource rather than broadening or replacing its trust automatically.
If partially applied, run only the remaining reviewed commands after inspecting the resources.
Provider creation does not grant project roles by itself.

```bash
(
  set -euo pipefail
  project_id=vellakshya-gcp
  project_number=489012899784
  deployer=vellakshya-deployer@vellakshya-gcp.iam.gserviceaccount.com
  runtime=489012899784-compute@developer.gserviceaccount.com
  pool_id=vellakshya-github
  provider_id=main-deploy
  pool="projects/$project_number/locations/global/workloadIdentityPools/$pool_id"

  test "$(gcloud projects describe "$project_id" --format='value(projectNumber)')" = "$project_number"
  gcloud iam service-accounts describe "$deployer" --project="$project_id" --format='value(email)'
  test "$(gcloud run services describe vellakshya --project="$project_id" --region=us-central1 \
    --format='value(spec.template.spec.serviceAccountName)')" = "$runtime"

  gcloud services enable iam.googleapis.com iamcredentials.googleapis.com sts.googleapis.com \
    run.googleapis.com cloudbuild.googleapis.com artifactregistry.googleapis.com firebasehosting.googleapis.com \
    --project="$project_id"

  gcloud iam workload-identity-pools create "$pool_id" \
    --project="$project_id" --location=global --display-name='Vellakshya GitHub main'

  gcloud iam workload-identity-pools providers create-oidc "$provider_id" \
    --project="$project_id" --location=global --workload-identity-pool="$pool_id" \
    --issuer-uri=https://token.actions.githubusercontent.com \
    --attribute-mapping='google.subject=assertion.sub,attribute.repository_id=assertion.repository_id,attribute.repository_owner_id=assertion.repository_owner_id,attribute.ref=assertion.ref,attribute.workflow_ref=assertion.workflow_ref' \
    --attribute-condition="assertion.repository_id == '1434137580' && assertion.repository_owner_id == '50493896' && assertion.ref == 'refs/heads/main' && assertion.workflow_ref == 'ManoharVit/Vellakshya/.github/workflows/deploy-cloud-run.yml@refs/heads/main' && assertion.event_name in ['push', 'workflow_dispatch']"

  gcloud iam service-accounts add-iam-policy-binding "$deployer" \
    --project="$project_id" --role=roles/iam.workloadIdentityUser \
    --member="principalSet://iam.googleapis.com/$pool/attribute.repository_id/1434137580"

  for role in roles/run.sourceDeveloper roles/serviceusage.serviceUsageConsumer roles/firebasehosting.admin; do
    gcloud projects add-iam-policy-binding "$project_id" \
      --member="serviceAccount:$deployer" --role="$role" --condition=None --quiet >/dev/null
  done

  gcloud iam service-accounts add-iam-policy-binding "$runtime" \
    --project="$project_id" --member="serviceAccount:$deployer" \
    --role=roles/iam.serviceAccountUser --condition=None --quiet >/dev/null

  gcloud iam workload-identity-pools providers describe "$provider_id" \
    --project="$project_id" --location=global --workload-identity-pool="$pool_id" \
    --format='yaml(name,state,attributeMapping,attributeCondition,oidc.issuerUri)'
)
```

The deployer roles are Cloud Run Source Developer, Service Usage Consumer, and Firebase Hosting Admin
on this project. Service Account User is granted only on the existing runtime identity. Workload
Identity User is granted only on the deployer to the restricted pool's repository-ID principal set.
No Owner/Editor, service-account key creation, public invoker change, or self-granted Token Creator
role is part of this setup.

Cloud Build has separate permissions. Google documents `roles/run.builder` for the default Compute
Engine build identity. Confirm the output of `gcloud builds get-default-service-account` before
adding a missing build role; do not guess or change another service account's permissions. A previously
successful source build is not proof the new deployer has access. Any additional role needed for
an explicitly selected custom build account must be reviewed separately.

## 4. Configure repository variables

In repository Settings > Secrets and variables > Actions > Variables, set these non-secret values:

| Name | Value |
| --- | --- |
| `GCP_WORKLOAD_IDENTITY_PROVIDER` | `projects/489012899784/locations/global/workloadIdentityPools/vellakshya-github/providers/main-deploy` |
| `GCP_DEPLOY_SERVICE_ACCOUNT` | `vellakshya-deployer@vellakshya-gcp.iam.gserviceaccount.com` |
| `GCP_DEPLOY_ENABLED` | `false` |

The project/region stay fixed in the workflow; no duplicate variables or key secrets are required.
Do not paste access tokens, JSON keys, or personal credentials into repository variables.

## 5. Verify without deploying

After the updated workflow is committed and the trust/variables exist, allow time for IAM propagation
(up to five minutes per the auth action's documentation). From Actions > Deploy to Google Cloud Run >
Run workflow, choose branch `main` and leave `verify_only` checked. It should:

1. Validate both required variables before attempting authentication.
2. Exchange the GitHub OIDC token and impersonate the deployer.
3. Describe the existing Cloud Run service and list Firebase Hosting sites without changing them.
4. Skip both deployment steps and report that deployment remains on hold.

The auth action creates a short-lived external-account credentials file for gcloud and Firebase
Application Default Credentials. It is not a service-account private key. `.gitignore` and
`.dockerignore` exclude `gha-creds-*.json`; gcloud's generated ignore file also includes `.gitignore`.
The action cleans its credentials file at the end of the job. Do not upload it as an artifact.

Successful read-access verification does not prove build/write permissions or PDF AI functionality.
Keep `GCP_DEPLOY_ENABLED=false` until the separate release checks and release authorization are satisfied.
GitHub variables alone cannot provision a model service or shared database.

References: [Google WIF guide](https://docs.cloud.google.com/iam/docs/workload-identity-federation-with-deployment-pipelines),
[Cloud Run source deploy roles](https://docs.cloud.google.com/run/docs/deploying-source-code),
[auth action](https://github.com/google-github-actions/auth),
[Firebase ADC](https://firebase.google.com/docs/cli#cli-ci-systems).
