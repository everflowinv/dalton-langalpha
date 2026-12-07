"""Bounded, resumable image ingestion. Uses original authenticated sources only."""
import base64
import http.client
from datetime import datetime
from html.parser import HTMLParser
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import socket
import sqlite3
import ssl
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from zoneinfo import ZoneInfo

from research_images import MAX_BYTES,atomic_json,sha,now

WECHAT_MP_DAILY_IMAGE_DISCOVERY_CAP=10
_SHANGHAI_TZ=ZoneInfo('Asia/Shanghai')
_FEISHU_PROXY_SAFE_CODES=frozenset({
    'attachment_download_url_missing',
    'attachment_download_failed',
    'feishu_upstream_error',
    'missing_attachment_ids',
    'invalid_params',
    'token_refresh_failed',
    'invalid_session_secret',
    'readonly_proxy_forbidden',
    'mailbox_override_forbidden',
    'mailbox_not_allowed',
    'rate_limited',
})
_FEISHU_PERMANENT_MISSING_CODES=frozenset({'attachment_download_url_missing','missing_attachment_ids'})
_FEISHU_404_MISSING_CODES=frozenset({'attachment_download_url_missing','attachment_download_failed','feishu_upstream_error'})


_MCP_TRANSPORT_ERRORS=(http.client.HTTPException,urllib.error.URLError,TimeoutError,OSError)
_MCP_HTTP_AUTH_RE=re.compile(
    r'(?:(?:http|status(?:[_\s-]?code)?|e_upstream_http)[_\s:=/-]*(?:401|403)\b|\b(?:401|403)\s+(?:unauthorized|forbidden)\b)',
    re.IGNORECASE,
)
_IMAGE_HTTP_RE=re.compile(r'^image_http_(\d{3})$')
_PERMANENT_VALUE_ERRORS={
    'not_an_image_response':'not_an_image_response',
    'unsupported_image_url':'unsupported_image_url',
    'unsupported_data_image':'unsupported_data_image',
    'non_public_image_host':'non_public_image_host',
    'image_too_large':'image_too_large',
    'too_many_image_redirects':'too_many_image_redirects',
    'missing_feishu_attachment_locator':'missing_feishu_attachment_locator',
    '图片格式不支持':'unsupported_image_format',
    '图片为空或超过 20MB':'image_empty_or_too_large',
    '图片像素过大':'image_too_large',
}


class FeishuAttachmentProxyError(RuntimeError):
    """Sanitized error from local Feishu mail UDS proxy preserving status and error category."""
    def __init__(self,code,status=None,feishu_code=None):
        self.code=code
        self.status=status
        self.feishu_code=feishu_code
        super().__init__(self.safe_label())

    def safe_label(self):
        prefix=self.code if self.code.startswith('feishu_') else f'feishu_{self.code}'
        if self.status is not None:
            return f'{prefix}_{self.status}'
        return prefix


def _classify_permanent_item_error(exc):
    """Return a short, credential-free skip reason for permanent image failures, or None if retryable."""
    if isinstance(exc,(http.client.HTTPException,ConnectionError,TimeoutError)):
        return None
    if isinstance(exc,FeishuAttachmentProxyError):
        if exc.code in _FEISHU_PERMANENT_MISSING_CODES:
            return exc.safe_label()
        if exc.status in (404,410) and exc.code in _FEISHU_404_MISSING_CODES:
            return exc.safe_label()
        return None
    cls_name=type(exc).__name__
    if cls_name=='UnidentifiedImageError':
        return 'unsupported_or_invalid_image'
    if cls_name=='DecompressionBombError':
        return 'image_too_large'
    if isinstance(exc,urllib.error.HTTPError):
        if 400<=exc.code<500 and exc.code not in (408,429):
            return f'image_http_{exc.code}'
        return None
    if isinstance(exc,ValueError):
        msg=str(exc).strip()
        m=_IMAGE_HTTP_RE.fullmatch(msg)
        if m:
            code=int(m.group(1))
            if 400<=code<500 and code not in (408,429):
                return f'image_http_{code}'
            return None
        if msg in _PERMANENT_VALUE_ERRORS:
            return _PERMANENT_VALUE_ERRORS[msg]
        if cls_name=='Error' and type(exc).__module__=='binascii':
            return 'invalid_image_data'
    return None


def _safe_item_error(exc):
    """Return a short, credential-free error code for retryable image failures."""
    if isinstance(exc,FeishuAttachmentProxyError):
        return exc.safe_label()
    if isinstance(exc,urllib.error.HTTPError):
        return f'image_http_{exc.code}'
    if isinstance(exc,ValueError):
        msg=str(exc).strip()
        if _IMAGE_HTTP_RE.fullmatch(msg):
            return msg
    return type(exc).__name__


def _shanghai_today(override=None):
    if override:
        return str(override).strip()
    return datetime.now(_SHANGHAI_TZ).strftime('%Y-%m-%d')


def _wechat_mp_daily_usage_read(root,usage_date):
    db_path=Path(root)/'state'/'wechat-mp'/'index.sqlite'
    if not db_path.is_file():
        return 0
    try:
        conn=sqlite3.connect(db_path.resolve().as_uri()+'?mode=ro',uri=True,timeout=20)
        try:
            row=conn.execute(
                "SELECT reads FROM daily_usage WHERE usage_date = ? AND scope = 'image_discover'",
                (usage_date,),
            ).fetchone()
            return max(0,int(row[0])) if row and row[0] is not None else 0
        finally:
            conn.close()
    except sqlite3.Error:
        return 0


def _wechat_mp_try_consume_discovery(root,usage_date,cap=WECHAT_MP_DAILY_IMAGE_DISCOVERY_CAP):
    """Atomically check daily image_discover cap and increment by 1 before issuing a detail read."""
    limit=max(0,int(cap))
    if limit<=0:
        return False
    db_dir=Path(root)/'state'/'wechat-mp'
    db_dir.mkdir(parents=True,exist_ok=True,mode=0o700)
    os.chmod(db_dir,0o700)
    db_path=db_dir/'index.sqlite'
    ts=now()
    conn=sqlite3.connect(db_path,timeout=30,isolation_level=None)
    try:
        os.chmod(db_path,0o600)
        conn.execute('PRAGMA journal_mode=WAL')
        conn.execute('''
            CREATE TABLE IF NOT EXISTS daily_usage (
              usage_date TEXT NOT NULL,
              scope TEXT NOT NULL,
              reads INTEGER NOT NULL DEFAULT 0,
              updated_at TEXT NOT NULL,
              PRIMARY KEY (usage_date, scope)
            )
        ''')
        conn.execute('BEGIN IMMEDIATE')
        try:
            row=conn.execute(
                "SELECT reads FROM daily_usage WHERE usage_date = ? AND scope = 'image_discover'",
                (usage_date,),
            ).fetchone()
            used=max(0,int(row[0])) if row and row[0] is not None else 0
            if used>=limit:
                conn.execute('ROLLBACK')
                return False
            for scope in ('__total__','image_discover'):
                conn.execute(
                    '''
                    INSERT INTO daily_usage(usage_date, scope, reads, updated_at)
                    VALUES(?, ?, 1, ?)
                    ON CONFLICT(usage_date, scope) DO UPDATE SET
                      reads = reads + 1,
                      updated_at = excluded.updated_at
                    ''',
                    (usage_date,scope,ts),
                )
            conn.execute('COMMIT')
            return True
        except BaseException:
            if conn.in_transaction:
                conn.execute('ROLLBACK')
            raise
    finally:
        conn.close()


class MCPUpstreamError(RuntimeError):
    """Raised when local AlphaEngine MCP returns HTTP 401/403, auth failure, or transport error."""
    def __init__(self,code):
        super().__init__(code)
        self.code=code


def _classify_mcp_tool_error(text):
    raw=str(text or '').strip()
    low=raw.lower()
    if 'E_MODULE_PAGE_REQUIRED' in raw or 'no_module_page' in low:
        return 'E_MODULE_PAGE_REQUIRED'
    if (
        'E_AUTH_REQUIRED' in raw
        or raw in ('401','403')
        or bool(_MCP_HTTP_AUTH_RE.search(raw))
        or any(k in low for k in ('token_expired','login_required','not_logged_in','unauthorized','cookie expired'))
        or any(k in raw for k in ('登录失效','请先登录','未登录','会话已过期','cookie已过期'))
    ):
        return 'E_AUTH_REQUIRED'
    if 'E_MCP_UNREACHABLE' in raw:
        return 'E_MCP_UNREACHABLE'
    return None


class Images(HTMLParser):
    def __init__(self):super().__init__();self.items=[]
    def handle_starttag(self,tag,attrs):
        if tag.lower()=='img':
            a=dict(attrs);src=a.get('src') or a.get('data-src')
            if src:self.items.append({'src':src,'name':a.get('alt',''),'width':a.get('width'),'height':a.get('height')})


def decoration(item):
    for k in ('width','height'):
        v=str(item.get(k) or '')
        if v.isdigit() and int(v)<=32:return True
    label=(item.get('name','')+' '+urllib.parse.urlsplit(item.get('src','')).path).lower()
    return bool(re.search(r'(?:^|[\W_])(logo|signature|spacer|tracking|pixel|beacon|unsubscribe)(?:[\W_]|$)',label))


def gmail_items(message):
    parts=[];html=[]
    def walk(node):
        body=node.get('body',{});mime=node.get('mimeType','')
        if mime.startswith('image/'):
            headers={h['name'].lower():h['value'] for h in node.get('headers',[])}
            parts.append({'kind':'gmail','name':node.get('filename',''),'mime':mime,'body':body,
                'cid':headers.get('content-id','').strip('<>'),'src':'cid:'+headers.get('content-id','').strip('<>')})
        elif mime=='text/html' and body.get('data'):
            html.append(base64.urlsafe_b64decode(body['data']).decode(errors='replace'))
        for child in node.get('parts',[]):walk(child)
    walk(message.get('payload',{}));parser=Images();parser.feed('\n'.join(html))
    bycid={i['src'][4:]:i for i in parser.items if i['src'].startswith('cid:')}
    for part in parts:
        tag=bycid.get(part['cid'],{})
        part.update({k:tag[k] for k in ('width','height') if k in tag})
        if tag.get('name'):part['name']+=' '+tag['name']
        part['locator']='mime:'+str(part['cid'] or part['body'].get('attachmentId') or sha(part['body'].get('data','').encode()))
    parts += [{'kind':'url',**i,'locator':'url:'+sha(i['src'].encode())} for i in parser.items if not i['src'].startswith('cid:')]
    return parts


def gws(*args):
    p=subprocess.run(['gws',*args],capture_output=True,text=True,timeout=35)
    if p.returncode:raise RuntimeError('gmail_read_failed')
    return json.loads(p.stdout)


def public_address(host,port):
    addresses=socket.getaddrinfo(host,port,type=socket.SOCK_STREAM)
    if not addresses or any(not ipaddress.ip_address(x[4][0]).is_global for x in addresses):
        raise ValueError('non_public_image_host')
    return addresses[0][4][0]


class PinnedHTTPS(http.client.HTTPSConnection):
    def connect(self):
        ip=public_address(self.host,self.port)
        sock=socket.create_connection((ip,self.port),timeout=self.timeout)
        self.sock=self._context.wrap_socket(sock,server_hostname=self.host)


def download_image(url):
    if url.startswith('data:image/'):
        head,data=url.split(',',1)
        if ';base64' not in head:raise ValueError('unsupported_data_image')
        value=base64.b64decode(data,validate=True)
        if len(value)>MAX_BYTES:raise ValueError('image_too_large')
        return value
    for _ in range(4):
        u=urllib.parse.urlsplit(url)
        if u.scheme!='https' or not u.hostname or u.username or u.password or u.port not in (None,443):
            raise ValueError('unsupported_image_url')
        c=PinnedHTTPS(u.hostname,timeout=20,context=ssl.create_default_context())
        try:
            # Some original-source object stores send valid images as octet-stream.
            # Accept their actual media response; ImageStore validates decoded bytes.
            c.request('GET',urllib.parse.urlunsplit(('', '',u.path or '/',u.query,'')),headers={'User-Agent':'ResearchImageArchive/1.0','Accept':'*/*'})
            r=c.getresponse()
            if r.status in (301,302,303,307,308):
                url=urllib.parse.urljoin(url,r.getheader('Location',''));continue
            if r.status!=200:raise ValueError('image_http_'+str(r.status))
            mime=r.getheader('Content-Type','').lower().split(';')[0].strip()
            raw_cl=(r.getheader('Content-Length') or '').strip()
            expected_len=int(raw_cl) if raw_cl.isdigit() else None
            if expected_len is not None and expected_len>MAX_BYTES:raise ValueError('image_too_large')
            buf=bytearray()
            while len(buf)<=MAX_BYTES:
                chunk=r.read(min(65536,MAX_BYTES+1-len(buf)))
                if not chunk:break
                buf.extend(chunk)
            if len(buf)>MAX_BYTES:raise ValueError('image_too_large')
            data=bytes(buf)
            if expected_len is not None and len(data)<expected_len:
                raise http.client.IncompleteRead(data,expected_len-len(data))
            remaining_len=getattr(r,'length',None)
            if isinstance(remaining_len,int) and remaining_len>0:
                raise http.client.IncompleteRead(data,remaining_len)
            if expected_len is None and not data and not getattr(r,'chunked',False):
                raise http.client.IncompleteRead(b'')
            if not mime.startswith('image/') and mime!='application/octet-stream':raise ValueError('not_an_image_response')
            return data
        finally:c.close()
    raise ValueError('too_many_image_redirects')


def mcp(name,args):
    req=urllib.request.Request('http://127.0.0.1:8950/mcp',data=json.dumps({'jsonrpc':'2.0','id':1,'method':'tools/call','params':{'name':name,'arguments':args}}).encode(),headers={'Content-Type':'application/json'})
    try:
        with urllib.request.urlopen(req,timeout=35) as res:d=json.load(res)
    except urllib.error.HTTPError as exc:
        if exc.code in (401,403):raise MCPUpstreamError('E_AUTH_REQUIRED') from exc
        raise MCPUpstreamError('E_MCP_UNREACHABLE') from exc
    except _MCP_TRANSPORT_ERRORS as exc:
        raise MCPUpstreamError('E_MCP_UNREACHABLE') from exc
    r=d.get('result',{})
    if r.get('isError') or 'error' in d:
        content=r.get('content') or []
        text=content[0].get('text','') if content and isinstance(content[0],dict) else ''
        code=_classify_mcp_tool_error(text)
        if code:raise MCPUpstreamError(code)
        raise RuntimeError('alphaengine_source_unavailable')
    return r.get('structuredContent') or json.loads(r['content'][0]['text'])


def file_items(path,store,job):
    path=Path(path);items=[]
    if not path.is_file() or path.stat().st_size>100*1024*1024:raise ValueError('invalid_source_file')
    ext=path.suffix.lower()
    with path.open('rb') as f:head=f.read(20)
    folder=store.home/'extracted'/job['key'];folder.mkdir(parents=True,exist_ok=True,mode=0o700)
    def save(data,locator,name=''):
        if len(data)>MAX_BYTES:raise ValueError('embedded_image_too_large')
        file=folder/(sha(data)+'.bin')
        if not file.exists():
            with file.open('xb') as f:
                os.chmod(file,0o600);f.write(data)
        items.append({'kind':'file','path':str(file),'locator':locator,'name':name})
    if ext in ('.jpg','.jpeg','.png','.webp','.gif'):
        return [{'kind':'file','path':str(path),'locator':'original','name':path.name}]
    if ext=='.pdf' or head.startswith(b'%PDF'):
        import fitz
        with fitz.open(path) as pdf:
            # Extraction is resumable by page; page assets are content-addressed.
            begin=job.get('page_cursor',0);end=min(len(pdf),begin+20)
            for n in range(begin,end):
                page=pdf[n];images=page.get_images(full=True)
                for info in images:
                    if info[2]>=100 and info[3]>=100:
                        save(pdf.extract_image(info[0])['image'],f'page:{n+1}:xref:{info[0]}',f'第 {n+1} 页图片')
                if len(page.get_drawings())>=5:
                    save(page.get_pixmap(matrix=fitz.Matrix(1.6,1.6),alpha=False).tobytes('png'),f'page:{n+1}:render',f'第 {n+1} 页（含矢量图）')
            job['next_page_cursor']=end if end<len(pdf) else None
        return items
    if ext=='.docx':
        with zipfile.ZipFile(path) as z:
            for f in z.infolist():
                if f.filename.startswith('word/media/') and f.filename.lower().endswith(('.png','.jpg','.jpeg','.gif','.webp')):
                    if f.file_size>MAX_BYTES:raise ValueError('embedded_image_too_large')
                    save(z.read(f),f.filename,Path(f.filename).name)
        return items
    if ext=='.eml':
        from email import policy
        from email.parser import BytesParser
        from funda_ai import mime_payload
        payload={'payload':mime_payload(BytesParser(policy=policy.default).parsebytes(path.read_bytes()))}
        return gmail_items(payload)
    if ext in ('.html','.htm') or b'<html' in head.lower() or b'<!doctype' in head.lower():
        parser=Images();parser.feed(path.read_text(errors='replace'))
        return [{'kind':'url',**i,'locator':'html:'+sha(i['src'].encode())} for i in parser.items]
    return []


class ChannelPausedError(RuntimeError):
    """Raised when an item's upstream channel (e.g. Feishu proxy) is paused during rollback."""


def feishu_items(payload):
    """Extract inline MIME images, HTML HTTPS images, and external Feishu image attachments."""
    mime_root = payload.get('mime_payload') if isinstance(payload, dict) else {}
    mailbox_key = str(payload.get('mailbox_key') or '').strip() if isinstance(payload, dict) else ''
    feishu_message_id = str(payload.get('feishu_message_id') or '').strip() if isinstance(payload, dict) else ''
    raw_items = gmail_items(mime_root) if isinstance(mime_root, dict) and mime_root else []
    parts = []
    seen_locators = set()
    for item in raw_items:
        loc = item.get('locator')
        if item.get('kind') == 'gmail':
            body = item.get('body') or {}
            if body.get('data'):
                converted = {
                    **item,
                    'kind': 'feishu',
                    'inline_data': body['data'],
                    'mailbox_key': mailbox_key,
                    'feishu_message_id': feishu_message_id,
                }
                parts.append(converted)
                if loc:
                    seen_locators.add(loc)
            elif body.get('attachmentId') and mailbox_key and feishu_message_id:
                att_id = str(body['attachmentId'])
                att_loc = f'feishu_att:{att_id}'
                parts.append({
                    **item,
                    'kind': 'feishu',
                    'mailbox_key': mailbox_key,
                    'feishu_message_id': feishu_message_id,
                    'attachment_id': att_id,
                    'locator': att_loc,
                })
                seen_locators.add(att_loc)
        else:
            parts.append(item)
            if loc:
                seen_locators.add(loc)

    # Also include external Feishu image attachments reported in message metadata
    # that were not already embedded inline in the raw .eml MIME tree.
    ext_atts = payload.get('attachments') if isinstance(payload, dict) else None
    if isinstance(ext_atts, list) and mailbox_key and feishu_message_id:
        for att in ext_atts:
            if not isinstance(att, dict):
                continue
            att_id = str(att.get('id') or att.get('attachment_id') or '').strip()
            if not att_id:
                continue
            fname = str(att.get('filename') or '')
            mime_type = str(att.get('mime_type') or '').lower()
            is_img = mime_type.startswith('image/') or fname.lower().endswith(
                ('.png', '.jpg', '.jpeg', '.webp', '.gif')
            )
            if not is_img:
                continue
            cid = str(att.get('cid') or '').strip('<>')
            if cid and f'mime:{cid}' in seen_locators:
                continue
            att_loc = f'feishu_att:{att_id}'
            if att_loc in seen_locators:
                continue
            seen_locators.add(att_loc)
            parts.append({
                'kind': 'feishu',
                'name': fname,
                'mime': mime_type or 'image/png',
                'cid': cid,
                'src': f'cid:{cid}' if cid else f'feishu_att:{att_id}',
                'mailbox_key': mailbox_key,
                'feishu_message_id': feishu_message_id,
                'attachment_id': att_id,
                'locator': att_loc,
            })
    return parts


def _call_feishu_attachment_proxy(proxy_ctx, mailbox_key, feishu_message_id, attachment_id):
    sock_path = str(proxy_ctx.get('uds_socket_path') or '').strip()
    secret = str(proxy_ctx.get('session_secret') or '').strip()
    if not sock_path or not secret:
        raise ChannelPausedError('feishu_channel_paused')
    req = {
        'session_secret': secret,
        'action': 'get_attachment_download_url',
        'mailbox': mailbox_key,
        'params': {
            'message_id': feishu_message_id,
            'attachment_ids': [attachment_id],
            'download_bytes': True,
        },
    }
    raw_req = (json.dumps(req, ensure_ascii=False) + '\n').encode('utf-8')
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(35.0)
    try:
        sock.connect(sock_path)
        sock.sendall(raw_req)
        buf = bytearray()
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            buf.extend(chunk)
            if b'\n' in chunk:
                break
    except OSError as exc:
        raise ChannelPausedError('feishu_proxy_unreachable') from exc
    finally:
        sock.close()
    line = bytes(buf).split(b'\n', 1)[0]
    resp = json.loads(line.decode('utf-8'))
    if resp.get('code') == 'integration_epoch_revoked':
        raise ChannelPausedError('integration_epoch_revoked')
    if resp.get('ok') is not True:
        raw_code = str(resp.get('code') or '').strip().lower()
        safe_code = raw_code if raw_code in _FEISHU_PROXY_SAFE_CODES else 'attachment_fetch_failed'
        raw_status = resp.get('status')
        status = int(raw_status) if isinstance(raw_status, int) and not isinstance(raw_status, bool) and 100 <= raw_status <= 599 else None
        raw_fc = resp.get('feishu_code')
        feishu_code = int(raw_fc) if isinstance(raw_fc, int) and not isinstance(raw_fc, bool) else None
        raise FeishuAttachmentProxyError(safe_code, status=status, feishu_code=feishu_code)
    b64 = (resp.get('data') or {}).get('content_b64')
    if not isinstance(b64, str) or not b64:
        raise RuntimeError('feishu_attachment_empty')
    raw = base64.b64decode(b64.encode('ascii'))
    if len(raw) > MAX_BYTES:
        raise ValueError('image_too_large')
    return raw


def discover(job,store):
    if job['kind']=='gmail':return gmail_items(job['payload'])
    if job['kind']=='feishu':return feishu_items(job['payload'])
    if job['kind']=='file':return file_items(job['payload']['path'],store,job)
    if job['kind']=='tmtb':
        node_bin=(
            os.environ.get('DALTON_NODE_BIN','').strip()
            or shutil.which('node')
            or ('/opt/homebrew/bin/node' if os.access('/opt/homebrew/bin/node',os.X_OK) else '')
            or ('/usr/local/bin/node' if os.access('/usr/local/bin/node',os.X_OK) else '')
            or str(Path.home()/'.openclaw/tools/node/bin/node')  # 兼容旧 node 路径
        )
        probe_env={**os.environ,'DALTON_RESEARCH_HOME':str(store.root)}
        probe=subprocess.run([node_bin,str(store.code_root/'scripts/alphaengine-mcp/export-image-source.mjs'),job['doc_key'].split(':',1)[-1]],capture_output=True,text=True,timeout=40,env=probe_env)
        details=json.loads(probe.stdout)
        if not details.get('ok'):raise RuntimeError('alphaengine_source_unavailable')
        if details.get('local_path'):
            original=Path(details['local_path']).resolve()
            if not original.is_relative_to((store.home/'upstream').resolve()):raise ValueError('unexpected_source_path')
            job['original_path']=str(original.relative_to(store.root))
            return file_items(original,store,job)
        if not details.get('attachment_available'):return []
        result=mcp('download_document',{'doc_id':job['doc_key'].split(':',1)[-1]})
        path=Path(result['local_path']).resolve()
        raw_dl_dir=os.environ.get('DALTON_ALPHAENGINE_DOWNLOAD_DIR','').strip()
        default_dl_dir=(Path.home()/'.openclaw/workspace/temp/alphaengine-mcp-downloads').resolve()  # 兼容旧服务默认下载目录
        allowed_dl_dirs=[
            Path(raw_dl_dir).expanduser().resolve() if raw_dl_dir else default_dl_dir,
            (store.root/'temp/alphaengine-mcp-downloads').resolve(),
            (store.code_root/'temp/alphaengine-mcp-downloads').resolve(),
        ]
        if not any(path.is_relative_to(d) for d in allowed_dl_dirs):
            raise ValueError('unexpected_download_path')
        # Preserve original HTML/PDF as received, separately from image assets.
        original=store.home/'originals'/job['key']/path.name;original.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
        if not original.exists():
            shutil.copy2(path,original);os.chmod(original,0o600)
        job['original_path']=str(original.relative_to(store.root))
        return file_items(original,store,job)
    raise ValueError('unknown_image_job')


def fetch_item(item,job,proxy_ctx=None):
    if item['kind']=='file':return Path(item['path']).read_bytes()
    if item['kind']=='gmail':
        body=item['body']
        if body.get('data'):return base64.urlsafe_b64decode(body['data'])
        message_id=job.get('metadata',{}).get('gmail_message_id') or job['doc_key']
        result=gws('gmail','users','messages','attachments','get','--params',json.dumps({'userId':'me','messageId':message_id,'id':body['attachmentId']}))
        return base64.urlsafe_b64decode(result['data'])
    if item['kind']=='feishu':
        inline_data=item.get('inline_data') or (item.get('body') or {}).get('data')
        if inline_data:
            return base64.urlsafe_b64decode(inline_data)
        if not isinstance(proxy_ctx,dict) or not proxy_ctx.get('uds_socket_path'):
            raise ChannelPausedError('feishu_channel_paused')
        mailbox_key=str(item.get('mailbox_key') or job.get('metadata',{}).get('mailbox_key') or '').strip()
        feishu_msg_id=str(item.get('feishu_message_id') or job.get('metadata',{}).get('feishu_message_id') or '').strip()
        attachment_id=str(item.get('attachment_id') or (item.get('body') or {}).get('attachmentId') or '').strip()
        if not mailbox_key or not feishu_msg_id or not attachment_id:
            raise ValueError('missing_feishu_attachment_locator')
        return _call_feishu_attachment_proxy(proxy_ctx,mailbox_key,feishu_msg_id,attachment_id)
    if item['kind']=='url':return download_image(item['src'])
    raise ValueError('unknown_image_item')


def _is_feishu_queue_job(job):
    """Return True if a queued image job originated from Feishu mail (including inline ``kind='file'``)."""
    if not isinstance(job, dict):
        return False
    if job.get('kind') == 'feishu':
        return True
    meta = job.get('metadata')
    if isinstance(meta, dict):
        if str(meta.get('source_channel') or '').strip().lower().startswith('feishu'):
            return True
        if str(meta.get('mail_channel') or '').strip().lower().startswith('feishu'):
            return True
        if str(meta.get('mailbox_key') or '').strip() or str(meta.get('feishu_message_id') or '').strip():
            return True
    payload = job.get('payload')
    if isinstance(payload, dict):
        if str(payload.get('source_channel') or '').strip().lower().startswith('feishu'):
            return True
        if str(payload.get('mailbox_key') or '').strip() or str(payload.get('feishu_message_id') or '').strip():
            return True
    doc_key = str(job.get('doc_key') or '').strip()
    if doc_key.startswith('feishu:'):
        return True
    return False


def process(store,source=None,seconds=120,max_images=48,retry=False,proxy_ctx=None,legacy_gmail_only=False,max_jobs=None,max_discoveries=None,usage_date=None):
    if not 1<=seconds<=600 or not 1<=max_images<=500:raise ValueError('invalid_worker_limits')
    if max_jobs is not None and not 1<=max_jobs<=500:raise ValueError('invalid_worker_limits')
    if max_discoveries is not None and not 0<=max_discoveries<=500:raise ValueError('invalid_worker_limits')
    import fcntl
    store.home.mkdir(parents=True,exist_ok=True,mode=0o700)
    lock=(store.home/'worker.lock').open('w')
    try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    except BlockingIOError:
        lock.close();return {'ok':True,'status':'pending','reason':'另一个图片 worker 正在处理，队列保留','discovery_reads':0}
    day_str=_shanghai_today(usage_date)
    wechat_used_today=_wechat_mp_daily_usage_read(store.root,day_str)
    wechat_remaining_today=max(0,WECHAT_MP_DAILY_IMAGE_DISCOVERY_CAP-wechat_used_today)
    wechat_discover_limit=min(wechat_remaining_today,max_discoveries) if max_discoveries is not None else wechat_remaining_today
    deadline=time.monotonic()+seconds;processed=0;indexed=0;skipped=0;errors=0;paused=0;discoveries=0;wechat_discoveries=0;jobs=[];upstream_error=None
    try:
        # New mail arrivals precede historical EML backfill, so history cannot
        # hold up the image evidence needed for the next market digest.
        # In legacy_gmail_only mode (legacy_gws / Gmail formal), never touch Feishu queue jobs
        # (including Feishu FUNDA AI inline image jobs queued as kind='file').
        # Only wechat-mp reserves min(remaining discovery budget, legacy jobs) slots ahead of
        # pre-discovered jobs; all other sources keep the original mtime ordering.
        mail_entries=[]
        other_non_mail=[]
        wechat_legacy=[]
        wechat_predisc=[]
        for qf in (store.home/'queue').glob('*.json'):
            qdoc=json.loads(qf.read_text())
            if legacy_gmail_only and _is_feishu_queue_job(qdoc):continue
            if (source and source!=qdoc.get('source')) or qdoc.get('status')=='complete':continue
            if qdoc.get('attempts',0)>=3 and not retry:continue
            mtime=qf.stat().st_mtime
            kind=qdoc.get('kind')
            is_mail=(kind=='gmail') if legacy_gmail_only else (kind in ('feishu','gmail'))
            if is_mail:
                mail_entries.append((mtime,qf))
            elif qdoc.get('source')=='wechat-mp':
                if 'items' in qdoc:
                    wechat_predisc.append((mtime,qf))
                else:
                    wechat_legacy.append((mtime,qf))
            else:
                other_non_mail.append((mtime,qf))
        mail_entries.sort(key=lambda pair:pair[0])
        other_non_mail.sort(key=lambda pair:pair[0])
        wechat_legacy.sort(key=lambda pair:pair[0])
        wechat_predisc.sort(key=lambda pair:pair[0])
        reserved_wechat_legacy=wechat_legacy[:wechat_discover_limit]
        files=[pair[1] for pair in (mail_entries+other_non_mail+reserved_wechat_legacy+wechat_predisc)]
        for file in files:
            if time.monotonic()>=deadline or processed>=max_images or (max_jobs is not None and len(jobs)>=max_jobs):break
            job=json.loads(file.read_text())
            if legacy_gmail_only and _is_feishu_queue_job(job):continue
            if (source and source!=job['source']) or job['status']=='complete':continue
            if job.get('attempts',0)>=3 and not retry:continue
            needs_discover='items' not in job
            is_wechat=job['source']=='wechat-mp'
            if needs_discover:
                if max_discoveries is not None and discoveries>=max_discoveries:continue
                if is_wechat:
                    if wechat_discoveries>=wechat_discover_limit:continue
                    if not _wechat_mp_try_consume_discovery(store.root,day_str,cap=WECHAT_MP_DAILY_IMAGE_DISCOVERY_CAP):
                        continue
                    wechat_discoveries+=1
                discoveries+=1
            job['attempts']=job.get('attempts',0)+1
            had_channel_pause=False
            try:
                if needs_discover:
                    job['items']=discover(job,store)
                for item in job['items']:
                    locator=item['locator'];prev=job['results'].get(locator,{})
                    if prev.get('status') in ('indexed','skipped'):continue
                    if time.monotonic()>=deadline or processed>=max_images:break
                    if decoration(item):job['results'][locator]={'status':'skipped','reason':'decoration_or_tracking'};skipped+=1;continue
                    processed+=1
                    try:
                        data=fetch_item(item,job,proxy_ctx=proxy_ctx)
                        meta={**job['metadata'],'caption':item.get('name','')}
                        result=store.add(data,job['source'],job['doc_key'],locator,meta)
                        if result.get('skipped'):result={'status':'skipped','reason':result['skipped']};skipped+=1
                        else:indexed+=1
                        job['results'][locator]=result
                    except ChannelPausedError as exc:
                        had_channel_pause=True
                        paused+=1
                        job['results'][locator]={'status':'channel_paused','reason':str(exc) or 'channel_paused'}
                    except Exception as exc:
                        perm_reason=_classify_permanent_item_error(exc)
                        if perm_reason is not None:
                            job['results'][locator]={'status':'skipped','reason':perm_reason};skipped+=1
                        else:
                            # Do not store auth exceptions, attachment URLs or signed queries in diagnostics.
                            job['results'][locator]={'status':'error','error':_safe_item_error(exc)};errors+=1
                    atomic_json(file,job)
                done=all(job['results'].get(i['locator'],{}).get('status') in ('indexed','skipped') for i in job['items'])
                if done and job.get('next_page_cursor') is not None:
                    job['page_cursor']=job.pop('next_page_cursor');job.pop('items');job['status']='pending';job['attempts']=0
                else:job['status']='complete' if done else 'pending'
                if done:job.pop('error',None)
                # A size/time cap or channel pause is not a failed attempt; preserve retry budget (§7.4).
                if had_channel_pause or any(i['locator'] not in job['results'] for i in job.get('items',[])):
                    job['attempts']=max(0,job['attempts']-1)
            except MCPUpstreamError as exc:
                # Preserve retry budget on MCP auth/transport failures and stop remaining jobs.
                job['attempts']=max(0,job['attempts']-1)
                job['status']='pending'
                job['error']=exc.code
                errors+=1
                upstream_error=exc.code
                job['updated_at']=now();atomic_json(file,job)
                jobs.append({'source':job['source'],'doc_key':job['doc_key'],'status':job['status'],'error':exc.code})
                break
            except Exception as exc:job['status']='pending';job['error']=type(exc).__name__;errors+=1
            job['updated_at']=now();atomic_json(file,job)
            jobs.append({'source':job['source'],'doc_key':job['doc_key'],'status':job['status']})
        remaining=[];exhausted=[]
        for file in (store.home/'queue').glob('*.json'):
            j=json.loads(file.read_text())
            if legacy_gmail_only and _is_feishu_queue_job(j):continue
            if (not source or j['source']==source) and j['status']!='complete':
                if j.get('attempts',0)>=3:exhausted.append(j['key'])
                else:remaining.append(j['key'])
        out={'ok':upstream_error is None,'status':'partial' if remaining else 'ok','indexed':indexed,'skipped':skipped,
             'errors':errors,'pending_jobs':len(remaining),'exhausted_jobs':len(exhausted),'discovery_reads':discoveries,
             'jobs':jobs,'ocr_calls':0}
        if upstream_error is not None:
            out['error']=upstream_error
        if not legacy_gmail_only and (proxy_ctx is not None or paused > 0):
            out['paused']=paused
        return out
    finally:lock.close()
