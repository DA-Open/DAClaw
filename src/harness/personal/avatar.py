"""Validate and canonicalize account avatars before persisting them."""

from base64 import b64decode, b64encode
from binascii import Error as BinasciiError
from io import BytesIO

from PIL import Image, ImageOps

from ..contracts import InvalidRequest

_MAX_BYTES = 1024 * 1024
_FORMATS = {"data:image/png;base64": "PNG", "data:image/jpeg;base64": "JPEG", "data:image/webp;base64": "WEBP"}
AVATAR_DATA_LIMIT = max(map(len, _FORMATS)) + 1 + 4 * ((_MAX_BYTES + 2) // 3)


def normalize_avatar(data_url: str) -> str:
    header, separator, payload = data_url.partition(",")
    image_format = _FORMATS.get(header)
    message = "请选择 1 MB 以内的 PNG、JPEG 或 WebP 静态图片，像素总数不得超过 1200 万。"
    if not separator or image_format is None:
        raise InvalidRequest(message)
    try:
        data = b64decode(payload, validate=True)
        if not data or len(data) > _MAX_BYTES:
            raise InvalidRequest(message)
        with Image.open(BytesIO(data), formats=[image_format]) as image:
            if image.width * image.height > 12_000_000 or getattr(image, "n_frames", 1) != 1:
                raise InvalidRequest(message)
            cropped = ImageOps.fit(ImageOps.exif_transpose(image).convert("RGBA"), (128, 128))
        # Copy pixels into a fresh image to drop source metadata, including EXIF and text chunks.
        thumbnail = Image.new("RGBA", cropped.size)
        thumbnail.paste(cropped)
        with BytesIO() as output:
            thumbnail.save(output, format="PNG", optimize=True)
            encoded = b64encode(output.getvalue()).decode("ascii")
    except (BinasciiError, OSError, ValueError, SyntaxError, Image.DecompressionBombError) as error:
        raise InvalidRequest(message) from error
    return "data:image/png;base64," + encoded
