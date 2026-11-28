"""YouTube Music URL normalization, retaining the music host for audio-only routing."""
import re
from urllib.parse import parse_qs, urlencode, urlsplit

from .errors import UserFacingError


def is_music_url(url: str) -> bool:
    try:
        return urlsplit(url).hostname == 'music.youtube.com'
    except ValueError:
        return False


def normalize(url: str) -> str:
    if not is_music_url(url):
        return url
    p = urlsplit(url)
    q = parse_qs(p.query)
    if p.path == '/watch' and re.fullmatch(r'[\w-]{11}', (q.get('v') or [''])[0]):
        return 'https://www.youtube.com/watch?' + urlencode({'v': q['v'][0]})
    if p.path == '/playlist' and re.fullmatch(r'[\w-]{10,150}', (q.get('list') or [''])[0]):
        return 'https://www.youtube.com/playlist?' + urlencode({'list': q['list'][0]})
    m = re.fullmatch(r'/browse/VL([\w-]{10,150})', p.path)
    if m:
        return 'https://www.youtube.com/playlist?' + urlencode({'list': m[1]})
    # Album browse ids (MPRE...) are handled by yt-dlp's YoutubeMusicAlbum extractor.
    if re.fullmatch(r'/browse/MPRE[\w-]{5,100}', p.path):
        return url
    raise UserFacingError('music_unsupported', 'YouTube Music browse link is not an album or playlist')


def reject_drm(url: str) -> None:
    try:
        host = urlsplit(url).hostname or ''
    except ValueError:
        return
    amazon = {'music.amazon.' + suffix for suffix in
              ('com', 'co.uk', 'co.jp', 'de', 'fr', 'it', 'es', 'in', 'com.au', 'com.br', 'com.mx', 'ca', 'nl')}
    if (host == 'qobuz.com' or host.endswith('.qobuz.com') or host == 'amzn.to'
            or host.removeprefix('www.') in amazon):
        raise UserFacingError('music_unsupported', 'unhandled DRM music service')
