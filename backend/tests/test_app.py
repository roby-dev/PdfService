import io
import json
import shutil
import subprocess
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


def make_ods(tables):
    content = f"""<?xml version="1.0" encoding="UTF-8"?>
<office:document-content
    xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0"
    xmlns:table="urn:oasis:names:tc:opendocument:xmlns:table:1.0"
    xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0">
  <office:body><office:spreadsheet>{tables}</office:spreadsheet></office:body>
</office:document-content>"""
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, 'w', zipfile.ZIP_DEFLATED) as archive:
        archive.writestr('mimetype', 'application/vnd.oasis.opendocument.spreadsheet')
        archive.writestr('content.xml', content)
    return stream.getvalue()


def post_markdown(client, content, filename):
    return client.post('/api/to-markdown', data={'file': (io.BytesIO(content), filename)})


def text_cell(text, attributes=''):
    return f'<table:table-cell office:value-type="string" {attributes}><text:p>{text}</text:p></table:table-cell>'


def test_to_markdown_converts_every_ods_sheet(client):
    content = make_ods(f"""
        <table:table table:name="Ventas">
          <table:table-row>{text_cell('Producto')}{text_cell('Precio')}{text_cell('Fecha')}</table:table-row>
          <table:table-row>
            {text_cell('Ñandú')}
            <table:table-cell office:value-type="float" office:value="1234.5"><text:p>1.234,50</text:p></table:table-cell>
            <table:table-cell office:value-type="date" office:date-value="2026-12-23"><text:p>23/12/26</text:p></table:table-cell>
          </table:table-row>
        </table:table>
        <table:table table:name="Notas">
          <table:table-row>{text_cell('Hola')}</table:table-row>
        </table:table>""")

    response = post_markdown(client, content, 'LIBRO.ODS')

    assert response.status_code == 200
    assert response.get_json() == {
        'filename': 'LIBRO.ODS',
        'markdown': (
            '## Ventas\n'
            '| Producto | Precio | Fecha |\n'
            '| --- | --- | --- |\n'
            '| Ñandú | 1234.5 | 2026-12-23 |\n\n'
            '## Notas\n'
            '| Hola |\n'
            '| --- |'
        ),
    }


def test_to_markdown_ignores_the_empty_area_of_an_ods_sheet(client):
    content = make_ods(f"""
        <table:table table:name="Hoja1">
          <table:table-row>{text_cell('A')}<table:table-cell/>{text_cell('C')}<table:table-cell table:number-columns-repeated="16381"/></table:table-row>
          <table:table-row>{text_cell('x', 'table:number-columns-repeated="3"')}</table:table-row>
          <table:table-row table:number-rows-repeated="1048574"><table:table-cell table:number-columns-repeated="16384"/></table:table-row>
        </table:table>""")

    response = post_markdown(client, content, 'a.ods')

    assert response.get_json()['markdown'] == '## Hoja1\n| A |  | C |\n| --- | --- | --- |\n| x | x | x |'


def test_to_markdown_keeps_ods_cell_text_inside_its_cell(client):
    cell = (
        '<table:table-cell office:value-type="string">'
        '<office:annotation><text:p>comentario</text:p></office:annotation>'
        '<text:p>a|b<text:s text:c="2"/><text:span>c</text:span></text:p><text:p>d</text:p>'
        '</table:table-cell>'
    )
    content = make_ods(f'<table:table table:name="H"><table:table-row>{cell}</table:table-row></table:table>')

    response = post_markdown(client, content, 'a.ods')

    assert response.get_json()['markdown'] == '## H\n| a\\|b  c<br>d |\n| --- |'


def test_to_markdown_rejects_ods_that_expands_too_much(client):
    row = f'<table:table-row table:number-rows-repeated="1000000">{text_cell("x", "table:number-columns-repeated=\'16384\'")}</table:table-row>'

    response = post_markdown(client, make_ods(f'<table:table table:name="H">{row}</table:table>'), 'a.ods')

    assert response.status_code == 400
    assert response.get_json() == {'error': 'El archivo .ods tiene demasiadas celdas'}


@pytest.mark.parametrize('content', [b'not a zip', make_pdf().getvalue(), make_ods('<roto>')])
def test_to_markdown_rejects_invalid_ods(client, content):
    response = post_markdown(client, content, 'a.ods')

    assert response.status_code == 400
    assert response.get_json() == {
        'error': 'El archivo .ods no es válido, está dañado o protegido con contraseña'
    }


@pytest.mark.skipif(shutil.which('soffice') is None, reason='LibreOffice is not installed')
def test_to_markdown_converts_odt(client, tmp_path):
    source = tmp_path / 'informe.html'
    source.write_text('<meta charset="utf-8"><h1>Título</h1><p>Hola <b>Ñandú</b></p>', encoding='utf-8')
    subprocess.run(
        ['soffice', '--headless', f'-env:UserInstallation={(tmp_path / "profile").as_uri()}',
         '--infilter=HTML (StarWriter)', '--convert-to', 'odt:writer8', '--outdir', str(tmp_path), str(source)],
        check=True, capture_output=True, timeout=60,
    )

    response = post_markdown(client, (tmp_path / 'informe.odt').read_bytes(), 'INFORME.ODT')

    assert response.status_code == 200
    assert response.get_json()['filename'] == 'INFORME.ODT'
    assert '# Título' in response.get_json()['markdown']
    assert '**Ñandú**' in response.get_json()['markdown']


def test_to_markdown_rejects_invalid_odt(client):
    response = post_markdown(client, b'not an odt', 'roto.odt')

    assert response.status_code == 400
    assert response.get_json() == {'error': 'El archivo .odt no es válido o no se pudo convertir'}
