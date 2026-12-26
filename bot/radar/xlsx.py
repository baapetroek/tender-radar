"""Минимальный писатель .xlsx (zipfile + XML) без внешних библиотек — openpyxl на сервере нет.

Все текстовые ячейки — inline-строки, поэтому «=…», «+…», «@…» остаются текстом, а не формулами.
"""
import io, math, re, zipfile
from urllib.parse import quote, urlsplit
from xml.sax.saxutils import escape

_BAD_XML = re.compile('[^\t\n\r\x20-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]')
MAX_CELL = 32767    # предел Excel на ячейку (в единицах UTF-16, как и 31 знак названия листа)
MAX_URL = 2079      # предел Excel на адрес ссылки
_NS = 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'
_RNS = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
_PNS = 'http://schemas.openxmlformats.org/package/2006/relationships'
_CT = 'application/vnd.openxmlformats-officedocument.spreadsheetml.'
_HEAD = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'


def clean(s):
    """Убрать символы, недопустимые в XML."""
    return _BAD_XML.sub('', str(s))


def cut(s, n):
    """Не длиннее n единиц UTF-16 (так считает Excel); пару суррогатов не разрывает."""
    return s.encode('utf-16-le', 'ignore')[:2 * n].decode('utf-16-le', 'ignore')


def _text(s):
    s = cut(clean(s), MAX_CELL)
    s = re.sub(r'_(?=x[0-9A-Fa-f]{4}_)', '_x005F_', s)  # иначе Excel прочтёт «_x0041_» как символ
    return escape(s).replace('\r', '&#13;')


def _attr(s):
    return escape(clean(s), {'"': '&quot;'})


def sheet_names(names):
    """Имена листов по правилам Excel: до 31 знака, без []:*?/\\, без апострофа по краям, уникальные без учёта регистра."""
    used, out = {'history'}, []  # «History» Excel резервирует
    for n in names:
        base = re.sub(r'\s+', ' ', re.sub(r'[\[\]:*?/\\]', ' ', clean(n or ''))).strip()
        base = cut(base, 31).strip(" '") or 'Лист'
        name, i = base, 2
        while name.lower() in used:
            suffix = f' ({i})'
            name = cut(base, 31 - len(suffix)).rstrip() + suffix
            i += 1
        used.add(name.lower())
        out.append(name)
    return out


def col_letter(i):
    """0 -> A, 26 -> AA."""
    s = ''
    i += 1
    while i:
        i, r = divmod(i - 1, 26)
        s = chr(65 + r) + s
    return s


def _cell(ref, v, style=0):
    st = f' s="{style}"' if style else ''
    if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v):
        return f'<c r="{ref}" s="{style or 3}"><v>{v!r}</v></c>'
    if v is None or v == '':
        return ''
    return f'<c r="{ref}" t="inlineStr"{st}><is><t xml:space="preserve">{_text(v)}</t></is></c>'


def _link_target(v):
    """Адрес для гиперссылки или '' — тогда остаётся обычный текст (из-за плохой ссылки Excel не откроет книгу)."""
    s = str(v or '')
    if re.search(r'[\s\x00-\x1f\x7f-\x9f]', s) or clean(s) != s or s.count('#') > 1 or re.search(r'%(?![0-9A-Fa-f]{2})', s):
        return ''
    try:
        u = urlsplit(s)
        host = u.hostname
        u.port  # нечисловой порт — ValueError
    except ValueError:
        return ''
    if u.scheme.lower() not in ('http', 'https') or not host or '[' in u.netloc or ']' in u.netloc:
        return ''
    s = quote(s, safe=":/?#[]@!$&'()*+,;=%-._~")
    return s if len(s) <= MAX_URL else ''


def _sheet(headers, rows, widths, link_col):
    """-> (xml листа, xml связей или None)."""
    last = col_letter(len(headers) - 1) + str(len(rows) + 1)
    body = ['<row r="1">' + ''.join(_cell(f'{col_letter(c)}1', h, 1) for c, h in enumerate(headers)) + '</row>']
    links, rels = [], []
    for n, row in enumerate(rows, 2):
        cells = []
        for c, v in enumerate(row):
            ref = f'{col_letter(c)}{n}'
            url = _link_target(v) if c == link_col else ''
            if url:
                rid = f'rId{len(rels) + 1}'
                links.append(f'<hyperlink ref="{ref}" r:id="{rid}"/>')
                rels.append(f'<Relationship Id="{rid}" Type="{_RNS}/hyperlink" Target="{_attr(url)}" TargetMode="External"/>')
            cells.append(_cell(ref, v, 2 if url else 0))
        body.append(f'<row r="{n}">' + ''.join(cells) + '</row>')
    cols = ''.join(f'<col min="{i}" max="{i}" width="{w}" customWidth="1"/>' for i, w in enumerate(widths, 1))
    xml = (f'{_HEAD}<worksheet xmlns="{_NS}" xmlns:r="{_RNS}"><dimension ref="A1:{last}"/>'
           '<sheetViews><sheetView workbookViewId="0"><pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/>'
           '<selection pane="bottomLeft" activeCell="A2" sqref="A2"/></sheetView></sheetViews>'
           '<sheetFormatPr defaultRowHeight="15"/>' + (f'<cols>{cols}</cols>' if cols else '') +
           f'<sheetData>{"".join(body)}</sheetData><autoFilter ref="A1:{last}"/>'
           + (f'<hyperlinks>{"".join(links)}</hyperlinks>' if links else '') + '</worksheet>')
    rx = f'{_HEAD}<Relationships xmlns="{_PNS}">{"".join(rels)}</Relationships>' if rels else None
    return xml, rx


# стили: 0 обычный, 1 жирный заголовок, 2 ссылка, 3 число с разрядами
_STYLES = (f'{_HEAD}<styleSheet xmlns="{_NS}">'
           '<fonts count="3"><font><sz val="11"/><name val="Calibri"/></font><font><b/><sz val="11"/><name val="Calibri"/></font>'
           '<font><u/><sz val="11"/><color rgb="FF0563C1"/><name val="Calibri"/></font></fonts>'
           '<fills count="2"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill></fills>'
           '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
           '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
           '<cellXfs count="4"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
           '<xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1"/>'
           '<xf numFmtId="0" fontId="2" fillId="0" borderId="0" xfId="0" applyFont="1"/>'
           '<xf numFmtId="4" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1"/></cellXfs>'
           '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles></styleSheet>')


def workbook(sheets, headers, widths=(), link_col=None):
    """sheets — [(название, строки)] (минимум один лист); headers — заголовки, общие для листов. -> байты .xlsx."""
    names = sheet_names([n for n, _ in sheets])
    files, over, wb_sheets, wb_rels, defined = {}, [], [], [], []
    for i, ((_, rows), name) in enumerate(zip(sheets, names), 1):
        xml, rels = _sheet(headers, rows, widths, link_col)
        files[f'xl/worksheets/sheet{i}.xml'] = xml
        if rels:
            files[f'xl/worksheets/_rels/sheet{i}.xml.rels'] = rels
        over.append(f'<Override PartName="/xl/worksheets/sheet{i}.xml" ContentType="{_CT}worksheet+xml"/>')
        wb_sheets.append(f'<sheet name="{_attr(name)}" sheetId="{i}" r:id="rId{i}"/>')
        wb_rels.append(f'<Relationship Id="rId{i}" Type="{_RNS}/worksheet" Target="worksheets/sheet{i}.xml"/>')
        ref = "'" + name.replace("'", "''") + f"'!$A$1:${col_letter(len(headers) - 1)}${len(rows) + 1}"
        defined.append(f'<definedName name="_xlnm._FilterDatabase" localSheetId="{i - 1}" hidden="1">{escape(ref)}</definedName>')
    wb_rels.append(f'<Relationship Id="rId{len(sheets) + 1}" Type="{_RNS}/styles" Target="styles.xml"/>')
    files['[Content_Types].xml'] = (
        f'{_HEAD}<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        f'<Override PartName="/xl/workbook.xml" ContentType="{_CT}sheet.main+xml"/>'
        f'<Override PartName="/xl/styles.xml" ContentType="{_CT}styles+xml"/>' + ''.join(over) + '</Types>')
    files['_rels/.rels'] = (f'{_HEAD}<Relationships xmlns="{_PNS}"><Relationship Id="rId1" Type="{_RNS}/officeDocument" '
                            'Target="xl/workbook.xml"/></Relationships>')
    files['xl/workbook.xml'] = (f'{_HEAD}<workbook xmlns="{_NS}" xmlns:r="{_RNS}"><sheets>{"".join(wb_sheets)}</sheets>'
                                f'<definedNames>{"".join(defined)}</definedNames></workbook>')
    files['xl/_rels/workbook.xml.rels'] = f'{_HEAD}<Relationships xmlns="{_PNS}">{"".join(wb_rels)}</Relationships>'
    files['xl/styles.xml'] = _STYLES
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as z:
        for path, xml in files.items():
            z.writestr(path, xml.encode('utf-8', 'replace'))
    return buf.getvalue()
