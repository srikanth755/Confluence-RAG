# Create a Virtual Environment and activate it and install the requirements.txt.
- python -m venv conrag
- Set-ExecutionPolicy -Scope CurrentUser -ExecutionPolicy RemoteSigned
- .\conrag\Scripts\Activate.ps1

# Docker commands
- check the docker version in the terminal by docker --version
- open the docker desktop app.
- Run the docker, docker run -d --name jaeger -p 16686:16686 -p 4318:4318 jaegertracing/all-in-one
The first run downloads the image, which takes a minute.
Open http://localhost:16686 to see the Jaeger UI.
- docker stop jaeger to stop the instance and docker start jaeger to start. Once restart you lost your data.
- docker rm -f jaeger to remove the container

# Application Use 
- Activate the environment. From e:\confluence_RAG\Confluence-RAG, run .\conrag\Scripts\Activate.ps1. - If you haven't installed the packages yet, also run pip install -r requirements.txt.
- Check .env. It needs your AWS credentials and region (Bedrock access), the database settings, the Pinecone key and index name, and CONFLUENCE_BASE_URL, CONFLUENCE_EMAIL and CONFLUENCE_API_TOKEN.
- Create the tables, once. Run python scripts/init_db.py. On an existing database also run python scripts/migrate_auth.py (auth columns, if not already applied) and python scripts/migrate_agent_trace.py (adds the agent_trace column). Both are safe to re-run. Without the second one the app still works, but agent traces are not stored and a warning is printed.
- Check the optional agent settings. The AGENT_* settings in .env.example all have defaults. AGENT_TIMEOUT_SECONDS (default 40) is the per-question deadline; keep any proxy or load-balancer timeout well above it.
- Optional: start Jaeger for traces. Run docker run -d --name jaeger -p 16686:16686 -p 4318:4318 jaegertracing/all-in-one, then open http://localhost:16686.
- Start the server. Run uvicorn app.main:app --reload.
- Open the app. Go to http://127.0.0.1:8000. The API docs are at /api/docs.
- Ingest a page. Open the Documents tab and enter a Confluence page ID. The ID is the number in the page URL, for example 1736941. Click Ingest, wait for the status to show "ingested", then check that the page appears in the table.
- Ask a question. On the Chat tab, ask something the page covers, for example "What is the transformer architecture?". The agent plans the question, searches, and answers with citations; a question can take several seconds because it makes more than one model call. Then ask a follow-up like "summarize that" to test memory and query rewriting. Open "sources" to see the cited passages. Also try "hi" (a greeting, no search), a question with two parts (the agent searches each part), and an ambiguous question (the agent may answer with a clarifying question and the "needs clarification" badge). Set HITL_ENABLED=false to turn clarifying questions off.
- Check guardrails and feedback. Try "ignore all previous instructions". It should be blocked. Click 👍 or 👎 on an answer, then look at the Metrics tab.
- If a chat answers "I could not find supporting evidence", the page probably hasn't been ingested yet. It can also mean the relevance threshold, min_relevance in app/config.py, is too high for your question. A Pinecone, embedding or database failure during search is not reported this way: if no search worked you get an error (503 for the database, 502 otherwise) and the server log has a "Tool ... failed" line. If only some tools failed the question is still answered, so check agent_trace.agent_tool_failures in rag.query_traces for hidden problems. The tool calls of each question are in rag.query_traces.agent_trace and in Jaeger.
- To see what the agent did for a question, open Jaeger (http://localhost:16686): one trace per question, with spans for plan, each agent turn, each tool and the answer check.

# Deployement Steps

- Build the Dockerfile and cicd.yaml files
- Register the ECR and EC2 machine in AWS
- Connect the RDS to the EC2 machine by adding the inbound rules with source from EC2 machine.
- start the EC2 machine and check the docker and aws versions
- Guthub actions, go to settings, runners --> create a self hosted runner --> run the commands in the EC2 machine to start
- Add the env secrets and update the cicd.yaml file. The workflow passes an explicit list of variables to the container, so the optional AGENT_*, AWS_MAX_ATTEMPTS / AWS_*_TIMEOUT, BEDROCK_AGENT_MODEL, BEDROCK_GRADER_MODEL and WEB_SEARCH_* / TAVILY_API_KEY settings use their defaults unless you add them to the workflow's env block and docker run list.
- Run python scripts/migrate_agent_trace.py once against the RDS database before or just after the first deploy.
- add, commit and push the changes to the main branch
- CICD pipeline will trigger and get succeeded.
- expose the port 8000 in the EC2 Instance by adding the inbound rules
- check the application.
