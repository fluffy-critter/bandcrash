""" Generate preview and sale versions of albums for itchio et al """
# pylint:disable=too-many-arguments,import-outside-toplevel,too-many-positional-arguments

import argparse
import base64
import collections
import concurrent.futures
import copy
import datetime
import functools
import importlib.metadata
import itertools
import json
import logging
import os
import os.path
import shutil
import subprocess
import typing

import PIL.Image

from . import cdda, encoding, images, util

LOGGER = logging.getLogger(__name__)

DIST_TARGETS = ('mp3', 'ogg', 'flac', 'preview')
ALL_TARGETS = ('mp3', 'ogg', 'flac', 'preview', 'cdda')


def wait_futures(futures):
    """ Waits for some futures to complete. If any exceptions happen, they propagate up. """
    for task in concurrent.futures.as_completed(futures):
        task.result()


class Bandcrash:
    """ wrapper for the bandcrash conversion process """

    def __init__(self, config):
        self.config = config
        self.ffmpeg = encoding.FFmpeg(config.ffmpeg_path)

    def process(self, album, pool, futures):
        """
        Process an album

        :param dict album: :doc:`Album metadata <metadata>`
        :param concurrent.Futures.Executor pool: The threadpool to submit tasks to
        :param dict futures: Pending tasks for a particular build phase; should be
            a :py:class:`collections.defaultdict(list)` or similar

        Each format has the following phases, each one depending on the previous:

        1. ``encode``: Encodes and tags the output files
        2. ``build``: Builds any extra files (e.g. the web player)
        3. ``clean``: Directory cleanup tasks

        And then these two phases are shared across formats but depend on ``clean``
        (and may run in parallel):

        1. ``butler``: Pushes the build to itch.io via the butler tool
        2. ``zip``: Builds the local .zip file for manual uploading

        When this function exits, the futures dict will be fully-populated with a
        mapping from each phase to a list of :py:class:`concurrent.futures.Future` for
        that phase.

        You can wait on each phase's list separately, or you can collapse it with e.g.:

        .. code-block:: python

            all_futures = list(itertools.chain(*futures.values()))
            concurrent.futures.wait(all_futures)

        """

        album = self.prepare_metadata(album)
        actions = self.get_actions(album)

        LOGGER.info("Starting encode with configuration: %s", self.config)
        LOGGER.info("Configured actions: %s", actions)

        protections: typing.Dict[str, typing.Set[str]
                                 ] = collections.defaultdict(set)

        targets = {target for target in ALL_TARGETS if target in actions}
        for target in targets:
            os.makedirs(os.path.join(
                self.config.output_dir, target), exist_ok=True)

        if not targets:
            LOGGER.warning("I was asked to do nothing, and nothing I shall do")

        self.ffmpeg.check_targets(targets)

        # PHASE 1: Encode
        self.encode_tracks(targets, album, protections, pool, futures)
        self.distribute_cover_art(targets, album, protections)

        if 'cdda' in targets:
            futures['cdda'] = cdda.encode(self.config,
                                          album,
                                          os.path.join(
                                              self.config.output_dir, 'cdda'),
                                          protections['cdda'],
                                          pool
                                          )

        if 'preview' in targets:
            futures['preview'].append(pool.submit(self.make_web_preview,
                                                  self.config.input_dir,
                                                  os.path.join(self.config.output_dir,
                                                               'preview'),
                                                  album, protections['preview'],
                                                  [*futures['preview']]))

        # PHASE 2: Clean
        if 'cleanup' in actions:
            for target in targets:
                futures[target].append(pool.submit(
                    clean_subdir, os.path.join(self.config.output_dir, target),
                    protections[target], [*futures[target]]))

        # PHASE 3: Distribution
        if 'butler' in actions:
            self.do_butler(targets, album, pool, futures)

        if 'zip' in actions:
            self.do_zip(targets, album, pool, futures)

    def prepare_metadata(self, album):
        """ Set up album-level metadata """
        album = copy.deepcopy(album)

        # Resolve album and track artwork
        if 'artwork' in album:
            album['artwork_path'] = os.path.join(
                self.config.input_dir, album['artwork'])

        for track in album['tracks']:
            if 'artwork' in track:
                track['artwork_path'] = os.path.join(
                    self.config.input_dir, track['artwork'])

            if 'lyrics' in track:
                track['lyrics'] = util.get_multiline_text(
                    track['lyrics'], self.config.input_dir)

        # apply the track and disc number metadata for multi-disc sets
        for track, track_num, disc_num in util.enumerate_tracks(album['tracks']):
            track['track_num'] = track_num
            if disc_num is not None:
                track['disc_num'] = disc_num
                album['num_discs'] = disc_num

        return album

    def get_runtime_config(self, attrname, album, dfl):
        """ Get the runtime confugration value for a config/album attribute """
        if getattr(self.config, attrname) is not None:
            return getattr(self.config, attrname)
        if album.get(attrname) is not None:
            return album[attrname]
        return dfl

    def get_actions(self, album):
        """ Get the set of actions to perform based on the runtiem configuration """
        actions = set()

        for action, dfl in (
            ('preview', True),
            ('mp3', True),
            ('ogg', True),
            ('flac', True),
            ('zip', False),
            ('cdda', False),
            ('butler', bool(album.get('butler_target'))),
            ('cleanup', True),
        ):
            attrname = f'do_{action}'
            if self.get_runtime_config(attrname, album, dfl):
                actions.add(action)

        return actions

    def distribute_cover_art(self, targets, album, protections):
        """ Put the cover.jpg into the appropriate distribution directories """
        if ('artwork_path' not in album or
            not self.config.cover_art_size or
                not self.config.cover_art_filename):
            return

        cover_image = images.generate_image(
            album['artwork_path'], self.config.cover_art_size)
        if (os.path.splitext(self.config.cover_art_filename)[1].casefold() in ('.png', '.webp')
                and 'A' in cover_image.mode):
            cover_image = cover_image.convert('RGBA')
        else:
            cover_image = cover_image.convert('RGB')

        for target in targets:
            if target != 'preview':
                LOGGER.debug("Saving image %s to target %s",
                             self.config.cover_art_filename, target)
                cover_image.save(os.path.join(self.config.output_dir,
                                 target, self.config.cover_art_filename))
                protections[target].add(self.config.cover_art_filename)

    def do_butler(self, targets, album, pool, futures):
        """ Schedule butler submissions """

        butler_target = self.get_runtime_config('butler_target', album, '')
        butler_prefix = self.get_runtime_config('butler_prefix', album, '')

        if not butler_target:
            LOGGER.debug("butler_target not set")
            return

        for target in DIST_TARGETS:
            if target in targets:
                if target == 'preview':
                    butler_channel = 'html'
                else:
                    butler_channel = target
                butler_channel = f'{butler_target}/{butler_prefix}{butler_channel}'

                LOGGER.info("Scheduling butler upload to %s:%s for %s",
                            butler_target, butler_channel, target)
                futures['butler'].append(pool.submit(
                    self.submit_butler,
                    target,
                    butler_channel,
                    futures[target]))

    def do_zip(self, targets, album, pool, futures):
        """ Schedule zipfile creation """
        filename_parts = [album.get(field)
                          for field in ('artist', 'title')
                          if album.get(field)]

        for target in DIST_TARGETS:
            if target in targets:
                fname = os.path.join(self.config.output_dir,
                                     util.slugify_filename(
                                         ' - '.join([*filename_parts, target])))
                futures['zip'].append(pool.submit(
                    self.make_zipfile,
                    os.path.join(self.config.output_dir, target),
                    fname,
                    futures[target])
                )

    def encode_tracks(self, targets, album, protections, pool, futures):
        """ run the track encode process """
        def enqueue(target, encode_func, *args, **kwargs):
            futures[target].append(pool.submit(
                encode_func, *args, **kwargs))

        # caches preview input file -> output filename
        preview_filemap: dict[str, str] = {}

        def out_path(target, fname, ext):
            basename = f'{fname}.{ext}'
            protections[target].add(basename)
            return os.path.join(self.config.output_dir, target, basename)

        for track in album['tracks']:
            base_filename = f'{track['track_num']:02d} '
            if 'disc_num' in track:
                base_filename = f'{track['disc_num']}-{base_filename}'

            if 'artist' in track:
                base_filename += f"{track['artist']} - "
            base_filename += track.get('title', '')
            base_filename = util.slugify_filename(base_filename)

            if track.get('filename'):
                input_filename = os.path.join(
                    self.config.input_dir, track['filename'])
            else:
                continue

            if 'artwork' in track:
                track['artwork_path'] = os.path.join(
                    self.config.input_dir, track['artwork'])

            # these targets use a uniform encoding setup
            for target, encode_func, encode_args in (
                ('mp3', self.encode_mp3, self.config.mp3_encoder_args),
                ('ogg', self.encode_ogg, self.config.ogg_encoder_args),
                ('flac', self.encode_flac, self.config.flac_encoder_args),
            ):
                if target in targets:
                    enqueue(target,
                            encode_func,
                            album, track,
                            input_filename,
                            out_path(target, base_filename, target),
                            encode_args,
                            cover_art=self.config.cover_art_size)

            # preview is different because it generates the filename at encode time and has
            # limited metadata
            if 'preview' in targets and not track.get('hidden') and track.get('preview', True):
                enqueue('preview',
                        self.encode_preview,
                        album, track,
                        input_filename,
                        os.path.join(self.config.output_dir, 'preview'),
                        self.config.preview_encoder_args,
                        preview_filemap,
                        protections['preview'])

    def encode_mp3(self, album, track, in_path, out_path, encode_args, cover_art):
        """ Encode a track as mp3

        :param dict album: Album metadata
        :param dict track: Track metadata
        :param str in_path: Input file path
        :param str out_path: Output file path
        :param str encode_args: Arguments to pass along to FFmpeg
        :param str cover_art: Artwork rendition size

        :returns: output path
        """
        from mutagen import id3

        self.ffmpeg.convert(in_path, out_path, encode_args)

        art_tags = None
        if cover_art:
            def make_apic(img, picture_type, desc):
                return id3.APIC(id3.Encoding.UTF8, 'image/jpeg',
                                picture_type, desc,
                                images.make_blob(img, ext='jpeg'))

            art_tags = images.generate_art_tags(
                album, track, cover_art, make_apic)
            if art_tags:
                LOGGER.info("%s: Got art tags of size %d",
                            out_path, len(art_tags))

        encoding.tag_mp3(out_path, {
            id3.TYER: str(album['year']) if 'year' in album else None,
            id3.TALB: album.get('title'),

            id3.TPE1: track.get('artist', album.get('artist')),
            id3.TPE2: album.get('artist'),
            id3.TOPE: track.get('cover_of', album.get('cover_of')),

            id3.TRCK: str(track['track_num']),
            id3.TPOS: f"{track['disc_num']/album['num_discs']}" if 'disc_num' in track else None,
            id3.TIT1: track.get('group'),
            id3.TIT2: track.get('title'),

            id3.TCON: track.get('genre', album.get('genre')),
            id3.TCOM: track.get('composer', album.get('composer')),
            id3.USLT: util.strip_markdown(track.get('lyrics')),

            id3.COMM: track.get('comment'),
        }, art_tags=art_tags)

    def encode_ogg(self, album, track, in_path, out_path, encode_args, cover_art):
        """ Encode a track as ogg vorbis """
        from mutagen import oggvorbis

        self.ffmpeg.convert(in_path, out_path, encode_args)

        tags = oggvorbis.OggVorbis(out_path)
        encoding.tag_vorbis(tags, album, track)

        if cover_art:
            def make_ogg_picture(img, picture_type, desc):
                picture_data = encoding.make_flac_picture(
                    img, picture_type, desc).write()
                return base64.b64encode(picture_data).decode('ascii')

            tags['metadata_block_picture'] = images.generate_art_tags(
                album, track, cover_art, make_ogg_picture)

        tags.save()

        LOGGER.info("Finished writing %s", out_path)

    def encode_flac(self, album, track, in_path, out_path, encode_args, cover_art):
        """ Encode a track as ogg vorbis """
        from mutagen import flac

        self.ffmpeg.convert(in_path, out_path, encode_args)

        tags = flac.FLAC(out_path)
        encoding.tag_vorbis(tags.tags, album, track)

        tags.clear_pictures()

        if cover_art:
            for picture in images.generate_art_tags(album, track, cover_art,
                                                    encoding.make_flac_picture):
                tags.add_picture(picture)
            LOGGER.debug("%s pictures=%s", out_path, tags.pictures)

        tags.save(deleteid3=True)

        tags = flac.FLAC(out_path)
        LOGGER.debug("reload %s pictures=%s", out_path, tags.pictures)

        LOGGER.info("Finished writing %s", out_path)

    def encode_preview(self, album, track, in_path, out_dir, encode_args, filemap, protections):
        """ encode a preview mp3, which also requires generating a filename from md5,
            and doesn't need any tags et al
            """
        from mutagen import id3

        if in_path in filemap:
            # We've already generated a preview for this file, so we can fast-exit
            LOGGER.info("Already generated %s -> %s",
                        in_path, filemap[in_path])
            track['preview_mp3'] = filemap[in_path]
            return

        basename = util.file_md5(in_path)
        preview_fname = f'{basename}.mp3'
        filemap[in_path] = preview_fname

        LOGGER.info("Encoding preview %s -> %s", in_path, preview_fname)

        track['preview_mp3'] = preview_fname
        protections.add(preview_fname)

        outfile = os.path.join(out_dir, preview_fname)

        self.ffmpeg.convert(
            in_path, outfile, encode_args + ['-c:a', 'libmp3lame'])

        info_url = album.get("album_url", album.get("artist_url"))
        if info_url:
            comment = f"Get the full-quality version at {info_url}"
        else:
            comment = None

        encoding.tag_mp3(outfile, {
            id3.TALB: 'WEB PREVIEW',

            id3.TPE1: track.get('artist', album.get('artist', 'preview')),
            id3.TOPE: track.get('cover_of'),

            id3.TIT2: f"{track.get('title', '')} [WEB PREVIEW]",

            id3.COMM: comment
        })

    def make_web_preview(self, input_dir, output_dir, album, protections, futures):
        """ Generate the embedded preview player """
        LOGGER.info("Preview: Waiting for %s (%d tasks)",
                    output_dir, len(futures))
        wait_futures(futures)
        LOGGER.info("Preview: Building player in %s", output_dir)

        from .players import camptown
        player = camptown.Player(art_size=200, fullsize_art_size=1600)

        # lazy way to make camptown metadata (which is largely based on bandcrash metadata)
        album = copy.deepcopy(album)

        # filter out all hidden tracks
        album['tracks'] = [track for track in album['tracks']
                           if not track.get('hidden')]

        @functools.lru_cache()
        def gen_art_preview(in_path: str) -> typing.Dict[str, typing.Union[str, int]]:
            """ Generate web preview art for the given file

            :param str in_path: Input path of the source file
            :param str out_dir: Output directory

            :returns: tuple of the 1x and 2x renditions of the artwork
            """
            LOGGER.debug("generating preview art for %s", in_path)
            renditions = [(spec, *images.generate_rendition(in_path, output_dir, size))
                          for spec, size in player.art_rendition_sizes]

            _, _, width, height = renditions[0]
            return {
                "width": width,
                "height": height,

                **{size: path for size, path, _, _ in renditions}
            }

        def extract_protections(art_spec):
            """ given an artwork spec, extract the file protections """
            return set(art_spec[size] for size, _ in player.art_rendition_sizes)

        if 'artwork' in album:
            LOGGER.debug("album art")
            album['artwork_preview'] = gen_art_preview(
                os.path.join(input_dir, album['artwork']))
            protections |= extract_protections(album['artwork_preview'])
            LOGGER.debug("added preview protections %s",
                         album['artwork_preview'])

        for track in album['tracks']:
            if track.get('filename'):
                input_filename = os.path.join(input_dir, track['filename'])

                duration = self.ffmpeg.get_duration(input_filename)
                track['duration'] = duration
                track['duration_timestamp'] = util.seconds_to_timestamp(
                    duration)
                track['duration_datetime'] = util.seconds_to_datetime(duration)

            if 'artwork' in track:
                track['artwork_preview'] = gen_art_preview(
                    os.path.join(input_dir, track['artwork']))
                protections |= extract_protections(track['artwork_preview'])
                LOGGER.debug("added preview protections %s",
                             track['artwork_preview'])

        player.convert(input_dir, output_dir, album,
                       protections, version=util.get_version())

        LOGGER.info("Preview: Finished generating web preview at %s; protections=%s",
                    output_dir, protections)

    @functools.cached_property
    def butler_args(self):
        """ Get the runtime butler options """
        for item in self.config.butler_args:
            if item.startswith("--userversion"):
                return self.config.butler_args

        # no userversion was specified, so add one
        timestamp = datetime.datetime.now().strftime('%Y%m%d-%H%M%S')
        return self.config.butler_args + [f'--userversion={timestamp}']

    def submit_butler(self, target, channel, futures):
        """ Submit the directory to itch.io via butler """

        output_dir = os.path.join(self.config.output_dir, target)

        LOGGER.info("Butler: Waiting for %s (%d tasks)",
                    output_dir, len(futures))
        wait_futures(futures)

        LOGGER.info("Butler: pushing '%s' to channel '%s'",
                    output_dir, channel)
        try:
            result = subprocess.run([self.config.butler_path, 'push',
                                     *self.butler_args,
                                     output_dir, channel],
                                    stdin=subprocess.DEVNULL,
                                    capture_output=True,
                                    check=True,
                                    creationflags=getattr(
                subprocess, 'CREATE_NO_WINDOW', 0),
            )

            LOGGER.info("butler completed successfully: %s",
                        result.stdout.decode())
        except subprocess.CalledProcessError as err:
            if 'Please set BUTLER_API_KEY' in err.output.decode():
                raise RuntimeError("Butler login needed") from err
            raise RuntimeError(f'Butler error: {err.output}') from err

    @staticmethod
    def make_zipfile(input_dir, output_file, futures):
        """ Make a .zip archive for manual uploading """
        LOGGER.info("Zipfile: Waiting for %s (%d tasks)",
                    input_dir, len(futures))
        wait_futures(futures)

        LOGGER.info("Building %s.zip from directory %s",
                    output_file, input_dir)
        shutil.make_archive(output_file, 'zip', input_dir)


def clean_subdir(path: str, allowed: typing.Set[str], futures):
    """ Clean up a subdirectory of extraneous files """
    LOGGER.info("Cleanup: Waiting for %s (%d tasks)", path, len(futures))
    wait_futures(futures)
    LOGGER.info("Cleaning up directory %s", path)

    LOGGER.info("Allowed in %s: %s", path, allowed)
    for file in os.scandir(path):
        if file.name not in allowed:
            LOGGER.info("Removing extraneous file %s", file.path)
            if file.is_dir():
                shutil.rmtree(file)
            else:
                os.remove(file)


def process(config, album, pool, futures):
    """ Simple wrapper around the processing object """
    bc = Bandcrash(config)
    return bc.process(album, pool, futures)
