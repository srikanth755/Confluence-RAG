from functools import lru_cache
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config=SettingsConfigDict(env_file='.env',extra='ignore')
    aws_region:str='us-east-1'
    aws_access_key_id:str=''
    aws_secret_access_key:str=''
    aws_s3_bucket_name:str=''
    bedrock_embedding_model:str='amazon.titan-embed-text-v2:0'
    bedrock_chat_model:str='amazon.nova-lite-v1:0'
    bedrock_embedding_model_dimension:int=1024
    max_upload_bytes:int=10485760
    pinecone_api_key:str=''
    pinecone_index_name:str='confluence-rag-index'
    pinecone_cloud:str='aws'
    pinecone_region:str='us-east-1'
    pinecone_ready_timeout:int=180
    otel_service_name:str='confluence-rag'
    otel_exporter_otlp_endpoint:str='http://localhost:4318/v1/traces'
    min_relevance:float=0.25
    hitl_enabled:bool=True
    memory_turns:int=6
    rds_server_address:str=''
    rds_port:int=5432
    rds_name:str=''
    rds_db_name:str=''
    rds_db_username:str=''  # not USERNAME: Windows sets that variable itself
    rds_db_password:str=''
    confluence_base_url:str=''
    confluence_email:str=''
    confluence_api_token:str=''


@lru_cache
def settings() -> Settings:
    return Settings()