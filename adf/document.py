"""PDF editing and export, independent of the Qt user interface.

All page numbers are zero based. Rectangles use unrotated PyMuPDF page
coordinates; numbering margins alone are in millimetres. Source files are never
modified by an edit. Saving to an existing path is an explicit caller decision.
"""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
import hashlib
import io
import json
import math
import os
from pathlib import Path
import re
import shutil
import tempfile
from typing import Iterable, Iterator

import pymupdf

from .ink_history import InkChange, edit_ink
from .private_files import WorkingPdf, reserve_pdf_bytes, restrict_worker_directory


MM_TO_PT = 72 / 25.4
HISTORY_STEPS = 20
HISTORY_BYTES = 512 * 1024 * 1024
PAGE_FILE_SUFFIXES = {'.pdf', '.png', '.jpg', '.jpeg'}


def image_page_document(data):
    """Turn an image into a PDF page, respecting EXIF orientation and alpha."""
    from PIL import Image, ImageOps
    with Image.open(io.BytesIO(data)) as original:
        oriented = ImageOps.exif_transpose(original)
        if oriented.mode not in {'1', 'L', 'LA', 'P', 'RGB', 'RGBA', 'I', 'I;16'}:
            oriented = oriented.convert('RGB')
        with io.BytesIO() as buffer:
            oriented.save(buffer, format='PNG')
            pixels = buffer.getvalue()
        width, height = oriented.size
    # 96 px/in gives predictable page dimensions for screenshots and clipboard
    # images. Large images remain within PDF's supported page dimensions.
    scale = min(.75, 14400 / max(width, height))
    result = pymupdf.open()
    try:
        page = result.new_page(width=max(1, width * scale), height=max(1, height * scale))
        page.insert_image(page.rect, stream=pixels)
        return result
    except Exception:
        result.close()
        raise


def open_page_file(path, password=None):
    suffix = Path(path).suffix.lower()
    if suffix not in PAGE_FILE_SUFFIXES:
        raise ValueError('PDF, PNG, JPG 파일을 선택해 주세요.')
    if suffix == '.pdf':
        doc = _open_pdf(path, password)
        try:
            _require_permission(doc, pymupdf.PDF_PERM_COPY)
            return doc
        except Exception:
            doc.close()
            raise
    return image_page_document(Path(path).read_bytes())


class PasswordRequired(ValueError):
    """The PDF needs a valid opening password."""

    def __init__(self, path: str = "", incorrect: bool = False):
        self.path = path
        self.incorrect = incorrect
        super().__init__("암호가 맞지 않습니다." if incorrect else "PDF 암호를 입력해 주세요.")


def _open_pdf(source: str | Path | bytes | bytearray | memoryview, password: str | None = None,
              *, file_backed=False) -> pymupdf.Document:
    # Reading into memory releases the source file handle, allowing an atomic
    # replace on Windows while the document remains open in the application.
    # PyMuPDF reads a memoryview in place; bytes and bytearray it copies.
    in_memory = isinstance(source, (bytes, bytearray, memoryview))
    if file_backed:
        doc = pymupdf.open(str(source), filetype="pdf")
    else:
        data = source if in_memory else Path(source).read_bytes()
        doc = pymupdf.open(stream=data, filetype="pdf")
    try:
        if not doc.is_pdf:
            raise ValueError("표준 PDF 파일을 선택해 주세요.")
        auth = 0
        if doc.needs_pass or password is not None:
            auth = doc.authenticate(password or "")
            if not auth:
                raise PasswordRequired("" if in_memory else str(source), password is not None)
        if doc.page_count < 1:
            raise ValueError("페이지가 없는 PDF입니다.")
        doc._adf_password = password or ""
        doc._adf_owner_authenticated = bool(auth & 4)
        return doc
    except BaseException:
        doc.close()
        raise


def _hide_working_path(error: Exception, working: WorkingPdf, path) -> Exception:
    """A new error that names the person's file, not the private copy MuPDF opened."""
    return _hide_private_path(error, working.path, Path(working.directory.name).name, path)


def _hide_private_path(error: Exception, private: Path, folder: str, path) -> Exception:
    """A new error with `private` (a file in the private `folder`) replaced by `path`."""
    text = str(error)
    for form in (str(private).replace("\\", "\\\\"), str(private), private.as_posix()):
        text = text.replace(form, str(path))
    if folder in text:
        text = f"PDF를 열지 못했습니다: {Path(path).name}"
    try:
        return type(error)(text)
    except Exception:
        return RuntimeError(text)


def _allowed(doc: pymupdf.Document, permission: int) -> bool:
    return bool(getattr(doc, "_adf_owner_authenticated", False) or doc.permissions & permission)


def _require_permission(doc: pymupdf.Document, permission: int = pymupdf.PDF_PERM_MODIFY) -> None:
    if not _allowed(doc, permission):
        raise PermissionError("이 PDF는 소유자가 편집 또는 추출을 제한했습니다. 소유자 암호로 다시 열어 주세요.")


def _indices(values: Iterable[int], count: int) -> list[int]:
    result = list(values)
    if not result:
        raise ValueError("페이지를 한 개 이상 선택해 주세요.")
    if any(isinstance(i, bool) or not isinstance(i, int) or i < 0 or i >= count for i in result):
        raise ValueError(f"페이지는 1~{count} 범위 안에서 선택해 주세요.")
    if len(result) != len(set(result)):
        raise ValueError("같은 페이지가 중복 선택되었습니다.")
    return result


def _output_path(path: str | Path) -> Path:
    result = Path(path).expanduser().resolve()
    if result.suffix.lower() != ".pdf":
        raise ValueError("저장 파일의 확장자는 .pdf여야 합니다.")
    if not result.parent.is_dir():
        raise FileNotFoundError("저장할 폴더가 없습니다.")
    return result


def _atomic_save(doc: pymupdf.Document, path: str | Path, *, overwrite: bool) -> str:
    destination = _output_path(path)
    if not overwrite and destination.exists():
        raise FileExistsError(f"같은 이름의 파일이 이미 있습니다: {destination.name}")
    fd, temporary = tempfile.mkstemp(prefix=".adf-", suffix=".pdf", dir=destination.parent)
    os.close(fd)
    try:
        doc.save(temporary, garbage=4, deflate=True, use_objstms=1, encryption=pymupdf.PDF_ENCRYPT_KEEP)
        with open(temporary, "r+b") as stream:
            os.fsync(stream.fileno())
        if overwrite:
            os.replace(temporary, destination)
        else:
            # Hard linking a fully written sibling prevents a check/write race
            # from overwriting a concurrently created output on either OS.
            os.link(temporary, destination)
        return str(destination)
    finally:
        Path(temporary).unlink(missing_ok=True)


@contextmanager
def _copy_source(source, *, permission: int | None = None, folder=None) -> Iterator[pymupdf.Document]:
    if isinstance(source, PdfDocument):
        original = source._require_doc()
    elif isinstance(source, pymupdf.Document):
        original = source
    else:
        original = None
    working = None
    if original is not None:
        if permission is not None:
            _require_permission(original, permission)
        # A private file, not tobytes(): a large document opened from a working
        # copy would otherwise cost its whole size again in RAM.
        working = WorkingPdf(folder)
        try:
            original.save(str(working.path), garbage=1, encryption=pymupdf.PDF_ENCRYPT_KEEP)
            doc = _open_pdf(working.path, getattr(original, "_adf_password", ""), file_backed=True)
        except BaseException:
            working.close()
            raise
        doc._adf_owner_authenticated = getattr(original, "_adf_owner_authenticated", False)
    else:
        doc = _open_pdf(source)
    try:
        if permission is not None:
            _require_permission(doc, permission)
        yield doc
    finally:
        doc.close()
        if working is not None:
            working.close()


@dataclass
class _Snapshot:
    path: Path
    state: int
    size: int


@dataclass
class _InkStep:
    change: InkChange
    before: int
    after: int

    @property
    def size(self):
        return self.change.size


class PdfDocument:
    """Editable document with transactional changes and bounded history."""

    def __init__(self):
        self.doc: pymupdf.Document | None = None
        self.path: str | None = None
        self.revision = 0
        self._state = 0
        self._saved_state = 0
        self._serial = 0
        self._undo: list[_Snapshot | _InkStep] = []
        self._redo: list[_Snapshot | _InkStep] = []
        self._history_dir: tempfile.TemporaryDirectory | None = None
        self._page_sizes = {}
        self._page_sizes_revision = -1
        self.opening_preview = None
        # The buffer MuPDF reads in place after open_bytes; never resized.
        self._stream: bytearray | None = None
        self._read_reservation = None
        self._working_pdf: WorkingPdf | None = None

    @property
    def page_count(self) -> int:
        return self.doc.page_count if self.doc is not None else 0

    @property
    def dirty(self) -> bool:
        return self.doc is not None and self._state != self._saved_state

    @property
    def can_undo(self) -> bool:
        return bool(self._undo)

    @property
    def can_redo(self) -> bool:
        return bool(self._redo)

    @property
    def editable(self) -> bool:
        return self.doc is not None and _allowed(self.doc, pymupdf.PDF_PERM_MODIFY)

    @property
    def permissions(self) -> int:
        return self.doc.permissions if self.doc is not None else 0

    def _require_doc(self) -> pymupdf.Document:
        if self.doc is None or self.doc.is_closed:
            raise ValueError("먼저 PDF 파일을 열어 주세요.")
        return self.doc

    def open(self, path: str | Path, password: str | None = None) -> None:
        new_doc = _open_pdf(path, password)
        self.close()
        self.doc = new_doc
        self.path = str(Path(path).expanduser().resolve())
        self._state = self._saved_state = self._serial = 0
        self.revision += 1

    def open_prepared(self, data, path, password, sizes):
        """Adopt the bytes checked by the loader; retain original permissions."""
        new_doc = _open_pdf(data, password)
        if len(sizes) != new_doc.page_count:
            new_doc.close()
            raise ValueError('준비한 페이지 정보와 PDF가 일치하지 않습니다.')
        self.close()
        self.doc = new_doc
        self.path = str(Path(path).resolve())
        self._state = self._saved_state = self._serial = 0
        self.revision += 1
        self._page_sizes = {i: tuple(size) for i, size in enumerate(sizes)}
        self._page_sizes_revision = self.revision

    def open_bytes(self, data: bytearray, path, password=None) -> None:
        """Adopt bytes read by the loader without copying them.

        MuPDF reads `data` through a memoryview for as long as the document is
        open, so the buffer is kept here and must not be resized. Page sizes
        stay lazy; page_size measures each page on first use.
        """
        try:
            new_doc = _open_pdf(memoryview(data), password)
        except PasswordRequired as error:
            error.path = str(path)
            raise
        self.close()
        self.doc = new_doc
        self._stream = data
        self.path = str(Path(path).expanduser().resolve())
        self._state = self._saved_state = self._serial = 0
        self.revision += 1

    def open_working_pdf(self, working, path, password=None):
        """Adopt an application-owned copy without reading it into Python memory."""
        failure = None
        try:
            doc = _open_pdf(working.path, password, file_backed=True)
        except PasswordRequired as error:
            error.path = str(path)
            raise
        except Exception as error:
            failure = _hide_working_path(error, working, path)
        if failure is not None:
            # Raised outside the handler: MuPDF's chained error keeps the
            # working copy open, so it could not be removed or reused.
            raise failure
        self.close()
        self.doc = doc
        self._working_pdf = working
        self.path = str(Path(path).expanduser().resolve())
        self._state = self._saved_state = self._serial = 0
        self.revision += 1

    def page_size(self, index):
        if self._page_sizes_revision != self.revision:
            self._page_sizes.clear()
            self._page_sizes_revision = self.revision
        if index not in self._page_sizes:
            rect = self._require_doc()[index].rect
            self._page_sizes[index] = (rect.width, rect.height)
        return self._page_sizes[index]

    def close(self) -> None:
        if self.doc is not None:
            self.doc.close()
            self.doc.stream = None
            self.doc = None
        self._release_input()
        self.path = None
        self._undo.clear()
        self._redo.clear()
        if self._history_dir is not None:
            self._history_dir.cleanup()
            self._history_dir = None
        self._state = self._saved_state = 0
        self.revision += 1
        self._page_sizes.clear()
        self.opening_preview = None

    def _release_input(self):
        self._stream = None
        self._read_reservation = None
        if self._working_pdf is not None:
            self._working_pdf.close()
            self._working_pdf = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def _snapshot(self) -> _Snapshot:
        if self._history_dir is None:
            self._history_dir = tempfile.TemporaryDirectory(prefix="adf-history-")
        fd, path = tempfile.mkstemp(suffix=".pdf", dir=self._history_dir.name)
        os.close(fd)
        try:
            # Discard unreachable objects without renumbering live xrefs. Some
            # PDFs retain malformed, unused dictionaries that the default save
            # tries to serialize, failing before the next edit can begin.
            self.write_snapshot(path, deflate=True)
            return _Snapshot(Path(path), self._state, Path(path).stat().st_size)
        except BaseException:
            Path(path).unlink(missing_ok=True)
            raise

    def _restore(self, snapshot: _Snapshot) -> None:
        original = self._require_doc()
        password = getattr(original, "_adf_password", "")
        working = None
        reservation = None if self._working_pdf is not None else reserve_pdf_bytes(snapshot.size)
        if reservation is None:
            working = WorkingPdf()
            failure = None
            try:
                shutil.copyfile(snapshot.path, working.path)
                replacement = _open_pdf(working.path, password, file_backed=True)
            except PasswordRequired as error:
                error.path = self.path or ""
                failure = error
            except Exception as error:
                # Errors name the person's file, never the private copy.
                failure = _hide_working_path(error, working, self.path or working.path.name)
            except BaseException:
                working.close()
                raise
            if failure is not None:
                # Raised outside the handler, as in open_working_pdf: MuPDF's
                # chained error would keep the working copy open.
                working.close()
                raise failure
        else:
            failure = None
            try:
                replacement = _open_pdf(snapshot.path, password)
            except PasswordRequired as error:
                error.path = self.path or ""
                raise
            except Exception as error:
                # A missing or unreadable snapshot must not name the private
                # history folder either.
                failure = _hide_private_path(
                    error, snapshot.path, snapshot.path.parent.name, self.path or snapshot.path.name)
            if failure is not None:
                raise failure
        replacement._adf_owner_authenticated = getattr(original, "_adf_owner_authenticated", False)
        self.doc = replacement
        original.close()
        original.stream = None
        self._release_input()
        self._working_pdf = working
        self._read_reservation = reservation
        self._state = snapshot.state

    def _trim_history(self) -> None:
        while len(self._undo) > HISTORY_STEPS or (
            len(self._undo) > 1 and sum(s.size for s in self._undo + self._redo) > HISTORY_BYTES
        ):
            self._discard_history(self._undo.pop(0))

    @staticmethod
    def _discard_history(entry):
        if isinstance(entry, _Snapshot):
            entry.path.unlink(missing_ok=True)

    def _record_edit(self, entry):
        self._undo.append(entry)
        for item in self._redo:
            self._discard_history(item)
        self._redo.clear()
        self._serial += 1
        self._state = self._serial
        self.revision += 1
        self._trim_history()

    @contextmanager
    def _edit(self):
        _require_permission(self._require_doc())
        before = self._snapshot()
        try:
            yield self.doc
        except BaseException:
            self._restore(before)
            before.path.unlink(missing_ok=True)
            raise
        else:
            self._record_edit(before)

    def _move_history(self, source, destination, undo):
        if not source:
            return False
        entry = source[-1]
        if isinstance(entry, _InkStep):
            entry.change.apply(self._require_doc(), undo)
            self._state = entry.before if undo else entry.after
            current = entry
        else:
            current = self._snapshot()
            try:
                self._restore(entry)
            except BaseException:
                self._discard_history(current)
                raise
            self._discard_history(entry)
        source.pop()
        destination.append(current)
        self.revision += 1
        if not undo:
            self._trim_history()
        return True

    def undo(self) -> bool:
        return self._move_history(self._undo, self._redo, undo=True)

    def redo(self) -> bool:
        return self._move_history(self._redo, self._undo, undo=False)

    def save(self, path: str | Path) -> str:
        """Atomically save to the destination explicitly selected by the user."""
        with _copy_source(self) as output:
            output.subset_fonts()
            saved = _atomic_save(output, path, overwrite=True)
        self.path = saved
        self._saved_state = self._state
        return saved

    def add_ink(self, page_index, paths, color, width, kind='pencil', pressures=None):
        _indices([page_index], self.page_count)
        if not math.isfinite(width) or not .2 <= width <= 12:
            raise ValueError('펜 굵기는 0.2~12.0 pt 범위여야 합니다.')
        if not re.fullmatch(r'#[0-9a-fA-F]{6}', color):
            raise ValueError('펜 색이 올바르지 않습니다.')
        strokes = []
        bounds = self.doc[page_index].rect * self.doc[page_index].derotation_matrix
        for path in paths:
            stroke = [pymupdf.Point(point) for point in path]
            if not stroke:
                continue
            if any(not math.isfinite(p.x) or not math.isfinite(p.y) or
                   not (bounds.x0 <= p.x <= bounds.x1 and bounds.y0 <= p.y <= bounds.y1) for p in stroke):
                raise ValueError('펜 좌표가 페이지 범위를 벗어났습니다.')
            if len(stroke) == 1:
                p = stroke[0]
                stroke.append(pymupdf.Point(p.x+.01 if p.x+.01 <= bounds.x1 else p.x-.01, p.y))
            strokes.append([tuple(point) for point in stroke])
        if not strokes:
            return
        if pressures is not None:
            pressures = [list(values) for values, path in zip(pressures, paths) if path]
            for values, path in zip(pressures, strokes):
                if len(values) == 1 and len(path) == 2:
                    values.append(values[0])
        result = self._replace_ink(page_index, {
            None: dict(paths=strokes, color=color, width=width, kind=kind, pressures=pressures),
        })
        return result[None]

    def _replace_ink(self, page_index, updates):
        doc = self._require_doc()
        _require_permission(doc)
        outcome = edit_ink(doc[page_index], updates)
        if outcome is not None:
            change, result = outcome
            self._record_edit(_InkStep(change, self._state, self._serial + 1))
            return result
        # Unusual appearance or related annotation objects keep the complete
        # PDF rollback path so their external data survives Undo.
        from .ink import write_ink
        with self._edit() as doc:
            page = doc[page_index]
            result = {}
            for xref, data in updates.items():
                if xref is not None:
                    page.delete_annot(page.load_annot(xref))
                result[xref] = write_ink(page, **data) if data is not None else None
            return result

    def transform_ink(self, page_index, xref, paths, frame):
        from .ink import read_ink
        _indices([page_index], self.page_count)
        page = self.doc[page_index]
        annotation = page.load_annot(xref)
        original = read_ink(annotation)
        if original is None or len(paths) != len(original['paths']) or any(len(a) != len(b) for a, b in zip(paths, original['paths'])):
            raise ValueError('선택한 필기를 찾을 수 없습니다.')
        bounds = page.rect * page.derotation_matrix
        if not (len(frame) == 5 and all(math.isfinite(v) for v in frame) and frame[2] > 0 and frame[3] > 0):
            raise ValueError('필기 크기가 올바르지 않습니다.')
        if any(not math.isfinite(x) or not math.isfinite(y) or not
               (bounds.x0 <= x <= bounds.x1 and bounds.y0 <= y <= bounds.y1) for path in paths for x, y in path):
            raise ValueError('필기가 페이지 범위를 벗어났습니다.')
        original.update(paths=paths, frame=frame, info=annotation.info,
                        flags=annotation.flags, opacity=annotation.opacity)
        return self._replace_ink(page_index, {xref: original})[xref]

    def erase_ink(self, page_index, sweeps, radius):
        from .eraser import erasable, erase_sweep
        from .ink import read_ink
        _require_permission(self._require_doc())
        _indices([page_index], self.page_count)
        if not math.isfinite(radius) or not 2 <= radius <= 36:
            raise ValueError('지우개 크기가 올바르지 않습니다.')
        sweeps = [(tuple(a), tuple(b)) for a, b in sweeps]
        if any(len(p) != 2 or any(not math.isfinite(v) for v in p) for sweep in sweeps for p in sweep):
            raise ValueError('지우개 좌표가 올바르지 않습니다.')
        page = self.doc[page_index]
        replacements = {}
        for annotation in page.annots() or []:
            if not erasable(annotation):
                continue
            data = read_ink(annotation)
            if data is None:
                continue
            for start, end in sweeps:
                updated = erase_sweep(data, start, end, radius)
                if updated is not None:
                    data = replacements[annotation.xref] = updated
        if not replacements:
            return False
        for xref, data in replacements.items():
            annotation = page.load_annot(xref)
            if data['paths']:
                data.update(info=annotation.info, flags=annotation.flags, opacity=annotation.opacity)
            else:
                replacements[xref] = None
        self._replace_ink(page_index, replacements)
        return True

    def delete_ink(self, page_index, xref):
        _indices([page_index], self.page_count)
        page = self._require_doc()[page_index]
        if page.load_annot(xref).type[0] != pymupdf.PDF_ANNOT_INK:
            raise ValueError('선택한 필기가 아닙니다.')
        self._replace_ink(page_index, {xref: None})

    def tobytes(self) -> bytes:
        return self._require_doc().tobytes(garbage=1, encryption=pymupdf.PDF_ENCRYPT_KEEP)

    def write_snapshot(self, path, *, deflate=False):
        self._require_doc().save(str(path), garbage=1, deflate=deflate, encryption=pymupdf.PDF_ENCRYPT_KEEP)

    def rotate(self, indices: Iterable[int], degrees: int) -> None:
        pages = _indices(indices, self.page_count)
        if isinstance(degrees, bool) or not isinstance(degrees, int) or degrees % 90:
            raise ValueError("회전 각도는 90도의 배수여야 합니다.")
        if degrees % 360 == 0:
            return
        with self._edit() as doc:
            for index in pages:
                page = doc[index]
                page.set_rotation((page.rotation + degrees) % 360)

    def delete(self, indices: Iterable[int]) -> None:
        pages = _indices(indices, self.page_count)
        if len(pages) >= self.page_count:
            raise ValueError("PDF에는 한 페이지 이상 남아 있어야 합니다.")
        with self._edit() as doc:
            doc.delete_pages(pages)

    def reorder(self, order: Iterable[int]) -> None:
        pages = _indices(order, self.page_count)
        if sorted(pages) != list(range(self.page_count)):
            raise ValueError("모든 페이지가 정확히 한 번씩 포함되어야 합니다.")
        if pages == list(range(self.page_count)):
            return
        with self._edit() as doc:
            doc.select(pages)

    def insert_blank(self, index: int, width: float | None = None, height: float | None = None) -> None:
        doc = self._require_doc()
        if not isinstance(index, int) or isinstance(index, bool) or not 0 <= index <= doc.page_count:
            raise ValueError("빈 페이지를 넣을 위치가 잘못되었습니다.")
        adjacent = doc[min(index, doc.page_count - 1)].rect
        width = adjacent.width if width is None else float(width)
        height = adjacent.height if height is None else float(height)
        if not all(math.isfinite(v) and 1 <= v <= 14400 for v in (width, height)):
            raise ValueError("페이지 크기는 1~14,400pt 범위여야 합니다.")
        with self._edit() as doc:
            doc.new_page(pno=index, width=width, height=height)

    def replace(self, index: int, path: str | Path, indices: Iterable[int], password: str | None = None) -> None:
        _indices([index], self.page_count)
        with _open_pdf(path, password) as source:
            _require_permission(source, pymupdf.PDF_PERM_COPY)
            selected = _indices(indices, source.page_count)
            source.select(selected)
            with self._edit() as doc:
                # Insert first, so replacing a one-page PDF never creates an
                # invalid transient zero-page document.
                doc.insert_pdf(source, start_at=index)
                doc.delete_page(index + source.page_count)

    def insert_pdf(self, path: str | Path, index: int | None = None, password: str | None = None) -> None:
        index = self.page_count if index is None else index
        if not isinstance(index, int) or isinstance(index, bool) or not 0 <= index <= self.page_count:
            raise ValueError("PDF를 넣을 위치가 잘못되었습니다.")
        with _open_pdf(path, password) as source:
            _require_permission(source, pymupdf.PDF_PERM_COPY)
            with self._edit() as doc:
                doc.insert_pdf(source, start_at=index)

    def insert_pdfs(self, paths: Iterable[str | Path], index: int | None = None,
                    passwords=None, selected_ranges=None) -> None:
        """Insert several PDFs in list order as one undoable document edit."""
        sources = [str(Path(path).expanduser().resolve()) for path in paths]
        if not sources:
            raise ValueError("추가할 PDF를 한 개 이상 선택해 주세요.")
        index = self.page_count if index is None else index
        if not isinstance(index, int) or isinstance(index, bool) or not 0 <= index <= self.page_count:
            raise ValueError("PDF를 넣을 위치가 잘못되었습니다.")
        if selected_ranges is None:
            selected_ranges = [None] * len(sources)
        if len(selected_ranges) != len(sources):
            raise ValueError("각 PDF의 페이지 선택 정보가 맞지 않습니다.")
        passwords = passwords or {}
        with ExitStack() as stack:
            opened = []
            for path, pages in zip(sources, selected_ranges):
                source = stack.enter_context(_open_pdf(path, passwords.get(path)))
                _require_permission(source, pymupdf.PDF_PERM_COPY)
                if pages is not None:
                    source.select(_indices(pages, source.page_count))
                opened.append(source)
            with self._edit() as doc:
                cursor = index
                for source in opened:
                    doc.insert_pdf(source, start_at=cursor)
                    cursor += source.page_count

    def insert_files(self, paths, index, passwords=None, selected_ranges=None):
        """Insert all sources atomically in the chosen order, with one undo step."""
        paths = [str(Path(path).resolve()) for path in paths]
        if not paths:
            raise ValueError('추가할 파일을 선택해 주세요.')
        if not isinstance(index, int) or isinstance(index, bool) or not 0 <= index <= self.page_count:
            raise ValueError('페이지를 넣을 위치가 잘못되었습니다.')
        ranges = [None] * len(paths) if selected_ranges is None else selected_ranges
        if len(ranges) != len(paths):
            raise ValueError('각 파일의 페이지 선택 정보가 맞지 않습니다.')
        with ExitStack() as stack:
            opened = []
            for path, selected in zip(paths, ranges):
                source = stack.enter_context(open_page_file(path, (passwords or {}).get(path)))
                if selected is not None:
                    source.select(_indices(selected, source.page_count))
                opened.append(source)
            with self._edit() as doc:
                cursor = index
                for source in opened:
                    doc.insert_pdf(source, start_at=cursor)
                    cursor += source.page_count

    def page_bytes(self, indices: Iterable[int]) -> bytes:
        """Return the chosen pages, in the given order, as a standalone PDF."""
        doc = self._require_doc()
        pages = _indices(indices, doc.page_count)
        _require_permission(doc, pymupdf.PDF_PERM_COPY)
        with pymupdf.open() as out:
            for index in pages:
                out.insert_pdf(doc, from_page=index, to_page=index)
            return out.tobytes(garbage=3, deflate=True)

    def insert_page_bytes(self, data: bytes, index: int) -> int:
        """Insert every page of an in-memory PDF at one slot; return the page count added."""
        if not isinstance(index, int) or isinstance(index, bool) or not 0 <= index <= self.page_count:
            raise ValueError('페이지를 넣을 위치가 잘못되었습니다.')
        with _open_pdf(bytes(data)) as source:
            with self._edit() as doc:
                doc.insert_pdf(source, start_at=index)
            return source.page_count

    def insert_image_page(self, data, index):
        if not isinstance(index, int) or isinstance(index, bool) or not 0 <= index <= self.page_count:
            raise ValueError('페이지를 넣을 위치가 잘못되었습니다.')
        with image_page_document(data) as source:
            with self._edit() as doc:
                doc.insert_pdf(source, start_at=index)

    def number_pages(self, indices: Iterable[int], start: int = 1, prefix: str = "", suffix: str = "",
                     digits: int = 1, position: str = "bottom-center", margin_x: float = 12,
                     margin_y: float = 12, font_size: float = 11, color=(0, 0, 0),
                     fontfile: str | None = None, zero_pad: bool = False, mirror: bool = False,
                     anchor_page: int = 0, start_right: bool = False, label: str = "", label_before: bool = True,
                     label_gap: float = 2, label_font_size: float | None = None, label_color=None,
                     label_fontfile: str | None = None, kind: str = "number", mark_id: str | None = None,
                     font_family: str | None = None, label_font_family: str | None = None) -> str:
        """Add or edit one item: a page number, header text, or header text with the number.

        One position holds one item, like Acrobat's header and footer boxes. Adding
        at a position that already has an item edits that item; mark_id edits a
        given item. Other items stay as they are. Returns the item's id.
        """
        from uuid import uuid4
        from .page_layout import numbering_label, numbering_position
        selected = _indices(indices, self.page_count)
        _indices([anchor_page], self.page_count)
        if kind not in ("number", "text", "both"):
            raise ValueError("넣을 항목의 종류가 잘못되었습니다.")
        if kind == "number" and label.strip():
            kind = "both"
        if kind != "number" and not label.strip():
            raise ValueError("머리말 글자를 입력해 주세요.")
        if isinstance(start, bool) or not isinstance(start, int) or start < 0:
            raise ValueError("시작 번호는 0 이상의 정수여야 합니다.")
        if not isinstance(digits, int) or not 1 <= digits <= 12:
            raise ValueError("자릿수는 1~12로 지정해 주세요.")
        with self._edit() as doc:
            settings = _mark_settings(doc)
            if mark_id is None:
                mark_id = next((key for key, item in settings.items() if item.get("position") == position),
                               None) or uuid4().hex[:8]
            for page in doc:
                remove_marks(page, {mark_id} | ({"legacy"} if kind != "text" and page.number in selected else set()))
            for offset, index in enumerate(selected):
                text = numbering_label(start, offset, len(selected), prefix=prefix, suffix=suffix,
                                       digits=digits, zero_pad=zero_pad)
                actual_position = numbering_position(position, index, mirror=mirror, anchor_page=anchor_page,
                                                     start_right=start_right)
                number_page(doc[index], text, position=actual_position, margin_x=margin_x, margin_y=margin_y,
                            font_size=font_size, color=color, fontfile=fontfile, label=label,
                            label_before=label_before, label_gap=label_gap, label_font_size=label_font_size,
                            label_color=label_color, label_fontfile=label_fontfile, kind=kind, mark_id=mark_id)
            # Kept so that the dialog can show and edit the item later, also after saving.
            settings[mark_id] = {
                "kind": kind, "position": position, "start": start, "prefix": prefix, "suffix": suffix,
                "zero_pad": zero_pad, "mirror": mirror, "anchor_page": anchor_page, "start_right": start_right,
                "margin_x": margin_x, "margin_y": margin_y, "font_size": font_size, "color": list(color),
                "font_family": font_family, "label": label.strip(), "label_before": label_before,
                "label_gap": label_gap, "label_font_size": label_font_size,
                "label_color": list(label_color) if label_color is not None else None,
                "label_font_family": label_font_family}
            _write_mark_settings(doc, settings)
        return mark_id

    def page_marks(self) -> list[dict]:
        """The items on this document's pages, each with its settings and the pages it is on."""
        doc = self._require_doc()
        pages = {}
        for page in doc:
            for mark in page_marks(page):
                pages.setdefault(mark["id"], []).append(page.number)
        settings = _mark_settings(doc)
        items = []
        for key, found in pages.items():
            item = dict(settings.get(key) or {"kind": "number", "position": None})
            item.update(id=key, pages=found)
            items.append(item)
        order = [f"{v}-{h}" for v in ("top", "bottom") for h in ("left", "center", "right")]
        return sorted(items, key=lambda item: order.index(item["position"]) if item["position"] in order else 6)

    def remove_marks(self, ids: Iterable[str]) -> tuple[list[int], list[int]]:
        """Remove the chosen items from every page as one undoable edit; returns removed and kept pages."""
        ids = set(ids)
        removed, kept = [], []
        with self._edit() as doc:
            for page in doc:
                if not any(mark["id"] in ids for mark in page_marks(page)):
                    continue
                try:
                    (removed if remove_marks(page, ids) else kept).append(page.number)
                except ValueError:
                    kept.append(page.number)
            if not removed:
                raise ValueError("지울 수 있는 페이지 번호·머리말을 찾지 못했습니다. 직접 고쳤거나 주변 글자가 바뀌었을 수 있습니다.")
            settings = _mark_settings(doc)
            remaining = {mark["id"] for page in doc for mark in page_marks(page)}
            _write_mark_settings(doc, {key: item for key, item in settings.items()
                                       if key not in ids or key in remaining})
        return removed, kept

    def numbered_pages(self) -> list[int]:
        """Pages that still carry a number or header text recorded by ADF."""
        doc = self._require_doc()
        return [index for index in range(doc.page_count)
                if doc.xref_get_key(doc.page_xref(index), NUMBER_RECORD)[0] == "string"]

    def remove_page_numbers(self, indices: Iterable[int]) -> tuple[list[int], list[int]]:
        """Remove every recorded item from these pages as one undoable edit; returns removed and kept pages."""
        selected = _indices(indices, self.page_count)
        removed, kept = [], []
        with self._edit() as doc:
            for index in selected:
                try:
                    (removed if remove_page_number(doc[index]) else kept).append(index)
                except ValueError:
                    kept.append(index)
            if not removed:
                raise ValueError("지울 수 있는 페이지 번호를 찾지 못했습니다. 번호를 직접 고쳤거나 주변 글자가 바뀌었을 수 있습니다.")
        return removed, kept

    def add_image(self, page_index: int, rect, data: bytes, rotate: int = 0) -> int:
        _indices([page_index], self.page_count)
        target = _valid_rect(rect)
        if not data:
            raise ValueError("삽입할 이미지가 비어 있습니다.")
        if isinstance(rotate, bool) or not isinstance(rotate, int) or rotate % 90:
            raise ValueError("이미지 회전 각도는 90도의 배수여야 합니다.")
        with self._edit() as doc:
            return doc[page_index].insert_image(target, stream=data, rotate=rotate % 360,
                                                keep_proportion=True, overlay=True)

    def move_object(self, page_index, object_id, transform):
        """Move or resize an object or clipping group: (dx, dy) or a page-space Matrix."""
        from .pdf_objects import transform_object
        _indices([page_index], self.page_count)
        with self._edit() as doc:
            return transform_object(doc[page_index], object_id, transform)

    def reshape_object(self, page_index, object_id, parts):
        from .pdf_objects import reshape_path
        _indices([page_index], self.page_count)
        with self._edit() as doc:
            return reshape_path(doc[page_index], object_id, parts)

    def remove_object(self, page_index, object_id):
        from .pdf_objects import delete_object
        _indices([page_index], self.page_count)
        with self._edit() as doc:
            return delete_object(doc[page_index], object_id)

    def draw_shape(self, page_index, kind, start, end, fill=None, stroke=(0., 0., 0.), width=.5):
        """Draw a rectangle, ellipse or line between two unrotated page points; returns its object id."""
        from .pdf_objects import page_objects
        _indices([page_index], self.page_count)
        if kind not in ("rect", "ellipse", "line"):
            raise ValueError("그릴 도형 종류가 올바르지 않습니다.")
        start, end = pymupdf.Point(start), pymupdf.Point(end)
        if kind == "line":
            fill = None
        if stroke is None and fill is None:
            raise ValueError("채움색 또는 외곽선 중 하나는 지정해 주세요.")
        width = float(width)
        if not math.isfinite(width) or width < 0 or not all(map(math.isfinite, (*start, *end))):
            raise ValueError("도형 좌표나 선 두께가 올바르지 않습니다.")
        with self._edit() as doc:
            page = doc[page_index]
            shape = page.new_shape()
            if kind == "line":
                shape.draw_line(start, end)
            elif kind == "ellipse":
                shape.draw_oval(pymupdf.Rect(start, end).normalize())
            else:
                shape.draw_rect(pymupdf.Rect(start, end).normalize())
            shape.finish(color=stroke, fill=fill, width=width if stroke is not None else 0,
                         closePath=kind != "line")
            shape.commit(overlay=True)
            object_id = len(page_objects(page)) - 1
            if stroke is not None and width == 0:
                # PyMuPDF leaves width 0 at PDF's default of 1; 0 is the thinnest line.
                from .pdf_objects import style_object
                style_object(page, object_id, width=0.)
            return object_id

    def style_object(self, page_index, object_id, **changes):
        from .pdf_objects import style_object
        _indices([page_index], self.page_count)
        with self._edit() as doc:
            return style_object(doc[page_index], object_id, **changes)

    def remove_image(self, page_index: int, xref: int) -> None:
        """Remove all uses of an image on this page, leaving other pages intact."""
        _indices([page_index], self.page_count)
        doc = self._require_doc()
        source_images = doc[page_index].get_images(full=True)
        if xref not in {image[0] for image in source_images}:
            raise ValueError("선택한 페이지에 해당 이미지가 없습니다.")
        with self._edit() as doc:
            with pymupdf.open() as isolated:
                isolated.insert_pdf(doc, from_page=page_index, to_page=page_index)
                copied_images = isolated[0].get_images(full=True)
                if len(copied_images) != len(source_images):
                    raise ValueError("이미지를 안전하게 분리하지 못했습니다.")
                matches = []
                # insert_pdf preserves resource names and dictionary order.
                # Match those resources, verifying the underlying bytes too;
                # comparing pixel bytes alone could remove a second stamp with
                # the same colour pixels but a different transparency mask.
                for original, copied in zip(source_images, copied_images):
                    if (original[2:9] != copied[2:9]
                            or doc.xref_stream_raw(original[0]) != isolated.xref_stream_raw(copied[0])):
                        raise ValueError("이미지를 안전하게 분리하지 못했습니다.")
                    if original[0] == xref:
                        matches.append(copied[0])
                if not matches:
                    raise ValueError("이미지를 안전하게 분리하지 못했습니다.")
                for item_xref in set(matches):
                    isolated[0].delete_image(item_xref)
                original_page_xref = doc.page_xref(page_index)
                doc.insert_pdf(isolated, links=False, annots=False, widgets=False)
                imported_xref = doc.page_xref(doc.page_count - 1)
                # Retain the original page object (and incoming links, geometry,
                # annotations and widgets), replacing only its visual resources.
                for key in ("Resources", "Contents"):
                    _, value = doc.xref_get_key(imported_xref, key)
                    doc.xref_set_key(original_page_xref, key, value)
                doc.delete_page(doc.page_count - 1)

    def replace_text(self, page_index: int, rect, text: str, font_size: float = 11,
                     color=(0, 0, 0), fontfile: str | None = None, fit: bool = True,
                     target_rect=None, source_rects=None, lineheight: float | None = None,
                     fontbuffer: bytes | None = None) -> None:
        """Replace a selected paragraph in memory as a single undoable edit.

        Explicit newlines are retained; longer lines wrap to the target width.
        Fit reduces the requested size only as needed. A layout that cannot fit
        at 1pt raises before removing text, and failed insertions roll back.
        source_rects limits removal to the selected glyphs rather than all text
        inside the paragraph's enclosing rectangle.
        """
        _indices([page_index], self.page_count)
        with self._edit() as doc:
            replace_page_text(doc[page_index], rect, text, font_size=font_size, color=color,
                              fontfile=fontfile, fit=fit, target_rect=target_rect,
                              source_rects=source_rects, lineheight=lineheight, fontbuffer=fontbuffer)

    def search(self, query: str) -> list[tuple[int, pymupdf.Rect]]:
        if not query.strip():
            return []
        return [(page.number, rect) for page in self._require_doc() for rect in page.search_for(query)]


def replace_page_text(page: pymupdf.Page, rect, text: str, font_size: float = 11,
                      color=(0, 0, 0), fontfile: str | None = None, fit: bool = True,
                      target_rect=None, source_rects=None, lineheight: float | None = None,
                      fontbuffer: bytes | None = None) -> None:
    """Shared PDF rendering for the live preview and the committed edit.

    Call on a disposable preview page, or inside PdfDocument._edit: an insertion
    failure after redaction requires discarding the preview or rolling back.
    No file is saved here. Validation and fitting precede any page changes.
    """
    source = _valid_rect(rect)
    target = _valid_rect(target_rect if target_rect is not None else rect)
    sources = [source] if source_rects is None else [_valid_rect(item) for item in source_rects]
    if any(not (source + (-.5, -.5, .5, .5)).contains(item) for item in sources):
        raise ValueError("선택한 텍스트 밖의 영역은 수정할 수 없습니다.")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    _validate_text_style(font_size, color)
    font, name, file = _font(text, fontfile, fontbuffer)
    # The PDF's built-in Korean CJK font uses fixed full-em advances, including
    # Latin and space glyphs. Font('korea') reports the fallback font's varying
    # advances instead, which would underestimate width and permit clipping.
    metrics = _BuiltinCjkMetrics() if name == "korea" and file is None else font
    if lineheight is not None and (not math.isfinite(lineheight) or not .5 <= lineheight <= 5):
        raise ValueError("줄 간격은 글자 크기의 0.5~5배로 지정해 주세요.")
    page_bounds = page.rect * page.derotation_matrix
    if not (page_bounds + (-.01, -.01, .01, .01)).contains(target):
        raise ValueError("텍스트 상자가 페이지 밖으로 나갑니다. 페이지 안으로 옮겨 주세요.")
    if any(annot.type[0] == pymupdf.PDF_ANNOT_REDACT for annot in page.annots() or ()):
        raise ValueError("이 페이지에 기존 교정 표시가 있습니다. 다른 PDF 편집기에서 먼저 처리해 주세요.")
    if text:
        font_size, lines, line_step = _fit_text(text, metrics, font_size, target, fit, lineheight)
    # An empty source_rects list writes new text without removing anything.
    if sources:
        for area in sources:
            page.add_redact_annot(area, fill=False, cross_out=False)
        page.apply_redactions(images=0, graphics=0, text=0)
    if text:
        if fontbuffer:
            page.insert_font(fontname=name, fontbuffer=fontbuffer)
        for index, line in enumerate(lines):
            if line:
                written = page.insert_text(
                    (target.x0, target.y0 + metrics.ascender * font_size + index * line_step), line,
                    fontsize=font_size, fontname=name, fontfile=file, color=color, overlay=True)
                if written != 1:
                    raise ValueError("텍스트를 모두 넣지 못했습니다. 상자를 넓혀 주세요.")


class _BuiltinCjkMetrics:
    ascender = 1.0
    descender = -.2

    @staticmethod
    def char_lengths(text, fontsize):
        return [fontsize] * len(text)


def _valid_rect(rect) -> pymupdf.Rect:
    result = pymupdf.Rect(rect)
    if result.is_empty or result.is_infinite or not all(math.isfinite(v) for v in result):
        raise ValueError("유효한 페이지 영역을 선택해 주세요.")
    return result


def _validate_text_style(font_size, color) -> None:
    if not math.isfinite(font_size) or not 1 <= font_size <= 288:
        raise ValueError("글자 크기는 1~288pt로 지정해 주세요.")
    if len(color) != 3 or any(not math.isfinite(v) or not 0 <= v <= 1 for v in color):
        raise ValueError("색은 0~1 범위의 RGB 값으로 지정해 주세요.")


def _wrapped_text(text, font, size, width):
    """Word-wrap with a character fallback for long words and CJK text."""
    result = []
    for explicit_line in text.expandtabs(4).split("\n"):
        if not explicit_line:
            result.append("")
            continue
        advances = font.char_lengths(explicit_line, fontsize=size)
        start = 0
        while start < len(explicit_line):
            used, end, space = 0.0, start, None
            while end < len(explicit_line) and used + advances[end] <= width + .00001:
                used += advances[end]
                if explicit_line[end].isspace():
                    space = end
                end += 1
            if end == start:
                return None
            if end < len(explicit_line) and space is not None and space > start:
                end = space
            result.append(explicit_line[start:end].rstrip())
            start = end
            while start < len(explicit_line) and explicit_line[start].isspace():
                start += 1
    return result


def _fit_text(text, font, size, target, fit, lineheight):
    factor = lineheight if lineheight is not None else max(font.ascender - font.descender, 1.2)

    def layout(candidate):
        lines = _wrapped_text(text, font, candidate, target.width)
        if lines is None:
            return None
        height = (font.ascender - font.descender + (len(lines) - 1) * factor) * candidate
        return lines if height <= target.height + .00001 else None

    lines = layout(size)
    if lines is not None:
        return size, lines, size * factor
    if not fit or layout(1) is None:
        raise ValueError("선택한 영역에 글자가 들어가지 않습니다. 상자를 넓히거나 글자 크기를 줄여 주세요.")
    low, high = 1.0, size
    for _ in range(22):
        middle = (low + high) / 2
        if layout(middle) is None:
            high = middle
        else:
            low = middle
    return low, layout(low), low * factor


def _font(text: str, fontfile: str | None = None, fontbuffer: bytes | None = None):
    if fontbuffer:
        font = pymupdf.Font(fontbuffer=fontbuffer)
        name, file = 'ADF' + hashlib.sha256(fontbuffer).hexdigest()[:12], None
    elif fontfile:
        file = str(Path(fontfile).resolve())
        if not Path(file).is_file():
            raise FileNotFoundError("선택한 글꼴 파일을 찾을 수 없습니다.")
        font = pymupdf.Font(fontfile=file)
        name = "ADF" + hashlib.sha256(file.encode()).hexdigest()[:12]
    else:
        file = None
        name = "helv" if text.isascii() else "korea"
        font = pymupdf.Font(name)
    missing = [char for char in text if not char.isspace() and not font.has_glyph(ord(char))]
    if missing:
        raise ValueError(f"선택한 글꼴에 '{missing[0]}' 글자가 없습니다. 다른 글꼴을 선택해 주세요.")
    return font, name, file


NUMBER_RECORD = "ADFPageNumber"
MARK_SETTINGS = "ADFPageMarks"


def _mark_settings(doc: pymupdf.Document) -> dict:
    """Each item's settings by id, kept in the catalog so the dialog can edit items later."""
    kind, value = doc.xref_get_key(doc.pdf_catalog(), MARK_SETTINGS)
    if kind != "string":
        return {}
    try:
        settings = json.loads(value)
        return settings if isinstance(settings, dict) else {}
    except ValueError:
        return {}


def _write_mark_settings(doc: pymupdf.Document, settings: dict) -> None:
    if not settings:
        doc.xref_set_key(doc.pdf_catalog(), MARK_SETTINGS, "null")
        return
    value = json.dumps(settings, ensure_ascii=True)
    doc.xref_set_key(doc.pdf_catalog(), MARK_SETTINGS, "<" + value.encode("ascii").hex() + ">")


def _same_rect(first, second) -> bool:
    return all(abs(a - b) < .5 for a, b in zip(first, second))


def page_marks(page: pymupdf.Page) -> list[dict]:
    """The page numbers and header text ADF drew on this page, one entry per item.

    Each entry has the item id, the position it was drawn at, its text runs with
    their rectangles, and which run is the number. Records written before items
    existed read as one number item with the id 'legacy'.
    """
    kind, value = page.parent.xref_get_key(page.xref, NUMBER_RECORD)
    if kind != "string":
        return []
    try:
        record = json.loads(value)
        if "marks" in record:
            return [{"id": str(mark["id"]), "position": mark.get("position"),
                     "number": mark.get("number"),
                     "parts": [(str(text), pymupdf.Rect(rect)) for text, rect in mark["parts"]]}
                    for mark in record["marks"]]
        parts = record.get("parts") or [[record["text"], record["rect"]]]
        parts = [(str(text), pymupdf.Rect(rect)) for text, rect in parts]
        number = next((i for i, (text, _) in enumerate(parts) if text == record["text"]), 0)
        return [{"id": "legacy", "position": None, "number": number, "parts": parts}]
    except (ValueError, KeyError, TypeError, AttributeError):
        return []


def _write_marks(page: pymupdf.Page, marks: list[dict]) -> None:
    if not marks:
        page.parent.xref_set_key(page.xref, NUMBER_RECORD, "null")
        return
    record = {"marks": [{"id": mark["id"], "position": mark["position"], "number": mark["number"],
                         "parts": [[text, list(rect)] for text, rect in mark["parts"]]} for mark in marks]}
    # ADF before 0.3.35 reads only text and rect: give it the first number, which it can still remove.
    numbered = next((mark for mark in marks if mark["number"] is not None), None)
    if numbered:
        record["text"], record["rect"] = numbered["parts"][numbered["number"]][0], list(numbered["parts"][numbered["number"]][1])
    value = json.dumps(record, ensure_ascii=True)
    page.parent.xref_set_key(page.xref, NUMBER_RECORD, "<" + value.encode("ascii").hex() + ">")


def page_number_parts(page: pymupdf.Page):
    """Every text run of every item ADF recorded on this page."""
    marks = page_marks(page)
    return [part for mark in marks for part in mark["parts"]] if marks else None


def page_number_record(page: pymupdf.Page):
    """The first page number that ADF recorded on this page and its position, if any."""
    for mark in page_marks(page):
        if mark["number"] is not None:
            return mark["parts"][mark["number"]]
    return None


def copy_page_number_record(source: pymupdf.Page, target: pymupdf.Page) -> None:
    """insert_pdf leaves the record out; keep it with a copied page."""
    marks = page_marks(source)
    if marks:
        _write_marks(target, marks)


def remove_marks(page: pymupdf.Page, ids=None) -> bool:
    """Remove the runs of the given items (all when ids is None), only while they are intact.

    Page numbers and header text are ordinary page text. Each recorded run must
    still be the only text at its recorded position. Text added by other programs
    or by earlier ADF versions without a record is never touched.
    """
    marks = page_marks(page)
    chosen = [mark for mark in marks if ids is None or mark["id"] in ids]
    if not chosen:
        return False
    found = []
    for mark in chosen:
        for text, rect in mark["parts"]:
            hits = [hit for hit in page.search_for(text) if _same_rect(hit, rect)]
            if not hits:
                continue
            if len(hits) != 1 or page.get_text("text", clip=hits[0]).split() != text.split():
                raise ValueError(f"{page.number + 1}쪽의 기존 페이지 번호·머리말 주변 글자가 바뀌어 안전하게 고치지 못했습니다.")
            found.append(hits[0])
    if found:
        if any(annot.type[0] == pymupdf.PDF_ANNOT_REDACT for annot in page.annots() or ()):
            raise ValueError("이 페이지에 기존 교정 표시가 있습니다. 다른 PDF 편집기에서 먼저 처리해 주세요.")
        for hit in found:
            page.add_redact_annot(hit, fill=False, cross_out=False)
        page.apply_redactions(images=0, graphics=0, text=0)
    # Items whose text was edited or flattened have nothing left to remove; forget them too.
    _write_marks(page, [mark for mark in marks if mark not in chosen])
    return bool(found)


def remove_page_number(page: pymupdf.Page) -> bool:
    """Remove everything ADF recorded on this page."""
    return remove_marks(page)


def draw_mark(page: pymupdf.Page, runs, *, position: str = "bottom-center", margin_x: float = 12,
              margin_y: float = 12, gap: float = 2, mark_id: str = "legacy", number: int | None = 0) -> None:
    """Draw one item's text runs side by side on one baseline and record them under mark_id.

    runs are (text, fontfile, font_size, color); gap is in mm; number is the index
    of the run that is the page number, if any.
    """
    if any(not math.isfinite(v) or v < 0 for v in (margin_x, margin_y, gap)):
        raise ValueError("여백과 간격은 0 이상의 숫자로 지정해 주세요.")
    if position not in {f"{v}-{h}" for v in ("top", "bottom") for h in ("left", "center", "right")}:
        raise ValueError("번호 위치가 잘못되었습니다.")
    fonts = []
    for text, fontfile, size, color in runs:
        _validate_text_style(size, color)
        if not text.strip():
            raise ValueError("머리말 글자를 입력해 주세요.")
        if "\r" in text or "\n" in text:
            raise ValueError("페이지 번호와 머리말은 한 줄로 입력해 주세요.")
        fonts.append(_font(text, fontfile))
    others = [mark for mark in page_marks(page) if mark["id"] != mark_id]
    if any(mark["position"] == position for mark in others):
        raise ValueError(f"{page.number + 1}쪽의 이 자리에는 이미 다른 페이지 번호·머리말이 있습니다.")
    gap_pt = gap * MM_TO_PT
    widths = [font.text_length(text, fontsize=size) for (text, _, size, _), (font, _, _) in zip(runs, fonts)]
    ascent = max(font.ascender * size for (_, _, size, _), (font, _, _) in zip(runs, fonts))
    descent = min(font.descender * size for (_, _, size, _), (font, _, _) in zip(runs, fonts))
    top, horizontal = position.split("-")
    width, height = page.rect.width, page.rect.height
    mx, my = margin_x * MM_TO_PT, margin_y * MM_TO_PT
    total = sum(widths) + gap_pt * (len(runs) - 1)
    if mx * 2 + total > width or my * 2 + ascent - descent > height:
        raise ValueError("페이지 밖으로 번호가 나갑니다. 여백 또는 글자 크기를 줄여 주세요.")
    x = {"left": mx, "center": (width - total) / 2, "right": width - mx - total}[horizontal]
    y = my + ascent if top == "top" else height - my + descent
    # Drawing an item again edits it: its runs recorded here earlier are replaced.
    remove_marks(page, {mark_id})
    placed = []
    for (text, _, size, color), (_, name, file), run_width in zip(runs, fonts, widths):
        before = page.search_for(text)
        point = pymupdf.Point(x, y) * page.derotation_matrix
        page.insert_text(point, text, fontsize=size, fontname=name, fontfile=file,
                         color=color, rotate=page.rotation, overlay=True)
        # Record the new runs so that they can later be edited or removed on their own.
        added = [hit for hit in page.search_for(text) if not any(_same_rect(hit, old) for old in before)]
        placed.append((text, added[0] if len(added) == 1 else None))
        x += run_width + gap_pt
    if all(rect is not None for _, rect in placed):
        _write_marks(page, page_marks(page) + [{"id": mark_id, "position": position, "number": number,
                                                 "parts": placed}])


def number_page(page: pymupdf.Page, text: str, *, position: str = "bottom-center", margin_x: float = 12,
                margin_y: float = 12, font_size: float = 11, color=(0, 0, 0), fontfile: str | None = None,
                label: str = "", label_before: bool = True, label_gap: float = 2,
                label_font_size: float | None = None, label_color=None, label_fontfile: str | None = None,
                kind: str = "number", mark_id: str | None = None) -> None:
    """Draw a page number, header text, or header text before or after the number.

    Without mark_id this replaces everything ADF drew on the page, as numbering
    did before items existed; with it, only that item's runs are replaced.
    """
    label = label.strip()
    label_run = (label, label_fontfile or fontfile, font_size if label_font_size is None else label_font_size,
                 color if label_color is None else label_color)
    number_run = (text, fontfile, font_size, color)
    if kind == "text":
        runs, number = [label_run], None
    elif kind == "both" or (kind == "number" and label):
        runs = [label_run, number_run] if label_before else [number_run, label_run]
        number = 1 if label_before else 0
    else:
        runs, number = [number_run], 0
    if mark_id is None:
        remove_marks(page)
    draw_mark(page, runs, position=position, margin_x=margin_x, margin_y=margin_y, gap=label_gap,
              mark_id=mark_id or "legacy", number=number)


def parse_ranges(text: str, page_count: int) -> list[list[int]]:
    """Parse e.g. '1-3, 7, 12-끝' into independently exportable page groups."""
    if isinstance(page_count, bool) or not isinstance(page_count, int) or page_count < 1:
        raise ValueError("페이지 수가 올바르지 않습니다.")
    value = text.strip().lower()
    if value in {"전체", "all"}:
        return [list(range(page_count))]
    if not value:
        raise ValueError("페이지 범위를 입력해 주세요. 예: 1-3, 7, 12-끝")
    value = re.sub(r"[~–—]", "-", value)
    groups = []
    for token in re.split(r"[,;]", value):
        match = re.fullmatch(r"\s*(\d+|끝|end|last)\s*(?:-\s*(\d+|끝|end|last)\s*)?", token)
        if not match:
            raise ValueError(f"페이지 범위를 확인해 주세요: {token.strip()}")
        def number(part):
            return page_count if part in {"끝", "end", "last"} else int(part)
        first = number(match[1])
        last = number(match[2]) if match[2] is not None else first
        if not 1 <= first <= last <= page_count:
            raise ValueError(f"페이지 범위는 1~{page_count} 사이여야 합니다: {token.strip()}")
        groups.append(list(range(first - 1, last)))
    return groups


def merge_pdfs(paths: Iterable[str | Path], output: str | Path, passwords=None, selected_ranges=None) -> str:
    sources = list(paths)
    if not sources:
        raise ValueError("병합할 PDF를 추가해 주세요.")
    target = _output_path(output)
    if target in {Path(path).resolve() for path in sources}:
        raise ValueError("원본과 다른 이름으로 병합 결과를 저장해 주세요.")
    if passwords is not None and not isinstance(passwords, dict) and len(passwords) != len(sources):
        raise ValueError("파일 수와 암호 수가 맞지 않습니다.")
    if selected_ranges is not None and len(selected_ranges) != len(sources):
        raise ValueError("파일 수와 페이지 범위 수가 맞지 않습니다.")
    with pymupdf.open() as result:
        toc = []
        for index, path in enumerate(sources):
            password = None
            if isinstance(passwords, dict):
                password = passwords.get(str(path), passwords.get(path))
            elif passwords is not None:
                password = passwords[index]
            with _open_pdf(path, password) as source:
                _require_permission(source, pymupdf.PDF_PERM_COPY)
                selection = selected_ranges[index] if selected_ranges is not None else None
                if selection is not None:
                    source.select(_indices(selection, source.page_count))
                offset = result.page_count
                result.insert_pdf(source)
                toc.append([1, Path(path).stem, offset + 1])
                last_level = 1
                for level, title, page in source.get_toc():
                    if page > 0:
                        # A selected range may remove an outline parent while
                        # retaining a child; keep the merged hierarchy valid.
                        merged_level = min(level + 1, last_level + 1)
                        toc.append([merged_level, title, offset + page])
                        last_level = merged_level
        result.set_toc(toc)
        result.set_metadata({"producer": "XDF · PyMuPDF", "title": target.stem})
        return _atomic_save(result, target, overwrite=False)


def extract_pdf(doc_or_bytes, pages: Iterable[int], output: str | Path) -> str:
    target = _output_path(output)
    # Copies go beside the output: the worker writes into its job folder, which
    # the parent removes even when cancel kills the worker before it cleans up.
    with _copy_source(doc_or_bytes, permission=pymupdf.PDF_PERM_COPY, folder=target.parent) as source:
        source.select(_indices(pages, source.page_count))
        return _atomic_save(source, target, overwrite=False)


def split_pdf(doc_or_bytes, groups: Iterable[Iterable[int]], output_dir: str | Path, stem: str,
              include_remaining: bool = False) -> list[str]:
    directory = Path(output_dir).expanduser().resolve()
    if not directory.is_dir():
        raise FileNotFoundError("저장할 폴더를 선택해 주세요.")
    if not stem.strip() or re.search(r'[<>:"/\\|?*\x00-\x1f]', stem) or stem.endswith((".", " ")):
        raise ValueError("파일 이름에 사용할 수 없는 문자가 있습니다.")
    # Copies beside the outputs, for the reason given in extract_pdf.
    with _copy_source(doc_or_bytes, permission=pymupdf.PDF_PERM_COPY, folder=directory) as source:
        selections = [_indices(group, source.page_count) for group in groups]
        if not selections:
            raise ValueError("추출할 페이지를 선택해 주세요.")
        labels = []
        for group in selections:
            if len(group) == 1:
                labels.append(f"p{group[0] + 1:03d}")
            elif group == list(range(group[0], group[-1] + 1)):
                labels.append(f"p{group[0] + 1:03d}-{group[-1] + 1:03d}")
            else:
                labels.append(f"선택{len(labels) + 1:02d}")
        if include_remaining:
            used = {i for group in selections for i in group}
            remaining = [i for i in range(source.page_count) if i not in used]
            if remaining:
                selections.append(remaining)
                labels.append("나머지")
        targets = []
        for label in labels:
            target = directory / f"{stem}_{label}.pdf"
            duplicate = 2
            while target in targets:
                target = directory / f"{stem}_{label}_{duplicate}.pdf"
                duplicate += 1
            if target.exists():
                raise FileExistsError(f"같은 이름의 파일이 이미 있습니다: {target.name}")
            targets.append(target)
        written = []
        try:
            for group, target in zip(selections, targets):
                with _copy_source(source, folder=directory) as part:
                    part.select(group)
                    written.append(_atomic_save(part, target, overwrite=False))
        except BaseException:
            for path in written:
                Path(path).unlink(missing_ok=True)
            raise
        return written


def compress_pdf(doc_or_bytes, output: str | Path, mode: str = "images", dpi: int = 144,
                 quality: int = 75, target_mb: float | None = None, *,
                 source_password=None, prepared_source=False) -> dict:
    if mode not in {"images", "raster"}:
        raise ValueError("압축 방식은 images 또는 raster여야 합니다.")
    if not isinstance(dpi, int) or not 72 <= dpi <= 300 or not isinstance(quality, int) or not 10 <= quality <= 100:
        raise ValueError("DPI는 72~300, JPEG 품질은 10~100 범위로 지정해 주세요.")
    if target_mb is not None and (not math.isfinite(target_mb) or target_mb <= 0):
        raise ValueError("목표 용량은 0보다 커야 합니다.")
    target = _output_path(output)
    original_path = doc_or_bytes.path if isinstance(doc_or_bytes, PdfDocument) else (
        str(doc_or_bytes) if isinstance(doc_or_bytes, (str, Path)) else None)
    if original_path and target == Path(original_path).resolve():
        raise ValueError("원본과 다른 이름으로 압축 결과를 저장해 주세요.")
    if target.exists():
        raise FileExistsError(f"같은 이름의 파일이 이미 있습니다: {target.name}")
    original = doc_or_bytes._require_doc() if isinstance(doc_or_bytes, PdfDocument) else doc_or_bytes
    with tempfile.TemporaryDirectory(prefix=".adf-compress-", dir=target.parent) as folder:
        restrict_worker_directory(folder)
        staging = Path(folder)
        input_path = staging / "source.pdf"
        owner_authenticated = False
        if isinstance(original, pymupdf.Document):
            _require_permission(original)
            source_password = getattr(original, "_adf_password", "")
            owner_authenticated = getattr(original, "_adf_owner_authenticated", False)
            original.save(str(input_path), garbage=1, encryption=pymupdf.PDF_ENCRYPT_KEEP)
        elif isinstance(original, (str, Path)):
            if prepared_source:
                input_path = Path(original)
            else:
                shutil.copyfile(original, input_path)
        else:
            input_path.write_bytes(original)
        original_size = (Path(original_path).stat().st_size if original_path and Path(original_path).is_file()
                         else input_path.stat().st_size)
        target_bytes = target_mb * 1024 * 1024 if target_mb is not None else None
        attempts = [(dpi, quality)]
        if target_bytes is not None:
            attempts += [(max(72, round(dpi * factor)), max(10, round(quality * factor))) for factor in (.8, .6, .4)]
        best_path = None
        best_size = None
        best_settings = attempts[0]
        for candidate_dpi, candidate_quality in dict.fromkeys(attempts):
            candidate_path = staging / f"{candidate_dpi}-{candidate_quality}.pdf"
            with _open_pdf(input_path, source_password, file_backed=True) as candidate:
                candidate._adf_owner_authenticated |= owner_authenticated
                _require_permission(candidate)
                if mode == "images":
                    candidate.rewrite_images(dpi_threshold=candidate_dpi + 1, dpi_target=candidate_dpi,
                                             quality=candidate_quality)
                else:
                    # Retain the encrypted document container so passwords and
                    # permissions survive. Replace only the page artwork.
                    candidate.bake()
                    for index in range(candidate.page_count):
                        page = candidate[index]
                        jpeg = page.get_pixmap(dpi=candidate_dpi, colorspace=pymupdf.csRGB, alpha=False).tobytes(
                            "jpeg", jpg_quality=candidate_quality)
                        original_xref = page.xref
                        with pymupdf.open() as raster:
                            raster_page = raster.new_page(width=page.rect.width, height=page.rect.height)
                            # The pixels cover the page rounded out to whole
                            # pixels; fill the page instead of letterboxing.
                            raster_page.insert_image(raster_page.rect, stream=jpeg, keep_proportion=False)
                            candidate.insert_pdf(raster, links=False, annots=False, widgets=False)
                        del jpeg
                        imported_xref = candidate.page_xref(candidate.page_count - 1)
                        for key in ("Resources", "Contents", "MediaBox"):
                            _, value = candidate.xref_get_key(imported_xref, key)
                            candidate.xref_set_key(original_xref, key, value)
                        for key in ("Rotate", "CropBox", "Annots"):
                            candidate.xref_set_key(original_xref, key, "null")
                        candidate.delete_page(candidate.page_count - 1)
                candidate.save(str(candidate_path), garbage=4, deflate=True, use_objstms=1,
                               encryption=pymupdf.PDF_ENCRYPT_KEEP)
            size = candidate_path.stat().st_size
            if best_size is None or size < best_size:
                if best_path is not None:
                    best_path.unlink()
                best_path, best_size = candidate_path, size
                best_settings = candidate_dpi, candidate_quality
            else:
                candidate_path.unlink()
            if target_bytes is None or best_size <= target_bytes:
                break
        # A link to the candidate would keep the private folder's owner-only
        # ACL. Copy it into a file created in the destination, which gets
        # that folder's access as any other save does, then link that.
        fd, temporary = tempfile.mkstemp(prefix=".adf-", suffix=".pdf", dir=target.parent)
        try:
            with os.fdopen(fd, "wb") as published, best_path.open("rb") as chosen:
                shutil.copyfileobj(chosen, published, 1024 * 1024)
                published.flush()
                os.fsync(published.fileno())
            os.link(temporary, target)
        finally:
            Path(temporary).unlink(missing_ok=True)
        return {"original_size": original_size, "output_size": best_size,
                "target_met": target_bytes is None or best_size <= target_bytes,
                "dpi": best_settings[0], "quality": best_settings[1], "path": str(target)}
