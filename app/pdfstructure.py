"""PDF 安全信息与页面重组时的导航保留，不修改已打开的源文档。"""
from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass
from urllib.parse import quote
from pathlib import Path
import hashlib
from time import perf_counter

import pymupdf

from app.i18n import tr
from app.pdfattachments import (catalogue_files, catalogue_target_name, embedded_link_snapshots,
                                insert_embedded_pdf_link, page_attachment_target)


@dataclass(frozen=True)
class PdfSafety:
    encrypted: bool
    owner_authenticated: bool
    permissions: int
    signature: str  # pending / none / present / unknown；不代表证书验签结果
    special_structures: tuple[str, ...]

    def allows(self, permission: int) -> bool:
        return self.owner_authenticated or bool(self.permissions & permission)

    @property
    def needs_owner_for_decryption(self) -> bool:
        permissions = (pymupdf.PDF_PERM_PRINT, pymupdf.PDF_PERM_PRINT_HQ,
                       pymupdf.PDF_PERM_COPY, pymupdf.PDF_PERM_MODIFY,
                       pymupdf.PDF_PERM_ANNOTATE, pymupdf.PDF_PERM_FORM,
                       pymupdf.PDF_PERM_ACCESSIBILITY, pymupdf.PDF_PERM_ASSEMBLE)
        return self.encrypted and not all(self.allows(permission) for permission in permissions)

    @property
    def read_only_reason(self) -> str:
        if self.signature == 'pending':
            return '正在检查原文件保护信息，编辑功能准备中'
        if self.signature == "unknown":
            return "无法确认签名结构 · 为保护原件，以只读方式打开"
        if not self.allows(pymupdf.PDF_PERM_MODIFY | pymupdf.PDF_PERM_ASSEMBLE):
            return "当前密码不允许修改或整理页面 · 只读"
        return ""


def _present(doc, xref, key):
    kind, value = doc.xref_get_key(xref, key)
    return kind != "null" and value not in ("", "null", "[]", "<<>>")


def xref_in_use(pdf, xref):
    """Distinguish unused slots from live objects in a sparse cross-reference table."""
    entry = pymupdf.mupdf.ll_pdf_get_xref_entry_no_change(pdf.m_internal, xref)
    return entry is not None and entry.type not in ('\x00', 'f')


def signature_state(doc) -> str:
    """检查已填写的签名值；空白 /Sig 字段本身不构成已签名。"""
    steps = signature_steps(doc)
    while True:
        try:
            next(steps)
        except StopIteration as result:
            return result.value


def signature_steps(doc):
    """Same complete scan; release the caller's document lock between batches."""
    if doc.is_encrypted:
        return "unknown"
    uncertain = False
    blank_fields = False
    started = perf_counter()
    try:
        pdf = pymupdf._as_pdf_document(doc)
        for xref in range(1, doc.xref_length()):
            if xref % 256 == 0 or perf_counter() - started >= .01:
                yield
                started = perf_counter()
            if not xref_in_use(pdf, xref):
                continue
            field_type = doc.xref_get_key(xref, "FT")[1]
            object_type = doc.xref_get_key(xref, "Type")[1]
            has_byte_range = _present(doc, xref, "ByteRange")
            if object_type in ("/Sig", "/DocTimeStamp") or has_byte_range:
                contents = doc.xref_get_key(xref, "Contents")[1]
                if contents not in ("", "null") and contents.strip("\x00 <>0") and has_byte_range:
                    return "present"
                uncertain |= has_byte_range
            if field_type == "/Sig":
                if _present(doc, xref, "V"):
                    uncertain = True
                else:
                    blank_fields = True
        # 模板可能预设 SigFlags=3，但只有空白字段时不能据此判定已签名。
        uncertain |= doc.get_sigflags() == 3 and not blank_fields
        uncertain |= _present(doc, doc.pdf_catalog(), "Perms/DocMDP")
    except Exception:
        return "unknown"
    return "unknown" if uncertain else "none"


def inspect_safety(doc, authentication: int, *, signature=None) -> PdfSafety:
    encrypted = _present(doc, -1, "Encrypt")
    special = []
    for key, label in (
        ("AcroForm/XFA", "XFA 动态表单"),
        ("AcroForm/CO", "表单计算关系"),
        ("Collection", "PDF 文件包"),
        ("OCProperties", "可选内容图层"),
        ("StructTreeRoot", "无障碍标签结构"),
        ("Names/JavaScript", "文档脚本"),
        ("OpenAction", "文档打开动作"),
        ("AA", "文档附加动作"),
        ("Threads", "文章阅读线索"),
    ):
        if _present(doc, doc.pdf_catalog(), key):
            special.append(label)
    return PdfSafety(encrypted, not encrypted or bool(authentication & 4),
                     doc.permissions, signature_state(doc) if signature is None else signature, tuple(special))


def page_pdf_matrix(page):
    # 与固定版本 PyMuPDF insert_pdf 使用同一 MuPDF 坐标变换。
    # get_links 的坐标包含旋转和 CropBox，不能直接套不含旋转的 transformation_matrix。
    mupdf = pymupdf.mupdf
    matrix = mupdf.FzMatrix()
    mupdf.pdf_page_transform(mupdf.pdf_page_from_fz_page(page.this), mupdf.FzRect(0), matrix)
    return pymupdf.Matrix(matrix)


def _destination(doc, destination):
    result = dict(destination)
    result.pop("xref", None)
    result.pop("id", None)
    if result.get("kind") == pymupdf.LINK_NAMED:
        name = result.get("nameddest") or result.get("name")
        resolved = doc.resolve_link("#nameddest=" + quote(name or "", safe=""))
        if resolved and resolved[0] >= 0:
            result.update(kind=pymupdf.LINK_GOTO, page=resolved[0],
                          to=pymupdf.Point(resolved[1:3]))
        else:
            raise ValueError("存在无法解析的命名跳转")
    if result.get("kind") == pymupdf.LINK_GOTO:
        page_no = result.get("page", -1)
        if 0 <= page_no < doc.page_count:
            result["to"] = pymupdf.Point(result.get("to", (0, 0))) * ~page_pdf_matrix(doc[page_no])
    return result


def capture_navigation(doc, page_numbers, *, allow_structure_loss=False, warnings=None):
    warnings = warnings if warnings is not None else []
    toc = []
    for level, title, page_no, dest in doc.get_toc(False):
        try:
            destination = _destination(doc, dest)
        except ValueError:
            if not allow_structure_loss:
                raise
            destination = dict(dest, kind=pymupdf.LINK_NONE)
            warnings.append("无法解析的书签保留标题并取消跳转，请核对副本。")
        toc.append([level, title, page_no, destination])
    links, embedded_links = {}, {}
    page_objects = {}
    for number in set(page_numbers):
        page = doc[number]
        captured = []
        inverse = ~page_pdf_matrix(page)
        for link in page.get_links():
            try:
                item = _destination(doc, link)
                if item.get("kind") not in (pymupdf.LINK_GOTO, pymupdf.LINK_GOTOR,
                                            pymupdf.LINK_URI, pymupdf.LINK_LAUNCH):
                    raise ValueError("存在无法重建的链接动作")
            except ValueError:
                if not allow_structure_loss:
                    raise
                warnings.append("无法解析的命名链接已从副本移除。")
                continue
            item["from"] = pymupdf.Rect(link["from"]) * inverse
            captured.append(item)
        raw_links = sum(kind == pymupdf.PDF_ANNOT_LINK for _, kind, _ in page.annot_xrefs())
        embedded = tuple(embedded_link_snapshots(page)) if len(captured) < raw_links else ()
        if len(captured) + len(embedded) != raw_links:
            if not allow_structure_loss:
                raise ValueError("存在无法完整解析的链接，不能保证保存完整")
            warnings.append("无法完整解析的链接已从副本移除，请核对。")
        links[number] = captured
        embedded_links[number] = embedded
        page_objects[number] = page_object_signature(page)
    return {"toc": toc, "links": links, "embedded_links": embedded_links, "labels": doc.get_page_labels(),
            "objects": page_objects}


def page_object_signature(page):
    annotations = sorted(annot.type[0] for annot in (page.annots() or ()))
    widgets = sorted((widget.field_name or "", widget.field_type,
                      str(widget.field_value)) for widget in (page.widgets() or ()))
    return (annotations, widgets)


def namespace_form_fields(doc, used_names, source_number, page_numbers):
    roots = set()
    for number in set(page_numbers):
        for widget in doc[number].widgets() or ():
            root = widget.xref
            visited = set()
            while root not in visited:
                visited.add(root)
                kind, parent = doc.xref_get_key(root, "Parent")
                if kind != "xref":
                    break
                root = int(parent.split()[0])
            else:
                raise ValueError("表单字段的父级结构包含循环")
            roots.add(root)
    renamed = 0
    for root in sorted(roots):
        kind, name = doc.xref_get_key(root, "T")
        if kind != "string":
            raise ValueError("表单字段缺少可识别的名称")
        candidate = name
        suffix = 1
        while candidate in used_names:
            candidate = f"来源{source_number}_{suffix}::{name}"
            suffix += 1
        if candidate != name:
            doc.xref_set_key(root, "T", pymupdf.get_pdf_str(candidate))
            renamed += 1
        used_names.add(candidate)
    return renamed


def copy_document_properties(out, documents, warnings, *, source_paths=None):
    first = next(iter(documents.values()))
    out.set_metadata({key: value for key, value in first.metadata.items()
                      if key not in ("format", "encryption")})
    xml = first.get_xml_metadata()
    if xml:
        out.set_xml_metadata(xml)
    if len(documents) > 1:
        warnings.append("合并文件的文档属性采用第一个来源；各来源的附件分别保留。")
    used_names = set()
    copied_attachments = {}
    attachment_names = {}
    for ordinal, (sid, doc) in enumerate(documents.items(), 1):
        for name_key, info, data in catalogue_files(doc):
            if (sid, name_key) in attachment_names:
                raise ValueError(tr('无法读取附件。'))
            name = info['name']
            key = None
            if source_paths is not None:
                key = (source_paths[sid], name_key, info.get("filename"), info.get("ufilename"),
                       info.get("description"), hashlib.sha256(data).digest())
                if key in copied_attachments:
                    attachment_names[sid, name_key] = copied_attachments[key]
                    continue
            candidate = name
            suffix = 1
            while candidate in used_names:
                candidate = f"来源{ordinal}_{suffix}_{name}"
                suffix += 1
            out.embfile_add(candidate, data, filename=info.get("filename"),
                            ufilename=info.get("ufilename"), desc=info.get("description"))
            attachment_names[sid, name_key] = candidate
            if key is not None:
                copied_attachments[key] = candidate
            used_names.add(candidate)
            if candidate != name:
                warnings.append(f"同名附件已改名为「{candidate}」。")
    return attachment_names


def restore_navigation(out, pages, snapshots, warnings, merged, *, attachment_names=None):
    mappings = {}
    group_mappings = {}
    for index, ref in enumerate(pages):
        mappings.setdefault(ref.source_id, {}).setdefault(ref.source_page, index)
        group_mappings.setdefault((ref.source_id, ref.copy_group), {}).setdefault(ref.source_page, index)
    toc = []
    toc_targets = []
    removed_links = 0
    inactive_bookmarks = 0
    for ordinal, (sid, snapshot) in enumerate(snapshots.items(), 1):
        mapping = mappings[sid]
        if merged:
            source_path = next(ref.source_path for ref in pages if ref.source_id == sid)
            toc.append([1, Path(source_path).stem or f"来源 {ordinal}", min(mapping.values()) + 1])
            toc_targets.append(None)
        for level, title, old_page, original in snapshot["toc"]:
            destination = dict(original)
            kind = destination.get("kind", pymupdf.LINK_NONE)
            target = None
            new_page = -1
            if kind == pymupdf.LINK_GOTO:
                old_target = destination.get("page", old_page - 1)
                target = mapping.get(old_target)
                if target is None:
                    destination["kind"] = pymupdf.LINK_NONE
                    inactive_bookmarks += 1
                else:
                    new_page = target + 1
                    destination["page"] = target
            raw_destination = dict(destination)
            destination.pop("to", None)
            destination["kind"] = pymupdf.LINK_NONE
            toc.append([level + int(merged), title, new_page, destination])
            toc_targets.append((target, raw_destination))
    out.set_toc(toc, collapse=0)
    for entry, target_info in zip(out.get_toc(False), toc_targets):
        if target_info is None:
            continue
        target, destination = target_info
        xref = entry[3]["xref"]
        action = pymupdf.utils.getDestStr(out.page_xref(target) if target is not None else 0, destination)
        if action.startswith("/A"):
            out.xref_set_key(xref, "A", action[2:])
    labels = []
    has_labels = any(snapshot["labels"] for snapshot in snapshots.values())
    for index, ref in enumerate(pages):
        page = out[index]
        for xref, kind, _ in page.annot_xrefs():
            if kind == pymupdf.PDF_ANNOT_LINK:
                page.delete_link({"xref": xref})
        page = out.reload_page(page)
        snapshot = snapshots[ref.source_id]
        for original in snapshot["links"][ref.source_page]:
            link = dict(original)
            link["from"] = link["from"] * page.transformation_matrix
            if link.get("kind") == pymupdf.LINK_GOTO:
                old_target = link.get("page", -1)
                target = group_mappings[(ref.source_id, ref.copy_group)].get(
                    old_target, mappings[ref.source_id].get(old_target))
                if target is None:
                    removed_links += 1
                    continue
                link["page"] = target
                link["to"] = link.get("to", pymupdf.Point(0, 0)) * out[target].transformation_matrix
            page.insert_link(link)
        for embedded in snapshot['embedded_links'][ref.source_page]:
            if isinstance(embedded.attachment, tuple):
                old_target, identifier = embedded.attachment
                number = group_mappings[ref.source_id, ref.copy_group].get(
                    old_target, mappings[ref.source_id].get(old_target))
                if number is None:
                    removed_links += 1
                    continue
                target = page_attachment_target(out, number, identifier)
            else:
                name_key = embedded.attachment if attachment_names is None else catalogue_target_name(
                    attachment_names[ref.source_id, embedded.attachment])
                target = f'/N {name_key}'
            insert_embedded_pdf_link(page, embedded, target)
        out.reload_page(page)
        if has_labels:
            rules = snapshot["labels"]
            starts = [rule["startpage"] for rule in rules]
            rule_index = bisect_right(starts, ref.source_page) - 1
            if rule_index >= 0:
                rule = dict(rules[rule_index])
                rule["firstpagenum"] = rule.get("firstpagenum", 1) + ref.source_page - rule["startpage"]
                rule["startpage"] = index
            else:
                rule = {"startpage": index, "prefix": "", "style": "D", "firstpagenum": index + 1}
            labels.append(rule)
    if has_labels:
        out.set_page_labels(labels)
    if removed_links:
        warnings.append(f"已移除 {removed_links} 个指向未保留页面的链接。")
    if inactive_bookmarks:
        warnings.append(f"{inactive_bookmarks} 个书签的目标页未保留，标题仍在，已取消跳转。")


def document_signature(doc, *, annotation_pages=()):
    """写入前后检查结构及值，避免写盘成功却少了页面对象。"""
    result = []
    for page in doc:
        links = []
        inverse = ~page_pdf_matrix(page)
        for item in page.get_links():
            rect = pymupdf.Rect(item["from"]) * inverse
            links.append((item.get("kind"), item.get("page"), item.get("uri"),
                          item.get("file"), item.get("nameddest"), item.get("name"),
                          tuple(round(v, 3) for v in rect)))
        embedded = [(link.attachment, link.flags, link.destination,
                     tuple(round(v, 3) for v in link.rect)) for link in embedded_link_snapshots(page)]
        annotations = []
        if page.number in annotation_pages:
            for annot in page.annots() or ():
                info = annot.info
                annotations.append((annot.type[0], info.get("id"), info.get("content"),
                                    tuple(round(v, 3) for v in annot.rect), annot.vertices,
                                    annot.colors, annot.border, annot.opacity))
        result.append((page.rotation, round(page.rect.width, 3), round(page.rect.height, 3),
                       page_object_signature(page), links, embedded, annotations))
    toc = [(row[0], row[1], row[2], row[3].get("kind")) for row in doc.get_toc(False)]
    attachments = [(name, doc.embfile_info(name).get("size")) for name in doc.embfile_names()]
    return (result, toc, doc.get_page_labels(), attachments)


def document_signature_difference(expected, actual):
    """Describe the first difference that blocked saving, without exposing document contents."""
    if expected == actual:
        return ""
    pages, bookmarks, labels, attachments = expected
    actual_pages, actual_bookmarks, actual_labels, actual_attachments = actual
    if len(pages) != len(actual_pages):
        return f"页数从预期的 {len(pages)} 页变为 {len(actual_pages)} 页。"
    for number, (before, after) in enumerate(zip(pages, actual_pages), 1):
        if before == after:
            continue
        if before[:3] != after[:3]:
            return f"第 {number} 页的尺寸或方向与预期不符。"
        old_annots, old_widgets = before[3]
        new_annots, new_widgets = after[3]
        if len(old_annots) != len(new_annots):
            return f"第 {number} 页的批注数量从预期的 {len(old_annots)} 条变为 {len(new_annots)} 条。"
        if old_annots != new_annots or before[6] != after[6]:
            return f"第 {number} 页的批注与本次编辑不符。"
        if old_widgets != new_widgets:
            return f"第 {number} 页的表单字段或填写内容与预期不符。"
        return f"第 {number} 页的链接或跳转目标与预期不符。"
    if bookmarks != actual_bookmarks:
        return "书签或书签跳转目标与预期不符。"
    if labels != actual_labels:
        return "页码标签与预期不符。"
    if attachments != actual_attachments:
        return "文档附件与预期不符。"
    return "文档结构与预期不符。"
