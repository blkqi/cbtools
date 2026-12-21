import os
import sys
import tempfile
import subprocess
import multiprocessing

from pathlib import Path
from PIL import Image as PILImage
from cbtools import image
from cbtools.log import logger
from cbtools.core import ComicArchive, expand_paths
from cbtools.config import config
from cbtools.functools import partial, chain
from cbtools.constants import COMICINFO_XML_NAME
from cbtools.exceptions import MissingDependencyError, SubprocessError
from cbtools.stitch import join_spreads as _join_spreads


WAIFU2X_BIN = os.getenv('WAIFU2X_BIN', '/usr/bin/waifu2x-ncnn-vulkan')
WAIFU2X_MODEL = os.getenv('WAIFU2X_MODEL', '/usr/share/waifu2x-ncnn-vulkan/models-upconv_7_anime_style_art_rgb')
WAIFU2X_FALLBACK_TILE_SIZES = (200, 100)


# TODO move create / extract functionality to core

def _flatten_name(name):
    # TODO just rename the file completely with enumeration
    return Path(name).as_posix().replace('/', '__')


def _extract_all(cbx_path, src_path, flat=False):
    logger.info(f'Unpacking archive "{cbx_path}"')

    cfile = ComicArchive(cbx_path)

    for member in cfile.list():
        if flat:
            if member.is_dir():
                continue

            path = (src_path / _flatten_name(member.name))
        else:
            path = (src_path / member.name)

        with open(path, 'wb') as f:
            cfile.extract(member.name, f)


def _create_archive(out_path, src_path, dst_path):
    logger.info(f'Packing archive "{out_path}"')

    add_paths = [str(dst_path) + '/*']
    info_path = (src_path / COMICINFO_XML_NAME)
    if info_path.exists():
        add_paths = chain([info_path], add_paths)

    ComicArchive(out_path).create(*add_paths)

    logger.info(f'Created archive "{out_path}"')


def _output_filename(path, root=None):
    return (root or path.parent) / f'{path.stem}_{config["convert.suffix"]}{path.suffix}'


def _stage_upscale_inputs(src_path, input_path, dst_path):
    factor = config['image.upscale.factor']
    cutoff = config['image.upscale.cutoff']
    devdim = config['image.size']

    for path in src_path.iterdir():
        if path.name == COMICINFO_XML_NAME:
            continue

        imgdim = image.size(path)

        if not imgdim:
            logger.debug(f'skip: image not recognized: "{path.name}"')
            continue

        oriented_dim = imgdim[::-1] if imgdim[0] > imgdim[1] else imgdim
        if all(actual >= target for actual, target in zip(oriented_dim, devdim)):
            logger.info(f'skip upscale: image already meets target size: "{path.name}"')
            path.rename(dst_path / path.name)
        elif (factor * imgdim[1]) > (cutoff * devdim[1]):
            logger.debug(f'skip: image dimension exceeds cutoff: "{path.name}"')
            path.rename(dst_path / path.name)
        else:
            path.rename(input_path / path.name)


def _upscale_images(src_path, dst_path):
    logger.info('Upscaling image data')

    with tempfile.TemporaryDirectory(dir=src_path.parent) as tmp_dir:
        input_path = Path(tmp_dir)
        _stage_upscale_inputs(src_path, input_path, dst_path)

        if any(input_path.iterdir()):
            _upscale_staged(input_path, dst_path)


def _upscaled_path(path, dst_path):
    return dst_path / f'{path.stem}.{config["image.upscale.format"]}'


def _is_complete_image(path):
    try:
        with PILImage.open(path) as img:
            img.load()
        return True
    except Exception:
        return False


def _upscale_staged(input_path, dst_path):
    try:
        _run_upscaler(input_path, dst_path)
        return
    except SubprocessError as e:
        logger.warning(f'{e}; retrying unfinished images individually')

    for path in sorted(input_path.iterdir()):
        out_path = _upscaled_path(path, dst_path)
        if out_path.exists():
            if _is_complete_image(out_path):
                continue
            out_path.unlink()
        _upscale_single(path, out_path)


def _upscale_single(path, out_path):
    # waifu2x-ncnn-vulkan crashes on some exact image sizes depending on the tile size
    tile_sizes = dict.fromkeys([config['image.upscale.tile_size'], *WAIFU2X_FALLBACK_TILE_SIZES])

    for tile_size in tile_sizes:
        try:
            _run_upscaler(path, out_path, tile_size=tile_size)
            return
        except SubprocessError as e:
            logger.warning(f'{e}: "{path.name}" (tile size {tile_size})')
            out_path.unlink(missing_ok=True)

    logger.warning(f'skip upscale: waifu2x failed: "{path.name}"')
    path.rename(out_path.parent / path.name)


def _run_upscaler(src_path, dst_path, tile_size=None):
    if tile_size is None:
        tile_size = config['image.upscale.tile_size']

    cmd = [WAIFU2X_BIN,
           '-m', WAIFU2X_MODEL,
           '-i', str(src_path),
           '-o', str(dst_path),
           '-s', str(config['image.upscale.factor']),
           '-n', str(config['image.upscale.noise']),
           '-f', str(config['image.upscale.format']),
           '-g', str(config['image.upscale.gpu']),
           '-t', str(tile_size),
           '-j', str(config['image.upscale.thread_count'])]

    try:
        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    except FileNotFoundError:
        raise MissingDependencyError(f'waifu2x-ncnn-vulkan not found: {WAIFU2X_BIN}')

    if proc.returncode != 0:
        sys.stderr.write(proc.stdout.decode(errors='replace'))
        raise SubprocessError(f'waifu2x-ncnn-vulkan error code: {proc.returncode}')


def _convert_images(src_path, dst_path):
    logger.info('Converting image data')

    pool = multiprocessing.Pool(config['convert.jobs'])
    paths = (p for p in src_path.iterdir() if p.name != COMICINFO_XML_NAME)
    pool.map(partial(image.convert, root=dst_path), paths)


def convert(files, root, delete_source=False, join_spreads=False, spread_probability=None, model_name=None,
            *, force=False, **kwds):
    suffix = f'_{config["convert.suffix"]}'
    for cbx_path in expand_paths(files):
        if not force and cbx_path.stem.endswith(suffix):
            logger.warning(f'Skipping already-converted archive "{cbx_path}"; use --force to convert it again')
            continue

        with tempfile.TemporaryDirectory() as tmp_dir:

            out_path = _output_filename(cbx_path, root=root)

            if out_path.exists():
                logger.error(f'{out_path!s}: already exists')
                return 1

            tmp_path = Path(tmp_dir)
            (ext_path := (tmp_path / 'extract')).mkdir()
            (ups_path := (tmp_path / 'upscale')).mkdir()
            (cnv_path := (tmp_path / 'convert')).mkdir()

            _extract_all(cbx_path, ext_path, flat=True)
            _upscale_images(ext_path, ups_path)
            if join_spreads:
                kw = {}
                if spread_probability is not None:
                    kw['threshold'] = spread_probability
                if model_name is not None:
                    kw['model_name'] = model_name
                _join_spreads(ups_path, **kw)
            _convert_images(ups_path, cnv_path)
            _create_archive(out_path, ext_path, cnv_path)

        if delete_source:
            try:
                cbx_path.unlink()
                logger.info(f'Deleted source file "{cbx_path}"')
            except Exception as e:
                logger.warning(f'Failed to delete source file "{cbx_path}": {e}')
