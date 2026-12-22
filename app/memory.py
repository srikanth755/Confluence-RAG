"""Chat memory on the rag schema: users, conversations, messages."""
import json
import re
import uuid
from app.db import get_connection
from app.config import settings
from app.models import embedding_model_name

DEMO_EXTERNAL_ID = 'demo-user'
APP_VERSION = '0.1.0'


def ensure_user(external_id: str = DEMO_EXTERNAL_ID, display_name: str = 'Demo user') -> uuid.UUID:
    with get_connection() as conn:
        return conn.execute(
            """INSERT INTO rag.users(external_id, display_name, last_seen_at) VALUES (%s,%s,now())
               ON CONFLICT (external_id) DO UPDATE SET last_seen_at=now() RETURNING user_id""",
            (external_id, display_name)).fetchone()['user_id']


def ensure_conversation(conversation_id: uuid.UUID, user_id: uuid.UUID, title: str = ''):
    with get_connection() as conn:
        conn.execute("""INSERT INTO rag.conversations(conversation_id, user_id, title) VALUES (%s,%s,%s)
                        ON CONFLICT (conversation_id) DO NOTHING""", (conversation_id, user_id, title[:80]))


def history(conversation_id: uuid.UUID):
    with get_connection() as conn:
        return conn.execute("""SELECT role::text AS role, content FROM (
            SELECT message_id, role, content FROM rag.messages
            WHERE conversation_id=%s ORDER BY message_id DESC LIMIT %s
        ) recent ORDER BY message_id ASC""", (conversation_id, settings().memory_turns * 2)).fetchall()


def save_turn(conversation_id: uuid.UUID, question: str, response: str, citations=None) -> tuple[int, int]:
    """Store the user question and assistant answer; return (user_message_id, assistant_message_id)."""
    with get_connection() as conn:
        uid = conn.execute("INSERT INTO rag.messages(conversation_id, role, content) VALUES (%s,'user',%s) RETURNING message_id",
                           (conversation_id, question)).fetchone()['message_id']
        row = conn.execute("""INSERT INTO rag.messages(conversation_id, role, content, citations)
                              VALUES (%s,'assistant',%s,%s::jsonb) RETURNING message_id""",
                           (conversation_id, response, json.dumps(citations or []))).fetchone()
        conn.execute("UPDATE rag.conversations SET updated_at=now() WHERE conversation_id=%s", (conversation_id,))
    return uid, row['message_id']


def list_messages(conversation_id: uuid.UUID):
    with get_connection() as conn:
        return conn.execute("""SELECT message_id, role::text AS role, content, citations, created_at
          FROM rag.messages WHERE conversation_id=%s ORDER BY message_id ASC LIMIT 100""",
          (conversation_id,)).fetchall()


def save_trace(conversation_id, user_id, user_msg_id, assistant_msg_id, question, answer, status, tr, error=None):
    """Log one pipeline run to rag.query_traces and rag.retrieved_chunks. Never raises into the request."""
    s = settings()
    cited = {int(n) for n in re.findall(r'\[(\d+)\]', answer or '')}
    retrieved = tr.get('retrieved', [])
    ok_status = 'error' if error else ('ok' if status == 'answered' else 'no_results')
    # total_ms is measured around the whole graph run; fall back to summing the stages we know about.
    total = tr.get('total_ms') or sum(tr.get(k) or 0 for k in ('embed_ms', 'retrieval_ms', 'rerank_ms', 'llm_ms'))
    try:
        with get_connection() as conn:
            trace_id = conn.execute("""INSERT INTO rag.query_traces(conversation_id,user_message_id,assistant_message_id,
                user_id,original_query,rewritten_query,embedding_model,pinecone_index,pinecone_namespace,top_k,metadata_filter,
                llm_model,prompt_tokens,completion_tokens,embed_latency_ms,retrieval_latency_ms,rerank_latency_ms,llm_latency_ms,
                total_latency_ms,status,error_message,app_version)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING trace_id""",
                (conversation_id, user_msg_id, assistant_msg_id, user_id, question, tr.get('query'),
                 embedding_model_name(), s.pinecone_index_name, 'tenant-default', s.reranker_top_n,
                 json.dumps({'allowed_groups': ['workspace']}), s.bedrock_chat_model,
                 tr.get('prompt_tokens'), tr.get('completion_tokens'), tr.get('embed_ms'), tr.get('retrieval_ms'),
                 tr.get('rerank_ms'), tr.get('llm_ms'), total, ok_status, error, APP_VERSION)).fetchone()['trace_id']
            used = 0
            for rank, h in enumerate(retrieved, 1):
                if h['used']: used += 1
                # [n] in the answer is the chunk's position in the prompt (final_rank, after reranking).
                # Older traces without final_rank fall back to counting used chunks in vector order.
                prompt_pos = h.get('final_rank') or used
                conn.execute("""INSERT INTO rag.retrieved_chunks(trace_id,rank,chunk_id,document_id,vector_score,
                    rerank_score,used_in_prompt,cited_in_answer) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
                    (trace_id, rank, h['chunk_id'], h['document_id'], h['score'], h.get('rerank_score'), h['used'],
                     h['used'] and prompt_pos in cited))
        return trace_id
    except Exception as exc:
        print(f'[WARN] Could not save trace: {exc}')
