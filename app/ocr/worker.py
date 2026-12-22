"""Separate executable entry point. Only this process imports RapidOCR / ORT."""
import argparse
from collections import Counter
import contextlib
import json
import math
import os
import re
from importlib.metadata import version
import socket
import sys
from pathlib import Path

RAPIDOCR_VERSION = '3.9.2'
ORT_VERSION = '1.23.2'
SHORT_NUMBER = re.compile(r'(?=[^0-9]*[0-9])[0-9.,+\-−%％¥￥$()（）]{1,16}')


def deny_network(*args, **kwargs):
    raise RuntimeError('OCR 包禁止网络访问，请重新安装完整的离线组件。')


def stabilize_short_directions(crops, result, threshold):
    # Short numbers are nearly symmetric. Their individual 0/180 prediction
    # must not contradict a strong page consensus from longer text regions.
    votes=[label for crop,(label,score) in zip(crops,result.cls_res)
           if crop.shape[1]/max(1,crop.shape[0])>=4 and score>=threshold]
    if len(votes)<3:
        return
    direction,count=Counter(votes).most_common(1)[0]
    if count/len(votes)<.8 or direction not in ('0','180'):
        return
    for index,(crop,(label,score)) in enumerate(zip(crops,result.cls_res)):
        if crop.shape[1]/max(1,crop.shape[0])<4 and label!=direction:
            result.img_list[index]=crop.copy() if direction=='0' else crop[::-1,::-1].copy()
            result.cls_res[index]=(direction,score)


def refine_numeric_directions(crops, classified, recognized, threshold, reread):
    """Check a short number's orientation against readable text in its scan region."""
    if recognized.txts is None or classified.cls_res is None:
        return
    words = list(recognized.txts)
    scores = list(recognized.scores)
    directions = classified.cls_res
    votes = Counter()
    for text, score, (label, certainty) in zip(words, recognized.scores, directions):
        if label in ('0', '180') and certainty >= threshold and score >= .9:
            if sum('\u4e00' <= char <= '\u9fff' for char in text) >= 2 or re.search(r'[A-Za-z]{3,}', text):
                votes[label] += 1
    preferred = None
    if votes:
        direction, count = votes.most_common(1)[0]
        if count >= 3 and count / sum(votes.values()) >= .8:
            preferred = direction

    candidates = []
    for index, (image, text, (label, certainty)) in enumerate(zip(crops, words, directions)):
        if image.shape[1] >= 4 * image.shape[0] or not SHORT_NUMBER.fullmatch(text.strip()):
            continue
        # With insufficient surrounding evidence, only challenge a proposed flip.
        if preferred is None and (label != '180' or certainty <= threshold):
            continue
        actual = '180' if label == '180' and certainty > threshold else '0'
        alternative = preferred or '0'
        if actual != alternative:
            candidates.append((index, alternative, image if alternative == '0' else image[::-1, ::-1].copy()))
    if not candidates:
        return
    replacement = reread([image for _, _, image in candidates])
    for (index, label, image), text, score in zip(candidates, replacement.txts or (), replacement.scores):
        if score < .9 or not SHORT_NUMBER.fullmatch(text.strip()):
            continue
        if preferred is None:
            if text != words[index]:
                scores[index] = min(scores[index], .64)
            continue
        words[index] = text
        scores[index] = score
        if recognized.imgs is not None:
            recognized.imgs[index] = image
        directions[index] = (label, directions[index][1])
    recognized.txts = tuple(words)
    recognized.scores = scores


def _performance_cpus(data):
    """Select the top efficiency class only on hybrid, single-group machines."""
    import struct
    groups = {}
    offset = 0
    while offset < len(data):
        size, kind = struct.unpack_from('<II', data, offset)
        if size < 8 or size > len(data) - offset:
            return ()
        if kind == 0:
            if size < 20:
                return ()
            cpu, group, logical, core, _, _, efficiency, flags = struct.unpack_from('<IH6B', data, offset + 8)
            if group or flags & 2:  # Multiple processor groups or CPU sets reserved by another task.
                return ()
            groups.setdefault(efficiency, []).append((cpu, core))
        offset += size
    if len(groups) < 2:
        return ()
    fast = groups[max(groups)]
    return fast if len({core for _, core in fast}) >= 4 else ()


def _worker_threads():
    """Hint only this child process. Respect explicit CPU restrictions and older Windows."""
    default = min(4, os.cpu_count() or 1)
    if sys.platform != 'win32':
        return default
    import ctypes as c
    import struct
    try:
        kernel = c.WinDLL('kernel32')
        process = c.c_void_p(-1)  # GetCurrentProcess pseudo-handle
        allowed, system = c.c_size_t(), c.c_size_t()
        if (not kernel.GetProcessAffinityMask(process, c.byref(allowed), c.byref(system))
                or allowed.value != system.value):
            return default
        size = c.c_ulong()
        if not kernel.GetProcessDefaultCpuSets(process, None, 0, c.byref(size)) or size.value:
            return default
        query = kernel.GetSystemCpuSetInformation
        query(None, 0, c.byref(size), process, 0)
        if not 0 < size.value <= 1024 * 1024:
            return default
        buf = c.create_string_buffer(size.value)
        if not query(buf, len(buf), c.byref(size), process, 0):
            return default
        fast = _performance_cpus(buf.raw[:size.value])
        if fast:
            ids = (c.c_ulong * len(fast))(*(cpu for cpu, _ in fast))
            if kernel.SetProcessDefaultCpuSets(process, ids, len(ids)):
                return min(6, len({core for _, core in fast}))
    except (AttributeError, OSError, struct.error):
        pass
    return default


def load_engine(models):
    socket.create_connection = deny_network
    socket.socket.connect = deny_network
    socket.socket.connect_ex = deny_network
    threads = _worker_threads()
    from rapidocr import EngineType, ModelType, OCRVersion, RapidOCR
    from rapidocr.utils.download_file import DownloadFile
    from omegaconf import flag_override
    import cv2
    import onnxruntime
    import requests
    requests.sessions.Session.request = deny_network
    DownloadFile.run = deny_network
    if version('rapidocr') != RAPIDOCR_VERSION or onnxruntime.__version__ != ORT_VERSION:
        raise RuntimeError('OCR 运行库版本不兼容，请重新安装 OCR 包。')
    models = Path(models).resolve()
    paths = {key: models / name for key, name in (
        ('Det', 'PP-OCRv6_det_small.onnx'), ('Rec', 'PP-OCRv6_rec_small.onnx'),
        ('Cls', 'ch_ppocr_mobile_v2.0_cls_mobile.onnx'))}
    if not all(path.is_file() for path in paths.values()):
        raise RuntimeError('OCR 模型缺失，请重新安装 OCR 包。')
    cv2.setNumThreads(1)
    params = {'Global.log_level': 'critical', 'Global.use_cls': True, 'Det.max_candidates': 10000}
    for key, path in paths.items():
        params[f'{key}.model_path'] = str(path)
        params[f'{key}.engine_type'] = EngineType.ONNXRUNTIME
    for key in ('Det', 'Rec'):
        params[f'{key}.ocr_version'] = OCRVersion.PPOCRV6
        params[f'{key}.model_type'] = ModelType.SMALL
    params['Rec.rec_keys_path'] = str(models / 'characters.txt')
    class StableDirectionOCR(RapidOCR):
        def _initialize(self, cfg):
            # The detector, orientation and recognizer run in sequence. Don't let
            # each idle ORT pool compete with the next stage or the second worker.
            options = onnxruntime.SessionOptions()
            options.log_severity_level = 4
            options.intra_op_num_threads = threads
            options.inter_op_num_threads = 1
            options.enable_cpu_mem_arena = True
            options.add_session_config_entry('session.intra_op.allow_spinning', '0')
            options.add_session_config_entry('session.inter_op.allow_spinning', '0')
            providers = [('CPUExecutionProvider', {'arena_extend_strategy': 'kSameAsRequested'})]
            for stage, path in paths.items():
                with flag_override(cfg[stage], 'allow_objects', True):
                    cfg[stage].session = onnxruntime.InferenceSession(
                        str(path), sess_options=options, providers=providers)
            super()._initialize(cfg)

        def cls_and_rotate(self, crops):
            _,result=super().cls_and_rotate(crops)
            stabilize_short_directions(crops,result,self.text_cls.cls_thresh)
            return result.img_list,result
        def build_final_output(self, ori_img, det_res, cls_res, rec_res, cropped_img_list, op_record):
            if getattr(self, 'stabilize_numeric', False) and not self.return_word_box:
                refine_numeric_directions(cropped_img_list, cls_res, rec_res, self.text_cls.cls_thresh,
                                          self.recognize_txt)
            # RapidOCR's word-box projection does not undo the classifier's
            # 180-degree rotation. Keep those lines on the existing line path.
            self.word_box_directions=[label for text,score,(label,_) in
                                      zip(rec_res.txts or (),rec_res.scores or (),cls_res.cls_res or ())
                                      if text.strip() and score>=self.text_score]
            return super().build_final_output(ori_img,det_res,cls_res,rec_res,cropped_img_list,op_record)
    engine = StableDirectionOCR(params=params)
    if not engine.text_rec.session.have_key('character'):
        raise RuntimeError('识别模型缺少绑定的字符字典，拒绝使用其他字典。')
    for session in (engine.text_det.session, engine.text_cls.session, engine.text_rec.session):
        if session.session.get_providers() != ['CPUExecutionProvider']:
            raise RuntimeError('OCR 必须使用 CPU 推理组件。')
    return engine


def refine_currency_symbols(engine, image, lines):
    """Re-read isolated ambiguous symbols with adjacent digits; never rewrite digits."""
    candidates = []
    for index, line in enumerate(lines):
        if line['text'].strip() not in ('夫', '羊', '半', '丰', 'Y', 'y'):
            continue
        left, top, right, bottom = line['bbox']
        height = bottom - top
        if height <= 0 or right - left > height * 1.8:
            continue
        neighbours = [other for other in lines
                      if re.fullmatch(r'[+-]?\d[\d,]*(?:\.\d+)?', other['text'].strip())
                      and 0 <= other['bbox'][0] - right <= height * 12
                      and abs(sum(other['bbox'][1::2]) / 2 - (top + bottom) / 2) <= height * .35
                      and .65 * height <= other['bbox'][3] - other['bbox'][1] <= 1.5 * height]
        if neighbours:
            candidates.append((index, min(neighbours, key=lambda other: other['bbox'][0])))
    if not candidates:
        return
    import cv2
    import numpy as np
    from rapidocr.ch_ppocr_rec import TextRecInput
    from rapidocr.utils.process_img import get_rotate_crop_image
    pixels = engine.load_img(str(image)) if isinstance(image, (str, Path)) else image
    probes = []
    for index, neighbour in candidates:
        crops = []
        for line in (lines[index], neighbour):
            crop = get_rotate_crop_image(pixels, np.array(line['polygon'], dtype=np.float32).reshape(4, 2))
            crops.append(cv2.resize(crop, (max(1, round(crop.shape[1] * 48 / crop.shape[0])), 48)))
        combined = np.concatenate((crops[0], np.full((48, 5, 3), 255, dtype=np.uint8), crops[1]), axis=1)
        probes.extend((combined, cv2.rotate(combined, cv2.ROTATE_180)))
    reread = engine.text_rec(TextRecInput(img=probes))
    for offset, (index, neighbour) in enumerate(candidates):
        for probe in (offset * 2, offset * 2 + 1):
            text = ''.join(reread.txts[probe].split())
            score = float(reread.scores[probe])
            if score >= .9 and text[:1] in ('¥', '￥') and text[1:] == neighbour['text'].strip():
                lines[index]['text'] = text[0]
                lines[index]['confidence'] = score
                break


def positioned_words(line, words):
    """Keep CTC positions and column whitespace instead of evenly spreading a line."""
    left,top,right,bottom=line['bbox']
    if bottom-top >= (right-left)*1.5:
        return []
    try:
        # Spaces may be absent from word boxes, but every other character must
        # survive unchanged, including decimal points and identifiers.
        compact=lambda value: ''.join(value.split())
        if compact(''.join(word[0] for word in words))!=compact(line['text']):
            return []
        output=[]
        for text,score,box in words:
            polygon=[float(value) for point in box for value in point]
            if not text or len(polygon)!=8 or not all(math.isfinite(value) for value in polygon):
                return []
            xs,ys=polygon[::2],polygon[1::2]
            bbox=[min(xs),min(ys),max(xs),max(ys)]
            if (bbox[2]<=bbox[0] or bbox[3]<=bbox[1] or bbox[0]<left-3 or bbox[2]>right+3
                    or bbox[1]<top-3 or bbox[3]>bottom+3 or not math.isfinite(score) or not 0<=score<=1):
                return []
            output.append(dict(line,text=text,bbox=bbox,polygon=polygon,
                               confidence=min(line['confidence'],float(score)),word_box=True))
        return output
    except (TypeError,ValueError,IndexError):
        return []


def recognize(engine, image, page_index, *, word_boxes=False, stabilize_numeric=False):
    # Older hosts do not understand the orientation flag on narrow word boxes.
    # Fine positions are opt-in over protocol 1, so either upgrade order is safe.
    engine.stabilize_numeric = stabilize_numeric
    try:
        result = engine(str(image),return_word_box=word_boxes,return_single_char_box=word_boxes)
    finally:
        engine.stabilize_numeric = False
    if result.boxes is None or result.txts is None:
        return []
    lines = []
    for box, text, score in zip(result.boxes, result.txts, result.scores):
        polygon = [float(v) for point in box for v in point]
        xs, ys = polygon[::2], polygon[1::2]
        lines.append(dict(text=text, bbox=[min(xs), min(ys), max(xs), max(ys)],
                          polygon=polygon, confidence=float(score), page_index=page_index))
    refine_currency_symbols(engine, image, lines)
    if not word_boxes:
        return lines
    words=getattr(result,'word_results',())
    directions=getattr(engine,'word_box_directions',())
    if len(words)!=len(lines) or len(directions)!=len(lines):
        return lines
    output=[]
    for line,tokens,direction in zip(lines,words,directions):
        pieces=positioned_words(line,tokens) if direction=='0' else []
        output.extend(pieces or [line])
    return output


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--models', required=True)
    args = parser.parse_args()
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8')
        sys.stdin.reconfigure(encoding='utf-8')
    try:
        with contextlib.redirect_stdout(sys.stderr):
            engine = load_engine(args.models)
        print(json.dumps({'ready': True, 'field_reader': 1, 'page_turn': 1}), flush=True)
    except Exception:
        print(json.dumps({'error': 'OCR 组件加载失败，请检查版本和模型，重新安装离线 OCR 包。'}), flush=True)
        return 1
    for request in sys.stdin:
        try:
            data = json.loads(request)
            image = Path(data['image'])
            if not image.is_file() or image.suffix.lower() != '.png':
                raise ValueError('Only local PNG input is accepted')
            with contextlib.redirect_stdout(sys.stderr):
                if data.get('page_turn') is True:
                    from app.ocr.field_reader import page_turn
                    response = {'turn': page_turn(engine, image)}
                elif 'fields' in data:
                    from app.ocr.field_reader import read_fields
                    response = {'lines': read_fields(engine, image, data['page_index'], data['fields'])}
                else:
                    lines = recognize(engine, image, data['page_index'], word_boxes=data.get('word_boxes') is True,
                                      stabilize_numeric=data.get('stabilize_numeric') is True)
                    response = {'lines': lines}
        except Exception:
            response = {'error': '此页 OCR 推理失败，可重新尝试或更换扫描件。'}
        print(json.dumps(response, ensure_ascii=False), flush=True)
    return 0


if __name__ == '__main__':
    sys.exit(main())
