import io
import json
import sys
import zipfile
from contextlib import contextmanager
from pathlib import Path

import pikepdf
import pytest
from PIL import Image, ImageChops, ImageStat

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import app as app_module


def make_pdf(pages=3):
    pdf = pikepdf.Pdf.new()
    for _ in range(pages):
        pdf.add_blank_page()
    stream = io.BytesIO()
    pdf.save(stream)
    pdf.close()
    stream.seek(0)
    return stream


def page_count(response):
    with pikepdf.Pdf.open(io.BytesIO(response.data)) as pdf:
        return len(pdf.pages)


@pytest.fixture
def client():
    app_module.ip_requests.clear()
    return app_module.app.test_client()


def post_merge_without_files(client, forwarded_for):
    return client.post('/api/merge', headers={'X-Forwarded-For': forwarded_for})


def test_rate_limit_cannot_be_bypassed_by_spoofing_forwarded_for(client):
    # nginx appends the real client last; anything before it is client-supplied.
    for i in range(15):
        assert post_merge_without_files(client, f'10.0.0.{i}, 203.0.113.1').status_code == 400

    response = post_merge_without_files(client, '10.0.0.99, 203.0.113.1')

    assert response.status_code == 429
    assert 'error' in response.get_json()


def test_rate_limit_is_tracked_per_real_client(client):
    for _ in range(15):
        post_merge_without_files(client, '203.0.113.1')

    assert post_merge_without_files(client, '203.0.113.1').status_code == 429
    assert post_merge_without_files(client, '203.0.113.2').status_code == 400


def test_rate_limiter_forgets_clients_whose_window_expired(client, monkeypatch):
    post_merge_without_files(client, '203.0.113.1')

    later = app_module.time.time() + 61
    monkeypatch.setattr(app_module.time, 'time', lambda: later)
    post_merge_without_files(client, '203.0.113.2')

    assert '203.0.113.1' not in app_module.ip_requests


def test_invalid_pdf_returns_400_without_internal_details(client):
    response = client.post('/api/merge', data={
        'files': [
            (io.BytesIO(b'not a pdf'), 'a.pdf'),
            (io.BytesIO(b'not a pdf'), 'b.pdf'),
        ],
    })

    assert response.status_code == 400
    assert response.get_json() == {
        'error': 'El archivo PDF no es válido, está dañado o protegido con contraseña'
    }


def test_unexpected_error_returns_500_without_internal_details(client, monkeypatch):
    def explode():
        raise RuntimeError('/secret/internal/path')

    files = [(make_pdf(), 'a.pdf'), (make_pdf(), 'b.pdf')]
    monkeypatch.setattr(app_module.pikepdf.Pdf, 'new', explode)

    response = client.post('/api/merge', data={'files': files})

    assert response.status_code == 500
    assert response.get_json() == {'error': 'No se pudo procesar el archivo'}


def test_delete_pages_ignores_duplicates_when_checking_all_pages(client):
    response = client.post('/api/delete-pages', data={
        'file': (make_pdf(3), 'a.pdf'),
        'pages': json.dumps([1, 1, 1]),
    })

    assert response.status_code == 200
    assert page_count(response) == 2


def test_delete_pages_still_rejects_deleting_every_page(client):
    response = client.post('/api/delete-pages', data={
        'file': (make_pdf(3), 'a.pdf'),
        'pages': json.dumps([1, 2, 3]),
    })

    assert response.status_code == 400
    assert response.get_json() == {'error': 'No se pueden eliminar todas las páginas'}


def test_oversized_request_returns_json_413(client, monkeypatch):
    monkeypatch.setitem(app_module.app.config, 'MAX_CONTENT_LENGTH', 1024)

    response = client.post('/api/merge', data={
        'files': [(io.BytesIO(b'x' * 2048), 'a.pdf')],
    })

    assert response.status_code == 413
    assert 'error' in response.get_json()


def test_merge_still_combines_pdfs(client):
    response = client.post('/api/merge', data={
        'files': [(make_pdf(2), 'a.pdf'), (make_pdf(3), 'b.pdf')],
    })

    assert response.status_code == 200
    assert page_count(response) == 5


def test_reorder_still_reorders_and_rotates(client):
    response = client.post('/api/reorder-rotate', data={
        'file': (make_pdf(2), 'a.pdf'),
        'order': json.dumps([2, 1]),
        'rotations': json.dumps({'2': 90}),
    })

    assert response.status_code == 200
    with pikepdf.Pdf.open(io.BytesIO(response.data)) as pdf:
        assert len(pdf.pages) == 2
        assert int(pdf.pages[0]['/Rotate']) == 90


def test_to_markdown_still_converts_csv(client):
    response = client.post('/api/to-markdown', data={
        'file': (io.BytesIO(b'name,age\nAna,30\n'), 'people.csv'),
    })

    assert response.status_code == 200
    body = response.get_json()
    assert body['filename'] == 'people.csv'
    assert 'Ana' in body['markdown']


def test_to_markdown_converts_doc_via_helper_and_preserves_filename(client, monkeypatch):
    captured = {}

    def fake_convert(doc_path, out_dir):
        captured['doc_path'] = doc_path
        converted = Path(out_dir) / 'converted.csv'
        converted.write_text('col1,col2\nHola,Doc\n', encoding='utf-8')
        return str(converted)

    monkeypatch.setattr(app_module, 'convert_doc_to_docx', fake_convert)

    response = client.post('/api/to-markdown', data={
        'file': (io.BytesIO(b'fake-doc-bytes'), 'INFORME.DOC'),
    })

    assert response.status_code == 200
    assert captured['doc_path'].endswith('.doc')
    body = response.get_json()
    assert body['filename'] == 'INFORME.DOC'
    assert 'Hola' in body['markdown']


def test_to_markdown_returns_400_when_doc_conversion_fails(client, monkeypatch):
    def fail_convert(_doc_path, _out_dir):
        raise app_module.InvalidDocumentError('El archivo .doc no es válido o no se pudo convertir')

    monkeypatch.setattr(app_module, 'convert_doc_to_docx', fail_convert)

    response = client.post('/api/to-markdown', data={
        'file': (io.BytesIO(b'corrupt-doc'), 'roto.doc'),
    })

    assert response.status_code == 400
    assert response.get_json() == {
        'error': 'El archivo .doc no es válido o no se pudo convertir'
    }


def noisy_image(size, mode='RGB'):
    small = Image.effect_noise((size[0] // 8, size[1] // 8), 60).convert(mode)
    return small.resize(size, Image.Resampling.BICUBIC)


def make_image_pdf(image, color_key=None):
    pdf = pikepdf.Pdf.new()
    page = pdf.add_blank_page(page_size=(595, 842))
    xobject = pdf.make_stream(image.tobytes())
    xobject.Type = pikepdf.Name.XObject
    xobject.Subtype = pikepdf.Name.Image
    xobject.Width, xobject.Height = image.size
    xobject.BitsPerComponent = 8
    xobject.ColorSpace = pikepdf.Name.DeviceGray if image.mode == 'L' else pikepdf.Name.DeviceRGB
    if color_key:
        xobject.Mask = pikepdf.Array(color_key)
    page.Resources = pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im0=xobject))
    page.Contents = pdf.make_stream(b'q 595 0 0 842 0 0 cm /Im0 Do Q')
    stream = io.BytesIO()
    pdf.save(stream)
    pdf.close()
    return stream.getvalue()


def post_optimize_many(client, files):
    return client.post('/api/optimize', data={
        'files': [(io.BytesIO(content), filename) for filename, content in files],
    })


def post_optimize(client, content, filename='a.pdf'):
    return post_optimize_many(client, [(filename, content)])


@contextmanager
def first_image(content):
    with pikepdf.Pdf.open(io.BytesIO(content)) as pdf:
        yield pdf.pages[0].Resources.XObject.Im0


@pytest.mark.parametrize('mode', ['RGB', 'L'])
def test_optimize_shrinks_and_downscales_large_images(client, mode):
    source = noisy_image((3000, 2400), mode)
    original = make_image_pdf(source)

    response = post_optimize(client, original)

    assert response.status_code == 200
    assert response.mimetype == 'application/pdf'
    assert len(response.data) < len(original) / 2
    assert page_count(response) == 1
    with first_image(response.data) as image:
        assert (int(image.Width), int(image.Height)) == (2000, 1600)
        decoded = pikepdf.PdfImage(image).as_pil_image()
    assert decoded.size == (2000, 1600)
    assert decoded.mode == mode
    difference = ImageChops.difference(decoded, source.resize(decoded.size, Image.Resampling.LANCZOS))
    assert max(ImageStat.Stat(difference).mean) < 5


def test_optimize_keeps_dimensions_of_small_images(client):
    response = post_optimize(client, make_image_pdf(noisy_image((800, 600))))

    assert response.status_code == 200
    with first_image(response.data) as image:
        assert (int(image.Width), int(image.Height)) == (800, 600)
        assert image.Filter == pikepdf.Name.DCTDecode


def test_optimize_never_returns_a_larger_file(client):
    optimized = post_optimize(client, make_image_pdf(noisy_image((800, 600)))).data

    response = post_optimize(client, optimized)

    assert response.status_code == 200
    assert response.data == optimized


def test_optimize_leaves_color_keyed_images_lossless(client):
    source = noisy_image((800, 600))
    response = post_optimize(client, make_image_pdf(source, color_key=[0, 5, 0, 5, 0, 5]))

    assert response.status_code == 200
    with first_image(response.data) as image:
        assert image.read_bytes() == source.tobytes()


def test_optimize_keeps_transparency_mask(client):
    mask_source = noisy_image((800, 600), 'L')
    holder = pikepdf.Pdf.open(io.BytesIO(make_image_pdf(noisy_image((2400, 1800)))))
    mask = holder.make_stream(mask_source.tobytes())
    mask.Type = pikepdf.Name.XObject
    mask.Subtype = pikepdf.Name.Image
    mask.Width, mask.Height = mask_source.size
    mask.BitsPerComponent = 8
    mask.ColorSpace = pikepdf.Name.DeviceGray
    holder.pages[0].Resources.XObject.Im0.SMask = mask
    stream = io.BytesIO()
    holder.save(stream)

    response = post_optimize(client, stream.getvalue())

    assert response.status_code == 200
    with first_image(response.data) as image:
        assert image.Filter == pikepdf.Name.DCTDecode
        assert image.SMask.read_bytes() == mask_source.tobytes()


def test_optimize_skips_images_that_cannot_be_decoded(client):
    pdf = pikepdf.Pdf.open(io.BytesIO(make_image_pdf(noisy_image((800, 600)))))
    pdf.pages[0].Resources.XObject.Im0.write(b'broken', filter=pikepdf.Name.DCTDecode)
    stream = io.BytesIO()
    pdf.save(stream)

    response = post_optimize(client, stream.getvalue())

    assert response.status_code == 200
    with first_image(response.data) as image:
        assert image.read_raw_bytes() == b'broken'


def test_optimize_requires_a_file(client):
    response = client.post('/api/optimize')

    assert response.status_code == 400
    assert response.get_json() == {'error': 'No se enviaron archivos'}


def test_optimize_rejects_files_over_the_size_limit(client):
    response = post_optimize(client, b'x' * (10 * 1024 * 1024 + 1), 'grande.pdf')

    assert response.status_code == 400
    assert response.get_json() == {'error': 'El archivo grande.pdf supera el límite de 10MB'}


def test_optimize_names_the_invalid_pdf(client):
    response = post_optimize_many(client, [
        ('bueno.pdf', make_pdf().getvalue()),
        ('roto.pdf', b'not a pdf'),
    ])

    assert response.status_code == 400
    assert response.get_json() == {
        'error': 'El archivo roto.pdf no es válido, está dañado o protegido con contraseña'
    }


def test_optimize_returns_a_zip_for_several_files(client):
    photo = make_image_pdf(noisy_image((800, 600)))

    response = post_optimize_many(client, [('foto.pdf', photo), ('texto.pdf', make_pdf(3).getvalue())])

    assert response.status_code == 200
    assert response.mimetype == 'application/zip'
    with zipfile.ZipFile(io.BytesIO(response.data)) as archive:
        assert archive.testzip() is None
        assert archive.namelist() == ['foto_optimizado.pdf', 'texto_optimizado.pdf']
        assert len(archive.read('foto_optimizado.pdf')) < len(photo) / 2
        with pikepdf.Pdf.open(io.BytesIO(archive.read('texto_optimizado.pdf'))) as pdf:
            assert len(pdf.pages) == 3


def test_optimize_keeps_every_file_when_names_repeat(client):
    files = [('a.pdf', make_pdf(1).getvalue()), ('A.pdf', make_pdf(2).getvalue()), ('a.pdf', make_pdf(3).getvalue())]

    response = post_optimize_many(client, files)

    with zipfile.ZipFile(io.BytesIO(response.data)) as archive:
        assert archive.namelist() == ['a_optimizado.pdf', 'A_optimizado (2).pdf', 'a_optimizado (3).pdf']


def test_optimize_drops_folders_from_zip_names(client):
    content = make_pdf().getvalue()

    response = post_optimize_many(client, [('../../x.pdf', content), ('carpeta/ñandú.pdf', content)])

    with zipfile.ZipFile(io.BytesIO(response.data)) as archive:
        assert archive.namelist() == ['x_optimizado.pdf', 'ñandú_optimizado.pdf']


def test_build_zip_drops_windows_folders():
    output = app_module.build_zip([('..\\..\\x.pdf', b'contenido')])

    with zipfile.ZipFile(output) as archive:
        assert archive.namelist() == ['x_optimizado.pdf']


def test_optimize_is_rate_limited(client):
    for _ in range(15):
        assert client.post('/api/optimize').status_code == 400

    assert client.post('/api/optimize').status_code == 429
