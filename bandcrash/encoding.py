""" File encoding functions """
import logging
import os.path
import re
import subprocess
import tempfile

import smartquote
from mutagen import flac, id3

from . import images, util

LOGGER = logging.getLogger(__name__)


class FFmpeg:
    """ Wrapper to FFmpeg """

    def __init__(self, ffmpeg_path):
        self.path = ffmpeg_path
        LOGGER.info("Using encoder at %s", ffmpeg_path)

    def check_targets(self, targets):
        """ Check to see if we can perform the encoding tasks """
        output = subprocess.run([self.path, '-version'], check=False, capture_output=True,
                                creationflags=getattr(
            subprocess, 'CREATE_NO_WINDOW', 0),
        ).stdout.decode()

        if 'mp3' in targets and 'libmp3lame' not in output:
            raise RuntimeError(
                "mp3 format requested but FFmpeg wasn't built with libmp3lame")

        if 'ogg' in targets and 'libvorbis' not in output:
            raise RuntimeError(
                "ogg format requested but FFmpeg wasn't built with libvorbis")

    def get_duration(self, infile):
        """ Get the duration of an audio file, in seconds """
        output = subprocess.run([self.path,
                                '-hide_banner',
                                 '-i', infile], check=False,
                                capture_output=True,
                                creationflags=getattr(
            subprocess, 'CREATE_NO_WINDOW', 0),
        )

        text = output.stderr.decode().splitlines()
        for line in text:
            if match := re.search(r'Duration: *([0-9.:]+)', line):
                total = 0.0
                for chunk in match.group(1).split(':'):
                    total = total*60 + float(chunk)
                return total
        return 0

    def convert(self, infile, outfile, args):
        """ Replace the destination only after the encoder succeeds

        :param str infile: Input file path
        :param str outfile: Output file path
        :param list[str] args: Additional arguments to pass to ffmpeg
        """

        if not os.path.isfile(infile):
            raise FileNotFoundError(
                f"Can't encode {outfile}: {infile} not found")

        if util.is_newer(infile, outfile):
            try:
                LOGGER.debug("Converting %s -> %s [%s]", infile, outfile, args)
                # Keep the extension for FFmpeg and stay on the destination filesystem.
                parent = os.path.dirname(os.path.abspath(outfile))
                with tempfile.TemporaryDirectory(dir=parent) as workdir:
                    staged = os.path.join(workdir, 'output' + os.path.splitext(outfile)[1])
                    subprocess.run(
                        [self.path, '-hide_banner', '-loglevel', 'error',
                         '-nostdin', '-i', infile, *args, '-y', staged],
                        check=True, capture_output=True,
                        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
                    )
                    os.replace(staged, outfile)
            except subprocess.CalledProcessError as err:
                detail = (err.stderr or err.stdout or b'').decode(errors='replace').strip()
                raise RuntimeError(
                    f'Error {err.returncode} encoding {outfile}: {detail}') from err
            except KeyboardInterrupt as err:
                raise RuntimeError(
                    f'User aborted while encoding {outfile}') from err


def tag_mp3(out_path, frames, *, art_tags=None):
    """ Set the id3 tags for an MP3 file """
    tags = id3.ID3()

    for frame, val in frames.items():
        if val:
            LOGGER.debug("%s: Setting %s to %s", out_path, frame.__name__, val)
            tags.setall(frame.__name__, [
                        frame(text=smartquote.substitute(val))])

    if art_tags:
        LOGGER.debug("%s: Adding %d artworks", out_path, len(art_tags))
        tags.setall('APIC', art_tags)

    tags.add(id3.TENC(text=f"bandcrash {util.get_version()}"))

    tags.save(out_path, v2_version=3)
    LOGGER.info("Finished writing %s", out_path)


def tag_vorbis(tags, album, track):
    """ Add a vorbis comment section to an ogg/flac file """
    frames = {
        'ARTIST': track.get('artist', album.get('artist')),
        'ALBUM': album.get('title'),
        'TITLE': track.get('title'),
        'TRACKNUMBER': str(track['track_num']),
        'DISCNUMBER': str(track['disc_num']) if 'disc_num' in track else None,
        'DISCTOTAL': str(album['num_discs']) if 'num_discs' in album else None,
        'GENRE': track.get('genre', album.get('genre')),
        'LYRICS': util.strip_markdown(track.get('lyrics')),
        'DESCRIPTION': track.get('comment'),
        'ENCODER': f'bandcrash {util.get_version()}',
    }
    if track.get('cover_of', album.get('cover_of')):
        # Covers are handled weirdly in Vorbiscomment; see https://dogphilosophy.net/?page_id=66
        frames.update({
            'ARTIST': track.get('cover_of', album.get('cover_of')),
            'PERFORMER': track.get('artist', album.get('artist'))
        })

    for frame, val in frames.items():
        if val:
            tags[frame] = smartquote.substitute(val)


def make_flac_picture(img, picture_type, desc):
    """ Given an image tag spec, generate a FLAC Picture element """
    pic = flac.Picture()
    pic.type = picture_type
    pic.desc = desc
    pic.width = img.width
    pic.height = img.height
    pic.mime = "image/jpeg"
    pic.data = images.make_blob(img, ext='jpeg')

    return pic
