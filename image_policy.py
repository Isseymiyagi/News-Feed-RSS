import re
from urllib.parse import urlsplit
IDS = ('1767621560261-de03d2edecdd','1558623920-92843c867e51','1618259278412-2819cbdea4dc','1675973094287-f4af3e49bb3d','1673296630925-a16a5592cc14','1785314981488-8345bc70dc92','1590274853856-f22d5ee3d228')
def placeholder(url):
    return not url or not url.strip() or any('photo-'+i in url for i in IDS) or bool(re.search(r'logo|favicon|placeholder|default[-_]image',url,re.I))
def publisher_match(source, link):
    hosts={'Al Jazeera English':'aljazeera.com','Deutsche Welle':'dw.com','Reuters':'reuters.com','Human Rights Watch':'hrw.org','The Economist (International)':'economist.com','The Economist (World This Week)':'economist.com','BBC News (Global Edition)':'bbc.com','Financial Times':'ft.com','Semafor':'semafor.com'}
    host=urlsplit(link).hostname or ''; expected=hosts.get(source)
    return bool(expected and (host==expected or host.endswith('.'+expected)))
