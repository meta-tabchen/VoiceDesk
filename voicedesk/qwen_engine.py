"""Windows CUDA baseline: Qwen3 ASR + genuine forced alignment + Auday's published ONNX assets."""
import local_settings as machine
from pathlib import Path
import math, unicodedata
import numpy as np

ROOT=Path(__file__).resolve().parents[1]
MODELS=machine.MODELS
OFFICIAL=MODELS/"official"
QWEN_MODELS={"Qwen/Qwen3-ASR-1.7B":"qwen17","Qwen/Qwen3-ASR-0.6B":"qwen06"}
_diarizer=None
_asr=None
_proc=None
_align=None
_align_proc=None
_current=None

def diarize(samples):
    global _diarizer
    import sherpa_onnx as so
    if _diarizer is None:
        cfg=so.OfflineSpeakerDiarizationConfig(
            segmentation=so.OfflineSpeakerSegmentationModelConfig(
                pyannote=so.OfflineSpeakerSegmentationPyannoteModelConfig(
                   model=str(OFFICIAL/"pyannote-segmentation-3.0-fp32.onnx")),
                num_threads=2,provider="cpu"),
            embedding=so.SpeakerEmbeddingExtractorConfig(
                model=str(OFFICIAL/"campplus-zh-en-16k-advanced.onnx"),num_threads=2,provider="cpu"),
            clustering=so.FastClusteringConfig(num_clusters=-1,threshold=.5),
            min_duration_on=.3,min_duration_off=.5)
        if not cfg.validate():raise ValueError("说话人模型配置无效")
        _diarizer=so.OfflineSpeakerDiarization(cfg)
    fragments=_diarizer.process(samples).sort_by_start_time()
    return [{"start":float(x.start),"end":float(x.end),"speaker":f"S{int(x.speaker)+1:02d}"} for x in fragments]

def speaker_for(start,end,turns):
    # Preserve overlapping speech in the tracks; ambiguous lexical ownership stays unknown.
    if end<=start:return "未知"
    by={}
    for t in turns:
        overlap=max(0,min(end,t["end"])-max(start,t["start"]))
        if overlap>0: by[t["speaker"]]=by.get(t["speaker"],0)+overlap
    if not by:return "未知"
    scores=sorted(by.items(),key=lambda a:a[1],reverse=True)
    if len(scores)>1 and scores[1][1]>.05:return "未知"
    return scores[0][0] if scores[0][1] >= (end-start)*.75 else "未知"

def stitch_words(text,ts,turns,offset,duration):
    # ForcedAligner quantizes to 80 ms; consecutive tokens may share a timestamp.
    # Merge point-aligned tokens into a neighboring real interval, never invent time.
    words=[];cursor=0;pending=[]
    for item in ts:
        w=str(item["text"])
        start=float(item["start_time"])+offset;end=float(item["end_time"])+offset
        if not (math.isfinite(start) and math.isfinite(end) and 0<=start<=end<=duration+.1):
            raise ValueError("真实时间戳越界")
        index=text.find(w,cursor)
        if index<0:raise ValueError("强制对齐文字和原始转录不一致")
        piece=text[cursor:index+len(w)];cursor=index+len(w)
        start=min(start,duration);end=min(end,duration)
        if start==end:
            if words and not pending and start<=words[-1]["end"]+.001:
                words[-1]["word"]+=piece
            else:
                pending.append((piece,start))
            continue
        if pending:
            piece="".join(p[0] for p in pending)+piece
            start=min(start,pending[0][1]);pending=[]
        words.append({"word":piece,"start":start,"end":end})
    if pending and words:
        words[-1]["word"]+="".join(p[0] for p in pending)
        words[-1]["end"]=max(words[-1]["end"],pending[-1][1])
    tail=text[cursor:]
    if any(ch.isalnum() for ch in tail):raise ValueError("强制对齐未覆盖完整转录")
    if words:words[-1]["word"]+=tail
    if text.strip() and not words:raise ValueError("未得到有效对齐区间")
    out=[]
    for word in words:
        start,end=word["start"],word["end"]
        label=speaker_for(start,end,turns)
        if out and out[-1]["speaker"]==label and start-out[-1]["end"]<=.75:
            out[-1]["text"]+=word["word"];out[-1]["end"]=max(out[-1]["end"],end);out[-1]["words"].append(word)
        else:out.append({"start":start,"end":end,"speaker":label,"text":word["word"],"words":[word]})
    return out


def unload():
    global _asr,_proc,_align,_align_proc,_current
    _asr=_proc=_align=_align_proc=_current=None
    import gc
    gc.collect()
    try:
        import torch
        torch.cuda.empty_cache()
    except ImportError:pass

def qwen(samples,model_id,language=None):
    global _asr,_proc,_align,_align_proc,_current
    import torch
    from transformers import AutoProcessor,AutoModelForMultimodalLM,AutoModelForTokenClassification
    import os
    cuda = os.environ.get("VOICEDESK_OSS_CPU") != "1" and torch.cuda.is_available()
    device = "cuda" if cuda else "cpu"
    if not cuda:
        torch.set_num_threads(min(6, os.cpu_count() or 1))
    dtype = torch.bfloat16 if cuda and torch.cuda.is_bf16_supported() else torch.float32
    if model_id not in QWEN_MODELS:raise ValueError("未知 Qwen 模型")
    repo=MODELS/QWEN_MODELS[model_id]
    aligner=MODELS/"aligner"
    if not (repo/"READY.txt").is_file() or not (aligner/"READY.txt").is_file():
        raise RuntimeError("Qwen 官方 HF 格式模型或 ForcedAligner 正在准备中")
    if _current!=model_id:
        unload()
        _proc=AutoProcessor.from_pretrained(str(repo),local_files_only=True,trust_remote_code=False)
        _asr=AutoModelForMultimodalLM.from_pretrained(str(repo),local_files_only=True,trust_remote_code=False,dtype=dtype).to(device).eval()
        _align_proc=AutoProcessor.from_pretrained(str(aligner),local_files_only=True,trust_remote_code=False)
        _align=AutoModelForTokenClassification.from_pretrained(str(aligner),local_files_only=True,trust_remote_code=False,dtype=dtype).to(device).eval()
        _current=model_id
    turns=diarize(samples)
    duration=len(samples)/16000
    output=[]
    # Use 30-second ASR windows as the reference app does; diarization sees the entire clip.
    for off in range(0,len(samples),30*16000):
        window=samples[off:off+30*16000]
        if not np.any(window):continue
        kw={"audio":window}
        if language:kw["language"]=language
        inputs=_proc.apply_transcription_request(**kw).to(_asr.device,_asr.dtype)
        budget=max(256,int(len(window)/16000*18))
        with torch.inference_mode():
            ids=_asr.generate(**inputs,max_new_tokens=budget,do_sample=False)
            generated=ids[:,inputs["input_ids"].shape[1]:]
            if generated.shape[1]>=budget:raise RuntimeError("生成截断，请压缩音频片段")
            parsed=_proc.decode(generated,return_format="parsed")[0]
            text=parsed["transcription"]
            lang=parsed["language"] or language
            if not text.strip():continue
            if not lang:raise RuntimeError("语言未识别，不能生成真实时间戳")
            a,word_lists=_align_proc.prepare_forced_aligner_inputs(audio=window,transcript=text,language=lang)
            a=a.to(_align.device,_align.dtype)
            pred=_align(**a)
            timed=_align_proc.decode_forced_alignment(logits=pred.logits,input_ids=a["input_ids"],word_lists=word_lists,timestamp_token_id=_align.config.timestamp_token_id)[0]
        output.extend(stitch_words(text,timed,turns,off/16000,duration))
    return output
