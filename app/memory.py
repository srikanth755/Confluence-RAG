"""Chat memory on the rag schema: users, conversations, messages."""
import json
import re
import uuid
from app.db import get_connection
from app.config import settings
from app.models import embedding_model_name

APP_VERSION = '0.1.0'
DEFAULT_GROUPS = ('workspace',)


class ConversationNotFound(Exception):
    """The conversation does not exist or belongs to someone else (reported as 404 so ids cannot be probed)."""


class MessageNotFound(Exception):
    """The message (or trace) does not exist or belongs to someone else."""


def ensure_conversation(conversation_id: uuid.UUID, user_id: uuid.UUID, title: str = ''):
    """Create the conversation for user_id, or confirm user_id owns it. Raises ConversationNotFound otherwise."""
    with get_connection() as conn:
        conn.execute("""INSERT INTO rag.conversations(conversation_id, user_id, title) VALUES (%s,%s,%s)
                        ON CONFLICT (conversation_id) DO NOTHING""", (conversation_id, user_id, title[:80]))
        owner = conn.execute("SELECT user_id FROM rag.conversations WHERE conversation_id=%s",
                             (conversation_id,)).fetchone()
    if not owner or owner['user_id'] != user_id:
        raise ConversationNotFound()


def history(conversation_id: uuid.UUID, user_id: uuid.UUID):
    """Recent turns of a conversation the user owns (empty if it is not theirs)."""
    with get_connection() as conn:
        return conn.execute("""SELECT role::text AS role, content FROM (
            SELECT m.message_id, m.role, m.content FROM rag.messages m
            JOIN rag.conversations c USING (conversation_id)
            WHERE m.conversation_id=%s AND c.user_id=%s ORDER BY m.message_id DESC LIMIT %s
        ) recent ORDER BY message_id ASC""", (conversation_id, user_id, settings().memory_turns * 2)).fetchall()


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


def list_messages(conversation_id: uuid.UUID, user_id: uuid.UUID, is_admin: bool = False):
    """Messages of a conversation. Owner only; the admin may read any conversation. Raises ConversationNotFound."""
    with get_connection() as conn:
        owner = conn.execute("SELECT user_id FROM rag.conversations WHERE conversation_id=%s",
                             (conversation_id,)).fetchone()
        if not owner or (owner['user_id'] != user_id and not is_admin):
            raise ConversationNotFound()
        return conn.execute("""SELECT message_id, role::text AS role, content, citations, created_at
          FROM rag.messages WHERE conversation_id=%s ORDER BY message_id ASC LIMIT 100""",
          (conversation_id,)).fetchall()


def check_feedback_target(message_id: int, user_id: uuid.UUID, trace_id: uuid.UUID | None = None) -> None:
    """The message must be in one of user_id's conversations; a given trace must belong to that message.
    Raises MessageNotFound."""
    with get_connection() as conn:
        row = conn.execute("""SELECT 1 AS ok FROM rag.messages m JOIN rag.conversations c USING (conversation_id)
                              WHERE m.message_id=%s AND c.user_id=%s""", (message_id, user_id)).fetchone()
        if not row:
            raise MessageNotFound()
        if trace_id is not None:
            t = conn.execute("""SELECT 1 AS ok FROM rag.query_traces WHERE trace_id=%s AND user_id=%s
                                AND assistant_message_id=%s""", (trace_id, user_id, message_id)).fetchone()
            if not t:
                raise MessageNotFound()


def save_trace(conversation_id, user_id, user_msg_id, assistant_msg_id, question, answer, status, tr, error=None,
               groups=DEFAULT_GROUPS):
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
                 json.dumps({'allowed_groups': list(groups)}), s.bedrock_chat_model,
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
