from functools import lru_cache
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config=SettingsConfigDict(env_file='.env',extra='ignore')
    aws_region:str='us-east-1'
    aws_access_key_id:str=''
    aws_secret_access_key:str=''
    aws_s3_bucket_name:str=''

    bedrock_chat_model:str='amazon.nova-2-lite-v1:0'

    bedrock_guardrail_id:str=''
    bedrock_guardrail_version:str=''
    guardrail_fail_open:bool=True  # if the Bedrock guardrail call errors: True = rely on regex only, False = block
    
    # Local embedder (BGE-M3) and reranker (BGE reranker v2 m3)
    embedding_provider:str='bge'  # 'bge' (local) or 'bedrock'
    bge_embedding_model:str='BAAI/bge-m3'
    bge_embedding_max_length:int=8192
    bge_embedding_model_dimension:int=1024
    bge_embedding_batch_size:int=32
    reranker_enabled:bool=True
    bge_reranker_model:str='BAAI/bge-reranker-v2-m3'
    reranker_candidates:int=30  # chunks fetched from Pinecone before reranking
    reranker_top_n:int=5  # chunks kept after reranking
    reranker_min_score:float=0.0  # normalized 0-1; drop reranked chunks below this
    model_device:str='auto'  # 'auto', 'cpu' or 'cuda'
    model_use_fp16:bool=False  # enable only on GPU
    model_cache_dir:str=''  # HF cache dir; set to a mounted volume in Docker

    max_upload_bytes:int=10485760

    pinecone_api_key:str=''
    pinecone_index_name:str='confluence-rag-bge-index'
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

    # Authentication (see docs/AUTH_ADMIN_AND_MEMBERS.md)
    app_env:str='prod'  # 'dev' or 'prod'
    auth_enabled:bool=True  # may be False only when app_env == 'dev'; the app refuses to start otherwise
    admin_token_hash:str=''  # SHA-256 hex of the admin bearer token (python scripts/generate_admin_token.py)
    token_last_used_interval_seconds:int=60  # throttle for users.last_seen_at writes
    auth_fail_limit_per_minute:int=20  # failed token lookups allowed per client address

    confluence_base_url:str=''
    confluence_email:str=''
    confluence_api_token:str=''


@lru_cache
def settings() -> Settings:
    return Settings()