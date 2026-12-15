"""Optional bounded cross-encoder scoring, isolated from GGUF inference."""
from dataclasses import dataclass,asdict
import math
import multiprocessing
import os
from pathlib import Path
import re
import time
from .search import SearchSession as QuestionSearch


@dataclass(frozen=True)
class RerankConfig:
    enabled:bool=False
    model_dir:str=''
    device:str='cpu'
    candidates:int=40
    top_k:int=5
    batch_size:int=8
    threads:int=2
    max_pair_tokens:int=512
    timeout_seconds:float=5
    startup_seconds:float=60

    def __post_init__(self):
        if type(self.enabled) is not bool:raise ValueError('Reranking enabled must be true/false')
        if not isinstance(self.model_dir,str):raise ValueError('Reranker model_dir must be a local folder path')
        if not isinstance(self.device,str) or (self.device!='cpu' and not re.fullmatch(r'cuda:[0-9]+',self.device)):raise ValueError('Reranker device must be cpu or cuda:N')
        for name,low,high in [('candidates',1,1000),('top_k',1,20),('batch_size',1,64),('threads',1,32),('max_pair_tokens',64,8192)]:
            if type(getattr(self,name)) is not int or not low<=getattr(self,name)<=high:raise ValueError(f'Reranker {name} must be {low}..{high}')
        for name,high in [('timeout_seconds',120),('startup_seconds',300)]:
            if not isinstance(getattr(self,name),(int,float)) or not math.isfinite(getattr(self,name)) or not 0<getattr(self,name)<=high:raise ValueError(f'Reranker {name} must be >0 and <= {high}')


def scoring_worker(connection,options):
    config=RerankConfig(**options)
    os.environ['HF_HUB_OFFLINE']='1';os.environ['TRANSFORMERS_OFFLINE']='1'
    os.environ['TOKENIZERS_PARALLELISM']='false';os.environ['HF_HUB_DISABLE_PROGRESS_BARS']='1'
    os.environ['OMP_NUM_THREADS']=str(config.threads);os.environ['MKL_NUM_THREADS']=str(config.threads)
    if config.device=='cpu':os.environ['CUDA_VISIBLE_DEVICES']=''
    try:
        import torch
        torch.set_num_threads(config.threads);torch.set_num_interop_threads(1)
        if config.device.startswith('cuda:') and (not torch.cuda.is_available() or int(config.device.split(':')[1])>=torch.cuda.device_count()):
            raise ValueError('Requested CUDA device is unavailable in installed PyTorch')
        from sentence_transformers import CrossEncoder
        model=CrossEncoder(config.model_dir,device=config.device,local_files_only=True,trust_remote_code=False,max_length=config.max_pair_tokens)
        underlying=model if hasattr(model,'parameters') else model.model
        expected=torch.device(config.device)
        if any(p.device!=expected for p in underlying.parameters()):raise ValueError('Reranker device verification failed')
        if config.device=='cpu' and torch.cuda.is_initialized():raise ValueError('CPU reranker unexpectedly initialized CUDA')
        capacity=getattr(getattr(model,'config',None),'max_position_embeddings',config.max_pair_tokens)
        if config.max_pair_tokens>capacity:raise ValueError('Pair token budget exceeds model capacity')
        model.predict([('warmup','warmup')],batch_size=1,show_progress_bar=False)
        connection.send({'ready':True,'device':config.device})
        while True:
            pairs=connection.recv()
            if pairs is None:break
            counts=[len(model.tokenizer(a,b,truncation=False)['input_ids']) for a,b in pairs]
            if any(n>config.max_pair_tokens for n in counts):
                connection.send({'error':'pair_token_budget','pair_tokens':counts});continue
            with torch.inference_mode():values=model.predict(pairs,batch_size=config.batch_size,show_progress_bar=False,convert_to_numpy=True)
            scores=values.reshape(-1).tolist() if values.ndim==1 or (values.ndim==2 and values.shape[1]==1) else []
            connection.send({'scores':scores,'pair_tokens':counts,'device':config.device,'gpu_initialized':torch.cuda.is_initialized()})
    except Exception as error:
        try:connection.send({'error':'worker_failure','detail':type(error).__name__+': '+str(error)[:500]})
        except (EOFError,OSError):pass
    finally:connection.close()


class Reranker:
    def __init__(self,config,target=scoring_worker):
        self.config=config;self.target=target;self.process=None;self.connection=None;self.failure=None

    def close(self):
        if self.process is not None:
            if self.process.is_alive():self.process.terminate()
            if self.process.pid is not None:self.process.join(timeout=2)
            if self.process.is_alive():self.process.kill();self.process.join(timeout=2)
            self.process.close();self.process=None
        if self.connection is not None:self.connection.close();self.connection=None

    def receive(self,seconds,cancel_event):
        end=time.monotonic()+seconds
        while time.monotonic()<end:
            if cancel_event is not None and cancel_event.is_set():
                self.close();return {'error':'cancelled'}
            if self.connection.poll(min(.05,max(0,end-time.monotonic()))):
                try:return self.connection.recv()
                except (EOFError,OSError):break
        else:
            self.failure='timeout';self.close();return {'error':'timeout'}
        self.failure='worker_disconnected';self.close();return {'error':self.failure}

    def score(self,pairs,cancel_event=None):
        started=time.perf_counter();cold=self.process is None
        if self.failure:return {'error':self.failure,'seconds':0,'cold':False}
        if not self.config.model_dir or not Path(self.config.model_dir).is_dir():
            self.failure='model_directory_missing';return {'error':self.failure,'seconds':0,'cold':True}
        load_seconds=0
        try:
            if cold:
                context=multiprocessing.get_context('spawn');self.connection,child=context.Pipe()
                self.process=context.Process(target=self.target,args=(child,asdict(self.config)),daemon=True)
                self.process.start();child.close()
                ready=self.receive(self.config.startup_seconds,cancel_event)
                load_seconds=time.perf_counter()-started
                if not ready.get('ready'):
                    reason=ready.get('error','startup_failure')
                    self.failure=None if reason=='cancelled' else reason;self.close()
                    return dict(ready,seconds=time.perf_counter()-started,load_seconds=load_seconds,cold=True)
            self.connection.send(pairs);result=self.receive(self.config.timeout_seconds,cancel_event)
            if result.get('error')=='worker_failure':self.failure='worker_failure';self.close()
            return dict(result,seconds=time.perf_counter()-started,load_seconds=load_seconds,cold=cold)
        except (OSError,EOFError,ValueError) as error:
            self.failure='worker_failure';self.close()
            return {'error':self.failure,'detail':str(error)[:500],'seconds':time.perf_counter()-started,'cold':cold}


GUIDANCE='''Optional reranking is enabled for search. FTS5 still selects matching passages.
search_scope defaults to "shortlist": pagination then covers only the bounded candidate pool,
not all lexical matches. Use search_scope:"exhaustive" to enumerate all matches without
reranking. Newest-first also bypasses reranking. relevance_query optionally supplies a
natural-language relevance question; otherwise the original user question is used.
Scores measure estimated relevance, not factual correctness, freshness or probability.
'''
