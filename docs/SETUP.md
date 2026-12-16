# Create a Virtual Environment and activate it and install the requirements.txt.
- python -m venv conrag
- Set-ExecutionPolicy -Scope CurrentUser -ExecutionPolicy RemoteSigned
- .\conrag\Scripts\Activate.ps1

# Phase 1 Infrastructure setup
## AWS Setup

- Create IAM user and give acccess to the services you need to use here like S3, EC2, Bedrock, ECR etc.
- Get the credential saved in the env file
