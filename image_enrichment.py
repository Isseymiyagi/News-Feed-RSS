"""Bounded, opt-in image backfill. Public HTTPS only; no redirects to private hosts."""
from collections import Counter
from image_policy import placeholder, publisher_match
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import os, uuid, argparse, hashlib, io, ipaddress, json, socket, time, re
from pathlib import Path
from urllib.parse import urljoin, urlsplit, urlencode
from html.parser import HTMLParser
import requests
from PIL import Image
from dotenv import load_dotenv
from news_vault_supabase_db import get_connection
from psycopg.rows import dict_row
from image_db_retry import db, DatabaseUnavailable
legacy_path=Path(__file__).parent/'atlas_web/legacy_images.json'
LEGACY=json.loads(legacy_path.read_text()) if legacy_path.exists() else []
class Meta(HTMLParser):
    def __init__(self): super().__init__(); self.images=[]
    def handle_starttag(self,tag,attrs):
        a=dict(attrs)
        if tag=='meta' and (a.get('property') or a.get('name')) in ('og:image','og:image:url','twitter:image','twitter:image:src') and a.get('content'): self.images.append(a['content'])
COOLDOWN={}
CACHE={}
LAST={}
INTERVAL=2.0
class Deferred(Exception): pass

def fetch(url,limit=5_000_000):
    for _ in range(5):
        p=urlsplit(url)
        if p.scheme!='https' or not p.hostname or p.username or p.password or p.port not in (None,443): raise ValueError('Unsafe URL')
        if any(not ipaddress.ip_address(x[4][0]).is_global for x in socket.getaddrinfo(p.hostname,443)): raise ValueError('Nonpublic address')
        host=p.hostname.lower()
        provider='commons' if host.endswith('.wikimedia.org') else 'openverse' if host=='api.openverse.org' else host
        if COOLDOWN.get(provider,0)>time.monotonic(): raise Deferred(provider+' cooldown')
        if provider in ('commons','openverse'):
            time.sleep(max(0,INTERVAL-(time.monotonic()-LAST.get(provider,0))))
            LAST[provider]=time.monotonic()
        with requests.get(url,timeout=(5,12),stream=True,allow_redirects=False,headers={'User-Agent':'ATLAS personal research image resolver/1.0 (manual local use)'}) as r:
            if r.is_redirect: url=urljoin(url,r.headers['Location']); continue
            if r.status_code in (429,503):
                delay=120
                try: delay=max(delay,float(r.headers.get('Retry-After','120')))
                except ValueError:
                    try: delay=max(delay,(parsedate_to_datetime(r.headers['Retry-After'])-datetime.now(timezone.utc)).total_seconds())
                    except (ValueError,KeyError,TypeError): pass
                COOLDOWN[provider]=time.monotonic()+delay
                raise Deferred(f'{provider} HTTP {r.status_code}; cooldown {delay:.0f}s')
            r.raise_for_status(); data=bytearray()
            for chunk in r.iter_content(65536):
                data.extend(chunk)
                if len(data)>limit: raise ValueError('Response too large')
            return bytes(data),url
    raise ValueError('Too many redirects')
def validate(url):
    if not url or any(url.startswith(x) for x in LEGACY) or re.search(r'logo|favicon|placeholder|default[-_]image',url,re.I): raise ValueError('Generic image')
    data,final=fetch(url)
    with Image.open(io.BytesIO(data)) as im:
        if im.width<320 or im.height<180 or im.width/im.height>4: raise ValueError('Unsuitable dimensions')
        im.verify()
    return final,hashlib.sha256(data).hexdigest()
from image_ranker import fit, score
from psycopg.types.json import Jsonb

class Vision:
    def __init__(self):
        import torch
        from transformers import CLIPModel, CLIPProcessor
        self.torch=torch
        self.model=CLIPModel.from_pretrained('openai/clip-vit-base-patch32').eval()
        self.processor=CLIPProcessor.from_pretrained('openai/clip-vit-base-patch32',use_fast=False)
    def similarity(self,im,text):
        with self.torch.inference_mode():
            inputs=self.processor(text=[text],images=im,return_tensors='pt',padding=True,truncation=True)
            out=self.model(**inputs)
            return float(self.torch.nn.functional.cosine_similarity(out.image_embeds,out.text_embeds).item())

def terms(a):
    title=re.sub(r'\s+[-–—]\s+(Reuters|AP|BBC|Al Jazeera)$','',a.get('title') or '',flags=re.I)
    meta=a.get('intelligence_metadata') or {}
    entities=[x.strip() for x in meta.get('entities',[]) if isinstance(x,str) and 3<=len(x.strip())<=100]
    context=title+' '+(a.get('summary') or '')[:700]
    concepts=[(r'\b(clinic|healthcare|hospital|health care)\b','healthcare clinic'),(r'\b(battery|batteries|energy storage)\b','battery manufacturing'),(r'\b(semiconductor|chip fabrication|microchip)\b','semiconductor fabrication'),(r'\b(PMI|manufacturing|factory)\b','industrial manufacturing'),(r'\b(tanker|oil sanctions|oil shipment)\b','oil tanker terminal'),(r'\b(court|appellate|judge|judicial)\b','courthouse'),(r'\b(university|campus|students)\b','university campus'),(r'\b(drought|crop failure)\b','dry agricultural farmland')]
    concept=next((v for pattern,v in concepts if re.search(pattern,title,re.I)),None)
    if not concept: concept=next((v for pattern,v in concepts if re.search(pattern,context,re.I)),None)
    queries=[]
    if concept and entities: queries.append(entities[0]+' '+concept)
    if concept: queries.append(concept)
    if entities: queries.append(entities[0])
    if not queries: queries.append(title)
    return list(dict.fromkeys(q for q in queries if q.strip()))[:3]

def cached_json(url):
    if url not in CACHE:
        data,_=fetch(url,2_000_000)
        if len(CACHE)>=512: CACHE.pop(next(iter(CACHE)))
        CACHE[url]=json.loads(data)
    return CACHE[url]

def resolve(a,seen,commons,vision,w,rejected,openverse=False,diag=None,services=None,google=False,visual=False,extra_search=False):
    d=diag if diag is not None else Counter()
    candidates=[]
    def failure(provider,e):
        d[provider+'_deferred' if isinstance(e,Deferred) else provider+'_error']+=1
        print(provider+':',str(e)[:200],flush=True)
    try:
        data,base=fetch(a['link_url'],2_000_000); parser=Meta();parser.feed(data.decode('utf-8','replace'));candidates.extend((urljoin(base,x),'publisher','original' if publisher_match(a['source'],base) and publisher_match(a['source'],a['link_url']) else 'contextual',a['source'],'Rights not verified','') for x in parser.images[:4])
    except Exception as e: failure('publisher',e)
    visited=set()
    def evaluate(candidates):
        ranked=[]
        for u,source,kind,credit,license,caption in candidates:
            try:
                if not u or u in visited or u in rejected or placeholder(u) or any(u.startswith(x) for x in LEGACY) or re.search(r'logo|favicon|placeholder|default[-_]image',u,re.I): d['missing_generic_or_repeat']+=1; continue
                visited.add(u);data,final=fetch(u);h=hashlib.sha256(data).hexdigest()
                if h in seen or h in rejected or final in rejected: d['duplicate_or_rejected']+=1; continue
                with Image.open(io.BytesIO(data)) as im:
                    if im.width<320 or im.height<180 or not .6<=im.width/im.height<=3: d['dimensions_rejected']+=1; continue
                    im=im.convert('RGB'); sim=vision.similarity(im,a['title'] or '')
                    summary=vision.similarity(im,(a['summary'] or a['title'] or '')[:350])
                print(f'  {source}: headline={sim:.3f} summary={summary:.3f}',flush=True)
                d['scored']+=1
                if sim<.20 or summary<.15: d['semantic_rejected']+=1; continue
                d['eligible']+=1
                x=[sim,summary,1.0 if kind=='original' else 0.0,1.0]
                ranked.append((score(x,w),final,source,kind,credit,license,h,x))
            except Exception as e: failure('candidate',e)
        return ranked
    ranked=evaluate(candidates)
    queries=terms(a)
    if not ranked and google and services:
        try:
            data,mode=services.google((a['title'] or '')[:300]);d['google_'+mode]+=1
            ranked=evaluate(google_candidates(data,d))
        except DatabaseUnavailable: raise
        except Exception as e: failure('google',e)
    if not ranked and visual and services:
        try:
            q,mode=services.profile(a);d['visual_'+mode]+=1
            if q:queries=q
        except DatabaseUnavailable: raise
        except Exception as e: failure('visual',e)
    if not ranked and google and extra_search and services and queries:
        try:
            data,mode=services.google(queries[0]);d['google_'+mode]+=1
            ranked=evaluate(google_candidates(data,d))
        except DatabaseUnavailable: raise
        except Exception as e: failure('google',e)
    if not ranked:
        candidates=[]
        for term in queries:
            print('search:',term,flush=True)
            if commons and not d['commons_deferred']:
                try:
                    q={'action':'query','generator':'search','gsrsearch':term+' filetype:bitmap','gsrnamespace':6,'gsrlimit':6,'prop':'imageinfo','iiprop':'url|extmetadata','iiurlwidth':800,'format':'json'}
                    for p in cached_json('https://commons.wikimedia.org/w/api.php?'+urlencode(q)).get('query',{}).get('pages',{}).values():
                        d['commons_retrieved']+=1
                        i=p['imageinfo'][0];m=i['extmetadata'];license=m.get('LicenseShortName',{}).get('value','');artist=re.sub('<[^>]+>','',m.get('Artist',{}).get('value',''))
                        if license in ('Public domain','CC0','CC BY 4.0','CC BY-SA 4.0','CC BY 3.0','CC BY-SA 3.0') and artist: candidates.append((i.get('thumburl',i['url']),'commons','contextual',artist+' · '+i.get('descriptionurl',''),license,p.get('title','')))
                        else: d['license_rejected']+=1
                except Exception as e: failure('commons',e)
            if openverse and not d['openverse_deferred']:
                try:
                    q={'q':term,'page_size':6,'license':'cc0,pdm,by,by-sa'}
                    for i in cached_json('https://api.openverse.org/v1/images/?'+urlencode(q)).get('results',[]):
                        d['openverse_retrieved']+=1
                        lic=i.get('license'); creator=i.get('creator'); link=i.get('foreign_landing_url'); license_url=i.get('license_url')
                        if lic not in ('cc0','pdm','by','by-sa') or not all((creator,link,license_url,i.get('url'))): d['license_rejected']+=1;continue
                        candidates.append((i['url'],'openverse','contextual',creator+' · '+link+' · '+license_url,lic+' '+str(i.get('license_version') or ''),i.get('title','')))
                except Exception as e: failure('openverse',e)
        ranked=evaluate(candidates)
    if not ranked: return (None,None,None,None,None,None,'unresolved',None,None)
    rank,u,source,kind,credit,license,h,x=max(ranked,key=lambda r:r[0])
    # All new candidates require review until calibrated on real feedback.
    status='auto_accepted' if os.getenv('ATLAS_AUTO_PUBLISHER','0')=='1' and source=='publisher' and kind=='original' and x[0]>=.25 and x[1]>=.20 else 'pending_review'
    return (u,source,kind,credit,license,h,status,Jsonb(x),rank)

def google_candidates(data,d):
    out=[]
    for i in data.get('images',[])[:10]:
        u=i.get('imageUrl');link=i.get('link');title=i.get('title','')
        if u and link:
            d['google_retrieved']+=1
            out.append((u,'google','contextual',str(link)+' · '+str(title),'Rights unverified; review required',title))
    return out

def needs_image(url):
    return placeholder(url) or any(url.startswith(x) for x in LEGACY)

def check_lock(conn):
    try:
        conn.execute('SELECT 1'); conn.commit()
    except Exception as exc:
        raise DatabaseUnavailable('Worker lock connection lost; restart safely') from exc

def persist(a,result,lock):
    def write(conn):
        check_lock(lock)
        cur=conn.execute('UPDATE articles SET resolved_image_url=%s,image_source=%s,image_type=%s,image_attribution=%s,image_license=%s,image_hash=%s,image_status=%s,image_features=%s,image_rank_score=%s,image_checked_at=now() WHERE id=%s AND image_status IS NOT DISTINCT FROM %s AND resolved_image_url IS NOT DISTINCT FROM %s AND image_url IS NOT DISTINCT FROM %s',(*result,a['id'],a['image_status'],a['resolved_image_url'],a['image_url']))
        if cur.rowcount: return 'saved'
        row=conn.execute('SELECT image_status,resolved_image_url,image_hash FROM articles WHERE id=%s',(a['id'],)).fetchone()
        return 'already_saved' if row and tuple(row)==(result[6],result[0],result[5]) else 'skipped_concurrent_change'
    return db(write)

def main():
    p=argparse.ArgumentParser();p.add_argument('--limit',type=int,default=25);p.add_argument('--commons',action='store_true');p.add_argument('--openverse',action='store_true');p.add_argument('--dry-run',action='store_true');p.add_argument('--report',default='image-enrichment-report.jsonl');p.add_argument('--retry',action='store_true');p.add_argument('--recheck',action='store_true');p.add_argument('--google',action='store_true');p.add_argument('--visual',action='store_true');p.add_argument('--extra-search',action='store_true');p.add_argument('--broken-id',type=int,action='append',default=[]);p.add_argument('--cache',default='atlas-image-cache.sqlite3');args=p.parse_args();load_dotenv('.env.atlas')
    from fallback_services import Services
    services=Services(args.cache);run_id=str(uuid.uuid4())
    if args.google and not os.getenv('SERPER_API_KEY'):p.error('SERPER_API_KEY missing')
    if args.visual and not os.getenv('GROQ_API_KEY'):p.error('GROQ_API_KEY missing')
    vision=None
    print("Connecting to Supabase...", flush=True)
    with get_connection() as c:
        if not c.execute('SELECT pg_try_advisory_lock(68423018)').fetchone()[0]:
            print('Another image worker is active');return
        c.commit()
        services.guard=lambda: check_lock(c)
        def select_rows(conn):
            with conn.cursor(row_factory=dict_row) as cur:
                cur.execute("""SELECT id,title,summary,source,image_url,link_url,intelligence_metadata,image_status,resolved_image_url, (published_at >= now()-interval '24 hours' OR (published_at IS NULL AND timestamp >= to_char(now() AT TIME ZONE 'UTC'-interval '24 hours', 'YYYY-MM-DD"T"HH24:MI:SS'))) IS TRUE AS recent FROM articles WHERE processing_status='completed' AND (image_status IS NULL OR (%s AND image_status='unresolved') OR (%s AND image_status='resolved')) ORDER BY recent DESC, importance_score DESC NULLS LAST, published_at DESC NULLS LAST, id DESC""",(args.retry,args.recheck));return cur.fetchall()
        print("Retrieving article inventory...", flush=True)
        rows = db(select_rows)
        print(f"Retrieved {len(rows)} articles", flush=True)
        print("Checking article eligibility...", flush=True)

        eligible = []
        limit = max(1, min(args.limit, 250))

        for a in rows:
            if not (
                needs_image(a['image_url'])
                or a['id'] in args.broken_id
            ):
                continue

            if not services.due(a['id']):
                continue

            eligible.append(a)

            if len(eligible) >= limit:
                break

        rows = eligible
        print(f"Eligible articles: {len(rows)}; original thumbnails bypassed")
        if rows: vision=Vision()
        for a in rows:
            services.historical=not a['recent']
            check_lock(c)
            def read_context(conn):
                examples=conn.execute('SELECT features,reward FROM atlas_image_feedback WHERE features IS NOT NULL').fetchall()
                rejected={v for row in conn.execute('SELECT image_hash,image_url FROM atlas_image_feedback WHERE article_id=%s AND reward=0',(a['id'],)) for v in row}
                seen={r[0] for r in conn.execute('SELECT image_hash FROM articles WHERE id<>%s AND image_hash IS NOT NULL',(a['id'],))}
                return fit(examples),rejected,seen
            w,rejected,seen=db(read_context)
            d=Counter()
            print(f"\n[{a['id']}] {a['title']}",flush=True)
            result=resolve(a,seen,args.commons,vision,w,rejected,args.openverse,d,services,args.google,args.visual,args.extra_search)
            print(dict(d),flush=True)
            outcome='dry_run'
            try:
                if not args.dry_run:
                    check_lock(c)
                    if result[6]=='unresolved': services.defer(a['id'])
                    if result[6]=='unresolved' and any(k.endswith(('_deferred','_error')) for k in d):
                        outcome='deferred'
                    else:
                        outcome=persist(a,result,c)
            except Exception:
                outcome='write_unconfirmed'
                raise
            finally:
                with open(args.report,'a',encoding='utf-8') as f:
                    f.write(json.dumps({'run_id':run_id,'dry_run':args.dry_run,'id':a['id'],'title':a['title'],'counts':dict(d),'status':result[6],'candidate_url':result[0],'rank':result[8],'persistence':outcome})+'\n')
            print(a['id'],result[6],outcome,flush=True)
if __name__=='__main__':main()
