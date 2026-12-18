# Create a Virtual Environment and activate it and install the requirements.txt.
- python -m venv conrag
- Set-ExecutionPolicy -Scope CurrentUser -ExecutionPolicy RemoteSigned
- .\conrag\Scripts\Activate.ps1

# Phase 1 Infrastructure setup
## AWS Setup

- Create IAM user and give acccess to the services you need to use here like S3, EC2, Bedrock, ECR etc.
- Get the credential saved in the env file


# Docker commands
- check the docker version in the terminal by docker --version
- open the docker desktop app.
- Run the docker, docker run -d --name jaeger -p 16686:16686 -p 4318:4318 jaegertracing/all-in-one
The first run downloads the image, which takes a minute.
Open http://localhost:16686 to see the Jaeger UI.
- docker stop jaeger to stop the instance and docker start jaeger to start. Once restart you lost your data.
- docker rm -f jaeger to remove the container