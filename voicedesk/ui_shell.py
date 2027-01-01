"""Small versioned application shell, created once per service process.
No user data, no runtime file reads or threadpool stat/open on the UI path.
Source modules and their original URL routes remain individually available.
"""
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
import base64
import re

from fastapi import HTTPException,Request
from fastapi.responses import Response

RESOURCE_NAMES=("recording_reader.css","recording_reader.js","speaker_reader.css","speaker_reader.js","auto_sync_ui.js","period_summary_ui.js")


@dataclass(frozen=True)
class Asset:
    body:bytes
    media_type:str
    etag:str

    @classmethod
    def from_bytes(cls,body,media_type):
        return cls(body,media_type,'"'+sha256(body).hexdigest()+'"')

    def response(self,request:Request,*,cache_control="no-cache"):
        headers={"ETag":self.etag,"Cache-Control":cache_control}
        tags=request.headers.get("if-none-match","").split(",")
        if any(tag.strip().removeprefix("W/") in ("*",self.etag) for tag in tags):
            return Response(status_code=304,headers=headers)
        return Response(content=self.body,media_type=self.media_type,headers=headers)


class UiShell:
    def __init__(self,root,*,inline=True):
        root=Path(root)
        self.resources={name:Asset.from_bytes((root/name).read_bytes(),"text/javascript" if name.endswith('.js') else "text/css") for name in RESOURCE_NAMES}
        html=(root/'index.html').read_bytes()
        icon=root/'assets'/'voicedesk.ico';icon_body=icon.read_bytes() if icon.is_file() else b''
        # Frame names and content digests to avoid ambiguous concatenation. The
        # actual process snapshot (not git HEAD on disk) defines the live UI.
        version_hash=sha256(b'voicedesk-inline-v1' if inline else b'voicedesk-external-v1')
        for name,body in [('index.html',html),*((name,a.body) for name,a in self.resources.items()),('voicedesk.ico',icon_body)]:
            version_hash.update(name.encode('ascii')+b'\0'+sha256(body).digest())
        self.version=version_hash.hexdigest()
        self.short_version=self.version[:12]
        self.title_suffix=f' · {self.short_version}'
        title=('VoiceDesk'+self.title_suffix).encode('utf-8')
        html=re.sub(rb'(<title>)(.*?)(</title>)',lambda m:m[1]+title+m[3],html,count=1,flags=re.I|re.S)
        if inline:
            for name,asset in self.resources.items():
                body=asset.body;relative=name.encode('ascii');lower=body.lower()
                if name.endswith('.js'):
                    tag=b'<script src="/ui/'+relative+b'"></script>'
                    # Preserve an external URL if a future module requires its
                    # own script URL or has an HTML-sensitive closing sequence.
                    if b'</script' in lower or b'currentscript' in lower or re.search(rb'\bimport\s*\(',body):continue
                    replacement=b'<script>\n'+body+b'\n</script>'
                else:
                    tag=b'<link rel="stylesheet" href="/ui/'+relative+b'">'
                    # A relative CSS resource resolves against /ui/ when external,
                    # not the document root after inlining. Leave such CSS external.
                    if b'</style' in lower or re.search(rb'\burl\s*\(|@import\b',lower):continue
                    replacement=b'<style>\n'+body+b'\n</style>'
                # Replacing exact known tags only keeps all JS/CSS order intact.
                if html.count(tag)==1:html=html.replace(tag,replacement,1)
            if icon_body and b'rel="icon"' not in html.lower() and b'</head>' in html:
                data=base64.b64encode(icon_body)
                html=html.replace(b'</head>',b'<link rel="icon" type="image/x-icon" href="data:image/x-icon;base64,'+data+b'">\n</head>',1)
        self.home=Asset.from_bytes(html,'text/html')

    def version_info(self):return {"version":self.version,"short_version":self.short_version,"title_suffix":self.title_suffix}

    def resource(self,name,request):
        asset=self.resources.get(name)
        if not asset:raise HTTPException(404,"UI resource not found")
        return asset.response(request)
