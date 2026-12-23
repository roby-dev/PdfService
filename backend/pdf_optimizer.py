import io
import logging

import pikepdf
from PIL import Image

MAX_IMAGE_SIDE = 2000
MAX_IMAGE_PIXELS = 40_000_000
JPEG_QUALITY = 75
MIN_IMAGE_SAVING = 0.10

SUPPORTED_COLORSPACES = {'/DeviceRGB', '/DeviceGray', '/CalRGB', '/CalGray', '/ICCBased'}

logger = logging.getLogger(__name__)


def optimize_pdf(content):
    """
    Devuelve el PDF con el menor tamaño obtenido, o el original si no se pudo reducir.
    """
    with pikepdf.Pdf.open(io.BytesIO(content)) as pdf:
        images = [obj for obj in pdf.objects if is_image(obj)]
        mask_ids = {image.SMask.objgen for image in images if is_image(image.get('/SMask'))}

        for image in images:
            if image.objgen not in mask_ids and is_recompressible(image):
                recompress_image(image)

        pdf.remove_unreferenced_resources()

        output = io.BytesIO()
        pdf.save(
            output,
            compress_streams=True,
            recompress_flate=True,
            object_stream_mode=pikepdf.ObjectStreamMode.generate,
        )

    optimized = output.getvalue()
    return optimized if len(optimized) < len(content) else content


def is_image(obj):
    """
    Indica si el objeto del PDF es una imagen.
    """
    return isinstance(obj, pikepdf.Stream) and obj.get('/Subtype') == pikepdf.Name.Image


def is_recompressible(image):
    """
    Indica si la imagen admite compresión JPEG sin alterar su color ni su transparencia.
    """
    if image.get('/ImageMask', False) or '/Decode' in image:
        return False
    if isinstance(image.get('/Mask'), pikepdf.Array):
        return False
    if is_image(image.get('/SMask')) and '/Matte' in image.SMask:
        return False
    if int(image.get('/BitsPerComponent', 0)) != 8:
        return False
    if colorspace_name(image) not in SUPPORTED_COLORSPACES:
        return False
    return int(image.Width) * int(image.Height) <= MAX_IMAGE_PIXELS


def colorspace_name(image):
    """
    Obtiene el nombre del espacio de color declarado por la imagen.
    """
    colorspace = image.get('/ColorSpace')
    if isinstance(colorspace, pikepdf.Array) and len(colorspace) > 0:
        colorspace = colorspace[0]
    return str(colorspace)


def recompress_image(image):
    """
    Reemplaza la imagen por una versión JPEG reducida cuando el ahorro es significativo.
    """
    try:
        picture = pikepdf.PdfImage(image).as_pil_image()
        if picture.mode not in ('RGB', 'L') or picture.size != (int(image.Width), int(image.Height)):
            return

        picture.thumbnail((MAX_IMAGE_SIDE, MAX_IMAGE_SIDE), Image.Resampling.LANCZOS)
        encoded = io.BytesIO()
        picture.save(encoded, format='JPEG', quality=JPEG_QUALITY, optimize=True)
    except Exception:
        logger.warning('Skipped an image that could not be recompressed', exc_info=True)
        return

    data = encoded.getvalue()
    if len(data) > len(image.read_raw_bytes()) * (1 - MIN_IMAGE_SAVING):
        return

    image.write(data, filter=pikepdf.Name.DCTDecode)
    image.Width, image.Height = picture.size
