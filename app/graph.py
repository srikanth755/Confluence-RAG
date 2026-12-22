from app.observability import trace
from typing import TypedDict,Any
import time
from langgraph.graph import StateGraph,START,END
from app.aws import answer
from app.models import embed,rerank
from app.vector import search
from app.config import settings
from app.gaurdrails.guardrails import check_input,check_output


class State(TypedDict,total=False):
    question:str
    principal:Any
    passages:list
    answer:str
    sources:list
    status:str
    history:list
    trace:dict


@trace("guard")
def guard(s):
    t0=time.perf_counter()
    q=check_input(s['question'])
    return {'question':q,'trace':{'guard_ms':round((time.perf_counter()-t0)*1000,3)}}


@trace("retrieve")
def retrieve(s):
    p=s['principal']
    # Include the most recent user question for short follow-ups such as 'summarize that'.
    prior_questions=[m['content'] for m in s.get('history',[]) if m['role']=='user']
    query=(prior_questions[-1]+'\nFollow-up: '+s['question']) if prior_questions else s['question']
    t0=time.perf_counter(); vec=embed(query)
    cfg=settings()
    # Fetch a wide candidate set; the reranker narrows it to the best few.
    t1=time.perf_counter(); raw=search(p.tenant,vec,p.groups,p.subject,limit=cfg.reranker_candidates if cfg.reranker_enabled else 5)
    t2=time.perf_counter()
    candidates=[h for h in raw if h['score']>=cfg.min_relevance]
    hits=rerank(query,candidates,cfg.reranker_top_n) if cfg.reranker_enabled else candidates
    t3=time.perf_counter()
    used_ids={h['id'] for h in hits}
    final_rank={h['id']:i+1 for i,h in enumerate(hits)}      # position in the prompt: [1], [2], ...
    candidate_ids={h['id'] for h in candidates}
    sources=[{'index':i+1,'document_id':h['metadata'].get('document_id',''),'title':h['metadata'].get('title',''), 'page':h['metadata'].get('page',1),'section':h['metadata'].get('heading_path',''),'excerpt':h['metadata'].get('text','')[:320]} for i,h in enumerate(hits)]
    tr={**s.get('trace',{}),   # keeps guard_ms
        'query':query,'embed_ms':int((t1-t0)*1000),'retrieval_ms':int((t2-t1)*1000),'rerank_ms':int((t3-t2)*1000),
        'n_vector_hits':len(raw),'n_candidates':len(candidates),'n_used':len(hits),
        'dropped_below_min_relevance':len(raw)-len(candidates),
        'rerank_applied':any('rerank_score' in h for h in candidates),
        # `retrieved` is in vector-rank order (rank 1 = best vector score). final_rank is the position in
        # the prompt after reranking (None if the chunk was not used).
        'retrieved':[{'rank':i+1,'chunk_id':h['id'],'document_id':h['metadata'].get('document_id'),'score':h['score'],
                      'rerank_score':h.get('rerank_score'),'above_min_relevance':h['id'] in candidate_ids,
                      'final_rank':final_rank.get(h['id']),'used':h['id'] in used_ids} for i,h in enumerate(raw)]}
    return {'passages':hits,'sources':sources,'trace':tr}



def route(s): return 'generate' if s['passages'] else 'no_evidence'


@trace("no_evidence")
def no_evidence(s): return {'answer':'I could not find supporting evidence in documents you are authorized to access.','status':'no_evidence'}



@trace("generate")
def generate(s):
    evidence='\n\n'.join(f'[{i+1}] {h["metadata"].get("title", "Document")}{" > " + h["metadata"]["heading_path"] if h["metadata"].get("heading_path") else ""}: {h["metadata"].get("text", "")}' for i,h in enumerate(s['passages']))
    t0=time.perf_counter()
    text,usage=answer(s['question'],evidence,s.get('history',[]))
    tr={**s.get('trace',{}),'llm_ms':int((time.perf_counter()-t0)*1000),
        'prompt_tokens':usage.get('inputTokens'),'completion_tokens':usage.get('outputTokens')}
    return {'answer':text,'status':'answered','trace':tr}



@trace("validate")
def validate(s): return {'answer':check_output(s['answer'])}



def make_graph():
    g=StateGraph(State)
    for name,fn in [('guard',guard),('retrieve',retrieve),('no_evidence',no_evidence),('generate',generate),('validate',validate)]:g.add_node(name,fn)
    g.add_edge(START,'guard');g.add_edge('guard','retrieve')
    g.add_conditional_edges('retrieve',route,{'generate':'generate','no_evidence':'no_evidence'})
    g.add_edge('generate','validate');g.add_edge('validate',END);g.add_edge('no_evidence',END)
    return g.compile()



graph=make_graph()



@trace("chat")
def chat(p,question,history=None):
    t0=time.perf_counter()
    r=graph.invoke({'principal':p,'question':question,'history':history or []})
    tr={**r.get('trace',{}),'total_ms':int((time.perf_counter()-t0)*1000)}
    return {'answer':r['answer'],'sources':r.get('sources',[]),'status':r.get('status','answered'),
            'trace':tr}
