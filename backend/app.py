from flask import Flask, request, send_file, jsonify
import pikepdf
import io
import json
import os
import subprocess
import tempfile
import threading
import time
import zipfile
from collections import defaultdict
from functools import wraps
from pathlib import Path, PureWindowsPath

from werkzeug.exceptions import RequestEntityTooLarge
from werkzeug.middleware.proxy_fix import ProxyFix

from errors import InvalidDocumentError
from pdf_optimizer import optimize_pdf

# In-memory rate limiter (15 requests per minute per IP for processing).
# State lives in one process, so gunicorn must run a single worker (see Dockerfile).
ip_requests = defaultdict(list)
ip_requests_lock = threading.Lock()

def limit_rate(limit=15, period=60):
    def decorator(f):
        @wraps(f)
        def wrapped(*args, **kwargs):
            ip = request.remote_addr
            now = time.time()

            with ip_requests_lock:
                # Drop expired timestamps, and clients left with none
                for key in list(ip_requests):
                    ip_requests[key] = [t for t in ip_requests[key] if now - t < period]
                    if not ip_requests[key]:
                        del ip_requests[key]

                if len(ip_requests[ip]) >= limit:
                    return jsonify({"error": "Demasiadas peticiones. Por favor, intenta de nuevo más tarde."}), 429

                ip_requests[ip].append(now)

            return f(*args, **kwargs)
        return wrapped
    return decorator

def is_file_too_large(file, max_size=10 * 1024 * 1024):
    file.seek(0, 2)
    size = file.tell()
    file.seek(0)
    return size > max_size

app = Flask(__name__)

# nginx is the only proxy in front of the app, so only its X-Forwarded-For entry is trusted.
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1)

app.config['MAX_CONTENT_LENGTH'] = 50 * 1024 * 1024


def convert_doc_to_docx(doc_path, out_dir):
    extension = Path(doc_path).suffix
    invalid_document = InvalidDocumentError(f'El archivo {extension} no es válido o no se pudo convertir')

    if extension == '.odt' and not zipfile.is_zipfile(doc_path):
        raise invalid_document

    profile_dir = Path(out_dir) / 'lo-profile'
    profile_dir.mkdir(exist_ok=True)

    result = subprocess.run(
        [
            'soffice',
            '--headless',
            '--nologo',
            '--nodefault',
            '--nofirststartwizard',
            f'-env:UserInstallation={profile_dir.as_uri()}',
            '--convert-to',
            'docx',
            '--outdir',
            out_dir,
            doc_path,
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    output_path = Path(out_dir) / f'{Path(doc_path).stem}.docx'
    if result.returncode != 0 or not output_path.is_file():
        raise invalid_document

    return str(output_path)


def optimize_upload(file):
    """
    Optimiza un PDF subido e identifica el archivo cuando no es válido.
    """
    try:
        return optimize_pdf(file.read())
    except (pikepdf.PdfError, pikepdf.PasswordError) as error:
        raise InvalidDocumentError(
            f'El archivo {file.filename} no es válido, está dañado o protegido con contraseña'
        ) from error


def build_zip(documents):
    """
    Empaqueta los PDF optimizados en un ZIP con nombres únicos.
    """
    output = io.BytesIO()
    used_names = set()

    with zipfile.ZipFile(output, 'w', zipfile.ZIP_STORED) as archive:
        for filename, content in documents:
            stem = PureWindowsPath(filename or 'documento.pdf').stem
            name = f'{stem}_optimizado.pdf'
            copy = 2
            while name.lower() in used_names:
                name = f'{stem}_optimizado ({copy}).pdf'
                copy += 1

            used_names.add(name.lower())
            archive.writestr(name, content)

    output.seek(0)
    return output


def processing_error(error):
    if isinstance(error, (pikepdf.PdfError, pikepdf.PasswordError)):
        return jsonify({"error": "El archivo PDF no es válido, está dañado o protegido con contraseña"}), 400
    if isinstance(error, InvalidDocumentError):
        return jsonify({"error": str(error)}), 400

    app.logger.exception("Failed to process request")
    return jsonify({"error": "No se pudo procesar el archivo"}), 500


@app.errorhandler(RequestEntityTooLarge)
def request_too_large(_error):
    return jsonify({"error": "La solicitud es demasiado grande"}), 413


@app.route('/api/health', methods=['GET'])
def health():
    return jsonify({"status": "ok"}), 200


@app.route('/api/merge', methods=['POST'])
@limit_rate(limit=15, period=60)
def merge_pdfs():
    if 'files' not in request.files:
        return jsonify({"error": "No se enviaron archivos"}), 400

    files = request.files.getlist('files')

    for file in files:
        if is_file_too_large(file):
            return jsonify({"error": f"El archivo {file.filename} supera el límite de 10MB"}), 400

    if len(files) < 2:
        return jsonify({"error": "Se requieren al menos 2 PDFs"}), 400

    try:
        output_stream = io.BytesIO()
        pdf_final = pikepdf.Pdf.new()
        sources = []

        for file in files:
            pdf_source = pikepdf.Pdf.open(file.stream)
            sources.append(pdf_source)
            pdf_final.pages.extend(pdf_source.pages)

        pdf_final.save(output_stream)
        pdf_final.close()
        for src in sources:
            src.close()

        output_stream.seek(0)

        return send_file(
            output_stream,
            as_attachment=True,
            download_name='unido.pdf',
            mimetype='application/pdf'
        )

    except Exception as e:
        return processing_error(e)


@app.route('/api/delete-pages', methods=['POST'])
@limit_rate(limit=15, period=60)
def delete_pages():
    if 'file' not in request.files:
        return jsonify({"error": "No se envió ningún archivo"}), 400

    file = request.files['file']
    if is_file_too_large(file):
        return jsonify({"error": f"El archivo {file.filename} supera el límite de 10MB"}), 400

    if 'pages' not in request.form:
        return jsonify({"error": "No se especificaron páginas a eliminar"}), 400

    file = request.files['file']

    try:
        pages_to_delete = json.loads(request.form['pages'])
    except (json.JSONDecodeError, ValueError):
        return jsonify({"error": "Formato inválido para las páginas"}), 400

    if not isinstance(pages_to_delete, list) or len(pages_to_delete) == 0:
        return jsonify({"error": "Debe especificar al menos una página a eliminar"}), 400

    try:
        pdf = pikepdf.Pdf.open(file.stream)
        total = len(pdf.pages)

        indices = sorted(set(p - 1 for p in pages_to_delete if 1 <= p <= total), reverse=True)

        if len(indices) >= total:
            pdf.close()
            return jsonify({"error": "No se pueden eliminar todas las páginas"}), 400

        for idx in indices:
            del pdf.pages[idx]

        output_stream = io.BytesIO()
        pdf.save(output_stream)
        pdf.close()
        output_stream.seek(0)

        return send_file(
            output_stream,
            as_attachment=True,
            download_name='editado.pdf',
            mimetype='application/pdf'
        )

    except Exception as e:
        return processing_error(e)


@app.route('/api/reorder-rotate', methods=['POST'])
@limit_rate(limit=15, period=60)
def reorder_rotate():
    if 'file' not in request.files:
        return jsonify({"error": "No se envió ningún archivo"}), 400

    file = request.files['file']
    if is_file_too_large(file):
        return jsonify({"error": f"El archivo {file.filename} supera el límite de 10MB"}), 400

    try:
        order = json.loads(request.form.get('order', '[]'))
        rotations = json.loads(request.form.get('rotations', '{}'))
    except (json.JSONDecodeError, ValueError):
        return jsonify({"error": "Formato inválido para orden o rotaciones"}), 400

    try:
        pdf = pikepdf.Pdf.open(file.stream)
        total = len(pdf.pages)

        if not order:
            order = list(range(1, total + 1))

        if any(p < 1 or p > total for p in order):
            pdf.close()
            return jsonify({"error": "Número de página fuera de rango"}), 400

        output_pdf = pikepdf.Pdf.new()

        for orig_page_num in order:
            output_pdf.pages.append(pdf.pages[orig_page_num - 1])

        for out_idx, orig_page_num in enumerate(order):
            additional = int(rotations.get(str(orig_page_num), 0))
            if additional != 0:
                out_page = output_pdf.pages[out_idx]
                existing = int(out_page.get('/Rotate', 0))
                out_page['/Rotate'] = (existing + additional) % 360

        output_stream = io.BytesIO()
        output_pdf.save(output_stream)
        output_pdf.close()
        pdf.close()
        output_stream.seek(0)

        return send_file(
            output_stream,
            as_attachment=True,
            download_name='reordenado.pdf',
            mimetype='application/pdf'
        )

    except Exception as e:
        return processing_error(e)


@app.route('/api/optimize', methods=['POST'])
@limit_rate(limit=15, period=60)
def optimize():
    if 'files' not in request.files:
        return jsonify({"error": "No se enviaron archivos"}), 400

    files = request.files.getlist('files')

    for file in files:
        if is_file_too_large(file):
            return jsonify({"error": f"El archivo {file.filename} supera el límite de 10MB"}), 400

    try:
        optimized = [(file.filename, optimize_upload(file)) for file in files]

        if len(optimized) == 1:
            return send_file(
                io.BytesIO(optimized[0][1]),
                as_attachment=True,
                download_name='optimizado.pdf',
                mimetype='application/pdf'
            )

        return send_file(
            build_zip(optimized),
            as_attachment=True,
            download_name='pdfs_optimizados.zip',
            mimetype='application/zip'
        )

    except Exception as e:
        return processing_error(e)


@app.route('/api/to-markdown', methods=['POST'])
@limit_rate(limit=15, period=60)
def to_markdown():
    if 'file' not in request.files:
        return jsonify({"error": "No se envió ningún archivo"}), 400

    file = request.files['file']
    if is_file_too_large(file):
        return jsonify({"error": f"El archivo {file.filename} supera el límite de 10MB"}), 400

    try:
        original_name = file.filename or 'document'
        _, ext = os.path.splitext(original_name)
        ext_lower = ext.lower()

        with tempfile.TemporaryDirectory() as tmp_dir:
            input_path = os.path.join(tmp_dir, f'input{ext_lower}')
            file.save(input_path)

            if ext_lower == '.ods':
                from ods_converter import ods_to_markdown

                markdown = ods_to_markdown(input_path)
            else:
                from markitdown import MarkItDown

                needs_docx = ext_lower in ('.doc', '.odt')
                target_path = convert_doc_to_docx(input_path, tmp_dir) if needs_docx else input_path
                markdown = MarkItDown().convert(target_path).text_content

        return jsonify({"markdown": markdown, "filename": original_name}), 200

    except Exception as e:
        return processing_error(e)


if __name__ == '__main__':
    app.run()
