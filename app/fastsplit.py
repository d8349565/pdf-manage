"""极速按页码拆分（实验特性，独立于常规拆分流程）。

常规拆分把整份源文档载入内存后用 select() 删页，再以 garbage=4 + deflate
保存；大文件拆成多段时会重复对整本对象图做回收和重压缩。这里改为：
源文件只打开一次，每段用 insert_pdf 把目标页复制进全新文档，并轻量保存。
代价是不重建书签/页码标签/内嵌附件等结构，且只适用于未经编辑的原样页面。
"""
from __future__ import annotations

import os
from contextlib import ExitStack

from app.i18n import tr
from app.output import (
    check_cancel, commit_file, output_mkstemp, output_tempdir,
    require_writable_directory, stamp,
)
from app.pdfio import PdfError, WriteResult, _path_key


def _subset_toc(rows, first, last):
    kept = [row for row in rows if first + 1 <= row[2] <= last + 1]
    if not kept:
        return []
    base = min(row[0] for row in kept) - 1
    return [[row[0] - base, row[1], row[2] - first] for row in kept]


def fast_split(source, groups, dests, *, password=None, disk_stamp=None,
               progress=None, cancel=None):
    """按 workspace 页序号拆分为多个新文件，返回 WriteResult 元组。

    groups 的元素是源文档 0 基页码；每段必须是连续页码。
    """
    import pymupdf

    if not groups or len(groups) != len(dests):
        raise PdfError(tr('拆分范围与输出文件数量不一致'))
    if len({_path_key(dest) for dest in dests}) != len(dests):
        raise PdfError(tr('拆分的输出文件名重复，请分别命名。'))
    source = os.path.abspath(source)
    source_key = _path_key(source)
    for dest in dests:
        dest = os.path.abspath(dest)
        if _path_key(dest) == source_key:
            raise PdfError(tr('不能把拆分结果写回源文件。'))
        try:
            if os.path.samefile(source, dest):
                raise PdfError(tr('不能把拆分结果写回源文件。'))
        except OSError:
            pass
    if disk_stamp is not None and stamp(source) != tuple(disk_stamp):
        raise PdfError(tr('源文件在打开后已发生变化，请重新打开后再极速拆分。'))

    for group in groups:
        if not group or group != list(range(group[0], group[-1] + 1)):
            raise PdfError(tr('极速拆分只支持连续的页码范围。'))

    warnings = []
    results = []
    with ExitStack() as resources:
        staging = {}
        for dest in dests:
            check_cancel(cancel)
            directory = os.path.dirname(dest) or '.'
            if directory not in staging:
                staging[directory] = resources.enter_context(
                    output_tempdir(directory, prefix='.zhixu-fast-', cancel=cancel))
        with pymupdf.open(source) as src:
            if src.is_encrypted and src.authenticate(password or '') <= 0:
                raise PdfError(tr('源文件已加密，无法直接极速拆分。'))
            count = src.page_count
            for group in groups:
                if group[0] < 0 or group[-1] >= count:
                    raise PdfError(tr('拆分范围包含无效页码'))
            toc = src.get_toc(False)
            metadata = {key: value for key, value in (src.metadata or {}).items()
                        if key not in ('format', 'encryption') and value is not None}
            if src.embfile_names():
                warnings.append(tr('极速拆分不保留文档内嵌附件。'))
            if src.is_encrypted:
                warnings.append(tr('极速拆分输出为未加密 PDF。'))
            check_cancel(cancel)
            if progress:
                progress(0, len(dests), tr('正在准备极速拆分'))

            for index, (group, dest) in enumerate(zip(groups, dests), 1):
                check_cancel(cancel)
                directory = os.path.dirname(dest) or '.'
                require_writable_directory(directory, cancel=cancel)
                first, last = group[0], group[-1]
                out = pymupdf.open()
                try:
                    out.insert_pdf(src, from_page=first, to_page=last,
                                   links=True, annots=True, widgets=True,
                                   join_duplicates=True, final=True)
                    subset = _subset_toc(toc, first, last)
                    if subset:
                        out.set_toc(subset)
                    if metadata:
                        out.set_metadata(metadata)
                except Exception:
                    out.close()
                    raise
                expected = stamp(dest)
                fd, tmp = output_mkstemp(staging[directory], prefix='.zhixu-fast-',
                                         suffix='.pdf', cancel=cancel)
                os.close(fd)
                try:
                    out.save(tmp, garbage=0, deflate=False)
                finally:
                    out.close()
                commit_file(tmp, dest, expected, cancel=cancel)
                results.append(WriteResult(dest, warnings=tuple(warnings)))
                if progress:
                    progress(index, len(dests), tr('已写出 · {p0}', p0=os.path.basename(dest)))
    if progress:
        progress(len(dests), len(dests), tr('极速拆分完成'))
    return tuple(results)
