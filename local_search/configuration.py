"""Shared app configuration for desktop and command-line entry points."""
import json
from pathlib import Path


def configuration(path):
    path=Path(path).resolve();data=json.loads(path.read_text('utf-8'))
    if not isinstance(data.get('sources'),list):raise ValueError('Configuration requires a sources list')
    from urllib.parse import urlsplit
    options=data.get('embeddings',{})
    for key in ('gguf_path','server_executable','torch_lib'):
        if options.get(key):
            options[key]=str((path.parent/Path(options[key]).expanduser()).resolve())
    if options.get('gguf_path'):
        if Path(options['gguf_path']).suffix.lower()!='.gguf':
            raise ValueError('Choose a GGUF embedding model')
        if type(options.get('gpu_layers',0)) is not int or options.get('gpu_layers',0)<-1:
            raise ValueError('Embedding GPU layers must be -1 or greater')
    elif any(source.get('section_embeddings') for source in data['sources']):
        endpoint=urlsplit(options.get('url',''))
        if endpoint.scheme not in ('http','https') or endpoint.hostname not in ('localhost','127.0.0.1','::1') or not options.get('model'):
            raise ValueError('Section embeddings require a loopback embeddings.url and a model')
    names=[]
    for source in data['sources']:
        if source.get('type') not in ('folder','clipper'):raise ValueError('Source type must be folder or clipper')
        if not source.get('name') or not source.get('path'):raise ValueError('Every source requires name and path')
        if type(source.get('closed_snapshot',False)) is not bool:raise ValueError('closed_snapshot must be true or false')
        if source.get('network_mode') not in (None,'closed_snapshot','export'):raise ValueError('network_mode must be closed_snapshot or export')
        if source['type']=='clipper':
            from .ingest import clipper_metadata_mapping
            clipper_metadata_mapping(source)
            if source.get('service_url'):
                from .attachments import validate_service_url
                source['service_url'] = validate_service_url(source['service_url'])
        if source.get('refresh_mode','quick') not in ('quick','full'):raise ValueError('refresh_mode must be quick or full')
        exclusions=source.get('exclude_dirs',[])
        if not isinstance(exclusions,list) or any(
                not isinstance(name,str) or not name.strip() or name in ('.','..')
                or '/' in name or chr(92) in name for name in exclusions):
            raise ValueError('exclude_dirs must be a list of directory names')
        policy=source.get('refresh_policy','every')
        if policy not in ('every','scheduled','manual'):
            raise ValueError('refresh_policy must be every, scheduled or manual')
        hours=source.get('refresh_interval_hours')
        if policy=='scheduled' and (type(hours) not in (int,float) or not 0 < hours <= 87600):
            raise ValueError('Scheduled sources require refresh_interval_hours above 0 and at most 87600')
        if type(source.get('section_embeddings',False)) is not bool:
            raise ValueError('section_embeddings must be true or false')
        names.append(source['name'])
        source['path']=str((path.parent/Path(source['path']).expanduser()).resolve())
        if source.get('ascii_ratio',.8)<0 or source.get('ascii_ratio',.8)>1:raise ValueError('ascii_ratio must be 0..1')
    if len(set(names))!=len(names):raise ValueError('Source names must be unique and stable')
    data['database']=str((path.parent/Path(data.get('database','data/library.sqlite3'))).resolve())
    for key in ('enabled','auto_sync'):
        if type(data.get('library_sync',{}).get(key,False)) is not bool:raise ValueError('library_sync '+key+' must be true or false')
    viewer=data.get('pdf_viewer',{})
    if viewer.get('viewer','acrobat') not in ('chrome','acrobat'):raise ValueError('PDF viewer must be chrome or acrobat')
    if type(viewer.get('enabled',False)) is not bool:raise ValueError('pdf_viewer enabled must be true or false')
    if data.get('prompts_file'):
        data['prompts_file']=str((path.parent/Path(data['prompts_file']).expanduser()).resolve())
    for source in data['sources']:
        if Path(source['path'])==Path(data['database']):raise ValueError('Library database must not overwrite a source database')
    model=data.setdefault('model',{})
    if model.get('backend','gguf')=='server':
        from .inference_server import validate_server

        validate_server(model)
    elif model.get('backend','gguf')!='gguf':
        raise ValueError('Model backend must be gguf or server')
    tool_tokens=data.get('agent_options',{}).get('tool_output_tokens')
    if tool_tokens is not None and (type(tool_tokens) is not int or tool_tokens < 64):
        raise ValueError('agent_options.tool_output_tokens must be at least 64')
    concurrency=data.get('metadata_concurrency',1)
    if type(concurrency) is not int or not 1 <= concurrency <= 8:
        raise ValueError('metadata_concurrency must be 1..8')
    note_tokens=data.get('agent_options',{}).get('note_tokens',6000)
    if type(note_tokens) is not int or not 64<=note_tokens<=32768:raise ValueError('Notebook budget must be 64..32768 tokens')
    if data.get('agent_options',{}).get('effort','legacy') not in ('legacy','quick','balanced','thorough'):raise ValueError('Invalid answer effort mode')
    for key in ('first_turn_json','repair_invalid_json'):
        if type(data.get('agent_options',{}).get(key,False)) is not bool:raise ValueError(key+' must be true or false')
    if data.get('search_input_mode','simple') not in ('simple','advanced'):raise ValueError('Invalid search input mode')
    if data.get('reranker',{}).get('model_dir'):
        data['reranker']['model_dir']=str((path.parent/Path(data['reranker']['model_dir']).expanduser()).resolve())
    for key in ('path','torch_lib'):
        if model.get(key):model[key]=str((path.parent/Path(model[key]).expanduser()).resolve())
    if data.setdefault('metadata_report_retention','diagnostic') not in ('compact','standard','diagnostic'):
        raise ValueError('metadata_report_retention must be compact, standard or diagnostic')
    if type(data.get('verify_model_fingerprint',False)) is not bool:
        raise ValueError('verify_model_fingerprint must be true or false')
    return data
