"""Bounded representative MP4 frames in memory; no retained files or audio.

This is a sample of at most three positions, not exhaustive video observation.
Seek targets are approximate frame positions. Frames/contents remain untrusted.
"""
import asyncio
from bisect import bisect_right
from dataclasses import dataclass, field
import json
import math
import shutil
import struct
from video_decode_limits import DECODER_SLOT


MAX_VIDEO_BYTES=8*1024*1024
MAX_VIDEO_SECONDS=180
MAX_FRAME_BYTES=150*1024
MAX_FRAMES=3
MAX_CHUNK_OFFSETS=100_000


class VideoFramesRejected(ValueError):
    """Fixed diagnostic codes only, never raw decoder errors or input text."""


def _require(ok,code):
    if not ok:raise VideoFramesRejected(code)


@dataclass(frozen=True)
class VideoFrame:
    second: float
    jpeg: bytes = field(repr=False)


@dataclass(frozen=True)
class VideoFrames:
    frames: tuple[VideoFrame,...]
    duration_seconds: float
    has_audio: bool
    warnings: tuple[str,...] = ('video_sampled_frames_only',)


def _atoms(data,start=0,end=None):
    end=len(data) if end is None else end
    position=start;count=0
    while position<end:
        count+=1
        _require(count<=4096 and end-position>=8,'video_container_invalid')
        size,kind=struct.unpack_from('>I4s',data,position);header=8
        if size==1:
            _require(end-position>=16,'video_container_invalid')
            size=struct.unpack_from('>Q',data,position+8)[0];header=16
        elif size==0:size=end-position
        _require(header<=size<=end-position,'video_container_invalid')
        yield position,size,kind,header
        position+=size
    _require(position==end,'video_container_invalid')


def prepare_mp4(data):
    """Make classic moov-at-end MP4 pipe-readable without files or URLs.

    Only relocate complete validated atoms and stco/co64 tables. Each adjusted
    chunk must already point inside an mdat payload. Unsupported fragmented
    late-moov layouts fail explicitly instead of guessing offsets.
    """
    _require(type(data) is bytes and 0<len(data)<=MAX_VIDEO_BYTES,'video_size_limit')
    atoms=list(_atoms(data))
    _require(bool(atoms) and atoms[0][2]==b'ftyp','video_container_invalid')
    moov=[item for item in atoms if item[2]==b'moov']
    media=[item for item in atoms if item[2]==b'mdat']
    _require(len(moov)==1 and bool(media),'video_container_invalid')
    old,size,_,header=moov[0];insert=media[0][0]
    if old<insert:return data
    _require(not any(item[2] in {b'moof',b'mfra',b'sidx',b'ssix'} for item in atoms),
             'video_container_unsupported')
    updated=bytearray(data[old:old+size]);tables=0;visited=0;chunk_offsets=0
    ranges=[(offset+head,offset+length) for offset,length,_,head in media]
    # Top-level atoms are already ordered and disjoint. Binary search avoids
    # multiplying every chunk offset by every attacker-controlled mdat atom.
    starts=[begin for begin,_ in ranges]
    allowed_paths={(b'moov',b'trak',b'mdia',b'minf',b'stbl')}
    containers={b'moov',b'trak',b'mdia',b'minf',b'stbl'}
    def adjust(start,end,path,depth=0):
        nonlocal tables,visited,chunk_offsets
        _require(depth<=8,'video_container_invalid')
        for at,length,kind,head in _atoms(updated,start,end):
            visited+=1
            _require(visited<=4096,'video_container_invalid')
            if kind in containers:
                adjust(at+head,at+length,path+(kind,),depth+1)
            elif kind in {b'stco',b'co64'}:
                _require(path in allowed_paths and length>=head+8,'video_container_invalid')
                _require(updated[at+head:at+head+4]==b'\0\0\0\0','video_container_unsupported')
                count=struct.unpack_from('>I',updated,at+head+4)[0]
                width=4 if kind==b'stco' else 8;code='>I' if width==4 else '>Q'
                chunk_offsets+=count
                _require(chunk_offsets<=MAX_CHUNK_OFFSETS and length==head+8+count*width,'video_container_invalid')
                for index in range(count):
                    pos=at+head+8+index*width
                    offset=struct.unpack_from(code,updated,pos)[0]
                    region=bisect_right(starts,offset)-1
                    _require(region>=0 and offset<ranges[region][1],'video_container_invalid')
                    moved=offset+size if insert<=offset<old else offset
                    _require(moved<(1<<(8*width)),'video_container_invalid')
                    struct.pack_into(code,updated,pos,moved)
                tables+=1
    adjust(header,len(updated),(b'moov',))
    _require(tables>0,'video_container_unsupported')
    return data[:insert]+bytes(updated)+data[insert:old]+data[old+size:]


def _jpeg_dimensions(data):
    _require(type(data) is bytes and 0<len(data)<=MAX_FRAME_BYTES
             and data.startswith(b'\xff\xd8\xff') and data.endswith(b'\xff\xd9'), 'video_frame_invalid')
    position=2
    while position<len(data)-2:
        _require(data[position]==255,'video_frame_invalid')
        while position<len(data) and data[position]==255:position+=1
        _require(position<len(data),'video_frame_invalid')
        marker=data[position];position+=1
        _require(marker not in {0,0xd8,0xd9,0xda} and position+2<=len(data),'video_frame_invalid')
        size=int.from_bytes(data[position:position+2],'big')
        _require(size>=2 and position+size<=len(data),'video_frame_invalid')
        if marker in {0xc0,0xc1,0xc2}:
            _require(size>=8,'video_frame_invalid')
            height=int.from_bytes(data[position+3:position+5],'big')
            width=int.from_bytes(data[position+5:position+7],'big')
            _require(0<width<=512 and 0<height<=512,'video_frame_dimensions')
            return width,height
        position+=size
    raise VideoFramesRejected('video_frame_invalid')


async def extract_video_frames(data,*,max_bytes=MAX_VIDEO_BYTES,max_seconds=MAX_VIDEO_SECONDS,max_frames=MAX_FRAMES):
    _require(type(max_bytes) is int and 0<max_bytes<=MAX_VIDEO_BYTES
             and type(max_seconds) in (int,float) and math.isfinite(max_seconds) and 0<max_seconds<=MAX_VIDEO_SECONDS
             and type(max_frames) is int and 1<=max_frames<=MAX_FRAMES,'video_invalid_configuration')
    _require(type(data) is bytes and 0<len(data)<=max_bytes,'video_size_limit')
    from mp4_preparation import prepare_mp4_async
    from miniapp_voice import _process
    probe,decoder=shutil.which('ffprobe'),shutil.which('ffmpeg')
    _require(bool(probe and decoder),'video_decoder_unavailable')
    common=['-v','error','-max_alloc','16777216','-protocol_whitelist','pipe',
            '-probesize',str(max_bytes),'-analyzeduration','5000000','-f','mov',
            '-enable_drefs','0','-use_absolute_path','0','-i','pipe:0']
    try:
        async with asyncio.timeout(30), DECODER_SLOT:
            data=await prepare_mp4_async(data)
            raw=await _process(probe,[*common,'-show_entries',
                'stream=codec_type,codec_name,width,height:format=duration','-of','json'],data,maximum=8192,video_limits=True)
            metadata=json.loads(raw);streams=metadata['streams']
            _require(type(streams) is list and 1<=len(streams)<=2,'video_streams_invalid')
            videos=[item for item in streams if item['codec_type']=='video']
            audio=[item for item in streams if item['codec_type']=='audio']
            _require(len(videos)==1 and len(audio)<=1 and len(videos)+len(audio)==len(streams),'video_streams_invalid')
            stream=videos[0];width,height=stream['width'],stream['height']
            _require(stream['codec_name'] in {'h264','hevc','mpeg4','vp9','av1','mjpeg'},'video_codec_unsupported')
            _require(type(width) is int and type(height) is int and 0<width<=1920 and 0<height<=1920
                     and width*height<=1920*1080,'video_dimensions_limit')
            duration=float(metadata['format']['duration'])
            _require(math.isfinite(duration) and 0<duration<=max_seconds,'video_duration_limit')
            count=1 if duration<=1 else max_frames
            frames=[]
            for index in range(count):
                second=round(duration*index/count,3)
                jpeg=await _process(decoder,['-nostdin','-threads','1',*common,
                    '-ss',format(second,'.3f'),'-map','0:v:0','-frames:v','1','-an','-sn','-dn',
                    '-map_metadata','-1','-filter_threads','1','-vf',
                    "scale=w='min(512,iw)':h='min(512,ih)':force_original_aspect_ratio=decrease,setsar=1",
                    '-threads','1','-c:v','mjpeg','-q:v','5','-f','image2pipe','pipe:1'],data,maximum=MAX_FRAME_BYTES,video_limits=True)
                # Very sparse video can have no later frame at a seek position.
                if not jpeg and frames:continue
                _jpeg_dimensions(jpeg)
                frames.append(VideoFrame(second,jpeg))
            _require(bool(frames),'video_frame_missing')
            return VideoFrames(tuple(frames),duration,bool(audio))
    except asyncio.CancelledError:raise
    except VideoFramesRejected:raise
    except Exception:
        raise VideoFramesRejected('video_decode_failed') from None
