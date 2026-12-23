
## 1. Create a Python environment

```powershell
conda create -n atlas python=3.12 -y
conda activate atlas
python -m pip install -r requirements.txt
```

If you already have the environment, omit `conda create` and run the last two commands. Confirm with `python --version`.

## 2. Configure AWS IAM credentials

1. Sign in to the [AWS Console](https://console.aws.amazon.com/).
2. In **IAM → Users**, use a dedicated user for this demo; create an **Access key** under **Security credentials**.
3. Give the user the minimum permissions needed for `s3:PutObject`, `s3:GetObject` on the project bucket and Bedrock model invocation (`bedrock:InvokeModel`) for the chosen models. Other actions may be required depending on your AWS configuration.
4. Save the access key ID and secret key securely. Do not paste them into public chats or recordings.
5. Choose `us-east-1` for the examples below (or use the actual region where your models and bucket are available).

## 3. Configure Amazon Bedrock

1. Open [Amazon Bedrock](https://console.aws.amazon.com/bedrock/).
2. Select the configured AWS region.
3. Check that your account can invoke **Amazon Nova Lite** (`amazon.nova-lite-v1:0`) and **Amazon Titan Text Embeddings V2** (`amazon.titan-embed-text-v2:0`). Model availability and access steps vary by account and region.
4. Titan V2 will generate **1024-dimensional** embeddings in this project.

## 4. Create the S3 bucket and add the required CORS

1. Open [Amazon S3](https://console.aws.amazon.com/s3/).
2. Select **Create bucket**, choose a globally unique bucket name such as `atlas-fde-documents-your-unique-suffix`, and use the configured AWS region.
3. Leave **Block all public access** enabled and enable encryption.
4. Open your bucket → **Permissions** → **Cross-origin resource sharing (CORS)** → **Edit**.
5. Paste this JSON and **Save changes**:

```json
[
  {
    "AllowedHeaders": ["*"],
    "AllowedMethods": ["PUT"],
    "AllowedOrigins": [
      "http://127.0.0.1:8000",
      "http://localhost:8000"
    ],
    "ExposeHeaders": ["ETag"],
    "MaxAgeSeconds": 3000
  }
]
```

**This step is required for the original browser-to-S3 upload version.** It fixed your earlier browser `Failed to fetch` error. Use the exact origin shown in your browser's address bar. If the frontend later runs at a different origin, add that origin as appropriate.

## 5. Configure Pinecone (automatic index creation)

1. Open [Pinecone Console](https://app.pinecone.io/).
2. Create an API key and copy it.
3. **Do not manually create an index.** The project creates `atlas-rag-index` automatically on first indexing (or when running the optional check script).
4. The index configuration is **dense vectors, dimension 1024, cosine metric, serverless AWS `us-east-1`**.
5. Your account must allow index creation and have sufficient quota.

## 6. Configure AWS PostgreSQL

1. Open [Render Dashboard](https://console.aws.amazon.com/rds/).
2. Go to Databases, click create database with Full Configuration.
3. Select the PostgreSQL Engine and the Sandbox Template. Give the DB Instance Identifier (confluence-rag), Master Username and Master Password.
4. Give Yes to Public Access. Under Additional Configuration, give the Initial database name.
5. Create the bucket and check in the Databases section. Wait till the bucket is created.
6. Open the instance → security group → Inbound rules → add PostgreSQL, port 5432, source My IP
7. Get the details from the Connectivity and Security Tab.

Example structure only:

```dotenv
SERVER_ADDRESS="YOUR_SERVER_ADDRESS"
PORT=5432
NAME="YOUR_CONNECTION_NAME"
DB_NAME="YOUR_DATABASE_NAME"
USERNAME="YOUR_DATABASE_USERNAME"
PASSWORD="YOUR_DATABASE_PASSWORD"
```

## 7. Configure RIUS and get the API KEY

https://www.glassflow.ai/rius

```dotenv
RIUS_API_KEY = ""
RIUS_SERVICE_NAME=atlas-ai-enterprise
RIUS_DISABLED=false
RIUS_CAPTURE_CONTENT=false

```

## 8. Create the `.env` file

In the project root, copy `.env.example` to `.env`:

```powershell
Copy-Item .env.example .env
```

Edit `.env` to contain:

```dotenv#AWS CREDENTIALS
AWS_ACCESS_KEY_ID='YOUR_AWS_ACCESS_KEY_ID'
AWS_SECRET_ACCESS_KEY='YOUR_AWS_SECRET_ACCESS_KEY'
AWS_REGION='us-east-1'
AWS_S3_BUCKET_NAME='YOUR_AWS_S3_BUCKET_NAME'

#BEDROCK CREDENTIALS
BEDROCK_CHAT_MODEL='amazon.nova-2-lite-v1:0'
BEDROCK_EMBEDDING_MODEL='amazon.titan-embed-text-v1:0'
BEDROCK_EMBEDDING_MODEL_DIMENSION=1024

#Pinecone CREDENTIALS
PINECONE_API_KEY='YOUR_PINECONE_API_KEY'
PINECONE_HOST_NAME='YOUR_PINECONE_HOST_NAME'
PINECONE_CLOUD=aws
PINCONE_REGION=us-east-1
PINECONE_READY_TIMEOUT=180

#POSTGRES CREDENTIALS FROM AWS RDS
SERVER_ADDRESS="YOUR_SERVER_ADDRESS"
PORT=5432
NAME="YOUR_CONNECTION_NAME"
DB_NAME="YOUR_DATABASE_NAME"
USERNAME="YOUR_DATABASE_USERNAME"
PASSWORD="YOUR_DATABASE_PASSWORD"

# App
HITL_ENABLED=true
MEMORY_TURNS=6

# Agentic RAG (optional; defaults shown, see docs/AGENTIC_RAG.md)
AGENT_MAX_STEPS=4
AGENT_MAX_TOOL_CALLS=8
AGENT_TIMEOUT_SECONDS=40
AGENT_PLANNER_ENABLED=true
AGENT_GRADE_RETRIEVAL=true
AGENT_GRADE_ANSWER=true
AGENT_ANSWER_RETRIES=1
AGENT_SUMMARIZE_HISTORY=true
AWS_MAX_ATTEMPTS=5
AWS_READ_TIMEOUT=60
WEB_SEARCH_ENABLED=false
```

If you use temporary AWS credentials, set `AWS_SESSION_TOKEN`; otherwise leave it blank. **Do not set `PINECONE_INDEX_HOST` for this auto-create version.**

## 9. Initialize the database automatically

Run from the project root:

```powershell
python scripts/init_db.py
```

Expected: a success message confirming the PostgreSQL database and **five tables**: `documents`, `feedback`, `audit_events`, `approvals`, and `chat_messages`. The script is safe to rerun with the supplied schema.

If this fails, confirm that Render is running, the External URL is correct, the password has been updated, and your local network can reach Render.



## 10. Run the application

```powershell
uvicorn app.main:app --reload
```

Open these URLs in the browser:

- **App:** http://127.0.0.1:8000
- **API documentation:** http://127.0.0.1:8000/api/docs
- **Liveness:** http://127.0.0.1:8000/health/live
- **Database readiness:** http://127.0.0.1:8000/health/ready

Keep the VS Code terminal running. Use **Ctrl+C** to stop the server.

