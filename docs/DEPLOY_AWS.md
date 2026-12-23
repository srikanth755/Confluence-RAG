# Deploy to AWS (ECS Fargate) via GitHub Actions

Pipeline: `.github/workflows/cicd.yaml` — test → build image → push to ECR → deploy to ECS.
Pull requests run the test job only; pushes to `main` deploy.

## One-time AWS setup
1. **ECR repo**: `aws ecr create-repository --repository-name confluence-rag`
2. **Secrets Manager** (plain-text secrets): `confluence-rag/db_username`, `confluence-rag/db_password`,
   `confluence-rag/pinecone_api_key`, `confluence-rag/confluence_api_token`.
3. **CloudWatch log group**: `/ecs/confluence-rag`.
4. **IAM roles**
   - *Execution role* (`confluence-rag-execution-role`): `AmazonECSTaskExecutionRolePolicy` + `secretsmanager:GetSecretValue` on the secrets above.
   - *Task role* (`confluence-rag-task-role`): `bedrock:InvokeModel` and `bedrock:Converse*` for your two models. The app uses this role, so no AWS keys are needed in the container.
5. **ECS**: create cluster `confluence-rag-cluster`, then a Fargate service `confluence-rag-service`
   (first register `infra/ecs-task-definition.json` after filling in the `<placeholders>`), behind an ALB
   targeting port 8000 with health check path `/health/live`.
6. **Networking**: the RDS security group must allow inbound 5432 from the ECS service's security group.
7. **GitHub OIDC deploy role**: add the GitHub OIDC identity provider in IAM, then create a role trusted by
   `repo:srikanth755/Confluence-RAG:ref:refs/heads/main` with permissions for ECR push,
   `ecs:RegisterTaskDefinition/UpdateService/Describe*` and `iam:PassRole` on the two roles above.

## GitHub setup
- Repo secret: `AWS_DEPLOY_ROLE_ARN` = the OIDC role ARN.
- Create a GitHub environment named `production` (optionally require approval).
- Edit the `env:` block at the top of `cicd.yaml` if your region/cluster/service names differ.

## Agentic RAG notes
- **IAM:** the task role needs `bedrock:InvokeModel` and `bedrock:Converse*` for every model the app uses: `BEDROCK_CHAT_MODEL`, plus `BEDROCK_AGENT_MODEL` and `BEDROCK_GRADER_MODEL` if you set them. The agent loop uses Converse with tool use, so the agent model must support it. The role also needs `bedrock:ApplyGuardrail` for the guardrail.
- **Timeouts:** a question can take tens of seconds. The app's soft deadline is `AGENT_TIMEOUT_SECONDS` (default 40), and the final answer call can finish after it. The ALB idle timeout defaults to 60 s, which is too close: raise it to 120 s or more, and keep any other proxy timeout above that too.
- **Database:** run `python scripts/migrate_agent_trace.py` once against RDS (adds `rag.query_traces.agent_trace`). The app works without it but cannot store agent traces.
- **Settings:** the `AGENT_*`, `AWS_MAX_ATTEMPTS`, `AWS_CONNECT_TIMEOUT`, `AWS_READ_TIMEOUT` and `WEB_SEARCH_*` settings are optional; set them as plain environment values in the task definition. If you enable `WEB_SEARCH_ENABLED`, store `TAVILY_API_KEY` in Secrets Manager like the other keys. On the EC2 workflow they must be added to `cicd.yaml` (see `docs/error_handling.md` 8.2).
- **Throttling:** each question makes several Bedrock calls. boto3 retries with back-off (`AWS_MAX_ATTEMPTS`); if you see throttling, request a quota increase or point `BEDROCK_GRADER_MODEL` at a model with more headroom.
- See [AGENTIC_RAG.md](AGENTIC_RAG.md) for the architecture and the full settings list.

## Notes
- Never commit `.env`; non-secret settings live in the task definition, secrets in Secrets Manager.
- Traces: the EC2 deploy runs a `jaeger` container (all-in-one, in-memory) on the `confluence-rag-net` docker network; the app sends spans to `http://jaeger:4318`. The UI is published on host port 16686 (open http://<ec2-public-ip>:16686); Jaeger has no login, so restrict that inbound security-group rule to trusted IPs. Traces are lost if the Jaeger container is recreated. Outside this workflow, point `OTEL_EXPORTER_OTLP_ENDPOINT` at a reachable collector, or leave unset.
