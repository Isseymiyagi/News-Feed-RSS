from pathlib import Path
from fastapi import FastAPI, HTTPException, Request
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from news_vault_supabase_db import get_connection
from country_config import NAME_TO_ISO, COUNTRY_ANCHORS
from personal_ranking import rank_stories
import reader_store
app=FastAPI()
ROOT=Path(__file__).resolve().parents[1]
@app.middleware('http')
async def local_only(request: Request, call_next):
    if request.url.hostname not in ('localhost','127.0.0.1') or (request.method not in ('GET','HEAD') and request.headers.get('origin') not in (None,'http://127.0.0.1:8765','http://localhost:8765')):
        return JSONResponse({'detail':'Local access only'},403)
    return await call_next(request)
def query(sql,args=()):
    with get_connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute(sql,args)
        return cur.fetchall() if cur.description else []
@app.get('/api/news')
def news(mode:str='latest',country:str='',topic:str=''):
    rows=query('''SELECT id,title,source,summary,country_code,"timestamp",link_url,image_url,published_at,resolved_image_url,image_type,image_attribution,image_license,image_status,importance_score,event_id,intelligence_metadata FROM public.articles WHERE processing_status='completed' AND (%s='' OR country_code=%s OR intelligence_metadata->'countries_mentioned' ? %s OR intelligence_metadata->'countries_affected' ? %s) AND (%s='' OR intelligence_metadata->>'primary_topic'=%s OR intelligence_metadata->'secondary_topics' ? %s) ORDER BY "timestamp" DESC NULLS LAST LIMIT 500''',(country,country,country,country,topic,topic,topic))
    if mode=='top':
        rows.sort(key=lambda r:r['importance_score'] or 0,reverse=True)
        seen=set(); rows=[r for r in rows if (k:=r['event_id'] or -r['id']) not in seen and not seen.add(k)]
    if mode=='personal':
        f=query('SELECT article_id,event_id,signal FROM public.reader_feedback'); rows=rank_stories(rows,reader_store.get_preferences(),{r['article_id']:r['signal'] for r in f if r['article_id']},{r['event_id']:r['signal'] for r in f if r['event_id']})
    return rows[:100]
# Separate search endpoint preserves the existing briefing API contract.
from fastapi import Query
from datetime import date, timedelta
from typing import Optional

@app.get('/api/news-filters')
def news_filters():
    return {'publishers':[r['source'] for r in query("SELECT DISTINCT source FROM public.articles WHERE processing_status='completed' AND source IS NOT NULL AND source<>'' ORDER BY source")]}

@app.get('/api/news-search')
def news_search(mode:str='latest', q:str='', publisher:str='', country:str='', topic:str='', image:str='', start:Optional[date]=None, end:Optional[date]=None, sort:str='default', article_id:Optional[int]=None, page:int=Query(1,ge=1), size:int=Query(20,ge=1,le=100)):
    conditions=["processing_status='completed'"]; args=[]
    def add(clause,*values):
        conditions.append(clause); args.extend(values)
    if q.strip():
        # strpos treats wildcard characters as literal text.
        add("strpos(lower(concat_ws(' ',title,summary,intelligence_metadata->>'display_title',intelligence_metadata->>'entities')),lower(%s))>0",q.strip())
    if publisher: add('source=%s',publisher)
    if country: add("(country_code=%s OR intelligence_metadata->'countries_mentioned' ? %s OR intelligence_metadata->'countries_affected' ? %s)",country,country,country)
    if topic: add("(intelligence_metadata->>'primary_topic'=%s OR intelligence_metadata->'secondary_topics' ? %s)",topic,topic)
    if article_id is not None: add('id=%s',article_id)
    if start: add('published_at >= %s::date',start)
    if end: add('published_at < %s::date',end+timedelta(days=1))
    if start and end and start>end: raise HTTPException(400,'Invalid date range')
    image_filters={'pending_review':"image_status='pending_review'",'approved':"image_status='approved'",'auto_accepted':"image_status='auto_accepted'",'resolved':"resolved_image_url IS NOT NULL AND image_status IS DISTINCT FROM 'rejected'",'replacement':"resolved_image_url IS NOT NULL AND resolved_image_url IS DISTINCT FROM image_url AND image_status IS DISTINCT FROM 'rejected'",'original':"resolved_image_url IS NOT NULL AND resolved_image_url=image_url",'unresolved':"image_status='unresolved'",'unchecked':"image_status IS NULL",'rejected':"image_status='rejected'"}
    if image in image_filters: conditions.append(image_filters[image])
    where=' AND '.join(conditions)
    columns='id,title,source,summary,country_code,"timestamp",link_url,image_url,published_at,resolved_image_url,image_type,image_attribution,image_license,image_status,image_source,image_checked_at,importance_score,event_id,intelligence_metadata'
    base=f'SELECT {columns} FROM public.articles WHERE {where}'
    if mode=='top':
        base=f'SELECT {columns} FROM (SELECT {columns},row_number() OVER(PARTITION BY event_id, CASE WHEN event_id IS NULL THEN id END ORDER BY importance_score DESC NULLS LAST, "timestamp" DESC NULLS LAST,id DESC) AS rn FROM public.articles WHERE {where}) ranked WHERE rn=1'
    order={'newest':'"timestamp" DESC NULLS LAST,id DESC','oldest':'"timestamp" ASC NULLS LAST,id ASC','importance':'importance_score DESC NULLS LAST,"timestamp" DESC NULLS LAST,id DESC','checked':'image_checked_at DESC NULLS LAST,id DESC'}
    if mode=='personal' and sort=='default':
        rows=query(base,tuple(args)); f=query('SELECT article_id,event_id,signal FROM public.reader_feedback')
        rows=rank_stories(rows,reader_store.get_preferences(),{r['article_id']:r['signal'] for r in f if r['article_id']},{r['event_id']:r['signal'] for r in f if r['event_id']})
        return {'rows':rows[(page-1)*size:page*size],'total':len(rows)}
    ordering=order.get(sort,order['importance' if mode=='top' else 'newest'])
    total=query(f'SELECT count(*) AS n FROM ({base}) matches',tuple(args))[0]['n']
    rows=query(f'SELECT * FROM ({base}) matches ORDER BY {ordering} LIMIT %s OFFSET %s',(*args,size,(page-1)*size))
    return {'rows':rows,'total':total}

@app.post('/api/image-review/{id}')
def image_review(id:int,d:dict):
    action=d.get('action')
    if action not in ('approve','reject','retry'): raise HTTPException(400,'Unknown review action')
    with get_connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        cur.execute('SELECT * FROM public.articles WHERE id=%s FOR UPDATE',(id,)); row=cur.fetchone()
        if not row: raise HTTPException(404,'Article not found')
        if row['resolved_image_url'] != d.get('expected_url'): raise HTTPException(409,'Candidate changed; refresh review')
        if action in ('approve','reject'):
            if not row['resolved_image_url'] or not row['image_hash']: raise HTTPException(400,'No validated candidate')
            cur.execute('INSERT INTO atlas_image_feedback(article_id,image_hash,image_url,features,reward) VALUES(%s,%s,%s,%s,%s) ON CONFLICT(article_id,image_hash) DO UPDATE SET reward=excluded.reward,features=excluded.features,reviewed_at=now()', (id,row['image_hash'],row['resolved_image_url'],Jsonb(row['image_features']) if row['image_features'] else None,int(action=='approve')))
            status='approved' if action=='approve' else 'rejected'
            cur.execute('UPDATE articles SET image_status=%s WHERE id=%s',(status,id))
        else:
            if row['image_status']=='approved': raise HTTPException(400,'Reject approved candidate before retrying')
            status='unresolved'
            cur.execute('DELETE FROM public.atlas_image_retry WHERE id=%s',(id,))
            cur.execute('UPDATE articles SET image_status=%s,resolved_image_url=NULL,image_hash=NULL,image_source=NULL,image_type=NULL,image_attribution=NULL,image_license=NULL,image_features=NULL,image_rank_score=NULL WHERE id=%s',(status,id))
    return {'ok':True,'status':status}

@app.get('/api/config')
def config(): return {'countries':NAME_TO_ISO,'anchors':COUNTRY_ANCHORS,'legacy_images':__import__('json').loads((ROOT/'atlas_web/legacy_images.json').read_text())}
@app.get('/api/geo')
def geo(): return FileResponse(ROOT/'world_countries.json')
@app.get('/api/preferences')
def preferences(): return reader_store.get_preferences()
@app.post('/api/preferences')
def save_preferences(d:dict): reader_store.save_preferences(d['topics'],d['countries'],d['publishers']); return {'ok':True}
@app.post('/api/bookmark')
def bookmark(d:dict): reader_store.set_bookmark(d['enabled'],article_id=d['id']); return {'ok':True}
@app.post('/api/feedback')
def feedback(d:dict): reader_store.set_feedback(d['signal'],article_id=d['id']); return {'ok':True}
@app.get('/api/saved')
def saved(): return reader_store.saved_stories()
@app.get('/api/dossiers')
def dossiers(): return query('SELECT * FROM public.atlas_dossiers ORDER BY updated_at DESC')
@app.post('/api/dossiers')
def create(d:dict): return query('INSERT INTO public.atlas_dossiers(title,countries,topics) VALUES(%s,%s,%s) RETURNING *',(d['title'],d.get('countries',[]),d.get('topics',[])))[0]
@app.put('/api/dossiers/{id}')
def update(id:int,d:dict): return query('UPDATE public.atlas_dossiers SET title=%s,countries=%s,topics=%s,status=%s,document=%s,updated_at=now() WHERE id=%s RETURNING *',(d['title'],d['countries'],d['topics'],d['status'],Jsonb(d['document']),id))
@app.get('/api/events')
def events(): return query('SELECT * FROM public.atlas_research_events ORDER BY occurred_on DESC')
@app.post('/api/events')
def event(d:dict): return query('INSERT INTO public.atlas_research_events(dossier_id,title,occurred_on,category,confidence,lat,lng,source_url) VALUES(%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *',(d['dossier_id'],d['title'],d['occurred_on'],d['category'],d['confidence'],d.get('lat'),d.get('lng'),d.get('source_url')))
@app.get('/api/sources/{id}')
def sources(id:int): return query('SELECT a.id,a.title,a.source,a.link_url FROM public.atlas_sources s JOIN public.articles a ON a.id=s.article_id WHERE s.dossier_id=%s',(id,))
@app.post('/api/review')
def review(d:dict):
    with get_connection() as conn,conn.cursor() as cur:
        if d['decision']=='approved': cur.execute('INSERT INTO public.atlas_sources VALUES(%s,%s) ON CONFLICT DO NOTHING',(d['dossier_id'],d['article_id']))
        cur.execute('INSERT INTO public.atlas_reviews VALUES(%s,%s) ON CONFLICT(article_id) DO UPDATE SET decision=excluded.decision',(d['article_id'],d['decision']))
    return {'ok':True}
@app.get('/api/suggestions')
def suggestions(): return query("SELECT id,title,source,summary,country_code,importance_score FROM public.articles WHERE processing_status='completed' AND intelligence_metadata IS NOT NULL AND NOT EXISTS(SELECT 1 FROM public.atlas_reviews r WHERE r.article_id=articles.id) ORDER BY importance_score DESC NULLS LAST, \"timestamp\" DESC LIMIT 30")
app.mount('/static',StaticFiles(directory=ROOT/'atlas_web/static'),name='static')
@app.get('/')
def index(): return FileResponse(ROOT/'atlas_web/static/index.html')
