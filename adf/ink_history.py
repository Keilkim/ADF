"""Reversible edits of XDF ink annotations, independent of PDF file size."""
from dataclasses import dataclass
import json
import re

import pymupdf

from .ink import PREFIX


_REFERENCES = re.compile(r'\[(?:\s*\d+\s+0\s+R)*\s*\]')
_ANNOTATION_KEYS = {
    'Type', 'Subtype', 'NM', 'RD', 'C', 'P', 'F', 'InkList', 'Rect', 'AP', 'BS',
    'Subj', 'CA', 'T', 'Contents', 'CreationDate', 'M',
}


def _references(page):
    doc = page.parent
    kind, value = doc.xref_get_key(page.xref, 'Annots')
    if kind == 'null':
        return []
    if kind == 'xref':
        value = doc.xref_object(int(value.split()[0]), compressed=True)
    if not _REFERENCES.fullmatch(value):
        return None
    return [int(xref) for xref in re.findall(r'(\d+)\s+0\s+R', value)]


def _set_references(page, refs):
    page.parent.xref_set_key(page.xref, 'Annots', '[' + ' '.join(f'{xref} 0 R' for xref in refs) + ']')
    # Multiple Python Page wrappers can share MuPDF's loaded page. Refresh its
    # annotation list in place so selection and painting see the same change.
    pymupdf.mupdf.pdf_sync_annots(pymupdf.mupdf.pdf_page_from_fz_page(page.this))


def _free(doc, xref):
    entry = pymupdf.mupdf.ll_pdf_get_xref_entry_no_null(pymupdf._as_pdf_document(doc).m_internal, xref)
    return entry.type in ('f', '\0')


def _reuse_xref(doc, xref):
    """Take back a number a snapshot restore released, else allocate one."""
    # Snapshots drop detached ink, so rebuilding it under fresh numbers would
    # lengthen the xref table on every undo/redo cycle across a page edit.
    if 0 < xref < doc.xref_length():
        return xref if _free(doc, xref) else doc.get_new_xref()
    while (fresh := doc.get_new_xref()) < xref:
        pass
    return fresh


def _document_identity(doc):
    identity = getattr(doc, '_adf_ink_identity', None)
    if identity is None:
        identity = doc._adf_ink_identity = object()
    return identity


@dataclass
class _InkObject:
    position: int
    xref: int
    appearance_xref: int
    document: object
    subject: str
    annotation: str
    appearance: str
    stream: bytes

    @classmethod
    def capture(cls, doc, xref, position):
        _, subject = doc.xref_get_key(xref, 'Subj')
        if not subject.startswith(PREFIX) or set(doc.xref_get_keys(xref)) - _ANNOTATION_KEYS:
            return None
        try:
            if not isinstance(json.loads(subject[len(PREFIX):]).get('uid'), str):
                return None
        except (ValueError, AttributeError):
            return None
        kind, appearance = doc.xref_get_key(xref, 'AP/N')
        if kind != 'xref':
            return None
        ap = int(appearance.split()[0])
        dictionary = doc.xref_object(ap, compressed=True)
        if not doc.xref_is_stream(ap) or re.search(r'\d+\s+\d+\s+R\b', dictionary):
            return None
        return cls(position, xref, ap, _document_identity(doc), subject,
                   doc.xref_object(xref, compressed=True), dictionary, doc.xref_stream(ap))

    @property
    def size(self):
        return 512 + 4 * (len(self.subject) + len(self.annotation) + len(self.appearance)) + len(self.stream)

    def attach(self, doc, page_xref):
        identity = _document_identity(doc)
        if self.document is identity and doc.xref_get_key(self.xref, 'Subj') == ('string', self.subject):
            return self.xref
        # A structural history restore can discard detached objects. Rebuild the
        # annotation and its self-contained appearance stream from the record.
        appearance = _reuse_xref(doc, self.appearance_xref)
        doc.update_object(appearance, self.appearance)
        doc.update_stream(appearance, self.stream)
        xref = _reuse_xref(doc, self.xref)
        doc.update_object(xref, self.annotation)
        doc.xref_set_key(xref, 'P', f'{page_xref} 0 R')
        doc.xref_set_key(xref, 'AP', f'<</N {appearance} 0 R>>')
        self.xref, self.appearance_xref, self.document = xref, appearance, identity
        return xref


@dataclass
class InkChange:
    page_index: int
    page_xref: int
    before: list
    after: list

    @property
    def size(self):
        return sum(obj.size for obj in self.before + self.after)

    def apply(self, doc, undo):
        page = doc[self.page_index]
        refs = _references(page)
        if page.xref != self.page_xref or refs is None:
            raise ValueError('필기 기록의 페이지를 찾을 수 없습니다.')
        original = refs[:]
        remove, add = (self.after, self.before) if undo else (self.before, self.after)
        for obj in reversed(remove):
            if obj.position >= len(refs) or doc.xref_get_key(refs[obj.position], 'Subj') != ('string', obj.subject):
                raise ValueError('되돌릴 필기 주석을 찾을 수 없습니다.')
            obj.xref = refs.pop(obj.position)
            kind, appearance = doc.xref_get_key(obj.xref, 'AP/N')
            if kind == 'xref':
                obj.appearance_xref = int(appearance.split()[0])
            obj.document = _document_identity(doc)
        for obj in add:
            refs.insert(obj.position, obj.attach(doc, page.xref))
        try:
            _set_references(page, refs)
        except BaseException:
            _set_references(page, original)
            raise


def edit_ink(page, updates):
    """Return a change and replacement xrefs or None for a complex PDF annotation."""
    # Import here so the same writer is used throughout the editor.
    from .ink import write_ink

    doc = page.parent
    refs = _references(page)
    if refs is None or any(xref is not None and xref not in refs for xref in updates):
        return None
    before = []
    for position, xref in enumerate(refs):
        if xref in updates:
            obj = _InkObject.capture(doc, xref, position)
            if obj is None:
                return None
            before.append(obj)
    after, result = [], {}
    try:
        for xref, data in updates.items():
            result[xref] = write_ink(page, **data) if data is not None else None
        new_refs = []
        for xref in [*refs, *([None] if None in updates else [])]:
            revised = result.get(xref, xref)
            if revised is not None:
                if xref in result:
                    obj = _InkObject.capture(doc, revised, len(new_refs))
                    if obj is None:
                        _set_references(page, refs)
                        return None
                    after.append(obj)
                new_refs.append(revised)
        _set_references(page, new_refs)
    except BaseException:
        # New ink is prepared while all originals still belong to the page.
        _set_references(page, refs)
        raise
    return InkChange(page.number, page.xref, before, after), result
