import zipfile
from xml.etree.ElementTree import ParseError

from defusedxml import ElementTree
from defusedxml.common import DefusedXmlException

from errors import InvalidDocumentError

OFFICE = '{urn:oasis:names:tc:opendocument:xmlns:office:1.0}'
TABLE = '{urn:oasis:names:tc:opendocument:xmlns:table:1.0}'
TEXT = '{urn:oasis:names:tc:opendocument:xmlns:text:1.0}'

MAX_CONTENT_SIZE = 50 * 1024 * 1024
MAX_CELLS = 1_000_000

INVALID_MESSAGE = 'El archivo .ods no es válido, está dañado o protegido con contraseña'
TOO_LARGE_MESSAGE = 'El archivo .ods tiene demasiadas celdas'


def ods_to_markdown(path):
    """
    Convierte cada hoja de un archivo ODS en una tabla Markdown.
    """
    spreadsheet = read_content(path).find(f'{OFFICE}body/{OFFICE}spreadsheet')
    if spreadsheet is None:
        raise InvalidDocumentError(INVALID_MESSAGE)

    return '\n\n'.join(render_sheet(sheet) for sheet in spreadsheet.findall(f'{TABLE}table'))


def read_content(path):
    """
    Lee el XML principal del archivo ODS.
    """
    try:
        with zipfile.ZipFile(path) as archive:
            if archive.getinfo('content.xml').file_size > MAX_CONTENT_SIZE:
                raise InvalidDocumentError(TOO_LARGE_MESSAGE)
            return ElementTree.fromstring(archive.read('content.xml'))
    except (zipfile.BadZipFile, KeyError, RuntimeError, ParseError, DefusedXmlException) as error:
        raise InvalidDocumentError(INVALID_MESSAGE) from error


def render_sheet(sheet):
    """
    Genera el título y la tabla Markdown de una hoja.
    """
    title = f'## {sheet.get(f"{TABLE}name", "")}'
    rows, width = read_rows(sheet)
    if not rows:
        return title

    lines = ['| ' + ' | '.join(row.get(column, '') for column in range(width)) + ' |' for row in rows]
    separator = '| ' + ' | '.join(['---'] * width) + ' |'
    return '\n'.join([title, lines[0], separator, *lines[1:]])


def read_rows(sheet):
    """
    Obtiene las filas con contenido y la cantidad de columnas de la hoja.
    """
    rows = []
    width = 0
    for row in sheet.iter(f'{TABLE}table-row'):
        cells = read_cells(row)
        if not cells:
            continue

        repeated = int(row.get(f'{TABLE}number-rows-repeated', 1))
        width = max(width, max(cells) + 1)
        if (len(rows) + repeated) * width > MAX_CELLS:
            raise InvalidDocumentError(TOO_LARGE_MESSAGE)
        rows.extend([cells] * repeated)
    return rows, width


def read_cells(row):
    """
    Obtiene las celdas con contenido de una fila según su columna.
    """
    cells = {}
    column = 0
    for cell in row:
        if cell.tag not in (f'{TABLE}table-cell', f'{TABLE}covered-table-cell'):
            continue

        repeated = int(cell.get(f'{TABLE}number-columns-repeated', 1))
        value = cell_value(cell)
        if value:
            if column + repeated > MAX_CELLS:
                raise InvalidDocumentError(TOO_LARGE_MESSAGE)
            cells.update(dict.fromkeys(range(column, column + repeated), value))
        column += repeated
    return cells


def cell_value(cell):
    """
    Obtiene el valor de una celda como texto Markdown.
    """
    value = cell.get(f'{OFFICE}value') or cell.get(f'{OFFICE}date-value')
    if value is None:
        value = '\n'.join(paragraph_text(paragraph) for paragraph in cell.findall(f'{TEXT}p'))
    return value.strip().replace('|', '\\|').replace('\n', '<br>')


def paragraph_text(element):
    """
    Obtiene el texto de un párrafo con sus espacios y saltos de línea.
    """
    parts = [element.text or '']
    for child in element:
        if child.tag == f'{TEXT}s':
            parts.append(' ' * min(int(child.get(f'{TEXT}c', 1)), 100))
        elif child.tag == f'{TEXT}tab':
            parts.append(' ')
        elif child.tag == f'{TEXT}line-break':
            parts.append('\n')
        else:
            parts.append(paragraph_text(child))
        parts.append(child.tail or '')
    return ''.join(parts)
