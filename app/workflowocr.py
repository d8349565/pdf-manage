"""Searchable PDF module. Only verified copies are handed to downstream modules."""

from app.i18n import tr
from app.ocr.contracts import OCROptions, OCRError
from app.output import OperationCancelled, check_cancel
from app.pdfio import PdfError
from app.workspace import page_intervals
from app.workflowoutput import pages_for


def _selected(context, step):
    """After a split, 'page 1' means the first page of each part."""
    pipeline = context.batch._pipeline
    relative = (pipeline.splitter and pipeline.steps.index(pipeline.splitter) < pipeline.steps.index(step))
    scope, spec = step.get('scope', 'all'), step.get('range', '')
    wanted = None if relative else set(pages_for(context.records[0]['source_pages'], scope, spec))
    indices = []
    for record in context.records:
        group = record['group']
        if relative:
            try:
                selected = [group[i] for i in pages_for(len(group), scope, spec)]
            except ValueError as exc:
                record.update(error=str(exc), ocr_pending=True)
                continue
        else:
            selected = [i for i in group if i in wanted]
        record['ocr_indices'] = selected
        indices.extend(selected)
    return tuple(indices)


def make_searchable(context, step):
    source = context.records[0]['path']
    try:
        indices = _selected(context, step)
        if not indices:
            for record in context.records:
                if not record['error']:
                    record.update(ocr_processed=0, ocr_skipped=0, ocr_pending=False)
            return
        context.require_unchanged()
        context.store.require_operation(context.records[0]['pages'], 'content_edit')
        target = context.new_pdf()
        options = OCROptions(password=context.password, skip_existing_text=step['skip_text'],
                             auto_orient=step['rotate'])
        result = context.search_layer(source, target, indices, options)
        check_cancel(context.cancel)
        context.require_unchanged()
        pages = context.store.load(str(target), context.password, cancel=context.cancel)
        if len(pages) != context.records[0]['source_pages']:
            raise OCRError(tr('OCR 副本页数与原件不一致。'))
        context.store.require_operation(pages, 'copy')
        context.store.require_operation(pages, 'modify')
    except OperationCancelled:
        raise
    except (OSError, ValueError, RuntimeError, PdfError) as exc:
        for record in context.records:
            record.update(error=context.failure(exc), ocr_error=isinstance(exc, OCRError),
                          ocr_pending=True)
        return
    processed, skipped = set(result.processed_pages), set(result.skipped_pages)
    failures = dict(result.failed_pages)
    for record in context.records:
        if 'ocr_indices' not in record:
            continue
        group = set(record['ocr_indices'])
        missing = (group - processed - skipped) | (group & failures.keys())
        if missing:
            message = tr('以下页未完成 OCR，请核对后重试：{p0}', p0=page_intervals(sorted(missing)))
            detail = failures.get(min(missing), '')
            record.update(error=message + (' · ' + detail if detail else ''), ocr_pending=True, ocr_error=True)
            continue
        record.update(pages=pages, error='', ocr_pending=False, ocr_error=False,
                      ocr_oriented=group & processed if step['rotate'] else set(),
                      ocr_processed=len(group & processed), ocr_skipped=len(group & skipped),
                      ocr_warnings=tuple(result.warnings))
