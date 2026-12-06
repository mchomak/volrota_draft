"""Validate and atomically store photographs beneath a trusted media volume."""
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
import os
from pathlib import Path
import tempfile
import warnings

from PIL import Image, UnidentifiedImageError

MAX_IMAGE_BYTES = 30 * 1024 * 1024
FORMATS = {'JPEG': 'image/jpeg', 'PNG': 'image/png', 'WEBP': 'image/webp', 'GIF': 'image/gif'}


class MediaError(ValueError):
    pass


class PhotoAccessError(MediaError):
    def __init__(self, status):
        if status not in ('auth_required', 'access_restricted'):
            raise ValueError('invalid access status')
        self.status = status
        self.downloaded = 0
        self.failed = 0
        super().__init__('VK photo access requires operator')


@dataclass(frozen=True)
class ImageDetails:
    size: int
    sha256: str
    content_type: str


def inspect_image(body, content_type, content_length=None):
    if not isinstance(body, bytes) or not 0 < len(body) <= MAX_IMAGE_BYTES:
        raise MediaError('image size invalid')
    if content_length is not None and content_length != len(body):
        raise MediaError('incomplete image response')
    mime = content_type.split(';', 1)[0].strip().lower()
    try:
        with warnings.catch_warnings():
            warnings.simplefilter('error', Image.DecompressionBombWarning)
            with Image.open(BytesIO(body)) as image:
                expected = FORMATS.get(image.format)
                image.verify()
            with Image.open(BytesIO(body)) as image:
                image.load()
    except (OSError, ValueError, UnidentifiedImageError, Image.DecompressionBombError,
            Image.DecompressionBombWarning) as exc:
        raise MediaError('invalid image') from exc
    if not expected or mime != expected:
        raise MediaError('unexpected image content type')
    return ImageDetails(len(body), sha256(body).hexdigest(), expected)


def media_path(root, post_id, media_id):
    if type(post_id) is not int or type(media_id) is not int or min(post_id, media_id) <= 0:
        raise MediaError('invalid database identity')
    root = Path(root)
    if root.is_symlink():
        raise MediaError('media root is a symlink')
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    root = root.resolve(strict=True)
    directory = root / str(post_id)
    if directory.is_symlink():
        raise MediaError('media directory is a symlink')
    directory.mkdir(mode=0o700, exist_ok=True)
    if directory.resolve(strict=True).parent != root:
        raise MediaError('media directory escapes root')
    destination = directory / str(media_id)
    if destination.is_symlink() or (destination.exists() and not destination.is_file()):
        raise MediaError('invalid destination')
    return root, destination


def store_image(root, post_id, media_id, body, details):
    if inspect_image(body, details.content_type, details.size) != details:
        raise MediaError('image does not match expected metadata')
    root, destination = media_path(root, post_id, media_id)
    if destination.exists():
        if destination.read_bytes() != body:
            raise MediaError('existing file differs; manual review required')
        return destination.relative_to(root).as_posix()
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=destination.parent, prefix='.photo-', delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(body)
            handle.flush()
            os.fsync(handle.fileno())
        # The directory belongs to the service; recheck before replacement.
        if destination.is_symlink() or destination.exists():
            raise MediaError('destination changed during download')
        os.replace(temporary, destination)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return destination.relative_to(root).as_posix()
