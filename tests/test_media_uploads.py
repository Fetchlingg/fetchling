"""Uploaded media: offline command contracts, routing and fake-client job lifecycle."""
import asyncio
import json
import os
import re
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from pyrogram import enums

from bot import media_tools as mt
from bot.db import Database
from bot.config import Settings
import dataclasses
from bot.errors import UserFacingError
from bot.tg.ctx import Ctx, UserSettings
from bot.tg.handlers_download import DownloadFlow, CUT_RANGE_RE
from bot.tg.handlers_media import UploadSession, CALLBACK_RE, menu, cover_bytes, safe_track_url
from bot.tg.pipeline import Pipeline, Session

INFO = dict(duration=10, video='h264', audio='aac', title='Song', artist='Artist', cover=False)
SID = '12345678'


def message(kind, **kwargs):
    obj = NS(file_id='file', file_size=123, file_name='sample.mp4', duration=10, **kwargs)
    fields = {k: None for k in ('voice','video_note','audio','video','animation','document')}
    fields[kind] = obj
    return NS(**fields, id=10, chat=NS(id=1), from_user=NS(id=1))


def context(tmp_path):
    cfg = NS(max_concurrent_jobs=2, flood_ungranted=3, flood_window=10, brand='Test',
             downloads_dir=tmp_path, media_max_input_mb=1, media_max_duration=60, media_max_output_mb=2000,
             media_gif_max_mb=10, media_timeout=10,
             media_download_timeout=10, recognition_timeout=5, recognition_enabled=True)
    for field in dataclasses.fields(Settings):
        if field.name.startswith('convert'):
            setattr(cfg, field.name, field.default)
    ctx = Ctx(cfg, None, NS(_ffprobe='ffprobe', _ffmpeg='ffmpeg'), None)
    ctx.send = AsyncMock(return_value=NS(id=20))
    ctx.send_error = AsyncMock()
    ctx.edit = AsyncMock()
    ctx.delete = AsyncMock()
    async def download(file, *, file_name, **kwargs):
        Path(file_name).write_bytes(b'input')
        return file_name
    ctx.client = NS(download_media=AsyncMock(side_effect=download), stop_transmission=lambda: None,
                    **{f'send_{k}': AsyncMock(return_value=NS(id=30)) for k in ('audio', 'video', 'voice', 'document', 'animation', 'photo')})
    pipe = Pipeline(ctx)
    pipe.consume = AsyncMock()
    pipe.quota_blocked = AsyncMock(return_value=False)
    user = NS(id=1, lang='en', settings=UserSettings(), plan=NS(has_access=True, max_jobs=1, daily_limit=1,
                                                             priority=1, max_bytes=mt.MB))
    return ctx, DownloadFlow(ctx, pipe), user


def fake_engine(monkeypatch):
    async def probe(ffprobe, source):
        return INFO.copy()
    async def transform(ffmpeg, source, output, op, info, cap, timeout, window=None):
        output.write_bytes(b'output')
    monkeypatch.setattr(mt, 'probe', AsyncMock(side_effect=probe))
    monkeypatch.setattr(mt, 'transform', AsyncMock(side_effect=transform))
    monkeypatch.setattr(mt, 'recognize', AsyncMock(return_value={'title': 'Song', 'artist': 'Artist', 'album': 'Album'}))


@pytest.mark.parametrize('kind', ['voice', 'video_note', 'audio', 'video', 'animation'])
def test_native_routing(kind):
    found = mt.media_from_message(message(kind))
    assert found.kind == kind and found.file_id == 'file' and found.duration == 10


@pytest.mark.parametrize('name,mime,kind', [('x.MP3','application/octet-stream','audio'),
    ('x.mkv','application/octet-stream','video'), ('x.unknown','audio/aac','audio'),
    ('x.unknown','video/mp4','video'), ('x.pdf','application/pdf','file'), ('x.zip','application/zip',None)])
def test_document_routing(name,mime,kind):
    msg = message('document', mime_type=mime)
    msg.document.file_name = name
    found = mt.media_from_message(msg)
    assert (found.kind if found else None) == kind
    assert mt.media_from_message(NS(text='a link', photo=NS())) is None


def test_sanitize_media_name():
    msg = message('audio')
    msg.audio.file_name = '../../some\\evil.mp3'
    assert mt.media_from_message(msg).name == 'evil.mp3'


@pytest.mark.parametrize('kind', ['audio','voice','video','video_note','animation'])
def test_menu_callbacks_relevance_and_length(kind):
    for page in ('','convert','compress','gif'):
        data = [b.callback_data for row in menu(SID,kind,page).inline_keyboard for b in row]
        assert all(len(d.encode()) <= 64 and (re.fullmatch(CALLBACK_RE,d) or d in ('xx', 'ui:home')) for d in data)
        if not page:
            assert (f'uf:{SID}:extract' in data) == (kind in ('video','video_note'))
            assert (f'uf:{SID}:compress' in data) == (kind in ('video','video_note','animation'))
        if page == 'convert':
            assert (f'uf:{SID}:voice' in data) == (kind in ('audio','voice'))
    assert not re.fullmatch(CALLBACK_RE, f'uf:{SID}:evil')


@pytest.mark.parametrize('op', sorted(mt.OPS))
def test_ffmpeg_argv(op):
    ext, _ = mt.output_type(op, INFO)
    cmds = mt.commands('/usr/bin/ffmpeg',Path('/scratch/input;evil'),Path('/scratch/out.'+ext),op,INFO,50*mt.MB)
    for cmd in cmds:
        assert isinstance(cmd,list) and all(isinstance(v,str) for v in cmd)
        assert cmd[:3] == ['nice','-n','15'] if os.name != 'nt' else cmd[0] == '/usr/bin/ffmpeg'
        assert '/scratch/input;evil' in cmd and '-nostdin' in cmd and '-protocol_whitelist' in cmd
        assert cmd[cmd.index('-format_whitelist')+1] == mt.DEMUXERS
        assert not {'hls','concat','dash'} & set(mt.DEMUXERS.split(','))
        assert cmd[cmd.index('-threads')+1] == '1'
    if op.startswith('fit'):
        assert len(cmds) == 2
        assert cmds[0][cmds[0].index('-pass')+1] == '1'
        assert cmds[1][cmds[1].index('-pass')+1] == '2'
        rate = int(cmds[1][cmds[1].index('-b:v')+1])
        assert rate == int(min(int(op[3:])*mt.MB,50*mt.MB)*.94*8/10)-96000
    if op == 'extract':
        assert ['-c:a','copy'] == cmds[0][cmds[0].index('-c:a'):cmds[0].index('-c:a')+2]
    if op == 'identify':
        cmd=cmds[0]
        assert cmd[cmd.index('-ar')+1] == '16000'
        assert cmd[cmd.index('-ac')+1] == '1'
        assert float(cmd[cmd.index('-t')+1]) <= 12
    if op == 'gif':
        assert 'palettegen' in cmds[0][cmds[0].index('-filter_complex')+1]


def test_sample_middle_trim_accuracy_copy_and_no_audio():
    cmd = mt.commands('ffmpeg',Path('in'),Path('out.wav'),'identify',{**INFO,'duration':100},mt.MB)[0]
    assert cmd[cmd.index('-ss')+1] == '44.0' and float(cmd[cmd.index('-t')+1]) == 12
    for start,copy in [(0,True),(1.25,False)]:
        cmd = mt.commands('ffmpeg',Path('in'),Path('out.mp4'),'trim',INFO,mt.MB,(start,4.75))[0]
        assert ('copy' in cmd) == copy
    cmd = mt.commands('ffmpeg',Path('in'),Path('out.mp3'),'extract',{**INFO,'audio':'opus'},mt.MB)[0]
    assert 'libmp3lame' in cmd and '192k' in cmd
    with pytest.raises(UserFacingError):
        mt.commands('ffmpeg',Path('in'),Path('out'),'identify',{**INFO,'audio':None},mt.MB)
    for window in [(-1,2),(3,2),(0,11)]:
        with pytest.raises(UserFacingError):
            mt.commands('ffmpeg',Path('in'),Path('out'),'trim',INFO,mt.MB,window)
    with pytest.raises(UserFacingError):
        mt.commands('ffmpeg',Path('in'),Path('out'),'gif',{**INFO,'duration':30},mt.MB,(0,16))


@pytest.mark.parametrize('size,duration', [(0,1),(1001,1),(1,0),(1,61),(1,float('nan')),(1,float('inf'))])
def test_input_limits(size,duration):
    with pytest.raises(UserFacingError):
        mt.check_limits(size,duration,1000,60)


@pytest.mark.parametrize('scenario', ['access','drain','quota','busy','size','duration','foreign','group'])
def test_refusals_do_no_work(tmp_path,monkeypatch,scenario):
    async def go():
        fake_engine(monkeypatch)
        ctx,flow,user=context(tmp_path)
        media=mt.Media('file','video','test.mp4',100,10)
        if scenario=='access': user.plan.has_access=False
        if scenario=='drain': ctx.draining=True
        if scenario=='quota': flow.pipe.quota_blocked.return_value=True
        if scenario=='busy': ctx.user_jobs.start(1,1,1)
        if scenario=='size': media.size=2*mt.MB
        if scenario=='duration': media.duration=61
        sess=UploadSession(2 if scenario=='foreign' else 1,media,10)
        await flow.uploads.run(user,sess,-100 if scenario=='group' else 1,'extract')
        ctx.client.download_media.assert_not_awaited()
        flow.pipe.consume.assert_not_awaited()
        assert list(tmp_path.iterdir())==[]
    asyncio.run(go())


@pytest.mark.parametrize('op,method', [('extract','audio'),('mp4','video'),('voice','voice'),('wav','document'),
                                     ('ogg','document'),('webm','document'),('gif','animation')])
def test_delivery_quota_and_cleanup(tmp_path,monkeypatch,op,method):
    async def go():
        fake_engine(monkeypatch)
        if op=='gif':
            mt.probe.side_effect=lambda ff,src: {**INFO,'duration':8 if src.name.startswith('result') else 10}
        ctx,flow,user=context(tmp_path)
        await flow.uploads.run(user,UploadSession(1,mt.Media('file','video','test.mp4',100,10),10),1,op)
        getattr(ctx.client,'send_'+method).assert_awaited_once()
        flow.pipe.consume.assert_awaited_once_with(user,cached=False)
        assert list(tmp_path.iterdir())==[] and not ctx.working_dirs and ctx.user_jobs.count()==0
    asyncio.run(go())


@pytest.mark.parametrize('failure', ['download','probe','duration','encode','truncated','send','cancel'])
def test_failure_cleanup_no_charge(tmp_path,monkeypatch,failure):
    async def go():
        fake_engine(monkeypatch)
        ctx,flow,user=context(tmp_path)
        if failure=='download': ctx.client.download_media.side_effect=RuntimeError('download')
        if failure=='probe': mt.probe.side_effect=UserFacingError('media_failed')
        if failure=='duration': mt.probe.side_effect=lambda *a: {**INFO,'duration':1000}
        if failure=='truncated': mt.probe.side_effect=lambda ff,src: {**INFO,'duration':1 if src.name.startswith('result') else 10}
        if failure=='encode': mt.transform.side_effect=UserFacingError('media_failed')
        if failure=='send': ctx.client.send_audio.side_effect=RuntimeError('upload')
        if failure=='cancel': mt.transform.side_effect=asyncio.CancelledError()
        try:
            await flow.uploads.run(user,UploadSession(1,mt.Media('file','video','test.mp4',100,10),10),1,'extract')
        except asyncio.CancelledError:
            assert failure=='cancel'
        flow.pipe.consume.assert_not_awaited()
        assert list(tmp_path.iterdir())==[] and not ctx.working_dirs and ctx.user_jobs.count()==0
    asyncio.run(go())


@pytest.mark.parametrize('matched', [True,False])
def test_recognition_card_quota_and_delivered_file(tmp_path,monkeypatch,matched):
    async def go():
        fake_engine(monkeypatch)
        if not matched: mt.recognize.return_value=None
        ctx,flow,user=context(tmp_path)
        await flow.uploads.identify_delivered(user,Session(1,'never-refetch-this-url'),message('audio'))
        assert ctx.client.download_media.await_args.args[0]=='file'
        assert flow.pipe.consume.await_count==int(matched)
        assert list(tmp_path.iterdir())==[]
        if matched:
            markup=ctx.send.await_args.args[2]
            data=[b.callback_data for row in markup.inline_keyboard for b in row]
            assert any(d.startswith('sd:') for d in data) and any(d.startswith('ly:') for d in data)
            sess=ctx.sessions.get(data[0].split(':')[1])
            assert sess.extra.src=='shazam' and sess.music['artist']=='Artist'
    asyncio.run(go())


def test_range_reuses_clip_parser_and_invalid_keeps_prompt(tmp_path):
    async def go():
        ctx,flow,user=context(tmp_path)
        sess=UploadSession(1,mt.Media('file','video','x',100,10),10)
        sid=ctx.sessions.put(sess)
        flow.uploads.run=AsyncMock()
        for text,expected in [('1:30-2:45',(90,165)),('1.25 to 4.75',(1.25,4.75)),('90 – 120',(90,120))]:
            assert CUT_RANGE_RE.fullmatch(text)
            ctx.set_cut_wait(1,'upload:'+sid,'trim',20)
            await flow.cut_reply(user,1,ctx.get_cut_wait(1),text,30)
            assert flow.uploads.run.await_args.args[-1]==expected
        ctx.set_cut_wait(1,'upload:'+sid,'gif',20)
        await flow.cut_reply(user,1,ctx.get_cut_wait(1),'0-16',30)
        assert ctx.get_cut_wait(1) is not None
    asyncio.run(go())


def test_registration_routing_and_no_access_upload_silence(tmp_path):
    from bot.tg.handlers_media import register_media_handlers
    async def go():
        ctx,flow,user=context(tmp_path)
        callbacks=[]; messages=[]
        class App:
            def on_message(self,f):
                def deco(fn): messages.append((f,fn)); return fn
                return deco
            def on_callback_query(self,f):
                def deco(fn): callbacks.append((f,fn)); return fn
                return deco
        app=App(); register_media_handlers(app,ctx,flow)
        ctx.gate=AsyncMock(return_value=None)
        pdf=message('document',mime_type='application/pdf'); pdf.document.file_name='x.pdf'
        await messages[0][1](None,pdf)
        ctx.gate.assert_awaited_once()
        ctx.gate.reset_mock()
        await messages[0][1](None,message('voice'))
        ctx.gate.assert_awaited_once()
        ctx.send.assert_not_awaited()
        # Pyrogram's actual composed filter excludes groups and accepts every native type.
        for kind in ('voice','video_note','audio','video','animation','document'):
            from pyrogram.types import Message, Chat
            msg=Message(id=10,chat=Chat(id=1,type=enums.ChatType.PRIVATE),**{kind:message(kind).__dict__[kind]})
            assert await messages[0][0](None,msg)
            msg.chat.type=enums.ChatType.GROUP
            assert not await messages[0][0](None,msg)
    asyncio.run(go())


def test_finite_quota_serializes_two_toolbox_deliveries(tmp_path,monkeypatch):
    async def go():
        fake_engine(monkeypatch)
        ctx,flow,user=context(tmp_path)
        db=Database(); await db.connect(tmp_path/'quota.sqlite')
        try:
            await db.upsert_user(1,'u','U')
            flow.pipe.consume=Pipeline.consume.__get__(flow.pipe)
            flow.pipe.quota_blocked=Pipeline.quota_blocked.__get__(flow.pipe)
            ctx.db=db
            sess=UploadSession(1,mt.Media('file','audio','x',100,10),10)
            await asyncio.gather(flow.uploads.run(user,sess,1,'extract'),flow.uploads.run(user,sess,1,'extract'))
            assert await db.get_usage_today(1)==1
            assert ctx.client.send_audio.await_count==1
        finally: await db.close()
    asyncio.run(go())


def test_subprocess_timeout_cancel_and_error_reap(monkeypatch):
    async def go():
        for failure in ('timeout','cancel','error'):
            class Proc:
                returncode=None
                killed=False
                stdout=NS(read=AsyncMock(return_value=b''))
                stderr=NS(read=AsyncMock(return_value=b''))
                async def communicate(self):
                    await self.wait()
                    return b'', b''
                async def wait(self):
                    if self.killed: self.returncode=-9; return
                    if failure=='error': self.returncode=1; return
                    await asyncio.sleep(10)
                def kill(self): self.killed=True
            proc=Proc()
            spawn=AsyncMock(return_value=proc)
            monkeypatch.setattr(asyncio,'create_subprocess_exec',spawn)
            task=asyncio.create_task(mt.process(['ffmpeg','a;rm'],.01))
            if failure=='cancel':
                await asyncio.sleep(0)
                task.cancel()
            with pytest.raises((TimeoutError,asyncio.CancelledError,UserFacingError)):
                await task
            assert proc.returncode is not None
            assert spawn.await_args.args==('ffmpeg','a;rm')
    asyncio.run(go())


def test_untrusted_art_and_track_urls_do_not_fetch():
    for url in ('http://127.0.0.1/x','https://www.shazam.com.evil/x','https://evil.invalid/x'):
        assert cover_bytes(url) is None and safe_track_url(url)==''
    assert safe_track_url('https://www.shazam.com/track/1')


def test_gif_size_fallback_and_fit_cap(tmp_path,monkeypatch):
    async def go():
        out=tmp_path/'out.gif'; cmds=[]
        async def process(cmd,timeout):
            cmds.append(cmd)
            out.write_bytes(b'x'*(100 if len(cmds)==1 else 50))
        monkeypatch.setattr(mt,'process',process)
        await mt.transform('ffmpeg',tmp_path/'in',out,'gif',INFO,100,2)
        assert len(cmds)==2 and 'fps=10,scale=360' in cmds[1][cmds[1].index('-filter_complex')+1]
    asyncio.run(go())


def test_menu_delivery_access_and_unknown_documents(tmp_path):
    async def go():
        ctx,flow,user=context(tmp_path)
        await flow.uploads.received(user,message('voice'))
        assert ctx.client.download_media.await_count==0
        text,markup=ctx.send.await_args.args[1:3]
        assert '123 B' in text and '0:10' in text
        assert len(ctx.sessions)==1
        ctx.send.reset_mock()
        user.plan.has_access=False
        await flow.uploads.received(user,message('video'))
        from bot.tg import texts
        assert ctx.send.await_args.args[1]==texts.no_access()
        assert len(ctx.sessions)==1
    asyncio.run(go())


def test_callback_gif_default_range_ownership_and_expiry(tmp_path):
    from bot.tg.handlers_media import register_media_handlers
    async def go():
        ctx,flow,user=context(tmp_path)
        callbacks=[]
        class App:
            def on_message(self,f): return lambda fn:fn
            def on_callback_query(self,f):
                def deco(fn): callbacks.append(fn); return fn
                return deco
        register_media_handlers(App(),ctx,flow)
        ctx.gate=AsyncMock(return_value=user)
        ctx.spawn=lambda coro,where:asyncio.create_task(coro)
        flow.uploads.run=AsyncMock()
        sess=UploadSession(1,mt.Media('file','video','x',100,10),10)
        sid=ctx.sessions.put(sess)
        query=NS(data=f'uf:{sid}:gif',message=message('video'),from_user=NS(id=1),answer=AsyncMock())
        await callbacks[0](None,query)
        data=[b.callback_data for row in ctx.edit.await_args.args[3].inline_keyboard for b in row]
        assert f'uf:{sid}:gif8' in data and f'uf:{sid}:gifrange' in data
        query.data=f'uf:{sid}:gif8'
        await callbacks[0](None,query)
        await asyncio.sleep(0)
        flow.uploads.run.assert_awaited_once_with(user,sess,1,'gif')
        query.data=f'uf:{sid}:gifrange'
        await callbacks[0](None,query)
        assert ctx.get_cut_wait(1)==('upload:'+sid,'gif',20)
        sess.user_id=2
        query.data=f'uf:{sid}:extract'
        await callbacks[0](None,query)
        assert query.answer.await_args.kwargs['show_alert']
        assert flow.uploads.run.await_count==1
        ctx.sessions.drop(sid)
        await callbacks[0](None,query)
        assert flow.uploads.run.await_count==1
    asyncio.run(go())


def test_recognized_song_reuses_matcher_tags_and_pipeline(tmp_path):
    from bot.spotify import Track
    async def go():
        ctx,flow,user=context(tmp_path)
        track=Track('Song',['Artist'],album='Album',id='123',src='shazam')
        sess=Session(1,'',extra=track)
        flow.pipe.spotify_match=AsyncMock(return_value='https://www.youtube.com/watch?v=abcdefghijk')
        flow.pipe.request=AsyncMock()
        await flow.uploads.download_song(user,sess,message('audio'))
        flow.pipe.spotify_match.assert_awaited_once_with(track)
        req=flow.pipe.request.await_args.args[0]
        assert req.choice.kind=='audio' and req.choice.extra==track.digest()
        assert req.meta['title']=='Song' and req.meta['performer']=='Artist' and req.meta['album']=='Album'
        assert req.url=='https://www.youtube.com/watch?v=abcdefghijk'
        flow.pipe.consume.assert_not_awaited()  # Pipeline consumes only after its delivery.
        assert ctx.user_jobs.count()==0
    asyncio.run(go())


def test_missing_recognition_and_no_match_are_optional(tmp_path,monkeypatch):
    async def go():
        for payload in ({'unavailable':True},{}):
            async def process(argv,timeout,capture=False): return json.dumps(payload).encode()
            monkeypatch.setattr(mt,'process',process)
            if payload:
                with pytest.raises(UserFacingError) as exc:
                    await mt.recognize(tmp_path/'x.wav',2)
                assert exc.value.code=='recognition_unavailable'
            elif payload=={}:
                assert await mt.recognize(tmp_path/'x.wav',2) is None
    asyncio.run(go())


def test_expired_range_session_and_disabled_recognition(tmp_path,monkeypatch):
    async def go():
        fake_engine(monkeypatch)
        ctx,flow,user=context(tmp_path)
        ctx.set_cut_wait(1,'upload:12345678','trim',20)
        await flow.cut_reply(user,1,ctx.get_cut_wait(1),'0-2',30)
        assert ctx.get_cut_wait(1) is None
        assert 'expired' in ctx.send.await_args.args[1]
        ctx.cfg.recognition_enabled=False
        await flow.uploads.run(user,UploadSession(1,mt.Media('f','voice','x',100,10),10),1,'identify')
        ctx.client.download_media.assert_not_awaited()
        assert ctx.send_error.await_args.args[1]=='recognition_unavailable'
    asyncio.run(go())


def test_one_ffmpeg_slot_across_users(tmp_path,monkeypatch):
    async def go():
        fake_engine(monkeypatch)
        monkeypatch.setattr(mt,'FFMPEG_SLOT',asyncio.Semaphore(1))
        ctx,flow,user=context(tmp_path)
        user.plan.daily_limit=0
        running=peak=0
        async def transform(ffmpeg,source,output,op,info,cap,timeout,window=None):
            nonlocal running,peak
            running+=1; peak=max(peak,running)
            await asyncio.sleep(.02)
            output.write_bytes(b'output')
            running-=1
        mt.transform.side_effect=transform
        second=NS(**{**user.__dict__,'id':2})
        await asyncio.gather(flow.uploads.run(user,UploadSession(1,mt.Media('f','audio','x',100,10),10),1,'extract'),
                             flow.uploads.run(second,UploadSession(2,mt.Media('g','audio','y',100,10),20),2,'extract'))
        assert peak==1 and flow.pipe.consume.await_count==2
        assert ctx.user_jobs.count()==0 and not list(tmp_path.iterdir())
    asyncio.run(go())


def test_recognition_transport_fixed_host_bounded_and_no_redirects(monkeypatch):
    from bot import recognize_worker as worker
    guarded=[]; calls=[]; handlers=[]
    monkeypatch.setattr(worker,'guard_url',guarded.append)
    class Response:
        body=b'{"track":{}}'
        def __enter__(self): return self
        def __exit__(self,*args): pass
        def read(self,n):
            assert n==1_000_001
            return self.body
    class Opener:
        def open(self,req,timeout):
            calls.append(req)
            assert timeout==15 and req.method=='POST'
            assert req.get_header('Accept-encoding')=='identity'
            assert json.loads(req.data)=={'signature':'test'}
            return Response()
    def build(*args): handlers.extend(args); return Opener()
    monkeypatch.setattr(worker.urllib.request,'build_opener',build)
    transport=worker.RecognitionHTTP()
    for method,url in [('GET','https://amp.shazam.com/x'),('POST','https://amp.shazam.com.evil/x'),
                       ('POST','https://127.0.0.1/x'),('POST','http://amp.shazam.com/x')]:
        with pytest.raises(ValueError): transport._post(method,url,{'json':{}})
    assert not calls and not guarded
    assert transport._post('POST','https://amp.shazam.com/x',{'json':{'signature':'test'}})=={'track':{}}
    assert guarded==['https://amp.shazam.com/x']
    assert handlers[1].redirect_request(None,None,None,None,None,None) is None
    Response.body=b'x'*1_000_001
    with pytest.raises(ValueError):
        transport._post('POST','https://amp.shazam.com/x',{'json':{'signature':'test'}})


def test_optional_worker_missing_package_and_identity_only(monkeypatch):
    import builtins
    import sys
    from bot import recognize_worker as worker
    async def go():
        real_import=builtins.__import__
        def no_package(name,*args,**kwargs):
            if name=='shazamio': raise ImportError('optional package missing')
            return real_import(name,*args,**kwargs)
        monkeypatch.setattr(builtins,'__import__',no_package)
        assert await worker.main('not-read.wav')=={'unavailable':True}
        monkeypatch.setattr(builtins,'__import__',real_import)
        data={'matches':[{'id':'1'}], 'track':{'title':'Song','subtitle':'Artist','key':'123',
              'sections':[{'type':'LYRICS','text':['synthetic text must be discarded']},
                          {'type':'SONG','metadata':[{'title':'Album','text':'Album'}]}]}}
        class Shazam:
            def __init__(self,http_client): assert isinstance(http_client,worker.RecognitionHTTP)
            async def __aenter__(self): return self
            async def __aexit__(self,*args): pass
            async def recognize(self,path): return data
        monkeypatch.setitem(sys.modules,'shazamio',NS(Shazam=Shazam))
        found=await worker.main('sample.wav')
        assert found=={'title':'Song','artist':'Artist','album':'Album','id':'123','url':'','cover':''}
        assert 'synthetic' not in json.dumps(found)
        data['matches']=[]
        assert await worker.main('sample.wav')=={}
    asyncio.run(go())
